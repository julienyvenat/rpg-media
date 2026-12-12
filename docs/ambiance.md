# Ambiance de session

Module `rpg_media/core/ambiance.py` (bibliothèque), exposé en REST (`rpg_media/api/ambiance.py`) ; pas en MCP :

- **Scènes** (`AmbianceBoard.add_scene`) avec texte d'ouverture, visuels candidats et préréglage de son.
- **Narration d'ouverture** (`open_scene`) : job de voix soumis via `JobQueue.submit`, fournisseur `fake` par défaut ;
  un refus (`JobError`) est consigné dans `narration.error` sans bloquer la scène.
- **Visuel** (`select_visual`) : choix parmi les identifiants d'assets de la scène.
- **Sons** : URL = `MEDIA_AMBIANCE_SOUND_BASE_URL` + chemin de `MEDIA_AMBIANCE_SOUND_PRESETS` (`taverne=tavern.ogg,...`).
  https obligatoire (http seulement en loopback), sans identifiants ni `..`. Aucun audio n'est embarqué ;
  la source et les licences des sons relèvent d'une décision humaine.

Tests : `pytest tests/test_ambiance.py`.

Bibliothèque libre de droits du pupitre d'ambiance (musiques et bruitages par ambiance et par style, licences
tracées) : [library](library.md) ; vérification de Deezer et de Music Assistant : [verification-sources](verification-sources.md).

## REST

Préfixe `/api/v1/campaigns/{campaign_id}/ambiance` (état **en mémoire du processus**, par campagne, perdu au redémarrage) :

| Route | Droit | Effet |
|---|---|---|
| `GET /sounds` | membre, `media:read` | préréglages de sons (id, url) |
| `GET /scenes` | membre, `media:read` | scènes de la campagne ; hors MJ, seulement les scènes **ouvertes** (filtrage serveur) |
| `GET /scenes/{scene_id}` | membre, `media:read` | une scène ; hors MJ, 404 si non ouverte (identique à une scène absente) |
| `PUT /scenes/{scene_id}` | MJ, `media:generate` | crée une scène (`name`, `opening`, `visuals`, `sound`) → 201 ; 409 si elle existe |
| `PUT /scenes/{scene_id}/visual` | MJ | choisit le visuel (`asset_id` parmi ceux de la scène) |
| `POST /scenes/{scene_id}/open` | MJ | narration d'ouverture (job voix, défaut `fake-speech`) → 202 ; un refus est consigné dans `narration.error` |

Les identifiants de visuel sont opaques (non vérifiés contre le stockage ; la lecture du fichier reste soumise à la visibilité).
Aucune piste audio n'est fournie : sans `MEDIA_AMBIANCE_SOUND_PRESETS`, `sound` est refusé (422).

## MCP : non exposé

Le mode `rpg-media mcp` (stdio) est un processus distinct sans mémoire partagée avec le REST : les scènes y divergeraient.
L'exposer proprement demande d'abord de persister les scènes en base ; l'ensemble d'outils est de plus figé par `tests/test_mcp.py`.
