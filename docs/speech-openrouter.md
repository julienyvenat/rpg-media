# Voix OpenRouter

`OpenRouterSpeechProvider` utilise uniquement le MP3 binaire de l’API TTS.
Le texte est envoyé sans traduction ni instructions ajoutées ; `lang` reste
un paramètre de la demande locale, car cette API ne définit pas de paramètre
de langue commun. La voix est toujours envoyée explicitement. Les modèles et
leurs voix compatibles doivent être configurés par l’opérateur. Un segment
contient au maximum 4096 caractères ; certains modèles peuvent imposer moins.

Avant chaque génération, le catalogue doit annoncer la modalité `speech`, des
prix `prompt`, `completion`, `request` explicites et des valeurs finies positives
ou nulles. Le mode gratuit exige tous les tarifs à zéro et une clé dont la
limite de crédit vaut zéro. Aucun modèle gratuit réel n’est choisi par défaut.
La disponibilité reste au mieux des capacités du fournisseur.

Le mode payant exige une limite de clé et un crédit restant finis et positifs.
Ces contrôles ne constituent pas une garantie de plafond de facturation : les
limites de clés peuvent être dépassées par le fournisseur. La borne locale est
donc inconnue (`None`), et l’appel doit être autorisé par le parcours personnel
opt-in. L’API TTS ne reçoit aucune option de routage `only`, `order` ou
`max_price` issue de l’API chat.

Un callback asynchrone optionnel `before_send` revalide les autorisations après
les lectures préalables et immédiatement avant le POST ; il peut interrompre
l’appel avec une `ProviderError` catégorique.

Un appel POST est émis une seule fois. Après lecture du flux binaire, le fournisseur
lit le reçu `GET /generation?id=...` avec la même clé, au maximum trois fois.
Le reçu doit correspondre à l’identifiant du header `X-Generation-Id` et au
modèle demandé, avec un `total_cost` fini et positif ou nul. Un coût gratuit
non nul ou un reçu inconnu interdit de retourner l’audio. Un échec après le
POST peut malgré cela avoir été facturé ; aucune relance POST automatique.
Le résultat immuable expose `receipt_id` et `cost_amount`, sans état partagé
entre générations. Si un coût validé précède une erreur de validation du MP3,
l’exception expose aussi `known_cost_usd`, `cost_amount`, `cost_currency` et
`receipt_id`, pour conserver la dépense dans le registre personnel.
Une erreur portant un coût final vérifié annonce `cost_is_final=True`.
Si le reçu reste en attente (`finish_reason=null`), un montant observé est
exposé uniquement sous `observed_cost_usd`, avec `cost_is_final=False` ; il ne
permet pas de solder ni de libérer la réservation personnelle.

Sources officielles : [TTS](https://openrouter.ai/docs/guides/overview/multimodal/tts),
[reçus](https://openrouter.ai/docs/api/api-reference/generations/get-request-&-usage-metadata-for-a-generation),
[clé courante](https://openrouter.ai/docs/api/api-reference/api-keys/get-current-api-key).
