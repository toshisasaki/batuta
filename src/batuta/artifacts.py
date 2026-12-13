from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_SAFE_TICKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _sanitize_ticket_id(ticket_id: str) -> str:
    cleaned = str(ticket_id or "").strip()
    if not cleaned or ".." in cleaned or not _SAFE_TICKET_RE.match(cleaned):
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", cleaned).strip("._-")[:120]
        if not safe:
            raise ValueError(f"Invalid ticket_id for artifact storage: {ticket_id!r}")
        return safe
    return cleaned


class TicketArtifactStore:
    """Durable, human-readable per-ticket phase artifact snapshots under `.batuta/artifacts/`."""

    def __init__(self, root_dir: str | Path = ".batuta/artifacts") -> None:
        self.root_dir = Path(root_dir)

    def ticket_dir(self, ticket_id: str, *, create: bool = False) -> Path:
        safe_id = _sanitize_ticket_id(ticket_id)
        root_resolved = self.root_dir.resolve()
        target = (root_resolved / safe_id).resolve()
        if not target.is_relative_to(root_resolved) or target == root_resolved:
            raise ValueError(f"Unsafe artifact directory for ticket {ticket_id!r}")
        if create:
            target.mkdir(parents=True, exist_ok=True)
        return target

    @staticmethod
    def _atomic_write_text(dest: Path, content: str) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(dest.parent),
            prefix=f".{dest.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.replace(tmp_name, dest)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def record_json(self, ticket_id: str, filename: str, payload: Any) -> Path:
        tdir = self.ticket_dir(ticket_id, create=True)
        safe_name = Path(filename).name
        if not safe_name.endswith(".json"):
            safe_name = f"{safe_name}.json"
        dest = tdir / safe_name
        serialized = json.dumps(payload, indent=2, default=str) + "\n"
        self._atomic_write_text(dest, serialized)
        return dest

    def record_diff(self, ticket_id: str, diff_text: str) -> Path | None:
        if not diff_text or not diff_text.strip():
            return None
        tdir = self.ticket_dir(ticket_id, create=True)
        dest = tdir / "03_workspace.diff"
        self._atomic_write_text(dest, diff_text)
        return dest

    def record_deliberation_turn(
        self,
        ticket_id: str,
        *,
        turn_number: int,
        speaker: str,
        payload: dict[str, Any],
    ) -> Path:
        safe_speaker = re.sub(r"[^a-z0-9_]+", "_", speaker.lower()).strip("_") or "turn"
        return self.record_json(
            ticket_id,
            f"02_deliberation_turn_{int(turn_number):02d}_{safe_speaker}.json",
            payload,
        )

    def record_error(
        self,
        ticket_id: str,
        *,
        phase: str,
        error_message: str,
        attempt: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> Path:
        payload: dict[str, Any] = {
            "ticket_id": ticket_id,
            "phase": phase,
            "error": str(error_message),
            "attempt": attempt,
            "recorded_at": datetime.now(UTC).isoformat(),
        }
        if extra:
            payload.update(extra)
        return self.record_json(ticket_id, "run_error.json", payload)

    def load_ticket_artifacts(self, ticket_id: str) -> dict[str, Any]:
        """Loads all persisted phase artifacts for `ticket_id` (empty dict if none exist)."""
        try:
            tdir = self.ticket_dir(ticket_id, create=False)
        except ValueError:
            return {"artifact_dir": None, "files": [], "phases": {}, "workspace_diff": None}

        if not tdir.is_dir():
            return {"artifact_dir": None, "files": [], "phases": {}, "workspace_diff": None}

        files_meta: list[dict[str, Any]] = []
        phases: dict[str, Any] = {}
        delib_turns: list[dict[str, Any]] = []
        workspace_diff: str | None = None

        file_map = {
            "00_task.json": "task",
            "01_hydrated_context.json": "hydrated_context",
            "02_deliberation.json": "deliberation_result",
            "02_implementation_spec.json": "implementation_spec",
            "02_test_plan.json": "test_plan",
            "02_design_audit.json": "design_audit_verdict",
            "03_patch_result.json": "patch_result",
            "04_verification_report.json": "verification_report",
            "05_peer_review.json": "peer_review_result",
            "06_retrospective.json": "retrospective_report",
            "run_error.json": "run_error",
        }

        for entry in sorted(tdir.iterdir(), key=lambda p: p.name):
            if not entry.is_file() or entry.name.startswith("."):
                continue
            try:
                stat = entry.stat()
                mtime_iso = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()
                files_meta.append(
                    {
                        "name": entry.name,
                        "size_bytes": int(stat.st_size),
                        "updated_at": mtime_iso,
                    }
                )
                if entry.name == "03_workspace.diff":
                    workspace_diff = entry.read_text(encoding="utf-8", errors="replace")
                    continue
                if not entry.name.endswith(".json"):
                    continue
                decoded = json.loads(entry.read_text(encoding="utf-8", errors="replace"))
                if entry.name.startswith("02_deliberation_turn_"):
                    if isinstance(decoded, dict):
                        delib_turns.append(decoded)
                elif entry.name in file_map:
                    phases[file_map[entry.name]] = decoded
                else:
                    phases[entry.stem] = decoded
            except (OSError, json.JSONDecodeError):
                continue

        if delib_turns:
            delib_turns.sort(key=lambda t: int(t.get("turn_number") or 0))
            phases["deliberation_turns"] = delib_turns

        return {
            "artifact_dir": str(tdir),
            "files": files_meta,
            "phases": phases,
            "workspace_diff": workspace_diff,
        }

    def prune_older_than(
        self,
        days: int,
        *,
        active_ticket_ids: set[str] | None = None,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> list[str]:
        """Prunes ticket artifact directories whose latest file mtime is older than `days`."""
        if not self.root_dir.is_dir():
            return []
        ref_time = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff_ts = (ref_time - timedelta(days=max(0, int(days)))).timestamp()
        protected = {_sanitize_ticket_id(tid) for tid in (active_ticket_ids or ()) if tid}

        pruned: list[str] = []
        for entry in sorted(self.root_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir() or entry.name in protected:
                continue
            latest_mtime = entry.stat().st_mtime
            for child in entry.rglob("*"):
                try:
                    latest_mtime = max(latest_mtime, child.stat().st_mtime)
                except OSError:
                    continue
            if latest_mtime < cutoff_ts:
                pruned.append(entry.name)
                if not dry_run:
                    shutil.rmtree(entry, ignore_errors=True)
        return pruned
