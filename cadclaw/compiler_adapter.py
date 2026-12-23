"""Opt-in compiler-to-project mapping and bounded OCP source qualification.

Compiler instances place the entire flat STEP import. Canonical projects select
XCAF groups. This adapter preserves that distinction by expanding every compiler
instance into an unchanged-ID hierarchy root and identity-local group children.
Qualification establishes numerical coverage only, never exact/topology identity.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re

from .project import IDENTITY, canonical_json, validate_placement, validate_project_manifest

_FIELDS = {"id", "role", "source_ref", "resolved_path", "exists", "transform", "color_label", "connector_metadata"}
_TRANSFORM_FIELDS = {"translate_mm", "rotate_deg", "scale", "source_origin_mm"}
_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_CHILD_PREFIX = "cg_"
MAX_SOLIDS_PER_SOURCE = 256
MAX_GROUPS_PER_SOURCE = 256
MAX_TREE_NODES = 4096
MAX_TREE_DEPTH = 64
TOLERANCES = {"volume_m3": {"relative": 1e-8, "absolute": 0.0},
              "area_m2": {"relative": 1e-8, "absolute": 0.0},
              "centroid_m": {"relative": 0.0, "absolute": 1e-8},
              "bounds_m": {"relative": 0.0, "absolute": 1e-8},
              "inertia_centroid_m5": {"relative": 1e-8, "absolute": 1e-18}}


class _Unsupported(ValueError):
    pass


def _require(condition):
    if not condition:
        raise ValueError("invalid_compiler_adapter_input")


def _path(value):
    _require(isinstance(value, str) and bool(value) and "\x00" not in value and "://" not in value
             and not value.startswith(("\\\\", "//")))
    path = Path(value)
    _require(path.is_absolute() and ".." not in path.parts)
    return str(path)


def _vector(value):
    _require(type(value) is list and len(value) == 3)
    _require(all(type(v) in (int, float) and math.isfinite(v) for v in value))
    return [float(v) for v in value]


def _placement(transform):
    _require(type(transform) is dict and set(transform) == _TRANSFORM_FIELDS)
    scale = transform["scale"]
    _require(type(scale) in (float, int) and math.isfinite(scale))
    if scale != 1:
        raise _Unsupported("non_rigid_compiler_scale")
    translate = _vector(transform["translate_mm"])
    origin = _vector(transform["source_origin_mm"])
    x, y, z = [math.radians(v) for v in _vector(transform["rotate_deg"])]
    cx, sx, cy, sy, cz, sz = math.cos(x), math.sin(x), math.cos(y), math.sin(y), math.cos(z), math.sin(z)
    # Active fixed-axis X, then Y, then Z: Rz * Ry * Rx.
    rotation = [[cz*cy, cz*sy*sx-sz*cx, cz*sy*cx+sz*sx],
                [sz*cy, sz*sy*sx+cz*cx, sz*sy*cx-cz*sx],
                [-sy, cy*sx, cy*cx]]
    return validate_placement({"rotation": rotation,
        "translation_m": [.001*(translate[i]-sum(rotation[i][j]*origin[j] for j in range(3))) for i in range(3)]})


def _instances(instances):
    _require(type(instances) is list and 1 <= len(instances) <= 2048)
    frozen = json.loads(canonical_json(instances))
    ids, refs = set(), {}
    for item in frozen:
        _require(type(item) is dict and set(item) == _FIELDS)
        oid = item["id"]
        _require(isinstance(oid, str) and _ID.fullmatch(oid) and oid not in ids)
        _require(not oid.startswith(_CHILD_PREFIX))
        ids.add(oid)
        _require(item["exists"] is True)
        for field in ("role", "source_ref", "connector_metadata"):
            _require(isinstance(item[field], str) and bool(item[field].strip())
                     and item[field] == item[field].strip() and len(item[field]) <= 4096)
        _require(not item["source_ref"].lower().startswith(("generated:", "parametric:", "placeholder:")))
        _require(item["color_label"] is None or isinstance(item["color_label"], str))
        item["resolved_path"] = _path(item["resolved_path"])
        previous = refs.setdefault(item["source_ref"], item["resolved_path"])
        _require(previous == item["resolved_path"])
        _placement(item["transform"])
    _require(len(refs) <= 128)
    return frozen


def _path_map(mapping, paths, *, exact=True):
    _require(type(mapping) is dict)
    result = {}
    for key, value in mapping.items():
        path = _path(key)
        _require(path not in result)
        result[path] = value
    _require(set(result) == paths if exact else set(result) <= paths)
    return result


def _source_id(source_ref):
    return "cs_" + hashlib.sha256(source_ref.encode("utf-8")).hexdigest()


def _child_id(instance_id, group_index):
    return _CHILD_PREFIX + hashlib.sha256(instance_id.encode("utf-8")).hexdigest() + "_" + str(group_index)


def compiler_project(instances, source_sha256, group_counts, *, source_revisions=None):
    """Pure mapping of frozen actual compiler instances to the existing schema.

    Source revision defaults are explicitly content-derived, not authored CAD
    revisions. ``cg_`` is reserved for adapter children; caller IDs are rejected
    rather than renamed. Non-unit scales are unsupported in this rigid gate.
    """
    try:
        items = _instances(instances)
        paths = {i["resolved_path"] for i in items}
        hashes = _path_map(source_sha256, paths)
        counts = _path_map(group_counts, paths)
        revisions = _path_map({} if source_revisions is None else source_revisions, paths, exact=False)
        for path in paths:
            _require(isinstance(hashes[path], str) and _SHA.fullmatch(hashes[path]))
            _require(type(counts[path]) is int and 1 <= counts[path] <= MAX_GROUPS_PER_SOURCE)
        geometric_occurrences = sum(counts[item["resolved_path"]] for item in items)
        _require(len(items) + geometric_occurrences <= 2048)
        for value in revisions.values():
            _require(isinstance(value, str) and bool(value.strip()) and len(value) <= 256)
        sources, source_map = {}, []
        for item in sorted(items, key=lambda row: row["source_ref"]):
            ref, path = item["source_ref"], item["resolved_path"]
            if ref in sources:
                continue
            source = {"id": _source_id(ref), "path": path, "sha256": hashes[path],
                      "revision": revisions.get(path, "sha256:"+hashes[path]), "geometry_units": "mm"}
            sources[ref] = source
            source_map.append({"source_id": source["id"], "source_ref": ref, "resolved_path": path,
                "source_sha256": hashes[path], "source_revision": source["revision"],
                "revision_origin": "supplied" if path in revisions else "source_sha256"})
        occurrences, rows = [], []
        known = {i["id"] for i in items}
        for item in sorted(items, key=lambda row: row["id"]):
            oid, path = item["id"], item["resolved_path"]
            occurrences.append({"id": oid, "source_id": None, "parent_id": None,
                                "group_index": None, "transform": _placement(item["transform"])})
            children = []
            for index in range(counts[path]):
                child = _child_id(oid, index)
                _require(child not in known and bool(_ID.fullmatch(child)))
                known.add(child)
                children.append({"instance_id": child, "group_index": index})
                occurrences.append({"id": child, "source_id": sources[item["source_ref"]]["id"],
                                    "parent_id": oid, "group_index": index, "transform": deepcopy(IDENTITY)})
            rows.append({"instance_id": oid, "role": item["role"], "source_ref": item["source_ref"],
                "resolved_path": path, "source_id": sources[item["source_ref"]]["id"],
                "transform": deepcopy(item["transform"]), "color_label": item["color_label"],
                "connector_metadata": item["connector_metadata"], "children": children})
        manifest = validate_project_manifest({"schema": "cadclaw.project.v1", "units": "m", "up_axis": "Z",
                    "sources": list(sources.values()), "occurrences": occurrences})
        mapping = {"schema": "cadclaw.compiler_occurrence_map.v1", "sources": source_map, "instances": rows,
            "counts": {"compiler_instances": len(items), "source_groups": sum(counts.values()),
                       "geometric_occurrences": geometric_occurrences,
                       "canonical_occurrences": len(occurrences)},
            "semantics": "compiler_roots_and_all_xcaf_group_children",
            "group_indices_are_persistent_topology_ids": False,
            "source_groups_count_scope": "distinct_resolved_source_paths"}
        return manifest, mapping
    except _Unsupported:
        raise
    except Exception:
        raise ValueError("invalid_compiler_project") from None


def _solid_leaves(shape):
    """Walk direct containers without CQ's indexed-map solid deduplication."""
    result, stack, visited = [], [(shape, 0)], 0
    while stack:
        current, depth = stack.pop()
        visited += 1
        if depth > MAX_TREE_DEPTH or visited > MAX_TREE_NODES:
            raise _Unsupported("source_topology_limit")
        kind = current.ShapeType()
        if kind == "Solid":
            result.append(current)
            if len(result) > MAX_SOLIDS_PER_SOURCE:
                raise _Unsupported("source_solid_limit")
        elif kind in ("Compound", "CompSolid"):
            children = 0
            for child in current:
                children += 1
                if visited + len(stack) >= MAX_TREE_NODES:
                    raise _Unsupported("source_topology_limit")
                stack.append((child, depth+1))
            if not children:
                raise _Unsupported("empty_source_container")
        else:
            raise _Unsupported("non_solid_source_geometry")
    return result


