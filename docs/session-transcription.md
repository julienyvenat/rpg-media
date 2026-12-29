# Transcription de la séance après coup (saisie vocale, lot 5)

CDC « JDR 4.0 - CDC Saisie vocale avec Whisper » v1.1, lot 5 : SV-12 à SV-15 ; CDC « Mémoire de campagne » v1.2,
MC-21. Code : `rpg_media/core/session_recording.py`, `providers/transcription.py` (`LocalSessionTranscriber`),
`docker/gpu-worker` (`POST /transcribe-session`). Tests : `tests/test_session_transcription.py`.

## Parcours

1. Le MJ propose la transcription de la séance ; **tous les joueurs l'acceptent** sur l'écran de la table (SV-13).
   L'accord est l'affaire de la table : rpg-media ne reçoit rien avant.
2. La table ouvre l'enregistrement, puis relaie l'audio des micros de la séance, **un morceau par minute et par
   micro**, avec qui parle (SV-12). rpg-media range chaque morceau dans `MEDIA_DATA_DIR/recordings/<id>/`
   (dossier 0700, fichiers 0600), jamais dans un journal.
3. **Un joueur refuse** en cours de route : la table efface l'enregistrement, tout l'audio part avec lui.
4. En fin de séance, la table ferme l'enregistrement. Il attend la nuit.
5. **La nuit** (SV-15) : aucune partie en cours (même règle que la musique, [music](music.md)), aucun job voix, image ou
   son en attente dans la file, PC de calcul allumé ; sur la carte, le morceau passe derrière toute phrase en direct.
   Chaque morceau est transcrit avec l'horodatage de ses phrases ; les lignes de tous les micros sont rangées dans
   l'ordre de la séance.
6. **L'audio est effacé dès la transcription faite** (SV-14), en cas d'échec aussi. Seul le texte reste, rattaché à la
   campagne, lisible du MJ seul ; la Mémoire de campagne le lit (MC-21).

## Qui parle

Chaque ligne porte le micro qui l'a captée : `speaker_sub` (compte du membre) et `speaker`, le libellé choisi par la
table (« Alice (Ysolde) », « Salon » pour le micro de la télé). Plusieurs voix dans un même micro, celui du salon,
restent sous le même libellé avec Whisper ; un modèle qui sait les séparer (banc VibeVoice-ASR, SV-6) ajoutera
« — voix 1 », « — voix 2 » (`voice` dans la réponse du PC).

## API (table seulement pour écrire, MJ seulement pour lire)

Écritures : `service/table`, scope `media:generate`, MJ de la campagne, relu dans le hub (comme
[la saisie vocale](transcription.md)). Lectures : scope `media:read` et rôle **`gm`** actuel dans la campagne (MJ humain,
table ou MJ IA) ; un joueur reçoit 403, quoi qu'il demande.

