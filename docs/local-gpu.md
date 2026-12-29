# Fournisseur local GPU (identité des PNJ, lot 1)

CDC « Identité visuelle et sonore des PNJ » v1.0, exigences ID-6 et ID-7. Les modèles viennent des bancs GTX 1080,
tous en fp32 : Qwen3-TTS 1.7B VoiceDesign pour concevoir une voix et Stable Diffusion 1.5 pour les portraits
(`rpg-platform/docs/banc-gtx1080-2026-11-27.md`), **Fish Speech S1-mini** pour cloner les répliques, avec un marqueur
d'émotion (v1.2, `rpg-platform/docs/banc-identite-gtx1080-2026-12-26.md`, choisi à l'écoute le 28/12/2026 : le fp32
sonne nettement mieux que le fp16). Il remplace Qwen3-TTS 1.7B Base, trop lent pour une nuit (RTF 11,75 contre 3,84).

## Deux fournisseurs, coût 0

| Fournisseur | Modèle déclaré | Usage |
|---|---|---|
| `local-speech` | `qwen3-tts-1.7b-fish-s1-mini` | Conception d'une voix à partir d'une description (Qwen3-TTS), ou clonage d'une voix de référence (Fish Speech). WAV seulement. |
| `local-image` | `flux-2-klein-4b-fp8` | Portraits et autres images aux formats 1024×1024, 1536×1024 et 1024×1536 (FLUX.2 klein 4B distillé, poids fp8, dans ComfyUI). |

Les deux déclarent une borne de coût nulle (EUR) : aucune réservation de budget, quotas habituels.
Ils passent par la file de jobs existante : asynchrones, cache par empreinte, un seul worker.

Configuration de rpg-media :

| Variable | Défaut | Rôle |
|---|---|---|
| `MEDIA_LOCAL_GPU_URL` | absent | Origine du serveur GPU, par ex. `http://pc-gtx1080:8090`. Absente : aucun fournisseur local. |
| `MEDIA_LOCAL_GPU_TIMEOUT` | `600` | Délai d'une génération, en secondes (chargement du modèle compris). |

## Demandes

`speech` accepte cinq champs optionnels, absents de l'empreinte quand ils ne sont pas remplis
(absents, ils ne changent pas l'empreinte ; le nom du modèle, lui, y entre : passer à Fish Speech a changé toutes
les empreintes `local-speech`) :

- `voice_design` : description de la voix (1 000 caractères au plus). Le texte est l'extrait de 10 à 30 s
  qui deviendra la voix de référence ; il n'est jamais découpé (`speech_too_long` au-delà de 1 000 caractères).
- `reference_asset_id` + `reference_text` : voix de référence confirmée (asset `voice` WAV) et sa transcription.
  L'asset doit être lisible par l'appelant, appartenir à la campagne de la demande ou à aucune campagne
  (préparation du Studio, voix du créateur), et l'appelant ne doit être joueur ni de l'une ni de l'autre
  (`reference_not_found` sinon). Le sha256 de la référence entre dans l'empreinte : remplacer la référence
  régénère les répliques.
- `seed` : une graine différente donne une autre candidate (CDC : 3 à 5 voix ou portraits proposés).
- `emotion` : `fear`, `anger` ou `threat`, avec une référence seulement. Les répliques fétiches de peur, de colère et de
  menace sont dites avec le marqueur de Fish Speech `(scared)`, `(angry)` ou `(scornful)`, ceux du banc. Le marqueur
  n'entre pas dans le texte de la réplique (sous-titres, journal) ; l'émotion entre dans l'empreinte.

`image.seed` joue le même rôle pour les portraits. Seuls `local-speech` et `fake-speech` acceptent
`voice_design` ou une référence (`unsupported_operation` sinon) ; `fake-speech` sert aux tests des autres services.

## Choix automatique et repli (`provider: "default"`)

Le choix se fait à la soumission, après un contrôle `GET /health` (5 s au plus) :

