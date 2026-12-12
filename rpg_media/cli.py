from __future__ import annotations

import argparse


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rpg-media")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="servir l'API REST et le MCP HTTP")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    sub.add_parser("mcp", help="servir les outils MCP en stdio")
    export = sub.add_parser("export-provider-keys", help="rechiffrer les clés OpenRouter de rpg-media pour le hub (migration)")
    export.add_argument("file", help="fichier JSON créé en 0600, jamais écrasé, pour « rpg-hub import-provider-keys »")
    export.add_argument("--old-key-file", required=True, help="ancienne clé Fernet de rpg-media")
    sub.add_parser("purge-local-keys", help="effacer les anciennes clés chiffrées de rpg-media, après l'import dans le hub")
    library = sub.add_parser("library", help="bibliothèque libre de droits du pupitre d'ambiance")
    library.add_argument("action", choices=["fetch"])
    library.add_argument("directory", nargs="?", help="dossier des fichiers (MEDIA_LIBRARY_DIR par défaut)")
    args = parser.parse_args(argv)

    if args.cmd in ("export-provider-keys", "purge-local-keys"):
        from rpg_media.config import Settings
        from rpg_media.core.personal import credential_cipher, export_provider_keys, purge_local_keys
        from rpg_media.core.storage import AssetStore
        store = AssetStore(Settings.from_env())
        try:
            if args.cmd == "purge-local-keys":
                print(f"Purged: {purge_local_keys(store.engine)}")
                return 0
            old, new = credential_cipher(args.old_key_file), credential_cipher()
            if old is None or new is None:
                raise SystemExit("Export failed: old key file or MEDIA_CREDENTIAL_KEY_FILE (hub master key) unusable")
            try:
                report = export_provider_keys(store.engine, old, new, args.file)
            except Exception as error:  # jamais une clé : seulement le type d'erreur (InvalidToken = mauvaise ancienne clé)
                raise SystemExit("Export failed: " + type(error).__name__) from None
            print("Exported: {exported}, conflicts (two different keys, to re-enter in the hub): {conflicts}".format(**report))
        finally:
            store.close()
        return 0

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
    elif args.cmd == "library":
        import os
        from importlib import resources
        from rpg_media.library import load_library
        from rpg_media.library.fetch import fetch
        manifest = os.environ.get("MEDIA_LIBRARY_MANIFEST") or str(resources.files("rpg_media.library") / "library.json")
        load_library(manifest)  # un manifeste invalide ne télécharge rien
        directory = args.directory or os.environ.get("MEDIA_LIBRARY_DIR") or \
            os.path.join(os.environ.get("MEDIA_DATA_DIR", "./var/media"), "library")
        for ident in fetch(manifest, directory):
            print(ident)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
