# Packaging Docker media

Dockerfile multi-étapes : wheels dans builder, installation hors réseau dans
runtime. La roue vendue `vendor/rpg_kit-0.1.1-py3-none-any.whl` est contrôlée
par `sha256sum -c` puis installée par son chemin exact (`--no-index --no-deps
--force-reinstall`), jamais résolue par son nom. Runtime Python 3.10, utilisateur rpg non root, healthz public,
port 8000 interne. Volume /var/media contient SQLite et blobs ; sauvegarder
ensemble après arrêt du worker. Aucun dossier privé dans le contexte image.

Compose local publie uniquement 127.0.0.1:8001, rootfs en lecture seule,
/tmp temporaire, capacités retirées. Budget 0 EUR et mode dev désactivé.
.env.example ne contient aucun secret ; .env et .local restent hors Git/image.
Clés facultatives via environnement, sans modèle image distant implicite ;
borne inconnue refusée même avec une clé. JWT clients gardent issuer hub.

Copier .env.example vers .env local et adapter MEDIA_UID/MEDIA_GID au
propriétaire du répertoire machine privé. Créer MEDIA_HUB_TOKEN_DIRECTORY
(mode 700), dédié uniquement à hub.token : fichier régulier mode 600 (ou
400), appartenant à ce même UID, comme le répertoire (UID runtime fixé au
build ; contrôlé par `rpg_kit.secrets`, sinon générations refusées). Le répertoire est monté
en lecture seule et doit exister avant le démarrage ; Compose ne le crée pas.
Les UID/modes ne sont pas corrigés automatiquement. Un fichier hub.token
vide permet de vérifier healthz : les générations restent refusées.
Fournir un vrai jeton aud rpg-hub/scope hub:membership lors de l'intégration
hub. L'opérateur renouvelle hub.token par remplacement atomique dans ce
répertoire stable : chaque vérification relit le fichier. Ne pas remplacer
le répertoire monté lui-même ; cela nécessiterait de recréer le conteneur.

```sh
docker compose --env-file .env.example config --quiet
docker compose build
docker compose up -d
curl --fail http://127.0.0.1:8001/healthz
```

Page santé (lot 1, contrat dans rpg-platform `docs/conventions-inter-services.md`) : `/healthz` répond
toujours 200 avec `version` (argument de construction `RPG_VERSION`, `null` sans lui), `started_at` et
`dependencies` (`database` : `SELECT 1` ; `storage` : volume présent et inscriptible, `degraded` sous 5 %
d'espace libre ; `gpu` si `MEDIA_LOCAL_GPU_URL` est posé, `degraded` s'il ne répond pas en 2 s), gardées
10 s (30 s pour le serveur GPU). Avec `X-Sante-Token` égal à `RPG_SANTE_TOKEN` (vide = jamais), la réponse
ajoute `metrics` (`storage`, `jobs`, `gpu`, `ai_providers` par clé de fournisseur, type et partie) et
`GET /healthz/journaux?after=&limit=` rend les 5 000 dernières lignes de log, déjà filtrées, sans les
accès à `/healthz` ; sans le jeton, 404.

Après changement UID/GID, un volume déjà créé doit garder une propriété
compatible ; aucune suppression automatique de données. La validation
build/runtime nécessite les droits du moteur Docker ; des tests Python
ou un config --quiet ne remplacent pas cette preuve.

Override Traefik préparé, réseau externe net-multimedia configurable :
`docker compose -f compose.yaml -f compose.traefik.yaml config --quiet`.
TLS/hostname media configurables, même host ajouté à la protection MCP DNS.
Mise en ligne NAS hors de cette tâche ; aucune exécution de l'override ni
création de réseau effectuée. Intégration hub et base PostgreSQL de production
relèvent des tâches plateforme, sans prétendre qu'un compose local les valide.

## Validation locale — 2026-10-13

L'ajout au groupe Docker était présent dans le compte, mais absent de la
session existante. Un nouveau shell `sg docker` applique ces droits sans
modifier les groupes : moteur Docker **29.4.0**.

```sh
sg docker -c 'docker build -t rpg-media:local .'
sg docker -c 'python3 scripts/docker-smoke.py'
```

Build PASS, image
`sha256:17a4ddf0d177c649c604e2be35e755723530396d226dfad3e567df89b69b8b4b`.
Le script utilise un conteneur et un volume neufs à noms uniques, un port
aléatoire sur 127.0.0.1, puis nettoie uniquement ces ressources. Il vérifie :

- configuration Compose locale et override Traefik : PASS ;
- `/healthz` HTTP 200 et statut attendu, OpenAPI images/voix : PASS ;
- accès anonyme aux assets refusé HTTP 401 : PASS ;
- UID effectif 10001, utilisateur `rpg`, rootfs readonly : PASS ;
- écriture dans le volume, fichier témoin conservé après restart : PASS ;
- HEALTHCHECK Docker `healthy` : PASS.

Le runtime testé est l'image avec les protections du Compose, lancée via
`docker run`. Le Compose est validé syntaxiquement ; l'override Traefik,
les identités hub réelles et les fournisseurs distants ne sont pas lancés.
Le fichier témoin est indépendant de SQLite : aucun contenu de base ni
secret n'est lu. La décision de comptabilisation payante reste ouverte dans
la tâche 09 et n'empêche pas cette preuve de packaging/runtime.
