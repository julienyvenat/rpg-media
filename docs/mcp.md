# MCP media

HTTP Streamable sur `/mcp`, stdio via `rpg-media mcp`. SDK officiel MCP,
six outils dont service_info public ; les cinq outils média sont protégés.
Descriptions : moment approprié pour générer, limites de coût, fournisseurs
factice et absence de garantie de gratuité/disponibilité. Aucun base64 audio
ou image retourné.

generate_image et generate_speech prennent `body`, identique au JSON du POST
REST correspondant. get_job prend ident UUID et wait_seconds 0..30. cancel_job prend ident UUID :
annulation d'un job anticipé encore en file, comme `POST /api/v1/jobs/{uuid}/cancel`.
get_asset prend ident UUID et lang en/fr. list_styles prend universe_ref,
type, lang, limit 1..200 (défaut 50) et offset >=0.

Les outils appellent le même JobQueue/AssetStore et les mêmes fonctions de
sérialisation que REST : IDs, provenance, coûts, segments, styles et
autorisations concordent. Génération : media:generate et contrôle courant hub,
y compris cache. Lectures : media:read et visibilité par propriétaire/campagne.
Les erreurs métier sûres sont des CallToolResult isError avec l'enveloppe
commune error/request_id. Le JSON structuré est aussi fourni en contenu texte.

HTTP : Bearer dans les headers de l'appel, aucune identité dans les arguments
des outils, aucun repli vers un fichier local. Stdio : RPG_TOKEN_FILE privé,
régulier, mode 600 ou 400, appartenant à l'UID du processus, dans un dossier
non lien symbolique appartenant à cet UID ou à root sans écriture
groupe/autres, sans symlink/FIFO ; lecture par `rpg_kit.secrets`, ouverture
non bloquante, taille max 16 Kio et relecture/vérification RS256 avant chaque
outil protégé. Son
absence ou un JWT invalide refuse les outils privés ; service_info reste public.
Les jetons conservent audience rpg-media et issuer/JWKS configurés.

Un worker exclusif accompagne le lifespan HTTP ou stdio. Fermeture : arrêt
du worker puis base fermée ; jobs interrompus non rejoués automatiquement.
Les événements mcp_tool vont en JSON sur stderr : outil, UUID, statut, durée,
sans texte, credential ni valeur d'entrée. HTTP reprend X-Request-ID corrélé ;
chaque invocation stdio reçoit un nouvel UUID. stdout est réservé au protocole.

Voir [REST](rest.md) pour le registre des fournisseurs et la configuration
du contrôle hub. Aucune exemption d'autorisation ou de budget pour les agents.

## Politique campagne image

`get_campaign_media_policy` et `update_campaign_media_policy` utilisent le
même core que les GET/PATCH REST ; scopes `media:read`/`media:generate`,
`campaign_ref` et corps `image_model`/`responsible_sub`. Voir
[politique campagne](campaign-policy.md) pour délégation et refus sûr.

Modèles personnels images/voix : [association OpenRouter](personal-models.md), choix `personal_model_id` explicite, propriétaire humain seulement, facturation par le fournisseur au compte utilisateur. Défauts gratuits inchangés ; aucune garantie bancaire sur le plafond fournisseur.

`set_asset_visibility(ident, body)` partage le service REST de
[publication de campagne](visibility.md). `get_asset` expose `visibility_version`
et vérifie le rôle actuel au hub ; joueur de campagne : assets révélés seulement.
