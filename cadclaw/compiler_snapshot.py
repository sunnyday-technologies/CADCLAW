"""Actual compiler builds bound to canonical OCP build snapshots.

This opt-in wrapper requires exclusive, serialized ownership of output paths.
The legacy STEP exporter is not an atomic no-overwrite writer. Receipt digests
provide content integrity, not authenticity or physical validation.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import re

from . import assembly_compiler as compiler
from .build_snapshot import capture_build, validate_build_snapshot
from .characterization import _json_copy
from . import compiler_adapter as adapter
from .compiler_adapter import compiler_project, qualify_source_groups
from .project import ProjectSession, canonical_json, content_hash

SCHEMA = "compiler_build_receipt.v1"
MAX_RECEIPT_BYTES = 32 * 1024 * 1024
_FIELDS = {"schema", "lineage_id", "revision", "execution_status", "error_code", "build_report",
           "snapshot", "context", "source_sha256", "artifact", "occurrence_map", "qualification",
           "limitations", "receipt_id"}
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}\Z")
LIMITATIONS = [
    "Exclusive serialized ownership of declared STEP and sidecar paths is required; legacy export has no atomic no-overwrite guarantee.",
    "Source-group qualification establishes bounded numerical coverage, not topology identity or a geometric union.",
    "No interference, clearance, material, strength, whole-machine or physical validation is inferred.",
    "The native build has no isolated-worker deadline or memory bound in this wrapper.",
    "Receipt digests establish content integrity, not authenticity; capture accepts no historical build report.",
]


class _Stop(Exception):
    def __init__(self, code, status="failed"):
        self.code, self.status = code, status


def _require(condition):
    if not condition:
        raise ValueError("invalid_compiler_receipt_evidence")


def _labels(lineage_id, revision):
    _require(type(lineage_id) is str and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", lineage_id))
    _require(type(revision) is str and bool(revision.strip()) and len(revision) <= 256)


def _path(value):
    _require(type(value) is str and bool(value) and "\x00" not in value and "://" not in value
             and not value.startswith(("\\\\", "//")))
    path = Path(value)
    _require(path.is_absolute() and ".." not in path.parts)
    return str(path)


def _absolute(value):
    _require(type(value) in (str, type(Path())) or isinstance(value, Path))
    raw = str(value)
    _require("://" not in raw and not raw.startswith(("\\\\", "//")) and "\x00" not in raw)
    return _path(str(Path(raw).resolve()))


def _hashes(value):
    _require(type(value) is dict)
    for path, digest in value.items():
        _require(_path(path) == path and type(digest) is str and _SHA.fullmatch(digest))


def _instances(value, *, normalize=False):
    _require(type(value) is list and 1 <= len(value) <= 2048)
    rows = _json_copy(value)
    ids = set()
    for row in rows:
        _require(type(row) is dict and type(row.get("id")) is str and row["id"] not in ids)
        ids.add(row["id"])
        row["resolved_path"] = _absolute(row["resolved_path"]) if normalize else _path(row["resolved_path"])
    return rows


def _read_json(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            _require(key not in result)
            result[key] = value
        return result
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_RECEIPT_BYTES + 1)
    _require(len(raw) <= MAX_RECEIPT_BYTES)
    return _json_copy(json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError())))


def _sidecar_evidence(receipt):
    context, artifact = receipt["context"], receipt["artifact"]
    sidecar = context["step_provenance"]
    _require(type(sidecar) is dict and set(sidecar) == {
        "schema", "step_sha256", "geometry_sha256", "source_sha256", "occurrence_ids", "scope"})
    _require(sidecar["schema"] == "cadclaw-step-occurrences.v0.1" and sidecar["scope"] == "full")
    _require(sidecar["step_sha256"] == artifact["step"]["sha256"])
    _require(sidecar["geometry_sha256"] == context["geometry_sha256"])
    _require(sidecar["source_sha256"] == receipt["source_sha256"])
    _require(sidecar["occurrence_ids"] == [row["id"] for row in context["resolved_instances"]])


def _qualified(value, hashes):
    _require(type(value) is dict and value.get("schema") == "cadclaw.compiler_source_groups.v1")
    _require(value.get("execution_status") == "completed" and value.get("error_code") is None)
    _require(value.get("method") == "ocp_per_solid_numeric_bijection_flat_vs_all_project_groups")
    _require(value.get("tolerances") == adapter.TOLERANCES)
    _require(value.get("limits") == {"solids_per_source": adapter.MAX_SOLIDS_PER_SOURCE,
             "groups_per_source": adapter.MAX_GROUPS_PER_SOURCE, "topology_nodes": adapter.MAX_TREE_NODES,
             "topology_depth": adapter.MAX_TREE_DEPTH})
    counts, sources = value["group_counts"], value["sources"]
    _require(type(counts) is dict and set(counts) == set(hashes) and type(sources) is list)
    _require(len(sources) == len(hashes))
    seen = set()
    for row in sources:
        path = row["resolved_path"]
        _require(path in hashes and path not in seen)
        seen.add(path)
        count, flat, xcaf = row["group_count"], row["flat_solids"], row["xcaf_solids"]
        _require(type(count) is int and 1 <= count <= 256 and counts[path] == count)
        _require(type(flat) is int and type(xcaf) is int and 1 <= flat == xcaf <= 256)
        _require(row["source_sha256"] == hashes[path] and row["execution_status"] == "completed"
                 and row["error_code"] is None and row["coverage_complete"] is True)
        residuals = row["maximum_absolute_residuals"]
        _require(type(residuals) is dict and set(residuals) == set(adapter.TOLERANCES))
        _require(all(type(v) in (int, float) and v >= 0 for v in residuals.values()))
        matches = row["matches"]
        _require(type(matches) is list and len(matches) == flat)
        flat_ids, groups = set(), {}
        for match in matches:
            _require(type(match) is dict and set(match) == {"flat_index", "group_index", "solid_index"})
            fi, gi, si = (match[key] for key in ("flat_index", "group_index", "solid_index"))
            _require(all(type(v) is int for v in (fi, gi, si)) and 0 <= fi < flat and 0 <= gi < count and si >= 0)
            _require(fi not in flat_ids and si not in groups.setdefault(gi, set()))
            flat_ids.add(fi)
            groups[gi].add(si)
        _require(flat_ids == set(range(flat)) and set(groups) == set(range(count)))
        _require(all(indices == set(range(len(indices))) for indices in groups.values()))
    _require(not value.get("not_attempted_source_paths"))


def _binding(receipt):
    return {key: receipt[key] for key in ("context", "source_sha256", "artifact", "occurrence_map", "qualification")}


def _report_evidence(receipt):
    report, context = receipt["build_report"], receipt["context"]
    _require(type(report) is dict and report.get("overall") in {"pass", "warn"})
    _require(type(report.get("findings")) is list and all(type(f) is dict and
             f.get("severity") in {"pass", "warn"} for f in report["findings"]))
    meta = report["meta"]
    _require(meta["spec"] == context["spec_path"])
    _require(meta["dry_run"] is False and type(meta["missing_sources"]) is int and meta["missing_sources"] == 0)
    _require(type(meta["instances"]) is int and meta["instances"] == len(context["resolved_instances"]))
    _require(meta["resolved_instances"] == context["resolved_instances"])
    _require(meta["assembly_id"] == context["assembly_id"] and meta["active_variant"] == context["active_variant"])
    _require(meta["output_step"] == context["output_step"] == receipt["artifact"]["step"]["path"])


def validate_compiler_receipt(receipt):
    """Validate detached evidence and linkage, without reading mutable source files."""
    try:
        frozen = _json_copy(receipt)
        _require(type(frozen) is dict and set(frozen) == _FIELDS and frozen["schema"] == SCHEMA)
        _labels(frozen["lineage_id"], frozen["revision"])
        _require(type(frozen["receipt_id"]) is str and _SHA.fullmatch(frozen["receipt_id"]))
        _require(frozen["receipt_id"] == content_hash({k:v for k,v in frozen.items() if k != "receipt_id"}))
        status, code = frozen["execution_status"], frozen["error_code"]
        _require(status in {"completed", "unsupported", "failed", "incomplete"})
        _require((status == "completed" and code is None) or (status != "completed" and type(code) is str and _CODE.fullmatch(code)))
        _require(frozen["limitations"] == LIMITATIONS)
        _hashes(frozen["source_sha256"])
        context, artifact = frozen["context"], frozen["artifact"]
        _require(context is None or type(context) is dict)
        _require(artifact is None or (type(artifact) is dict and set(artifact) == {"step", "sidecar"}))
        if artifact is not None:
            for record in artifact.values():
                _require(type(record) is dict and set(record) == {"path", "sha256"})
                _path(record["path"])
                _require(record["sha256"] is None or (type(record["sha256"]) is str and _SHA.fullmatch(record["sha256"])))
            _require(artifact["sidecar"]["path"] == str(compiler._step_provenance_path(Path(artifact["step"]["path"]))))
        if context is not None:
            _path(context["working_directory"])
            _hashes(context["input_sha256"])
            _require(context["input_sha256"][context["spec_path"]] == context["spec_sha256"])
            _instances(context["resolved_instances"])
            _require(type(context["source_revisions"]) is dict)
            _require(type(context["geometry_sha256"]) is str and _SHA.fullmatch(context["geometry_sha256"]))
            _require(artifact is not None and context["output_step"] == artifact["step"]["path"])
        snapshot = frozen["snapshot"]
        if snapshot is not None:
            snapshot = validate_build_snapshot(snapshot)
            _require(snapshot["lineage_id"] == frozen["lineage_id"] and snapshot["revision"] == frozen["revision"])
            _require(context is not None and artifact is not None)
            _qualified(frozen["qualification"], frozen["source_sha256"])
            manifest, mapping = compiler_project(context["resolved_instances"], frozen["source_sha256"],
                frozen["qualification"]["group_counts"], source_revisions=context["source_revisions"])
            _require(mapping == frozen["occurrence_map"])
            manifest["analysis_references"] = {"compiler_build": _binding(frozen)}
            _require(snapshot["manifest"] == manifest)
            sources = {row["resolved_path"]: row for row in frozen["qualification"]["sources"]}
            expected_counts = {}
            for instance in mapping["instances"]:
                matches = sources[instance["resolved_path"]]["matches"]
                for child in instance["children"]:
                    expected_counts[child["instance_id"]] = sum(m["group_index"] == child["group_index"] for m in matches)
            if snapshot["geometry"] is not None:
                for group in snapshot["geometry"]["groups"]:
                    _require(group["solid_count"] == expected_counts[group["instance_id"]])
        if status == "completed":
            _require(context is not None and artifact is not None and snapshot is not None)
            _require(all(record["sha256"] is not None for record in artifact.values()))
            _require(snapshot["execution_status"] == "completed")
            _report_evidence(frozen)
            _sidecar_evidence(frozen)
        _require(len(canonical_json(frozen).encode("utf-8")) <= MAX_RECEIPT_BYTES)
        return frozen
    except Exception:
        raise ValueError("invalid_compiler_receipt") from None


def _seal(receipt):
    receipt = _json_copy(receipt)
    receipt["receipt_id"] = content_hash(receipt)
    return validate_compiler_receipt(receipt)


def _verify_artifacts(receipt, *, capture=False):
    artifact = receipt["artifact"]
    for record in artifact.values():
        path = Path(record["path"])
        if not path.is_file() or path.stat().st_size == 0:
            raise _Stop("build_artifact_missing")
        digest = compiler.SourceGeometryContext._digest(path)
        if capture:
            record["sha256"] = digest
        elif record["sha256"] != digest:
            raise _Stop("build_artifact_changed")
    sidecar = _read_json(artifact["sidecar"]["path"])
    if capture:
        receipt["context"]["step_provenance"] = sidecar
    elif sidecar != receipt["context"]["step_provenance"]:
        raise _Stop("build_artifact_changed")
    try:
        _sidecar_evidence(receipt)
    except Exception:
        raise _Stop("invalid_step_provenance") from None


def _possible_artifacts(receipt):
    if receipt["artifact"] is None:
        return
    for record in receipt["artifact"].values():
        if record["sha256"] is None:
            try:
                if Path(record["path"]).is_file():
                    record["sha256"] = compiler.SourceGeometryContext._digest(Path(record["path"]))
            except Exception:
                pass


def capture_compiler_build(spec_path, *, lineage_id, revision,
                           connector_metadata_path=None, source_revisions=None):
    """Run a new compiler export, qualify all source groups and capture actual geometry.

    No existing output is adopted. Callers must serialize ownership because the
    existing compiler writer cannot guarantee atomic rejection of concurrent writes.
    Native errors are returned as stable codes without exception text.
    """
    _labels(lineage_id, revision)
    try:
        revisions = {} if source_revisions is None else _json_copy(source_revisions)
        _require(type(revisions) is dict)
        for path, value in revisions.items():
            _require(_path(path) == path and type(value) is str and bool(value.strip()) and len(value) <= 256)
    except Exception:
        raise ValueError("invalid_compiler_source_revisions") from None
    receipt = {"schema": SCHEMA, "lineage_id": lineage_id, "revision": revision,
        "execution_status": "failed", "error_code": "compiler_capture_failed", "build_report": None,
        "snapshot": None, "context": None, "source_sha256": {}, "artifact": None,
        "occurrence_map": None, "qualification": None, "limitations": list(LIMITATIONS)}
    source_geometry, build_started, artifacts_validated = None, False, False
    try:
        spec_file = Path(_absolute(spec_path))
        connector = _absolute(compiler._resolve_config_path(str(connector_metadata_path), spec_file.parent)) if connector_metadata_path else None
        spec = compiler._resolved_spec(spec_file)
        context = compiler._capture_solid_pair_context(spec_file, spec, connector)
        # All paths are local absolute paths before any native work.
        _hashes(context["input_sha256"])
        plan = compiler.plan_assembly_build(spec_file, connector_metadata_path=connector, dry_run=False)
        rows = _instances([asdict(row) for row in plan.instances], normalize=True)
        # Preserve the declared leaf when checking existing directory entries:
        # resolve() would erase a dangling symlink and miss its sibling sidecar.
        output = Path(_path(os.path.abspath(compiler._resolve_output_path(spec.outputs.step))))
        artifact = {"step": {"path": str(output), "sha256": None},
                    "sidecar": {"path": str(compiler._step_provenance_path(output)), "sha256": None}}
        context.update(working_directory=_path(str(Path.cwd())), resolved_instances=rows, source_revisions=revisions, output_step=str(output),
                       geometry_sha256=compiler._geometry_identity(spec, plan), step_provenance=None)
        receipt.update(context=context, artifact=artifact)
        if any(row["source_ref"].strip().lower().startswith(("generated:", "parametric:", "placeholder:")) for row in rows):
            raise _Stop("generated_source_unsupported", "unsupported")
        if any(row["transform"]["scale"] != 1 for row in rows):
            raise _Stop("non_rigid_compiler_scale", "unsupported")
        inputs = set(context["input_sha256"]) | {row["resolved_path"] for row in rows}
        if any(compiler._same_path(Path(record["path"]), Path(path)) for record in artifact.values() for path in inputs):
            raise _Stop("output_matches_input")
        if any(os.path.lexists(record["path"]) for record in artifact.values()):
            raise _Stop("existing_output_artifact")
        source_geometry = compiler.SourceGeometryContext()
        source_geometry.capture_plan(plan)
        receipt["source_sha256"] = dict(source_geometry.snapshots)
        if all(row["exists"] for row in rows):
            # A one-group mapping enforces source/instance/rigid bounds before import.
            compiler_project(rows, receipt["source_sha256"], {path:1 for path in receipt["source_sha256"]}, source_revisions=revisions)
        compiler._validate_solid_pair_context(context)
        source_geometry.validate()
        if any(os.path.lexists(record["path"]) for record in artifact.values()):
            raise _Stop("existing_output_artifact")
        build_started = True
        report = compiler.run_assembly_build(spec_file, connector_metadata_path=connector,
                      dry_run=False, write_inventory=False, _source_geometry=source_geometry)
        returned = _json_copy(report.to_dict())
        receipt["build_report"] = returned
        returned["meta"]["resolved_instances"] = _instances(returned["meta"]["resolved_instances"], normalize=True)
        returned["meta"]["output_step"] = _path(os.path.abspath(compiler._resolve_output_path(returned["meta"]["output_step"])))
        if returned["meta"]["resolved_instances"] != rows:
            raise _Stop("resolved_instances_changed")
        if returned["overall"] == "fail":
            raise _Stop("assembly_build_failed")
        try:
            _report_evidence(receipt)
        except Exception:
            raise _Stop("invalid_build_report") from None
        compiler._validate_solid_pair_context(context)
        source_geometry.validate()
        _verify_artifacts(receipt, capture=True)
        artifacts_validated = True
        session = ProjectSession()
        receipt["qualification"] = _json_copy(qualify_source_groups(rows, source_geometry, session))
        if receipt["qualification"].get("execution_status") != "completed":
            status = "unsupported" if receipt["qualification"].get("execution_status") == "unsupported" else "failed"
            raise _Stop("source_group_qualification_failed", status)
        _qualified(receipt["qualification"], receipt["source_sha256"])
        manifest, mapping = compiler_project(rows, receipt["source_sha256"], receipt["qualification"]["group_counts"], source_revisions=revisions)
        receipt["occurrence_map"] = mapping
        manifest["analysis_references"] = {"compiler_build": _json_copy(_binding(receipt))}
        receipt["snapshot"] = validate_build_snapshot(capture_build(manifest, lineage_id=lineage_id, revision=revision, session=session))
        if receipt["snapshot"]["execution_status"] != "completed":
            raise _Stop("snapshot_incomplete", "incomplete")
        receipt.update(execution_status="completed", error_code=None)
    except _Stop as error:
        receipt.update(execution_status=error.status, error_code=error.code)
    except Exception:
        receipt.update(execution_status="failed", error_code="compiler_capture_failed")
    finally:
        # Capture consumed partial outputs even on exporter failure; never adopt an
        # artifact which existed before this call and never delete any outputs.
        if build_started:
            _possible_artifacts(receipt)
        if receipt["context"] is not None:
            try:
                compiler._validate_solid_pair_context(receipt["context"])
            except Exception:
                receipt.update(execution_status="failed", error_code="build_context_changed")
        if source_geometry is not None:
            try:
                source_geometry.validate()
            except Exception:
                receipt.update(execution_status="failed", error_code="source_verification_failed")
        if artifacts_validated:
            try:
                _verify_artifacts(receipt)
            except Exception:
                receipt.update(execution_status="failed", error_code="build_artifact_changed")
    return _seal(receipt)


def read_compiler_receipt(path):
    """Bounded duplicate-key/non-finite rejecting reader; does not re-run a build."""
    try:
        return validate_compiler_receipt(_read_json(path))
    except Exception:
        raise ValueError("invalid_compiler_receipt_file") from None


def write_compiler_receipt(path, receipt):
    """Validate first and exclusively create; existing receipt bytes are preserved."""
    frozen = validate_compiler_receipt(receipt)
    data = (canonical_json(frozen) + "\n").encode("utf-8")
    _require(len(data) <= MAX_RECEIPT_BYTES)
    with Path(path).open("xb") as stream:
        stream.write(data)
