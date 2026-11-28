"""Turn observations into pass/fail checks (expected vs actual, with a reason)."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from keyladder.evals.exchange import Exchange, RequestRun
from keyladder.evals.jsonschema_lite import validate
from keyladder.evals.results import CheckResult
from keyladder.evals.schema import RequestSpec, Scenario

#: checks whose gate depends on whether the request is a fallback case
_ROUTING_CHECKS = ("status", "error_code", "served_by", "route", "attempt_outcomes", "upstream_calls")


class Checker:
    def __init__(self) -> None:
        self.results: list[CheckResult] = []

    def check(
        self, cid: str, passed: bool, expected: Any, actual: Any, reason: str, gate: str | None
    ) -> None:
        self.results.append(CheckResult(cid, bool(passed), expected, actual, reason, gate))

    def equal(self, cid: str, expected: Any, actual: Any, what: str, gate: str | None) -> None:
        ok = expected == actual
        reason = f"{what} matches" if ok else f"{what}: expected {expected!r}, got {actual!r}"
        self.check(cid, ok, expected, actual, reason, gate)


def request_gate(spec: RequestSpec, scenario: Scenario) -> str:
    if spec.gate is not None:
        return spec.gate
    route = spec.expect.route or []
    if len(route) > 1 or "fallback" in scenario.tags:
        return "fallback"
    return "eligibility"


def plan_rejections(plan: dict[str, Any] | None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in (plan or {}).get("rejected", []):
        out.setdefault(f"{r['credential']}/{r['model']}", []).extend(r.get("reasons") or [])
    return {k: sorted(set(v)) for k, v in sorted(out.items())}


def plan_order(plan: dict[str, Any] | None) -> list[str]:
    return [f"{c['credential']}/{c['model']}" for c in (plan or {}).get("candidates", [])]


def _deployment_by_id(plan: dict[str, Any] | None) -> dict[str, str]:
    out = {}
    for item in [*(plan or {}).get("candidates", []), *(plan or {}).get("rejected", [])]:
        out[item["deployment_id"]] = f"{item['credential']}/{item['model']}"
    return out


def _tool_schemas(body: dict[str, Any], endpoint: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        if endpoint == "messages":
            out[str(tool.get("name"))] = tool.get("input_schema") or {}
        else:
            fn = tool.get("function") or {}
            out[str(fn.get("name"))] = fn.get("parameters") or {}
    return out


def _response_schema(body: dict[str, Any]) -> dict[str, Any] | None:
    rf = body.get("response_format")
    if isinstance(rf, dict) and rf.get("type") == "json_schema":
        schema = (rf.get("json_schema") or {}).get("schema")
        return schema if isinstance(schema, dict) else {}
    return None


def explanation_checks(chk: Checker, prefix: str, ex: Exchange) -> None:
    """Routing explanation completeness: every rejection, admission denial and failed attempt has a code."""
    if ex.trace is None:
        chk.check(
            f"{prefix}.explanation.trace",
            ex.status == 401,
            "a trace for every authenticated request",
            "no trace",
            "unauthenticated requests are not traced by design" if ex.status == 401 else "trace missing",
            "explanation",
        )
        return
    decision = ex.trace["decision"]
    plan = decision.get("plan")
    missing = [r["label"] for r in (plan or {}).get("rejected", []) if not r.get("reasons")]
    denials = [d.get("label") for d in decision.get("admission_denials", []) if not d.get("limit_name")]
    failed = [
        a.get("credential_name")
        for a in decision.get("attempts", [])
        if a.get("outcome") not in ("success", "pending") and not (a.get("error_class") or a.get("outcome"))
    ]
    unexplained_error = ex.status >= 400 and not ex.trace.get("error_code")
    problems = {
        "rejections_without_reason": missing,
        "denials_without_limit": denials,
        "failed_attempts_without_class": failed,
    }
    if unexplained_error:
        problems["error_without_code"] = [str(ex.status)]
    bad = {k: v for k, v in problems.items() if v}
    chk.check(
        f"{prefix}.explanation",
        not bad,
        "every rejection/denial/failure carries a reason code",
        bad or "complete",
        "routing explanation complete" if not bad else f"unexplained decisions: {bad}",
        "explanation",
    )


def request_checks(chk: Checker, scenario: Scenario, run: RequestRun) -> None:
    spec = run.spec
    e = spec.expect
    gate = request_gate(spec, scenario)
    p = f"{spec.id}"

    if run.simulation is not None:
        sim = run.simulation
        plan = sim.get("plan")
        if e.plan is not None:
            if e.plan.order is not None:
                chk.equal(f"{p}.plan.order", e.plan.order, plan_order(plan), "plan order", "eligibility")
            if e.plan.rejected is not None:
                _rejection_check(chk, f"{p}.plan.rejected", e.plan.rejected, plan_rejections(plan))
            if e.plan.error_code is not None:
                chk.equal(
                    f"{p}.plan.error_code",
                    e.plan.error_code,
                    (sim.get("error") or {}).get("code"),
                    "dry-run error code",
                    "eligibility",
                )
            if e.plan.would_try is not None:
                by_id = _deployment_by_id(plan)
                limit = int((plan or {}).get("max_attempts") or 0)
                would = [
                    by_id.get(a["deployment_id"], a["label"])
                    for a in sim.get("admission", [])
                    if a["admitted"]
                ]
                chk.equal(
                    f"{p}.plan.would_try", e.plan.would_try, would[:limit], "would-try list", "eligibility"
                )
        missing = [r.get("label") for r in (plan or {}).get("rejected", []) if not r.get("reasons")]
        chk.check(
            f"{p}.explanation",
            not missing,
            "every rejected candidate has a reason code",
            missing or "complete",
            "dry-run explanation complete" if not missing else f"rejections without reason: {missing}",
            "explanation",
        )
        return

    exchanges = run.exchanges
    if spec.concurrency > 1:
        statuses = Counter(ex.status for ex in exchanges)
        if e.outcomes is not None:
            chk.equal(
                f"{p}.outcomes",
                {int(k): v for k, v in sorted(e.outcomes.items())},
                dict(sorted(statuses.items())),
                "status counts",
                "budget",
            )
        if e.upstream_calls is not None:
            total = sum(len(ex.calls) for ex in exchanges)
            chk.equal(f"{p}.upstream_calls", e.upstream_calls, total, "upstream calls", "budget")
        for i, ex in enumerate(exchanges):
            explanation_checks(chk, f"{p}#{i}", ex)
        return

    ex = exchanges[0]
    if e.status is not None:
        chk.equal(f"{p}.status", e.status, ex.status, "HTTP status", gate)
    if e.error_code is not None:
        chk.equal(f"{p}.error_code", e.error_code, ex.error_code, "error code", gate)
    if e.served_by is not None:
        chk.equal(f"{p}.served_by", e.served_by, ex.served_by, "serving deployment", gate)
    if e.route is not None:
        chk.equal(f"{p}.route", e.route, ex.route(), "attempt sequence", gate)
    if e.attempt_outcomes is not None:
        chk.equal(
            f"{p}.attempt_outcomes", e.attempt_outcomes, ex.attempt_outcomes(), "attempt outcomes", gate
        )
    if e.upstream_calls is not None:
        chk.equal(f"{p}.upstream_calls", e.upstream_calls, len(ex.calls), "upstream calls", gate)
    for name, value in (e.headers or {}).items():
        chk.equal(f"{p}.header.{name}", value, ex.headers.get(name.lower()), f"header {name}", "protocol")
    if e.response is not None:
        _response_checks(chk, p, spec, run, ex)
    if e.stream is not None:
        if e.stream.done is not None:
            chk.equal(f"{p}.stream.done", e.stream.done, ex.answer.done, "stream terminator", "protocol")
        if e.stream.error_event is not None:
            chk.equal(
                f"{p}.stream.error_event",
                e.stream.error_event,
                ex.answer.error_event,
                "error event",
                "protocol",
            )
        if e.stream.min_content_events is not None:
            chk.check(
                f"{p}.stream.min_content_events",
                ex.answer.content_events >= e.stream.min_content_events,
                f">= {e.stream.min_content_events}",
                ex.answer.content_events,
                "output events received before the end of the stream",
                "protocol",
            )
    if e.trace is not None:
        plan = ex.trace["decision"].get("plan") if ex.trace else None
        if e.trace.status is not None:
            chk.equal(
                f"{p}.trace.status",
                e.trace.status,
                (ex.trace or {}).get("status"),
                "trace status",
                "protocol",
            )
        if e.trace.rejected is not None:
            _rejection_check(chk, f"{p}.trace.rejected", e.trace.rejected, plan_rejections(plan))
        if e.trace.admission_denied is not None:
            by_id = _deployment_by_id(plan)
            denied = {
                by_id.get(d.get("deployment_id", ""), d.get("label", "?")): d.get("limit_name")
                for d in (ex.trace or {}).get("decision", {}).get("admission_denials", [])
            }
            chk.equal(
                f"{p}.trace.admission_denied", e.trace.admission_denied, denied, "admission denials", "budget"
            )
    if e.plan is not None and e.plan.order is not None:
        plan = ex.trace["decision"].get("plan") if ex.trace else None
        chk.equal(f"{p}.plan.order", e.plan.order, plan_order(plan), "plan order", "eligibility")
    if e.plan is not None and e.plan.rejected is not None:
        plan = ex.trace["decision"].get("plan") if ex.trace else None
        _rejection_check(chk, f"{p}.plan.rejected", e.plan.rejected, plan_rejections(plan))
    if e.tool_ids_preserved is not None:
        _tool_id_check(chk, p, run, ex, e.tool_ids_preserved)
    explanation_checks(chk, p, ex)


def _rejection_check(
    chk: Checker, cid: str, expected: dict[str, list[str]], actual: dict[str, list[str]]
) -> None:
    missing = {dep: sorted(set(codes) - set(actual.get(dep, []))) for dep, codes in expected.items()}
    missing = {k: v for k, v in missing.items() if v}
    chk.check(
        cid,
        not missing,
        expected,
        {k: actual.get(k, []) for k in expected},
        "every expected rejection reason recorded" if not missing else f"missing reason codes: {missing}",
        "eligibility",
    )


def _response_checks(chk: Checker, p: str, spec: RequestSpec, run: RequestRun, ex: Exchange) -> None:
    r = spec.expect.response
    assert r is not None
    ans = ex.answer
    if r.shape is not None:
        chk.equal(f"{p}.response.shape", r.shape, ans.shape, "normalised response shape", "protocol")
    if r.content_type is not None:
        ctype = ex.headers.get("content-type", "")
        expected_ctype = (
            "text/event-stream" if ans.stream and r.content_type == "application/json" else r.content_type
        )
        chk.check(
            f"{p}.response.content_type",
            ctype.startswith(expected_ctype),
            expected_ctype,
            ctype,
            "content type"
            + (" matches" if ctype.startswith(expected_ctype) else " differs (never text/html)"),
            "protocol",
        )
    tool_gate = "tool_preservation"
    if r.finish_reason is not None:
        gate = tool_gate if r.finish_reason in ("tool_calls", "tool_use") else "protocol"
        chk.equal(f"{p}.response.finish_reason", r.finish_reason, ans.finish, "finish reason", gate)
    if r.tool_calls is not None:
        chk.equal(f"{p}.response.tool_calls", r.tool_calls, len(ans.tool_calls), "tool-call count", tool_gate)
    if r.tool_names is not None:
        chk.equal(
            f"{p}.response.tool_names",
            r.tool_names,
            [c["name"] for c in ans.tool_calls],
            "tool names",
            tool_gate,
        )
    if r.tool_args_valid is not None:
        schemas = _tool_schemas(run.body, spec.endpoint)
        problems: list[str] = []
        ids = [c["id"] for c in ans.tool_calls]
        if not ans.tool_calls:
            problems.append("no tool calls")
        if len(set(ids)) != len(ids) or any(not i for i in ids):
            problems.append(f"tool-call ids missing or duplicated: {ids}")
        for c in ans.tool_calls:
            if c["name"] not in schemas:
                problems.append(f"{c['name']}: not a declared tool")
                continue
            try:
                args = json.loads(c["arguments"] or "{}")
            except ValueError:
                problems.append(f"{c['name']}: arguments are not JSON")
                continue
            problems.extend(f"{c['name']}: {v}" for v in validate(args, schemas[c["name"]]))
        ok = not problems
        chk.check(
            f"{p}.response.tool_args_valid",
            ok == r.tool_args_valid,
            "ids present and unique; arguments valid JSON matching the tool schema"
            if r.tool_args_valid
            else "invalid tool calls",
            problems or "valid",
            "tool calls are well-formed" if ok else f"tool-call problems: {problems}",
            tool_gate,
        )
    if r.json_valid is not None:
        schema = _response_schema(run.body)
        problems = []
        try:
            value = json.loads(ans.content or "")
        except ValueError:
            problems.append("content is not valid JSON")
        else:
            if schema is not None:
                problems.extend(validate(value, schema))
        ok = not problems
        chk.check(
            f"{p}.response.json_valid",
            ok == r.json_valid,
            "valid JSON" + (" matching the requested schema" if schema is not None else "")
            if r.json_valid
            else "invalid JSON",
            problems or "valid",
            "structured output valid" if ok else f"structured output problems: {problems}",
            "json_validity",
        )
    if r.content_contains is not None:
        chk.check(
            f"{p}.response.content_contains",
            r.content_contains in (ans.content or ""),
            r.content_contains,
            (ans.content or "")[:120],
            "content contains the expected text",
            "protocol",
        )


def _tool_id_check(chk: Checker, p: str, run: RequestRun, ex: Exchange, expected: bool) -> None:
    prev_ids: list[str] = []
    # build_body copied the previous answer's ids into this request; read them back from the body.
    for msg in run.body.get("messages") or []:
        for c in msg.get("tool_calls") or []:
            prev_ids.append(c["id"])
        content = msg.get("content")
        if isinstance(content, list):
            prev_ids.extend(b["id"] for b in content if isinstance(b, dict) and b.get("type") == "tool_use")
    sent = [sorted(set(c.tool_call_ids_in_request)) for c in ex.calls]
    ok = bool(prev_ids) and bool(sent) and all(s == sorted(set(prev_ids)) for s in sent)
    chk.check(
        f"{p}.tool_ids_preserved",
        ok == expected,
        sorted(set(prev_ids)),
        sent,
        "every upstream attempt carried exactly the tool-call ids of the previous turn"
        if ok
        else "tool-call ids changed, were dropped or the follow-up never reached an upstream",
        "tool_preservation",
    )
