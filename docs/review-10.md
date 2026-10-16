# Revue indépendante et sécurité — tâche 10

Verdict : **PASS**, le 2026-10-16, commit `1bc418f`, reviewer indépendant du
développeur. La publication passe réellement par REST/MCP ; aucune donnée
revealed n'est injectée en SQL pour la preuve d'intégration.

Contrôles : scope réel media:generate et MJ courant humain/service alloué,
appartenance relue au hub avant mutation et retry, campagne existante immuable,
refus propriétaire/admin sans droit de campagne, panne fermée. Version et reçu
sont écrits avec la publication sous transaction ; conflits sans effet,
idempotence durable et migration additive conservant fichiers et provenance.

Les lecteurs de campagne, y compris le créateur joueur, ne lisent que les assets
révélés ; metadata, fichier, MCP, listes et totaux partagent cette politique.
Les contrôles précèdent aussi un éventuel 304. Réponses privées no-store,
aucun JWT dans les URL ; le fichier demeure authentifié.

Vérification indépendante : `pytest -q tests/test_visibility.py
tests/test_visibility_real_hub.py` : **4 PASS, zéro skip, en10,24s**.
Le vrai hub HTTP émet les JWT et vérifie l'appartenance ; un job image produit
un PNG non révélé, puis publication, lecture joueur, révocation, deux campagnes,
exclusion, révocation machine et panne sont exercées. Les tests locaux couvrent
MCP, validation stricte, concurrence, migration et redémarrage. `git show --check
1bc418f` PASS et arbre propre avant rapport. Suite développeur : 197 PASS.

L'intégration de sélection/rendu d'une carte reste revue dans table05 ; la
génération distante payante, TLS/proxy et un parcours UI complet ne sont pas
prouvés ici. Cette dépendance de publication de table05 est satisfaite.
