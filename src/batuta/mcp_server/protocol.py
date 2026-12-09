import asyncio
import importlib.util
import json
import sys
from typing import Any

from batuta import __version__ as BATUTA_VERSION
from batuta.mcp_server.prompts import MCP_BRIDGE_SYSTEM_PROMPT
from batuta.mcp_server.service import BatutaControlService

_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_pending_approvals",
        "description": "List all LangGraph workflow threads paused at HITL interrupts.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_interrupt_context",
        "description": "Fetch full InterruptReviewPayload and modality-formatted summary for a thread.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string"},
                "modality": {"type": "string", "enum": ["cli", "mobile", "voice"]},
            },
            "required": ["thread_id"],
        },
    },
    {
        "name": "submit_human_decision",
        "description": "Submit APPROVE, REVISE, or ABORT decision with reviewer identity attestation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string"},
                "action": {"type": "string", "enum": ["APPROVE", "REVISE", "ABORT"]},
                "reviewer_identity": {"type": "string"},
                "feedback": {"type": "string"},
            },
            "required": ["thread_id", "action", "reviewer_identity"],
        },
    },
    {
        "name": "inject_priority_feature",
        "description": "Inject a Track A feature request (priority 80..100) and preempt active Track B.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "spec": {"type": "string"},
                "target_files": {"type": "array", "items": {"type": "string"}},
                "priority": {"type": "integer", "minimum": 80, "maximum": 100},
            },
            "required": ["title", "spec", "target_files"],
        },
    },
    {
        "name": "pause_or_preempt_worker",
        "description": "Signal active Track B workers to pause cleanly at the next node boundary.",
        "inputSchema": {
            "type": "object",
            "properties": {"thread_id": {"type": "string"}},
        },
    },
    {
        "name": "review_knowledge_entry",
        "description": "Validate, quarantine, or prune an entry in .batuta/knowledge/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entry_id": {"type": "string"},
                "action": {"type": "string", "enum": ["VALIDATE", "QUARANTINE", "PRUNE"]},
                "reviewer_identity": {"type": "string"},
            },
            "required": ["entry_id", "action", "reviewer_identity"],
        },
    },
]

_RESOURCE_DEFINITIONS: list[dict[str, Any]] = [
    {
        "uri": "workflow://threads/active",
        "name": "Active Workflow Threads",
        "mimeType": "application/json",
    },
    {
        "uri": "workflow://interrupts/pending",
        "name": "Pending HITL Interrupts",
        "mimeType": "application/json",
    },
    {
        "uri": "workflow://backlog/queue",
        "name": "Dual-Track Backlog Queue",
        "mimeType": "application/json",
    },
    {
        "uri": "knowledge://store/status",
        "name": "Living Codebase Memory Status",
        "mimeType": "application/json",
    },
]

_RESOURCE_TEMPLATES: list[dict[str, Any]] = [
    {
        "uriTemplate": "workflow://tickets/{ticket_id}/audit-bundle",
        "name": "Ticket Audit Bundle",
        "mimeType": "application/json",
    }
]


def _rpc_ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_err(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _format_tool_result(tool_out: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(tool_out)}],
        "structuredContent": tool_out,
        "isError": False,
    }


def _format_resource_result(uri: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(data),
            }
        ]
    }


def _format_prompt_result(formatted_summary: str) -> dict[str, Any]:
    # MCP PromptMessage.role strictly permits "user" | "assistant" (not "system")
    return {
        "description": "Batuta HITL Interrupt Review Prompt",
        "messages": [
            {
                "role": "assistant",
                "content": {"type": "text", "text": MCP_BRIDGE_SYSTEM_PROMPT},
            },
            {
                "role": "user",
                "content": {"type": "text", "text": formatted_summary},
            },
        ],
    }


