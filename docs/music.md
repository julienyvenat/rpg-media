# Musique générée en local (lots 1 et 5)

CDC « Musique générée en local » v1.1, lot 1 (MG-3, MG-6, MG-7, MG-8, §7, §9). Quand les banques de sons n'ont rien
qui colle, la préparation du scénario fait générer un morceau **instrumental** sur mesure par le PC de calcul local
(GTX 1080), en boucle de 2 min à 2 min 40 (MG-8 : 2 à 3 min), en 2 ou 3 versions que le créateur écoutera dans le Studio du codex (lot 2). La musique générée **complète**
la bibliothèque libre sans la remplacer (MG-1) : si elle est impossible, la bibliothèque libre reste la source.

Modèle retenu par le banc du 22/12/2026 (`rpg-platform/docs/banc-musique-gtx1080-2026-12-22.md`) : **ACE-Step 1.5
turbo**, licence MIT (code, poids et morceaux), en **bf16 avec délestage sur le processeur** (le fp16 donne des NaN, tout
sur la carte ne tient pas) : environ 11 s de chargement, 37 s de calcul pour 150 s de musique, 6,3 Gio de VRAM.

Code : `providers/music.py` (demande, faux fournisseur), `providers/local_gpu.py` (`LocalMusicProvider`),
`core/jobs.py` (file), `core/game_activity.py` (partie en cours ?), `docker/gpu-worker/gpu_worker/{music,loop}.py`
(serveur). Tests : `tests/test_music.py`, `tests/test_music_loop.py`, `tests/test_gpu_worker.py`.

## Demande : `POST /api/v1/music` (outil MCP `generate_music`)

Réservée à l'autorité de préparation (jeton **service** `media:prepare`, `universe_ref` obligatoire, sans campagne ;
voir [préparation](preparation.md)) : tout autre demandeur reçoit `forbidden`, un joueur ou un MJ n'en génère jamais.

```json
{"music": {"description": "chant elfique mélancolique", "style": "high fantasy, mystérieux, harpe celtique",
           "scene_ref": "codex:scene/phare-nuit", "lang": "fr", "bpm": 70, "versions": 3, "seed": 0},
 "provider": "default", "universe_ref": "codex:universe/brumes"}
```

| Champ | Rôle |
|---|---|
| `description` | Ce que la scène demande (500 caractères au plus). Devient le `prompt` et le titre des versions. |
| `style` | Style de l'univers (MG-7), facultatif. Voir « Style » ci-dessous. |
| `scene_ref` | Scène d'origine (`codex:<type>/<id>`), facultative, gardée dans les métadonnées. |
| `lang` | Langue de la description (`fr` par défaut). La musique est instrumentale. |
| `bpm` | Tempo souhaité (40 à 220), facultatif. |
| `versions` | 2 ou 3 versions (MG-6, 3 par défaut). |
| `seed` | Graine de base ; les versions prennent `seed`, `seed + 7919`, `seed + 2 × 7919`. Une autre graine donne d'autres versions : c'est « une autre version » du créateur. |

`provider` : `default` → `local-music` (le seul vrai fournisseur ; aucun repli distant ni payant), ou `fake-music`
(fixture : un accord WAV de 2 s, pour les tests des autres services). Réponse : 202 et un job, comme les images et les
sons. Même demande : même job (empreinte) ; le job échoué se resoumet.

Le modèle reçoit `<description>, <style>, instrumental, loopable background music`. Avec `song`, c'est une chanson
(voir « Chansons du monde du jeu » plus bas).

### Style (MG-7) : hypothèse documentée

La partie « son » de la fiche de direction artistique n'existe pas encore (CDC Direction artistique par univers, P13 ;
`ArtDirection` du codex n'a que `effects`). rpg-media ne lit pas l'univers : **l'appelant compose `style`**. Quand la
partie « son » existera, elle fournira ce texte ; d'ici là, la préparation (lot 3, rpg-gm-agents) le tire du ton et du
genre de l'univers et de l'ambiance de la scène.

## Résultat : un asset `music` par version (§9)

