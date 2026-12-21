from mcp.server.mcpserver import MCPServer

from app.mcp.tools.commerce import register_commerce_tools

mcp = MCPServer("twiggy-genie")
register_commerce_tools(mcp)
