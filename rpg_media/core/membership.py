"""Current hub membership through rpg-kit.

Hub credentials: with ``secret_file`` media obtains and renews its own service tokens (``service_token.py``); otherwise
it reads a deployment-managed machine token file (development/tests). The secret wins when both are given."""
from rpg_kit.hub import AsyncHubClient
from rpg_kit.secrets import read_token_file

from .jobs import JobError
from .service_token import ServiceTokenProvider


class HubMembership:
    """Media adapter over ``rpg_kit.hub.AsyncHubClient``: any hub failure is ``hub_unavailable``.

    Returns the current campaign role, ``'active'`` for an unscoped active account, or ``None``."""

    def __init__(self, origin="https://hub.jdr.yvenat.eu", token_file=None, *, secret_file=None, transport=None, development=False):
        self.provider = None
        try:
            self.client = AsyncHubClient(origin, self._token, development=development, transport=transport)
        except ValueError:
            raise ValueError("Invalid hub origin") from None
        self._token_file = token_file
        if secret_file:
            self.provider = ServiceTokenProvider(self.client.origin, secret_file, transport=transport)

    def _token(self):
        if self.provider is not None:
            return self.provider()
        return read_token_file(self._token_file)

    async def __call__(self, principal, campaign):
        try:
            # rpg-kit sends and expects campaign_ref '' for "no campaign", as the hub answers.
            membership = await self.client.check(principal["sub"], campaign or "")
        except Exception:
            # HubUnavailable.reason (hub_forbidden, token_insecure...) is not exposed to clients.
            raise JobError("hub_unavailable") from None
        if not membership.active:
            return None
        return membership.role if campaign else "active"