Les versions sont listées ensemble à la fin du job (`asset_ids` dans l'ordre des versions) : assets de
préparation, sans campagne, lisibles seulement par les services `media:prepare` (le codex les fera écouter).

| Donnée du CDC | Où |
|---|---|
| univers | `universe_ref` |
| scène d'origine | `generation_parameters.scene_ref` |
| description | `prompt` ; titre FR/EN `<description> — version <n>` |
| style | `generation_parameters.style` |
| durée | `generation_parameters.duration_seconds` (lue dans le WAV) |
| version | `generation_parameters.version` / `version_count`, `seed` (graine qui a donné la boucle) |
| statut | `generation_parameters.review = "to_review"` (« à écouter », MG-10) ; gardé ou rejeté se décide dans le Studio du codex (lot 2), qui tient la bibliothèque de l'univers |
| modèle | `provider` = `local-music`, `model` = `ace-step-1.5-turbo` |
| licence | `provenance.license` = `MIT`, `provenance.source` = `ACE-Step 1.5 (généré sur le PC de calcul local)` |

`generation_parameters.loop` garde les mesures de la jointure : `duration_s`, `start_s` (silence coupé au début),
`cut_s` (point de coupe dans le morceau), `jump_db`, `similarity`. Coût 0 EUR, aucune réservation de budget.

## Boucle sans coupure (MG-8)

Le morceau brut finit par un fondu ou un silence : il n'est **jamais** bouclé tel quel. Le serveur GPU
(`gpu_worker/loop.py`, mesures du banc) :

1. demande **3 min** au modèle, puis ramène ses 48 kHz à **32 kHz** ;
2. écarte les silences de bord (trames de 50 ms sous −50 dBFS) ;
3. cherche le **début** de la boucle dans les 30 premières secondes (une introduction plus douce que la suite, 12 à 20 dB
   de moins au banc, ne ressemble à aucune fin : elle est sautée) et la **coupe** de 2 min à 2 min 40 plus loin, sur une
   grille de 0,5 s. Une paire passe si la fin de la boucle ressemble à son début (écart de niveau sur 0,5 s ≤ 6 dB,
   timbre ≥ 0,8 : spectre en 32 bandes logarithmiques sur 2 s, mesure du banc) et si la musique qui suit la coupe, celle
   qui sera fondue dans le début, lui ressemble aussi (niveau et timbre sur 2 s) ; ni silence ni fondu autour ;
4. fond en **2 s** (puissance constante) la musique qui suit la coupe dans le début : le premier échantillon de la boucle
   suit le dernier dans le morceau d'origine, la jointure n'a pas de saut ;
5. **vérifie** la boucle rejouée de la fin vers le début : silences de bord ≤ 1 s, écart ≤ 6 dB et timbre ≥ 0,8 à la
   jointure, saut d'échantillon pas plus grand qu'un pas ordinaire du morceau, et **passage fondu** comparé à ce qui
   l'entoure (niveau ≤ 6 dB, ce qui couvre la bosse d'un fondu à puissance constante sur deux passages corrélés ;
   timbre ≥ 0,8). Les 8 meilleures paires sont essayées dans l'ordre ;
