import hashlib
import hmac
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from batuta.backlog.scheduler import DualTrackScheduler
from batuta.knowledge.curator_agent import RetrospectiveCuratorAgent
from batuta.scanner.schemas import FindingReport
from batuta.triage.schemas import IncomingWorkItem
from batuta.vcs.git_safe import safe_host_git_cmd
from batuta.vcs.rest_clients import create_issue_via_rest

_BACKTICK_PATH_RE = re.compile(r"`([A-Za-z0-9_./-]+\.[A-Za-z0-9]+)`")
_TICKET_TITLE_RE = re.compile(r"\[([A-Za-z0-9_-]+)\]")
_ISSUE_URL_NUM_RE = re.compile(r"/issues/(\d+)")


def verify_github_signature(
    raw_body: bytes, signature_header: str | None, webhook_secret: str
) -> bool:
    """Verifies GitHub X-Hub-Signature-256 HMAC header in constant time."""
    if not signature_header or not webhook_secret:
        return False
    expected = (
        "sha256=" + hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    )
    return hmac.compare_digest(expected, signature_header)


def verify_gitlab_token(token_header: str | None, webhook_secret: str) -> bool:
    """Verifies GitLab X-Gitlab-Token shared webhook secret in constant time."""
    if not token_header or not webhook_secret:
        return False
    return hmac.compare_digest(token_header.strip(), webhook_secret)


def verify_forgejo_signature(
    raw_body: bytes, signature_header: str | None, webhook_secret: str
) -> bool:
    """Verifies Forgejo/Gitea X-Forgejo-Signature (hex or sha256=hex) HMAC-SHA256 header."""
    if not signature_header or not webhook_secret:
        return False
    supplied = signature_header.strip().removeprefix("sha256=")
    expected = hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, supplied)


def extract_target_files_from_body(body: str) -> list[str]:
    """Extracts candidate file paths from markdown issue bodies."""
    found: list[str] = []
    for match in _BACKTICK_PATH_RE.findall(body or ""):
        if "/" in match or match.endswith((".py", ".yaml", ".yml", ".json", ".sql", ".toml")):
            found.append(match)
    for line in (body or "").splitlines():
        if line.lower().startswith("target files:"):
            raw = line.split(":", 1)[1]
            for part in raw.split(","):
                cleaned = part.strip().strip("`")
                if cleaned:
                    found.append(cleaned)
    return list(dict.fromkeys(found))


