# Revue indépendante finale — 2026-10-13

Verdict : **FAIL sur la définition de fini** ; aucun PASS global ni déploiement
validé. Base auditée : commit `3ba82c4`, arbre Git propre avant revue. Revue
Architecte indépendante du coder ; aucun code corrigé pendant cet audit.

## R1 — P1 — Aucune synthèse réelle accessible dans l'application

`SpeechProvider.cost_upper_bound` retourne toujours `None`
(`rpg_media/providers/speech.py:92`), sans surcharge dans OpenAI. OpenAI
retourne aussi un coût inconnu (`:167`). OpenAI image et Gemini présentent
le même blocage (`rpg_media/providers/images.py:260`, `:277`).
`JobQueue.submit` exige une borne connue avant de créer le job.

Reproduction exécutée sans réseau : base temporaire, membership MJ simulé,
budget 100 EUR, conversion USD/EUR 1, transports MockTransport interdisant
toute requête. Soumettre un portrait OpenAI, un portrait Gemini puis une
voix OpenAI renvoie respectivement `cost_unknown`, `cost_unknown`,
`cost_unknown` ; **zéro appel réseau**. Une clé et un budget positif ne
permettent donc pas d'activer ces fournisseurs. Fake speech produit une
tonalité, jamais une narration.

Le refus est sûr et explicitement documenté dans `docs/jobs.md` et
`docs/speech.md`, mais l'objectif exige la génération de voix et au moins
deux fournisseurs derrière une interface commune. Les tests directs des
adaptateurs avec réponses simulées ne prouvent pas leur utilisation via les
jobs REST/MCP. Le test `test_openai_binary_request_mock_only_and_unknown_cost`
confirme même le refus systématique de l'application.

Correction attendue : fournir une voie d'activation avec borne réellement
garantie et comptabilisation vérifiable, testée à travers les jobs et
façades, sans affaiblir le refus des coûts inconnus. Si aucun contrat de
facturation sûr n'est disponible, soumettre explicitement à Julien une
réduction du périmètre ; ne pas déclarer l'objectif actuel terminé.

## R2 — P2 — Fournisseurs factices sélectionnés implicitement en production — corrigé

`rpg_media/api/media.py:23` et `:29` choisissent toujours `fake-image` et
`fake-speech` lorsque le client omet provider. Aucune clé/modèle réel ne
change ce défaut ; la spec demande OpenRouter par défaut sous budget nul.
Le registre installe systématiquement les fixtures.

Reproduction exécutée : `ImageGeneration(image={type: portrait, prompt:
portrait, width: 1024, height: 1024})` choisit fake-image. La génération
réussie produit une image unie déterministe. `SpeechGeneration(speech={text:
Bonjour.})` choisit fake-speech avec format mp3, tandis que fake-speech
accepte seulement wav : `validate_format` renvoie `unsupported_format`.

Correction attendue : défaut réel configurable ou provider requis,
fournisseurs factices explicitement sélectionnés pour les tests et modes
autorisés ; aligner les formats par défaut sans substitution silencieuse.
Ajouter une preuve de comportement identique REST/MCP avec configuration
de production.

Re-revue indépendante ciblée du commit `b659ccc` : **PASS R2**. Les modèles
partagés REST/MCP sélectionnent désormais `openrouter-image` et
`openai-speech`, conservant MP3 pour la voix. Une configuration absente
produit `provider_unavailable` sans repli factice ; les fixtures exigent un
choix explicite. Les descriptions et exemples concordent avec ces défauts.
Cinq cas ajoutés couvrent les deux fournisseurs absents, la génération
OpenRouter simulée avec cache REST/MCP partagé, le refus OpenAI avant HTTP
si coût inconnu et le refus MP3 explicite de fake-speech. Audit du diff et
des assertions : aucun défaut bloquant R2.

Preuve runtime transmise par root sur ce commit : **86 passed in 18.92s**
hors sandbox. La relance indépendante ciblée a bloqué dans TestClient sous
sandbox ; la demande d'exécution hors sandbox a été interrompue. Cette
re-revue n'ajoute donc pas de nouvelle preuve runtime indépendante. À cette
date, R1 et Docker restaient ouverts ; le verdict global FAIL était maintenu.

## Docker 08 — validation et revue du 2026-10-14

Accès au moteur rétabli par un shell `sg docker`, moteur 29.4.0. Build réussi
et script commité `scripts/docker-smoke.py` exécuté : Compose et override
validés syntaxiquement, santé HTTP 200, OpenAPI, accès anonyme HTTP 401,
UID 10001, rootfs readonly, volume conservé après restart et HEALTHCHECK
`healthy`. Seuls le conteneur et le volume temporaires dédiés ont été nettoyés.
Image : `sha256:17a4ddf0d177c649c604e2be35e755723530396d226dfad3e567df89b69b8b4b`.

Revue indépendante du commit `947b45f` : **PASS 08** sur l'audit statique et
les preuves runtime du coder. La relance du reviewer a été interrompue au
contrôle d'approbation et n'est pas revendiquée comme preuve indépendante.
Le déploiement Traefik/NAS, l'identité hub réelle et les fournisseurs distants
restent hors périmètre de cette validation. Détails : [Docker](docker.md).

## Vérifications et limites

