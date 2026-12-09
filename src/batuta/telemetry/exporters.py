import atexit
import base64
import json
import logging
import os
import queue
import threading
import time
import weakref
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

from batuta import __version__
from batuta.governance.config import TelemetryExportConfig
from batuta.security import allow_insecure_outbound_env, validate_outbound_url
from batuta.telemetry.schemas import SpanRecord

logger = logging.getLogger(__name__)


class SpanExporter(Protocol):
    def export_span(self, span: SpanRecord) -> None: ...


def _iso_to_unix_ns(iso_ts: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_ts)
        return str(int(dt.timestamp() * 1_000_000_000))
    except ValueError:
        return "0"


def _span_to_otlp_span_dict(span: SpanRecord) -> dict[str, Any]:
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


def spans_to_otlp_payload(spans: list[SpanRecord]) -> dict[str, Any]:
    """Converts a batch of SpanRecords into an OpenTelemetry OTLP /v1/traces JSON payload."""
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "batuta"}},
                        {"key": "service.version", "value": {"stringValue": __version__}},
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "batuta.telemetry", "version": __version__},
                        "spans": [_span_to_otlp_span_dict(s) for s in spans],
                    }
                ],
            }
        ]
    }


def span_to_otlp_payload(span: SpanRecord) -> dict[str, Any]:
    """Converts a single SpanRecord into an OpenTelemetry OTLP /v1/traces JSON payload."""
    return spans_to_otlp_payload([span])


