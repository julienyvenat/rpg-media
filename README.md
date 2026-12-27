# rpg-media

[![tests](https://github.com/julienyvenat/rpg-media/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/julienyvenat/rpg-media/actions/workflows/tests.yml) [![verifications](https://github.com/julienyvenat/rpg-media/actions/workflows/verifications.yml/badge.svg?branch=main)](https://github.com/julienyvenat/rpg-media/actions/workflows/verifications.yml)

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
Le service characters vérifie la propriété de ses portraits via le
[contrat serveur dédié](docs/character-portrait-ownership.md).
La préparation du scénario (Studio, hors campagne : scope de service `media:prepare`) et les banques de sons
(catalogue de l'opérateur, Freesound, avec licence et attribution) : [préparation](docs/preparation.md).
Voix et portraits des PNJ sur le PC GTX 1080 dédié (`local-speech`, `local-image`, coût 0, repli OpenAI / OpenRouter) :
[fournisseur local GPU](docs/local-gpu.md).
Musique sur mesure générée sur le même PC (`local-music`, ACE-Step 1.5, boucles de 2 min à 2 min 40 sans coupure, 2 ou 3
versions, à la préparation seulement, jamais pendant une partie) : [musique générée](docs/music.md).
Bibliothèque libre de droits du pupitre d'ambiance (musiques et bruitages par ambiance et style, licence vérifiée
piste par piste, embarquée dans l'image ; hors Docker : `rpg-media library fetch`) : [bibliothèque](docs/library.md) ;
Deezer et Music Assistant : [vérification des sources](docs/verification-sources.md).

## Installation

```sh
python3.12 -m venv .venv      # 3.11 au minimum
.venv/bin/pip install -e ".[dev,integration]"
echo "1cba45d139ae7a4abb571dd66b20755260de1303f5260f0f0e3c799684e835b1  vendor/rpg_kit-0.1.1-py3-none-any.whl" | sha256sum -c -
.venv/bin/pip install --no-index --no-deps --force-reinstall vendor/rpg_kit-0.1.1-py3-none-any.whl
.venv/bin/pytest      # les 4 tests « vrai hub » exigent les dépôts frères ../rpg-hub et ../rpg-characters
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

Comportements changés par la migration vers rpg-kit (codes et messages
d'erreur visibles des clients inchangés : 401, 403, 503 `service_unavailable`
avec détail `hub_unavailable`), hors correction ci-dessous :

- **Correction** : le contrôle « compte actif » sans campagne (générations ou
  modèles personnels hors campagne) comparait le `campaign_ref: ''` du hub à
  `None` et échouait toujours en `hub_unavailable` (503) ; il aboutit désormais.
- JWKS : rafraîchissement **seulement** pour un jeton bien formé au `kid`
  inconnu (avant : sur tout échec de vérification, jeton expiré compris), au
  plus un téléchargement par 30 s ; TTL strict de 300 s compté depuis le début
  du téléchargement ; document JWKS contrôlé en entier (`kid` distincts, aucune
  partie privée) ; statut 200 seul, réponse compressée refusée. En
  développement, `MEDIA_JWKS_URL` peut être en HTTP vers `localhost`,
  `127.0.0.1` ou `::1` (avant : HTTPS exigé même en développement). Le
  transport HTTP et l'horloge du vérificateur sont injectables (tests).
- `MEDIA_HUB_SECRET_FILE` (nouveau) : secret du client de service `media` du hub
  (fichier privé 600, un secret de 32 à 128 caractères ASCII). Media obtient et
  renouvelle seul ses jetons de service (aud rpg-hub, scope hub:membership) ;
  il l'emporte sur `MEDIA_HUB_TOKEN_FILE`, conservé pour dev/tests. Après un 401/403
  du hub, pas de nouvelle requête avant réécriture du fichier ou 300 s (5 s pour
  les autres échecs). Détails dans
  [docs/rest.md](docs/rest.md).
- Fichiers de jeton (`RPG_TOKEN_FILE`, `MEDIA_HUB_TOKEN_FILE`) : propriétaire =
  UID du processus, mode 600 ou 400, dossier contenant non lien symbolique,
  appartenant à cet UID ou à root et sans écriture groupe/autres ; chemins avec
  composant `.`, `..` ou vide refusés ; jeton ASCII sans espace interne.
- identity-check hub : réponse bornée à 16 Kio (avant 64 Kio), `role` exigé
  exactement pour une appartenance active à une campagne (une réponse active
  sans rôle donnait avant un refus 403, maintenant `hub_unavailable` 503),
  `X-Request-ID` UUID neuf envoyé. La cause rpg-kit (`hub_forbidden`,
  `token_insecure`…) n'est pas exposée.

Images et voix : défaut OpenRouter gratuit approuvé, best effort, aucun repli payant. Les listes `MEDIA_OPENROUTER_FREE_IMAGE_MODELS` et `MEDIA_OPENROUTER_FREE_SPEECH_MODELS` vides désactivent les modèles réels concernés. Les campagnes peuvent choisir `image_model` et `speech_model` parmi ces listes.

[Option personnelle OpenRouter](docs/personal-models.md) : clé et financement du compte fournisseur par l'utilisateur, sélection explicite `personal_model_id`, stockage chiffré et comptabilisation USD séparée. Cette option n'engage aucun budget de la plateforme.
