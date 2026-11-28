"""Evaluation reports: one JSON document (machine-readable) rendered to Markdown and self-contained HTML.

Reports are redacted: they contain scenario ids, synthetic fixture text, observations (deployment names,
reason codes, statuses) and timings, never prompts beyond the fixture text and never secrets. A final pass
runs the gateway's own secret scrubber over the serialised report and replaces the home directory.
"""

from __future__ import annotations

import html
import json
import time
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from keyladder.evals.environment import environment
from keyladder.evals.loader import LoadedScenario
from keyladder.evals.metrics import STUB_LABEL, compute_gates
from keyladder.evals.runner import SuiteRun, config_hash
from keyladder.evals.schema import PolicyVariant
from keyladder.security.redaction import redact_secrets

REPORT_VERSION = 1
SYNTHETIC_NOTICE = (
    "Synthetic evaluation: every upstream is the scripted in-process mock provider; no real provider was "
    "called and nothing was billed. Results measure the routing engine (eligibility, fallback, budgets, "
    "leaks, explanations), not the quality of any model."
)


def build_report(
    scenarios: Sequence[LoadedScenario],
    run: SuiteRun,
    *,
    variant: PolicyVariant | None = None,
    reproducibility: dict[str, Any] | None = None,
    comparison: dict[str, Any] | None = None,
    suite_label: str = "evals/scenarios",
) -> dict[str, Any]:
    results = run.results
    verdicts = Counter(r.verdict for r in results)
    checks_total = sum(len(r.checks) for r in results)
    checks_failed = sum(len(r.failed_checks) for r in results)
    by_category: dict[str, dict[str, int]] = {}
    for r in results:
        cat = by_category.setdefault(r.category, {"pass": 0, "fail": 0, "error": 0, "skipped": 0})
        cat[r.verdict] += 1
    failed = verdicts.get("fail", 0) + verdicts.get("error", 0)
    gates = compute_gates(results, reproducibility)
    doc: dict[str, Any] = {
        "report_version": REPORT_VERSION,
        "kind": "keyladder-eval-report",
        "synthetic": True,
        "notice": SYNTHETIC_NOTICE,
        "timing_label": STUB_LABEL,
        "generated_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "environment": environment(),
        "suite": {
            "label": suite_label,
            "config_hash": config_hash(scenarios, variant),
            "scenario_count": len(results),
            "scenario_versions": {r.id: r.version for r in results},
            "variant": variant.model_dump(mode="json") if variant is not None else None,
            "duration_ms": round(run.duration_ms, 1),
        },
        "summary": {
            "verdict": "pass" if failed == 0 else "fail",
            "scenarios": {k: verdicts.get(k, 0) for k in ("pass", "fail", "error", "skipped")},
            "checks": {"total": checks_total, "failed": checks_failed},
            "by_category": dict(sorted(by_category.items())),
        },
        "gates": gates,
        "reproducibility": reproducibility or {"measured": False},
        "scenarios": [r.as_dict() for r in results],
    }
    if comparison is not None:
        doc["comparison"] = comparison
    return redact_document(doc)


def _scrub(value: Any, home: str) -> Any:
    if isinstance(value, str):
        text = redact_secrets(value)
        return text.replace(home, "~") if len(home) > 1 else text
    if isinstance(value, dict):
        return {str(k): _scrub(v, home) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_scrub(v, home) for v in value]
    return value


def redact_document(doc: dict[str, Any]) -> dict[str, Any]:
    """Scrub every string value with the gateway's secret scrubber and hide the home directory."""
    out: dict[str, Any] = _scrub(json.loads(json.dumps(doc, default=str)), str(Path.home()))
    return out


def exit_code(doc: dict[str, Any]) -> int:
    return 0 if doc.get("summary", {}).get("verdict") == "pass" else 1


# --------------------------------------------------------------------------- Markdown


