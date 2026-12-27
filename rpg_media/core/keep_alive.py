"""Connexions gardées vers le hub (YVE-484), même réserve que rpg-table (YVE-377).

Lire un fichier vérifie chaque campagne du compte auprès du hub : une nouvelle connexion chiffrée par vérification
coûtait environ 70 ms en préprod, soit 7 s pour 84 campagnes."""
import asyncio

import httpx

# Sous les 5 s d'inactivité au bout desquelles uvicorn ferme : une écriture ne part pas sur une connexion qui se ferme.
IDLE_SECONDS = 4


class KeepAlive(httpx.AsyncBaseTransport):
    """Réserve de connexions commune à des clients de courte durée. Seule la connexion est partagée : en-têtes, délais et
    cookies restent ceux de chaque client. Fermer un client ne ferme pas la réserve ; `shut` le fait, à l'arrêt."""

    def __init__(self):
        self._context = httpx.create_ssl_context(trust_env=False)
        self._pool = self._loop = None

    def _current(self):
        # Une connexion asyncio n'est utilisable que dans la boucle qui l'a ouverte.
        loop = asyncio.get_running_loop()
        if self._pool is None or self._loop is not loop:
            self._loop = loop
            self._pool = httpx.AsyncHTTPTransport(verify=self._context, trust_env=False,
                limits=httpx.Limits(max_connections=None, max_keepalive_connections=20, keepalive_expiry=IDLE_SECONDS))
        return self._pool

    async def handle_async_request(self, request):
        return await self._current().handle_async_request(request)

    async def aclose(self):
        """Appelé par chaque client à sa fermeture : la réserve reste ouverte."""

    async def shut(self):
        pool, loop, self._pool, self._loop = self._pool, self._loop, None, None
        if pool is not None and loop is asyncio.get_running_loop():
            await pool.aclose()
