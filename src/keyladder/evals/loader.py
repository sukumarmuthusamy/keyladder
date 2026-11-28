"""Load and validate scenario files with clear, file-located error messages."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from keyladder.evals.schema import PolicyVariant, Scenario

MAX_FILE_BYTES = 512 * 1024
MAX_SCENARIOS = 500


class ScenarioError(ValueError):
    """A scenario file is unreadable or invalid. ``problems`` lists ``(location, message)`` pairs."""

    def __init__(self, path: str, problems: list[tuple[str, str]]) -> None:
        self.path = path
        self.problems = problems
        lines = [f"{path}: {loc}: {msg}" if loc else f"{path}: {msg}" for loc, msg in problems]
        super().__init__("\n".join(lines))


@dataclass(frozen=True)
class LoadedScenario:
    scenario: Scenario
    path: str
    #: sha256 of the canonical JSON of the validated scenario (config hash input).
    digest: str


def _format_errors(exc: ValidationError) -> list[tuple[str, str]]:
    out = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"])
        out.append((loc, err["msg"]))
    return out


def _read_yaml(path: Path) -> Any:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ScenarioError(str(path), [("", f"cannot read file ({type(exc).__name__})")]) from None
    if size > MAX_FILE_BYTES:
        raise ScenarioError(str(path), [("", f"file is larger than {MAX_FILE_BYTES} bytes")])
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        raise ScenarioError(str(path), [("", "file is not UTF-8 text")]) from None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        problem = getattr(exc, "problem", None) or "invalid YAML"
        raise ScenarioError(str(path), [(where, f"invalid YAML: {problem}")]) from None


def canonical_digest(data: Any) -> str:
    blob = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def parse_scenario(raw: Any, path: str = "<scenario>") -> LoadedScenario:
    if not isinstance(raw, dict):
        raise ScenarioError(path, [("", "a scenario must be a YAML mapping")])
    try:
        sc = Scenario.model_validate(raw)
    except ValidationError as exc:
        raise ScenarioError(path, _format_errors(exc)) from None
    return LoadedScenario(sc, path, canonical_digest(sc.model_dump(mode="json", by_alias=True)))


def load_scenario(path: Path) -> LoadedScenario:
    return parse_scenario(_read_yaml(path), str(path))


def scenario_files(root: Path) -> list[Path]:
    if root.is_file():
        return [root]
    if not root.is_dir():
        raise ScenarioError(str(root), [("", "no such file or directory")])
    files = sorted(p for p in root.rglob("*") if p.suffix in (".yaml", ".yml") and p.is_file())
    if len(files) > MAX_SCENARIOS:
        raise ScenarioError(str(root), [("", f"more than {MAX_SCENARIOS} scenario files")])
    return files


def load_suite(root: Path) -> list[LoadedScenario]:
    """Every scenario under ``root`` (sorted by id). All problems are reported together."""
    loaded: list[LoadedScenario] = []
    problems: list[ScenarioError] = []
    for path in scenario_files(root):
        try:
            loaded.append(load_scenario(path))
        except ScenarioError as exc:
            problems.append(exc)
    ids: dict[str, str] = {}
    for item in loaded:
        prev = ids.get(item.scenario.id)
        if prev is not None:
            problems.append(
                ScenarioError(item.path, [("id", f"duplicate id {item.scenario.id!r} (also in {prev})")])
            )
        ids[item.scenario.id] = item.path
    if problems:
        raise ScenarioError(
            str(root),
            [(e.path, "; ".join(f"{loc}: {m}" if loc else m for loc, m in e.problems)) for e in problems],
        )
    return sorted(loaded, key=lambda s: s.scenario.id)


def load_policy(path: Path) -> PolicyVariant:
    raw = _read_yaml(path)
    if not isinstance(raw, dict):
        raise ScenarioError(str(path), [("", "a policy variant must be a YAML mapping")])
    try:
        return PolicyVariant.model_validate(raw)
    except ValidationError as exc:
        raise ScenarioError(str(path), _format_errors(exc)) from None


def default_suite_dir() -> Path:
    """``evals/scenarios`` of the source checkout (the current directory first)."""
    here = Path.cwd() / "evals" / "scenarios"
    if here.is_dir():
        return here
    return Path(__file__).resolve().parents[3] / "evals" / "scenarios"
