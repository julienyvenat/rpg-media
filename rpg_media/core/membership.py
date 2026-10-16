"""Current hub membership, with a deployment-managed machine token file."""
import json
import os
from pathlib import Path
import stat
from urllib.parse import urlsplit

import httpx

from .jobs import JobError


class HubMembership:
    def __init__(self, origin="https://hub.jdr.yvenat.eu", token_file=None, *, transport=None, development=False):
        url=urlsplit(origin)
        loopback = development and url.scheme == 'http' and url.hostname in ('localhost','127.0.0.1','::1')
        if (url.scheme != 'https' and not loopback) or not url.hostname or url.username or url.password or url.path or url.query or url.fragment:
            raise ValueError("Invalid hub origin")
        self.origin,self.token_file,self.transport=origin,Path(token_file) if token_file else None,transport

    async def __call__(self, principal, campaign):
        try:
            if self.token_file is None:
                raise JobError("hub_unavailable")
            fd=os.open(self.token_file,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
            with os.fdopen(fd,"rb") as file:
                info=os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_mode&0o077:
                    raise JobError("hub_unavailable")
                content=file.read(16385)
            token=content.decode().strip()
            if not token or len(content)>16384 or any(ch.isspace() for ch in token):
                raise JobError("hub_unavailable")
            params={"subject":principal["sub"]}
            if campaign is not None:
                params["campaign_ref"]=campaign
            async with httpx.AsyncClient(timeout=5,follow_redirects=False,trust_env=False,transport=self.transport) as client:
                async with client.stream("GET",self.origin+"/api/v1/identity/check",params=params,
                                         headers={"Authorization":"Bearer "+token}) as response:
                    if response.status_code!=200:
                        raise JobError("hub_unavailable")
                    data=bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data)>65536:
                            raise JobError("hub_unavailable")
            body=json.loads(data)
            if (not isinstance(body,dict) or body.get("subject")!=principal["sub"]
                    or body.get("campaign_ref")!=campaign or type(body.get("active")) is not bool
                    or body.get("role") not in (None,"gm","player")):
                raise JobError("hub_unavailable")
            if not body["active"]:
                return None
            return body["role"] if campaign else "active"
        except JobError:
            raise
        except Exception:
            raise JobError("hub_unavailable") from None