def _md(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _short(value: Any, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str, sort_keys=True)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _gate_value(g: dict[str, Any]) -> str:
    if g["status"] == "not_measured":
        return "not measured"
    if g["key"] == "added_overhead_p50_p95":
        v = g["value"]
        return f"p50 {v['p50_ms']} ms, p95 {v['p95_ms']} ms, max {v['max_ms']} ms (n={v['count']})"
    if g.get("unit") == "%":
        return f"{g['value']}% ({g['passed']}/{g['total']})"
    return f"{g['value']} {g.get('unit', '')} (of {g.get('total', 0)} checks)"


def render_markdown(doc: dict[str, Any]) -> str:
    env = doc["environment"]
    s = doc["summary"]
    lines = [
        "# Keyladder evaluation report",
        "",
        f"> **{doc['notice']}**",
        "",
        f"* Verdict: **{s['verdict'].upper()}**: {s['scenarios']['pass']} passed, "
        f"{s['scenarios']['fail']} failed, "
        f"{s['scenarios']['error']} errored, {s['scenarios']['skipped']} skipped; "
        f"{s['checks']['total'] - s['checks']['failed']}/{s['checks']['total']} checks passed",
        f"* Generated: {doc['generated_at']}; suite `{doc['suite']['label']}`, config hash "
        f"`{doc['suite']['config_hash']}`, {doc['suite']['scenario_count']} scenarios, "
        f"{doc['suite']['duration_ms'] / 1000:.1f} s",
        f"* Keyladder {env['keyladder_version']} (git {env['git_sha'] or 'unknown'}"
        f"{', uncommitted changes' if env.get('git_dirty') else ''}); Python {env['python']} on "
        f"{env['os_family']} {env['machine']}, {env['cpu_count']} CPUs, SQLite {env['sqlite']}",
    ]
    if doc["suite"].get("variant"):
        lines.append(f"* Policy variant: `{doc['suite']['variant']['name']}`")
    lines += ["", "## Release gates", "", "| Gate | Status | Value | Target |", "|---|---|---|---|"]
    for g in doc["gates"]:
        value = _gate_value(g) if g["status"] != "not_measured" else f"not measured: {g.get('reason', '')}"
        lines.append(f"| {_md(g['key'])} | {g['status']} | {_md(value)} | {_md(g['target'])} |")
    lines += [
        "",
        "Timings: " + doc["timing_label"] + ". They are recorded separately and never affect verdicts.",
        "",
    ]
    lines += ["## By category", "", "| Category | pass | fail | error | skipped |", "|---|---|---|---|---|"]
    for cat, c in s["by_category"].items():
        lines.append(f"| {cat} | {c['pass']} | {c['fail']} | {c['error']} | {c['skipped']} |")
    lines += [
        "",
        "## Scenarios",
        "",
        "| Scenario | v | Category | Verdict | Checks | Route fingerprint |",
        "|---|---|---|---|---|---|",
    ]
    for r in doc["scenarios"]:
        lines.append(
            f"| `{r['id']}` | {r['version']} | {r['category']} | {r['verdict']} | "
            f"{r['checks_total'] - r['checks_failed']}/{r['checks_total']} | "
            f"`{r['route_fingerprint'] or '-'}` |"
        )
    bad = [r for r in doc["scenarios"] if r["verdict"] in ("fail", "error")]
    if bad:
        lines += ["", "## Failures", ""]
        for r in bad:
            lines.append(f"### `{r['id']}` ({r['verdict']})")
            lines.append("")
            if r.get("error"):
                lines.append(f"Error: `{_md(r['error'])}`")
                lines.append("")
            lines += ["| Check | Gate | Expected | Actual | Reason |", "|---|---|---|---|---|"]
            for c in r["checks"]:
                if not c["passed"]:
                    lines.append(
                        f"| `{c['id']}` | {c['gate'] or '-'} | {_md(_short(c['expected']))} | "
                        f"{_md(_short(c['actual']))} | {_md(c['reason'])} |"
                    )
            lines.append("")
    rep = doc.get("reproducibility") or {}
    if rep.get("measured"):
        lines += [
            "",
            "## Reproducibility",
            "",
            f"Replayed {rep['compared']} scenarios: {rep['identical']} identical verdict + "
            "route fingerprint; "
            f"{len(rep['mismatches'])} mismatches.",
        ]
    if doc.get("comparison"):
        lines += ["", *render_comparison_markdown(doc["comparison"])]
    lines.append("")
    return "\n".join(lines)


def render_comparison_markdown(cmp: dict[str, Any]) -> list[str]:
    a, b = cmp["a"]["label"], cmp["b"]["label"]
    lines = [
        f"## Policy comparison: `{a}` vs `{b}`",
        "",
        "Same scenarios, same scripted upstream; only the routing policy differs. Expectations encode the "
        "safety invariants, so a failed check under a variant is a mistake that variant made.",
        "",
        f"| Metric | {a} | {b} |",
        "|---|---|---|",
    ]
    for row in cmp["metrics"]:
        lines.append(f"| {_md(row['label'])} | {_md(row['a'])} | {_md(row['b'])} |")
    lines += ["", f"**Verdict:** {cmp['verdict']}", ""]
    changed = [s for s in cmp["scenarios"] if s["a"]["verdict"] != s["b"]["verdict"] or s["changed_checks"]]
    if changed:
        lines += ["| Scenario | A | B | Checks that differ |", "|---|---|---|---|"]
        for s in changed:
            lines.append(
                f"| `{s['id']}` | {s['a']['verdict']} | {s['b']['verdict']} | "
                f"{_md(', '.join(s['changed_checks'][:6]))} |"
            )
    return lines


# --------------------------------------------------------------------------- HTML

_CSS = """
:root{--bg:#fbfbfa;--fg:#1d1f21;--muted:#5f6368;--line:#dadce0;--card:#ffffff;--ok:#137333;--bad:#b3261e;
--warn:#8a5a00;--chip:#eef1f4}
@media (prefers-color-scheme: dark){:root{--bg:#16181b;--fg:#e8eaed;--muted:#9aa0a6;--line:#3c4043;
--card:#1f2226;--ok:#81c995;--bad:#f28b82;--warn:#fdd663;--chip:#2a2e33}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 64px}h1{font-size:24px;margin:0 0 8px}
h2{font-size:18px;margin:32px 0 8px}.notice{border-left:4px solid var(--warn);background:var(--card);
padding:10px 14px;margin:12px 0}.meta{color:var(--muted)}table{width:100%;border-collapse:collapse;
background:var(--card);margin:8px 0}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);
vertical-align:top}th{font-weight:600}.scroll{overflow-x:auto}code{font:12px ui-monospace,monospace;
background:var(--chip);padding:1px 4px;border-radius:4px;word-break:break-all}
.pass,.recorded{color:var(--ok);font-weight:600}.fail,.error{color:var(--bad);font-weight:600}
.not_measured,.skipped{color:var(--muted)}details{background:var(--card);border:1px solid var(--line);
border-radius:6px;margin:6px 0;padding:6px 10px}summary{cursor:pointer}
"""


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def render_html(doc: dict[str, Any]) -> str:
    env = doc["environment"]
    s = doc["summary"]
    parts = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width, initial-scale=1'>",
        "<title>Keyladder evaluation report</title><style>" + _CSS + "</style></head><body><main>",
        "<h1>Keyladder evaluation report</h1>",
        f"<p class='notice'><strong>{_e(doc['notice'])}</strong></p>",
        f"<p>Verdict: <span class='{_e(s['verdict'])}'>{_e(s['verdict'].upper())}</span>: "
        f"{s['scenarios']['pass']} passed, {s['scenarios']['fail']} failed, "
        f"{s['scenarios']['error']} errored, "
        f"{s['scenarios']['skipped']} skipped; {s['checks']['total'] - s['checks']['failed']}/"
        f"{s['checks']['total']} checks passed.</p>",
        f"<p class='meta'>Generated {_e(doc['generated_at'])} · suite "
        f"<code>{_e(doc['suite']['label'])}</code> · config hash "
        f"<code>{_e(doc['suite']['config_hash'])}</code> · Keyladder {_e(env['keyladder_version'])} "
        f"(git {_e(env['git_sha'] or 'unknown')}) · Python {_e(env['python'])} · {_e(env['os_family'])} "
        f"{_e(env['machine'])} · {_e(env['cpu_count'])} CPUs</p>",
        "<h2>Release gates</h2><div class='scroll'><table><tr><th>Gate</th><th>Status</th><th>Value</th>"
        "<th>Target</th></tr>",
    ]
    for g in doc["gates"]:
        value = _gate_value(g) if g["status"] != "not_measured" else f"not measured: {g.get('reason', '')}"
        parts.append(
            f"<tr><td>{_e(g['key'])}<br><span class='meta'>{_e(g['definition'])}</span></td>"
            f"<td class='{_e(g['status'])}'>{_e(g['status'])}</td><td>{_e(value)}</td>"
            f"<td>{_e(g['target'])}</td></tr>"
        )
    parts.append(
        f"</table></div><p class='meta'>Timings: {_e(doc['timing_label'])}; never part of a verdict.</p>"
    )
    if doc.get("comparison"):
        cmp = doc["comparison"]
        parts.append(
            f"<h2>Policy comparison: <code>{_e(cmp['a']['label'])}</code> vs "
            f"<code>{_e(cmp['b']['label'])}</code></h2>"
            "<div class='scroll'><table><tr><th>Metric</th><th>A</th><th>B</th></tr>"
        )
        for row in cmp["metrics"]:
            parts.append(
                f"<tr><td>{_e(row['label'])}</td><td>{_e(row['a'])}</td><td>{_e(row['b'])}</td></tr>"
            )
        parts.append(f"</table></div><p><strong>Verdict:</strong> {_e(cmp['verdict'])}</p>")
    parts.append(
        "<h2>Scenarios</h2><div class='scroll'><table><tr><th>Scenario</th><th>v</th><th>Category</th>"
        "<th>Verdict</th><th>Checks</th><th>Fingerprint</th></tr>"
    )
    for r in doc["scenarios"]:
        parts.append(
            f"<tr><td><code>{_e(r['id'])}</code><br><span class='meta'>{_e(r['title'])}</span></td>"
            f"<td>{_e(r['version'])}</td><td>{_e(r['category'])}</td><td class='{_e(r['verdict'])}'>"
            f"{_e(r['verdict'])}</td><td>{r['checks_total'] - r['checks_failed']}/{r['checks_total']}</td>"
            f"<td><code>{_e(r['route_fingerprint'] or '-')}</code></td></tr>"
        )
    parts.append("</table></div><h2>Checks</h2>")
    for r in doc["scenarios"]:
        if not r["checks"] and not r.get("error"):
            continue
        is_open = " open" if r["verdict"] in ("fail", "error") else ""
        parts.append(
            f"<details{is_open}><summary><code>{_e(r['id'])}</code> — "
            f"<span class='{_e(r['verdict'])}'>{_e(r['verdict'])}</span></summary>"
        )
        if r.get("error"):
            parts.append(f"<p class='fail'>{_e(r['error'])}</p>")
        parts.append(
            "<div class='scroll'><table><tr><th>Check</th><th>Gate</th><th>Result</th><th>Expected</th>"
            "<th>Actual</th><th>Reason</th></tr>"
        )
        for c in r["checks"]:
            cls = "pass" if c["passed"] else "fail"
            parts.append(
                f"<tr><td><code>{_e(c['id'])}</code></td><td>{_e(c['gate'] or '-')}</td>"
                f"<td class='{cls}'>{cls}</td><td>{_e(_short(c['expected']))}</td>"
                f"<td>{_e(_short(c['actual']))}</td><td>{_e(c['reason'])}</td></tr>"
            )
        parts.append("</table></div></details>")
    parts.append("</main></body></html>\n")
    return "".join(parts)


def render(doc: dict[str, Any], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(doc, indent=2, sort_keys=False) + "\n"
    if fmt == "md":
        return render_markdown(doc)
    if fmt == "html":
        return render_html(doc)
    raise ValueError(f"unknown report format {fmt!r}")


def report_basename(doc: dict[str, Any]) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    sha = doc["environment"].get("git_sha") or "local"
    return f"eval-{stamp}-{sha[:8]}"