| Route | Corps / réponse |
|---|---|
| `POST /api/v1/session-recordings` | `{"campaign_ref", "session_ref", "lang": "fr"\|"en", "vocabulary": [100 noms au plus]}` → `201` (`200` si la séance a déjà son enregistrement ouvert ; `409 recording_closed` s'il est fermé). `session_ref` : `hub:session/<uuid>` côté table. |
| `POST /api/v1/session-recordings/{id}/segments` | `{"speaker_sub", "speaker", "started_at", "audio": "<base64>"}` → `204`. Audio de 2 Mio et 90 s au plus (WebM/Opus, Ogg, MP4/AAC, WAV). `speaker_sub` doit être membre actuel (joueur ou MJ), sinon 403. `started_at` (horloge du téléphone) est ramené entre l'ouverture et maintenant. Enregistrement fermé : `409 recording_closed` ; au-delà de 2000 morceaux : `413 recording_too_long`. |
| `POST /api/v1/session-recordings/{id}/close` | → vue, `status: pending`. Rien d'autre à faire : la transcription part la nuit. |
| `DELETE /api/v1/session-recordings/{id}` | → `204`. Refus d'un joueur : audio, morceaux et texte effacés. |
| `GET /api/v1/session-recordings?campaign_ref=…` | `{"items": [vue sans texte]}`, plus récente d'abord. |
| `GET /api/v1/session-recordings/{id}` | Vue avec `transcript`. |

MCP : `get_session_transcript(campaign_ref, session_ref)`, mêmes droits que la lecture REST, même vue avec le texte ;
`not_found` tant que la séance n'a pas d'enregistrement.

Vue :

```json
{"recording_id": "…", "campaign_ref": "campaign/abc", "session_ref": "hub:session/…", "lang": "fr",
 "status": "done", "error_code": null, "created_at": "…", "closed_at": "…", "transcribed_at": "…",
 "transcript": {"lang": "fr", "provider": "local-whisper", "model": "large-v3-turbo",
                "lines": [{"at": "2026-12-29T20:14:03+00:00", "speaker_sub": "user/alice",
                           "speaker": "Alice (Ysolde)", "text": "Je pousse la porte du phare."}]}}
```

`status` : `recording` (ouvert), `pending` (fermé, attend la nuit), `running`, `done`, `failed` (`error_code` :
`transcription_expired`, `transcription_failed`). `transcript` est nul tant que ce n'est pas `done` (les lignes déjà faites restent internes jusque-là).

## Garde-fous

- Un enregistrement oublié (table redémarrée, aucun morceau depuis `MEDIA_RECORDING_IDLE_HOURS`, 6 h) est fermé et
  transcrit comme les autres.
- Un enregistrement jamais transcrit (PC absent, modèle en échec) perd son audio après `MEDIA_RECORDING_KEEP_DAYS`
  (7 jours) : `failed` / `transcription_expired`, sans texte ; si une partie était déjà transcrite, ce texte reste
  (`done`, `error_code: transcription_expired`). L'audio ne reste jamais indéfiniment sur le disque.
- La transcription avance **morceau par morceau** : chaque morceau transcrit range ses lignes et perd aussitôt son audio.
- PC éteint ou serveur d'avant ce lot (404) : l'enregistrement repart en attente là où il en était ; nouvel essai une
  minute plus tard au plus tôt. Un morceau illisible (422) est sauté ; un morceau que le modèle n'arrive pas à transcrire
  (500) aussi, mais seulement si le modèle marche sur d'autres morceaux : un PC en panne sur tout (aucun succès, ou trois
  échecs de suite) laisse la séance en attente, audio compris.
- Un redémarrage pendant une transcription la remet en attente ; une transcription sans progrès depuis une heure aussi.
  Au démarrage, tout dossier d'audio sans enregistrement en cours est effacé.
- Le journal ne porte que `session_transcribed` (campagne, nombre de lignes) ; jamais l'audio ni le texte.

## Configuration

| Variable | Défaut | Rôle |
|---|---|---|
| `MEDIA_TRANSCRIPTION_PROVIDER` | `local` | Comme la saisie vocale : Whisper du PC (`MEDIA_LOCAL_GPU_URL`), ou `fake` (une phrase stable par morceau, sans PC et sans attendre la nuit, pour la démo et les tests des autres services). |
| `MEDIA_GAME_ACTIVITY_URL`, `RPG_SANTE_TOKEN` | — | Partie en cours ? (règle de la musique) ; absents, la carte est réputée occupée et rien ne part avec le PC. |
| `MEDIA_RECORDING_IDLE_HOURS` | `6` | Fermeture d'un enregistrement oublié. |
| `MEDIA_RECORDING_KEEP_DAYS` | `7` | Effacement de l'audio jamais transcrit. |

## Sur le PC de calcul

`POST /transcribe-session` `{"audio", "lang", "vocabulary"}` → `{"segments": [{"start": 0.5, "text": "…"}], "model"}`.
Même modèle que la saisie vocale (faster-whisper `large-v3-turbo` int8, noms de la séance en invite), avec horodatage et
filtre de silence. La carte est prise comme pour une image (`QUEUED`) : toute phrase en direct passe devant. Un morceau
dure 90 s au plus.
