# Transcription d'une phrase dictée (saisie vocale, lot 1)

CDC « JDR 4.0 - CDC Saisie vocale avec Whisper » v1.1, lot 1 : SV-1 à SV-3 côté service, SV-4, SV-8 à SV-11. Modèle et
stratégie mémoire : banc du 26/12/2026 (`rpg-platform/docs/banc-whisper-gtx1080-2026-12-26.md`).

Une même route sert les trois usages : le message au MJ IA (SV-1), la dictée du carnet (SV-2) et, plus tard, les
échanges privés du chat vocal (SV-3, CV-10). Elle est **synchrone et sans job** : l'audio ne vit qu'en mémoire le temps
de l'appel, il n'est jamais écrit sur disque, en base, dans un journal ni dans une trace (SV-9). Le texte rendu n'est pas
conservé non plus : l'appelant en fait un message ou une note.

## `POST /api/v1/transcriptions`

Appelant : **la table seulement** (`service/table`, scope `media:generate`, MJ de la campagne), qui relaie le micro du
joueur. Un joueur ne l'appelle jamais lui-même : la table vérifie qu'il est membre de la séance et calcule ses noms
connus côté serveur, jamais dans le navigateur.

```json
{"campaign_ref": "campaign/abc", "player_sub": "user/alice", "lang": "fr",
 "vocabulary": ["Brann", "Ysolde", "Port-Brume"], "audio": "<base64>"}
```

| Champ | Règle |
|---|---|
| `campaign_ref` | Campagne de la séance ; la table doit y être MJ (identité de service). |
| `player_sub` | Joueur qui parle ; il doit être **membre actuel** de la campagne (joueur ou MJ), vérifié dans le hub. |
| `lang` | `fr` (défaut) ou `en`, la langue du joueur. |
| `vocabulary` | 100 noms au plus, 80 caractères chacun : **seulement les noms que ce joueur connaît** (PNJ et lieux de sa projection, personnages de la séance). rpg-media ne les complète jamais ; espaces retirés, doublons et vides ignorés. Whisper ne garde que la fin d'une invite trop longue (~220 jetons) : mettre les plus utiles en dernier. |
| `audio` | Base64 d'un enregistrement de **2 Mio** et **30 s** au plus : WebM/Opus ou Ogg (Chrome, Firefox), MP4/AAC (Safari) ou WAV. Décodé sur le PC, sans conversion ici. |

Réponse `200`, `Cache-Control: no-store` :

```json
{"text": "Je demande au tavernier s'il a vu passer Brann.", "lang": "fr",
 "provider": "local-whisper", "model": "large-v3-turbo", "external": false}
```

`external` vaut `false` pour Whisper sur le PC (rien ne sort de chez Julien). Il vaudra `true` pour l'API de secours
(lot 3), que le joueur devra avoir acceptée.

### Erreurs (enveloppe commune, code dans `error.details[0].code`)

