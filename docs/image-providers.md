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
