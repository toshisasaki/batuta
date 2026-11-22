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