| Demande | Serveur local joignable | Serveur local arrêté |
|---|---|---|
| Image | `local-image` | modèle OpenRouter gratuit approuvé (politique de campagne, puis défaut opérateur) |
| Portrait, Cloudflare configuré | `cloudflare-image` tant que le quota du jour le permet, puis `local-image` | `cloudflare-image` tant que le quota le permet, puis `daily_quota_exhausted` jusqu'à 00:00 UTC (jamais OpenRouter) |
| Voix avec `voice_design` | `local-speech` | `provider_unavailable` : la candidate attend le PC (génération nocturne, ID-9) |
| Réplique avec référence | `local-speech` | voix générique, gratuite d'abord : `openrouter-speech` approuvé (MP3), sinon Piper (voix du narrateur, WAV), sinon `openai-speech` si l'opérateur a activé l'option payante (budget) ; sinon `provider_unavailable` et la table applique S-4 |
| Voix sans description ni référence | inchangé : Piper, puis OpenRouter | inchangé |

Une réplique produite en repli perd les champs de clonage et l'émotion (et le `model` local demandé), prend le format du
fournisseur de repli et garde sa propre empreinte : une nouvelle demande, une fois le PC rallumé, produit la
version clonée. Le choix précède la recherche dans le cache : PC éteint, une réplique déjà clonée n'est pas
retrouvée par une nouvelle soumission. Les appelants gardent donc l'`asset_id` obtenu (fiche PNJ du codex)
au lieu de resoumettre. Si le PC s'arrête pendant un job, le job échoue
(`provider_unavailable`) ; la soumission suivante choisit le repli. L'image explicite `provider: "openrouter-image"`
(défaut REST actuel) ne change pas : les appelants qui veulent le GPU local envoient `"default"` ou `"local-image"`.

Ordres de grandeur sur la GTX 1080 : 15 s de voix conçue ≈ 1 min 50, réplique clonée de 6 s ≈ 23 s (un univers
type de 560 répliques ≈ 3 h 35), portrait ≈ 1 min (59 s mesurées en 768×1024), plus le chargement quand le modèle change (Fish Speech : ≈ 2 min). Ce n'est pas du temps réel : les répliques
improvisées en session relèvent de S-4.

## Serveur GPU (`docker/gpu-worker`)

FastAPI, une seule génération à la fois (verrou) et un seul modèle de voix ou d'image en VRAM : passer de la voix à
l'image décharge le modèle précédent. Le verrou sert d'abord la transcription en direct (saisie vocale), puis les autres
demandes dans leur ordre d'arrivée, sans interrompre le calcul en cours. Pas d'authentification : le port ne doit être
joignable que depuis le réseau privé.

Images (YVE-495, choix de Julien du 29/12/2026 après le banc des portraits gratuits du 28/12) : FLUX.2 klein 4B distillé
(4 pas), poids fp8 de BFL, encodeur Qwen3 4B fp8, calcul en fp32 (Pascal), dessinés directement à la taille demandée.
Ils tournent dans un serveur ComfyUI à part (`gpu_worker/flux.py`, Python 3.12, écoute sur 127.0.0.1 seulement), lancé
au premier portrait et arrêté quand la carte passe à la voix, à la musique ou à l'animation. La recette et les poids
(révisions figées) sont ceux du banc : 59 s par portrait 768×1024 encodeur compris, 70 s de chargement, 6,4 Go de VRAM
au pic et 12,7 Go de mémoire vive. Les poids sont lus dans le cache du banc (`/bench-cache`, lu seulement), sinon
téléchargés dans le cache du serveur (~8 Go, licence Apache 2.0 ; le premier portrait peut alors dépasser
`MEDIA_LOCAL_GPU_TIMEOUT` et échouer en `provider_unavailable`, le suivant trouve les poids). Whisper reste chargé à côté,
comme avec SD 1.5 : non mesuré avec FLUX.2 (6,4 Go au pic plus 1,2 Go pour Whisper, sur 8 Go).