| HTTP | Code | Cas | Ce que fait l'appelant |
|---|---|---|---|
| 401 / 403 | `unauthorized` / `forbidden` | Pas la table, table pas MJ, joueur pas membre | Rien à transcrire |
| 413 | `audio_too_large` | Plus de 2 Mio (au-delà de ~6 Mio, le corps est refusé en `validation_error`) | Phrase plus courte, ou clavier |
| 422 | `audio_invalid` | Base64 invalide, format inconnu ou audio indécodable | Clavier |
| 422 | `audio_too_long` | Plus de 30 s (mesuré au décodage) | Phrase plus courte, ou clavier |
| 422 | `validation_error` | Corps invalide (champ inconnu, vocabulaire trop long…) | — |
| 429 | `transcription_quota_exceeded` | Plus de 20 phrases par minute pour ce joueur dans cette campagne | Clavier, réessayer plus tard |
| 503 | `transcription_saturated` | Pas de réponse possible en **4 s** (carte occupée, ou hub lent : le délai couvre tout l'appel) | Bascule tout de suite (SV-11) : reconnaissance du navigateur, sinon clavier ; plus tard, API de secours (lot 3) |
| 503 | `transcription_unavailable` | Pas de PC configuré, PC éteint, serveur d'avant ce lot, échec de Whisper | Même bascule |
| 503 | `hub_unavailable` | Appartenance impossible à vérifier | Même bascule |

Une transcription en panne ne bloque jamais : le clavier reste toujours disponible.

### Quotas

20 phrases par minute glissante par joueur et par campagne (`MEDIA_TRANSCRIPTION_PER_MINUTE`), comptées en mémoire et
remises à zéro au redémarrage. Une phrase refusée « saturé » ne compte pas. La carte sert une phrase à la fois : un micro bloqué ne doit pas la monopoliser. Coût nul
sur le PC : aucune réservation de budget.

## Sur le PC de calcul

rpg-media envoie la phrase à `POST /transcribe` du serveur GPU ([local-gpu](local-gpu.md)) :

- **Modèle** : faster-whisper `large-v3-turbo` en int8 (1,2 Go), faisceau 5, les noms connus en `initial_prompt`
  (« Partie de jeu de rôle. Noms propres : Brann, Ysolde. »). Mesuré au banc : 0,65 s par phrase au p95, 5,9 % d'erreurs,
  83 % des noms inventés retrouvés avec le vocabulaire (6 à 11 % sans).
- **Priorité « en direct » (SV-10)** : la carte passe à la transcription avant toute voix, image, détection de murs ou
  musique **en attente**, sans interrompre le calcul en cours. Les jobs de rpg-media n'attendent pas la transcription
  dans leur file : elle ne passe pas par `jobs.py`.
- **Délai borné (SV-11)** : rpg-media coupe tout l'appel (hub compris) à `MEDIA_TRANSCRIPTION_TIMEOUT` (4 s, seuil du
  CDC) et laisse au serveur ce délai moins 0,5 s (`budget_s`). Le serveur attend la carte tant que la phrase y tient
  encore : 1 s de calcul si Whisper est chargé, 3 s s'il faut le charger (permutation avec la voix). Il revérifie une
  fois la carte obtenue et répond `saturated` plutôt que de calculer une phrase que personne n'attend plus. Une image
  dure environ 20 s, une voix plus de 30 s : la transcription ne passe que si elles finissent à temps.
- **Mémoire** : Whisper reste chargé à côté du modèle d'images. Le modèle de voix (fp32) remplit la carte : on
  **permute**. Une phrase dite après une voix décharge la voix et charge Whisper (~2,4 s mesurées, sous les 4 s) ; la voix
  suivante fait l'inverse. La musique rend toute la carte, Whisper compris : il est rechargé juste après elle, derrière les
  demandes déjà en attente. Il est aussi chargé au démarrage du serveur (5 à 6 s depuis le disque), pour que ce délai ne
  tombe pas sur une phrase.

## Configuration de rpg-media

| Variable | Défaut | Rôle |
|---|---|---|
| `MEDIA_LOCAL_GPU_URL` | absent | Serveur GPU. Absent : `transcription_unavailable` (sauf faux ci-dessous). |
| `MEDIA_TRANSCRIPTION_PROVIDER` | `local` | `fake` : `fake-transcription`, texte stable reprenant le premier nom du vocabulaire, pour les tests des autres services et la démo sans PC. |
| `MEDIA_TRANSCRIPTION_TIMEOUT` | `4` | Délai de tout l'appel (hub et PC), en secondes. |
| `MEDIA_TRANSCRIPTION_PER_MINUTE` | `20` | Quota par joueur et par campagne. |

## Hors de ce lot

- Bouton micro, vérification avant envoi, envoi direct, repli navigateur, relais et noms connus côté table : lot 2
  (rpg-table).
- API de secours payante avec avertissement (SV-5, `external: true`) : lot 3.
- Whisper `small` sur le processeur du PC (secours sans la carte, 3 s au p95 au banc) : pas branché, la bascule va au
  navigateur.
- Sous-titrage continu de la table, reconnaissance de qui parle : hors v1.

## Tests

`tests/test_transcription.py` : verrou à priorité (le direct passe devant les images en attente, sans interrompre),
réponse « saturé » bornée (carte, état qui change pendant l'attente, hub lent), permutation Whisper/voix du moteur,
rechargement après une musique, validation, droits (table seulement, joueur membre),
vocabulaire transmis tel quel et jamais complété, quota, aucun octet d'audio dans les fichiers, la base ou les journaux
après la transcription, PC absent, éteint ou périmé.
