"""One create-only QA entry point for CLI, CI and local agent clients."""

import argparse
import json
import os
from pathlib import Path
import sys
from importlib.metadata import version

from . import __version__
from .project_cli import _supervise
from .qa_plan import Plan, Refusal, parse, read_pin, require, sha

CODES = {"pass": 0, "fail": 1, "inconclusive": 2, "error": 3}


def write(path, value):
    with Path(path).open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, sort_keys=True, indent=2, allow_nan=False)
        stream.write("\n")


def evaluate(path, lint_only, out, expected):
    from . import qa_geometry as geometry
    from .build_snapshot import validate_build_snapshot

    root = path.parent
    out.update(stage="lint", geometry="not_checked", review="not_assessed", requirements={})
    require(path.is_file() and path.stat().st_size < 2**22, "invalid_plan_file")
    data = path.read_bytes()
    out["plan_sha256"] = sha(data)
    require(not expected or out["plan_sha256"] == expected, "plan_digest_mismatch")
    plan = Plan.model_validate(parse(data))
    write("plan.json", plan.model_dump())
    out.update(
        lineage=plan.lineage,
        revision=plan.revision,
        baseline=plan.baseline.revision,
        requirements={k: dict(**c.model_dump(), status="skipped") for k, c in plan.checks.items()},
    )
    package = None
    if plan.review:
        from .qa_review import load_package

        package = load_package(root, plan)
    previous = None
    if plan.baseline.snapshot:
        previous = validate_build_snapshot(parse(read_pin(root, plan.baseline.snapshot)))
        require(
            previous["lineage_id"] == plan.lineage
            and previous["revision"] == plan.baseline.revision
            and previous["execution_status"] == "completed",
            "baseline_mismatch",
        )
        geometry.verify_baseline(plan.baseline, previous)
    resolved = geometry.prepare(root, plan, out, write)
    ids, baseline_ids = set(out["occurrences"]), set(plan.baseline.parts)
    out["identity"] = {"added": sorted(ids - baseline_ids), "removed": sorted(baseline_ids - ids)}
    if lint_only:
        return "pass" if ids == baseline_ids else "fail"
    out["stage"] = "smoke"
    shapes, snapshot = geometry.smoke(plan, resolved, out, write)
    write("build.json", snapshot)
    out["stage"] = "test"
    geometry.test_design(plan, out, shapes, write)
    out["stage"] = "regression"
    failed = geometry.compare(plan, out, previous, snapshot, write)
    statuses = {r["status"] for r in out["requirements"].values() if r["required"]}
    if failed or "fail" in statuses or out["inventory"] == "fail":
        outcome = "fail"
    elif statuses - {"pass"}:
        outcome = "inconclusive"
    else:
        outcome = "pass"
    out["geometry"] = outcome
    out["stage"] = "review"
    out["coverage"] = {
        status: sorted(k for k, r in out["requirements"].items() if r["status"] == status)
        for status in ("pass", "fail", "skipped", "inconclusive", "pending", "unsupported")
    }
    if plan.review:
        from .qa_review import review

        result = review(root, plan, out, package)
        write("review.json", result)
        out["review"] = result["summary"]
        if outcome == "pass" and result["blocking"]:
            outcome = "inconclusive"
    out["stage"] = "complete"
    return outcome


def worker(path, directory, lint_only, expected):
    os.chdir(directory)
    out = {
        "stage": "start",
        "status": "error",
        "geometry": "not_checked",
        "scope": "lint_only" if lint_only else "assembly_qa",
        "limits": ["declared checks only", "no solver or physical validation", "no release decision"],
    }
    try:
        out["versions"] = {
            "cadclaw": __version__,
            "qa_method": "cadclaw.qa.v1",
            "qa_sources": {
                name: sha(Path(__file__).with_name(name).read_bytes())
                for name in ("qa.py", "qa_geometry.py", "qa_plan.py", "qa_review.py")
            },
            "python": sys.version.split()[0],
            **{p: version(p) for p in ("cadquery", "cadquery-ocp", "pydantic", "PyYAML")},
        }
        out["status"] = evaluate(path, lint_only, out, expected)
    except Refusal as exc:
        out["reason"] = str(exc)
    except Exception as exc:
        from pydantic import ValidationError

        out["reason"] = type(exc).__name__
        if isinstance(exc, ValidationError):
            out["invalid_fields"] = [list(e["loc"]) for e in exc.errors()[:16]]
    for row in out.get("requirements", {}).values():
        row["eligible"] = row["kind"] not in ("unsupported", "manual")
        row["exercised"] = "actual" in row
    write("evaluation.json", out)


