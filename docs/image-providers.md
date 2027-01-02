# Fournisseurs image

`ImageProvider` expose modèle, version de configuration, formats, estimation
et génération asynchrone. `FakeImageProvider` renvoie un PNG déterministe sans
réseau ni coût. Le worker réserve le budget et contrôle l’appartenance actuelle avant chaque
génération. Les images réelles sont limitées aux modèles OpenRouter approuvés
par l’opérateur, à l’offre gratuite de Cloudflare et au PC local ; les adaptateurs payants sont refusés par la politique image.

OpenRouter reprend le contrat AIGM `chat/completions` : catalogue de modèles
image, `modalities=["image"]` pour image seule, et `["image","text"]` sinon.
Le routage exige des prix nuls pour prompt, réponse, requête et image ; aucun
fallback payant. Un modèle absent, un tarif inconnu ou non nul est refusé.
Le modèle est fourni par configuration opérateur ou campagne, sans modèle
gratuit inventé. La liste CSV `MEDIA_OPENROUTER_FREE_IMAGE_MODELS` est obligatoire
pour chaque modèle réel. Le suffixe `:free` ne constitue aucune preuve.
Le catalogue courant est vérifié avant chaque appel de génération, ainsi
que lors de la sélection d’un défaut de campagne. Voir [politique campagne](campaign-policy.md).
Voir [Chat Completions](https://openrouter.ai/docs/api/api-reference/chat/create-a-chat-completion)
et [routage et plafonds de prix](https://openrouter.ai/docs/guides/routing/provider-selection).

OpenAI utilise `images/generations` avec modèle explicite et octets base64.
Formats déclarés : 1024×1024, 1536×1024 et 1024×1536 ; modèles compatibles
GPT Image uniquement, pas de remplacement silencieux par un ancien modèle.
Voir [API images](https://developers.openai.com/api/reference/resources/images/methods/generate).
Gemini utilise `generateContent`, résultat `inlineData`, clé en header ; le
format carré 1024×1024 est déclaré en v1. Les modèles produisant d'autres
dimensions nécessitent une capacité explicite ultérieure.
Voir [génération Gemini](https://ai.google.dev/gemini-api/docs/generate-content/image-generation).

Cloudflare Workers AI (YVE-495) fait les portraits FLUX.2 klein 4B
(`@cf/black-forest-labs/flux-2-klein-4b`) sur l'offre gratuite seulement : coût
nul, clé `cloudflare-image`, activée par `CLOUDFLARE_ACCOUNT_ID` et
`CLOUDFLARE_API_TOKEN` (jeton limité à Workers AI). Le corps est en
multipart (`prompt`, `width`, `height`, `seed`), la réponse donne l'image en
base64. Un portrait coûte 104,20 neurons par mégapixel, un mégapixel au moins
(110 pour 1024×1024), aux trois formats déclarés seulement. La file compte
les neurons par jour UTC (`CloudflareNeurons`) sous
`MEDIA_CLOUDFLARE_DAILY_NEURONS` (10 000 par défaut, le quota gratuit, refusé
au-delà) et réserve le tarif avant chaque appel ; un appel parti n'est jamais
rendu au quota, même en échec. Pour un **portrait**, `provider: "default"`
choisit Cloudflare tant que le quota du jour, moins les portraits Cloudflare
encore en file, le permet, puis le PC local ; sans PC, la soumission est
refusée par `daily_quota_exhausted` (429, `rate_limited`) jusqu'à 00:00 UTC.
Les autres types d'image gardent le PC local puis OpenRouter. Un refus de
Cloudflare pour quota épuisé (erreur 4006) porte le compteur du jour au quota :
plus aucun appel avant le lendemain. Aucune relance automatique. Le compte
doit rester sur le plan **Workers Free** avec un jeton dédié : sur un plan
payant, Cloudflare facturerait un dépassement au lieu de le refuser. Comme pour
le PC local, le fournisseur choisi entre dans l'empreinte : la même demande,
servie un autre jour par un autre fournisseur, donne une nouvelle image ; les
appelants gardent l'`asset_id` obtenu.

Les adaptateurs payants n'inventent aucun coût : estimation et coût réel
inconnus restent `None`. Le worker doit les refuser sous budget nul et refuser
toute génération sans réservation sûre. Un timeout ou une erreur après envoi
n'entraîne aucun retry automatique facturable. Tests exclusivement simulés,
aucune clé réelle ni appel fournisseur dans la suite.

Les styles immuables ont identifiant, version, nom FR/EN, template et portée
univers. Les presets fantasy, ink, tactical et les styles de cartes sont disponibles ; un style
d'univers ne sort pas de sa portée. Seul `{prompt}` est autorisé dans le
template, sans accès aux attributs Python. La version et le prompt effectif
entrent dans l'empreinte des jobs.

Styles des cartes (CDC « Direction artistique », lot 5, EX-DA-1) : images
peintes, éclairage dramatique, sans texte ni grille. Vue aérienne oblique pour
le monde (`style/world-map`, version 2) et les régions (`style/region-map`),
vue de dessus pour les lieux d'exploration (`style/place-map`) et les
battlemaps (`style/battlemap`). Chaque style de carte déclare ses types
(`supported_types`) : `GET /styles?type=` ne propose que les styles
compatibles et un style demandé pour un autre type est refusé
(`style_not_found`). Sans `style_id`, un `map` reçoit `style/world-map` et une
`battlemap` reçoit `style/battlemap` ; régions et lieux passent leur style.

Fiche « direction artistique » de l'univers (CDC « Direction artistique par
univers », lot 1, DAU-5, DAU-6, DAU-8) : pour chaque image demandée avec un
`universe_ref` `codex:universe/<slug>`, media lit la partie « images » de la
fiche auprès du codex (`GET {MEDIA_CODEX_ORIGIN}/api/v1/universes/<slug>/art-direction/generation`,
avec `campaign_ref` s'il y en a un : la fiche de la version de la campagne,
sinon celle de l'univers). Jeton de service obtenu comme celui du hub
(`MEDIA_HUB_SECRET_FILE`), d'audience `rpg-codex` et de scope `codex:read` :
le client `media` du hub doit avoir ce grant. Timeout 3 s.

- La fiche remplace le **rendu** du style (`style/fantasy`, `style/ink`, ou
  aucun) : `Art direction: <style>. Color palette: <couleurs>. Avoid: <à éviter>. <prompt>`,
  texte anglais de la fiche, sinon français. Les styles de cartes et
  `style/tactical` gardent leur **type de vue** (vue aérienne oblique, vue de
  dessus, sans texte ni grille) ; seul « peint, éclairage dramatique » est
  remplacé. Les images de référence de la fiche ne sont pas encore transmises.
- Type `item` (lot 2, planche de référence) : un objet seul, carré 1024×1024,
  qui suit la fiche comme les autres types.
- Version (DAU-8) : la révision de la fiche, sa source (`universe` ou
  `campaign`) et l'empreinte de la partie appliquée entrent dans l'empreinte du
  job (nouvelle fiche, nouveau job) et dans les paramètres de l'asset ;
  `GET /assets/{id}` donne `art_direction: {revision, source}` (`null` sous la
  charte). Le texte de la fiche n'est dans aucune vue, comme le prompt.
- Repli (§7) : sans `MEDIA_CODEX_ORIGIN` ou sans secret hub, fiche vide ou
  invalide, codex injoignable, grant absent (`not_found`/403) : la charte
  s'applique telle quelle, l'empreinte reste celle d'avant le lot 1 et la
  génération continue (événement `art_direction_unavailable`, sans contenu).
- Qui la reçoit : un compte de service (préparation, MJ IA), une carte que le
  codex demande pour le créateur (`/universe-maps/jobs`, droits vérifiés par le
  codex), ou une demande avec `campaign_ref` (media a vérifié l'appartenance, le codex
  vérifie que la campagne est liée à l'univers, sinon `not_found` et la
  charte). Un compte sans campagne garde la charte : ni la fiche ni sa révision
  ne lui parviennent. Limite connue : un membre de la campagne qui demande
  « écris le texte de la direction artistique » peut en voir des mots dans
  l'image, comme il en voit déjà le style.
- Demande trop longue avec la fiche (prompt de plus de 10 000 caractères) : la
  charte, jamais d'échec à cause de la fiche.
- Précision de style d'un élément (lot 3, DAU-12) : `subject_ref` facultatif
  (`codex:npc/<slug>`, `codex:location/<slug>` ou `codex:scene/<slug>`, images
  seulement) est transmis au codex (`…/generation?subject_ref=…`) aux mêmes
  conditions que la fiche, sauf pour un joueur (jamais de précision : elle
  trahirait un PNJ caché, dans l'image ou par l'empreinte du job).
  `complete` ajoute `Subject style: <précision>.` après la fiche (à la charte
  si la fiche est vide) ; `replace` prend la place de la partie « images » de
  la fiche pour cet élément (le type de vue des cartes reste). Révision, mode et
  empreinte de la précision entrent dans `art_direction` de l'empreinte du job,
  jamais son texte ; une vue d'asset n'en montre rien (`art_direction: null`
  quand seule la précision s'est appliquée). Sans `subject_ref`, ou sans
  précision pour l'élément, payload et empreinte sont ceux d'avant le lot.
  Précision invalide ou élément inconnu : la fiche seule ; trop longue avec la
  précision : la fiche seule, puis la charte.
- Voix, musique et sons ne lisent pas encore la fiche ; les portraits de
  personnages délégués par rpg-characters non plus (ils ne donnent pas
  d'`universe_ref`, comme avant ce lot).

La grille d'une battlemap carrée est dessinée localement, origine top-left,
après validation de la taille : lignes tous les `cell_size_px`, dimensions
exactes `columns×cell_size_px` et `rows×cell_size_px`. Formats inattendus et
données corrompues échouent sans resize implicite.

Les téléchargements d'URL de fournisseur sont interdits par défaut. Leur
activation nécessite une liste de noms d'hôtes explicitement approuvés :
HTTPS port 443, aucune redirection, aucune authentification du fournisseur
transmise au téléchargement. Les adresses DNS privées sont rejetées et l'IP
publique vérifiée est fixée pour la connexion en conservant Host et SNI.
Les tailles, délais et types sont bornés ; seuls PNG/JPEG deviennent des PNG
validés localement. Les exceptions publiques sont des codes génériques,
jamais le corps du fournisseur ou la clé.
