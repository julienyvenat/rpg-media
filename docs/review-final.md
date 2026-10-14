# Revue indépendante finale — 2026-10-14

**Verdict global du service : PASS sur `ca17921`.** Aucun défaut bloquant restant identifié. Code commité et arbre propre avant revue ; reviewer Architecte indépendant du développement, sans correction du code métier. Docker final build/runtime local PASS. Aucun déploiement ni appel fournisseur réel effectué.

Décisions Julien appliquées : gratuit best effort pour images **et voix**, défaut par campagne confié au MJ ou à un joueur responsable ; modèles payants personnels facultatifs financés sur les comptes des utilisateurs, via leurs clés OpenRouter, sans refacturation plateforme.

## Définition de fini

| Critère | Vérification et résultat |
| --- | --- |
| Images et voix via au moins deux fournisseurs, interface commune et factices | PASS du contrat applicatif : interfaces ImageProvider/SpeechProvider et fixtures explicites. Le test indépendant exécute des jobs de deux origines image OpenAI/Google et deux origines voix OpenAI/Mistral derrière OpenRouter, avec identifiants fictifs et réponses simulées. Les adaptateurs directs OpenAI/Gemini sont conservés mais leur sélection payante directe demeure désactivée lorsque le coût est inconnu ; ils ne sont pas comptés comme des parcours validés. Aucune prétention de toutes les clés API directes ou de générations distantes. |
| Jobs asynchrones, cache par empreinte, quotas et plafonds configurables | PASS : jobs persistés, worker, cache propriétaire/campagne/provenance/modèle/version ; réservations atomiques, quotas utilisateur/campagne ; registres plateforme EUR et personnel USD séparés. Limite native personnelle et restant comparés au budget autorisé. Protection préalable et ledger cumulatif, aucune garantie de plafond bancaire fournisseur. |
| Assets et métadonnées, URL stable | PASS : blobs persistés, type/univers/prompt/fournisseur/modèle/coût, URL privée stable. Segments vocaux ordonnés et aucun asset partiel publié sur échec. Montants personnels privés au propriétaire, y compris assets historiques positifs sans marqueur explicite de paiement plateforme. |
| REST et MCP couverts | PASS : mêmes opérations core et vues, scopes, contrôles propriétaire/services, erreurs sans secret, HTTP/stdio. Suite développeur et audit statique ; tests indépendants supplémentaires sur contrats core et vues. |
| Image Docker | PASS : build final ca17921, syntaxe Compose base/personnel/Traefik et smoke local santé/OpenAPI/401/UID/readonly/persistance/HEALTHCHECK. Preuves root, distinctes des tests reviewer. |
| Revue finale | PASS indépendant du code, des contrats et de la définition de fini du service, avec les limites de validation explicites ci-dessous. |

Le critère multi-fournisseur est prouvé par plusieurs origines sélectionnables à travers OpenRouter, suivant la décision utilisateur. Le test exécute réellement les jobs locaux de ces quatre origines simulées. Disponibilité distante best effort. Les listes de modèles approuvés sont vides par défaut : leur remplissage et les clés opérateur sont des prérequis de configuration, aucun identifiant réel inventé. Le fichier Fernet privé 0600 est facultatif et nécessaire seulement au parcours personnel.

## Contrats vérifiés

- Gratuit images : catalogue et prix explicitement nuls, routage sans repli payant et prix maximaux zéro. Gratuit voix : catalogue speech, tarifs connus nuls et clé native de crédit zéro avant POST /audio/speech. Texte inchangé, voix explicite, MP3 binaire ; aucun paramètre de routage chat supposé applicable au TTS.
- Politique campagne : MJ humain ou joueur responsable courant, délégation réservée au MJ, recontrôle acteur/cible après catalogue, transaction sans nouvelle attente. Modèle figé dans le job ; worker recontrôle liste et configuration.
- Personnel : propriétaire humain actif seul, consentement personal_model_id explicite, aucun repli automatique ; Fernet, fichier maître régulier exactement 0600, refus symlink et désactivation de cette seule option si fichier absent/invalide. Rotation/révocation invalident les anciennes versions. Migrations additives pour bases existantes.
- Avant POST : après I/O catalogue/clé, vérification du compte personnel puis de la campagne comme dernière lecture distante, snapshot/version personnel ensuite sans attente. Même garde pour gratuit/payant ; copie du provider gratuit par job évitant les callbacks partagés.
- Facturation : factures finales vérifiées en actual_usd, observations provisoires séparées en observed_usd, coût plateforme des jobs personnels zéro EUR. Reçu vocal vérifié par identifiant/modèle via GET /generation ; coût final conservé même sur génération incomplète/média invalide. Coût inconnu/provisoire/interruption : réservation entière conservée, aucun rejeu automatique POST. Dépassement : vrai coût enregistré, publication refusée et nouvelles générations suspendues. Les plafonds natifs peuvent être dépassés par le fournisseur après appel, comme le documente le parcours personnel.
- Confidentialité : MJ tiers/services lisent les médias autorisés sans obtenir clé ou montant personnel. Vues REST/listes/MCP sensibles au propriétaire ; montant privé null et statut private, jamais un faux zéro connu. Erreurs, logs, jobs, empreintes et OpenAPI ne contiennent pas les credentials.

