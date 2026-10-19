# Revue indépendante — tâche 11

Verdict : **PASS pour le contrat media**, le 2026-10-19, sur les commits
`23fe6a2`, `6ff6853` et `d844d0f`. Arbre propre avant revue ;
`git show --check` passe pour les trois commits.

La route exige un JWT destiné à `rpg-media`, le scope `media:read`,
`token_use=service` et `sub=service/characters`. Elle vérifie via Hub l'activité
actuelle du service, son allocation MJ pour une campagne, l'activité du
propriétaire attendu et son appartenance à la campagne. Elle recontrôle le
service après les appels Hub du propriétaire. Le contrôle global Hub fonctionne
pour un portrait privé sans campagne et refuse la révocation du service.

La preuve exige les égalités exactes `Asset.owner_sub` et `Asset.campaign_ref`,
un asset portrait de MIME image et un job `done` lié à cet asset, au même
propriétaire, à la même campagne et à la même empreinte. Un portrait tiers révélé
reste refusé. Les erreurs d'asset non conforme et absent sont uniformes ; la
réponse de succès ne contient que `asset_ref` et `valid`, sans propriétaire ni
URL, et porte `Cache-Control: no-store`. Les routes de lecture conservent leurs
droits distincts.

Validation indépendante : `.venv/bin/pytest -q tests/test_ownership.py
tests/test_portrait_characters_integration.py` : **30 passed** (37,83 s).
Le test d'intégration utilise de vrais JWT Hub, les contrôles Hub HTTP,
`CharacterRepository.authorize_mutation/visible`, `IdentityVerifier` et
`AccessGateway`, avec bases séparées ; il couvre privé/campagne, tiers révélé,
exclusion, retrait d'allocation, révocation du service et panne Hub. Les tests
locaux couvrent aussi audience, scope, entrée stricte, job non terminé et
révocation pendant les appels du propriétaire.

Limite de portée : le helper de ce test déduit le propriétaire du vrai
`CharacterRepository`, mais aucune route de production de characters07 ne
consomme encore le contrat. L'intégration effective au flux d'association de
portrait doit être validée dans characters07/09. La preuve est ponctuelle : une
révocation postérieure au dernier contrôle Hub exige une nouvelle vérification
au prochain usage.
