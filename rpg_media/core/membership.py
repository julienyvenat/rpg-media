"""Current hub membership through rpg-kit.

Hub credentials: with ``secret_file`` media obtains and renews its own service tokens (``service_token.py``); otherwise
it reads a deployment-managed machine token file (development/tests). The secret wins when both are given."""
from rpg_kit.hub import AsyncHubClient, HubUnavailable
from rpg_kit.secrets import read_token_file

from .jobs import JobError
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
