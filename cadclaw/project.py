"""Opt-in project composition over authored STEP; one shared, lazy OCP core.

Translations are SI metres. Active rotations act on column vectors. Authored
XCAF locations are applied exactly once during source import; occurrence
transforms then act on those source-world coordinates. No USD/NVIDIA import is
required for this module or the canonical JSON project path.
"""
from __future__ import annotations

import copy
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import re
import tempfile

SCHEMA = "cadclaw.project.v1"
IDENTITY = {"rotation": [[1., 0., 0.], [0., 1., 0.], [0., 0., 1.]], "translation_m": [0., 0., 0.]}
_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError("finite numeric values required")
    return float(value)


def canonical_json(value):
    """Strict finite JSON is also the content-addressing serialization."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def content_hash(value):
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def validate_placement(value):
    if not isinstance(value, dict) or set(value) != {"rotation", "translation_m"}:
        raise ValueError("placement requires rotation and translation_m")
    r, t = value["rotation"], value["translation_m"]
    if not isinstance(r, (list, tuple)) or len(r) != 3 or any(not isinstance(row, (list, tuple)) or len(row) != 3 for row in r):
        raise ValueError("rotation must be 3 by 3")
    if not isinstance(t, (list, tuple)) or len(t) != 3:
        raise ValueError("translation_m must have three values")
    r = [[_number(x) for x in row] for row in r]
    t = [_number(x) for x in t]
    for i in range(3):
        for j in range(3):
            if abs(sum(r[k][i] * r[k][j] for k in range(3)) - (i == j)) > 1e-9:
                raise ValueError("scale and shear are unsupported; rigid rotation required")
    det = sum(r[0][i] * (r[1][(i+1)%3]*r[2][(i+2)%3] - r[1][(i+2)%3]*r[2][(i+1)%3]) for i in range(3))
    if abs(det - 1) > 1e-9:
        raise ValueError("proper rotation required; reflections unsupported")
    return {"rotation": r, "translation_m": t}


def compose_placements(parent, child):
    a, b = validate_placement(parent), validate_placement(child)
    r, s = a["rotation"], b["rotation"]
    return validate_placement({"rotation": [[sum(r[i][k]*s[k][j] for k in range(3)) for j in range(3)] for i in range(3)],
        "translation_m": [a["translation_m"][i] + sum(r[i][k]*b["translation_m"][k] for k in range(3)) for i in range(3)]})


def validate_project_manifest(manifest):
    """Return a detached canonical manifest. Source existence is checked on load."""
    if not isinstance(manifest, dict):
        raise ValueError("project must be an object")
    allowed = {"schema", "units", "up_axis", "sources", "occurrences", "engineering_records", "analysis_references"}
    if set(manifest) - allowed:
        raise ValueError("unknown project fields")
    if manifest.get("schema") != SCHEMA or manifest.get("units") != "m" or manifest.get("up_axis") != "Z":
        raise ValueError("project requires cadclaw.project.v1, metres and Z up")
    try:
        raw = canonical_json(manifest)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("finite JSON required") from None
    if len(raw.encode()) > 4 * 1024 * 1024:
        raise ValueError("project exceeds 4 MiB limit")
    m = json.loads(raw)
    sources, occurrences = m.get("sources"), m.get("occurrences")
    if not isinstance(sources, list) or not 1 <= len(sources) <= 128:
        raise ValueError("project requires 1 to 128 sources")
    if not isinstance(occurrences, list) or not 1 <= len(occurrences) <= 2048:
        raise ValueError("project requires 1 to 2048 occurrences")
    ids = set()
    for s in sources:
        if not isinstance(s, dict) or set(s) != {"id", "path", "sha256", "revision", "geometry_units"}:
            raise ValueError("invalid source fields")
        if not isinstance(s["id"], str) or not _ID.fullmatch(s["id"]) or s["id"] in ids:
            raise ValueError("source IDs must be unique")
        ids.add(s["id"])
        if not isinstance(s["sha256"], str) or not _SHA.fullmatch(s["sha256"]):
            raise ValueError("source SHA256 required")
        if not isinstance(s["revision"], str) or not s["revision"] or len(s["revision"]) > 256:
            raise ValueError("source revision required")
        if not isinstance(s["path"], str) or not Path(s["path"]).is_absolute() or "://" in s["path"] or s["path"].startswith(("\\\\", "//")) or "\x00" in s["path"]:
            raise ValueError("source must be an explicit local absolute path")
        if s["geometry_units"] != "mm":
            raise ValueError("authored STEP geometry units must be mm in this prototype")
    by_id = {}
    for o in occurrences:
        if not isinstance(o, dict) or set(o) != {"id", "source_id", "parent_id", "group_index", "transform"}:
            raise ValueError("invalid occurrence fields")
        if not isinstance(o["id"], str) or not _ID.fullmatch(o["id"]) or o["id"] in by_id:
            raise ValueError("occurrence IDs must be unique")
        if o["source_id"] is not None and o["source_id"] not in ids:
            raise ValueError("unknown source ID")
        index = o["group_index"]
        if o["source_id"] is None:
            if index is not None:
                raise ValueError("hierarchy-only occurrence cannot select a group")
        elif isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ValueError("source occurrence requires nonnegative group_index")
        o["transform"] = validate_placement(o["transform"])
        by_id[o["id"]] = o
    for oid in by_id:
        visited = set()
        cur = oid
        while cur is not None:
            if not isinstance(cur, str) or cur not in by_id or cur in visited:
                raise ValueError("invalid or cyclic occurrence hierarchy")
            visited.add(cur)
            if len(visited) > 64:
                raise ValueError("occurrence hierarchy exceeds depth limit")
            cur = by_id[cur]["parent_id"]
    for name in ("engineering_records", "analysis_references"):
        m.setdefault(name, {})
        if not isinstance(m[name], dict):
            raise ValueError(name + " must be an object")
    return m


def world_placements(manifest):
    m = validate_project_manifest(manifest)
    by_id = {o["id"]: o for o in m["occurrences"]}
    result = {}
    def visit(oid):
        if oid not in result:
            o = by_id[oid]
            result[oid] = compose_placements(visit(o["parent_id"]) if o["parent_id"] else IDENTITY, o["transform"])
        return result[oid]
    for oid in by_id:
        visit(oid)
    return result


def read_json_project(path):
    p = Path(path)
    if p.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("project exceeds 4 MiB limit")
    return validate_project_manifest(json.loads(p.read_text(encoding="utf-8")))


def write_json_project(path, manifest):
    m = validate_project_manifest(manifest)
    with Path(path).open("x", encoding="utf-8") as out:
        out.write(json.dumps(m, indent=2, allow_nan=False) + "\n")


def _source_bytes(source):
    path = Path(source["path"])
    if path.stat().st_size > 256 * 1024 * 1024:
        raise ValueError("authored source exceeds 256 MiB limit")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != source["sha256"]:
        raise ValueError("authored source SHA256 mismatch")
    return data


def _placed_shape(shape, placement):
    from OCP.gp import gp_Trsf
    import cadquery as cq
    p = validate_placement(placement)
    tr = gp_Trsf()
    r, t = p["rotation"], p["translation_m"]
    tr.SetValues(*[x for i in range(3) for x in [*r[i], t[i] * 1000]])
    return shape.copy().moved(cq.Location(tr))


class ProjectSession:
    """Invocation-local authored XCAF import cache shared by JSON and USD modes.

    No persistent acceptance cache. Every hydration re-hashes original bytes.
    Shapes returned to callers are copies; cache keys bind bytes and runtime.
    """
    def __init__(self):
        self._sources = {}
        self._properties = {}
        self.counters = {name: 0 for name in ("import_attempts", "xcaf_import_attempts", "flat_import_attempts", "imports_completed", "imports_failed", "source_cache_hits", "property_attempts", "property_completed", "property_failed", "property_cache_hits", "query_attempts", "query_completed", "query_failed", "tessellations")}

    def _groups(self, source):
        import cadquery as cq
        runtime = (importlib.metadata.version("cadquery"), importlib.metadata.version("cadquery-ocp"))
        data = _source_bytes(source)
        key = (source["sha256"], runtime)
        if key in self._sources:
            self.counters["source_cache_hits"] += 1
            return self._sources[key]
        self.counters["import_attempts"] += 1
        try:
            with tempfile.TemporaryDirectory(prefix="cadclaw-project-") as folder:
                snap = Path(folder) / "authored.step"
                snap.write_bytes(data)
                self.counters["xcaf_import_attempts"] += 1
                try:
                    assembly = cq.Assembly.load(str(snap))
                except ValueError as exc:
                    if str(exc) != "Step file does not contain an assembly":
                        raise
                    # Qualified plain-STEP route, not repair of an invalid assembly.
                    # The flat import's complete shape is one source group.
                    self.counters["flat_import_attempts"] += 1
                    values = cq.importers.importStep(str(snap)).vals()
                    groups = [("flat_source", cq.Compound.makeCompound(values))]
                else:
                    groups = [(path, shape.copy().moved(loc)) for shape, path, loc, _color in assembly]
            if not groups:
                raise ValueError("authored source contains no assembly groups")
            _source_bytes(source)
        except Exception:
            self.counters["imports_failed"] += 1
            raise RuntimeError("authored assembly import failed or source drifted") from None
        self._sources[key] = groups
        self.counters["imports_completed"] += 1
        return groups

    def hydrate(self, manifest):
        m = validate_project_manifest(manifest)
        transforms = world_placements(m)
        sources = {s["id"]: s for s in m["sources"]}
        loaded = {sid: self._groups(s) for sid, s in sources.items()}
        rows = []
        for o in m["occurrences"]:
            if o["source_id"] is None:
                continue
            groups = loaded[o["source_id"]]
            if o["group_index"] >= len(groups):
                raise ValueError("authored group selector out of range")
            name, shape = groups[o["group_index"]]
            source = sources[o["source_id"]]
            rows.append({"id": o["id"], "source_id": source["id"], "source_sha256": source["sha256"], "source_revision": source["revision"], "group_index": o["group_index"], "source_name": name.rsplit("/", 1)[-1], "placement": transforms[o["id"]], "shape": _placed_shape(shape, transforms[o["id"]])})
        for source in m["sources"]:
            _source_bytes(source)
        return rows

    @staticmethod
    def verify_sources(manifest):
        for source in validate_project_manifest(manifest)["sources"]:
            _source_bytes(source)

    @staticmethod
    def _condition_group(report, manifest):
        from .engineering_materials import resolve_material_assignment
        from .characterization import condition_physical_properties
        records = manifest["engineering_records"]
        resolved = resolve_material_assignment(records.get("materials", []), records.get("assignments", []),
            source_ref=report["source_id"], source_sha256=report["source_sha256"],
            source_revision=report["source_revision"], instance_id=report["instance_id"])
        assignment = resolved["assignment"]
        report["material_assignment"] = resolved
        report["component_sum"] = condition_physical_properties(report["component_sum"],
            material=resolved["material"], distribution=records.get("distributions", {}).get(report["instance_id"]),
            mass_override_kg=assignment["mass_override"] if assignment else None,
            applicability_context=resolved["applicability_context"])
        return report

    def characterize(self, manifest):
        from .characterization import characterize_solid, aggregate_characterizations
        m = validate_project_manifest(manifest)
        rows = self.hydrate(m)
        reports = []
        for row in rows:
            key = content_hash({k: v for k, v in row.items() if k != "shape"})
            # This cache stores geometric-only properties. Material and physical
            # assignment changes are intentionally evaluated outside this cache.
            if key in self._properties:
                self.counters["property_cache_hits"] += 1
                reports.append(self._condition_group(copy.deepcopy(self._properties[key]), m))
                continue
            solids = row["shape"].Solids()
            results = []
            for index, solid in enumerate(solids):
                self.counters["property_attempts"] += 1
                result = characterize_solid(solid, source_scale_to_m=0.001, source_identity={"source_sha256": row["source_sha256"], "source_revision": row["source_revision"], "instance_id": row["id"], "group_index": row["group_index"], "solid_index": index})
                ok = result.get("execution_status") == "completed"
                self.counters["property_completed" if ok else "property_failed"] += 1
                results.append(result)
            bb = row["shape"].BoundingBox()
            report = {"instance_id": row["id"], "source_id": row["source_id"], "source_sha256": row["source_sha256"], "source_revision": row["source_revision"], "source_name": row["source_name"], "group_index": row["group_index"], "placement": row["placement"], "solid_count": len(solids), "bounds_m": [v * .001 for v in (bb.xmin, bb.ymin, bb.zmin, bb.xmax, bb.ymax, bb.zmax)], "solids": results, "component_sum": aggregate_characterizations(results, semantics="component_sum")}
            self._properties[key] = copy.deepcopy(report)
            reports.append(self._condition_group(report, m))
        self.verify_sources(m)
        return {"schema": "cadclaw.project_characterization.v1", "backend": "OCP", "geometry_authoritative": True, "group_count": len(rows), "solid_count": sum(r["solid_count"] for r in reports), "groups": reports, "physical_properties": "per_group_explicit_assignments_only; unavailable_or_assumed_inputs_remain_visible", "semantics": "component_sums_not_geometric_union"}

    def selected_pair_queries(self, manifest, pairs):
        from .geometry_queries import query_solid_pair
        rows = {r["id"]: r for r in self.hydrate(manifest)}
        results = []
        if len(pairs) > 32:
            raise ValueError("at most 32 explicit solid pairs")
        for a, ai, b, bi in pairs:
            sa, sb = rows[a]["shape"].Solids(), rows[b]["shape"].Solids()
            if a == b and ai == bi:
                raise ValueError("self pair is invalid")
            if any(isinstance(i, bool) or not isinstance(i, int) or i < 0 for i in (ai, bi)) or ai >= len(sa) or bi >= len(sb):
                raise ValueError("invalid solid selector")
            self.counters["query_attempts"] += 1
            result = query_solid_pair(sa[ai], sb[bi])
            ok = result["execution_status"] == "completed"
            self.counters["query_completed" if ok else "query_failed"] += 1
            results.append({"a": [a, ai], "b": [b, bi], "result": result})
        self.verify_sources(manifest)
        return results

    def prepare_review(self, manifest, *, tessellation_tol=0.5):
        from .render import prepare_step_scene
        m = validate_project_manifest(manifest)
        rows = self.hydrate(m)
        scene = prepare_step_scene(m["sources"][0]["path"], instance_shapes=[(r["id"], r["shape"]) for r in rows], use_step_colors=False, tessellation_tol=tessellation_tol)
        self.counters["tessellations"] += sum(len(r["shape"].Solids()) for r in rows)
        try:
            self.verify_sources(m)
        except Exception:
            scene.close()
            raise
        return scene

    def export_step(self, manifest, path):
        import cadquery as cq
        if Path(path).exists():
            raise FileExistsError("refusing to overwrite STEP output")
        rows = self.hydrate(manifest)
        assembly = cq.Assembly(name="cadclaw_project")
        for row in rows:
            assembly.add(row["shape"], name=row["id"])
        assembly.save(str(path))
        self.verify_sources(manifest)
        return {"schema": "cadclaw.step_interoperability.v1", "exported_occurrences": len(rows), "unsupported_metadata": ["engineering_property_status_and_provenance", "material_assignments_and_mass_distribution", "analysis_inputs_and_results", "USD_reference_composition", "USD_physics_layers"], "scope": "placed_geometry_and_occurrence_names_only", "source_geometry_modified": False}