| Route | Corps | Réponse |
|---|---|---|
| `GET /health` | — | `{"status":"ok","busy":bool,"models":{...},"memory_used_bytes":int\|null,"memory_total_bytes":int\|null}` (mémoire de la carte via `torch.cuda.mem_get_info()`, `null` sans CUDA ; aucun modèle chargé) |
| `POST /speech` | `{"mode":"design","text","lang","seed","voice_design"}` ou `{"mode":"clone","text","lang","seed","reference_audio" (WAV base64),"reference_text","emotion"}` (`emotion` facultatif) | `audio/wav` |
| `POST /image` | `{"prompt","width","height","seed"}` | `image/png` à la taille demandée |
| `POST /walls` | `{"image"}` (PNG base64, 16 Mio au plus) | `{"lines": [[x0, y0, x1, y1], …]}` en pixels de l'image |
| `POST /cutout` | `{"image"}` (PNG base64, 16 Mio au plus) | `image/png` RGBA de même taille, fond transparent |
| `POST /music` | `{"prompt","seed","bpm"}` | `audio/wav`, boucle de 120 à 160 s ; processus à part, voir [musique générée](music.md) |
| `POST /animate` | `{"image"` (PNG ou JPEG base64, 16 Mio au plus)`,"seconds"` (0 à 60)`}` | `video/webm` VP9 sans son, du portrait qui parle pendant `seconds` ; processus à part, voir plus bas |
| `POST /transcribe` | `{"audio"` (base64, 2 Mio, 30 s au plus)`,"lang","vocabulary","budget_s"}` | `{"text","model"}` ; 503 `saturated` si la phrase ne tient plus dans `budget_s`, 422 `invalid_audio` / `audio_too_long` ; voir [transcription](transcription.md) |
| `POST /transcribe-session` | `{"audio"` (base64, 2 Mio, 90 s au plus)`,"lang","vocabulary"}` | `{"segments":[{"start","text"}],"model"}` : un morceau de séance, transcrit la nuit derrière le direct ; voir [session-transcription](session-transcription.md) |

Erreurs : 422 pour une demande invalide (`invalid_request`, sans recopier l'entrée), 500 `generation_failed` sans le
texte, le prompt ni l'audio (ils peuvent être « MJ seul » ou privés). rpg-media traduit tout échec en `provider_unavailable`, sauf le 409 `loop_not_found` de `/music`.

Lancement sur le PC Windows (Docker Desktop + WSL2, comme le banc) :

```powershell
powershell -ExecutionPolicy Bypass -File .\docker\gpu-worker\start-gpu-worker.ps1
```

Sous Linux : `docker compose -f compose.gpu.yaml up -d --build`. Les modèles (~20 Go) se téléchargent
à la première génération de chaque type et restent dans le volume `hf-cache`.

## Clonage des répliques : Fish Speech S1-mini (identité v1.2)

- **Licence** : code Apache 2.0, poids **CC-BY-NC-SA 4.0** (non commercial, attribution, partage à l'identique des
  modèles dérivés). Usage privé seulement ; à revoir si l'usage s'élargit ou devient commercial.
- **Version** : code `fishaudio/fish-speech` au commit `d3df505`, poids `fishaudio/s1-mini` à la révision `f4b4450`,
  ceux du banc. Ni compilation ni fp16 : sur Pascal, le fp16 ne va pas plus vite et l'écoute l'a jugé moins bon.
- **Poids** : le dépôt Hugging Face est protégé (« gated »). Le serveur lit ceux que le banc d'identité a déjà
  téléchargés, dans le volume `rpg-gpu-bench_hf-cache` du PC monté en lecture seule (`/bench-cache/identite/fish`,
  `GPU_FISH_PATH`) : pas de jeton sur le serveur. Ce volume doit exister (`docker compose` refuse de démarrer sinon) :
  sur un nouveau PC, lancer d'abord le banc d'identité, partie `voix`, ou créer le volume vide et démarrer avec
  `HF_TOKEN` (jeton en lecture d'un compte qui a accepté les conditions) pour télécharger dans `hf-cache`.
- **Carte** : en fp32, Fish Speech prend presque toute la carte (8 032 Mio au pic sur 8 192). Il tourne seul : charger
  la voix décharge Whisper et le modèle d'images, une transcription décharge la voix (la saisie vocale passe toujours
  avant). Les répliques se génèrent donc la nuit, hors séance.
- **Chargement surveillé** : si le modèle de langue ne se charge pas en `GPU_FISH_LOAD_TIMEOUT` secondes (900 par
  défaut) ou si son fil s'arrête, la réplique échoue (`generation_failed`) au lieu de bloquer la carte.
- **Journaux** : Fish Speech écrit le texte de chaque réplique dans ses journaux ; le serveur les coupe (une réplique peut
  être « MJ seul »).

## Murs et portes proposés (CDC Murs, lot 2)

Bouton « Détecter les murs » du Studio du codex (MV-2) : à la demande seulement, coût nul, sur ce PC seulement. Il n'y a
pas de repli distant. La détection échoue proprement (503), avant de décoder l'image, si le PC est absent
(`MEDIA_LOCAL_GPU_URL` vide) ou éteint (`provider_unavailable`), occupé par une voix ou une image (`busy` de `/health`)
ou par une autre détection (`provider_busy`, une seule à la fois), ou si son serveur date d'avant ce lot (`/health` sans
modèle `walls` : `provider_outdated`, reconstruire l'image). Une réponse du PC mal formée ou trop grosse donne
`provider_failed`. Le créateur dessine alors les murs ou réessaie plus tard. Rien n'est enregistré : le codex affiche la proposition, le créateur la corrige puis l'enregistre.

1. rpg-media ramène l'image à 2 048 px de côté au plus (PNG) et l'envoie à `POST /walls`.
2. Le serveur lit la carte par tuiles de 512 px qui se chevauchent avec **M-LSD** (détecteur de segments,
   `lllyasviel/Annotators/mlsd_large_512_fp32.pth`, 6 Mo, Apache 2.0, paquet `controlnet_aux`) et rend tous les
   segments trouvés : murs, mais aussi grille, meubles et lignes fantômes.
3. rpg-media (`rpg_media/core/wall_detection.py`) ne garde que les portions de segments qui longent un vrai contraste
   de l'image floutée (la grille fine s'efface au flou), fusionne les segments alignés (les deux faces d'un mur épais
   donnent un mur), écarte les débris des angles, puis propose une porte fermée dans chaque trou de 1 à 6 % du côté de
   la carte entre deux murs alignés, si au moins un de ces murs est gardé. Un segment à moins de 2° de l'horizontale ou