## Défauts constatés puis corrigés

| Référence | Défaut initial | Correction et revalidation |
| --- | --- | --- |
| R1/P1 | Aucune voix réelle utilisable lorsque le coût des adaptateurs directs était inconnu | Clos par décisions Julien et parcours applicatifs : gratuit strict best effort, ou modèle personnel OpenRouter avec coût facturé vérifiable. Adaptateurs directs à coût inconnu toujours refusés. Jobs personnels image/voix PASS. |
| R2/P2 | Fixtures sélectionnées implicitement | Défauts réels OpenRouter communs REST/MCP ; factices sur choix explicite seulement. Revue antérieure PASS, contrat conservé. |
| R3/P2 | Écriture politique après exclusion pendant catalogue | Appartenances recontrôlées après I/O et délégation sous verrou ; revalidation indépendante antérieure PASS. |
| R4/P1 | Clé native au-dessus du budget personnel autorisé acceptée | Comparaison limite native et restant en création/remplacement/préparation/génération ; refus avant POST, PASS indépendant. |
| R5/P1 | Facture vocale connue perdue sur reçu final échoué ; réserve libérée sur coût provisoire | Coût final propagé sur erreur ; finalité distinguée, observation séparée et réservation conservée si non final ; PASS indépendant. |
| R6/P2 | Job personnel persisté après exclusion pendant catalogue | Recontrôle campagne après préflight avant cache/réservation ; PASS indépendant. |
| R7/P2 | Montants personnels visibles par MJ/services, y compris historiques | Vues propriétaire et masquage conservateur hors paiement plateforme explicite ; quatre cas indépendants PASS. |
| R8/P1 | POST gratuit après exclusion pendant préflight ; ordre du dernier contrôle paid incorrect | Garde finale campagne après I/O pour gratuit/payant, snapshot personnel sans attente ; PASS indépendant gratuit et audit de l'ordre callback. |

Commits principaux : fd8fb16, 7c7cd38, 7206b32, 92f1713, 97fde89, 1de9146, 465d0a0, ca17921.

## Preuves distinguées

**Reviewer indépendant** : première revue 7206b32, six reproductions adversariales FAIL révélant R4–R8, sans PASS prématuré. Sur ca17921, suite temporaire indépendante : **10 passed in 6.58s**. Tests conservés dans `tests/test_review_financing.py`, sans duplication de credentials ou fixtures : `.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_review_financing.py` → **10 passed in 6.48s**, hors sandbox, exclusivement MockTransport, clés fictives et bases temporaires. Couvre plafond natif, facture vocale échouée, exclusion pendant soumission, confidentialité MJ/service et historique, exclusion gratuite avant POST, deux origines image/voix via jobs, reçu provisoire conservant la réservation. Revue statique finale chiffrement/migrations/isolation/scopes/erreurs/vues/snapshots/registres ; git diff --check PASS.

**Développeur, preuves transmises** : suite complète finale **183 passed in 44.37s** ; ciblés **106 passed in 26.77s** ; helper voix **70 PASS** ; diffcheck PASS. Ces suites ne sont pas revendiquées comme de nouvelles exécutions indépendantes du reviewer.

**Root, intégration hub/media réelle locale** : `PYTHONPATH=/home/julieny/rpg-platform/rpg-hub .venv/bin/python -m pytest -q -rs -p no:cacheprovider /home/julieny/rpg-platform/rpg-hub/tests/test_identity_integration.py -k 'actual_media or real_media_membership'` → **2 passed, 8 deselected in 6.58s**. Vrais modules media IdentityVerifier en mode production/JWKS et HubMembership, rotation/audience/refus dev, exclusion/révocation/allocation hub ; transport local simulé, aucun fournisseur facturé. Prérequis hub installés dans environnement de développement, sans modification des dépendances de production media.

**Configuration production, audit statique reviewer** : Compose impose MEDIA_DEVELOPMENT=false, issuer/JWKS/origin hub.jdr.yvenat.eu, token-file via bind readonly sans création automatique ; overlay Traefik TLS websecure, backend port 8000. Configuration et intégration locale ne constituent pas un déploiement réel.

**Root, Docker final ca17921** : build PASS, image `sha256:9d21c95d0eb5dd922eaa116985077ed1197fa5dd1ea28b643dd72c92136e5fa9` ; syntaxe Compose base + personnel + Traefik config --quiet PASS. Smoke runtime final **PASS** : healthz 200, OpenAPI, anonyme 401, UID 10001, rootfs readonly, volume conservé après restart, HEALTHCHECK healthy. Conteneur et volume temporaires dédiés supprimés. Aucune relance indépendante Docker revendiquée ; tâche 08 préalablement validée par revue indépendante.

Sources officielles du contrat agrégé : [images et catalogues OpenRouter](https://openrouter.ai/docs/guides/overview/multimodal/image-generation), [voix OpenRouter](https://openrouter.ai/docs/guides/overview/multimodal/tts), [limites et dépassements possibles](https://openrouter.ai/docs/api_reference/limits). Aucune validation distante payante, aucun déploiement NAS/Traefik réel ni garantie de disponibilité des modèles gratuits revendiqués.
