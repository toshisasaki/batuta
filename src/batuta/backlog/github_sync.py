import hashlib
import hmac
import re
import subprocess
from pathlib import Path
from typing import Any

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

    def handle_webhook_event(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "")

        if event_type == "issues" and action in ("opened", "labeled", "reopened"):
            issue = payload.get("issue") or {}
            issue_num = int(issue.get("number", 0))
            title = str(issue.get("title") or "")
            body = str(issue.get("body") or "")
            labels = [str(lbl.get("name", "")) for lbl in (issue.get("labels") or [])]
            labels_lower = {lbl.lower() for lbl in labels}

            is_feature = "type:feature" in labels_lower
            is_queued_bug = "type:bug" in labels_lower and "agent:queued" in labels_lower
            if not is_feature and not is_queued_bug:
                return {"handled": False, "reason": "Issue labels not tracked by Batuta"}

            ticket_id = f"GH-{issue_num}"
            existing = self.scheduler.backlog_store.get_ticket(ticket_id)
            if existing is not None and existing.status in (
                "IN_PROGRESS",
                "PAUSED_PREEMPTED",
                "ESCALATED_HITL",
                "PR_READY",
                "MERGED",
            ):
                return {
                    "handled": True,
                    "event": "issues",
                    "ticket_id": existing.ticket_id,
                    "track": existing.track,
                    "status": existing.status,
                    "priority_score": existing.priority_score,
                    "preempt_triggered": False,
                    "already_tracked": True,
                }
            target_files = extract_target_files_from_body(body)
            item = IncomingWorkItem(
                ticket_id=ticket_id,
                source="GITHUB_ISSUE",
                title=title,
                description=body or title,
                repo_url=str(self.repo_path),
                target_files=target_files,
                labels=labels,
                github_issue_number=issue_num,
            )
            ticket, decision = self.scheduler.submit_work_item(item)
            return {
                "handled": True,
                "event": "issues",
                "ticket_id": ticket.ticket_id,
                "track": ticket.track,
                "status": ticket.status,
                "priority_score": ticket.priority_score,
                "preempt_triggered": decision.preempt_active_track_b and not decision.is_duplicate,
            }

        if event_type == "pull_request" and action == "closed":
            pr = payload.get("pull_request") or {}
            if pr.get("merged") is not True:
                return {"handled": False, "reason": "PR closed without merge"}

            pr_title = str(pr.get("title") or "")
            head_ref = str((pr.get("head") or {}).get("ref") or "")
            merge_sha = str(pr.get("merge_commit_sha") or "HEAD")

            ticket_id = ""
            m = _TICKET_TITLE_RE.search(pr_title)
            if m:
                ticket_id = m.group(1)
            elif head_ref.startswith("batuta/"):
                ticket_id = head_ref.split("batuta/", 1)[1]
            else:
                ticket_id = f"PR-{pr.get('number', '0')}"

            self.scheduler.backlog_store.update_status(ticket_id, "MERGED")
            retro_dict: dict[str, Any] | None = None
            if self.curator_agent is not None:
                report = self.curator_agent.sync_merged_pr(
                    ticket_id=ticket_id,
                    repo_path=self.repo_path,
                    merge_commit_sha=merge_sha,
                    persist=True,
                )
                retro_dict = report.model_dump()

            return {
                "handled": True,
                "event": "pull_request_merged",
                "ticket_id": ticket_id,
                "merge_commit_sha": merge_sha,
                "retrospective_report": retro_dict,
            }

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
            issue_iid = int(attrs.get("iid", 0))
            title = str(attrs.get("title") or "")
            body = str(attrs.get("description") or "")
            raw_labels = payload.get("labels") or attrs.get("labels") or []
            labels = [
                str(lbl.get("title", "")) if isinstance(lbl, dict) else str(lbl)
                for lbl in raw_labels
            ]
            labels_lower = {lbl.lower() for lbl in labels}
            is_feature = "type:feature" in labels_lower
            is_queued_bug = "type:bug" in labels_lower and "agent:queued" in labels_lower
            if not is_feature and not is_queued_bug:
                return {"handled": False, "reason": "GitLab issue labels not tracked by Batuta"}

            ticket_id = f"GL-{issue_iid}"
            existing = self.scheduler.backlog_store.get_ticket(ticket_id)
            if existing is not None and existing.status in (
                "IN_PROGRESS",
                "PAUSED_PREEMPTED",
                "ESCALATED_HITL",
                "PR_READY",
                "MERGED",
            ):
                return {
                    "handled": True,
                    "provider": "gitlab",
                    "event": "issues",
                    "ticket_id": existing.ticket_id,
                    "track": existing.track,
                    "status": existing.status,
                    "priority_score": existing.priority_score,
                    "preempt_triggered": False,
                    "already_tracked": True,
                }
            item = IncomingWorkItem(
                ticket_id=ticket_id,
                source="GITHUB_ISSUE",
                title=title,
                description=body or title,
                repo_url=str(self.repo_path),
                target_files=extract_target_files_from_body(body),
                labels=labels,
                github_issue_number=issue_iid,
            )
            ticket, decision = self.scheduler.submit_work_item(item)
            return {
                "handled": True,
                "provider": "gitlab",
                "event": "issues",
                "ticket_id": ticket.ticket_id,
                "track": ticket.track,
                "status": ticket.status,
                "priority_score": ticket.priority_score,
                "preempt_triggered": decision.preempt_active_track_b and not decision.is_duplicate,
            }

        if kind == "merge_request" or event_type.lower() == "merge request hook":
            state = str(attrs.get("state") or "").lower()
            is_merge_event = action == "merge" or (not action and state == "merged")
            if not is_merge_event:
                return {"handled": False, "reason": "GitLab MR not merged"}
            mr_title = str(attrs.get("title") or "")
            source_branch = str(attrs.get("source_branch") or "")
            merge_sha = str(attrs.get("merge_commit_sha") or "HEAD")

            m = _TICKET_TITLE_RE.search(mr_title)
            if m:
                ticket_id = m.group(1)
            elif source_branch.startswith("batuta/"):
                ticket_id = source_branch.split("batuta/", 1)[1]
            else:
                ticket_id = f"MR-{attrs.get('iid', '0')}"

            self.scheduler.backlog_store.update_status(ticket_id, "MERGED")
            retro_dict: dict[str, Any] | None = None
            if self.curator_agent is not None:
                report = self.curator_agent.sync_merged_pr(
                    ticket_id=ticket_id,
                    repo_path=self.repo_path,
                    merge_commit_sha=merge_sha,
                    persist=True,
                )
                retro_dict = report.model_dump()
            return {
                "handled": True,
                "provider": "gitlab",
                "event": "merge_request_merged",
                "ticket_id": ticket_id,
                "merge_commit_sha": merge_sha,
                "retrospective_report": retro_dict,
            }

        return {"handled": False, "reason": f"Ignored GitLab event {event_type}/{kind}"}

    def handle_forgejo_webhook_event(
        self, event_type: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Handles Forgejo / Gitea issues and pull_request webhook payloads."""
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
                check=False,
            )
            if remote_proc.returncode == 0 and remote_proc.stdout.strip():
                remote_or_slug = remote_proc.stdout.strip()
        if remote_or_slug:
            rest_num = create_issue_via_rest(
                remote_or_slug,
                title=issue_title,
                body=body,
                labels=["type:bug", "agent:queued"],
            )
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
        proc = subprocess.run(cmd, cwd=str(repo_path), capture_output=True, text=True, check=True)
        match = _ISSUE_URL_NUM_RE.search(proc.stdout.strip())
        return int(match.group(1)) if match else None
