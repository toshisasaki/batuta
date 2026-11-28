import json

from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.scanner.analyzer import ScannerAnalyzerAgent
from batuta.scanner.static_collectors import StaticAnalysisCollector


def _routing(rank: int, escalated_from: int | None = None) -> ModelBindingMetadata:
    return ModelBindingMetadata(
        requested_rank=rank,
        resolved_rank=rank,
        max_configured_rank=4,
        resolved_provider="google",
        resolved_model=f"model-rank-{rank}",
        fallback_index=0,
        escalated_from_rank=escalated_from,
    )


def test_static_ast_collector_detects_security_and_bug_patterns(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    sample = src_dir / "vulns.py"
    sample.write_text(
        "import subprocess\n"
        "import requests\n\n"
        "def bad(items=[]):\n"
        "    eval('1 + 1')\n"
        "    subprocess.run('ls', shell=True)\n"
        "    return requests.get('https://example.com')\n",
        encoding="utf-8",
    )

    collector = StaticAnalysisCollector()
    findings = collector.scan_python_ast(tmp_path, ["src/vulns.py"])
    by_rule = {f.rule_id: f for f in findings}

    assert "AST-BUG-MUTABLE-DEFAULT" in by_rule
    assert by_rule["AST-BUG-MUTABLE-DEFAULT"].start_line == 4
    assert "AST-SEC-EVAL" in by_rule
    assert by_rule["AST-SEC-EVAL"].start_line == 5
    assert "AST-SEC-SHELL-TRUE" in by_rule
    assert by_rule["AST-SEC-SHELL-TRUE"].start_line == 6
    assert "AST-PERF-NO-TIMEOUT" in by_rule
    assert by_rule["AST-PERF-NO-TIMEOUT"].start_line == 7


def test_scanner_analyzer_steps_up_rank_when_confidence_below_threshold(tmp_path, monkeypatch):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "danger.py").write_text("def run(expr):\n    return eval(expr)\n", encoding="utf-8")

    registry = ModelRegistry("config/models.yaml")
    seen_ranks: list[int] = []

    def fake_chat_completion(**kwargs):
        rank = kwargs["requested_rank"]
        seen_ranks.append(rank)
        esc = kwargs.get("escalated_from_rank")
        if rank == 1:
            payload = {
                "finding_id": "FIND-0001",
                "category": "SECURITY",
                "severity": "CRITICAL",
                "confidence_score": 0.62,
                "title": "Potential eval injection",
                "root_cause_analysis": "Needs call-graph check",
                "reproduction_hypothesis": "Call run('__import__(...)')",
                "affected_locations": [
                    {"file_path": "src/danger.py", "start_line": 2, "end_line": 2}
                ],
                "suggested_fix_direction": "Use ast.literal_eval",
                "escalated_to_next_rank": True,
            }
        else:
            payload = {
                "finding_id": "FIND-0001",
                "category": "SECURITY",
                "severity": "CRITICAL",
                "confidence_score": 0.91,
                "title": "Confirmed eval injection",
                "root_cause_analysis": "Untrusted expr passed to eval()",
                "reproduction_hypothesis": "Call run('__import__(...)')",
                "affected_locations": [
                    {"file_path": "src/danger.py", "start_line": 2, "end_line": 2}
                ],
                "suggested_fix_direction": "Replace eval() with safe parser",
                "escalated_to_next_rank": False,
            }
        return (
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(payload)}}]},
            _routing(rank, escalated_from=esc),
        )

    monkeypatch.setattr(registry, "chat_completion", fake_chat_completion)
    agent = ScannerAnalyzerAgent(registry, dry_run=False)
    summary = agent.scan_repository(tmp_path)

    assert seen_ranks == [1, 2]
    assert len(summary.vetted_findings) == 1
    report = summary.vetted_findings[0]
    assert report.model_routing.resolved_rank == 2
    assert report.model_routing.escalated_from_rank == 1
    assert report.confidence_score == 0.91


def test_scanner_discards_low_confidence_false_positives_at_max_rank(tmp_path, monkeypatch):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "fp.py").write_text("def f(x):\n    return eval(x)\n", encoding="utf-8")

    registry = ModelRegistry("config/models.yaml")

    def fake_low_confidence(**kwargs):
        rank = kwargs["requested_rank"]
        payload = {
            "finding_id": "FIND-0001",
            "category": "SECURITY",
            "severity": "LOW",
            "confidence_score": 0.35,
            "title": "Likely false positive",
            "root_cause_analysis": "Guarded static expression",
            "reproduction_hypothesis": "None",
            "affected_locations": [{"file_path": "src/fp.py", "start_line": 2, "end_line": 2}],
            "suggested_fix_direction": "No change needed",
            "escalated_to_next_rank": False,
        }
        return (
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(payload)}}]},
            _routing(rank, escalated_from=kwargs.get("escalated_from_rank")),
        )

    monkeypatch.setattr(registry, "chat_completion", fake_low_confidence)
    agent = ScannerAnalyzerAgent(registry, dry_run=False)
    summary = agent.scan_repository(tmp_path)

    assert summary.raw_findings_count == 1
    assert summary.vetted_findings == []


