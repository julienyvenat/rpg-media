# Bibliothèque libre de droits (pupitre d'ambiance)

CDC « Pupitre d'ambiance » v1.0, lot 0 : PA-10 (bibliothèque hébergée par la plateforme, classée par ambiance et par
style), PA-13 (fonctionne sans l'infrastructure de Julien), §9 (piste = source, ambiance, style, durée, licence).
C'est la **source musicale par défaut** et, tant que les vérifications de [sources](verification-sources.md) restent
défavorables, la seule.

## Manifeste

`rpg_media/library/library.json`, chargé et validé au démarrage (`rpg_media/library/__init__.py`) : un manifeste
invalide empêche le service de démarrer. Chaque piste porte :

| Champ | Contenu |
|---|---|
| `id` | `track/<slug>` ; le fichier est `<slug>.mp3` |
| `kind` | `music` (musique) ou `sfx` (bruitage, fond sonore) |
| `ambiances` | une ou plusieurs parmi `narration`, `exploration`, `combat` (modes), `calme`, `tension`, `mystere`, `victoire`, `repos` (tons), `taverne` (taverne animée) |
| `style` | `medieval`, `celtique`, `epique`, `sombre`, `nature` |
| `duration_seconds`, `title`, `author`, `source`, `page_url` | durée mesurée, œuvre, auteur, banque, page de la piste |
| `license`, `license_url`, `attribution {en, fr}`, `verified_on` | licence vérifiée à la date indiquée, crédit à afficher |
| `download_url`, `sha256`, `size_bytes` | fichier exact sur lequel porte la vérification |

Licences admises : `CC0-1.0`, `CC-BY-3.0`, `CC-BY-4.0` (diffusion et usage commercial permis). Une licence NC, ND,
propriétaire ou absente est refusée par la validation. Les libellés FR/EN des ambiances et des styles sont servis par
l'API.

## Fichiers

`rpg-media library fetch [dossier]` télécharge les pistes absentes vers `MEDIA_LIBRARY_DIR` (par défaut
`$MEDIA_DATA_DIR/library`), vérifie taille et sha256, et refuse un contenu qui a changé depuis la vérification.
L'image Docker le fait dans une étape dédiée (`/opt/rpg-media/library`, environ 110 Mo), en cache tant que le
manifeste ne change pas : le service démarre avec sa bibliothèque, sans réseau ni service extérieur.
`rpg_media/library/fetch.py` n'utilise que la bibliothèque standard.

## REST

| Route | Droit | Effet |
|---|---|---|
| `GET /api/v1/library?ambiance=&style=&kind=` | compte authentifié, `media:read` | vocabulaire (`ambiances`, `styles` avec libellés FR/EN) et pistes filtrées, avec `available` et `audio_url` |
| `GET /api/v1/library/tracks/{slug}/audio` | idem | fichier MP3 ; 404 si la piste est inconnue ou pas encore téléchargée |

La bibliothèque est commune à la plateforme : aucune campagne n'est demandée. Le choix de la piste selon la scène,
les fondus et le ducking relèvent des lots 1 à 3 (rpg-table, rpg-gm-agents).

## Contenu (vérifié le 03/12/2026)

- **Musiques** : Kevin MacLeod (incompetech.com), CC BY 4.0. Crédit exigé par l'auteur, repris tel quel dans
  `attribution` : `"<Titre>" Kevin MacLeod (incompetech.com), Licensed under Creative Commons: By Attribution 4.0
  https://creativecommons.org/licenses/by/4.0/` ([FAQ](https://incompetech.com/music/royalty-free/faq.html)).
  Durées et ISRC tirés du catalogue officiel `incompetech.com/music/royalty-free/pieces.json`.
- **Bruitages** : Freesound, CC0 1.0 (licence lue sur la page de chaque son), aperçu MP3 haute qualité.

Chaque ambiance a au moins deux musiques (test `test_packaged_library_has_a_music_track_for_every_ambiance`).

| Piste | Type | Œuvre | Auteur | Ambiances | Style | Durée | Licence |
|---|---|---|---|---|---|---|---|
| `track/teller-of-the-tales` | music | [Teller of the Tales](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1400020) | Kevin MacLeod | narration, calme | medieval | 3:32 | CC-BY-4.0 |
| `track/midnight-tale` | music | [Midnight Tale](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1900004) | Kevin MacLeod | narration, repos, taverne | medieval | 2:42 | CC-BY-4.0 |
| `track/celtic-impulse` | music | [Celtic Impulse](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1100297) | Kevin MacLeod | exploration | celtique | 2:38 | CC-BY-4.0 |
| `track/the-path-of-the-goblin-king` | music | [The Path of the Goblin King](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1100873) | Kevin MacLeod | exploration, mystere | medieval | 3:26 | CC-BY-4.0 |
| `track/skye-cuillin` | music | [Skye Cuillin](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1100346) | Kevin MacLeod | exploration, calme, repos | celtique | 3:13 | CC-BY-4.0 |
| `track/five-armies` | music | [Five Armies](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1100875) | Kevin MacLeod | combat | epique | 2:36 | CC-BY-4.0 |
| `track/crossing-the-chasm` | music | [Crossing the Chasm](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1700026) | Kevin MacLeod | combat, tension | epique | 3:17 | CC-BY-4.0 |
| `track/heroic-age` | music | [Heroic Age](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1100848) | Kevin MacLeod | combat, victoire | epique | 1:37 | CC-BY-4.0 |
| `track/darkest-child` | music | [Darkest Child](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1100783) | Kevin MacLeod | tension | sombre | 3:59 | CC-BY-4.0 |
| `track/lost-frontier` | music | [Lost Frontier](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1300039) | Kevin MacLeod | tension, mystere | sombre | 4:25 | CC-BY-4.0 |
| `track/ossuary-6-air` | music | [Ossuary 6 - Air](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1500048) | Kevin MacLeod | mystere, tension | sombre | 4:10 | CC-BY-4.0 |
| `track/long-road-ahead` | music | [Long Road Ahead](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1100588) | Kevin MacLeod | victoire | epique | 2:26 | CC-BY-4.0 |
| `track/master-of-the-feast` | music | [Master of the Feast](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1400019) | Kevin MacLeod | taverne, victoire | medieval | 3:48 | CC-BY-4.0 |
| `track/folk-round` | music | [Folk Round](https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1100357) | Kevin MacLeod | repos, calme | medieval | 3:04 | CC-BY-4.0 |
| `track/tavern-chatter` | sfx | [Background chatter tavern](https://freesound.org/people/dazzamoo/sounds/651364/) | dazzamoo | taverne | medieval | 1:06 | CC0-1.0 |
| `track/medieval-village` | sfx | [Medieval village atmosphere](https://freesound.org/people/ramonmineiro/sounds/578072/) | ramonmineiro | exploration, calme | medieval | 0:40 | CC0-1.0 |
| `track/forest-spring-afternoon` | sfx | [Forest spring afternoon](https://freesound.org/people/bajko/sounds/385280/) | bajko | exploration, calme, repos | nature | 2:17 | CC0-1.0 |
| `track/cave-dripping` | sfx | [Water dripping in cave](https://freesound.org/people/Sclolex/sounds/177958/) | Sclolex | mystere, exploration | nature | 1:30 | CC0-1.0 |
| `track/rain-and-thunder` | sfx | [Rain and thunder 4](https://freesound.org/people/FlatHill/sounds/237729/) | FlatHill | tension | nature | 0:33 | CC0-1.0 |
| `track/bonfire` | sfx | [Bonfire](https://freesound.org/people/forfie/sounds/364992/) | forfie | repos | nature | 0:36 | CC0-1.0 |
| `track/graveyard-wind` | sfx | [Graveyard at night, howling wind](https://freesound.org/people/mistersherlock/sounds/159509/) | mistersherlock | mystere, tension | sombre | 0:50 | CC0-1.0 |
| `track/sword-against-sword` | sfx | [Sword against sword](https://freesound.org/people/Fenodyrie/sounds/568790/) | Fenodyrie | combat | medieval | 1:19 | CC0-1.0 |

## Ajouter une piste

1. Vérifier la licence sur la page de la piste (admise ci-dessus) et noter le crédit exigé par l'auteur.
2. Télécharger le fichier, mesurer sa durée, calculer sha256 et taille ; ajouter l'entrée avec `verified_on` du jour.
3. Lancer `pytest tests/test_library.py`, puis `rpg-media library fetch` pour contrôler l'URL.

Tests : `pytest tests/test_library.py`.