class GitHubIssueSync:
    """Handles GitHub Issues & PR-merge webhooks and publishes autonomous scanner findings."""

    def __init__(
        self,
        scheduler: DualTrackScheduler,
        curator_agent: RetrospectiveCuratorAgent | None = None,
        repo_path: str | Path = ".",
    ) -> None:
        self.scheduler = scheduler
        self.curator_agent = curator_agent
        self.repo_path = Path(repo_path)

    _ACTIVE_TRACKED_STATUSES = frozenset(
        {"IN_PROGRESS", "PAUSED_PREEMPTED", "ESCALATED_HITL", "PR_READY", "MERGED"}
    )

    def _ingest_webhook_issue(
        self,
        *,
        ticket_id: str,
        issue_num: int,
        title: str,
        body: str,
        labels: list[str],
        provider: str | None = None,
    ) -> dict[str, Any]:
        labels_lower = {lbl.lower() for lbl in labels}
        is_feature = "type:feature" in labels_lower
        is_queued_bug = "type:bug" in labels_lower and "agent:queued" in labels_lower
        if not is_feature and not is_queued_bug:
            prefix = f"{provider.capitalize()} issue" if provider else "Issue"
            return {"handled": False, "reason": f"{prefix} labels not tracked by Batuta"}

        existing = self.scheduler.backlog_store.get_ticket(ticket_id)
        if existing is not None and existing.status in self._ACTIVE_TRACKED_STATUSES:
            resp: dict[str, Any] = {
                "handled": True,
                "event": "issues",
                "ticket_id": existing.ticket_id,
                "track": existing.track,
                "status": existing.status,
                "priority_score": existing.priority_score,
                "preempt_triggered": False,
                "already_tracked": True,
            }
            if provider:
                resp["provider"] = provider
            return resp

        item = IncomingWorkItem(
            ticket_id=ticket_id,
            source="GITHUB_ISSUE",
            title=title,
            description=body or title,
            repo_url=str(self.repo_path),
            target_files=extract_target_files_from_body(body),
            labels=labels,
            github_issue_number=issue_num,
        )
        ticket, decision = self.scheduler.submit_work_item(item)
        resp = {
            "handled": True,
            "event": "issues",
            "ticket_id": ticket.ticket_id,
            "track": ticket.track,
            "status": ticket.status,
            "priority_score": ticket.priority_score,
            "preempt_triggered": decision.preempt_active_track_b and not decision.is_duplicate,
        }
        if provider:
            resp["provider"] = provider
        return resp

    def _handle_merged_change(
        self,
        *,
        title: str,
        head_ref: str,
        merge_sha: str,
        fallback_ticket_id: str,
        event_name: str,
        provider: str | None = None,
    ) -> dict[str, Any]:
        candidate_ids: list[str] = []
        if head_ref.startswith("batuta/"):
            branch_tid = head_ref.split("batuta/", 1)[1].strip()
            if branch_tid and "/" not in branch_tid:
                candidate_ids.append(branch_tid)
        match = _TICKET_TITLE_RE.search(title)
        if match:
            candidate_ids.append(match.group(1))

        ticket_id: str | None = None
        for cid in candidate_ids:
            if self.scheduler.backlog_store.get_ticket(cid) is not None:
                ticket_id = cid
                break

        if ticket_id is not None:
            self.scheduler.backlog_store.update_status(ticket_id, "MERGED")
        else:
            ticket_id = candidate_ids[0] if candidate_ids else fallback_ticket_id

        retro_dict: dict[str, Any] | None = None
        if self.curator_agent is not None:
            report = self.curator_agent.sync_merged_pr(
                ticket_id=ticket_id,
                repo_path=self.repo_path,
                merge_commit_sha=merge_sha,
                persist=True,
            )
            retro_dict = report.model_dump()

        resp: dict[str, Any] = {
            "handled": True,
            "event": event_name,
            "ticket_id": ticket_id,
            "merge_commit_sha": merge_sha,
            "retrospective_report": retro_dict,
        }
        if provider:
            resp["provider"] = provider
        return resp

    def handle_webhook_event(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "")

        if event_type == "issues" and action in ("opened", "labeled", "reopened"):
            issue = payload.get("issue") or {}
            try:
                issue_num = int(issue.get("number") or 0)
            except (TypeError, ValueError):
                return {"handled": False, "reason": "Invalid issue number"}
            if issue_num <= 0:
                return {"handled": False, "reason": "Missing positive issue number"}
            labels = [str(lbl.get("name", "")) for lbl in (issue.get("labels") or [])]
            return self._ingest_webhook_issue(
                ticket_id=f"GH-{issue_num}",
                issue_num=issue_num,
                title=str(issue.get("title") or ""),
                body=str(issue.get("body") or ""),
                labels=labels,
            )

        if event_type == "pull_request" and action == "closed":
            pr = payload.get("pull_request") or {}
            if pr.get("merged") is not True:
                return {"handled": False, "reason": "PR closed without merge"}
            return self._handle_merged_change(
                title=str(pr.get("title") or ""),
                head_ref=str((pr.get("head") or {}).get("ref") or ""),
                merge_sha=str(pr.get("merge_commit_sha") or "HEAD"),
                fallback_ticket_id=f"PR-{pr.get('number', '0')}",
                event_name="pull_request_merged",
            )

        return {"handled": False, "reason": f"Ignored {event_type}/{action}"}

    def handle_gitlab_webhook_event(
        self, event_type: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Handles GitLab Issue Hook and Merge Request Hook webhook payloads."""
        kind = str(payload.get("object_kind") or "").lower()
        attrs = payload.get("object_attributes") or {}
        action = str(attrs.get("action") or "").lower()

        if kind == "issue" or event_type.lower() == "issue hook":
            if action not in ("open", "reopen", "update"):
                return {"handled": False, "reason": f"Ignored GitLab issue action {action}"}
            try:
                issue_iid = int(attrs.get("iid") or 0)
            except (TypeError, ValueError):
                return {"handled": False, "reason": "Invalid GitLab issue iid"}
            if issue_iid <= 0:
                return {"handled": False, "reason": "Missing positive GitLab issue iid"}
            raw_labels = payload.get("labels") or attrs.get("labels") or []
            labels = [
                str(lbl.get("title", "")) if isinstance(lbl, dict) else str(lbl)
                for lbl in raw_labels
            ]
            return self._ingest_webhook_issue(
                ticket_id=f"GL-{issue_iid}",
                issue_num=issue_iid,
                title=str(attrs.get("title") or ""),
                body=str(attrs.get("description") or ""),
                labels=labels,
                provider="gitlab",
            )

        if kind == "merge_request" or event_type.lower() == "merge request hook":
            state = str(attrs.get("state") or "").lower()
            if not (action == "merge" or (not action and state == "merged")):
                return {"handled": False, "reason": "GitLab MR not merged"}
            return self._handle_merged_change(
                title=str(attrs.get("title") or ""),
                head_ref=str(attrs.get("source_branch") or ""),
                merge_sha=str(attrs.get("merge_commit_sha") or "HEAD"),
                fallback_ticket_id=f"MR-{attrs.get('iid', '0')}",
                event_name="merge_request_merged",
                provider="gitlab",
            )

        return {"handled": False, "reason": f"Ignored GitLab event {event_type}/{kind}"}

    def handle_forgejo_webhook_event(
        self, event_type: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Handles Forgejo / Gitea issues and pull_request webhook payloads."""
        action = str(payload.get("action") or "")
        if event_type == "issues" and action in ("opened", "labeled", "reopened"):
            issue = payload.get("issue") or {}
            try:
                issue_num = int(issue.get("number") or 0)
            except (TypeError, ValueError):
                return {"handled": False, "reason": "Invalid Forgejo issue number"}
            if issue_num <= 0:
                return {"handled": False, "reason": "Missing positive Forgejo issue number"}
            labels = [str(lbl.get("name", "")) for lbl in (issue.get("labels") or [])]
            return self._ingest_webhook_issue(
                ticket_id=f"FJ-{issue_num}",
                issue_num=issue_num,
                title=str(issue.get("title") or ""),
                body=str(issue.get("body") or ""),
                labels=labels,
                provider="forgejo",
            )
        res = self.handle_webhook_event(event_type, payload)
        if res.get("handled"):
            res["provider"] = "forgejo"
        return res

    @staticmethod
    def publish_finding_issue(
        finding: FindingReport,
        repo_slug: str | None = None,
        dry_run: bool = False,
        repo_path: str | Path = ".",
    ) -> int | None:
        loc_lines = "\n".join(
            f"- `{loc.file_path}` (lines {loc.start_line}–{loc.end_line})"
            for loc in finding.affected_locations
        )
        body = (
            f"## Autonomous Scanner Finding (`{finding.finding_id}`)\n"
            f"- **Category:** `{finding.category}`\n"
            f"- **Severity:** `{finding.severity}`\n"
            f"- **Confidence:** `{finding.confidence_score:.2f}`\n\n"
            f"### Affected Locations\n{loc_lines}\n\n"
            f"### Root Cause Analysis\n{finding.root_cause_analysis}\n\n"
            f"### Reproduction Hypothesis\n{finding.reproduction_hypothesis}\n\n"
            f"### Suggested Fix Direction\n{finding.suggested_fix_direction}\n"
        )
        if dry_run:
            digest = hashlib.sha256(finding.finding_id.encode("utf-8")).hexdigest()
            return 1000 + (int(digest[:4], 16) % 9000)

        issue_title = f"[{finding.category}/{finding.severity}] {finding.title}"
        remote_or_slug = repo_slug
        if not remote_or_slug:
            remote_proc = subprocess.run(
                safe_host_git_cmd(repo_path, "remote", "get-url", "origin"),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if remote_proc.returncode == 0 and remote_proc.stdout.strip():
                remote_or_slug = remote_proc.stdout.strip()
        if remote_or_slug:
            try:
                rest_num = create_issue_via_rest(
                    remote_or_slug,
                    title=issue_title,
                    body=body,
                    labels=["type:bug", "agent:queued"],
                )
            except Exception as exc:
                logger.warning("REST issue publishing failed, falling back to gh CLI: %s", exc)
                rest_num = None
            if rest_num is not None:
                return rest_num

        cmd = [
            "gh",
            "issue",
            "create",
            "--title",
            issue_title,
            "--body",
            body,
            "--label",
            "type:bug",
            "--label",
            "agent:queued",
        ]
        if repo_slug:
            cmd.extend(["--repo", repo_slug])
        proc = subprocess.run(
            cmd, cwd=str(repo_path), capture_output=True, text=True, timeout=60, check=True
        )
        match = _ISSUE_URL_NUM_RE.search(proc.stdout.strip())
        return int(match.group(1)) if match else None
