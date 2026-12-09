import hashlib
import hmac
import json
import logging
import os
import threading
from collections import deque
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel

from batuta.governance.config import NotificationsConfig
from batuta.security import allow_insecure_outbound_env, validate_outbound_url

logger = logging.getLogger(__name__)


class InterruptAlertRecord(BaseModel):
    thread_id: str
    ticket_id: str
    risk_level: str
    trigger_reason: str
    dashboard_url: str
    dispatched_at: str
    webhook_targets_attempted: int = 0
    ntfy_dispatched: bool = False


class InterruptNotifier:
    """Dispatches signed mobile/remote webhook and ntfy push alerts on HITL interrupts."""

    def __init__(
        self,
        config: NotificationsConfig | None = None,
        dashboard_base_url: str = "http://127.0.0.1:8765",
        webhook_secret: str | None = None,
    ) -> None:
        self.config = config or NotificationsConfig()
        self.dashboard_base_url = dashboard_base_url.rstrip("/")
        if webhook_secret is not None:
            self.webhook_secret: str | None = webhook_secret
        elif self.config.webhook_secret_env:
            self.webhook_secret = os.environ.get(self.config.webhook_secret_env) or None
        else:
            self.webhook_secret = None
        self._recent: deque[InterruptAlertRecord] = deque(maxlen=100)
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()

    def _get_client(self) -> httpx.Client:
        with self._lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(
                    timeout=float(self.config.timeout_seconds),
                    follow_redirects=False,
                )
            return self._client

    def close(self) -> None:
        with self._lock:
            if self._client is not None and not self._client.is_closed:
                self._client.close()
            self._client = None

    def _sign_body(self, raw_body: bytes) -> str | None:
        if not self.webhook_secret:
            return None
        digest = hmac.new(self.webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return f"sha256={digest}"

    def notify_interrupt(self, payload: dict[str, Any]) -> InterruptAlertRecord:
        thread_id = str(payload.get("thread_id", ""))
        ticket_id = str(payload.get("ticket_id", ""))
        risk_level = str(payload.get("risk_level", "HIGH"))
        trigger_reason = str(payload.get("trigger_reason", "HITL approval required"))
        dashboard_url = f"{self.dashboard_base_url}/?thread={quote(thread_id, safe='')}"
        dispatched_at = datetime.now(UTC).isoformat()

        card = {
            "event": "batuta.hitl_interrupt",
            "thread_id": thread_id,
            "ticket_id": ticket_id,
            "risk_level": risk_level,
            "trigger_reason": trigger_reason,
            "dashboard_url": dashboard_url,
            "dispatched_at": dispatched_at,
        }
        raw_body = json.dumps(card).encode("utf-8")

        webhooks_attempted = 0
        ntfy_sent = False

        if self.config.enabled:
            headers: dict[str, str] = {"Content-Type": "application/json"}
            sig = self._sign_body(raw_body)
            if sig:
                headers["X-Batuta-Signature-256"] = sig

            if self.config.webhook_urls or self.config.ntfy_topic_url:
                allow_insecure = (
                    allow_insecure_outbound_env("BATUTA_ALLOW_INSECURE_WEBHOOKS")
                    or allow_insecure_outbound_env()
                )
                try:
                    client = self._get_client()
                    for url in self.config.webhook_urls:
                        webhooks_attempted += 1
                        try:
                            safe_url = validate_outbound_url(
                                url,
                                allow_http=allow_insecure,
                                allow_private_ips=allow_insecure,
                            )
                            resp = client.post(safe_url, content=raw_body, headers=headers)
                            if not resp.is_success:
                                logger.warning(
                                    "HITL webhook returned HTTP %d (%s): %s",
                                    resp.status_code,
                                    url,
                                    resp.text[:200],
                                )
                        except Exception as exc:
                            logger.warning("HITL webhook delivery failed (%s): %s", url, exc)

                    if self.config.ntfy_topic_url:
                        priority = "urgent" if risk_level in ("CRITICAL", "HIGH") else "default"
                        try:
                            safe_ntfy = validate_outbound_url(
                                self.config.ntfy_topic_url,
                                allow_http=allow_insecure,
                                allow_private_ips=allow_insecure,
                            )
                            resp = client.post(
                                safe_ntfy,
                                content=f"[{risk_level}] {ticket_id}: {trigger_reason}".encode(),
                                headers={
                                    "Title": f"Batuta HITL: {ticket_id}",
                                    "Priority": priority,
                                    "Click": dashboard_url,
                                },
                            )
                            if resp.is_success:
                                ntfy_sent = True
                            else:
                                logger.warning(
                                    "HITL ntfy returned HTTP %d (%s): %s",
                                    resp.status_code,
                                    self.config.ntfy_topic_url,
                                    resp.text[:200],
                                )
                        except Exception as exc:
                            logger.warning(
                                "HITL ntfy delivery failed (%s): %s",
                                self.config.ntfy_topic_url,
                                exc,
                            )
                except Exception as exc:
                    logger.warning("HITL notification client initialization failed: %s", exc)

        record = InterruptAlertRecord(
            thread_id=thread_id,
            ticket_id=ticket_id,
            risk_level=risk_level,
            trigger_reason=trigger_reason,
            dashboard_url=dashboard_url,
            dispatched_at=dispatched_at,
            webhook_targets_attempted=webhooks_attempted,
            ntfy_dispatched=ntfy_sent,
        )
        with self._lock:
            self._recent.append(record)
        return record

    def list_recent_notifications(self) -> list[InterruptAlertRecord]:
        with self._lock:
            return list(self._recent)
