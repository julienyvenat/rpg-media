"""IdentityVerifier over rpg_kit.jwks: identity-v1 cache contract, injectable transport/clock."""
from dataclasses import replace
import json
import time
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import rsa
import httpx
import jwt
import pytest
from rpg_kit.identity import InvalidIdentity

from rpg_media.core.auth import IdentityVerifier
from .test_storage import settings


def signer():
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    jwk=json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid='test-key',use='sig',alg='RS256')
    def token(kid='test-key',**changes):
        now=int(time.time())
        claims=dict(iss='https://hub.test',aud='rpg-media',sub='user/julien',iat=now,nbf=now,exp=now+60,
                    jti=str(uuid4()),token_use='user',roles=['user'],campaigns={},scope=['media:read'])
        claims.update(changes)
        return jwt.encode(claims,key,algorithm='RS256',headers={'kid':kid,'typ':'at+jwt'})
    return jwk,token


def test_verifier_uses_rpg_kit_cache_contract(settings):
    jwk,token=signer()
    calls,up,clock=[],[True],[1000.0]
    def jwks(request):
        calls.append(request.url.path)
        return httpx.Response(200,json={'keys':[jwk]}) if up[0] else httpx.Response(503)
    configured=replace(settings,issuer='https://hub.test',jwks_url='https://hub.test/.well-known/jwks.json')
    verifier=IdentityVerifier(configured,transport=httpx.MockTransport(jwks),clock=lambda:clock[0])
    assert verifier.verify(token())['sub']=='user/julien' and len(calls)==1
    clock[0]+=31
    for bad in (token(exp=int(time.time())-1),token(aud='rpg-codex'),token()[:-4]+'AAAA'):
        with pytest.raises(InvalidIdentity):
            verifier.verify(bad)
    assert len(calls)==1  # expired, wrong audience or bad signature never trigger a download
    with pytest.raises(InvalidIdentity):
        verifier.verify(token(kid='unknown-key'))
    assert len(calls)==2  # unknown kid: one bounded refresh
    up[0]=False
    clock[0]+=300
    with pytest.raises(InvalidIdentity):
        verifier.verify(token())  # keys expired and source down: refused, no stale cache


def test_jwks_url_https_only_loopback_http_in_development(settings):
    jwk,token=signer()
    for url in ('http://hub.test/.well-known/jwks.json','http://127.0.0.1:9/jwks','https://user@hub.test/jwks','https://hub.test/jwks#x'):
        with pytest.raises(ValueError,match='Invalid JWKS URL'):
            IdentityVerifier(replace(settings,jwks_url=url))
    with pytest.raises(ValueError,match='Invalid JWKS URL'):
        IdentityVerifier(replace(settings,development=True,jwks_url='http://hub.test/jwks'))
    seen=[]
    def jwks(request):
        seen.append(str(request.url))
        return httpx.Response(200,json={'keys':[jwk]})
    local=IdentityVerifier(replace(settings,development=True,issuer='https://hub.test',jwks_url='http://127.0.0.1:9/jwks'),
                           transport=httpx.MockTransport(jwks))
    assert local.verify(token())['sub']=='user/julien' and seen==['http://127.0.0.1:9/jwks']
    with pytest.raises(ValueError,match='File JWKS requires development mode'):
        IdentityVerifier(replace(settings,jwks_file=settings.data_dir/'jwks.json'))
