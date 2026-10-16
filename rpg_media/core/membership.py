"""Current hub membership through rpg-kit, with a deployment-managed machine token file."""
from rpg_kit.hub import AsyncHubClient
from rpg_kit.secrets import read_token_file

from .jobs import JobError


class HubMembership:
    """Media adapter over ``rpg_kit.hub.AsyncHubClient``: any hub failure is ``hub_unavailable``.

    Returns the current campaign role, ``'active'`` for an unscoped active account, or ``None``."""

    def __init__(self, origin="https://hub.jdr.yvenat.eu", token_file=None, *, transport=None, development=False):
        try:
            self.client = AsyncHubClient(origin, lambda: read_token_file(token_file),
                                         development=development, transport=transport)
        except ValueError:
            raise ValueError("Invalid hub origin") from None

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
