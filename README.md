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
echo "f61960b7f0393721087d67074f41002c3f7770ec6dee3490384002ec7b16dfc9  vendor/rpg_kit-0.1.0-py3-none-any.whl" | sha256sum -c -
.venv/bin/pip install --no-index --no-deps --force-reinstall vendor/rpg_kit-0.1.0-py3-none-any.whl
.venv/bin/pytest
.venv/bin/rpg-media serve      # http://127.0.0.1:8000 : /healthz, /api/docs, /mcp
.venv/bin/rpg-media mcp        # MCP en stdio
```

## Identité et hub

La vérification d'identité vient de la bibliothèque partagée
[rpg-kit](../rpg-kit/README.md) (`rpg_kit.identity`, cache JWKS `rpg_kit.jwks`,
client identity-check `rpg_kit.hub`, lecture des fichiers de jeton
`rpg_kit.secrets`). Media garde ses dépendances FastAPI, scopes par route,
politiques d'accès et de visibilité, codes d'erreur et logs. La roue est vendue
dans `vendor/` et épinglée par sha256 ; `rpg-kit` n'est **jamais** déclaré dans
les dépendances de `pyproject.toml` (nom libre sur PyPI : risque de confusion de
dépendances). Après `pip install -e`, installer la roue par son chemin exact
comme ci-dessus ; `tests/test_rpg_kit_origin.py` vérifie que la distribution
installée est exactement cette roue. Mise à jour : `../rpg-kit/scripts/vendor.sh
.` (nouvelle version de rpg-kit), puis reporter le sha256 dans le README, le
Dockerfile et ce test.

Images et voix : défaut OpenRouter gratuit approuvé, best effort, aucun repli payant. Les listes `MEDIA_OPENROUTER_FREE_IMAGE_MODELS` et `MEDIA_OPENROUTER_FREE_SPEECH_MODELS` vides désactivent les modèles réels concernés. Les campagnes peuvent choisir `image_model` et `speech_model` parmi ces listes.

[Option personnelle OpenRouter](docs/personal-models.md) : clé et financement du compte fournisseur par l'utilisateur, sélection explicite `personal_model_id`, stockage chiffré et comptabilisation USD séparée. Cette option n'engage aucun budget de la plateforme.
