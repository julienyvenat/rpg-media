# rpg-media — spécification v1

Statut : proposition du 2026-10-11 alignée sur les contrats plateforme
[conventions](../../docs/conventions-inter-services.md) et
[identité](../../docs/identity-v1.md), validés PASS. Revue indépendante de
cette spec requise avant le développement de la tâche media 02.

## Périmètre et décisions proposées

Service de génération et de conservation des médias de jeu. Les logiciels
utilisent l'API REST ; les agents MJ utilisent MCP. Ces façades passent par
la même couche métier. Aucune interface web autonome en v1.

| Type | Usage | Format proposé |
| --- | --- | --- |
| `portrait` | Personnage ou PNJ | PNG, 1024 × 1024 |
| `scene` | Illustration de la scène | PNG, 1536 × 1024 |
| `battlemap` | Carte tactique vue du dessus | PNG, 1024 × 1024, grille explicite |
| `cover` | Couverture de scénario | PNG, 1024 × 1536 |
| `voice` | Narration ou dialogue | MP3, segments ordonnés |

Les dimensions sont des cibles : chaque fournisseur déclare les formats
supportés. Un format indisponible produit une erreur avant appel payant ;
aucune substitution silencieuse. Pour les battlemaps, la grille est appliquée
localement après génération : `columns`, `rows`, `cell_size_px`, origine
`top-left`. La largeur et la hauteur sont des multiples de la taille de case.
La grille est incluse dans l'empreinte et décrite dans les métadonnées.

Stack du squelette : Python >= 3.10, FastAPI, SQLModel/SQLAlchemy, pytest,
SDK MCP officiel, CLI `rpg-media serve` et `rpg-media mcp`.

## Stockage et identifiants

V1 : disque local pour les fichiers, SQLite pour les métadonnées, jobs et
réservations de budget. SQLAlchemy isole l'accès ; Postgres est une évolution
ultérieure. Le répertoire est configurable par `MEDIA_DATA_DIR` (défaut
`./var/media`), la base par `MEDIA_DATABASE_URL`. Ils ne sont pas versionnés.
Un seul processus de travail en v1 ; pas de lancement multi-worker SQLite.

Identifiants stables préfixés : `asset/<uuid>`, `job/<uuid>`, `style/<slug>`.
Les références externes suivent `service:type/id`, par exemple
`codex:npc/…`, `hub:campaign/…`. Les UUID évitent les collisions et restent
indépendants du titre et de la langue. Les URLs utilisent le suffixe UUID ;
le champ JSON `id` conserve le préfixe.

Deux empreintes SHA-256 distinctes :

- `request_fingerprint` : requête canonique, paramètres effectifs et portée
  d'autorisation ; utilisée pour le cache métier.
- `content_sha256` : octets du fichier ; nom disque
  `blobs/<2 premiers caractères>/<sha256>.<extension validée>`.

Écriture temporaire puis remplacement atomique ; insertion des métadonnées
après succès de l'écriture. Un fichier orphelin est récupérable au nettoyage ;
aucun asset `done` ne référence un fichier partiellement écrit. Les chemins
internes ne sont jamais acceptés en entrée ni exposés dans les réponses.

## Modèle de données

| Entité | Champs |
| --- | --- |
| `Asset` | `id`, `type`, `mime`, `size_bytes`, `content_sha256`, `request_fingerprint`, `universe_ref`, `campaign_ref`, `owner_sub`, `source_ref`, `lang`, `title {en,fr}`, `prompt`, `provider`, `model`, `provider_config_version`, `style_id`, `format`, `grid`, `voice_id`, `cost_amount`, `cost_currency`, `created_at`, `license`, `attribution {en,fr}` |
| `Job` | `id`, `kind` (image/speech), `status`, `owner_sub`, `campaign_ref`, `request_fingerprint`, `request`, `asset_ids`, `error`, `attempts`, `created_at`, `started_at`, `finished_at` |
| `Style` | `id`, `universe_ref`, `name {en,fr}`, `description {en,fr}`, `prompt_template`, `version`, `supported_types` |
| `BudgetReservation` | `id`, `job_id`, `user_sub`, `campaign_ref`, `estimated_amount`, `actual_amount`, `currency`, `status`, `created_at` |

