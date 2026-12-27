"""Current hub membership through rpg-kit.

Hub credentials: with ``secret_file`` media obtains and renews its own service tokens (``service_token.py``); otherwise
it reads a deployment-managed machine token file (development/tests). The secret wins when both are given."""
import inspect

import httpx
from rpg_kit.hub import AsyncHubClient, HubUnavailable
from rpg_kit.secrets import read_token_file

from .jobs import JobError
from .keep_alive import KeepAlive
from .observability import current_request_id
from .service_token import ServiceTokenProvider


class CampaignNotAllocated(JobError):
    """The hub answered an explicit HTTP 403 to a campaign-scoped check: ``media`` is not allocated on that campaign.

    Still a ``JobError('hub_unavailable')`` (fail closed) for every caller; only ``AssetVisibility.read_actor`` looks at
    it, to drop that one campaign (no access through it, never a grant). Raised only for status 403 with a service token
    already obtained: token-provider failures (including a 401/403 on ``/auth/service-token``), 401, 429, 5xx, network
    errors and invalid answers stay plain ``hub_unavailable``."""

    def __init__(self):
        super().__init__("hub_unavailable")


class HubMembership:
    """Media adapter over ``rpg_kit.hub.AsyncHubClient``: any hub failure is ``hub_unavailable``.

    Returns the current campaign role, ``'active'`` for an unscoped active account, or ``None``."""

    def __init__(self, origin="https://hub.jdr.yvenat.eu", token_file=None, *, secret_file=None, transport=None, development=False):
        self.provider = None
        transport = transport if transport is not None else KeepAlive()
        try:
            self.client = AsyncHubClient(origin, self._token, development=development, transport=transport)
        except ValueError:
            raise ValueError("Invalid hub origin") from None
        self._token_file = token_file
        self._transport = transport
        if secret_file:
            self.provider = ServiceTokenProvider(self.client.origin, secret_file, transport=transport)

    def _token(self):
        if self.provider is not None:
            return self.provider()
        return read_token_file(self._token_file)

    async def __call__(self, principal, campaign):
        try:
            # rpg-kit sends and expects campaign_ref '' for "no campaign", as the hub answers; without an id it makes one.
            membership = await self.client.check(principal["sub"], campaign or "", request_id=current_request_id())
        except HubUnavailable as error:
            if campaign and error.reason == "hub_forbidden":
                raise CampaignNotAllocated() from None
            raise JobError("hub_unavailable") from None
        except Exception:
            # HubUnavailable.reason (hub_forbidden, token_insecure...) is not exposed to clients.
            raise JobError("hub_unavailable") from None
        if not membership.active:
            return None
        return membership.role if campaign else "active"

    async def close(self):
        """Arrêt du service : ferme les connexions gardées vers le hub."""
        if isinstance(self._transport, KeepAlive):
            await self._transport.shut()

    async def _service_post(self, path, body):
        """Appel de service à service vers le hub, avec le jeton machine `hub:membership`."""
        token = self._token()
        if inspect.isawaitable(token):
            token = await token
        async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False,
                                     transport=self._transport) as client:
            return await client.post(self.client.origin + path, json=body, headers={'Authorization': 'Bearer ' + token})

    async def member_key(self, owner_sub):
        """FIP-9, FIP-24 : texte chiffré de la clé OpenRouter que le membre a choisie pour ses images et voix, lu dans le
        hub au moment de l'usage (clé supprimée ou plus choisie : ``personal_key_missing``). Jamais la clé en clair."""
        try:
            response = await self._service_post('/api/v1/ai-providers/credential',
                                                 {'user_id': owner_sub, 'kind': 'openrouter', 'purpose': 'media'})
            if response.status_code in (403, 404):
                raise JobError('personal_key_missing')
            response.raise_for_status()
            ciphertext = response.json().get('ciphertext')
        except JobError:
            raise
        except Exception:
            raise JobError('hub_unavailable') from None
        if not isinstance(ciphertext, str) or not ciphertext:
            raise JobError('hub_unavailable')
        return ciphertext

    async def transcription_key(self, player_sub, campaign_ref, model, estimate_usd):
        """Saisie vocale, lot 3 (SV-5) : la clé OpenRouter du joueur qui parle (texte chiffré) et la réservation de
        l'estimation sous ses plafonds par séance et par mois, faite par le hub avant tout envoi. Pas de clé choisie pour
        ses médias : ``external_key_missing`` ; plafond : ``external_cap_reached`` ; sinon ``external_unavailable``."""
        try:
            response = await self._service_post('/api/v1/ai-providers/credential', {
                'user_id': player_sub, 'kind': 'openrouter', 'purpose': 'transcription', 'campaign_id': campaign_ref,
                'model': model, 'estimate_usd': float(estimate_usd)})
            if response.status_code == 404:
                raise JobError('external_key_missing')
            if response.status_code == 409:
                raise JobError('external_cap_reached')
            response.raise_for_status()
            data = response.json()
            ciphertext, reservation = data.get('ciphertext'), data.get('reservation')
        except JobError:
            raise
        except Exception:
            # 403 : clé pas cochée pour ses médias, plus membre, aucune séance ouverte ; hub injoignable.
            raise JobError('external_unavailable') from None
        if not isinstance(ciphertext, str) or not ciphertext or not isinstance(reservation, str) or not reservation:
            raise JobError('external_unavailable')
        return ciphertext, reservation

    async def settle_transcription(self, reservation, cost_usd):
        """Le coût renvoyé par OpenRouter remplace l'estimation (FIP-16) ; un échec laisse l'estimation comptée."""
        response = await self._service_post('/api/v1/ai-providers/usage', {
            'reservation': reservation, 'input_tokens': 0, 'output_tokens': 0, 'cost_usd': float(cost_usd)})
        response.raise_for_status()
