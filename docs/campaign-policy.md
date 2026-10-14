# Modèles image par campagne

Julien définit les identifiants approuvés dans `MEDIA_OPENROUTER_FREE_IMAGE_MODELS`
(CSV, sans détection automatique). Une liste vide refuse les images réelles.
`MEDIA_OPENROUTER_IMAGE_MODEL` sélectionne le défaut opérateur dans cette liste ;
s’il est vide, le premier élément est le défaut. Un défaut hors liste provoque
une erreur de configuration au démarrage. Aucune clé, aucun identifiant gratuit
réel n’est fourni dans les exemples.

Le modèle effectif est le champ `model` explicite approuvé de la requête, puis
le défaut de campagne, puis le défaut opérateur. Sans campagne, le défaut
opérateur s’applique après vérification au hub que le compte est actif.
Le provider image réel doit être `openrouter-image` ; les fixtures exigent un
provider fake explicite. Aucun remplacement payant ou choix silencieux de fixture.

Le MJ humain courant peut modifier le défaut et désigner un joueur actuellement
membre au hub. Ce joueur peut modifier le défaut, mais pas déléguer cette
responsabilité. Les services peuvent lire la politique, mais pas la modifier.
Chaque GET, PATCH et soumission vérifie le hub, en plus du JWT ; une exclusion,
un rôle modifié ou un hub indisponible refuse l’opération. Le worker vérifie
également l’appartenance avant la génération. Les données de configuration
restent propres à chaque campagne, dans la table `campaignmediapolicy`.

REST : `GET` et `PATCH /api/v1/campaigns/alpha/media-policy`.
MCP : `get_campaign_media_policy(campaign_ref="campaign/alpha")` et
`update_campaign_media_policy(campaign_ref="campaign/alpha", body=...)`.
Les deux façades partagent les scopes `media:read` et `media:generate` et le
même core. PATCH accepte `image_model` et `responsible_sub` ; omettre un champ
le conserve, `null` supprime le défaut spécifique ou la délégation.

```json
{"image_model": "operator/example", "responsible_sub": "user/bob"}
```

Cet identifiant est fictif : il doit être remplacé par un identifiant approuvé
et prouvé gratuit au catalogue courant avant que le PATCH réussisse.
La réponse expose `image_model`, `effective_image_model`, `responsible_sub`,
`approved_image_models`, `campaign_ref` et `best_effort: true`.

La soumission ne consulte pas le fournisseur : elle met en file le snapshot du
modèle autorisé. Changer le défaut ne modifie pas les jobs existants. Le modèle,
sa version et la campagne entrent dans l’empreinte de cache. Un modèle retiré
de la liste après mise en file fait échouer le job ; il n’est pas remplacé.
Avant chaque génération, le catalogue OpenRouter doit annoncer des prix nuls
pour prompt, réponse, requête et image et aucun autre prix non nul. Le routage
fixe les quatre plafonds à zéro et interdit les fallbacks. Le suffixe `:free`
ne suffit pas. Voir [routage et plafonds OpenRouter](https://openrouter.ai/docs/guides/routing/provider-selection).

Best effort : un job peut rester `queued` puis `running` longtemps, finir
`done` ou `failed` si indisponibilité, quota fournisseur, tarif non gratuit,
coût inconnu ou image invalide. Les échanges HTTP ont des timeouts bornés,
mais aucun délai global de réussite n’est garanti. Aucun retry automatique.
Le coût facturé retourné doit être vérifiable et nul avant publication.
La voix conserve son contrat existant ; la politique campagne image ne change
ni ses modèles ni sa comptabilisation.

La même politique inclut `speech_model`, `effective_speech_model` et `approved_speech_models`. `speech_model: null` restaure le défaut vocal opérateur. Même MJ/responsable, scopes et Hub ; le modèle choisi est figé dans le job et revérifié par le worker. Migration additive de la table existante.
