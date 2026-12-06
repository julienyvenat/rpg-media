# Fournisseur local GPU (identité des PNJ, lot 1)

CDC « Identité visuelle et sonore des PNJ » v1.0, exigences ID-6 et ID-7. Les modèles viennent du banc GTX 1080
(`rpg-platform/docs/banc-gtx1080-2026-11-27.md`) : Qwen3-TTS 1.7B VoiceDesign et 1.7B Base pour les voix,
Stable Diffusion 1.5 pour les portraits, tous en fp32.

## Deux fournisseurs, coût 0

| Fournisseur | Modèle déclaré | Usage |
|---|---|---|
| `local-speech` | `qwen3-tts-1.7b` | Conception d'une voix à partir d'une description, ou clonage d'une voix de référence. WAV seulement. |
| `local-image` | `stable-diffusion-v1-5` | Portraits et autres images aux formats 1024×1024, 1536×1024 et 1024×1536. |

Les deux déclarent une borne de coût nulle (EUR) : aucune réservation de budget, quotas habituels.
Ils passent par la file de jobs existante : asynchrones, cache par empreinte, un seul worker.

Configuration de rpg-media :

| Variable | Défaut | Rôle |
|---|---|---|
| `MEDIA_LOCAL_GPU_URL` | absent | Origine du serveur GPU, par ex. `http://pc-gtx1080:8090`. Absente : aucun fournisseur local. |
| `MEDIA_LOCAL_GPU_TIMEOUT` | `600` | Délai d'une génération, en secondes (chargement du modèle compris). |

## Demandes

`speech` accepte quatre champs optionnels, absents de l'empreinte quand ils ne sont pas remplis
(les empreintes des jobs existants ne changent pas) :

- `voice_design` : description de la voix (1 000 caractères au plus). Le texte est l'extrait de 10 à 30 s
  qui deviendra la voix de référence ; il n'est jamais découpé (`speech_too_long` au-delà de 1 000 caractères).
- `reference_asset_id` + `reference_text` : voix de référence confirmée (asset `voice` WAV) et sa transcription.
  L'asset doit être lisible par l'appelant, appartenir à la campagne de la demande ou à aucune campagne
  (préparation du Studio, voix du créateur), et l'appelant ne doit être joueur ni de l'une ni de l'autre
  (`reference_not_found` sinon). Le sha256 de la référence entre dans l'empreinte : remplacer la référence
  régénère les répliques.
- `seed` : une graine différente donne une autre candidate (CDC : 3 à 5 voix ou portraits proposés).

`image.seed` joue le même rôle pour les portraits. Seuls `local-speech` et `fake-speech` acceptent
`voice_design` ou une référence (`unsupported_operation` sinon) ; `fake-speech` sert aux tests des autres services.

## Choix automatique et repli (`provider: "default"`)

Le choix se fait à la soumission, après un contrôle `GET /health` (5 s au plus) :

| Demande | Serveur local joignable | Serveur local arrêté |
|---|---|---|
| Image | `local-image` | modèle OpenRouter gratuit approuvé (politique de campagne, puis défaut opérateur) |
| Voix avec `voice_design` | `local-speech` | `provider_unavailable` : la candidate attend le PC (génération nocturne, ID-9) |
| Réplique avec référence | `local-speech` | voix générique, gratuite d'abord : `openrouter-speech` approuvé (MP3), sinon Piper (voix du narrateur, WAV), sinon `openai-speech` si l'opérateur a activé l'option payante (budget) ; sinon `provider_unavailable` et la table applique S-4 |
| Voix sans description ni référence | inchangé : Piper, puis OpenRouter | inchangé |

Une réplique produite en repli perd les champs de clonage (et le `model` local demandé), prend le format du
fournisseur de repli et garde sa propre empreinte : une nouvelle demande, une fois le PC rallumé, produit la
version clonée. Le choix précède la recherche dans le cache : PC éteint, une réplique déjà clonée n'est pas
retrouvée par une nouvelle soumission. Les appelants gardent donc l'`asset_id` obtenu (fiche PNJ du codex)
au lieu de resoumettre. Si le PC s'arrête pendant un job, le job échoue
(`provider_unavailable`) ; la soumission suivante choisit le repli. L'image explicite `provider: "openrouter-image"`
(défaut REST actuel) ne change pas : les appelants qui veulent le GPU local envoient `"default"` ou `"local-image"`.

Ordres de grandeur sur la GTX 1080 : 15 s de voix conçue ≈ 1 min 50, réplique clonée de 6 s ≈ 34 s,
portrait ≈ 20 s, plus le chargement quand le modèle change. Ce n'est pas du temps réel : les répliques
improvisées en session relèvent de S-4.

## Serveur GPU (`docker/gpu-worker`)

FastAPI, une seule génération à la fois (verrou) et un seul modèle en VRAM : passer de la voix à l'image
décharge le modèle précédent. Les images sont dessinées à mi-taille (512 px, résolution native de SD 1.5)
puis agrandies. Pas d'authentification : le port ne doit être joignable que depuis le réseau privé.

| Route | Corps | Réponse |
|---|---|---|
| `GET /health` | — | `{"status":"ok","busy":bool,"models":{...},"memory_used_bytes":int\|null,"memory_total_bytes":int\|null}` (mémoire de la carte via `torch.cuda.mem_get_info()`, `null` sans CUDA ; aucun modèle chargé) |
| `POST /speech` | `{"mode":"design","text","lang","seed","voice_design"}` ou `{"mode":"clone","text","lang","seed","reference_audio" (WAV base64),"reference_text"}` | `audio/wav` |
| `POST /image` | `{"prompt","width","height","seed"}` | `image/png` à la taille demandée |

Erreurs : 422 pour une demande invalide, 500 `generation_failed` sans le texte ni le prompt (ils peuvent être
« MJ seul »). rpg-media traduit tout échec en `provider_unavailable`.

Lancement sur le PC Windows (Docker Desktop + WSL2, comme le banc) :

```powershell
powershell -ExecutionPolicy Bypass -File .\docker\gpu-worker\start-gpu-worker.ps1
```

Sous Linux : `docker compose -f compose.gpu.yaml up -d --build`. Les modèles (~20 Go) se téléchargent
à la première génération de chaque type et restent dans le volume `hf-cache`.

## Tests

- `tests/test_local_gpu.py` : fournisseurs, empreintes, cache, références, repli serveur arrêté (transport simulé).
- `tests/test_gpu_worker.py` : serveur avec un moteur factice (validation, file unique, erreurs opaques) et
  contrat de bout en bout avec les fournisseurs de rpg-media.

Le moteur réel (`gpu_worker/backend.py`) n'est exécuté que sur le PC : aucun GPU en CI.