de la verticale est redressé, sauf si ses extrémités bougeraient trop (un vrai mur incliné garde son angle).

M-LSD (6 Mo) reste chargé à côté du modèle de voix ou d'image : une détection ne décharge rien.

Limites connues (la proposition est toujours corrigée) : M-LSD ne trouve que des **murs droits** (grottes et murs
courbes sont à dessiner), les bords de meubles et de tables sont proposés comme murs, les fenêtres ne sont pas
distinguées. Ordres de grandeur sur le processeur du NAS : 12 à 40 s pour la lecture d'une carte de 2 048 px, 1 à 8 s
de tri ; quelques secondes sur la GTX 1080. Le poids se télécharge à la première détection (volume `hf-cache`).

## Jeton détouré d'un portrait (CDC identité des PNJ, ID-12)

À la confirmation d'un portrait, le codex demande sa version sans fond (`POST /api/v1/preparation-assets/{id}/token`,
voir [REST](rest.md)). rpg-media envoie le portrait en PNG à `POST /cutout` ; le serveur le détoure avec **rembg**
(modèle IS-Net `isnet-general-use`, Apache 2.0, ~180 Mo, téléchargé au premier jeton dans le volume, `/cache/u2net`)
**sur le processeur** : un jeton n'attend pas une voix ou une image qui occupe la carte, et ne la décharge pas. Un
détourage à la fois, quelques secondes. Pas de repli distant ni payant : PC absent ou éteint, le portrait reste sans
jeton (`cutout_unavailable`) ; serveur d'avant ce lot (`/health` sans modèle `cutout`), `cutout_outdated`, reconstruire
l'image.

## Portrait animé d'une réplique (CDC identité des PNJ v1.2, ID-14)

