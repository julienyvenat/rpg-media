from __future__ import annotations

from mcp.server.mcpserver import MCPServer


def create_mcp() -> MCPServer:
    server = MCPServer("rpg-media", instructions="Service rpg-media de la plateforme JDR.")

    @server.tool(description="Vérifier que le service rpg-media répond et connaître sa version.")
    def service_info() -> dict:
        return {"service": "rpg-media", "version": "0.1.0"}

    return server
