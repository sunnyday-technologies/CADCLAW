"""Opt-in bounded compiler capture feeding source-bound revision reporting.

Use an assembly spec with a new declared STEP output. Existing compiler commands
and defaults are unchanged; output directories and artifacts cannot be reused.
"""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import sys

from .project_cli import _supervise


def _write(path, value):
    with Path(path).open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(value, indent=2, allow_nan=False) + "\n")


def _worker(args):
    from .compiler_snapshot import capture_compiler_build, write_compiler_receipt
    from .build_snapshot import write_build_snapshot
    from .project import write_json_project
    out = Path(args.out)
    receipt = capture_compiler_build(args.spec, lineage_id=args.lineage, revision=args.revision,
                                     connector_metadata_path=args.connector_metadata)
    write_compiler_receipt(out / "receipt.json", receipt)
    if receipt["execution_status"] == "completed" and receipt["snapshot"] is not None:
        write_build_snapshot(out / "build.json", receipt["snapshot"])
        write_json_project(out / "project.json", receipt["snapshot"]["manifest"])
    _write(out / "mapping.json", {"receipt_id": receipt["receipt_id"],
                                  "execution_status": receipt["execution_status"],
                                  "occurrence_map": receipt["occurrence_map"],
                                  "scope": "compiler parent IDs and source-group child IDs; not persistent topology"})
    return 0 if receipt["execution_status"] == "completed" else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--lineage", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--connector-metadata")
    parser.add_argument("--out", required=True, help="new receipt output directory")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    actual = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(actual)
    if args.worker:
        try:
            return _worker(args)
        except Exception as exc:
            _write(Path(args.out) / "WORKER_FAILURE.json", {
                "status": "failed", "error_type": type(exc).__name__,
                "error_code": "compiler_capture_failed", "results_not_accepted": True})
            return 1
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    _write(out / "REQUEST.json", {"schema": "cadclaw.compiler_request.v1", "arguments": actual,
                                 "timeout_seconds": 360, "no_automatic_retry": True})
    with (out / "worker.log").open("xb") as log:
        result = _supervise([sys.executable, "-m", "cadclaw.compiler_cli", *actual, "--worker"], log)
    result.update(scope="bounded compiler capture and numerical geometry coverage; no physical validation",
                  artifacts={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                             for p in out.iterdir() if p.is_file()})
    _write(out / "RESULT.json", result)
    print(json.dumps({"status": result["status"], "output_directory": str(out)}))
    return 0 if result["status"] == "completed" and result["cleanup_complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
