# Modèles personnels OpenRouter

Le mode par défaut reste gratuit et best effort pour images et voix. Créer une association ne sélectionne jamais implicitement une clé personnelle. Aucun repli gratuit→payant ou clé plateforme→clé personnelle.

Un utilisateur humain actif associe sa propre clé OpenRouter à un modèle `image` ou `speech` et un budget USD fini explicite. OpenRouter agrège les fournisseurs ; cette version ne propose pas leurs clés API directes. Le fournisseur facture le compte de l'utilisateur, sans refacturation par rpg-media ni conversion de devise supposée. Une limite native positive et un solde disponible finis sur la clé sont obligatoires ; clé illimitée refusée.

REST : `GET/POST /api/v1/personal-models`, `PUT/DELETE /api/v1/personal-models/{id}`. Création/remplacement : `{"provider":"openrouter","kind":"image","model":"provider/model","api_key":"<votre clé>","budget_usd":"5"}`. Réponses sans secret. MCP : `list_personal_models`, `create_personal_model`, `update_personal_model`, `delete_personal_model`, mêmes bodies et droits. Seul le propriétaire peut utiliser/modifier/révoquer son association, même face à un MJ ou service. Générer exige `personal_model_id` explicitement ; les défauts campagne/opérateur gratuits restent applicables en son absence. Les modèles personnels doivent fournir la capacité demandée dans le catalogue fixe OpenRouter.

Le registre USD réserve atomiquement tout le budget restant par job (un job actif par association). Avant chaque segment, contrôle de la version, du propriétaire et des appartenances actuelles, puis du plafond natif OpenRouter. Les reçus réels sont cumulés ; un dépassement conserve le vrai coût, suspend les nouvelles générations et empêche la publication. Un appel ambigu, reçu inconnu ou interruption conserve la réservation entière et n'est jamais rejoué automatiquement. Cette vérification préalable et la comptabilisation après appel ne garantissent pas un plafond bancaire : les limites du fournisseur peuvent être dépassées. Voir [limites OpenRouter](https://openrouter.ai/docs/api_reference/limits).

Les clés sont chiffrées avec Fernet en base. L'opérateur prépare manuellement un fichier contenant une clé Fernet valide, régulier, propriété de l'UID du service, mode `0600` (ou plus strict), dans un dossier parent appartenant à cet UID (ou root) et non inscriptible par le groupe/autres, sans lien symbolique (contrôle fait par `rpg_kit.secrets.read_private_file`). Configurer `MEDIA_CREDENTIAL_KEY_FILE`. Aucun secret n'est généré automatiquement ; sauvegarder séparément le fichier maître et protéger les sauvegardes. Sans fichier valide, seule l'option personnelle est désactivée, `/healthz` et le gratuit fonctionnent. Docker : préparer `.local/media-credentials/master.key`, puis ajouter `-f compose.personal.yaml` aux fichiers compose habituels. Le compose de base ne requiert pas ce répertoire.

Préparation exacte du dossier de clé (Docker, UID par défaut 10001 = `MEDIA_UID`, adapter si modifié dans `.env`) :

```
mkdir -p .local/media-credentials
# placer la clé Fernet dans .local/media-credentials/master.key (jamais committée)
chown -R 10001:10001 .local/media-credentials
chmod 700 .local/media-credentials
chmod 600 .local/media-credentials/master.key
```

Le dossier et le fichier doivent appartenir à l'UID du service (pas à votre utilisateur hôte), le dossier ne doit pas être inscriptible par le groupe/autres, le fichier doit être en mode `0600` et faire au plus 129 octets. Symptôme si l'une de ces conditions manque : l'option personnelle reste désactivée et le service journalise un avertissement `Personal models disabled: credential key file refused (PrivateFileError: Private file unavailable (insecure))` (la raison est `insecure`, `too_large` ou `invalid` ; le contenu de la clé n'est jamais journalisé). Un fichier absent n'émet qu'un message de niveau info (BYOK non configuré). Une clé de longueur ou de format invalide produit aussi un avertissement.

La rotation remplace la clé et augmente la version ; la révocation désactive l'association et efface son ciphertext. Les jobs anciens sont refusés, le ledger est conservé. Les empreintes de cache incluent propriétaire, identifiant et version de l'association. La clé n'apparaît ni dans les jobs, réponses, logs ni empreintes.

Avant association et génération, le plafond natif de la clé doit être inférieur ou égal au budget USD explicitement autorisé. Son crédit restant doit aussi être inférieur ou égal au budget restant de l'association, puis à la réservation restante du job après chaque reçu. Une augmentation du plafond, un reset du crédit ou un solde supérieur au montant encore autorisé bloque tout POST payant jusqu'à ajustement explicite. Ces comparaisons sont revérifiées dynamiquement avant l'envoi ; un dépassement réel malgré un plafond fournisseur conforme reste comptabilisé et suspend la génération.

Les dépenses personnelles d'un asset sont visibles uniquement par son propriétaire humain. Les autres comptes autorisés à lire le média (MJ ou service MJ) reçoivent `cost_amount: null` et `cost_status: "private"` dans REST et MCP ; le coût plateforme gratuit reste visible à zéro. Les vérifications d'appartenance après lecture du catalogue bloquent aussi la création d'un job, la réservation et l'envoi si l'accès a été retiré pendant cette lecture.

Un reçu sans statut final reste ambigu même si un montant est présent. Ce montant est conservé comme observation privée (`observed_usd`), séparée des coûts finaux (`actual_usd`). La réservation entière reste bloquée, sans publication ni nouvelle génération de l'association. Après un segment final puis un segment non final, seuls les coûts finalisés sont comptabilisés ; l'observation cumulée inclut le montant non final. La migration ajoute ce champ au registre existant sans modifier les coûts déjà finalisés.

Pour les anciens assets dépourvus de marqueur de financement, un coût positif est masqué aux autres comptes par défaut. Seul un marqueur explicite de financement plateforme permet son exposition ; aucun montant privé n'est remplacé par zéro.
