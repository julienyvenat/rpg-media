# Contrat characters → media : propriété du portrait

`POST /api/v1/assets/{uuid}/verify-character-portrait`

```json
{"owner_sub":"user/alice","campaign_ref":null}
```

Le corps est strict : `owner_sub` est une référence utilisateur Hub, `campaign_ref`
est obligatoire et vaut `null` pour un portrait personnel, ou une référence
`campaign/…` pour un portrait de cette campagne précise. Aucun champ URL n'est accepté.

Characters authentifie le demandeur, charge la fiche et vérifie son droit de modification,
puis déduit **du propriétaire et du périmètre de cette fiche** les valeurs du corps.
Le navigateur ne peut fournir ni remplacer ces valeurs. Le contrat ne vérifie pas la
fiche distante : characters reste responsable de ses autorisations. Il appelle media
avec son propre JWT Hub `aud=rpg-media`, `token_use=service`,
`sub=service/characters`, scope `media:read`. Ne jamais transférer à media un JWT
destiné à `rpg-characters`. Aucun nouveau scope Hub n'est nécessaire.

Media vérifie à chaque appel, via son client Hub actuel :

- l'activité actuelle du service, même hors campagne ;
- en campagne, le claim `gm` et l'allocation actuelle du service à cette campagne ;
- l'activité du propriétaire attendu et, en campagne, son appartenance actuelle ;
- `Asset.owner_sub` et `Asset.campaign_ref` exactement égaux au corps ;
- le type `portrait`, un MIME image et un job `done` contenant cet asset, avec
  propriétaire, campagne et empreinte identiques.

Après les vérifications du propriétaire, media recontrôle le service (activité et
allocation éventuelle) avant la preuve, pour refuser sa révocation pendant ces appels.

Un portrait privé hors campagne ne nécessite aucune allocation de campagne.
Le caractère révélé/lisible d'une image, ou le rôle MJ, ne prouve jamais sa propriété.

Succès `200`, `Cache-Control: no-store` :

```json
{"asset_ref":"media:asset/00000000-0000-0000-0000-000000000000","valid":true}
```

Cette preuve minimale est valable au moment du contrôle. Elle n'expose ni propriétaire,
ni URL, ni prompt, ni coût ; elle ne donne aucun accès supplémentaire au fichier.
Characters ne doit pas la mettre en cache comme autorisation permanente et doit
refuser l'association si l'appel échoue. Le téléchargement et la révélation restent
soumis aux règles de visibilité media10 et à leurs contrôles indépendants.

Refus : `401` identité absente/invalide/mauvaise audience ; `403` scope manquant,
service autre que characters, service inactif ou allocation de campagne refusée ;
`404` uniforme pour asset absent, propriétaire/périmètre incorrect, propriétaire
inactif/exclu, type incorrect ou absence de job terminé cohérent ; `422` entrée
malformée ; `503` dépendance Hub indisponible. Les erreurs ne révèlent pas si l'asset
existe. Les corps utilisent l'enveloppe d'erreur standard media.

Intégration characters07/09 : ce contrôle remplace toute déduction de propriété à
partir de `GET /assets/{uuid}`. Le GET masque volontairement `owner_sub` et peut
être autorisé pour une image appartenant à un tiers. Les routes de lecture générales
et leurs droits restent inchangés ; le contrat dédié est uniquement REST serveur.

## Génération et lecture privée pour Characters UI09

Characters dérive toujours `owner_sub` et `campaign_ref` de la fiche après avoir
vérifié que le demandeur peut la modifier. Il transmet ces valeurs uniquement
depuis son serveur, avec son JWT Hub `aud=rpg-media`, `sub=service/characters`.
Le service doit avoir `media:generate` pour créer et `media:read` pour lire.

`POST /api/v1/character-portraits/jobs` accepte :

```json
{"owner_sub":"user/alice","campaign_ref":null,"image":{"type":"portrait","prompt":"A heroic traveler","width":1024,"height":1024,"lang":"fr"}}
```

Réponse `202` : le `JobView` habituel avec `id=job/{uuid}` et
`Cache-Control: no-store`. Characters construit l'URL du suivi depuis cet identifiant.
Le job est créé au nom du propriétaire humain,
après vérification de son activité et de son appartenance actuelle à la campagne.
Media conserve dans le job l'identité bornée du service Characters, sans JWT, et
revalide son activité et son allocation de campagne avant l'appel fournisseur.
Media choisit uniquement un modèle image OpenRouter approuvé, et confirme son prix
gratuit avant la mise en file. Le worker recontrôle modèle, prix nul et autorisation
avant l'appel externe. Si aucun modèle gratuit n'est disponible, l'appel échoue ;
Characters doit laisser l'utilisateur continuer sans portrait généré.

