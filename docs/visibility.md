# Publication des assets de campagne

Un job produit un asset non révélé, `visibility_version=1`. Le MJ le publie
avec son Bearer `rpg-media`, scope existant `media:generate` :

```http
PATCH /api/v1/assets/{uuid}/visibility
Content-Type: application/json

{"revealed":true,"operation_id":"b8fd65c0-7ab2-440b-b702-b47bd87563a2","expected_version":1}
```

Réponse : `asset_ref` canonique `media:asset/{uuid}`, `revealed`,
`visibility_version` incrémentée et `operation_id`. MCP
`set_asset_visibility(ident, body)` utilise exactement le même service.
Les booléens et versions sont stricts ; les paramètres supplémentaires refusés.
Le DTO `get_asset` REST/MCP et les listes exposent `visibility_version`.

Le rôle `gm` doit figurer dans le JWT **et** être encore actif au hub pour la
campagne existante de l'asset. Un service explicitement alloué MJ, dont
`service/table`, suit le même contrôle. Aucun privilège implicite du propriétaire
ou d'un administrateur global. Les assets sans campagne et ceux d'une campagne
non autorisée retournent 404. Un joueur ne publie pas (403). Une panne du hub
retourne 503, y compris lors d'un retry.

La transaction SQLite `BEGIN IMMEDIATE` enregistre publication, version et reçu.
Un retry identique par le même sujet retourne son reçu initial, même après
redémarrage. Changer l'asset ou le contenu sous le même `operation_id`, ou
utiliser une version périmée avec une nouvelle opération, retourne 409.
`revealed=false` révoque la lecture. Les rattachements campagne/univers,
propriétaire, provenance, coût et fichier restent inchangés.

Les lectures de campagne REST/MCP relisent l'appartenance au hub avant
filtrage, total et pagination. La lecture d'un asset précis (métadonnées,
fichier, `get_asset`) ne relit que la campagne de cet asset, et seulement si le
JWT l'ouvre déjà : une vérification au hub au plus, quel que soit le nombre de
campagnes du jeton ; un asset personnel n'en demande aucune. Conséquence
acceptée : pendant une panne du hub, un ancien membre au JWT encore valide
distingue 503 (asset que son jeton ouvrait) et 404 ; il lui faut l'UUID. Un
joueur, y compris le créateur de l'asset, voit uniquement les assets révélés de sa campagne. Le propriétaire d'un asset
personnel sans campagne conserve son accès privé. Le fichier demande son
propre Bearer ; aucune URL ne contient de JWT. Réponses et erreurs privées sont
`no-store`. Une requête conditionnelle ETag n'obtient un 304 qu'après les
contrôles courants ; révocation et exclusion donnent 404.

Migration additive au démarrage : colonne `asset.visibility_version` ajoutée
avec valeur 1 pour les données historiques ; nouvelle table `VisibilityReceipt`.
Les identifiants et blobs historiques sont conservés. Une seule instance
mutatrice SQLite est recommandée ; les transactions gèrent la concurrence de
requêtes sur cette instance.

## Validation reproductible

```sh
.venv/bin/pip install -e '.[dev,integration]'
.venv/bin/pytest -q tests/test_visibility.py tests/test_visibility_real_hub.py
```

Le dépôt frère `rpg-hub` est nécessaire. Le harness lance son vrai serveur HTTP,
émet de vrais JWT et consulte son endpoint d'appartenance. Seul le fournisseur
image est factice : `POST /images` et le worker produisent une vraie battlemap
PNG non révélée. Les tests vérifient publication par service table, lecture
joueur, révocation, deux campagnes, exclusion avec JWT encore valide,
révocation du service et panne du hub. Ils ne modifient jamais `revealed` en SQL.
Les tests locaux couvrent MCP, conflits, concurrence, reprise après redémarrage
et migration historique. Le raccord de rendu est couvert côté
[`rpg-table`, tâche 05](../../rpg-table/docs/battlemap.md).

En développement explicite, `HubMembership(..., development=True)` accepte
HTTP uniquement sur loopback. Le JWKS de test reste le fichier de clés publiques
du vrai hub ; aucune identité ne contourne la vérification JWT.