def _solid_metrics(solid):
    # Native imports are reached only by explicit qualification. The primitive
    # performs guarded OCP integrals and additional defensive copying.
    from .characterization import characterize_solid
    result = characterize_solid(solid, source_scale_to_m=.001)
    if result["execution_status"] != "completed":
        raise _Unsupported("invalid_source_solid")
    bounds = solid.BoundingBox()
    return {**{key: result[key] for key in TOLERANCES if key != "bounds_m"},
            "bounds_m": [.001*getattr(bounds, key) for key in ("xmin", "ymin", "zmin", "xmax", "ymax", "zmax")]}


def _flatten(value):
    if isinstance(value, list):
        for item in value:
            yield from _flatten(item)
    else:
        if type(value) not in (float, int) or not math.isfinite(value):
            raise ValueError("invalid_source_metric")
        yield float(value)


def _compatible(a, b):
    for key, tolerance in TOLERANCES.items():
        left, right = list(_flatten(a[key])), list(_flatten(b[key]))
        if len(left) != len(right) or not all(math.isclose(x, y, rel_tol=tolerance["relative"],
                    abs_tol=tolerance["absolute"]) for x, y in zip(left, right)):
            return False
    return True


def _bijection(left, right):
    """Maximum bipartite matching; equal metric solids are never deduplicated."""
    if len(left) != len(right):
        return None
    adjacent = [[j for j, b in enumerate(right) if _compatible(a, b)] for a in left]
    owner = {}
    def augment(i, seen):
        for j in adjacent[i]:
            if j in seen:
                continue
            seen.add(j)
            if j not in owner or augment(owner[j], seen):
                owner[j] = i
                return True
        return False
    if not all(augment(i, set()) for i in range(len(left))):
        return None
    return sorted((i, j) for j, i in owner.items())


