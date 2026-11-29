import asyncio
import json
import os
import secrets
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from batuta.gateway.http_limits import (
    DEFAULT_HEADER_TIMEOUT_SECONDS,
    DEFAULT_MAX_BODY_BYTES,
    HttpRequestLimitError,
    read_bounded_http_request,
)
from batuta.gateway.model_registry import (
    ModelBindingMetadata,
    ModelRegistry,
    active_telemetry_context,
)


@dataclass
class _SessionRouting:
    session_id: str
    token: str
    rank: int
    agent_name: str | None = "implementer_coder"
    escalated_from_rank: int | None = None
    ticket_id: str | None = None
    thread_id: str | None = None


class ModelGatewayProxy:
    """Local OpenAI-compatible HTTP + Unix Domain Socket proxy bridge for isolated sandboxes."""

    def __init__(
        self,
        model_registry: ModelRegistry,
        socket_dir: str | Path | None = None,
        tcp_host: str = "127.0.0.1",
        tcp_port: int | None = None,
        header_timeout_seconds: float = DEFAULT_HEADER_TIMEOUT_SECONDS,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        self.model_registry = model_registry
        self.socket_dir = Path(socket_dir) if socket_dir else None
        self.socket_path: Path | None = (
            self.socket_dir / "gateway.sock" if self.socket_dir else None
        )
        self.tcp_host = tcp_host
        self.tcp_port = tcp_port
        self.header_timeout_seconds = header_timeout_seconds
        self.max_body_bytes = max_body_bytes

        self._sessions_by_token: dict[str, _SessionRouting] = {}
        self._sessions_by_id: dict[str, _SessionRouting] = {}
        self._last_metadata: dict[str, ModelBindingMetadata] = {}
        self._unix_server: asyncio.AbstractServer | None = None
        self._tcp_server: asyncio.AbstractServer | None = None
        self.bound_tcp_port: int | None = None

    def set_session_routing(
        self,
        session_id: str,
        rank: int,
        escalated_from_rank: int | None = None,
        agent_name: str | None = "implementer_coder",
        token: str | None = None,
        ticket_id: str | None = None,
        thread_id: str | None = None,
    ) -> str:
        existing = self._sessions_by_id.get(session_id)
        active_token = token or (existing.token if existing else secrets.token_urlsafe(24))
        if existing is not None and existing.token != active_token:
            self._sessions_by_token.pop(existing.token, None)
        effective_ticket_id = (
            ticket_id if ticket_id is not None else (existing.ticket_id if existing else None)
        )
        effective_thread_id = (
            thread_id if thread_id is not None else (existing.thread_id if existing else None)
        )
        routing = _SessionRouting(
            session_id=session_id,
            token=active_token,
            rank=rank,
            agent_name=agent_name,
            escalated_from_rank=escalated_from_rank,
            ticket_id=effective_ticket_id,
            thread_id=effective_thread_id,
        )
        self._sessions_by_id[session_id] = routing
        self._sessions_by_token[active_token] = routing
        self._last_metadata.pop(session_id, None)
        return active_token

    def clear_session(self, session_id: str) -> None:
        routing = self._sessions_by_id.pop(session_id, None)
        if routing:
            self._sessions_by_token.pop(routing.token, None)
        self._last_metadata.pop(session_id, None)

    def get_last_routing_metadata(self, session_id: str) -> ModelBindingMetadata | None:
        return self._last_metadata.get(session_id)

    async def start(self) -> None:
        effective_tcp_port = self.tcp_port
        if (
            self.socket_dir is not None
            and self.socket_path is not None
            and hasattr(asyncio, "start_unix_server")
        ):
            self.socket_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.socket_dir, 0o755)
            if self.socket_path.exists():
                self.socket_path.unlink()
            self._unix_server = await asyncio.start_unix_server(
                self._handle_client, path=str(self.socket_path)
            )
            os.chmod(self.socket_path, 0o666)
        elif self.socket_dir is not None and effective_tcp_port is None:
            # Windows asyncio lacks start_unix_server; bind an ephemeral loopback TCP port.
            effective_tcp_port = 0

        if effective_tcp_port is not None:
            self._tcp_server = await asyncio.start_server(
                self._handle_client, host=self.tcp_host, port=effective_tcp_port
            )
            sockets = list(self._tcp_server.sockets or ())
            if sockets:
                self.bound_tcp_port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._unix_server is not None:
            self._unix_server.close()
            await self._unix_server.wait_closed()
            self._unix_server = None
        if self._tcp_server is not None:
            self._tcp_server.close()
            await self._tcp_server.wait_closed()
            self._tcp_server = None
            self.bound_tcp_port = None
        if self.socket_path is not None and self.socket_path.exists():
            self.socket_path.unlink()

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: object,
        exc: object,
        tb: object,
    ) -> None:
        await self.stop()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                parsed_req = await read_bounded_http_request(
                    reader,
                    header_timeout_seconds=self.header_timeout_seconds,
                    max_body_bytes=self.max_body_bytes,
                )
            except HttpRequestLimitError as exc:
                await self._send_json(writer, exc.status_code, {"error": exc.message})
                return
            if parsed_req is None:
                return
            method, raw_target, headers, body_bytes = parsed_req
            path = raw_target.split("?", 1)[0]

            auth_header = headers.get("authorization", "")
            token = ""
            if auth_header.lower().startswith("bearer "):
                token = auth_header[7:].strip()

            routing = self._sessions_by_token.get(token)
            if routing is None:
                await self._send_json(writer, 401, {"error": "Unauthorized sandbox proxy token"})
                return

            if method == "GET" and path == "/v1/models":
                models = [
                    {
                        "id": ep.model,
                        "object": "model",
                        "owned_by": ep.provider,
                    }
                    for tier in self.model_registry.config.tiers
                    for ep in [tier.primary, *tier.fallbacks]
                ]
                await self._send_json(writer, 200, {"object": "list", "data": models})
                return

            if method == "POST" and path == "/v1/chat/completions":
                try:
                    payload = json.loads(body_bytes.decode("utf-8") or "{}")
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    await self._send_json(writer, 400, {"error": f"Invalid JSON payload: {exc}"})
                    return
                if not isinstance(payload, dict):
                    await self._send_json(writer, 400, {"error": "JSON body must be an object"})
                    return
                messages = payload.get("messages", [])
                raw_temp = payload.get("temperature", 0.0)
                try:
                    temperature = 0.0 if raw_temp is None else float(raw_temp)
                except (TypeError, ValueError):
                    await self._send_json(writer, 400, {"error": "Invalid temperature value"})
                    return
                response_format = payload.get("response_format")
                tools = payload.get("tools")
                if tools is not None and not isinstance(tools, list):
                    await self._send_json(writer, 400, {"error": "tools must be a list"})
                    return
                tool_choice = payload.get("tool_choice")
                raw_parallel = payload.get("parallel_tool_calls")
                parallel_tool_calls = bool(raw_parallel) if raw_parallel is not None else None
                raw_max_tokens = payload.get("max_tokens")
                if raw_max_tokens is None:
                    raw_max_tokens = payload.get("max_completion_tokens")
                max_tokens: int | None = None
                if raw_max_tokens is not None:
                    try:
                        max_tokens = int(raw_max_tokens)
                        if max_tokens < 1:
                            raise ValueError("must be >= 1")
                    except (TypeError, ValueError):
                        await self._send_json(writer, 400, {"error": "Invalid max_tokens value"})
                        return
                stream = bool(payload.get("stream", False))

                tel_cm = (
                    active_telemetry_context(
                        ticket_id=routing.ticket_id,
                        thread_id=routing.thread_id or f"batuta-{routing.ticket_id}",
                        phase="IMPLEMENT",
                    )
                    if routing.ticket_id
                    else nullcontext()
                )
                sse_headers_sent = False
                try:
                    with tel_cm:
                        if stream:
                            (
                                chunk_iter,
                                metadata,
                            ) = await self.model_registry.achat_completion_stream(
                                requested_rank=routing.rank,
                                messages=messages,
                                agent_name=routing.agent_name,
                                escalated_from_rank=routing.escalated_from_rank,
                                temperature=temperature,
                                response_format=response_format,
                                tools=tools,
                                tool_choice=tool_choice,
                                parallel_tool_calls=parallel_tool_calls,
                                max_tokens=max_tokens,
                            )
                            self._last_metadata[routing.session_id] = metadata
                            sse_headers_sent = True
                            await self._send_sse_stream(writer, chunk_iter)
                        else:
                            response_json, metadata = await self.model_registry.achat_completion(
                                requested_rank=routing.rank,
                                messages=messages,
                                agent_name=routing.agent_name,
                                escalated_from_rank=routing.escalated_from_rank,
                                temperature=temperature,
                                response_format=response_format,
                                tools=tools,
                                tool_choice=tool_choice,
                                parallel_tool_calls=parallel_tool_calls,
                                max_tokens=max_tokens,
                            )
                            self._last_metadata[routing.session_id] = metadata
                            await self._send_json(writer, 200, response_json)
                except Exception as exc:
                    if not sse_headers_sent:
                        await self._send_json(writer, 502, {"error": str(exc)})
                return

            await self._send_json(writer, 404, {"error": f"Unknown route: {method} {path}"})
        except Exception as exc:
            try:
                await self._send_json(writer, 500, {"error": str(exc)})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    async def _send_sse_stream(writer: asyncio.StreamWriter, chunk_iter: Any) -> None:
        head = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream\r\n"
            "Cache-Control: no-cache\r\n"
            "Connection: close\r\n\r\n"
        ).encode("latin-1")
        try:
            writer.write(head)
            await writer.drain()
        except (ConnectionError, OSError):
            return

        client_gone = False
        try:
            async for chunk in chunk_iter:
                frame = f"data: {json.dumps(chunk)}\n\n".encode()
                writer.write(frame)
                await writer.drain()
        except (ConnectionError, OSError):
            client_gone = True
        except Exception as exc:
            try:
                err_frame = f"data: {json.dumps({'error': str(exc)})}\n\n".encode()
                writer.write(err_frame)
                await writer.drain()
            except (ConnectionError, OSError):
                client_gone = True
        finally:
            if not client_gone:
                try:
                    writer.write(b"data: [DONE]\n\n")
                    await writer.drain()
                except (ConnectionError, OSError):
                    pass

    @staticmethod
    async def _send_json(
        writer: asyncio.StreamWriter, status_code: int, body: dict[str, Any]
    ) -> None:
        reasons: dict[int, str] = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            404: "Not Found",
            408: "Request Timeout",
            413: "Payload Too Large",
            414: "URI Too Long",
            431: "Request Header Fields Too Large",
            500: "Internal Server Error",
            501: "Not Implemented",
            502: "Bad Gateway",
        }
        reason = reasons.get(status_code, "Unknown")
        encoded = json.dumps(body).encode("utf-8")
        head = (
            f"HTTP/1.1 {status_code} {reason}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(encoded)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("latin-1")
        writer.write(head + encoded)
        await writer.drain()


def parse_proxy_url(tcp_port: int | None = None) -> tuple[str, str]:
    """Returns (inside_container_url, host_tcp_url) for proxy configuration."""
    container_url = "http://127.0.0.1:18080/v1"
    host_url = f"http://127.0.0.1:{tcp_port}/v1" if tcp_port else container_url
    return container_url, host_url
