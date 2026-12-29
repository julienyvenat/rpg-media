"""Lecture d'un fichier par un compte présent dans beaucoup de campagnes (YVE-484) : vérifications simultanées, sur des
connexions gardées, avec les mêmes règles d'accès qu'une vérification à la fois."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from rpg_media.core.jobs import JobError
from rpg_media.core.keep_alive import KeepAlive
from rpg_media.core.membership import CampaignNotAllocated, HubMembership
from rpg_media.core.visibility import MEMBERSHIP_CHECKS, AssetVisibility
from .test_storage import png, settings  # noqa: F401  (fixtures)


def principal(count):
    return {'sub': 'user/alice', 'campaigns': {f'campaign/{n}': 'player' for n in range(count)}}


def visibility(membership):
    return AssetVisibility(None, SimpleNamespace(membership=membership))


def test_campaigns_are_checked_together_within_a_bound_and_each_rule_is_kept():
    running, peak, seen = 0, 0, []

    async def membership(actor, campaign):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        seen.append(campaign)
        await asyncio.sleep(0.01)
        running -= 1
        if campaign == 'campaign/3':
            raise CampaignNotAllocated()
        return {'campaign/1': None, 'campaign/2': 'gm'}.get(campaign, 'player')

    source = principal(40)
    actor = asyncio.run(visibility(membership).read_actor(source))
    assert 1 < peak <= MEMBERSHIP_CHECKS and sorted(seen) == sorted(source['campaigns'])
    # Plus membre, rôle changé, campagne non attribuée à media : aucun accès par ces campagnes-là, les autres restent.
    assert list(actor['campaigns']) == [c for c in source['campaigns'] if c not in ('campaign/1', 'campaign/2', 'campaign/3')]
    assert len(source['campaigns']) == 40


def test_one_unavailable_check_refuses_the_whole_read_and_drops_the_others():
    done = []

    async def membership(actor, campaign):
        if campaign == 'campaign/0':
            raise JobError('hub_unavailable')
        await asyncio.sleep(0.05)
        done.append(campaign)
        return 'player'

    async def scenario():
        with pytest.raises(JobError) as error:
            await visibility(membership).read_actor(principal(30))
        assert error.value.code == 'hub_unavailable'
        await asyncio.sleep(0.1)

    asyncio.run(scenario())
    assert done == []


def test_hub_connections_are_kept_between_checks_and_closed_at_shutdown(tmp_path):
    ports = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def do_GET(self):
            ports.append(self.client_address[1])
            body = json.dumps({'ok': True}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    http.daemon_threads = True
    threading.Thread(target=http.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{http.server_port}'
    hub = HubMembership(origin, development=True)
    assert isinstance(hub._transport, KeepAlive)
    mock = httpx.MockTransport(lambda request: httpx.Response(200))
    assert HubMembership(origin, development=True, transport=mock)._transport is mock

    async def scenario():
        for _ in range(3):
            async with httpx.AsyncClient(trust_env=False, transport=hub._transport) as client:
                assert (await client.get(origin + '/x')).status_code == 200
        await hub.close()
        async with httpx.AsyncClient(trust_env=False, transport=hub._transport) as client:
            await client.get(origin + '/x')
        await hub.close()

    try:
        asyncio.run(scenario())
    finally:
        http.shutdown()
        http.server_close()
    assert len(set(ports[:3])) == 1 and ports[3] != ports[0]


def test_reading_one_asset_checks_only_its_campaign_with_the_same_refusals(settings, png):
    """YVE-512 : lire un asset précis ne coûte plus une vérification par campagne du jeton."""
    from fastapi import HTTPException
    from rpg_media.core.storage import AssetStore
    from .test_storage import metadata

    store = AssetStore(settings)
    hidden = store.create(png, **metadata(campaign_ref='campaign/7')).id.removeprefix('asset/')
    revealed = store.create(png, **metadata(campaign_ref='campaign/7', revealed=True)).id.removeprefix('asset/')
    elsewhere = store.create(png, **metadata(campaign_ref='campaign/elsewhere', revealed=True)).id.removeprefix('asset/')
    personal = store.create(png, **metadata(campaign_ref=None, owner_sub='user/alice')).id.removeprefix('asset/')
    seen, answer = [], {}

    async def membership(actor, campaign):
        seen.append(campaign)
        result = answer.get(campaign, 'player')
        if isinstance(result, BaseException):
            raise result
        return result

    reader = AssetVisibility(store, SimpleNamespace(membership=membership))

    def read(ident, count):
        seen.clear()
        try:
            return asyncio.run(reader.get(ident, {**principal(count), 'token_use': 'user'})).id
        except HTTPException as error:
            return error.status_code

    for count in (10, 120):
        assert read(revealed, count) == 'asset/' + revealed and seen == ['campaign/7']
        assert read(hidden, count) == 404 and seen == []
        assert read(elsewhere, count) == 404 and seen == []
        assert read(personal, count) == 'asset/' + personal and seen == []
        assert read(str(uuid4()), count) == 404 and seen == []
    # Plus membre, rôle changé, non attribuée : 404 comme avant ; hub en panne : la lecture est refusée.
    for current in (None, 'gm', CampaignNotAllocated()):
        answer['campaign/7'] = current
        assert read(revealed, 120) == 404 and seen == ['campaign/7']
    answer['campaign/7'] = JobError('hub_unavailable')
    with pytest.raises(JobError):
        asyncio.run(reader.get(revealed, {**principal(120), 'token_use': 'user'}))
    # Asset de préparation : le service de préparation le lit sans le hub ; un service de campagne, jamais.
    prepared = store.create(png, **metadata(campaign_ref=None, owner_sub='service/codex',
                                            generation_parameters={'preparation': True})).id.removeprefix('asset/')
    services = {'sub': 'service/codex', 'token_use': 'service', 'campaigns': {'campaign/7': 'gm'}}
    seen.clear()
    assert asyncio.run(reader.get(prepared, {**services, 'scope': ['media:prepare']})).id == 'asset/' + prepared
    with pytest.raises(HTTPException):
        asyncio.run(reader.get(prepared, {**services, 'sub': 'service/table', 'scope': ['media:read']}))
    assert seen == []
    store.close()
