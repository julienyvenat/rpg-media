# Ambiance de session

Module `rpg_media/core/ambiance.py` (bibliothèque, pas encore exposé en REST/MCP) :

- **Scènes** (`AmbianceBoard.add_scene`) avec texte d'ouverture, visuels candidats et préréglage de son.
- **Narration d'ouverture** (`open_scene`) : job de voix soumis via `JobQueue.submit`, fournisseur `fake` par défaut ;
  un refus (`JobError`) est consigné dans `narration.error` sans bloquer la scène.
- **Visuel** (`select_visual`) : choix parmi les identifiants d'assets de la scène.
- **Sons** : URL = `MEDIA_AMBIANCE_SOUND_BASE_URL` + chemin de `MEDIA_AMBIANCE_SOUND_PRESETS` (`taverne=tavern.ogg,...`).
  https obligatoire (http seulement en loopback), sans identifiants ni `..`. Aucun audio n'est embarqué ;
  la source et les licences des sons relèvent d'une décision humaine.

Tests : `pytest tests/test_ambiance.py`.