6. rend la boucle en **WAV PCM 16 bits** (le MP3 ajouterait le silence de l'encodeur à chaque tour). 160 s en WAV
   32 kHz stéréo 16 bits font 20,5 Mo : sous le plafond des assets (`MEDIA_MAX_ASSET_BYTES`, 20 Mio), que les autres
   services appliquent aussi.

Si aucune paire ne passe, le serveur régénère une fois avec une autre graine ; sinon la version manque. Un job garde
les versions réussies s'il en reste au moins 2 ; sinon il échoue en `loop_not_found` et la bibliothèque libre reste la
source. Sur les 9 morceaux instrumentaux du banc (150 s seulement, contre 180 s demandées ici), 7 donnent une boucle du
premier coup ; les deux refusés finissent par un long fondu dès 136 s.

Limite connue : la mesure de timbre du banc est grossière (deux morceaux différents se ressemblent à 0,89 en médiane),
mais un critère plus strict refuserait de bonnes boucles (deux fenêtres voisines d'un même morceau réel descendent à
0,53). La continuité à l'échantillon et le niveau à travers le fondu sont les garde-fous forts ; l'écoute du créateur
(MG-5) et la recette (lot 4) jugent le reste.

## Dernière priorité, jamais pendant une partie (MG-3, ID-11)

- Un job musique a la priorité **−1** : le worker de rpg-media, seul sur la carte, prend d'abord les jobs anticipés, puis
  les ordinaires (voix, images, sons), puis la musique. Un job voix ou image soumis après un job musique passe devant lui.
- Chaque version finie devient un asset tout de suite et reste acquise (`music_done` dans la demande du job). **Avant
  chaque version**, le job musique cède la place si un job voix, image ou son attend : il repart en file et reprend à la
  version suivante une fois ce job passé. Une version en cours n'est pas interrompue : un job voix attend au plus une
  version (chargement compris, environ 1 min, 2 avec la seconde graine). `asset_ids` du job n'est rempli qu'à la fin,
  dans l'ordre des versions.
- Avant chaque version aussi, rpg-media vérifie qu'**aucune partie n'est en cours** : il lit les séances `running` du hub
  dans `GET /healthz` (en-tête `X-Sante-Token`, page santé) avec leur dernière présence (`last_seen`). Une séance compte
  si quelqu'un y a été vu depuis moins de `MEDIA_MUSIC_GAME_IDLE_MINUTES` (60), ou si personne n'y a encore été vu
  (`last_seen` nul : partie qui démarre). Une séance close tard ne bloque que l'heure qui suit la dernière présence ;
  en revanche une séance passée en cours où personne n'est jamais venu bloque la musique jusqu'à sa clôture (journal
  `music_deferred` avec la séance) : la clore dans le hub.
  Partie en cours : le job **repart en file** avec ses versions faites, et la musique n'est plus reprise pendant une
  minute ; les autres jobs passent normalement.
- Hub injoignable, réponse illisible, `MEDIA_GAME_ACTIVITY_URL` ou `RPG_SANTE_TOKEN` absents, ou hub d'avant `last_seen` :
  la partie est réputée en cours, la musique attend (rien d'autre n'est retardé). Le hub est relu au plus toutes les 30 s.
- Worker arrêté ou redémarré pendant un job musique : le job repart en file (rien de facturable), au lieu d'échouer en
  `worker_interrupted` comme les autres.
- `fake-music` n'occupe pas la carte : il ignore le contrôle de partie (piles de test des autres services, sans hub).

## Robustesse (§7)

| Situation | Effet |
|---|---|
| `MEDIA_LOCAL_GPU_URL` absent (pas de PC de calcul) | `provider_unavailable` (503) à la soumission ; la bibliothèque libre reste la source |
| PC éteint au moment de générer | `GET /health` (5 s) échoue : job `failed/provider_unavailable` sans attendre ; resoumettre plus tard |
| Serveur d'avant ce lot (sans `/music`) | `provider_unavailable` |
| Pas de boucle sans coupure | `loop_not_found` (voir plus haut) |
| Réponse du PC mal formée | `provider_invalid_response` |
| Partie en cours | le job attend en file (report), jamais d'échec |

Jamais de blocage : chaque appel est borné (`MEDIA_LOCAL_GPU_MUSIC_TIMEOUT`, 1 800 s), une erreur est un code de job.

## Serveur GPU : `POST /music` et processus à part

| Route | Corps | Réponse |
|---|---|---|
| `POST /music` | `{"prompt" (2 000 car. au plus), "seed", "bpm" (40-220, facultatif)}` | `audio/wav` (boucle de 120 à 160 s, 32 kHz stéréo) ; en-têtes `X-Music-Seed`, `X-Loop-Seconds`, `X-Loop-Start`, `X-Loop-Cut`, `X-Loop-Jump-Db`, `X-Loop-Similarity` ; 409 `loop_not_found` ; 422 demande invalide ; 500 `generation_failed` sans le prompt |

`GET /health` annonce `models.music` (`ACE-Step/Ace-Step1.5`). La voix et la musique ne tiennent pas ensemble sur la
carte : `/music` passe dans la **même file** que `/speech` et `/image`, **décharge** leur modèle (et M-LSD), puis lance
`python -m gpu_worker.music` dans un **processus à part** (environnement `/opt/music`, Python 3.12, ACE-Step 1.5 au commit
figé du banc), limité à la VRAM libre. Le processus télécharge au premier morceau les poids à la révision figée du banc
(`/cache/musique/ace15`, ~10 Go, volume `hf-cache`), génère, prépare la boucle et **se termine** : la VRAM revient au
niveau du bureau. Le modèle de voix se recharge à la voix suivante (quelques secondes).

| Variable du serveur | Défaut | Rôle |
|---|---|---|
| `GPU_MUSIC_PYTHON` | `/opt/music/bin/python` | Python du processus de la musique |
| `GPU_MUSIC_TIMEOUT` | `1800` | Délai du processus, en secondes |
| `GPU_MUSIC_CHECKPOINTS` | `/cache/musique/ace15` | Poids d'ACE-Step 1.5 |

## Configuration de rpg-media

| Variable | Défaut | Rôle |
|---|---|---|
| `MEDIA_LOCAL_GPU_URL` | absent | Serveur GPU ; absent : pas de `local-music` |
| `MEDIA_LOCAL_GPU_MUSIC_TIMEOUT` | `1800` | Délai d'un appel `/music`, en secondes |
| `MEDIA_GAME_ACTIVITY_URL` | absent | `GET /healthz` du hub sur le réseau interne (`http://rpg-hub:8000/healthz`) |
| `RPG_SANTE_TOKEN` | absent | Jeton de la page santé, déjà présent dans chaque service |
| `MEDIA_MUSIC_GAME_IDLE_MINUTES` | `60` | Dernière présence au-delà de laquelle une séance `running` ne compte plus |

La page santé compte les jobs `music` (en file, en cours, échecs de la dernière heure) avec les autres types.

## Chansons du monde du jeu (lot 5 : MG-12 à MG-14, §7)

En option, une demande porte une chanson : chant de taverne, hymne d'une faction, complainte. Par défaut, la musique
reste instrumentale.

```json
{"music": {"description": "chant de taverne du Sanglier d'or", "style": "folk, luth", "versions": 2,
           "song": {"lyrics": "[Verse 1]\nAu Sanglier d'or…", "lang": "fr",
                    "approval": {"by": "user/…", "at": "2026-12-22T21:00:00Z", "lyrics_sha256": "…"}}},
 "provider": "default", "universe_ref": "codex:universe/brumes"}
```

- **Jamais sans paroles validées (MG-13)** : `approval` est obligatoire ; `by` est un humain du Studio (`user/…`), et
  `lyrics_sha256` l'empreinte SHA-256 (UTF-8) des paroles validées, mot pour mot. Paroles modifiées après la validation,
  validation absente ou mal formée : 422 `lyrics_not_approved`, rien n'entre dans la file. Les fournisseurs
  (`local-music`, `fake-music`) refont la vérification avant d'appeler le PC de calcul : une demande construite sans
  validation n'est jamais chantée.
- **Seul le codex** (`service/codex`) soumet une chanson : tout autre demandeur, même `media:prepare`, reçoit
  `forbidden`. L'empreinte prouve que les paroles chantées sont celles validées ; la validation elle-même est tenue
  par le codex.
- rpg-media ne lit ni le lore ni les lignes des joueurs : le **codex** ne soumet une chanson qu'une fois ses paroles
  écrites par la préparation (rpg-gm-agents, depuis le lore), passées au filtre des lignes et validées par le créateur
  dans le Studio (MG-14 ; voir `rpg-codex/docs/music.md`).
- `lang` (`fr` ou `en`, §7) est la langue du chant ; le modèle reçoit `<description>, <style>, song with clear French
  vocals` (ou `English`), les paroles et `vocal_language`, comme au banc (26 % d'erreurs de mots en français, surtout sur
  les noms propres : la préparation peut les écrire comme ils se prononcent).
- **Pas de boucle** : une coupe tomberait au milieu d'un vers. Le serveur demande 2 min, retire les silences de bord et
  fond la fin au-delà de 2 min 40 (plafond des assets). Moins de 30 s de son, ou un calcul non fini : une autre graine,
  puis `loop_not_found` (même code que les boucles : pas de version utilisable). Le pupitre la rejoue en entier.
- Chaque version garde `generation_parameters.song` (`lyrics`, `lang`, `approval`) ; `loop` est vide. Le reste suit les
  morceaux (« à écouter », dernière priorité, jamais pendant une partie).

Serveur GPU : `POST /music` accepte `lyrics` (4 000 caractères au plus) avec `vocal_language` (`fr`, `en`), toujours
ensemble ; une chanson rend `X-Music-Seed`, `X-Song-Seconds` et `X-Song-Start` au lieu des en-têtes `X-Loop-*`.

## Hors de ce lot

Bibliothèque de l'univers, écoute, garder/rejeter dans le Studio (lot 2, rpg-codex) ; demande par la préparation
(lot 3, rpg-gm-agents) ; recette et passage de démo (lot 4).
