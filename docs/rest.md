# API REST media

Authentification `Authorization: Bearer …`, JWT RS256 audience `rpg-media`,
issuer/JWKS configurés selon le contrat plateforme. Aucun cookie de session.
OpenAPI : `/api/openapi.json`, documentation : `/api/docs`.

`POST /api/v1/images` exige `media:generate` et un objet `image` avec type,
prompt, dimensions, lang en/fr (en par défaut), plus provider, campaign_ref,
universe_ref, style_id et provenance optionnels. Provider par défaut
`openrouter-image`, avec clé et liste de modèles approuvés configurées ; le
modèle est résolu par campagne puis par opérateur. Le champ optionnel `model`
ne peut choisir qu’un modèle de cette liste. Exemple de corps :

```json
{"image":{"type":"portrait","prompt":"Un dragon","width":1024,"height":1024,"lang":"fr"},"campaign_ref":"campaign/demo"}
```

`POST /api/v1/speech` exige `media:generate` et un objet `speech` avec text,
lang, voice_id, character_ref éventuel et format. Provider par défaut
`openrouter-speech`, avec format `mp3` et voix `alloy` par défaut. Exemple minimal :

```json
{"speech":{"text":"Bonjour.","lang":"fr"},"campaign_ref":"campaign/demo"}
```

OpenAI accepte mp3/wav mais son coût inconnu entraîne un refus avant appel.
Les deux routes retournent 202, vue minimale du job et header `Location`.
Un cache hit garde le même ID et revérifie l'appartenance actuelle.

`GET /api/v1/jobs/{uuid}?wait_seconds=0` exige `media:read` : propriétaire
autorisé ou MJ de campagne ; attente optionnelle bornée à 30 secondes.
Retour : id, status, asset_ids ordonnés, error_code, dates UTC, provider,
model et cost_estimate en EUR. Un job vocal terminé expose ses segments
(index, texte, asset_id, URL) uniquement au propriétaire ou au MJ autorisé.
Aucun prompt image, identité interne ni credential dans la réponse.

Les corps de `POST /api/v1/images`, `/speech` et `/sounds` acceptent `priority` (`normal` par défaut, ou
`anticipated` : génération anticipée servie avant les autres, ou `background` : image regénérée après un changement de
style, servie après les autres et jamais pendant une partie sur le PC de calcul ; les deux réservées au service de
préparation `media:prepare`, 403 sinon ; voir [jobs](jobs.md) ; characters obtient aussi `background` par
`/api/v1/character-portraits/restyle`, voir [portraits des personnages](character-portrait-ownership.md)) ; la vue du job la rend (`background` pour une image
seulement : la musique et les portraits animés, au même rang, restent `normal` dans la vue).

`POST /api/v1/assets/art-directions` exige `media:read` et le compte `service/codex` (403 sinon ; direction artistique par
univers, lot 4) : `{"universe_ref": "codex:universe/<slug>", "asset_ids": ["asset/<uuid>", …]}` (500 au plus) rend
`{"items": {"asset/<uuid>": {"revision": 3, "source": "universe", "precision_revision": 2} | null}}`, la révision de la
fiche et de la précision de l'élément avec lesquelles chaque image a été faite (DAU-8 ; `null` : sous la charte commune).
Un asset inconnu ou d'un autre univers est absent de la réponse ; jamais le texte d'une fiche ni d'une précision. Le codex
montre ainsi au créateur les images de son univers au style précédent.
`POST /api/v1/jobs/{uuid}/cancel` exige `media:generate` (CDC « Accès rapide aux tables », lot 5) : le demandeur annule
son job anticipé tant qu'il attend en file (200, `status: failed`, `error_code: cancelled`, réservation rendue). Déjà en
cours ou fait : rendu tel quel. Job ordinaire : 422 `not_cancellable`. Job inconnu ou d'un autre demandeur : 404.

