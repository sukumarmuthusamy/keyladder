"""Every report format renders, carries versions/config hash/environment, is redacted and escaped."""

from __future__ import annotations

import json
from pathlib import Path

from keyladder.evals.compare import compare_reports
from keyladder.evals.loader import parse_scenario
from keyladder.evals.report import build_report, exit_code, redact_document, render
from keyladder.evals.runner import run_suite
from keyladder.evals.schema import PolicyVariant
from tests.evals.conftest import scenario


async def _doc() -> dict[str, object]:
    data = scenario()
    data["title"] = "Title with <script>alert(1)</script> markup"
    ls = [parse_scenario(data)]
    run = await run_suite(ls)
    return build_report(ls, run, suite_label="tests")


async def test_json_report_shape() -> None:
    doc = await _doc()
    assert doc["synthetic"] is True and "no real provider" in doc["notice"]
    assert doc["suite"]["scenario_versions"] == {"test.ladder": 1}
    assert len(doc["suite"]["config_hash"]) == 16
    env = doc["environment"]
    assert {"python", "os_family", "cpu_count", "keyladder_version", "git_sha"} <= set(env)
    assert doc["summary"]["verdict"] == "pass" and exit_code(doc) == 0
    gates = {g["key"]: g for g in doc["gates"]}
    assert gates["fallback_success"]["status"] == "pass"
    assert gates["cost_estimation_accuracy"]["status"] == "not_measured"
    assert gates["evaluation_reproducibility"]["status"] == "not_measured"
    assert gates["added_overhead_p50_p95"]["status"] == "recorded"
    sc = doc["scenarios"][0]
    assert sc["checks"] and {"expected", "actual", "reason", "gate", "passed"} <= set(sc["checks"][0])
    json.loads(render(doc, "json"))


async def test_reports_contain_no_secrets_users_or_paths() -> None:
    doc = await _doc()
    text = render(doc, "json") + render(doc, "md") + render(doc, "html")
    assert "FAKE-EVAL-SECRET" not in text
    assert "kl-" not in text.replace("keyladder", "")
    assert str(Path.home()) not in text or str(Path.home()) in ("/", "")


def test_redaction_scrubs_secret_shapes_and_home() -> None:
    doc = {
        "a": f"key at {Path.home()}/x and sk-proj-ABCDEFGHIJKLMNOPQRSTUVWX",
        "n": [1, {"b": "gsk_ABCDEFGHIJKLMNOPQRST"}],
    }
    out = redact_document(doc)
    assert "sk-proj" not in json.dumps(out) and "gsk_" not in json.dumps(out)
    assert out["a"].startswith("key at ~/x") or str(Path.home()) in ("/", "")
    assert out["n"][0] == 1


async def test_markdown_and_html_render_and_escape() -> None:
    doc = await _doc()
    md = render(doc, "md")
    assert md.startswith("# Keyladder evaluation report") and "| fallback_success | pass |" in md
    html = render(doc, "html")
    assert html.startswith("<!doctype html>") and "</html>" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    # self-contained: no external assets
    for needle in ("http://", "https://", "<link", "src="):
        assert needle not in html


async def test_failed_report_has_failures_section_and_nonzero_exit() -> None:
    data = scenario()
    data["requests"][0]["expect"]["status"] = 418
    ls = [parse_scenario(data)]
    doc = build_report(ls, await run_suite(ls))
    assert exit_code(doc) == 1
    md = render(doc, "md")
    assert "## Failures" in md and "r1.status" in md


async def test_policy_comparison_counts_mistakes() -> None:
    data = scenario()
    ls = [parse_scenario(data)]
    a = build_report(ls, await run_suite(ls))
    # variant B caps attempts at 1: the fallback no longer happens, so B fails the fallback checks
    from keyladder.evals.runner import RunOptions

    variant = PolicyVariant(name="one-shot", route_overrides={"max_attempts": 1})
    b = build_report(ls, await run_suite(ls, RunOptions(variant=variant)), variant=variant)
    cmp = compare_reports(a, b, label_a="A", label_b="one-shot")
    assert cmp["verdict"].startswith("A wins"), cmp["verdict"]
    rows = {m["label"]: m for m in cmp["metrics"]}
    assert rows["fallback correctness"]["a"].startswith("4/4")
    assert not rows["fallback correctness"]["b"].startswith("4/4")
    assert cmp["scenarios"][0]["changed_checks"]
    assert "Policy comparison" in render({**a, "comparison": cmp}, "md")
