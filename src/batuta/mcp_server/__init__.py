from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from batuta.mcp_server.http_server import BatutaControlHttpServer
    from batuta.mcp_server.prompts import MCP_BRIDGE_SYSTEM_PROMPT, format_interrupt_for_modality
    from batuta.mcp_server.protocol import McpJsonRpcHandler, build_fastmcp_server, run_stdio_server
    from batuta.mcp_server.service import BatutaControlService

_EXPORTS: dict[str, str] = {
    "BatutaControlHttpServer": "batuta.mcp_server.http_server",
    "MCP_BRIDGE_SYSTEM_PROMPT": "batuta.mcp_server.prompts",
    "format_interrupt_for_modality": "batuta.mcp_server.prompts",
    "McpJsonRpcHandler": "batuta.mcp_server.protocol",
    "build_fastmcp_server": "batuta.mcp_server.protocol",
    "run_stdio_server": "batuta.mcp_server.protocol",
    "BatutaControlService": "batuta.mcp_server.service",
}


def __getattr__(name: str) -> Any:
    mod_name = _EXPORTS.get(name)
    if mod_name is not None:
        import importlib

        mod = importlib.import_module(mod_name)
        return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "MCP_BRIDGE_SYSTEM_PROMPT",
    "BatutaControlHttpServer",
    "BatutaControlService",
    "McpJsonRpcHandler",
    "build_fastmcp_server",
    "format_interrupt_for_modality",
    "run_stdio_server",
]
