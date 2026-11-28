"""``keyladder eval`` and ``keyladder bench`` commands (heavy imports happen inside the commands)."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from typing import Annotated, Literal

import typer

eval_app = typer.Typer(
    name="eval",
    help="Synthetic evaluation lab: scripted mock upstreams, isolated throwaway gateways, no real providers.",
    no_args_is_help=True,
    add_completion=False,
)

Format = Literal["json", "md", "html"]


def _err(message: str, code: int = 2) -> typer.Exit:
    typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _suite(path: Path | None) -> tuple[Path, list]:  # type: ignore[type-arg]
    from keyladder.evals.loader import ScenarioError, default_suite_dir, load_suite

    root = path or default_suite_dir()
    try:
        return root, load_suite(root)
    except ScenarioError as exc:
        raise _err(f"invalid scenarios:\n{exc}") from None


def _label(root: Path) -> str:
    try:
        return str(root.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return root.name


@eval_app.command("list")
def list_cmd(
    suite: Annotated[Path | None, typer.Option("--suite", help="scenario file or directory")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="machine-readable output")] = False,
) -> None:
    """List scenarios with id, version, category and title."""
    _, scenarios = _suite(suite)
    rows = [
        {
            "id": s.scenario.id,
            "version": s.scenario.version,
            "category": s.scenario.category,
            "slow": s.scenario.slow,
            "title": s.scenario.title,
        }
        for s in scenarios
    ]
    if as_json:
        typer.echo(json.dumps(rows, indent=2))
        return
    for r in rows:
        slow = " [slow]" if r["slow"] else ""
        typer.echo(f"{r['id']}@{r['version']:<3} {r['category']:<12} {r['title']}{slow}")
    typer.echo(f"{len(rows)} scenarios")


@eval_app.command("validate")
def validate_cmd(path: Annotated[Path, typer.Argument(help="scenario file or directory")]) -> None:
    """Validate scenario files (schema, references, duplicate ids). Exit 2 on any problem."""
    _, scenarios = _suite(path)
    typer.echo(f"ok: {len(scenarios)} scenario(s) valid")


@eval_app.command("run")
def run_cmd(
    suite: Annotated[Path | None, typer.Option("--suite", help="scenario file or directory")] = None,
    scenario: Annotated[
        list[str] | None, typer.Option("--scenario", help="scenario id, id prefix or category (repeatable)")
    ] = None,
    fmt: Annotated[list[str] | None, typer.Option("--format", help="json, md or html (repeatable)")] = None,
    out: Annotated[Path | None, typer.Option("--out", help="write reports into this directory")] = None,
    compare_policy: Annotated[
        Path | None, typer.Option("--compare-policy", help="policy variant YAML to A/B against")
    ] = None,
    include_slow: Annotated[
        bool, typer.Option("--include-slow", help="also run slow (load) scenarios")
    ] = False,
    check_reproducibility: Annotated[
        bool, typer.Option("--check-reproducibility", help="replay the suite and compare verdicts + routes")
    ] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q")] = False,
) -> None:
    """Run scenarios. Exit code 1 if any check fails or a scenario errors (CI gate), 2 on bad input."""
    from keyladder.evals.api import EvalRequest, execute, select
    from keyladder.evals.loader import ScenarioError, load_policy
    from keyladder.evals.report import exit_code, render, report_basename
    from keyladder.evals.results import ScenarioResult

    formats = fmt or (["md"] if out is None else ["json", "md", "html"])
    for f in formats:
        if f not in ("json", "md", "html"):
            raise _err(f"unknown format {f!r} (json, md, html)")
    root, scenarios = _suite(suite)
    chosen = select(scenarios, scenario)
    if not chosen:
        raise _err("no scenario matches --scenario")
    variant = None
    if compare_policy is not None:
        try:
            variant = load_policy(compare_policy)
        except ScenarioError as exc:
            raise _err(str(exc)) from None

    def progress(res: ScenarioResult) -> None:
        if not quiet:
            mark = {"pass": "PASS", "fail": "FAIL", "error": "ERROR", "skipped": "SKIP"}[res.verdict]
            failed = len(res.failed_checks)
            extra = f" ({failed} failed check(s))" if failed else ""
            typer.echo(f"{mark:<5} {res.id}@{res.version}{extra}", err=True)

    req = EvalRequest(
        chosen,
        include_slow=include_slow,
        check_reproducibility=check_reproducibility,
        compare_policy=variant,
        suite_label=_label(root),
        on_result=progress,
    )
    doc = asyncio.run(execute(req))
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
        base = report_basename(doc)
        for f in formats:
            path = out / f"{base}.{f}"
            path.write_text(render(doc, f), encoding="utf-8")
            typer.echo(f"wrote {path}", err=True)
    else:
        for f in formats:
            sys.stdout.write(render(doc, f))
    s = doc["summary"]
    typer.echo(
        f"{s['verdict'].upper()}: {s['scenarios']['pass']} passed, {s['scenarios']['fail']} failed, "
        f"{s['scenarios']['error']} errored, {s['scenarios']['skipped']} skipped",
        err=True,
    )
    raise typer.Exit(exit_code(doc))


def bench_cmd(
    iterations: Annotated[int, typer.Option(help="latency iterations per setup")] = 300,
    out: Annotated[Path | None, typer.Option(help="results directory")] = None,
) -> None:
    """Comparison benchmark (direct vs naive ordered fallback vs Keyladder) on the synthetic stub.
    Needs a source checkout (the ``benchmarks`` package is not part of the wheel)."""
    for root in (Path.cwd(), Path(__file__).resolve().parents[3]):
        if (root / "benchmarks" / "run.py").is_file():
            if str(root) not in sys.path:
                sys.path.insert(0, str(root))
            break
    try:
        bench = importlib.import_module("benchmarks.run")
    except ImportError:
        raise _err("the benchmarks package is not available; run from a source checkout") from None
    argv = ["--iterations", str(iterations)]
    if out is not None:
        argv += ["--out", str(out)]
    raise typer.Exit(int(bench.main(argv)))
