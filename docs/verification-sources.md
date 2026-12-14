# Vérification des sources musicales (Deezer, Music Assistant)

CDC « Pupitre d'ambiance » v1.0, lot 0 : PA-11 (Deezer intégré seulement après vérification) et PA-12 (Music
Assistant en option pour un hôte qui l'utilise, jamais une obligation). Vérification faite le 03/12/2026.

## Conclusion

| Source | Conclusion | Conséquence |
|---|---|---|
| Deezer | **Défavorable** | Pas d'intégration ; la [bibliothèque libre](library.md) reste la source par défaut et la seule |
| Music Assistant | **Faisable comme option limitée** à la sortie son de la pièce de l'hôte | À traiter au lot 4 (sources optionnelles) ; aucun impact sur le fonctionnement de base |

## Deezer (PA-11)

Constats :

1. **API publique : extraits de 30 s seulement.** Mesuré le 03/12/2026 sur `GET https://api.deezer.com/track/3135556`
   (sans compte) : morceau de 226 s, champ `preview` = MP3 de 479 827 octets à 128 kbit/s, soit 30 s. Les
   [guidelines Deezer](https://developers.deezer.com/guidelines) le confirment : utilisateur non connecté ou
   gratuit, « 30s. extract » ; titre complet seulement pour un abonné **Premium** connecté, via l'API ou les plugins.
2. **Lecteur officiel (widget) : 30 s aussi.** Le widget intégrable est limité à 30 s de musique (titres complets
   seulement pour les podcasts).
3. **Plus de nouvelles applications.** Le portail développeur affiche « We're not accepting new application creation
   at this time ». Déclaration de Deezer sur son forum (19/10/2025) : les abus de l'API, contraires aux conditions et
   aux accords avec les ayants droit, les ont conduits à « désactiver la possibilité de créer de nouveaux accès
   permettant l'utilisation de [leur] API par des particuliers ». Sans application, pas de connexion OAuth du membre,
   donc pas de titre complet, même pour un abonné Premium.
4. **Règles incompatibles avec le pupitre.** Les guidelines interdisent le stockage local de l'audio et l'exposition
   des URL de titres complets ; la lecture passerait par le lecteur Deezer de chaque appareil, avec un abonnement
   Premium par personne. Fondus, ducking et synchronisation pilotée par le serveur entre télé et écrans à distance ne
   seraient pas maîtrisés.

Conclusion : **défavorable**. Rien ne permet aujourd'hui de diffuser un titre complet Deezer dans une partie. À
revoir seulement si Deezer rouvre la création d'applications pour les particuliers ; il faudrait alors revérifier les
points 3 et 4.

## Music Assistant (PA-12)

Music Assistant (open source, serveur domotique de l'hôte, port 8095) expose une API WebSocket (`/ws`, documentation
générée sur `/api-docs` depuis la 2.7) ; depuis la 2.7, l'accès demande une connexion avec profils utilisateurs, et
l'action `play_media` accepte une URI ou une URL. La 2.7 ajoute un lecteur dans le navigateur (protocole Sendspin) et
un accès distant par WebRTC via Home Assistant Cloud ([annonce 2.7](https://www.music-assistant.io/blog/2025/12/17/music-assistant-2-7/)).

Faisabilité :

- **Possible** : un hôte qui a Music Assistant fournit l'adresse de son serveur, un jeton et le lecteur de la pièce ;
  la plateforme y envoie l'URL d'une piste de la bibliothèque (ou une source de son propre Music Assistant) et règle
  le volume par l'API.
- **Limites** : seule la pièce de l'hôte est servie. Les joueurs à distance gardent le lecteur de la plateforme.
  Le serveur de l'hôte est en général sur son réseau local, donc injoignable depuis la plateforme sans exposition ou
  relais. Le délai d'une commande de volume vers une enceinte réseau n'est pas garanti sous 200 ms (ducking), et la
  synchronisation avec les écrans à distance n'est pas maîtrisée. Les droits d'une source de l'hôte restent ceux de
  l'abonnement de l'hôte.
- **Hors v1 de base** : le CDC exclut toute dépendance à cette infrastructure (§4, PA-13). Le pupitre et la
  bibliothèque n'en ont pas besoin.

Conclusion : **faisable comme option** (sortie son de la pièce de l'hôte, choisie par l'hôte), à concevoir au lot 4
avec repli automatique sur le lecteur de la plateforme si le serveur ne répond pas. Rien n'est intégré au lot 0.

Lot 4 (14/12/2026) : l'option est intégrée par rpg-table (docs/ambiance.md, « Source musicale ») par l'API HTTP de
Music Assistant (`POST /api`, jeton Bearer), avec `source_url` de la bibliothèque. Deezer reste non intégré.
