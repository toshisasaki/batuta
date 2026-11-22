import base64
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

from batuta.telemetry.schemas import SpanRecord


class SpanExporter(Protocol):
    def export_span(self, span: SpanRecord) -> None: ...


def _iso_to_unix_ns(iso_ts: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_ts)
        return str(int(dt.timestamp() * 1_000_000_000))
    except ValueError:
        return "0"


def span_to_otlp_payload(span: SpanRecord) -> dict[str, Any]:
    """Converts a SpanRecord into an OpenTelemetry OTLP /v1/traces JSON payload."""
    attrs: list[dict[str, Any]] = [
        {"key": "batuta.ticket_id", "value": {"stringValue": span.ticket_id}},
        {"key": "batuta.thread_id", "value": {"stringValue": span.thread_id}},
        {"key": "batuta.agent_role", "value": {"stringValue": span.agent_role}},
        {"key": "batuta.phase", "value": {"stringValue": span.phase}},
        {"key": "gen_ai.usage.input_tokens", "value": {"intValue": str(span.prompt_tokens)}},
        {"key": "gen_ai.usage.output_tokens", "value": {"intValue": str(span.completion_tokens)}},
        {"key": "batuta.estimated_cost_usd", "value": {"doubleValue": span.estimated_cost_usd}},
    ]
    if span.provider:
        attrs.append({"key": "gen_ai.system", "value": {"stringValue": span.provider}})
    if span.model:
        attrs.append({"key": "gen_ai.request.model", "value": {"stringValue": span.model}})
    if span.resolved_rank is not None:
        attrs.append({"key": "batuta.rank", "value": {"intValue": str(span.resolved_rank)}})

    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "batuta"}},
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "batuta.telemetry", "version": "1.0.0"},
                        "spans": [
                            {
                                "traceId": span.trace_id,
                                "spanId": span.span_id,
                                "parentSpanId": span.parent_span_id or "",
                                "name": f"{span.phase}.{span.agent_role}",
                                "startTimeUnixNano": _iso_to_unix_ns(span.started_at),
                                "endTimeUnixNano": _iso_to_unix_ns(span.ended_at),
                                "attributes": attrs,
                                "status": {
                                    "code": 1 if span.status == "OK" else 2,
                                    "message": span.error_message or span.status,
                                },
                            }
                        ],
                    }
                ],
            }
        ]
    }


class JsonlFileExporter:
    """Appends OpenTelemetry-shaped JSON lines locally for offline trace inspection."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def export_span(self, span: SpanRecord) -> None:
        record = {
            "span": span.model_dump(),
            "otlp": span_to_otlp_payload(span),
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")


class OtlpHttpSpanExporter:
    """Posts OTLP /v1/traces JSON payloads non-blockingly without crashing worker runs."""

    def __init__(
        self,
        endpoint_url: str,
        headers: dict[str, str] | None = None,
        timeout_seconds: float = 3.0,
    ) -> None:
        self.endpoint_url = endpoint_url.rstrip("/")
        self.headers = dict(headers or {})
        self.timeout_seconds = timeout_seconds

    def export_span(self, span: SpanRecord) -> None:
        url = (
            self.endpoint_url
            if self.endpoint_url.endswith("/v1/traces")
            else f"{self.endpoint_url}/v1/traces"
        )
        payload = span_to_otlp_payload(span)
        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                client.post(url, json=payload, headers=self.headers)
        except Exception:
            pass


class LangfuseHttpExporter:
    """Posts generation/span ingestion events to Langfuse /api/public/ingestion."""

    def __init__(
        self,
        host: str,
        public_key: str,
        secret_key: str,
        timeout_seconds: float = 3.0,
    ) -> None:
        self.host = host.rstrip("/")
        self.public_key = public_key
        self.secret_key = secret_key
        self.timeout_seconds = timeout_seconds

    def export_span(self, span: SpanRecord) -> None:
        creds = base64.b64encode(f"{self.public_key}:{self.secret_key}".encode()).decode("ascii")
        headers = {
            "Authorization": f"Basic {creds}",
            "Content-Type": "application/json",
        }
        payload = {
            "batch": [
                {
                    "id": span.span_id,
                    "type": "generation-create",
                    "timestamp": span.ended_at,
                    "body": {
                        "id": span.span_id,
                        "traceId": span.trace_id,
                        "name": f"{span.phase}.{span.agent_role}",
                        "model": span.model or "deterministic",
                        "startTime": span.started_at,
                        "endTime": span.ended_at,
                        "usage": {
                            "input": span.prompt_tokens,
                            "output": span.completion_tokens,
                            "total": span.total_tokens,
                            "totalCost": span.estimated_cost_usd,
                        },
                        "metadata": {
                            "ticket_id": span.ticket_id,
                            "thread_id": span.thread_id,
                            "resolved_rank": span.resolved_rank,
                            "status": span.status,
                        },
                    },
                }
            ]
        }
        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                client.post(f"{self.host}/api/public/ingestion", json=payload, headers=headers)
        except Exception:
            pass
