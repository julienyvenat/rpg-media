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
