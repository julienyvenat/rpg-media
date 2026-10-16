# rpg-media

Service de la plateforme JDR (dossier racine `/home/julieny/rpg-platform`).
Spec validée : [v1](docs/spec-v1.md). Les assets utilisent un fichier de contenu
adressé par SHA-256 et des métadonnées SQLite. `MEDIA_DATA_DIR` et
`MEDIA_DATABASE_URL` définissent leur emplacement ; `var/` reste hors Git.
Une écriture binaire atomique précède l'insertion des métadonnées.

`GET /api/v1/assets/{uuid}` et `/api/v1/assets/{uuid}/file` exigent un JWT
destiné à `rpg-media` avec scope `media:read`. Les fichiers utilisent ETag,
`no-store` et 304 après autorisation courante au hub. L'anonyme et les autres campagnes
ne voient aucun asset privé. Clé publique JWKS et issuer sont configurés,
jamais dérivés du jeton ; l'émetteur dev exige `MEDIA_DEVELOPMENT=true`.
`POST /api/v1/images` et `/api/v1/speech` ainsi que les outils MCP créent
des jobs ; voir [API et configuration](docs/rest.md). Les fournisseurs par
défaut sont `openrouter-image` et `openai-speech` (MP3), avec refus si leur
configuration manque. Les images utilisent un modèle gratuit approuvé par Julien,
défini par campagne ou par opérateur : [politique campagne](docs/campaign-policy.md).
Génération best effort, disponible sans garantie de délai ni de réussite, sans
repli payant. Les fixtures exigent un choix explicite de provider.
Les coûts inconnus restent refusés avant appel, même avec une clé configurée.

La publication ou révocation MJ utilise `PATCH /api/v1/assets/{uuid}/visibility`
et MCP `set_asset_visibility` : [contrat, migration et preuves](docs/visibility.md).

## Installation

```sh
python3.10 -m venv .venv
.venv/bin/pip install -e ".[dev,integration]"
.venv/bin/pytest
.venv/bin/rpg-media serve      # http://127.0.0.1:8000 : /healthz, /api/docs, /mcp
.venv/bin/rpg-media mcp        # MCP en stdio
```

Images et voix : défaut OpenRouter gratuit approuvé, best effort, aucun repli payant. Les listes `MEDIA_OPENROUTER_FREE_IMAGE_MODELS` et `MEDIA_OPENROUTER_FREE_SPEECH_MODELS` vides désactivent les modèles réels concernés. Les campagnes peuvent choisir `image_model` et `speech_model` parmi ces listes.

[Option personnelle OpenRouter](docs/personal-models.md) : clé et financement du compte fournisseur par l'utilisateur, sélection explicite `personal_model_id`, stockage chiffré et comptabilisation USD séparée. Cette option n'engage aucun budget de la plateforme.
