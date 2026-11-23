# Synthèse vocale

`SpeechProvider` possède limite de texte, validation de format, borne de coût
et génération asynchrone. `OpenAISpeechProvider` reprend `tts-1` (ou `tts-1-hd`
explicitement configuré), voix alloy/echo/fable/onyx/nova/shimmer, MP3 ou WAV.
Le texte FR/EN est envoyé exactement, sans langue ou instructions non prises
en charge inventées. POST fixe `/v1/audio/speech`, clé en header, aucun retry
facturable, délai et réponse bornés. Voir [API officielle](https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create).

`FakeSpeechProvider` produit un WAV de tonalité déterministe, jamais une vraie
narration. Il exige format wav, aucune requête réseau et coût zéro. Les tests
OpenAI utilisent MockTransport et un MP3 de silence créé localement, aucun
appel réel ni clé réelle. MP3 validé via [Mutagen](https://mutagen.readthedocs.io/en/latest/api/mp3.html),
WAV PCM via wave avec contrôle de troncature ; une simple signature ID3 ne
suffit pas à accepter un audio fournisseur.

`VoiceCatalog` associe `(campaign_ref, character_ref)` à une voix. Personnage
characters ou PNJ codex : aucune affectation globale qui puisse traverser
les campagnes ; personnage sans affectation = voice_not_found. Le client
configurera ces affectations dans le service métier ; aucune écriture à
characters/codex n'est effectuée à cette étape.

`Generation` accepte exactement image ou speech. Par défaut `openrouter-speech`
et MP3, modèle campagne `speech_model` puis défaut opérateur dans la liste gratuite
approuvée. Catalogue sortie speech et prix zéro, clé native limite zéro, reçu USD zéro
obligatoires. Aucune facturation/repli payant pour la plateforme.
L'ancien adaptateur OpenAI reste testable directement, sans sélection en production.
L'[option personnelle](personal-models.md) réserve un budget USD distinct et contrôle
les reçus réels, sans présenter le plafond fournisseur comme garantie bancaire.

Les textes longs sont découpés au dernier point de phrase disponible, puis
à un espace, et enfin à la limite de caractères si un mot est trop long.
Chaque segment respecte 4096 caractères (ou limite inférieure de l'adaptateur),
leur concaténation conserve tout le texte et les espaces. Max 64 segments.
L'empreinte schéma 2 inclut texte original, segments exacts, voix effective,
langue, format, personnage, fournisseur/modèle/version et provenance entière.
Les anciens jobs image schéma 1 restent exécutables ; le cache schéma 2 est
volontairement distinct.

Le worker revérifie membership avant chaque segment et attend tous les
résultats avant publication. Métadonnées des assets créées en une transaction ;
un segment échoué rend le job failed et aucun asset partiel n'est publié.
Une réponse ambiguë conserve la réservation entière ; coûts connus cumulés
réconciliés si l'appel final est déterminé. Aucune reprise automatique.
Les blobs orphelins après erreur disque/base restent possibles et récupérables,
comme pour le stockage v1 ; ils ne possèdent pas de métadonnée publique.

Chaque asset vocal conserve index, nombre de segments, durée, voix et texte
exact dans `generation_parameters`, avec provenance et coût. Les façades
construiront les URLs authentifiées et une playlist à partir de asset_ids
ordonnés ; aucun flux fournisseur ni clé n'est transmis au navigateur.
Les paramètres internes d'image contenant le prompt doivent rester exclus
des projections joueur, comme le prompt de l'asset.

Migration additive SQLite : ancienne table asset reçoit
`generation_parameters` JSON avec défaut `{}`, sous verrou SQL ; anciennes
métadonnées préservées, reprise idempotente testée. Aucun fichier ancien n'est
supprimé. Les nouvelles métadonnées sont aussi disponibles pour dimensions,
grille et style des images.

## Lot 5 — Piper par défaut, voix en direct pour la table

**Piper (VOX-1).** `PiperSpeechProvider` (`piper-speech`) rejoint `SpeechProvider` à côté
d'OpenAI et du faux fournisseur. Il appelle le serveur HTTP officiel de
[piper-tts](https://github.com/OHF-Voice/piper1-gpl) ≥ 1.5 (`python -m piper.http_server`) :
`POST {MEDIA_PIPER_URL}/synthesize` avec `{"text","voice"}`, réponse WAV mono 16 bits validée
par `validate_audio`. Aucune clé, coût nul, pas de redirection, réponse bornée. Une seule voix
française au départ : `fr_FR-siwis-medium` (`MEDIA_PIPER_VOICE`). `voice_id` choisit une voix
installée listée dans `MEDIA_PIPER_VOICES` ; toute autre valeur (par ex. `alloy`) reprend la voix
par défaut. Pour un job `/api/v1/speech`, `provider` vaut `default` s'il est omis : Piper s'il est
configuré, sinon la liste OpenRouter approuvée (comportement précédent).

**Hébergement (VOX-6).** rpg-media et Piper tournent sur le PC à GTX 1080, car le NAS est trop
faible : `docker compose -f compose.yaml -f compose.piper.yaml up -d`. L'image
`docker/piper/Dockerfile` installe `piper-tts[http]==1.8.0` et télécharge la voix à la
construction. Piper n'est joignable que par rpg-media, sur le réseau privé (HTTP accepté pour cette
seule origine). Sur CPU, Siwis medium synthétise déjà plus vite que le temps réel ; `--cuda`
demande `onnxruntime-gpu` et le runtime NVIDIA. Kokoro, plus naturel, reste à essayer si Piper
déçoit : il suffirait d'un autre `SpeechProvider`.

**Licences.** Piper est sous GPL-3.0 : il est exécuté comme service séparé et n'est ni importé ni
lié par rpg-media. La voix Siwis est entraînée sur la
[SIWIS French Speech Synthesis Database](https://datashare.is.ed.ac.uk/handle/10283/2353)
(Université d'Édimbourg), sous licence **CC-BY 4.0** selon la
[fiche du modèle](https://huggingface.co/rhasspy/piper-voices/blob/main/fr/fr_FR/siwis/medium/MODEL_CARD).
Elle est finetunée depuis le modèle anglais `hifi_tts_92`. L'usage commercial est permis, à
condition de créditer la source. À revérifier avant toute diffusion publique ou commerciale,
comme le demande le CDC.

**OpenAI, option payante (VOX-5).** Désactivée par défaut : la présence d'`OPENAI_API_KEY` ne
suffit pas, il faut aussi `MEDIA_OPENAI_SPEECH_ENABLED=true`. Même activée, chaque appel réserve
sa borne avant l'envoi (prix public : 15 $ par million de caractères pour `tts-1`, 30 $ pour
`tts-1-hd`, converti par `MEDIA_USD_TO_EUR`). Cette réserve est prise dans le même budget global
`MEDIA_BUDGET_EUR`, qui vaut 0 € par défaut : sans budget explicite, l'appel est refusé
(`budget_exceeded`) et rien n'est facturé.

**Voix en direct (VOX-3).** `POST /api/v1/speech/live` (scope `media:generate` et rôle courant
dans la campagne, comme un job) :

```json
{"campaign_ref": "campaign/<id>", "text": "Une phrase, 1000 caractères max.", "lang": "fr",
 "provider": "piper-speech"}
```

- Réponse : directement l'audio (`audio/wav` pour Piper, `audio/mpeg` pour OpenAI), avec
  `Cache-Control: no-store`.
- Rien n'est stocké : ni job, ni asset, ni texte.
- Sans `provider`, c'est `MEDIA_LIVE_SPEECH_PROVIDER` qui s'applique (`piper-speech` par défaut).
- Un appel payant inscrit seulement sa réserve dans `livespeechspend` : fournisseur, campagne,
  nombre de caractères, montant. Cette réserve compte dans le budget global des jobs.
- Délai borné par `MEDIA_LIVE_SPEECH_TIMEOUT` (8 s par défaut), sans retry : en cas d'échec,
  503 `provider_unavailable`. La table bascule alors sur la voix du navigateur (VOX-2).

La table demande cette voix avec son identité de service. Il faut donc ajouter le scope
`media:generate` à sa délégation pour l'audience `rpg-media` (`register-service-client table
--grants`, côté hub).

Tests : `tests/test_piper_speech.py` couvre :
- le contrat HTTP de Piper (MockTransport), les erreurs opaques et les bornes ;
- le registre (Piper, OpenAI désactivé par défaut) et le job par défaut ;
- le budget OpenAI à 0 € ;
- la route `/speech/live` et son délai.
