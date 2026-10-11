from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings
from starlette.routing import Route

from rpg_media.mcp.server import create_mcp


def create_app() -> FastAPI:
    mcp = create_mcp()
    allowed_hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*"]
    allowed_hosts.extend(h.strip() for h in os.environ.get("MEDIA_ALLOWED_HOSTS", "").split(",") if h.strip())
    mcp_app = mcp.streamable_http_app(json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts,
            allowed_origins=["http://localhost:*", "http://127.0.0.1:*"]))

    @asynccontextmanager
    async def lifespan(app):
        async with mcp_app.router.lifespan_context(mcp_app):
            yield

    app = FastAPI(title="rpg-media", version="0.1.0", docs_url="/api/docs", redoc_url=None,
                  openapi_url="/api/openapi.json", lifespan=lifespan)
    app.state.mcp = mcp

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok", "service": "rpg-media"}

    app.router.routes.append(Route("/mcp", endpoint=mcp_app, methods=["GET", "POST", "DELETE"]))
    return app