class McpJsonRpcHandler:
    """JSON-RPC 2.0 Model Context Protocol handler for stdio and Streamable HTTP transports."""

    def __init__(self, service: BatutaControlService) -> None:
        self.service = service

    @staticmethod
    def _validate_request(request: Any) -> tuple[Any, str, dict[str, Any]] | dict[str, Any] | None:
        if not isinstance(request, dict):
            return _rpc_err(None, -32600, "Invalid Request: JSON-RPC payload must be an object")
        if request.get("jsonrpc") not in (None, "2.0"):
            return _rpc_err(
                request.get("id"), -32600, "Invalid Request: jsonrpc version must be '2.0'"
            )
        method = str(request.get("method") or "")
        if not method:
            return _rpc_err(request.get("id"), -32600, "Invalid Request: missing method")
        if method.startswith("notifications/") or "id" not in request:
            return None
        params = request.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            return _rpc_err(request.get("id"), -32602, "Invalid params: must be an object")
        return request.get("id"), method, params

    def handle_message(self, request: Any) -> dict[str, Any] | None:
        validated = self._validate_request(request)
        if validated is None or isinstance(validated, dict):
            return validated
        req_id, method, params = validated

        try:
            if method == "initialize":
                result: dict[str, Any] = {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                    "serverInfo": {"name": "batuta-mcp-control", "version": BATUTA_VERSION},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": _TOOL_DEFINITIONS}
            elif method == "tools/call":
                tool_name = str(params.get("name") or "")
                arguments = dict(params.get("arguments") or {})
                result = _format_tool_result(self.service.call_tool(tool_name, arguments))
            elif method == "resources/list":
                result = {"resources": _RESOURCE_DEFINITIONS}
            elif method == "resources/templates/list":
                result = {"resourceTemplates": _RESOURCE_TEMPLATES}
            elif method == "resources/read":
                uri = str(params.get("uri") or "")
                result = _format_resource_result(uri, self.service.read_resource(uri))
            elif method == "prompts/list":
                result = {
                    "prompts": [
                        {
                            "name": "present_hitl_interrupt",
                            "description": "Format a pending HITL interrupt for cli, mobile, or voice.",
                            "arguments": [
                                {"name": "thread_id", "required": True},
                                {"name": "modality", "required": False},
                            ],
                        }
                    ]
                }
            elif method == "prompts/get":
                prompt_name = str(params.get("name") or "")
                p_args = dict(params.get("arguments") or {})
                if prompt_name != "present_hitl_interrupt":
                    raise ValueError(f"Unknown prompt: {prompt_name}")
                ctx = self.service.call_tool(
                    "get_interrupt_context",
                    {
                        "thread_id": p_args.get("thread_id", ""),
                        "modality": p_args.get("modality", "cli"),
                    },
                )
                result = _format_prompt_result(ctx["formatted_summary"])
            else:
                return _rpc_err(req_id, -32601, f"Method not found: {method}")
            return _rpc_ok(req_id, result)
        except Exception as exc:
            return _rpc_err(req_id, -32000, str(exc))

    async def ahandle_message(self, request: Any) -> dict[str, Any] | None:
        """Async JSON-RPC dispatcher supporting async-only checkpointers and non-blocking tools."""
        validated = self._validate_request(request)
        if validated is None or isinstance(validated, dict):
            return validated
        req_id, method, params = validated

        try:
            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                arguments = dict(params.get("arguments") or {})
                tool_out = await self.service.acall_tool(tool_name, arguments)
                return _rpc_ok(req_id, _format_tool_result(tool_out))
            if method == "resources/read":
                uri = str(params.get("uri") or "")
                data = await self.service.aread_resource(uri)
                return _rpc_ok(req_id, _format_resource_result(uri, data))
            if method == "prompts/get":
                prompt_name = str(params.get("name") or "")
                p_args = dict(params.get("arguments") or {})
                if prompt_name != "present_hitl_interrupt":
                    raise ValueError(f"Unknown prompt: {prompt_name}")
                ctx = await self.service.acall_tool(
                    "get_interrupt_context",
                    {
                        "thread_id": p_args.get("thread_id", ""),
                        "modality": p_args.get("modality", "cli"),
                    },
                )
                return _rpc_ok(req_id, _format_prompt_result(ctx["formatted_summary"]))
        except Exception as exc:
            return _rpc_err(req_id, -32000, str(exc))
        return self.handle_message(request)


def run_stdio_server(handler: McpJsonRpcHandler) -> None:
    """Runs newline-delimited JSON-RPC 2.0 MCP server over stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stdout.write(json.dumps(_rpc_err(None, -32700, f"Parse error: {exc}")) + "\n")
            sys.stdout.flush()
            continue

        resp = handler.handle_message(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


async def arun_stdio_server(
    handler: McpJsonRpcHandler,
    stdin_stream: Any | None = None,
    stdout_stream: Any | None = None,
) -> None:
    """Async JSON-RPC 2.0 MCP stdio server compatible with AsyncPostgresSaver."""
    in_stream = stdin_stream if stdin_stream is not None else sys.stdin
    out_stream = stdout_stream if stdout_stream is not None else sys.stdout
    while True:
        raw_line = await asyncio.to_thread(in_stream.readline)
        if not raw_line:
            break
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            out_stream.write(json.dumps(_rpc_err(None, -32700, f"Parse error: {exc}")) + "\n")
            out_stream.flush()
            continue

        resp = await handler.ahandle_message(req)
        if resp is not None:
            out_stream.write(json.dumps(resp) + "\n")
            out_stream.flush()


def build_fastmcp_server(service: BatutaControlService) -> Any:
    """Optional FastMCP server wrapper when the `mcp` SDK extra is installed."""
    if importlib.util.find_spec("mcp") is None:
        return McpJsonRpcHandler(service)
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("batuta-mcp-control")

    @server.tool()
    async def list_pending_approvals() -> dict[str, Any]:
        return await service.acall_tool("list_pending_approvals", {})

    @server.tool()
    async def get_interrupt_context(thread_id: str, modality: str = "cli") -> dict[str, Any]:
        return await service.acall_tool(
            "get_interrupt_context", {"thread_id": thread_id, "modality": modality}
        )

    @server.tool()
    async def submit_human_decision(
        thread_id: str, action: str, reviewer_identity: str, feedback: str | None = None
    ) -> dict[str, Any]:
        return await service.acall_tool(
            "submit_human_decision",
            {
                "thread_id": thread_id,
                "action": action,
                "reviewer_identity": reviewer_identity,
                "feedback": feedback,
            },
        )

    @server.tool()
    async def inject_priority_feature(
        title: str, spec: str, target_files: list[str], priority: int = 90
    ) -> dict[str, Any]:
        return await service.acall_tool(
            "inject_priority_feature",
            {
                "title": title,
                "spec": spec,
                "target_files": target_files,
                "priority": priority,
            },
        )

    @server.tool()
    async def pause_or_preempt_worker(thread_id: str | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"thread_id": thread_id} if thread_id is not None else {}
        return await service.acall_tool("pause_or_preempt_worker", args)

    @server.tool()
    async def review_knowledge_entry(
        entry_id: str, action: str, reviewer_identity: str
    ) -> dict[str, Any]:
        return await service.acall_tool(
            "review_knowledge_entry",
            {
                "entry_id": entry_id,
                "action": action,
                "reviewer_identity": reviewer_identity,
            },
        )

    @server.resource("backlog://queue/summary")
    async def backlog_summary_resource() -> str:
        return json.dumps(await service.aread_resource("backlog://queue/summary"))

    @server.resource("knowledge://store/status")
    async def knowledge_status_resource() -> str:
        return json.dumps(await service.aread_resource("knowledge://store/status"))

    @server.resource("telemetry://metrics/dashboard")
    async def telemetry_dashboard_resource() -> str:
        return json.dumps(await service.aread_resource("telemetry://metrics/dashboard"))

    @server.resource("workflow://tickets/{ticket_id}/audit-bundle")
    async def ticket_audit_bundle_resource(ticket_id: str) -> str:
        return json.dumps(
            await service.aread_resource(f"workflow://tickets/{ticket_id}/audit-bundle")
        )

    @server.prompt()
    async def present_hitl_interrupt(thread_id: str, modality: str = "cli") -> str:
        ctx = await service.acall_tool(
            "get_interrupt_context", {"thread_id": thread_id, "modality": modality}
        )
        return f"{MCP_BRIDGE_SYSTEM_PROMPT}\n\n{ctx['formatted_summary']}"

    return server
