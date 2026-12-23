"""Opt-in bounded build snapshots, revision reports and selected OCP review.

Run ``python -m cadclaw.revision_cli --help``. Existing CADCLAW entrypoints
and defaults are unchanged. Output directories must be new for every attempt.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys

from .build_snapshot import capture_build, read_build_snapshot, write_build_snapshot
from .project import ProjectSession
from .project_cli import _supervise, load_project
from .reporters.json_writer import render_json
from .reporters.markdown import render_markdown
from .revision_report import compare_builds, select_revision, summarize_revision


def _write(path, value):
    with Path(path).open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(value, indent=2, allow_nan=False) + "\n")


def _text(path, value):
    with Path(path).open("x", encoding="utf-8") as stream:
        stream.write(value)


def review_instances(snapshot, instance_ids, output, *, view="iso", session=None):
    """Render explicitly selected occurrences from exact snapshot source bytes.

    Hierarchy nodes are not geometry selections. Hydration retains every parent
    transform. Missing historical sources fail; current bytes never substitute.
    A failed attempt may leave diagnostic images; only a completed receipt accepts
    the image. Native work belongs inside the bounded CLI worker.
    """
    from .build_snapshot import validate_build_snapshot
    snapshot = validate_build_snapshot(snapshot)
    if snapshot["execution_status"] != "completed":
        raise ValueError("review requires a completed build snapshot")
    if (not isinstance(instance_ids, (list, tuple)) or not instance_ids
            or any(not isinstance(i, str) for i in instance_ids)
            or len(set(instance_ids)) != len(instance_ids)):
        raise ValueError("review requires unique explicit occurrence IDs")
    if view not in {"iso", "front", "top"}:
        raise ValueError("unsupported review view")
    manifest = snapshot["manifest"]
    geometric = {o["id"] for o in manifest["occurrences"] if o["source_id"] is not None}
    if not set(instance_ids) <= geometric:
        raise ValueError("unknown or hierarchy-only geometry selection")
    destination = Path(output)
    if destination.exists():
        raise FileExistsError("refusing to overwrite review image")
    session = session or ProjectSession()
    session.verify_sources(manifest)
    rows = session.hydrate(manifest)
    selected = [r for r in rows if r["id"] in instance_ids]
    if {r["id"] for r in selected} != set(instance_ids):
        raise ValueError("selected geometry coverage is incomplete")
    from .render import prepare_step_scene
    with prepare_step_scene(manifest["sources"][0]["path"],
            instance_shapes=[(r["id"], r["shape"]) for r in selected],
            use_step_colors=False, tessellation_tol=.5) as scene:
        scene.render_to_png(destination, width=640, height=480, view=view)
    session.verify_sources(manifest)
    return {"schema": "cadclaw.revision_review.v1", "execution_status": "completed",
            "snapshot_id": snapshot["snapshot_id"], "lineage_id": snapshot["lineage_id"],
            "revision": snapshot["revision"], "instance_ids": sorted(instance_ids),
            "evidence": [{"instance_id": r["id"], "source_sha256": r["source_sha256"],
                          "source_revision": r["source_revision"], "group_index": r["group_index"],
                          "placement": r["placement"]} for r in selected],
            "image": destination.name, "sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
            "backend": "OCP", "nvidia_selected": False,
            "source_unchanged": True,
            "coverage": {"selected_occurrences": len(selected), "total_geometric_occurrences": len(geometric),
                         "whole_assembly": len(selected) == len(geometric)},
            "settings": {"width": 640, "height": 480, "view": view, "tolerance_mm": .5,
                         "angular_tolerance": .3, "engineering_material_colors": False},
            "scope": "selected authored geometry display; no physical validation or topology correspondence"}


def _worker(args):
    out = Path(args.out)
    if args.command == "build":
        snapshot = capture_build(load_project(args.project), lineage_id=args.lineage, revision=args.revision)
        write_build_snapshot(out / "build.json", snapshot)
        return 0 if snapshot["execution_status"] == "completed" else 2
    if args.command == "compare":
        report = compare_builds(read_build_snapshot(args.before), read_build_snapshot(args.after))
        selected = select_revision(report, instance_ids=args.instance, event_ids=args.event, limit=args.limit)
        summary = summarize_revision(report)
        _text(out / "report.json", render_json(report))
        _write(out / "summary.json", summary)
        _text(out / "review.json", render_json(selected))
        detail_summary = summarize_revision(selected)
        _text(out / "review.md", "# Revision coverage and selected detail\n\n"
              "Global counts and uncertainty below apply even when details are filtered or omitted.\n\n"
              "```json\n" + json.dumps(detail_summary, indent=2, allow_nan=False) + "\n```\n\n"
              + render_markdown(selected))
        return 0 if summary["comparison_complete"] else 2
    snapshot = read_build_snapshot(args.snapshot)
    receipt = review_instances(snapshot, args.instance, out / "review.png", view=args.view)
    _write(out / "review.json", receipt)
    return 0


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="capture an OCP build from an explicit canonical project")
    build.add_argument("--project", required=True)
    build.add_argument("--lineage", required=True)
    build.add_argument("--revision", required=True)
    compare = commands.add_parser("compare", help="compare frozen builds without reading source geometry")
    compare.add_argument("--before", required=True)
    compare.add_argument("--after", required=True)
    compare.add_argument("--instance", action="append", help="restrict detail to this occurrence ID; repeatable")
    compare.add_argument("--event", action="append", help="restrict detail to this event ID; repeatable")
    compare.add_argument("--limit", type=int, default=50, help="maximum detailed events (global counts remain)")
    review = commands.add_parser("review", help="render selected exact historical source occurrences")
    review.add_argument("--snapshot", required=True)
    review.add_argument("--instance", action="append", required=True)
    review.add_argument("--view", choices=["iso", "front", "top"], default="iso")
    for command in (build, compare, review):
        command.add_argument("--out", required=True, help="new output directory")
        command.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    return parser


def main(argv=None):
    actual = list(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(actual)
    if args.worker:
        try:
            return _worker(args)
        except Exception as exc:
            _write(Path(args.out) / "WORKER_FAILURE.json", {
                "status": "failed", "error_type": type(exc).__name__,
                "error_code": "revision_operation_failed", "results_not_accepted": True})
            return 1
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    _write(out / "REQUEST.json", {"schema": "cadclaw.revision_request.v1", "arguments": actual,
                                "timeout_seconds": 360, "no_automatic_retry": True})
    with (out / "worker.log").open("xb") as log:
        result = _supervise([sys.executable, "-m", "cadclaw.revision_cli", *actual, "--worker"], log)
    result.update(scope="bounded revision reporting; no physical validation",
                  artifacts={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                             for p in out.iterdir() if p.is_file()})
    _write(out / "RESULT.json", result)
    print(json.dumps({"status": result["status"], "output_directory": str(out)}))
    return 0 if result["status"] == "completed" and result["cleanup_complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