Le codex demande, pour chaque réplique fétiche enregistrée d'un PNJ dont le portrait est confirmé, la vidéo de ce
portrait qui parle pendant la durée de la réplique : job `animation` (`POST /api/v1/animations`, voir [REST](rest.md)).
C'est un travail de nuit, **jamais en direct** : priorité la plus basse, comme la musique (après la génération par lot,
ID-11), il cède la place à toute voix, image ou son en file, n'avance pas pendant une partie (même lecture du hub que la
musique) et, PC éteint, reste en file au lieu d'échouer. Pas de repli distant : sans vidéo, la table montre le portrait
fixe.

rpg-media envoie le portrait et la durée de la réplique (lue dans son audio, 20 s au plus : `animation_too_long`, un calcul lancé ne s'interrompt pas et ne doit pas déborder
longtemps sur une partie qui commence) à
`POST /animate`, jamais le texte ni l'audio. Le serveur décharge son modèle, puis lance **LivePortrait** (code
`KwaiVGI/LivePortrait` au commit `9b294b3`, poids `KlingTeam/LivePortrait` figés, MIT ; détecteur InsightFace réservé à
un usage non commercial, acceptable pour l'usage privé) dans un processus à part (`gpu_worker/animate.py`, Python 3.12
dans `/opt/liveportrait-env`), en demi-précision. LivePortrait anime d'après une vidéo, pas d'après l'audio : la vidéo de
conduite livrée (`d0.mp4`) est jouée en aller-retour jusqu'à la durée de la réplique ; le visage bouge et parle, sans
synchronisation labiale. Sortie : WebM VP9, 720 px de haut au plus (le format que la TV lit déjà pour les effets visuels, y compris dans un
Chromium sans H.264). Un portrait sans visage
détectable (cadrage en pied, créature) fait échouer le job (`provider_unavailable`) : le portrait reste fixe.

Coût mesuré au banc du 26/12 : environ 12 s de calcul par seconde de vidéo, 5,4 Go de VRAM ; une réplique de 6 s
prend un peu plus d'une minute. Un univers type demande plusieurs nuits : ce qui manque garde le portrait fixe. Poids
(~500 Mo) téléchargés à la première animation dans le volume (`/cache/liveportrait`). Serveur d'avant ce lot : 404 sur
`/animate`, le job échoue ; **reconstruire** l'image (`maj-serveur`).

## Transcription (saisie vocale, lot 1)

Whisper `large-v3-turbo` int8 (faster-whisper 1.2.1, CTranslate2 4.9.4, `CT2_CUDA_ALLOCATOR=cuda_malloc_async` comme
au banc) reste chargé à côté du modèle d'images ; avec la voix, les deux se remplacent. Il est chargé au démarrage du
serveur et rechargé après chaque musique. Poids (~1,6 Go) téléchargés au premier démarrage dans le volume `hf-cache`. Serveur d'avant ce lot : 404 sur
`/transcribe`, `transcription_unavailable` côté rpg-media ; **reconstruire** l'image. Contrat complet :
[transcription](transcription.md).

## Tests

- `tests/test_local_gpu.py` : fournisseurs, empreintes, cache, références, repli serveur arrêté (transport simulé).
- `tests/test_gpu_worker.py` : serveur avec un moteur factice (validation, file unique, erreurs opaques, `/walls`,
  tuiles), contrat de bout en bout avec les fournisseurs de rpg-media, Fish Speech simulé (marqueurs d'émotion, poids
  du banc, fil du modèle arrêté au déchargement).
- `tests/test_wall_detection.py` : tri des segments sur une carte de test (grille et fantômes écartés, portes trouvées),
  route déléguée au codex (droits, rien d'enregistré, PC absent, éteint ou occupé).
- `tests/test_music.py`, `tests/test_music_loop.py` : musique générée ([music.md](music.md)).
- `tests/test_transcription.py` : saisie vocale ([transcription.md](transcription.md)).
- `tests/test_portrait_token.py` : un portrait confirmé produit un jeton détouré (PNG transparent de même taille, asset de
  préparation de l'univers), PC absent ou périmé, réponse invalide, droits.

Le moteur réel (`gpu_worker/backend.py`) n'est exécuté que sur le PC : aucun GPU en CI.
