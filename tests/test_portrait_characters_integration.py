"""Real hub and characters ownership authority calling the media portrait contract.

Separate temporary databases; no cross-service database lookup by production code.
The characters UI attachment workflow is outside this contract test.
"""
import asyncio
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlmodel import Session, create_engine

from rpg_media.api.app import create_app
from rpg_media.core.membership import HubMembership
from .test_storage import settings
from .test_visibility_real_hub import real_hub


def test_real_character_owner_private_campaign_and_live_revocations(real_hub, settings, tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    assert (root / 'rpg-characters/rpg_characters').is_dir(), 'Sibling rpg-characters required'
    monkeypatch.syspath_prepend(str(root / 'rpg-characters'))
    from rpg_characters.config import Settings as CharacterSettings
    from rpg_characters.core.access import AccessGateway
    from rpg_characters.core.auth import IdentityVerifier as CharacterIdentity
    from rpg_characters.core.character import Character
    from rpg_characters.core.repository import CharacterRepository

    proc, hub, command = real_hub
    jwks = tmp_path / 'portrait-public-jwks.json'
    jwks.write_text(httpx.get(hub['origin'] + '/.well-known/jwks.json', trust_env=False).text)
    character_settings = CharacterSettings(data_dir=tmp_path / 'characters', development=True,
        issuer=hub['origin'], jwks_file=jwks, hub_origin=hub['origin'],
        hub_token_file=Path(hub['characters_hub_token_file']))
    identity = CharacterIdentity(character_settings)
    alice = identity.verify(hub['character_tokens']['alice'])
    gm = identity.verify(hub['character_tokens']['admin'])
    character_engine = create_engine('sqlite:///' + str(tmp_path / 'characters.sqlite'))
    repository = CharacterRepository(character_engine, AccessGateway(character_settings))
    records = {}
    for campaign in (None, hub['campaign']):
        character = Character(id='character/' + str(uuid4()), owner_sub=alice['sub'],
            campaign_ref=campaign, name='Portrait owner', data={}, derived={})
        with Session(character_engine) as session:
            session.add(character)
            session.commit()
            records[campaign] = character.id

    def expected_owner(principal, ident):
        # Same server-side ownership authorization used by characters mutations;
        # neither an owner supplied by a browser nor a merely readable GM sheet.
        repository.authorize_mutation(principal, str(uuid4()), character_id=ident)
        sheet = repository.visible(principal, ident, str(uuid4()), full=True)
        return {'owner_sub': sheet['owner_sub'], 'campaign_ref': sheet['campaign_ref']}

    configured = replace(settings, development=True, issuer=hub['origin'], jwks_file=jwks)
    membership = HubMembership(hub['origin'], hub['token_file'], development=True)
    auth = {name: {'Authorization': 'Bearer ' + token} for name, token in hub['tokens'].items()}
    try:
        with TestClient(create_app(configured, membership=membership, run_worker=False)) as client:
            def portrait(name, campaign):
                response = client.post('/api/v1/images', headers=auth[name], json={
                    'provider': 'fake-image', 'campaign_ref': campaign,
                    'image': {'type': 'portrait', 'prompt': 'Test portrait', 'width': 64, 'height': 64}})
                assert response.status_code == 202, response.text
                asyncio.run(client.app.state.queue.run_one())
                done = client.get(response.headers['location'], headers=auth[name]).json()
                assert done['status'] == 'done', done
                return '/api/v1/assets/' + done['asset_ids'][0].split('/')[1]

            paths = {campaign: portrait('alice', campaign) for campaign in records}
            other = portrait('admin', hub['campaign'])
            revealed = client.patch(other + '/visibility', headers=auth['admin'], json={
                'operation_id': str(uuid4()), 'expected_version': 1, 'revealed': True})
            assert revealed.status_code == 200
            assert client.get(other, headers=auth['alice']).status_code == 200
            bodies = {campaign: expected_owner(alice, ident) for campaign, ident in records.items()}
            endpoint = '/verify-character-portrait'
            for campaign, path in paths.items():
                response = client.post(path + endpoint, headers=auth['characters'], json=bodies[campaign])
                assert response.status_code == 200, response.text
                assert response.json() == {'asset_ref': 'media:asset/' + path.split('/')[-1], 'valid': True}
                assert response.headers['cache-control'] == 'no-store'
                assert 'owner_sub' not in response.json() and 'url' not in response.json()
            # Dedicated attestation does not grant a machine access to private files.
            assert client.get(paths[None], headers=auth['characters']).status_code == 404
            assert client.get(paths[None] + '/file', headers=auth['characters']).status_code == 404
            assert client.post(other + endpoint, headers=auth['characters'], json=bodies[hub['campaign']]).status_code == 404
            with pytest.raises((LookupError, PermissionError)):
                expected_owner(gm, records[None])
            with pytest.raises((LookupError, PermissionError)):
                expected_owner(gm, records[hub['campaign']])
            wrong_audience = {'Authorization': 'Bearer ' + hub['character_tokens']['alice']}
            assert client.post(paths[None] + endpoint, headers=wrong_audience, json=bodies[None]).status_code == 401
            assert client.post(paths[None] + endpoint, headers=auth['admin'], json=bodies[None]).status_code == 403
            assert client.post(paths[None] + endpoint, headers=auth['table'], json=bodies[None]).status_code == 403
            command('exclude')
            with pytest.raises((LookupError, PermissionError)):
                expected_owner(alice, records[hub['campaign']])
            assert client.post(paths[hub['campaign']] + endpoint, headers=auth['characters'], json=bodies[hub['campaign']]).status_code == 404
            assert client.post(paths[None] + endpoint, headers=auth['characters'], json=bodies[None]).status_code == 200
            command('unallocate_characters')
            assert client.post(paths[hub['campaign']] + endpoint, headers=auth['characters'], json=bodies[hub['campaign']]).status_code == 403
            assert client.post(paths[None] + endpoint, headers=auth['characters'], json=bodies[None]).status_code == 200
            command('revoke_characters')
            assert client.post(paths[None] + endpoint, headers=auth['characters'], json=bodies[None]).status_code == 403
            proc.terminate()
            proc.wait(timeout=10)
            assert client.post(paths[None] + endpoint, headers=auth['characters'], json=bodies[None]).status_code == 503
    finally:
        character_engine.dispose()
