# Jobs, cache et budget

`core.jobs.JobQueue` fournit `submit`, `get`, `wait` (0–30 secondes),
`start` et `stop`. Les façades REST/MCP intégreront ce service dans leurs
propres tâches. Aucun appel réel n'est exécuté par les tests.

Les jobs et réservations sont durables dans SQLite. Une transaction
`BEGIN IMMEDIATE` protège déduplication, quotas glissants sur 24 heures
et réservation. L'index unique couvre les empreintes non échouées : un
cache hit renvoie le même job et les mêmes assets sans nouvelle réservation
ni consommation de quota. Un échec nécessite une nouvelle soumission explicite, ou
`JobQueue.regenerate` (voir [REST](rest.md)) qui relance la même demande pour le même
propriétaire, avec une nouvelle réservation : la réservation ambiguë de l'essai en échec
reste comptée.

**Priorité** (CDC « Accès rapide aux tables », lot 5, ART-15) : `priority` vaut `normal` (défaut) ou `anticipated`
(préparation de ce qui arrive bientôt en partie), réservé à l'autorité de préparation (service `media:prepare`,
voir [préparation](preparation.md)) : tout autre demandeur reçoit `forbidden`, un joueur ne double jamais la file. Le worker, seul sur la carte graphique, prend d'abord les jobs
anticipés, puis les autres, puis la musique générée et les portraits animés (priorité −1, [musique](music.md),
[portrait animé](local-gpu.md#portrait-animé-dune-réplique-cdc-identité-des-pnj-v12-id-14) : jamais pendant une partie,
le job attend alors en file) et les images en priorité `background` (regénérées après un changement de style de
l'univers, direction artistique par univers, lot 4, §7 : même rang que la musique, et sur le PC de calcul elles attendent
aussi la fin de la partie), chacun dans l'ordre d'arrivée. La priorité reste hors de l'empreinte : la demande réelle
qui suit une demande anticipée retrouve le même job, et une demande anticipée fait passer devant un job ordinaire
identique encore en file (jamais l'inverse). La voix en direct de la table (`/api/v1/speech/live`) ne passe pas par
cette file : elle n'attend jamais un job, anticipé ou non. Le service n'a pas de transcription vocale ; quand elle
arrivera, elle suivra le même chemin direct, devant la file. `JobQueue.cancel` annule un job anticipé devenu
improbable tant qu'il attend : `failed` / `cancelled`, réservation rendue, rien n'est parti chez le fournisseur ; un job
déjà en cours ou fait est rendu tel quel, son média reste pour plus tard (ART-18). Un job annulé ne compte pas dans
le quota glissant de son demandeur : un groupe qui change de chemin n'épuise pas celui de la préparation.

L'empreinte SHA-256 inclut le propriétaire, la campagne, la provenance
complète, le prompt original et effectif, l'univers, le style et sa version,
la langue, les dimensions, la grille, le fournisseur, son modèle et sa
version de configuration. Une modification de template ou de paramètres
fournisseur exige de changer sa version. Aucun JWT ni clé n'est persisté.
Le contenu `Job.request` reste interne : les façades doivent sérialiser les
champs publics explicitement et cacher le contexte d'autorisation.

L'appartenance actuelle auprès du hub est vérifiée à la soumission, y
compris avant un cache hit, puis avant l'appel du worker. La dépendance
`membership` doit renvoyer le rôle courant ; rôle changé, exclusion et
indisponibilité échouent fermement. Une génération sans campagne nécessite
un compte utilisateur encore actif. Les services nécessitent une campagne
et le rôle MJ. La dépendance par défaut refuse tout appel : le client hub
sera branché avec le contrat hub lors de l'intégration REST. Les tests
injectent uniquement une simulation de ce contrôle.

Le plafond global, cumulatif pour cette base, vaut **0 EUR** par défaut.
`Limits.from_env` lit `MEDIA_BUDGET_EUR`, `MEDIA_USER_DAILY_QUOTA` (100),
`MEDIA_CAMPAIGN_DAILY_QUOTA` (500), `MEDIA_PREPARE_DAILY_QUOTA` (2000, compte de service préparateur,
voir [préparation](preparation.md)) et `MEDIA_USD_TO_EUR` (absent par défaut).
Les montants sont comptés en micro-euros entiers, arrondis vers le haut.
Une estimation seule ne suffit pas : `cost_upper_bound` doit garantir une
borne avant facturation. Fake garantit zéro ; OpenRouter impose à chaque
appel un catalogue explicitement gratuit et quatre plafonds nuls. OpenAI
et Gemini ne déclarent aucune borne garantie et restent refusés par le
worker, même sous plafond positif. Leur activation payante exige une borne
réelle imposée par l'adaptateur. Toute conversion USD non nulle nécessite
un taux EUR explicitement configuré ; aucun taux n'est supposé.

Le coût connu réconcilie la réservation. Avant tout appel, un refus libère
la réservation ; après un envoi, un timeout, un coût inconnu ou un résultat
ambigu la conserve. Un coût supérieur à la borne échoue avec
`provider_contract_violation`, sans publication de l'asset. Les réservations
ambiguës nécessitent une réconciliation après vérification de la facture,
à traiter par une future opération administrative explicite.

Un verrou de fichier exclusif autorise un seul worker pour ce répertoire.
Au démarrage, les jobs `running` deviennent `failed/worker_interrupted` ;
leurs réservations sont conservées et ils ne sont jamais rejoués. Les jobs
`queued` reprennent normalement. Le worker appelle le fournisseur hors
transaction SQL ; une attente HTTP n'immobilise pas la boucle asyncio.
Les quotas comptent les tentatives acceptées, y compris celles échouées.
