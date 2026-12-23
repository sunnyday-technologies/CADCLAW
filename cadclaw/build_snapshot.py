"""Content-bound snapshots of canonical-project OCP characterization.

A digest detects accidental/tampered content, not authenticity or physical truth.
No native import occurs until capture_build invokes the existing ProjectSession.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from .characterization import _json_copy, _number, _tensor, _vector, aggregate_characterizations
from .project import (IDENTITY, ProjectSession, canonical_json, content_hash,
                      validate_placement, validate_project_manifest, world_placements)

SCHEMA = "cadclaw.build_snapshot.v1"
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
_FIELDS = {"schema", "lineage_id", "revision", "manifest", "manifest_sha256", "geometry",
           "execution_status", "coverage", "error_code", "snapshot_id"}
_SAFE_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_ERROR = re.compile(r"[a-z][a-z0-9_]{0,127}")
_METRICS = ("volume_m3", "area_m2", "centroid_m", "inertia_centroid_m5")


def _require(condition):
    if not condition:
        raise ValueError("invalid_build_snapshot_evidence")


def _labels(lineage_id, revision, error_code):
    _require(type(lineage_id) is str and _SAFE_ID.fullmatch(lineage_id) is not None)
    _require(type(revision) is str and bool(revision.strip()) and len(revision) <= 256)
    _require(error_code is None or (type(error_code) is str and _ERROR.fullmatch(error_code) is not None))


def _count(value):
    _require(type(value) is int and value >= 0)
    return value


def _backend(record):
    backend = record.get("backend")
    _require(isinstance(backend, dict) and backend.get("name") == "OCP"
             and backend.get("authoritative") is True)
    _require(backend.get("version") is None or
             (type(backend["version"]) is str and bool(backend["version"])))


def _metrics(record):
    _number(record["volume_m3"], positive=True)
    _number(record["area_m2"], positive=True)
    _vector(record["centroid_m"])
    _tensor(record["inertia_centroid_m5"])


def _solid(record, source_identity):
    _require(isinstance(record, dict) and record.get("schema") == "cadclaw.characterization.v1")
    _require(record.get("scope") == "single_valid_solid" and record.get("frame") == "world")
    _backend(record)
    _require(all(key in record for key in _METRICS))
    _require(isinstance(record.get("validity"), dict))
    status = record.get("execution_status")
    _require(status in {"completed", "failed", "unsupported", "unavailable"})
    identity = record.get("identity")
    if identity is not None:
        _require(isinstance(identity, dict) and identity.get("source") == source_identity)
        _count(identity["source"]["group_index"])
        _count(identity["source"]["solid_index"])
        _require(identity.get("source_scale_to_m") == .001 and identity.get("frame") == "world")
        # ProjectSession passes an already world-placed solid to characterization.
        _require(validate_placement(identity.get("placement")) == IDENTITY)
        _require(identity.get("backend") == record["backend"])
    if status == "completed":
        _require(identity is not None and record.get("error_code") is None)
        _require(record.get("validity") == {"status": "valid", "solid_count": 1})
        _count(record["validity"]["solid_count"])
        _require(record["backend"]["version"] is not None)
        _metrics(record)
        return True
    _require(type(record.get("error_code")) is str and _ERROR.fullmatch(record["error_code"]) is not None)
    _require(record["validity"].get("status") in {"invalid", "unavailable"}
             and record["validity"].get("solid_count") is None)
    _require(all(record.get(key) is None for key in _METRICS))
    return False


def _group(record, occurrence, source, placement):
    _require(isinstance(record, dict) and set(record) == {"instance_id", "source_id", "source_sha256",
             "source_revision", "source_name", "group_index", "placement", "solid_count",
             "bounds_m", "solids", "component_sum", "material_assignment"})
    _require(isinstance(record["material_assignment"], dict))
    expected = {"instance_id": occurrence["id"], "source_id": source["id"],
                "source_sha256": source["sha256"], "source_revision": source["revision"],
                "group_index": occurrence["group_index"]}
    _require(all(record.get(key) == value for key, value in expected.items()))
    _count(record.get("group_index"))
    _require(validate_placement(record.get("placement")) == placement)
    _require(type(record.get("source_name")) is str)
    solids = record.get("solids")
    _require(type(solids) is list and _count(record.get("solid_count")) == len(solids))
    bounds = record.get("bounds_m")
    _require(type(bounds) is list and len(bounds) == 6)
    bounds = [_number(value) for value in bounds]
    _require(all(bounds[index] <= bounds[index + 3] for index in range(3)))
    completed = 0
    for index, solid in enumerate(solids):
        identity = {"source_sha256": source["sha256"], "source_revision": source["revision"],
                    "instance_id": occurrence["id"], "group_index": occurrence["group_index"],
                    "solid_index": index}
        completed += _solid(solid, identity)
    aggregate = record.get("component_sum")
    _require(isinstance(aggregate, dict) and aggregate.get("schema") == "cadclaw.characterization.v1")
    _require(aggregate.get("scope") == "component_group" and aggregate.get("frame") == "world"
             and aggregate.get("semantics") == "component_sum")
    _backend(aggregate)
    _require(aggregate.get("components") == solids)
    coverage = aggregate.get("coverage")
    _require(isinstance(coverage, dict) and _count(coverage.get("requested")) == len(solids)
             and _count(coverage.get("geometric_completed")) == completed)
    _require(type(coverage.get("complete_geometry")) is bool)
    status = aggregate.get("execution_status")
    _require(status in {"completed", "partial", "failed", "unsupported", "unavailable"})
    if status == "completed":
        _require(bool(solids) and completed == len(solids) and coverage["complete_geometry"] is True)
        _require(aggregate.get("validity", {}).get("status") == "valid" and aggregate.get("error_code") is None)
        _metrics(aggregate)
        # Recompute only the pure algebra, never native geometry, to reject a
        # claimed aggregate that disagrees with its retained component evidence.
        expected_sum = aggregate_characterizations(solids, semantics="component_sum")
        _require(all(aggregate[key] == expected_sum[key] for key in _METRICS))
        return completed, True
    _require(coverage["complete_geometry"] is False)
    _require(type(aggregate.get("error_code")) is str and _ERROR.fullmatch(aggregate["error_code"]) is not None)
    _require(all(aggregate.get(key) is None for key in _METRICS))
    return completed, False


def _coverage(manifest, geometry):
    expected = {o["id"]: o for o in manifest["occurrences"] if o["source_id"] is not None}
    coverage = {"expected_groups": len(expected), "reported_groups": 0, "completed_groups": 0,
                "failed_groups": 0, "missing_occurrence_ids": sorted(expected),
                "unexpected_occurrence_ids": [], "reported_solids": 0,
                "completed_solids": 0, "failed_solids": 0}
    if geometry is None:
        return coverage
    _require(isinstance(geometry, dict) and geometry.get("schema") == "cadclaw.project_characterization.v1")
    _require(set(geometry) == {"schema", "backend", "geometry_authoritative", "group_count",
             "solid_count", "groups", "physical_properties", "semantics"})
    _require(geometry.get("backend") == "OCP" and geometry.get("geometry_authoritative") is True
             and geometry.get("semantics") == "component_sums_not_geometric_union")
    groups = geometry.get("groups")
    _require(type(groups) is list and _count(geometry.get("group_count")) == len(groups))
    sources = {s["id"]: s for s in manifest["sources"]}
    placements = world_placements(manifest)
    seen = set()
    for group in groups:
        _require(isinstance(group, dict))
        oid = group.get("instance_id")
        _require(type(oid) is str and oid in expected and oid not in seen)
        seen.add(oid)
        occurrence = expected[oid]
        completed, qualified = _group(group, occurrence, sources[occurrence["source_id"]], placements[oid])
        coverage["completed_groups"] += int(qualified)
        coverage["completed_solids"] += completed
        coverage["reported_solids"] += group["solid_count"]
    _require(_count(geometry.get("solid_count")) == coverage["reported_solids"])
    coverage.update(reported_groups=len(groups), failed_groups=len(groups)-coverage["completed_groups"],
                    failed_solids=coverage["reported_solids"]-coverage["completed_solids"],
                    missing_occurrence_ids=sorted(set(expected)-seen))
    return coverage


def make_build_snapshot(manifest, geometry, *, lineage_id, revision, error_code=None):
    """Freeze supplied canonical-build evidence; malformed evidence is rejected.

    Missing occurrences/native failures remain incomplete. The caller must have
    verified source bytes when capturing; a supplied digest is not authenticity.
    """
    try:
        _labels(lineage_id, revision, error_code)
        manifest = validate_project_manifest(_json_copy(manifest))
        geometry = _json_copy(geometry)
        coverage = _coverage(manifest, geometry)
        if geometry is None:
            status, error = "failed", error_code or "geometry_not_available"
        elif coverage["missing_occurrence_ids"] or coverage["failed_groups"] or error_code:
            status, error = "incomplete", error_code or "incomplete_geometry"
        else:
            status, error = "completed", None
        snapshot = {"schema": SCHEMA, "lineage_id": lineage_id, "revision": revision,
                    "manifest": manifest, "manifest_sha256": content_hash(manifest),
                    "geometry": geometry, "execution_status": status, "coverage": coverage,
                    "error_code": error}
        snapshot["snapshot_id"] = content_hash(snapshot)
        _require(len(canonical_json(snapshot).encode("utf-8")) <= MAX_SNAPSHOT_BYTES)
        return snapshot
    except Exception:
        raise ValueError("invalid_build_snapshot_evidence") from None


def validate_build_snapshot(snapshot):
    """Return a detached snapshot after schema, digest and evidence validation."""
    try:
        frozen = _json_copy(snapshot)
        _require(isinstance(frozen, dict) and set(frozen) == _FIELDS and frozen["schema"] == SCHEMA)
        supplied_id = frozen["snapshot_id"]
        _require(type(supplied_id) is str and re.fullmatch(r"[0-9a-f]{64}", supplied_id) is not None)
        _require(supplied_id == content_hash({key: value for key, value in frozen.items() if key != "snapshot_id"}))
        rebuilt = make_build_snapshot(frozen["manifest"], frozen["geometry"], lineage_id=frozen["lineage_id"],
                                      revision=frozen["revision"], error_code=frozen["error_code"])
        _require(frozen == rebuilt)
        return rebuilt
    except Exception:
        raise ValueError("invalid_build_snapshot") from None


def capture_build(manifest, *, lineage_id, revision, session=None):
    """Characterize actual authored project geometry, with source checks around it.

    Native failures are redacted. Invalid requested manifests/labels are rejected;
    a valid requested manifest is retained even when source/native work fails.
    """
    failed = make_build_snapshot(manifest, None, lineage_id=lineage_id, revision=revision)
    frozen = failed["manifest"]
    def failure(code):
        return make_build_snapshot(frozen, None, lineage_id=lineage_id, revision=revision, error_code=code)
    try:
        session = ProjectSession() if session is None else session
        session.verify_sources(_json_copy(frozen))
    except Exception:
        return failure("source_verification_failed")
    geometry, native_failed = None, False
    try:
        geometry = session.characterize(_json_copy(frozen))
    except Exception:
        native_failed = True
    try:
        session.verify_sources(_json_copy(frozen))
    except Exception:
        return failure("source_verification_failed")
    if native_failed:
        return failure("characterization_failed")
    try:
        return make_build_snapshot(frozen, geometry, lineage_id=lineage_id, revision=revision)
    except ValueError:
        return failure("invalid_geometry_evidence")


def read_build_snapshot(path):
    """Read at most 32 MiB; duplicate keys and non-finite values are rejected."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            _require(key not in result)
            result[key] = value
        return result
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(MAX_SNAPSHOT_BYTES + 1)
        _require(len(raw) <= MAX_SNAPSHOT_BYTES)
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        return validate_build_snapshot(parsed)
    except (OSError, ValueError, TypeError, RecursionError):
        raise ValueError("invalid_build_snapshot_file") from None


def write_build_snapshot(path, snapshot):
    """Validate before writing a new file; existing bytes are never replaced."""
    frozen = validate_build_snapshot(snapshot)
    data = (canonical_json(frozen) + "\n").encode("utf-8")
    _require(len(data) <= MAX_SNAPSHOT_BYTES)
    with Path(path).open("xb") as stream:
        stream.write(data)