def qualify_source_groups(instances, source_geometry, session):
    """Reconcile captured compiler prototypes with all existing project groups.

    Fail fast without retries. Already-completed sources remain as evidence, but
    any failure leaves global qualification incomplete. The caller supervises
    native execution; this function supplies no independent wall/memory bound.
    """
    result = {"schema": "cadclaw.compiler_source_groups.v1", "execution_status": "failed", "error_code": None,
        "group_counts": {}, "sources": [], "not_attempted_source_paths": [],
        "method": "ocp_per_solid_numeric_bijection_flat_vs_all_project_groups",
        "tolerances": deepcopy(TOLERANCES),
        "limits": {"solids_per_source": MAX_SOLIDS_PER_SOURCE, "groups_per_source": MAX_GROUPS_PER_SOURCE,
                   "topology_nodes": MAX_TREE_NODES, "topology_depth": MAX_TREE_DEPTH},
        "limitations": ["numerical_coverage_not_exact_or_topology_equivalence", "no_healing_or_geometry_generation",
                        "no_physical_properties_or_material_equivalence", "caller_supervises_native_execution"]}
    try:
        items = _instances(instances)
        paths = sorted({i["resolved_path"] for i in items})
        hashes = _path_map(source_geometry.snapshots, set(paths))
        _require(all(isinstance(value, str) and _SHA.fullmatch(value) for value in hashes.values()))
    except _Unsupported as exc:
        result.update(execution_status="unsupported", error_code=str(exc))
        return result
    except Exception:
        result["error_code"] = "invalid_qualification_inputs"
        return result
    result["not_attempted_source_paths"] = list(paths)
    try:
        source_geometry.validate()
        _require(_path_map(source_geometry.snapshots, set(paths)) == hashes)
    except Exception:
        result["error_code"] = "source_snapshot_changed"
        return result
    for path in paths:
        row = {"resolved_path": path, "source_sha256": hashes[path], "execution_status": "failed",
               "error_code": None, "group_count": None, "flat_solids": None, "xcaf_solids": None,
               "coverage_complete": False, "matches": [], "maximum_absolute_residuals": None}
        result["not_attempted_source_paths"].remove(path)
        try:
            source_geometry.validate()
            _require(_path_map(source_geometry.snapshots, set(paths)) == hashes)
            prototype = source_geometry.prototypes.get((hashes[path], "cadquery.importers.importStep:default"))
            if not isinstance(prototype, tuple) or not prototype:
                raise _Unsupported("captured_flat_prototype_unavailable")
            flat = []
            for shape in prototype:
                flat.extend(_solid_leaves(shape.copy()))
                if len(flat) > MAX_SOLIDS_PER_SOURCE:
                    raise _Unsupported("source_solid_limit")
            row["flat_solids"] = len(flat)
            source = {"id": "qualification", "path": path, "sha256": hashes[path],
                      "revision": "sha256:"+hashes[path], "geometry_units": "mm"}
            groups = session._groups(source)
            if not isinstance(groups, list) or not groups or len(groups) > MAX_GROUPS_PER_SOURCE:
                raise _Unsupported("source_group_limit_or_empty")
            row["group_count"] = len(groups)
            grouped, selectors = [], []
            for index, (_name, shape) in enumerate(groups):
                isolated = shape.copy()
                leaves = _solid_leaves(isolated)
                # ProjectSession.characterize uses .Solids(). A group that would
                # lose repeated topology there is not representable in this gate.
                canonical_solids = isolated.Solids()
                if len(leaves) != len(canonical_solids):
                    raise _Unsupported("group_solid_enumeration_unsupported")
                grouped.extend(canonical_solids)
                selectors.extend({"group_index": index, "solid_index": j} for j in range(len(canonical_solids)))
                if len(grouped) > MAX_SOLIDS_PER_SOURCE:
                    raise _Unsupported("source_solid_limit")
            row["xcaf_solids"] = len(grouped)
            if len(flat) != len(grouped):
                raise _Unsupported("source_solid_count_mismatch")
            flat_metrics = [_solid_metrics(s) for s in flat]
            group_metrics = [_solid_metrics(s) for s in grouped]
            matching = _bijection(flat_metrics, group_metrics)
            if matching is None:
                raise _Unsupported("source_geometry_mismatch")
            residuals = {key: max(abs(a-b) for i,j in matching
                         for a,b in zip(_flatten(flat_metrics[i][key]), _flatten(group_metrics[j][key])))
                         for key in TOLERANCES}
            row.update(execution_status="completed", coverage_complete=True,
                       maximum_absolute_residuals=residuals, matches=[{"flat_index": i, **selectors[j]} for i, j in matching])
            result["group_counts"][path] = len(groups)
        except _Unsupported as exc:
            row.update(execution_status="unsupported", error_code=str(exc))
        except Exception:
            row["error_code"] = "source_qualification_failed"
        result["sources"].append(row)
        if row["execution_status"] != "completed":
            result.update(execution_status=row["execution_status"], error_code=row["error_code"])
            break
    else:
        result.update(execution_status="completed", error_code=None)
    try:
        source_geometry.validate()
        _require(_path_map(source_geometry.snapshots, set(paths)) == hashes)
    except Exception:
        result.update(execution_status="failed", error_code="source_snapshot_changed", group_counts={})
    return result
