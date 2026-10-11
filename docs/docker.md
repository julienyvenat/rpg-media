# Packaging Docker media

Dockerfile multi-étapes : wheels dans builder, installation hors réseau dans
runtime. Runtime Python 3.10, utilisateur rpg non root, healthz public,
port 8000 interne. Volume /var/media contient SQLite et blobs ; sauvegarder
ensemble après arrêt du worker. Aucun dossier privé dans le contexte image.

Compose local publie uniquement 127.0.0.1:8001, rootfs en lecture seule,
/tmp temporaire, capacités retirées. Budget 0 EUR et mode dev désactivé.
.env.example ne contient aucun secret ; .env et .local restent hors Git/image.
Clés facultatives via environnement, sans modèle image distant implicite ;
borne inconnue refusée même avec une clé. JWT clients gardent issuer hub.

Copier .env.example vers .env local et adapter MEDIA_UID/MEDIA_GID au
propriétaire du répertoire machine privé. Créer MEDIA_HUB_TOKEN_DIRECTORY
(mode 700), dédié uniquement à hub.token : fichier régulier mode 600,
lisible par ce même UID (UID runtime fixé au build). Le répertoire est monté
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