class JsonlFileExporter:
    """Appends OpenTelemetry-shaped JSON lines locally for offline trace inspection."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def export_span(self, span: SpanRecord) -> None:
        self.export_batch([span])

    def export_batch(self, spans: list[SpanRecord]) -> None:
        if not spans:
            return
        lines = [
            json.dumps({"span": span.model_dump(), "otlp": span_to_otlp_payload(span)}) + "\n"
            for span in spans
        ]
        with self._lock, self.path.open("a", encoding="utf-8") as handle:
            handle.writelines(lines)


class OtlpHttpSpanExporter:
    """Posts OTLP /v1/traces JSON payloads without crashing worker runs."""

    def __init__(
        self,
        endpoint_url: str,
        headers: dict[str, str] | None = None,
        timeout_seconds: float = 3.0,
    ) -> None:
        self.endpoint_url = endpoint_url.rstrip("/")
        self.headers = dict(headers or {})
        self.timeout_seconds = timeout_seconds
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()

    def _get_client(self) -> httpx.Client:
        with self._lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(timeout=self.timeout_seconds, follow_redirects=False)
            return self._client

    def close(self) -> None:
        with self._lock:
            if self._client is not None and not self._client.is_closed:
                self._client.close()
            self._client = None

    def export_batch(self, spans: list[SpanRecord]) -> None:
        if not spans:
            return
        url = (
            self.endpoint_url
            if self.endpoint_url.endswith("/v1/traces")
            else f"{self.endpoint_url}/v1/traces"
        )
        payload = spans_to_otlp_payload(spans)
        allow_insecure = (
            allow_insecure_outbound_env("BATUTA_ALLOW_INSECURE_TELEMETRY")
            or allow_insecure_outbound_env()
        )
        try:
            safe_url = validate_outbound_url(
                url,
                allow_http=allow_insecure,
                allow_private_ips=allow_insecure,
            )
            resp = self._get_client().post(safe_url, json=payload, headers=self.headers)
            if not resp.is_success:
                logger.warning(
                    "OTLP span export returned HTTP %d (%s): %s",
                    resp.status_code,
                    url,
                    resp.text[:200],
                )
        except Exception as exc:
            logger.warning("OTLP span export failed (%s): %s", url, exc)

    def export_span(self, span: SpanRecord) -> None:
        self.export_batch([span])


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
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()

    def _get_client(self) -> httpx.Client:
        with self._lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(timeout=self.timeout_seconds, follow_redirects=False)
            return self._client

    def close(self) -> None:
        with self._lock:
            if self._client is not None and not self._client.is_closed:
                self._client.close()
            self._client = None

    def export_batch(self, spans: list[SpanRecord]) -> None:
        if not spans:
            return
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
                for span in spans
            ]
        }
        url = f"{self.host}/api/public/ingestion"
        allow_insecure = (
            allow_insecure_outbound_env("BATUTA_ALLOW_INSECURE_TELEMETRY")
            or allow_insecure_outbound_env()
        )
        try:
            safe_url = validate_outbound_url(
                url,
                allow_http=allow_insecure,
                allow_private_ips=allow_insecure,
            )
            resp = self._get_client().post(safe_url, json=payload, headers=headers)
            if not resp.is_success:
                logger.warning(
                    "Langfuse span export returned HTTP %d (%s): %s",
                    resp.status_code,
                    url,
                    resp.text[:200],
                )
        except Exception as exc:
            logger.warning("Langfuse span export failed (%s): %s", self.host, exc)

    def export_span(self, span: SpanRecord) -> None:
        self.export_batch([span])


def _weak_close_exporter(ref: weakref.ReferenceType["BatchedAsyncSpanExporter"]) -> None:
    inst = ref()
    if inst is not None:
        inst.close()


class BatchedAsyncSpanExporter:
    """Non-blocking bounded-queue background batcher wrapping any synchronous SpanExporter."""

    def __init__(
        self,
        inner: SpanExporter,
        *,
        batch_size: int = 32,
        flush_interval_seconds: float = 2.0,
        max_queue_size: int = 1024,
    ) -> None:
        self.inner = inner
        self.batch_size = max(1, int(batch_size))
        self.flush_interval_seconds = max(0.05, float(flush_interval_seconds))
        self._queue: queue.Queue[SpanRecord | threading.Event | None] = queue.Queue(
            maxsize=max(1, int(max_queue_size))
        )
        self._closed = False
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._worker_loop,
            name="batuta-telemetry-exporter",
            daemon=True,
        )
        self._thread.start()
        self_ref = weakref.ref(self)

        def _on_exit() -> None:
            _weak_close_exporter(self_ref)

        self._atexit_cb = _on_exit
        atexit.register(self._atexit_cb)

    def _deliver_batch(self, batch: list[SpanRecord]) -> None:
        if not batch:
            return
        try:
            export_batch = getattr(self.inner, "export_batch", None)
            if callable(export_batch):
                export_batch(batch)
            else:
                for span in batch:
                    self.inner.export_span(span)
        except Exception as exc:
            logger.warning("Background span exporter batch failed: %s", exc)

    def _worker_loop(self) -> None:
        batch: list[SpanRecord] = []
        last_flush = time.monotonic()

        while True:
            if batch:
                remaining = max(0.01, self.flush_interval_seconds - (time.monotonic() - last_flush))
            else:
                remaining = min(0.25, self.flush_interval_seconds)
            try:
                item = self._queue.get(timeout=remaining)
            except queue.Empty:
                if batch:
                    self._deliver_batch(batch)
                    batch = []
                last_flush = time.monotonic()
                if self._stop_event.is_set():
                    return
                continue

            if item is None:
                if batch:
                    self._deliver_batch(batch)
                    batch = []
                return

            if isinstance(item, threading.Event):
                if batch:
                    self._deliver_batch(batch)
                    batch = []
                last_flush = time.monotonic()
                item.set()
                continue

            batch.append(item)
            if len(batch) >= self.batch_size or self._stop_event.is_set():
                self._deliver_batch(batch)
                batch = []
                last_flush = time.monotonic()
                if self._stop_event.is_set() and self._queue.empty():
                    return

    def export_span(self, span: SpanRecord) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._queue.put_nowait(span)
            except queue.Full:
                logger.debug(
                    "Dropping telemetry span %s because export queue is full", span.span_id
                )

    def flush(self, timeout: float = 5.0) -> None:
        with self._lock:
            if self._closed or not self._thread.is_alive():
                return
        done = threading.Event()
        try:
            self._queue.put(done, timeout=timeout)
            done.wait(timeout=timeout)
        except queue.Full:
            logger.debug("Telemetry exporter queue full during flush")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stop_event.set()
        atexit.unregister(self._atexit_cb)
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=3.0)
        if not self._thread.is_alive():
            inner_close = getattr(self.inner, "close", None)
            if callable(inner_close):
                try:
                    inner_close()
                except Exception:
                    pass


def _parse_otlp_headers(raw: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for pair in raw.split(","):
        k, sep, v = pair.strip().partition("=")
        if sep and k.strip():
            headers[k.strip()] = v.strip()
    return headers


def build_exporters_from_config(
    telemetry_cfg: TelemetryExportConfig | None = None,
) -> list[SpanExporter]:
    """Builds JSONL, OTLP, and Langfuse exporters from governance.yaml and environment variables."""
    cfg = telemetry_cfg or TelemetryExportConfig()
    exporters: list[SpanExporter] = []

    jsonl_path = cfg.jsonl_path or os.environ.get("BATUTA_TELEMETRY_JSONL")
    if jsonl_path:
        exporters.append(JsonlFileExporter(jsonl_path))

    otlp_endpoint = cfg.otlp_endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if otlp_endpoint:
        raw_headers = os.environ.get(cfg.otlp_headers_env, "") if cfg.otlp_headers_env else ""
        headers = _parse_otlp_headers(raw_headers) if raw_headers else None
        exporters.append(
            BatchedAsyncSpanExporter(
                OtlpHttpSpanExporter(
                    otlp_endpoint,
                    headers=headers,
                    timeout_seconds=cfg.timeout_seconds,
                ),
                batch_size=cfg.batch_size,
                flush_interval_seconds=cfg.flush_interval_seconds,
            )
        )

    lf_host = cfg.langfuse_host or os.environ.get("LANGFUSE_HOST")
    lf_pub = os.environ.get(cfg.langfuse_public_key_env, "")
    lf_sec = os.environ.get(cfg.langfuse_secret_key_env, "")
    if lf_host and lf_pub and lf_sec:
        exporters.append(
            BatchedAsyncSpanExporter(
                LangfuseHttpExporter(
                    host=lf_host,
                    public_key=lf_pub,
                    secret_key=lf_sec,
                    timeout_seconds=cfg.timeout_seconds,
                ),
                batch_size=cfg.batch_size,
                flush_interval_seconds=cfg.flush_interval_seconds,
            )
        )

    return exporters