def summary(result):
    lines = [f"{result['scope']} {result['status']} | geometry {result['geometry']} | {result['stage']}"]
    if "inventory" in result:
        lines.append(
            f"Inventory {result['inventory']} | {result['solids']} solids | baseline {result['baseline']}"
        )
    if result.get("reason"):
        lines.append(result["reason"])
    for key, row in result.get("requirements", {}).items():
        detail = ""
        if "actual" in row:
            detail = f" {row['actual']:.6g} {row['unit']} (target {row['target']:g})"
        lines.append(f"{key} {row['status']}{detail}")
    delta = result.get("regression", result.get("identity", {}))
    for key in ("added", "removed", "moved", "changed", "outside_scope"):
        if delta.get(key):
            lines.append(f"{key} " + ", ".join(delta[key]))
    if isinstance(result.get("review"), dict):
        info = result["review"]
        if info["fixture_only"]:
            lines.append("Fixture only")
        for group in ("cases", "lifecycle", "trl", "mrl"):
            lines.append(
                group.upper() + " | " + ", ".join(f"{k} {v}" for k, v in sorted(info[group].items()))
            )
    lines.append("Declared checks only. No local solve, physical validation or release decision.")
    return "\n".join(lines) + "\n"


def run(plan, out, *, lint_only=False, timeout=360, expected=""):
    """Return the terminal receipt. A partial directory is never an accepted run."""
    require(not any(str(p).startswith(("//", "\\\\")) for p in (plan, out)), "invalid_path")
    path = Path(plan).resolve()
    directory = Path(os.path.abspath(out))
    require(directory.parent.resolve(strict=True) == directory.parent, "untrusted_output_parent")
    require(
        0 < timeout <= 360 and not any(str(p).startswith(("//", "\\\\")) for p in (path, directory)),
        "invalid_request",
    )
    directory.mkdir(exist_ok=False)
    command = [sys.executable, "-m", "cadclaw.qa", str(path), str(directory), str(int(lint_only)), expected]
    with open(os.devnull, "wb") as sink:
        execution = _supervise(command, sink, timeout=timeout)
    result = dict(
        status="error",
        stage="worker",
        scope="lint_only" if lint_only else "assembly_qa",
        geometry="not_checked",
        reason=execution["status"],
    )
    if execution["status"] == "completed" and execution["cleanup_complete"]:
        try:
            result = parse((directory / "evaluation.json").read_bytes())
        except (ValueError, OSError, Refusal):
            result["reason"] = "invalid_worker_receipt"
    result.update(
        schema="cadclaw.qa_result.v1",
        execution=execution,
        timeout_seconds=timeout,
        exit_code=CODES[result["status"]],
    )
    with (directory / "summary.txt").open("x", encoding="utf-8") as stream:
        stream.write(summary(result))
    result["artifacts"] = {
        p.relative_to(directory).as_posix(): sha(p.read_bytes())
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }
    write(directory / "RESULT.json", result)
    return result


def register(commands):
    parser = commands.add_parser("qa", help="Run a pinned assembly QA plan in a fresh directory.")
    parser.add_argument("plan", nargs="?")
    parser.add_argument("--out", help="new directory under an existing parent")
    parser.add_argument("--timeout", type=float, default=360)
    parser.add_argument("--lint-only", action="store_true")
    parser.add_argument("--cycle", action="store_true", help="Check a pinned stationary-object grasp trace")
    parser.add_argument("--schema", choices=["plan", "review", "receipt", "cycle", "trace"])
    parser.add_argument("--expect-sha256", default="", help="externally approved plan digest")
    parser.set_defaults(func=main)


def main(args: argparse.Namespace):
    if args.schema:
        from .qa_review import Package, Receipt

        from .cycle_qa import CyclePlan, Trace
        model = {"plan": Plan, "review": Package, "receipt": Receipt,
                 "cycle": CyclePlan, "trace": Trace}[args.schema]
        print(json.dumps(model.model_json_schema(), indent=2))
        return 0
    if not args.plan or not args.out:
        print("Supply PLAN and --out NEW_DIRECTORY", file=sys.stderr)
        return 3
    try:
        if args.cycle:
            from .cycle_qa import run_cycle

            if args.lint_only or args.timeout != 360:
                print("Cycle replay does not accept assembly options", file=sys.stderr)
                return 3
            result = run_cycle(args.plan, args.out, args.expect_sha256)
            print("Sampled cycle", result["status"], result.get("reason", ""))
            for key, row in result.get("checks", {}).items():
                if row.get("first_issue"):
                    print(key, json.dumps(row["first_issue"], sort_keys=True))
            print("Stationary object. Force, retention and physical release untested.")
            return result["exit_code"]
        result = run(
            args.plan, args.out, lint_only=args.lint_only, timeout=args.timeout, expected=args.expect_sha256
        )
    except (OSError, ValueError, Refusal):
        print("Invalid request or output unavailable. Use a fresh local directory.", file=sys.stderr)
        return 3
    print(summary(result), end="")
    return result["exit_code"]


if __name__ == "__main__":
    worker(Path(sys.argv[1]), Path(sys.argv[2]), bool(int(sys.argv[3])), sys.argv[4])