| Point | Preuve / résultat |
| --- | --- |
| Travail commité avant revue | Git propre, HEAD 3ba82c4 ; tâches 01–07 done et revues PASS consignées |
| Stockage, sécurité JWT/scopes, isolation, fichiers privés | Audit statique et suite storage/REST/MCP PASS |
| Jobs, déduplication, quotas, budget nul, interruption, coût réel connu | Audit statique et tests jobs/speech PASS ; refus sûr des coûts inconnus |
| Provenance/cache | Empreinte inclut portée propriétaire/campagne et provenance ; tests PASS |
| REST/MCP | Façades communes, HTTP/stdio et contrôles token-file ; suite PASS |
| Images multi-fournisseur et voix réelle via application | R1 ; adaptateurs simulés seulement pour fournisseurs payants |
| Docker | Build/runtime local PASS, commit 947b45f et revue indépendante 08 PASS ; droits appliqués via sg docker |
| Suivi hub03 | Fichier de tests lu : vrais IdentityVerifier media production/JWKS et HubMembership ; exécution ciblée empêchée par dépendance argon2 absente dans l'environnement media |
| Configuration de déploiement réelle | Non validée ; aucun déploiement effectué |

Commande media : `.venv/bin/python -m pytest -q -o faulthandler_timeout=20`
→ **81 passed in 18.69s**, sans appel fournisseur réel. `git diff --check`
→ PASS avant ajout du présent rapport.

Commande intégration : `PYTHONPATH=/home/julieny/rpg-platform/rpg-hub
.venv/bin/python -m pytest -q -rs -p no:cacheprovider
/home/julieny/rpg-platform/rpg-hub/tests/test_identity_integration.py
-k 'actual_media or real_media_membership'` → erreur de collection,
`ModuleNotFoundError: No module named 'argon2'`. Aucun PASS runtime hub03
nouveau revendiqué.

Le prérequis Docker 08 est satisfait. R1 reste ouvert et attend le choix de
comptabilisation payante de Julien. Ne pas passer l'objectif en done ni
cocher la définition de fini complète avant sa résolution.

## Tâche 09 — politique images par campagne, revue du 2026-10-14

Base auditée : `933ac87`, puis correctif commité `fe0d1bc`.
Verdict indépendant : **PASS pour le volet images uniquement**. La décision
humaine est mise en œuvre : liste de modèles approuvée par Julien, prix
vérifiés nuls, aucun repli payant, disponibilité et délai best effort. Le MJ
humain courant ou son joueur responsable peut régler le défaut par campagne.
La voix conserve son contrat ; la clarification de son périmètre reste sans
réponse. Ce PASS ne clôt ni R1 globalement ni la définition de fini de 09.

Audit ciblé : scopes et appartenance actuelle au hub, isolation des campagnes,
délégation réservée au MJ, refus des services en modification, transaction de
politique et recontrôle de la délégation persistée. La sélection réelle
refuse les modèles hors liste et les adaptateurs payants ; le worker revalide
la liste, le catalogue gratuit et les plafonds zéro. Les jobs et leur cache
conservent le modèle sélectionné lors de la soumission, sans appel fournisseur
dans cette soumission ; REST et MCP passent par les mêmes opérations core.

### R3 — P2 — exclusion pendant l'attente du catalogue — corrigé

Dans `933ac87`, `JobQueue.patch_policy` vérifiait le hub avant l'attente du
catalogue, puis écrivait sans recontrôle de l'acteur et de la cible éventuelle.
Reproduction indépendante sans réseau : bloquer `validate_free_model` sur un
événement, exclure le MJ dans le membership simulé, libérer l'événement.
Résultat initial : `PATCH_SUCCEEDED_AFTER_GM_REMOVAL test/one`.

`fe0d1bc` recontrôle la cible puis l'acteur après le catalogue, immédiatement
avant la transaction sans nouveau point d'attente ; le contrôle de la
délégation persistée sous verrou est conservé. La même reproduction donne
désormais `PATCH_AFTER_GM_REMOVAL forbidden POLICY_UNCHANGED True`.

Preuves runtime indépendantes : `.venv/bin/python -m pytest -q
tests/test_campaign_policy.py -k 'not rest_mcp'` donne **11 passed, 1
deselected in 4.76s** après correction ; les cas couvrent notamment exclusion
du MJ, du joueur responsable, de la cible et hub indisponible durant le
catalogue. Avant correction, les sept cas ciblés existants passaient, mais
la reproduction indépendante exposait R3. Le cas TestClient REST/MCP est
audité statiquement, sans nouvelle exécution indépendante ici.

Preuves transmises par le développeur sur `fe0d1bc` : ciblés **33 passed**,
suite complète hors sandbox **98 passed in 24.45s**, `git diff --check` PASS.
Aucun fournisseur réel appelé. Cette revue ne renouvelle pas les validations
Docker, déploiement ou intégration hub réelle.

Validation Docker du coder après `fe0d1bc` : reconstruction PASS et
`sg docker -c 'python3 scripts/docker-smoke.py'` PASS (configuration,
HTTP, UID, rootfs readonly, persistance après restart et HEALTHCHECK).
Image : `sha256:998e0af254dff8fdf8aacc374ab57f48a0fcb5d5c3aeace58c984af601740e53`.
Les ressources temporaires dédiées ont été nettoyées ; aucun déploiement ni
appel réel de fournisseur.
