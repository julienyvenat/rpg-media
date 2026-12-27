"""Lecture d'un fichier par un compte présent dans beaucoup de campagnes (YVE-484) : vérifications simultanées, sur des
connexions gardées, avec les mêmes règles d'accès qu'une vérification à la fois."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from rpg_media.core.jobs import JobError
from rpg_media.core.keep_alive import KeepAlive
from rpg_media.core.membership import CampaignNotAllocated, HubMembership
from rpg_media.core.visibility import MEMBERSHIP_CHECKS, AssetVisibility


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