Dates UTC ISO 8601 ; montants décimaux, jamais flottants. Les secrets ne sont
stockés ni dans `request`, ni dans les empreintes, ni dans les logs.
Images et voix acceptent un même objet `provenance` : `source_ref` (référence
inter-services et édition si rules), `license` (chaîne ou null),
`attribution {en,fr}` et `modification_notice {en,fr}`. Cet objet est stocké
tel quel dans Asset et Job, inclus dans leurs réponses et dans l'empreinte.
Sa sérialisation est canonique, sans omission des champs null.
La provenance et l'attribution fournies en entrée sont conservées. Le service
n'invente pas de licence pour un média généré : valeur inconnue explicite.
Les résultats contenant du contenu sous licence conservent son attribution.

## Fournisseurs et couche métier

`core/` contient validation, autorisation, repository, stockage, cache, jobs
et budget. `providers/` contient les adaptateurs ; `api/` et `mcp/` ne
dupliquent aucune règle métier.

- `ImageProvider` : capacités, estimation de coût, génération asynchrone
  vers un résultat binaire typé avec provenance et coût.
- Adaptateurs image : OpenRouter, OpenAI et Gemini. OpenRouter est le choix
  par défaut sous budget nul ; les modèles image-seule utilisent
  `modalities: ["image"]`. Le modèle est configurable, pas codé en dur.
- `SpeechProvider` : capacités, estimation et synthèse ; OpenAI et factice
  en v1. Une voix est sélectionnée par référence personnage/PNJ, fournisseur
  et langue. Une voix non disponible produit une erreur de validation.
- Adaptateurs factices déterministes : mêmes entrées, mêmes octets, coût
  nul, aucun réseau. Ils sont explicitement sélectionnés dans les tests.

Les anciens modules AIGM sont des références de comportement, pas des imports
du nouveau service : `image_generator.py`, `audio_generator.py`,
`llm_config.py`. Le prompt battlemap d'AIGM demande l'absence de grille ;
ici l'image de fond reçoit une grille locale conforme au ticket.

Timeouts et retries sont bornés. Les erreurs sont traduites en codes métier,
sans corps brut de fournisseur ni clé. Une URL distante renvoyée par un
fournisseur est téléchargée par l'adaptateur avec taille, délai et type
bornés ; seuls les octets conservés localement deviennent un asset.

## Jobs, cache et budget

Générer renvoie immédiatement un job durable : `queued → running → done`
ou `failed`. L'acceptation ne bloque jamais un tour de jeu. Le worker réserve
le budget puis appelle le fournisseur hors transaction SQL longue.
Au redémarrage, les jobs restés `running` deviennent `failed` avec
`worker_interrupted` ; aucun nouvel appel facturable automatique.

L'empreinte inclut version de schéma, type, prompt exact, univers, style et
version, langue, format, grille, fournisseur, modèle et paramètres effectifs,
voix et découpage audio, propriétaire, campagne et objet provenance complet
(source, édition, licence, attribution, modifications). Les champs sont sérialisés
dans un ordre déterministe. Le texte n'est pas traduit ni normalisé au point
d'en changer le sens. Le cache ne partage aucun résultat entre propriétaires
ou campagnes. Deux demandes simultanées de même empreinte réutilisent le
même job actif ; un job réussi réutilise les assets existants. Un job échoué
peut être soumis à nouveau explicitement.

Plafond global par défaut : **0 EUR**, fournisseurs gratuits seulement.
La disponibilité et la gratuité sont vérifiées dans les capacités tarifaires
du fournisseur au moment de la demande. Coût inconnu ou conversion manquante
signifie refus ; aucun repli vers un modèle payant. Une offre gratuite
indisponible produit `provider_unavailable`.

Les quotas utilisateur/campagne et réservations sont contrôlés atomiquement
avant appel, afin que des demandes concurrentes ne dépassent pas le plafond.
Le cache ne coûte rien et ne consomme pas un nouveau quota de génération.
Le coût réel réconcilie la réservation. Un résultat ambigu d'appel conserve
sa réservation jusqu'à réconciliation ; aucune relance facturable aveugle.