def test_scanner_does_not_escalate_rejected_false_positives_and_isolates_errors(
    tmp_path, monkeypatch
) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "two.py").write_text("def f(x):\n    eval(x)\n    exec(x)\n", encoding="utf-8")
    registry = ModelRegistry("config/models.yaml")
    ranks_seen: list[int] = []

    def fake_chat(**kwargs):
        rank = kwargs["requested_rank"]
        ranks_seen.append(rank)
        if len(ranks_seen) == 1:
            raise RuntimeError("transient single-finding failure")
        payload = {
            "finding_id": "FIND-0002",
            "category": "SECURITY",
            "severity": "LOW",
            "confidence_score": 0.20,
            "title": "Rejected FP",
            "root_cause_analysis": "Benign",
            "reproduction_hypothesis": "None",
            "affected_locations": [{"file_path": "src/two.py", "start_line": 3, "end_line": 3}],
            "suggested_fix_direction": "None",
            "escalated_to_next_rank": False,
        }
        return (
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(payload)}}]},
            _routing(rank),
        )

    monkeypatch.setattr(registry, "chat_completion", fake_chat)
    agent = ScannerAnalyzerAgent(registry, dry_run=False)
    summary = agent.scan_repository(tmp_path)
    assert summary.raw_findings_count == 2
    assert summary.vetted_findings == []
    # Finding 1 failed gracefully; Finding 2 stopped at Rank 1 without escalating to Ranks 2..4
    assert ranks_seen == [1, 1]


def test_polyglot_scanner_stratified_sampling_and_since_diff(tmp_path):
    import subprocess

    # 1. Verify expanded semgrep rules load cleanly and cover Python, TS/JS, Go, and Rust
    from pathlib import Path

    import yaml

    rules_doc = yaml.safe_load(Path("docker/semgrep-rules.yaml").read_text(encoding="utf-8"))
    langs = {lang for r in rules_doc["rules"] for lang in r["languages"]}
    assert {"python", "typescript", "javascript", "go", "rust"}.issubset(langs)

    # 2. Verify polyglot offline detection + directory-stratified sampling
    repo = tmp_path / "poly_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)

    (repo / "aaa").mkdir()
    for i in range(4):
        (repo / "aaa" / f"f{i}.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "zzz").mkdir()
    (repo / "zzz" / "api.ts").write_text("const v = eval(userInput);\n", encoding="utf-8")
    (repo / "zzz" / "client.go").write_text(
        "package main\nvar tlsCfg = TLS{InsecureSkipVerify: true}\n", encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)

    collector = StaticAnalysisCollector()
    # With max_files=3, directory-stratified sampling still includes zzz/ (not starved by aaa/)
    sampled = collector.discover_source_files(repo, max_files=3)
    assert any(p.startswith("zzz/") for p in sampled)

    # Commit a Rust file change and test --since HEAD~1 incremental discovery
    (repo / "zzz" / "lib.rs").write_text(
        "fn bad(x: u32) -> i32 { unsafe { std::mem::transmute(x) } }\n", encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(repo), "add", "zzz/lib.rs"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "add rust"], check=True)

    changed_files, changed_findings = collector.collect_all(repo, since_ref="HEAD~1")
    assert changed_files == ["zzz/lib.rs"]
    assert any(f.rule_id == "POLY-RS-TRANSMUTE" for f in changed_findings)

    all_files, all_findings = collector.collect_all(repo)
    rule_ids = {f.rule_id for f in all_findings}
    assert "POLY-JS-EVAL" in rule_ids
    assert "POLY-GO-TLS-SKIP" in rule_ids
    assert "POLY-RS-TRANSMUTE" in rule_ids
    assert len(all_files) == 7


def test_scanner_records_telemetry_and_enforces_daily_cost_breaker(tmp_path, monkeypatch):
    import pytest

    from batuta.governance.circuit_breaker import CircuitBreakerTrippedError, TicketCircuitBreaker
    from batuta.governance.config import CircuitBreakerConfig
    from batuta.telemetry.store import TelemetryStore

    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "danger.py").write_text("def run(x):\n    return eval(x)\n", encoding="utf-8")

    store = TelemetryStore(tmp_path / "tel.db")
    breaker = TicketCircuitBreaker(CircuitBreakerConfig(max_daily_cost_usd=0.0015), store)
    registry = ModelRegistry("config/models.yaml")
    # Route scanner to cloud Rank 2 so real non-zero USD cost accrues in TelemetryStore
    registry.config.agent_overrides["scanner_analyzer"] = {"min_rank": 2}
    registry.attach_telemetry(store, breaker)

    payload = {
        "finding_id": "FIND-0001",
        "category": "SECURITY",
        "severity": "CRITICAL",
        "confidence_score": 0.92,
        "title": "Confirmed eval injection",
        "root_cause_analysis": "Direct eval on untrusted input",
        "reproduction_hypothesis": "Call run('1+1')",
        "affected_locations": [{"file_path": "src/danger.py", "start_line": 2, "end_line": 2}],
        "suggested_fix_direction": "Avoid eval",
        "escalated_to_next_rank": False,
    }

    def fake_litellm_completion(**kwargs):
        return {
            "id": "cmpl-scan-1",
            "model": kwargs["model"],
            "choices": [{"message": {"role": "assistant", "content": json.dumps(payload)}}],
            "usage": {"prompt_tokens": 2000, "completion_tokens": 500, "total_tokens": 2500},
        }

    monkeypatch.setattr("litellm.completion", fake_litellm_completion)
    agent = ScannerAnalyzerAgent(registry, dry_run=False)
    summary = agent.scan_repository(tmp_path)
    assert len(summary.vetted_findings) == 1

    spans = store.list_spans()
    assert len(spans) == 1
    assert spans[0].phase == "SCAN"
    assert spans[0].agent_role == "scanner_analyzer"
    assert spans[0].total_tokens == 2500

    # Second scan exceeds max_daily_cost_usd=0.001 and trips circuit breaker
    with pytest.raises(CircuitBreakerTrippedError) as exc_info:
        agent.scan_repository(tmp_path)
    assert exc_info.value.reason == "MAX_DAILY_COST_USD"
