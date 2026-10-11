from __future__ import annotations

import argparse


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rpg-media")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="servir l'API REST et le MCP HTTP")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    sub.add_parser("mcp", help="servir les outils MCP en stdio")
    args = parser.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn
        from rpg_media.api.app import create_app
        from rpg_media.core.observability import LOG_CONFIG
        uvicorn.run(create_app(), host=args.host, port=args.port, log_config=LOG_CONFIG, access_log=False)
    elif args.cmd == "mcp":
        from rpg_media.api.app import create_app
        from rpg_media.mcp.server import create_mcp
        app=create_app(run_worker=False)
        create_mcp(app.state.queue,app.state.store,app.state.identity,transport='stdio').run('stdio')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