La synthèse FR/EN découpe aux frontières de phrases selon les limites du
fournisseur. Un job audio expose une liste de segments avec index, texte,
asset et URL, utilisable dans un lecteur navigateur. Tous les segments sont
budgétés avant le premier appel ; un échec produit un job `failed` sans
présenter un audio incomplet comme réussi.

## API REST

Base `/api/v1`, OpenAPI `/api/docs` et `/api/openapi.json`, santé `/healthz`.
`lang=en|fr`, défaut `en`, sélectionne les libellés ; les champs localisés
complets restent `{en,fr}`, explicitement déclarés dans OpenAPI.
`limit` : 1 à 200, défaut 50 ; `offset` >= 0.
Les listes retournent `{items, total, limit, offset}`.

| Méthode et route | Contrat |
| --- | --- |
| `POST /images` | `type`, `prompt`, `universe_ref`, `campaign_ref`, `style_id`, `format`, `grid?`, `provider?`, `model?`, `provenance?`, `lang` ; 202 avec job et `Location` |
| `POST /speech` | `text`, `provenance?`, `campaign_ref`, `voice_id`, `provider?`, `lang` ; 202 avec job et `Location` |
| `GET /jobs/{uuid}` | État et résultats ; `wait_seconds` entier de 0 à 30, défaut 0 ; état courant rendu à expiration |
| `GET /assets/{uuid}` | Métadonnées et URL stable du fichier |
| `GET /assets` | Filtres `universe_ref`, `campaign_ref`, `type`, pagination |
| `GET /assets/{uuid}/file` | Fichier autorisé, ETag = SHA-256, requête conditionnelle et 304 ; audio avec support des ranges |
| `GET /styles` | Styles accessibles, filtre univers et type, pagination |

URLs stables mais protégées : `Cache-Control: private, max-age=3600`, jamais
de cache public pour les assets privés. L'autorisation précède le traitement
conditionnel et les réponses de fichiers. Les interfaces navigateur utilisent
une session locale de la façade consommatrice et son proxy serveur, selon le
SSO par redirection hub du contrat plateforme ; aucun JWT dans l'URL.

Enveloppe d'erreur commune :
`{error: {code, message, details}, request_id}` ; details est une liste.
Codes HTTP : 401 identité
absente/invalide, 403 portée insuffisante, 404 ressource absente ou invisible,
422 requête invalide, 429 quota/budget, 503 fournisseur indisponible.
Un échec différé de fournisseur figure dans le job `failed`.

## Identité et autorisation

JWT RS256, typ `at+jwt`, audience unique `rpg-media`, issuer hub configuré,
JWKS public de confiance, claims obligatoires `sub`, `roles`, `campaigns`,
`scope`, `token_use`, `iss`, `aud`, `iat`, `nbf`, `exp`, `jti` UUID.
Durée maximale 15 min utilisateur et 5 min service. Scopes : `media:read`
pour listes/jobs/assets/styles, `media:generate` pour images/voix.
Émetteur dev explicitement activé hors production, référence JWT copiée
depuis la plateforme, sans dépendance à une bibliothèque commune.

L'identité vient du jeton vérifié, jamais d'un `owner_sub` fourni par le client.
Un utilisateur accède à ses assets dans ses campagnes ; un MJ aux assets de
sa campagne selon les règles du contrat commun. Un joueur ne voit que ses
assets et les assets explicitement révélés à sa campagne ; révélation
enregistrée dans les métadonnées, jamais déduite du seul lien à une campagne.
Un service doit avoir la
portée de génération ou lecture et une campagne autorisée explicite. Les
listes, jobs, fichiers et cache appliquent ces contrôles. Aucun accès privé
anonyme.

Pour toute génération, l'appartenance actuelle à la campagne est vérifiée
auprès du hub avant réservation de budget et appel fournisseur ; hub
indisponible implique refus, même sur une demande susceptible de cache hit.
Les tests d'intégration couvrent l'exclusion et l'indisponibilité du hub.
Le transport stdio utilise un fichier privé `RPG_TOKEN_FILE`
relu et vérifié avant chaque appel protégé,
jamais une exemption d'autorisation.

