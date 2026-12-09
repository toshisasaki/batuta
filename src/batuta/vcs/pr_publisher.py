import subprocess
from pathlib import Path
from typing import Any

from batuta.gateway.model_registry import ModelBindingMetadata
from batuta.security import validate_cli_arg
from batuta.vcs.git_safe import safe_git_env, safe_host_git_cmd
from batuta.vcs.rest_clients import create_pull_request_via_rest, parse_git_remote


class DraftPRPublisher:
    """Constructs GitHub CLI commands to push verified branches and open draft Pull Requests."""

    @staticmethod
    def build_pr_body(
        ticket_id: str,
        routing: ModelBindingMetadata,
        attempt_number: int,
        verification_report: dict[str, Any] | None = None,
        patch_result: dict[str, Any] | None = None,
        max_attempts: int | None = None,
        deliberation_result: dict[str, Any] | None = None,
        peer_review_result: dict[str, Any] | None = None,
    ) -> str:
        attempts_str = (
            f"{attempt_number} / {max_attempts}"
            if max_attempts is not None
            else str(attempt_number)
        )
        lines = [
            "## Batuta Automated Pull Request",
            f"- **Ticket ID:** `{ticket_id}`",
            f"- **Attempts:** {attempts_str}",
            (
                f"- **Resolved Rank:** Rank {routing.resolved_rank} "
                f"(`{routing.resolved_provider}/{routing.resolved_model}`, "
                f"fallback_index={routing.fallback_index}, "
                f"escalated_from_rank={routing.escalated_from_rank})"
            ),
        ]

        if patch_result:
            mod_files = patch_result.get("modified_files") or []
            test_files = patch_result.get("added_test_files") or []
            if mod_files:
                lines.append(f"- **Modified Files:** {', '.join(f'`{f}`' for f in mod_files)}")
            if test_files:
                lines.append(f"- **Test Files:** {', '.join(f'`{f}`' for f in test_files)}")

        if deliberation_result:
            spec = deliberation_result.get("implementation_spec") or {}
            tp = deliberation_result.get("test_plan") or {}
            audit = deliberation_result.get("audit_verdict") or {}
            lines.extend(
                [
                    "",
                    "### Architectural Deliberation & Test Strategy",
                    f"- **Deliberation Turns:** {deliberation_result.get('turns_used', 0)}",
                    f"- **Architectural Summary:** {spec.get('architectural_summary', 'N/A')}",
                ]
            )
            patterns = spec.get("design_patterns_applied") or []
            if patterns:
                lines.append(f"- **Design Patterns:** {', '.join(patterns)}")
            criteria = tp.get("acceptance_criteria") or []
            if criteria:
                lines.append(f"- **Acceptance Criteria:** {'; '.join(criteria)}")
            lines.append(
                f"- **Pre-Implementation Security Audit:** `{audit.get('verdict', 'N/A')}`"
            )

        if verification_report and verification_report.get("gate_results"):
            lines.extend(
                [
                    "",
                    "### Verification Gate Results",
                    "| Gate | Status | Exit Code |",
                    "| :--- | :--- | :--- |",
                ]
            )
            for gate in verification_report["gate_results"]:
                status = "PASS" if gate.get("passed") else "FAIL"
                lines.append(f"| `{gate.get('gate_name')}` | {status} | {gate.get('exit_code')} |")

        if peer_review_result:
            pr_audit = peer_review_result.get("audit_verdict") or {}
            pr_qa = peer_review_result.get("qa_verdict") or {}
            lines.extend(
                [
                    "",
                    "### Post-Implementation Security & QA Diff Review",
                    f"- **Security Diff Audit (`POST_IMPLEMENTATION_DIFF`):** `{pr_audit.get('verdict', 'N/A')}`",
                    f"- **Standards Compliance Notes:** {pr_audit.get('standards_compliance_notes', 'N/A')}",
                    f"- **QA Diff Sign-Off:** `{pr_qa.get('qa_sign_off', 'N/A')}`",
                ]
            )

        return "\n".join(lines) + "\n"

    @staticmethod
    def build_gh_pr_command(
        branch_name: str,
        base_branch: str,
        ticket_id: str,
        title: str,
        routing: ModelBindingMetadata,
        attempt_number: int,
        body_override: str | None = None,
        draft: bool = True,
    ) -> list[str]:
        body = body_override or (
            f"## Batuta Automated Pull Request\n"
            f"- **Ticket ID:** `{ticket_id}`\n"
            f"- **Attempts:** {attempt_number}\n"
            f"- **Resolved Rank:** Rank {routing.resolved_rank} "
            f"(`{routing.resolved_provider}/{routing.resolved_model}`, fallback_index={routing.fallback_index})\n"
        )
        cmd = ["gh", "pr", "create"]
        if draft:
            cmd.append("--draft")
        cmd.extend(
            [
                "--head",
                branch_name,
                "--base",
                base_branch,
                "--title",
                f"[{ticket_id}] {title}",
                "--body",
                body,
            ]
        )
        return cmd

    def publish(
        self,
        workspace_path: str,
        branch_name: str,
        base_branch: str,
        ticket_id: str,
        title: str,
        routing: ModelBindingMetadata,
        attempt_number: int,
        verification_report: dict[str, Any] | None = None,
        patch_result: dict[str, Any] | None = None,
        deliberation_result: dict[str, Any] | None = None,
        peer_review_result: dict[str, Any] | None = None,
        dry_run: bool = False,
        draft: bool = True,
    ) -> str:
        if not verification_report or not verification_report.get("overall_passed"):
            raise PermissionError("Cannot publish PR when verification gates have not passed.")

        gate_results = verification_report.get("gate_results") or []
        gitleaks_entries = [g for g in gate_results if g.get("gate_name") == "GITLEAKS_SECRETS"]
        gitleaks_ok = bool(gitleaks_entries) and all(
            g.get("passed", False) for g in gitleaks_entries
        )
        if not gitleaks_ok:
            raise PermissionError(
                "Cannot publish PR when GITLEAKS_SECRETS gate failed or is missing."
            )

        if peer_review_result is not None and not peer_review_result.get("approved"):
            raise PermissionError(
                "Cannot publish PR when post-implementation peer review has not approved the diff."
            )

        if dry_run:
            return f"https://github.com/dry-run/repo/pull/{ticket_id}"

        safe_branch = validate_cli_arg(branch_name, name="branch_name")
        safe_base = validate_cli_arg(base_branch, name="base_branch")
        git_env = safe_git_env()

        subprocess.run(
            safe_host_git_cmd(workspace_path, "checkout", "-B", safe_branch),
            capture_output=True,
            text=True,
            env=git_env,
            timeout=30,
            check=True,
        )
        subprocess.run(
            safe_host_git_cmd(workspace_path, "add", "-A"),
            capture_output=True,
            text=True,
            env=git_env,
            timeout=30,
            check=True,
        )
        staged_proc = subprocess.run(
            safe_host_git_cmd(workspace_path, "diff", "--cached", "--name-only", "-z"),
            capture_output=True,
            text=True,
            env=git_env,
            timeout=15,
            check=False,
        )
        ignored_dirs = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
        ignored_prefixes = (".aider", ".coverage")
        ignored_names = {".env", ".env.local"}
        cache_paths = [
            p
            for p in staged_proc.stdout.split("\x00")
            if p
            and (
                ignored_dirs.intersection(Path(p).parts)
                or Path(p).name in ignored_names
                or Path(p).name.startswith(ignored_prefixes)
            )
        ]
        if cache_paths:
            subprocess.run(
                safe_host_git_cmd(workspace_path, "reset", "-q", "HEAD", "--", *cache_paths),
                capture_output=True,
                text=True,
                env=git_env,
                timeout=15,
                check=False,
            )
        has_staged = subprocess.run(
            safe_host_git_cmd(workspace_path, "diff", "--cached", "--quiet"),
            capture_output=True,
            text=True,
            env=git_env,
            timeout=15,
            check=False,
        )
        if has_staged.returncode != 0:
            subprocess.run(
                safe_host_git_cmd(
                    workspace_path,
                    "-c",
                    "user.name=Batuta Bot",
                    "-c",
                    "user.email=batuta@noreply.local",
                    "commit",
                    "-m",
                    f"[{ticket_id}] {title}",
                ),
                capture_output=True,
                text=True,
                env=git_env,
                timeout=30,
                check=True,
            )

        subprocess.run(
            safe_host_git_cmd(
                workspace_path,
                "push",
                "-u",
                "origin",
                f"refs/heads/{safe_branch}",
                disable_ssh_command=True,
            ),
            capture_output=True,
            text=True,
            env=git_env,
            timeout=60,
            check=True,
        )

        body = self.build_pr_body(
            ticket_id=ticket_id,
            routing=routing,
            attempt_number=attempt_number,
            verification_report=verification_report,
            patch_result=patch_result,
            deliberation_result=deliberation_result,
            peer_review_result=peer_review_result,
        )
        remote_proc = subprocess.run(
            safe_host_git_cmd(workspace_path, "remote", "get-url", "origin"),
            capture_output=True,
            text=True,
            env=git_env,
            timeout=15,
            check=False,
        )
        remote_provider: str | None = None
        if remote_proc.returncode == 0 and remote_proc.stdout.strip():
            remote_url = remote_proc.stdout.strip()
            try:
                remote_provider = parse_git_remote(remote_url).provider
            except ValueError:
                remote_provider = None
            try:
                rest_url = create_pull_request_via_rest(
                    remote_url,
                    head_branch=safe_branch,
                    base_branch=safe_base,
                    title=f"[{ticket_id}] {title}",
                    body=body,
                    draft=draft,
                )
            except ValueError:
                rest_url = None
            if rest_url:
                return rest_url

        if remote_provider is not None and remote_provider != "github":
            raise RuntimeError(
                f"No REST API token configured for {remote_provider} remote and gh CLI "
                "cannot publish non-GitHub merge requests."
            )

        gh_cmd = self.build_gh_pr_command(
            branch_name=safe_branch,
            base_branch=safe_base,
            ticket_id=ticket_id,
            title=title,
            routing=routing,
            attempt_number=attempt_number,
            body_override=body,
            draft=draft,
        )
        gh_proc = subprocess.run(
            gh_cmd,
            cwd=workspace_path,
            capture_output=True,
            text=True,
            env=git_env,
            timeout=60,
            check=True,
        )
        return gh_proc.stdout.strip()