Direction artistique par univers, lot 5 (DAU-6) : le corps accepte aussi `universe_ref`
(`codex:universe/<slug>`, facultatif). Characters le tire de la fiche du personnage, qu'il a
rattachée à l'univers de sa campagne ; il exige donc `campaign_ref` (422 sinon). La fiche de
l'univers et sa révision s'appliquent comme pour les autres images de campagne (la révision est
gardée dans `generation_parameters.art_direction` de l'asset, DAU-8). Sans univers : la charte.

`POST /api/v1/character-portraits/restyle` (lot 5, DAU-16) refait un portrait existant au style
courant de l'univers, pour que characters le propose au joueur. Même jeton que `/jobs`
(`service/characters`, `media:generate`) et mêmes contrôles du service et du propriétaire auprès
du Hub :

```json
{"owner_sub":"user/alice","campaign_ref":"campaign/alpha","universe_ref":"codex:universe/brumes",
 "asset_ref":"media:asset/00000000-0000-0000-0000-000000000000"}
```

L'asset doit être un portrait PNG/JPEG de ce propriétaire et de cette campagne, produit par un job
terminé. Le nouveau job reprend la demande d'origine de ce job (le texte saisi, pas la consigne
finale habillée par la charte ou une ancienne fiche), avec la fiche courante, en priorité
`background` (derrière la file, jamais pendant une partie sur le PC de calcul). Comme tout portrait du
joueur, le job compte dans son quota quotidien et dans celui de la campagne. Réponse `202` :
le `JobView` habituel, `no-store`, sans prompt. Une fiche inchangée depuis le portrait rend le même
job que lui : characters n'a alors rien à proposer. Refus : `404` uniforme (asset absent, d'un
autre propriétaire ou d'une autre campagne, sans job d'origine) ; `403` comme `/jobs` ; `422`
`art_direction_unavailable` si la fiche de l'univers n'est pas lisible (aucun job n'est créé). Le
nouveau portrait appartient au même propriétaire et à la même campagne : `/choices`,
`/status`, `character-portrait-file` et `verify-character-portrait` s'y appliquent sans changement.

`POST /api/v1/character-portraits/jobs/{uuid}/status` reçoit :

```json
{"owner_sub":"user/alice","campaign_ref":null}
```

Réponse `200` : `JobView` sans prompt, `Cache-Control: no-store`. Characters peut
suivre `queued`/`running`/`done`/`failed`. Un job d'un autre propriétaire ou d'une
autre campagne répond `404`.

Quand le job est `done`, `asset_ids[0]` donne `asset/{uuid}`. Pour servir le fichier
au navigateur via son propre backend, Characters appelle
`POST /api/v1/assets/{uuid}/character-portrait-file` avec le même corps. Media
renvoie l'image privée (`image/png` ou `image/jpeg`) avec `Cache-Control: no-store`
et `X-Content-Type-Options: nosniff`. La taille est limitée à 20 Mio, ainsi qu'à
la limite de stockage configurée. La propriété, la campagne, le type image portrait
et le job terminé sont vérifiés avant chaque lecture ; ce point d'accès n'ouvre
pas les routes de lecture générales au service.

Ces trois routes revalident le service et le propriétaire auprès de Hub. En cas
de révocation du propriétaire, la consultation du job et du fichier retourne `404` ;
en cas de révocation du service, `403` ; si Hub est indisponible, `503`.

## Lecture d'un portrait révélé dans une campagne

La lecture publique est distincte de la propriété. Characters déduit le portrait
associé de sa fiche et le `viewer_sub` de sa session authentifiée, puis appelle
Media avec son jeton de service `aud=rpg-media`, `scope=media:read` et le corps :

```json
{"viewer_sub":"user/bob","campaign_ref":"campaign/alpha"}
```

`POST /api/v1/assets/{uuid}/character-revealed-portrait-status` répond `200`
avec `{"asset_ref":"media:asset/{uuid}","revealed":true}` seulement si l'asset
est actuellement un portrait PNG/JPEG révélé dans cette campagne. Cette réponse
permet à Characters d'inclure une URL dans sa projection publique sans télécharger
l'image. `POST /api/v1/assets/{uuid}/character-revealed-portrait-file` applique
les mêmes contrôles et renvoie les octets, bornés à 20 Mio et à la limite de
stockage configurée. Les réponses portent `Cache-Control: no-store` ; l'image
porte aussi `X-Content-Type-Options: nosniff`.

Media vérifie à chaque appel l'identité `service/characters`, son claim MJ et
son allocation actuelle dans la campagne via Hub, puis l'activité et l'appartenance
actuelles du viewer (`player` ou `gm`). Il recontrôle le service après ces appels.
Le propriétaire de l'asset n'intervient pas dans cette preuve de lisibilité.
Une campagne absente, un asset masqué, d'un autre type ou d'une autre campagne
donne `404` ; des droits viewer ou service révoqués donnent `403` ; une panne Hub
donne `503`. Characters reste responsable du droit du viewer de voir la fiche
correspondante et ne doit pas réutiliser la preuve comme autorisation permanente.

Pour une liste de fiches, Characters peut éviter un appel Media par portrait avec
`POST /api/v1/character-revealed-portraits/status` :

```json
{"viewer_sub":"user/bob","entries":[
  {"asset_ref":"media:asset/00000000-0000-0000-0000-000000000001","campaign_ref":"campaign/alpha"},
  {"asset_ref":"media:asset/00000000-0000-0000-0000-000000000002","campaign_ref":"campaign/beta"}
]}
```

De 1 à 200 entrées sont acceptées. Le viewer et le service sont contrôlés auprès
du Hub une fois globalement et par campagne distincte (le service est revérifié
après le viewer). Chaque campagne doit figurer comme `gm` dans le jeton du service
et être actuellement allouée à ce service ; le viewer doit en être actuellement
membre (`player` ou `gm`). Si un contrôle échoue, toute la requête répond `403`.
Une seule lecture de base filtre ensuite les assets révélés de type portrait et
de campagne exactement égale à leur entrée. La réponse `200`, `no-store`, ne
contient que les références révélées, dans l'ordre d'entrée sans doublons :

```json
{"revealed_asset_refs":["media:asset/00000000-0000-0000-0000-000000000001"]}
```

Une entrée masquée, inexistante, d'un autre type ou d'une autre campagne est
simplement omise ; aucun détail sur son état n'est exposé.
