"""Scenario schema validation: good files load, bad files fail with located, readable errors."""

from __future__ import annotations

from pathlib import Path

import pytest

from keyladder.evals.loader import ScenarioError, load_scenario, load_suite, parse_scenario
from keyladder.evals.schema import CATEGORIES
from tests.evals.conftest import SUITE, scenario, write


def test_bundled_suite_is_valid_and_covers_every_category() -> None:
    suite = load_suite(SUITE)
    assert len(suite) >= 40
    assert {s.scenario.category for s in suite} == set(CATEGORIES)
    assert len({s.scenario.id for s in suite}) == len(suite)


BLUEPRINT_FIXTURES = (
    "simple-text",
    "short-tool-call",
    "multi-tool-turn",
    "strict-json-schema",
    "long-context-limit",
    "429-then-success",
    "mismatch-json-capability",
    "upstream-auth-failure",
    "partial-sse-cut",
    "budget-near-zero",
    "concurrency-100",
    "malicious-upstream-payload",
    "failure-after-debit",
)


def test_every_blueprint_fixture_has_a_scenario() -> None:
    tags = {t for s in load_suite(SUITE) for t in s.scenario.tags}
    missing = [f for f in BLUEPRINT_FIXTURES if f"fixture:{f}" not in tags]
    assert missing == []


def test_every_routing_strategy_has_a_scenario() -> None:
    tags = {t for s in load_suite(SUITE) for t in s.scenario.tags}
    for strategy in ("priority", "round_robin", "weighted", "latency", "cost", "reliability"):
        assert f"strategy:{strategy}" in tags


@pytest.mark.parametrize(
    ("change", "needle"),
    [
        ({"category": "vibes"}, "category"),
        ({"id": "Bad Id!"}, "id"),
        ({"version": 0}, "version"),
        ({"upstream": {"NOPE/mock-text": {"steps": ["mock-429"]}}}, "unknown deployment 'NOPE/mock-text'"),
        ({"upstream": {"G1/mock-text": {"steps": ["mock-explode"]}}}, "unknown mock behavior"),
        (
            {"upstream": {"G1/mock-text": {"steps": [{"status": 500, "behavior": "mock-text"}]}}},
            "exactly one",
        ),
        ({"surprise": True}, "surprise"),
    ],
)
def test_invalid_scenarios_are_rejected_with_location(change: dict[str, object], needle: str) -> None:
    with pytest.raises(ScenarioError) as info:
        parse_scenario(scenario(**change), "bad.yaml")
    assert needle in str(info.value)
    assert str(info.value).startswith("bad.yaml")


def test_reference_errors() -> None:
    data = scenario()
    data["gateway"]["credentials"][0]["models"] = ["not-declared"]
    with pytest.raises(ScenarioError, match="not declared"):
        parse_scenario(data)
    data = scenario()
    data["requests"][0]["key"] = "ghost"
    with pytest.raises(ScenarioError, match="unknown key 'ghost'"):
        parse_scenario(data)
    data = scenario()
    data["requests"][0]["expect"]["served_by"] = "Q9/mock-text"
    with pytest.raises(ScenarioError, match="unknown deployment"):
        parse_scenario(data)
    data = scenario()
    data["requests"][0]["continue_from"] = "later"
    with pytest.raises(ScenarioError, match="continues unknown or later request"):
        parse_scenario(data)
    data = scenario()
    data["requests"][0]["expect"]["attempt_outcomes"] = ["success"]
    with pytest.raises(ScenarioError, match="differ in length"):
        parse_scenario(data)


def test_capability_names_and_states_are_checked() -> None:
    data = scenario()
    data["gateway"]["models"][0]["capabilities"] = ["chat", "telepathy"]
    with pytest.raises(ScenarioError, match="unknown capability 'telepathy'"):
        parse_scenario(data)
    data["gateway"]["models"][0]["capabilities"] = {"chat": "probably"}
    with pytest.raises(ScenarioError, match="unknown capability state"):
        parse_scenario(data)


def test_yaml_syntax_error_reports_line(tmp_path: Path) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text("id: x\nversion: [1\n", encoding="utf-8")
    with pytest.raises(ScenarioError, match="line"):
        load_scenario(path)


def test_suite_reports_all_bad_files_and_duplicate_ids(tmp_path: Path) -> None:
    write(tmp_path / "a.yaml", scenario())
    write(tmp_path / "b.yaml", scenario())  # same id
    write(tmp_path / "c.yaml", scenario(category="nope"))
    with pytest.raises(ScenarioError) as info:
        load_suite(tmp_path)
    text = str(info.value)
    assert "duplicate id" in text and "c.yaml" in text


def test_digest_is_stable_and_changes_with_content() -> None:
    a = parse_scenario(scenario())
    b = parse_scenario(scenario())
    c = parse_scenario(scenario(version=2))
    assert a.digest == b.digest != c.digest


def test_operation_steps_are_only_allowed_in_the_operations_category() -> None:
    data = scenario()
    data["requests"][0]["operation"] = {"kind": "backup_restore"}
    with pytest.raises(ScenarioError, match="operations category"):
        parse_scenario(data)
    data["category"] = "operations"
    assert parse_scenario(data).scenario.requests[0].operation is not None
    data["requests"][0]["operation"] = {"kind": "format_disk"}
    with pytest.raises(ScenarioError, match="kind"):
        parse_scenario(data)


def test_operations_manual_scenarios_exist() -> None:
    ids = {s.scenario.id for s in load_suite(SUITE)}
    assert {
        "operations.backup-restore",
        "operations.missing-master-key",
        "operations.failed-migration",
    } <= ids
