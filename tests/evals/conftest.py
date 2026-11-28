"""Helpers for evaluation-lab tests: tiny in-memory scenarios (the real suite lives in evals/scenarios)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

from keyladder.evals.loader import LoadedScenario, parse_scenario

REPO = Path(__file__).resolve().parents[2]
SUITE = REPO / "evals" / "scenarios"

BASE: dict[str, Any] = {
    "id": "test.ladder",
    "version": 1,
    "category": "reliability",
    "title": "Two-step ladder with a 429 on the first step",
    "gateway": {
        "models": [
            {"provider": "gemini", "model_id": "mock-text"},
            {"provider": "groq", "model_id": "mock-text"},
        ],
        "credentials": [
            {"provider": "gemini", "name": "G1", "priority": 1, "models": ["mock-text"], "billing": "free"},
            {"provider": "groq", "name": "Q1", "priority": 2, "models": ["mock-text"], "billing": "free"},
        ],
    },
    "upstream": {"G1/mock-text": {"steps": ["mock-429"]}},
    "requests": [
        {
            "id": "r1",
            "body": {"model": "auto", "messages": [{"role": "user", "content": "hello"}]},
            "expect": {
                "status": 200,
                "served_by": "Q1/mock-text",
                "route": ["G1/mock-text", "Q1/mock-text"],
                "attempt_outcomes": ["rate_limited", "success"],
            },
        }
    ],
    "expect": {"ledger": {"states": {"settled": 2}}},
}


def scenario(**changes: Any) -> dict[str, Any]:
    data = copy.deepcopy(BASE)
    data.update(changes)
    return data


def loaded(data: dict[str, Any] | None = None) -> LoadedScenario:
    return parse_scenario(data or scenario(), "<test>")


def write(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path
