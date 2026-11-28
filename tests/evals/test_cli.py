"""``keyladder eval`` exit codes: 0 all pass, 1 any check fails (CI gate), 2 invalid input."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from keyladder.cli import app
from tests.evals.conftest import scenario, write

runner = CliRunner()


def test_validate_ok_and_bad(tmp_path: Path) -> None:
    good = write(tmp_path / "good" / "s.yaml", scenario())
    r = runner.invoke(app, ["eval", "validate", str(good)])
    assert r.exit_code == 0 and "1 scenario(s) valid" in r.output
    bad = write(tmp_path / "bad" / "s.yaml", scenario(category="nope"))
    r = runner.invoke(app, ["eval", "validate", str(bad)])
    assert r.exit_code == 2 and "category" in r.output


def test_list(tmp_path: Path) -> None:
    write(tmp_path / "s.yaml", scenario())
    r = runner.invoke(app, ["eval", "list", "--suite", str(tmp_path), "--json"])
    assert r.exit_code == 0
    assert json.loads(r.stdout)[0]["id"] == "test.ladder"


def test_run_exit_codes_and_reports(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    write(suite / "ok.yaml", scenario())
    out = tmp_path / "out"
    r = runner.invoke(app, ["eval", "run", "--suite", str(suite), "--out", str(out), "-q"])
    assert r.exit_code == 0, r.output
    files = sorted(p.suffix for p in out.iterdir())
    assert files == [".html", ".json", ".md"]
    doc = json.loads(next(out.glob("*.json")).read_text())
    assert doc["summary"]["verdict"] == "pass"

    broken = scenario(id="test.broken")
    broken["requests"][0]["expect"]["served_by"] = "G1/mock-text"
    write(suite / "broken.yaml", broken)
    r = runner.invoke(app, ["eval", "run", "--suite", str(suite), "--format", "json", "-q"])
    assert r.exit_code == 1
    r = runner.invoke(
        app, ["eval", "run", "--suite", str(suite), "--scenario", "test.ladder", "--format", "md", "-q"]
    )
    assert r.exit_code == 0 and "# Keyladder evaluation report" in r.stdout
    r = runner.invoke(app, ["eval", "run", "--suite", str(suite), "--scenario", "nothing.here"])
    assert r.exit_code == 2
    r = runner.invoke(app, ["eval", "run", "--suite", str(suite), "--format", "pdf"])
    assert r.exit_code == 2


def test_run_with_policy_comparison(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    write(suite / "ok.yaml", scenario())
    policy = tmp_path / "p.yaml"
    policy.write_text("name: one-shot\nroute_overrides: {max_attempts: 1}\n", encoding="utf-8")
    r = runner.invoke(
        app, ["eval", "run", "--suite", str(suite), "--compare-policy", str(policy), "--format", "json", "-q"]
    )
    assert r.exit_code == 0, r.output  # the baseline passes; the variant's mistakes are reported, not gated
    doc = json.loads(r.stdout[: r.stdout.rindex("}") + 1])
    assert doc["comparison"]["b"]["label"] == "one-shot"
    assert doc["comparison"]["verdict"].startswith("scenario policy wins")