`POST /api/v1/jobs/{uuid}/regenerate` exige `media:generate` (CDC « Messages d'erreur guidés », lot 2, ME-12) :
une image ou une voix de campagne en échec repart en arrière-plan avec la même demande, pour le même propriétaire,
après contrôle du rôle actuel de l'appelant (propriétaire ou MJ de la campagne) **et** du propriétaire, des quotas et
du budget comme une soumission. 202, vue du job et header `Location` ; le job en échec expose alors `regenerated_by`.
Un job abouti ou en cours est rendu tel quel, une regénération déjà en file n'est jamais doublée. Corps facultatif
`{"campaign_ref": "campaign/…"}` : un job d'une autre campagne répond 404 sans rien relancer ; `service/table` doit
toujours le donner (422 sinon). Job sans campagne,
de préparation, de modèle personnel ou délégué : 422 `unsupported_operation` ; job inconnu ou illisible : 404. La
notification « image prête » est le suivi du nouveau job (`GET /api/v1/jobs/{uuid}?wait_seconds=30`).

`service/table` n'a `media:generate` que pour l'import et la diffusion de la présentation, cette regénération et
`PATCH /api/v1/assets/{uuid}/visibility` (révéler l'image dont le MJ a demandé la diffusion publique, jamais cacher :
`revealed: false` lui répond 403) ; toute autre
route de génération lui répond 403.

`GET /api/v1/assets/{uuid}` et `/file` exigent `media:read`. Les métadonnées
n'exposent ni owner_sub, prompt, generation_parameters ou empreinte du job.
Provenance complète préservée, coût explicite et URL relative de fichier.
Métadonnées/jobs : Cache-Control no-store. Fichier : no-store, Vary
Authorization et contrôle d'accès avant 304. Une URL seule ne donne pas accès.

`GET /api/v1/assets` filtre par universe_ref, campaign_ref et type (portrait, scene,
battlemap, cover, map, item, voice, music, animation). Pagination items/total/limit/offset, limit 1..200
(50 par défaut), offset >=0 ; visibilité appliquée en SQL avant total et
pagination. Joueur : ses assets et ceux révélés dans ses campagnes ; MJ :
assets de sa campagne ; service : uniquement campagnes gm explicites.
`revealed=true` (ou `false`) restreint ensuite la liste aux assets révélés (ou non) : le journal de campagne PDF
version joueurs (CDC Exports PDF, lot 2) la demande ainsi, même pour un MJ, pour n'embarquer que les images montrées aux
joueurs. Le filtre ne fait que réduire ce que la visibilité laisse voir.
lang en/fr choisit display_title, avec repli en ; title et provenance
bilingues sont conservés. Les lectures privées utilisent les claims JWT.
`GET /api/v1/styles` utilise le même scope et la même pagination ; filtre
univers/type image (seuls les styles compatibles avec le type), noms localisés
et dimensions. Styles de cartes : voir `image-providers.md`. Les overrides d'univers
remplacent les presets portant le même ID. Aucun template de prompt exposé.

Cartes d'univers déléguées (CDC « Créer un univers par chat », lot 6) : seul
`service/codex` (jeton de service `media:generate` / `media:read`) appelle
`POST /api/v1/universe-maps/jobs` (`owner_sub`, `universe_ref` `codex:universe/…`,
`image`, style `style/world-map` par défaut ; 202), puis
`POST /api/v1/universe-maps/jobs/{id}/status` et
`POST /api/v1/universe-maps/jobs/{id}/assets/{asset}/file` avec le même
`owner_sub` et `universe_ref`. Le job et l'image appartiennent au membre, hors
campagne ; hub vérifié en direct, quotas, budget et modèle approuvé comme pour
toute génération. Une demande identique retrouve le même job.

Bibliothèque libre de droits du pupitre d'ambiance : `GET /api/v1/library` et
`GET /api/v1/library/tracks/{slug}/audio` (`media:read`, sans campagne), voir
[library](library.md).

Murs et portes proposés (CDC « Murs, portes, vision et éclairage », lot 2) : `service/codex` (`media:generate`) appelle
`POST /api/v1/universe-maps/walls` avec `owner_sub`, `universe_ref` et `image_base64` (PNG, JPEG ou WebP de la carte,
16 Mio et 40 Mpx au plus). Réponse synchrone `{walls, candidates, detected: {walls, doors}, width, height, provider,
model}` au format des murs du codex ; aucun job ni asset n'est créé. Seul le PC de calcul local détecte, une
détection à la fois : absent ou éteint 503 `provider_unavailable`, occupé 503 `provider_busy`, serveur à reconstruire
503 `provider_outdated`, réponse du PC invalide 503 `provider_failed`, image illisible 422 `map_image_invalid`. Voir
[GPU local](local-gpu.md#murs-et-portes-proposés-cdc-murs-lot-2).

Jeton détouré d'un portrait (CDC identité des PNJ, ID-12) : `service/codex` (`media:prepare`, hors campagne) appelle
`POST /api/v1/preparation-assets/{id}/token` avec l'id d'une image de préparation de l'univers (jamais une image de
campagne). Réponse 201
`{asset_ref, mime: "image/png", model, token_of}` : un asset de préparation `portrait` de l'univers du portrait, PNG
RGBA de même taille, fournisseur `local-cutout`, coût nul, jamais lisible par une campagne ni un joueur. Une seconde
demande rend le même jeton sans redétourer. Seul le PC de calcul local détoure : absent ou éteint 503
`cutout_unavailable`, serveur à reconstruire 503 `cutout_outdated`, échec du PC 503 `cutout_failed`, réponse qui n'est
pas un PNG transparent de même taille 502 `cutout_invalid` ; asset audio ou image illisible 422 ; id inconnu, illisible
ou de campagne 404. Le créateur remplace
le jeton par son propre fichier avec `POST /api/v1/preparation-assets`. Voir
[GPU local](local-gpu.md#jeton-détouré-dun-portrait-cdc-identité-des-pnj-id-12).

Portrait animé d'une réplique (CDC identité des PNJ v1.2, ID-14) : `POST /api/v1/animations`, réservé à l'autorité de
préparation (`media:generate` + `media:prepare`, hors campagne, `universe_ref` obligatoire ; sinon `forbidden`), corps
`{"animation": {"portrait_asset_id", "voice_asset_id"}, "provider": "default", "universe_ref"}`. Les deux ids (UUID
sans préfixe) désignent une image et un audio de préparation de cet univers (sinon `reference_not_found`) ; une réplique
de plus de 20 s donne `animation_too_long`. Réponse 202, job `animation` (dernière priorité, jamais pendant une partie,
PC éteint : il attend en file). Le contenu du portrait et de l'audio entre dans l'empreinte : la même paire rend le même
job, un portrait ou une réplique refaits en donnent un nouveau. Le job fait donne un asset de préparation `animation`
(`video/webm`, coût nul, `generation_parameters.animation_of = {portrait, voice}` en `media:asset/…`,
`duration_seconds`), lisible par la préparation seulement, jamais par une campagne. Voir
[GPU local](local-gpu.md#portrait-animé-dune-réplique-cdc-identité-des-pnj-v12-id-14).

## Exécution et configuration

Le lifespan démarre un worker exclusif et le ferme proprement. Budget global
et quotas : voir [jobs](jobs.md). Réponse d'erreur conforme plateforme,
request_id corrélé ; codes métier sûrs dans error.details. Quota/budget 429,
hub/fournisseur indisponible 503, permission 403, entrée invalide 422.

Authentification de media auprès du hub (production) : `MEDIA_HUB_SECRET_FILE`
pointe vers un fichier privé (mode 600 ou 400, propriétaire = UID du service,
dossier non lien symbolique sans écriture groupe/autres, mêmes contrôles que
ci-dessous) contenant **uniquement** le secret du client de service `media`
enregistré au hub : 32 à 128 caractères ASCII imprimables, un retour à la ligne
final toléré. Media échange ce secret lui-même (`core/service_token.py`) par
`POST {MEDIA_HUB_ORIGIN}/api/v1/auth/service-token` avec
`{"service":"media","secret":...,"audience":"rpg-hub","scopes":["hub:membership"]}`
(c'est le contrat du hub, voir rpg-hub `docs/service-tokens.md`, et non
`/oauth/token`, réservé au flux navigateur). Le jeton (<= 300 s) est mis en cache
jusqu'à 30 s avant expiration, une seule émission à la fois, puis renouvelé ;
le fichier n'est relu qu'au renouvellement. Après un 401/403 (secret erroné ou
révoqué), aucune nouvelle requête tant que le fichier de secret n'a pas changé
(`st_mtime_ns`, inode, taille, relus à chaque tentative ; seule cette signature
est conservée, jamais le secret) ou que 300 s ne se sont pas écoulées : un
secret corrigé est pris en compte immédiatement et media ne fait pas bloquer
le hub (10 échecs/15 min par service+IP, 30/15 min par IP) pour les autres
services. Après un autre échec (5xx, réseau, réponse invalide), aucune nouvelle
requête pendant 5 s ; pendant tout repli, chaque appel lève une nouvelle
`ServiceTokenError` de même `reason`. Sur 429, le `Retry-After`
du hub est respecté (plafonné à 900 s). Secret absent, vide, trop court/long, ou
fichier trop permissif : aucune requête, générations refusées (`hub_unavailable`).
Le secret n'apparaît ni dans les logs ni dans les erreurs. Si `MEDIA_HUB_SECRET_FILE`
est défini, il l'emporte sur `MEDIA_HUB_TOKEN_FILE` ; sinon le comportement
ci-dessous (jeton fourni, dev/tests) est inchangé. Le serveur MCP
(`RPG_TOKEN_FILE`) est un autre usage, non concerné.

Pour générer, `MEDIA_HUB_TOKEN_FILE` pointe vers un fichier régulier privé
(mode 600 ou 400, propriétaire = UID du processus, dans un dossier non lien
symbolique appartenant à cet UID ou à root, sans écriture groupe/autres),
contenant un jeton machine aud rpg-hub, scope hub:membership. Lecture par
`rpg_kit.secrets` : ouverture non bloquante et contrôle du type, un FIFO est
immédiatement refusé. Il est rechargé à chaque vérification et transmis
uniquement en header à `MEDIA_HUB_ORIGIN` (HTTPS, HTTP loopback seulement en
développement, origine sans chemin, défaut hub.jdr.yvenat.eu) par
`rpg_kit.hub`. Le hub valide son client et les campagnes autorisées. Timeout
5 s, aucun redirect, statut 200 seul, réponse <=16 Kio avec sujet/campagne
concordants (`campaign_ref` `''` = sans campagne, comme le hub), `role`
exigé exactement pour une appartenance active à une campagne. Absence de fichier,
hub indisponible ou format invalide : refus de toute génération, cache inclus.
Le worker revérifie avant chaque appel. Le endpoint hub identity/check sera
fourni par hub04 ; tant qu'il manque, les générations restent refusées.
Les tests injectent un contrôle factice explicite, jamais une autorisation en
production. La rotation du fichier machine relève du lanceur, aucun refresh
ou credential persistant ajouté dans media.

REST et MCP partagent ces défauts. Sans configuration du fournisseur réel,
la génération renvoie `provider_unavailable` ; aucun repli factice. Pour un
test sans réseau, choisir explicitement `provider: "fake-image"`, ou
`provider: "fake-speech"` avec `speech.format: "wav"`. Le format MP3 est
refusé par la fixture vocale, sans conversion implicite.

Saisie vocale : `POST /api/v1/transcriptions` (table seulement, phrase d'un joueur membre, synchrone, audio jamais
conservé, « saturé » en 4 s au plus) : voir [transcription](transcription.md).

Fournisseur local GPU (`local-image`, `local-speech`, `MEDIA_LOCAL_GPU_URL`), champs `voice_design`,
`reference_asset_id`, `reference_text`, `seed`, `emotion` et repli de `provider: "default"` : voir [local-gpu](local-gpu.md).

Registre : fake-image/fake-speech disponibles sur sélection explicite. Images
réelles : `openrouter-image`, clé `OPENROUTER_API_KEY`, liste CSV obligatoire
`MEDIA_OPENROUTER_FREE_IMAGE_MODELS` et défaut `MEDIA_OPENROUTER_IMAGE_MODEL`
(optionnel, premier de la liste sinon). Toute autre sélection réelle est refusée.
Les adaptateurs openai-image/gemini-image restent présents si configurés pour
compatibilité, mais ne sont pas autorisés par la politique image gratuite.
openrouter-speech exige OPENROUTER_API_KEY et MEDIA_OPENROUTER_FREE_SPEECH_MODELS,
avec MEDIA_OPENROUTER_SPEECH_MODEL optionnel. Le catalogue doit publier la sortie speech
et tous les prix à zéro ; la clé doit avoir une limite native zéro. Coût réel contrôlé
via reçu de génération. Liste vide = voix réelles indisponibles, aucun repli payant.

`GET /api/v1/campaigns/{id}/media-policy` exige `media:read` et une appartenance
actuelle. `PATCH` exige `media:generate` et un MJ humain courant ou le joueur
responsable. Corps et règles : [politique campagne](campaign-policy.md).

Modèles personnels images/voix : [association OpenRouter](personal-models.md), choix `personal_model_id` explicite, propriétaire humain seulement, facturation par le fournisseur au compte utilisateur. Défauts gratuits inchangés ; aucune garantie bancaire sur le plafond fournisseur.

Publication MJ : `PATCH /api/v1/assets/{uuid}/visibility`, scope `media:generate`,
version et reçu persistants ; [contrat et preuve hub réelle](visibility.md).
Les lectures de campagne vérifient le hub et cachent tout asset non révélé aux joueurs, même au créateur.

Diagnostic `campaign_not_allocated` : quand le hub répond 403 explicite au contrôle
d'appartenance d'une campagne (client `media` non alloué à cette campagne), media
n'accorde rien via elle, ignore cette campagne et journalise un avertissement
JSON `{"event":"campaign_not_allocated","level":"WARNING","campaign":"<id>"}`
(un par campagne et par lecture ; ni jeton, ni sujet, ni secret). Symptôme côté
utilisateur : 404 sur les assets de cette campagne et listes vides, sans autre
erreur. À vérifier, dans l'ordre : le client de service `media` est-il alloué à
la campagne au hub (ou enregistré avec `--all-campaigns`) ; le jeton machine
porte-t-il bien le scope `hub:membership` (audience `rpg-hub`) ; le client
n'est-il pas désactivé. Les autres échecs hub (5xx, réseau, réponse invalide)
restent des 503 `hub_unavailable`, jamais cet événement.