## MCP et cohérence

Streamable HTTP sur `/mcp`, stdio via `rpg-media mcp`. Outils :

- `generate_image` : mêmes paramètres que REST ; demander un portrait, une
  scène, une couverture ou une battlemap quand le MJ en a besoin ; retourne
  un job, avec fournisseur et estimation de coût.
- `generate_speech` : narrer un texte ou faire parler un PNJ, langue et voix
  explicites ; retourne un job, soumis au même budget.
- `get_job` : consulter ou attendre au plus 30 secondes, sans bloquer le tour.
- `get_asset` : obtenir métadonnées, segments et URL autorisée.
- `list_styles` : choisir un style d'univers et un format compatible.

Les descriptions précisent que gratuité et disponibilité ne sont pas
garanties. Les outils ne retournent pas de base64 volumineux. Les erreurs,
identifiants, données, attribution et autorisations concordent avec REST.
`service_info` du squelette est conservé.

## Validation et phases

1. Tâche 01 : alignement conventions/identité, puis revue indépendante PASS.
2. Tâche 02 : configuration, modèle Asset, stockage atomique, URLs et cache HTTP.
3. Tâche 03 : adaptateurs image et factice, styles et grille.
4. Tâche 04 : jobs persistants, déduplication, quotas et réservations atomiques.
5. Tâche 05 : voix FR/EN, segmentation, cache et budget communs.
6. Tâche 06 : REST, identité et OpenAPI.
7. Tâche 07 : MCP et tests de cohérence REST/MCP.
8. Tâche 08 : image Docker, volume persistant et santé, sans déploiement.
9. Tâche 09 : revue finale indépendante contre l'objectif par l'Architecte.

Tests sans réseau : stockage/relecture, absence de chemin arbitraire, MIME,
conservation de provenance sur cache hit, demandes identiques sauf source
ou attribution produisant des métadonnées distinctes (mêmes octets disque
possibles par content_sha256),
empreintes et paramètres, déduplication concurrente, plafond zéro et coût
inconnu, erreurs sans secrets, reprise après interruption, découpage audio,
grille exacte, isolation des campagnes et cohérence REST/MCP. Les tests du
squelette doivent continuer à passer. Aucun appel fournisseur réel en CI.

## Questions ouvertes et hors v1

Prérequis techniques : conventions plateforme 01 et contrat identité 02
validés PASS ; adoption par l'implémentation contrôlée dans les tâches 02–07.
Le job historique `factory/001-openrouter-free-images` mentionné par le ticket
n'est pas présent dans le répertoire factory d'AIGM consulté ; les modules
sources disponibles sont repris comme références.

Aucune décision propre à Julien n'est nécessaire pour cette proposition de
stockage local : les arbitrages SSO et identité appartiennent au ticket
plateforme 02. La revue peut demander de les compléter avant PASS.

Hors v1 : UI de gestion, vidéo, musique, clonage vocal, retouche d'images,
stockage S3, Postgres opérationnel, workers distribués, publication ou
suppression à distance, déploiement et DNS. Les données persistantes devront
être sauvegardées avec la base et les fichiers ensemble.

## Décision image campagne — 2026-10-14

Les modèles image réels sont les modèles gratuits OpenRouter approuvés par
Julien dans une liste opérateur explicite ; aucun repli payant. Le MJ courant
ou un joueur responsable désigné définit le modèle par défaut de la campagne.
Liste vide : refus sûr. Génération best effort, sans garantie de disponibilité
ni de délai ; modèle figé au job et preuve de prix nuls au catalogue courant
avant génération. REST et MCP partagent la politique et les contrôles hub.
Voir [contrat détaillé](campaign-policy.md). La voix reste dans son périmètre
antérieur en attendant une décision spécifique.

Modèles personnels images/voix : [association OpenRouter](personal-models.md), choix `personal_model_id` explicite, propriétaire humain seulement, facturation par le fournisseur au compte utilisateur. Défauts gratuits inchangés ; aucune garantie bancaire sur le plafond fournisseur.
