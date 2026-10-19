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
