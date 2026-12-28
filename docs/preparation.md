# Préparation du scénario : médias de l'univers et banques de sons (lot 2)

CDC « Préparation du scénario en amont » v1.0, lot 2 (PS-2, PS-4, PS-5, PS-8). Avant la partie, l'agent de préparation de
rpg-gm-agents fait enregistrer la narration (Piper), les répliques des PNJ, l'image de chaque scène et cherche son
ambiance dans une banque de sons ; le Studio du codex fait écouter, regarder et remplacer ces médias. Code :
`core/jobs.py` (autorité de préparation), `providers/sound_banks.py`, `api/imports.py` (remplacement par le créateur).
Tests : `tests/test_preparation.py`.

## Autorité de préparation : scope `media:prepare`

La préparation a lieu dans le Studio, hors de toute campagne. Un jeton **service** portant `media:prepare` peut donc
générer sans `campaign_ref`, à condition de donner l'univers (`universe_ref: codex:universe/<slug>`, sinon
`universe_required`). Le compte doit être actif au hub, vérifié à la soumission puis par le worker avant l'appel.
Le hub n'accorde ce scope qu'à des comptes de service (rpg-gm-agents pour générer, rpg-codex pour lire et remplacer),
jamais à un humain : un jeton humain qui le porterait génère comme avant, en asset personnel ordinaire.

- Les assets produits sont **sans campagne** et marqués `preparation` : seuls les services `media:prepare` les lisent
  (métadonnées et fichier). Un MJ, un joueur, la table ou un autre service de campagne reçoivent 404 : rien de préparé
  n'atteint un joueur avant sa diffusion (lot 4).
- Un job de préparation n'est lu que par le service qui l'a soumis.
- Quota propre : `MEDIA_PREPARE_DAILY_QUOTA` (2000 jobs par 24 h par compte), au lieu du quota utilisateur, car un univers
  se prépare scène par scène. Un cache hit (même texte, même prompt, même requête) ne compte pas. Le budget global
  (`MEDIA_BUDGET_EUR`, 0 par défaut) s'applique inchangé : fournisseurs gratuits seulement par défaut.

## Banques de sons (PS-4)

`POST /api/v1/sounds` (et l'outil MCP `generate_sound`) : `{"sound": {"query": "cave dripping", "lang": "fr"},
"universe_ref": "codex:universe/…"}`. Job asynchrone comme une image ; le son trouvé devient un asset `music` dont la
**provenance** garde `source_ref` (page du son), `source` (nom de la banque), `license` et `attribution` (FR/EN), et `generation_parameters.bank`
le nom de la banque, l'identifiant et le titre du son. Même requête : même job, même son.

| Fournisseur | Configuration | Recherche |
|---|---|---|
| `default` → `sound-banks` | au moins une banque ci-dessous | chaque banque dans l'ordre, la première qui trouve |
| `catalog` | `MEDIA_SOUND_CATALOG_DIR` (monté en lecture seule sur `/run/sounds`) | meilleur recouvrement des mots-clés, sans accents |
| `freesound` | `FREESOUND_API_KEY` (secret de déploiement) | API v2, recherche texte, aperçu MP3 haute qualité |
| `fake-sound-bank` | toujours, sélection explicite | fixture CC0 (grotte, taverne, orage, forêt) pour les tests |

Le **catalogue** sert aux sons téléchargés à la main, par exemple depuis BigSoundBank (pas d'API) : `catalog.json` est
une liste `{file, tags, title, source, license, attribution, url}` ; `file` est un `.mp3` ou `.wav` du même dossier
(aucun sous-dossier, aucun lien). Un catalogue invalide empêche le démarrage. Freesound reçoit la clé dans l'en-tête
`Authorization`, jamais dans l'URL ; l'aperçu n'est téléchargé qu'en HTTPS depuis `cdn.freesound.org` ou `freesound.org`.

**Jamais de génération** ici : la musique générée sur mesure passe par `POST /api/v1/music` (voir
[musique générée](music.md)), quand les banques n'ont rien qui colle. Sans résultat, le job échoue en `sound_not_found`
(une banque indisponible remonte plutôt son propre code) ; la scène reste jouable sans ambiance.

Licences : usage privé entre amis pour l'instant (CDC) ; la licence de chaque son est conservée pour le jour où l'usage
s'élargit.

## Cris d'animaux (CDC Identité des PNJ, lot 4, ID-10)

Une créature qui ne parle pas (vache, sanglier, loup…) a un cri tiré des mêmes banques : `"sound": {"query": "sanglier",
"category": "cry"}`. Un cri est un son court (1 à 30 s par défaut, `min_seconds` / `max_seconds` pour changer) ; une
recherche d'ambiance du catalogue ou de la fixture ne renvoie jamais un cri, ni l'inverse (Freesound ne les distingue
que par la durée). Dans `catalog.json`, une entrée de cri porte
`"category": "cry"` et des mots-clés par créature (nom FR/EN, et `monster/<slug>` du codex si on veut) ; sans
`category`, une entrée reste une ambiance, comme avant. L'asset est de type `music`, avec `generation_parameters.request.category
= "cry"`, et garde source, licence et attribution comme les ambiances. Une requête d'ambiance garde son empreinte d'avant
la catégorie : les jobs déjà faits sont retrouvés à l'identique.

Le rattachement au type de créature (`monster/<slug>`) et la confirmation par le créateur se font dans le codex
(`docs/npc-identity.md` de rpg-codex) ; le créateur peut aussi y importer son propre MP3 avec sa source et sa licence.

## Images et voix préparées

`POST /api/v1/images` et `/api/v1/speech` acceptent la même autorité, sans campagne : narration avec `provider: default`
(Piper quand l'opérateur l'a configuré), répliques des PNJ avec la voix choisie par l'agent. Les voix des PNJ viennent
du fournisseur local (CDC Identité des PNJ : conception Qwen3-TTS, répliques Fish Speech) ; PC éteint, Piper sert de repli.

## Remplacement par le créateur (PS-5)

`POST /api/v1/preparation-assets?universe_ref=…&kind=scene|music|voice&title=…&operation_id=<uuid>` : le Studio du codex
envoie le fichier choisi par le créateur (PNG/JPEG pour `scene`, WAV/MP3 sinon, 8 Mio au plus, normalisé comme les
imports de la table). L'asset appartient au service appelant, sans campagne, marqué `preparation`, licence
`User-provided`. Même `operation_id` et même contenu : même asset ; contenu différent : 409. Au plus 500 fichiers et
1 Gio par univers.
