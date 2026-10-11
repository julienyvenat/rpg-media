# rpg-media

Service de la plateforme JDR (dossier racine `/home/julieny/rpg-platform`).
Spec proposée : [docs/spec-v1.md](docs/spec-v1.md), tâche 01 ; validation des
conventions communes et du contrat d'identité requise avant implémentation.

## Installation

```sh
python3.10 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
.venv/bin/rpg-media serve      # http://127.0.0.1:8000 : /healthz, /api/docs, /mcp
.venv/bin/rpg-media mcp        # MCP en stdio
```
