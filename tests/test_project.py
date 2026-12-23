"""Shared composition contracts; native controls reuse frozen authored STEP."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest
from cadclaw.project import (IDENTITY, ProjectSession, compose_placements, content_hash,
                             validate_placement, validate_project_manifest, world_placements)
ROOT = Path(__file__).resolve().parents[1]
PLATE = ROOT / "examples/relative_placement/parts/plate.step"
SHA = "0318632ddd9fb62a2539837f968088a53166b454bd86b6aed38a0f43f2923aa8"


def manifest():
    return {"schema": "cadclaw.project.v1", "units": "m", "up_axis": "Z",
            "sources": [{"id": "plate", "path": str(PLATE), "sha256": SHA,
                         "revision": "authored-control-v1", "geometry_units": "mm"}],
            "occurrences": [{"id": "p1", "source_id": "plate", "parent_id": None,
                             "group_index": 0, "transform": deepcopy(IDENTITY)}]}


def test_canonical_defaults_detached_and_finite():
    src = manifest()
    normalized = validate_project_manifest(src)
    assert normalized["engineering_records"] == normalized["analysis_references"] == {}
    normalized["occurrences"][0]["transform"]["translation_m"][0] = 7
    assert src["occurrences"][0]["transform"]["translation_m"][0] == 0
    src["engineering_records"] = {"bad": float("nan")}
    with pytest.raises(ValueError):
        validate_project_manifest(src)


@pytest.mark.parametrize("field,value", [("units", "mm"), ("up_axis", "Y"), ("schema", "unknown"), ("sources", []), ("occurrences", [])])
def test_invalid_project_header(field, value):
    m = manifest(); m[field] = value
    with pytest.raises(ValueError): validate_project_manifest(m)


@pytest.mark.parametrize("rotation", [[[1,0,0],[0,1,0],[0,0,-1]], [[2,0,0],[0,1,0],[0,0,1]], [[1,.1,0],[0,1,0],[0,0,1]]])
def test_no_reflection_scale_or_shear(rotation):
    with pytest.raises(ValueError):
        validate_placement({"rotation": rotation, "translation_m": [0,0,0]})


def test_nested_active_rotations_and_si_translation():
    m = manifest()
    m["occurrences"].append({"id": "root", "source_id": None, "parent_id": None, "group_index": None,
                             "transform": {"rotation": [[0,-1,0],[1,0,0],[0,0,1]], "translation_m": [1,2,3]}})
    m["occurrences"][0]["parent_id"] = "root"
    m["occurrences"][0]["transform"]["translation_m"] = [4,5,6]
    world = world_placements(m)["p1"]
    assert world["translation_m"] == [-4,6,9]
    assert world["rotation"] == [[0,-1,0],[1,0,0],[0,0,1]]


@pytest.mark.parametrize("mutation", ["cycle", "unknown_parent", "duplicate", "unknown_source", "negative_group", "bool_group", "remote_source", "missing_hash"])
def test_identity_and_hierarchy_validation(mutation):
    m = manifest(); o = m["occurrences"][0]
    if mutation == "cycle": o["parent_id"] = "p1"
    if mutation == "unknown_parent": o["parent_id"] = "other"
    if mutation == "duplicate": m["occurrences"].append(deepcopy(o))
    if mutation == "unknown_source": o["source_id"] = "other"
    if mutation == "negative_group": o["group_index"] = -1
    if mutation == "bool_group": o["group_index"] = True
    if mutation == "remote_source": m["sources"][0]["path"] = "https://example.invalid/part.step"
    if mutation == "missing_hash": m["sources"][0]["sha256"] = "missing"
    with pytest.raises(ValueError): validate_project_manifest(m)


def test_content_hash_changes_with_material_and_placement():
    a = manifest(); b = deepcopy(a); b["engineering_records"] = {"density": {"status": "missing"}}
    c = deepcopy(a); c["occurrences"][0]["transform"]["translation_m"][0] = .02
    assert len({content_hash(x) for x in (a,b,c)}) == 3


def test_native_shared_import_reuse_copies_and_source_drift(tmp_path):
    pytest.importorskip("cadquery")
    assert hashlib.sha256(PLATE.read_bytes()).hexdigest() == SHA
    session = ProjectSession(); m = manifest()
    one = session.hydrate(m); two = session.hydrate(m)
    assert len(one) == 1
    assert session.counters["imports_completed"] == 1
    assert session.counters["source_cache_hits"] == 1
    assert one[0]["shape"] is not two[0]["shape"]
    bbox = one[0]["shape"].BoundingBox()
    moved = deepcopy(m); moved["occurrences"][0]["transform"]["translation_m"][0] = .012
    shifted = session.hydrate(moved)[0]["shape"].BoundingBox()
    assert shifted.xmin - bbox.xmin == pytest.approx(12)
    assert one[0]["shape"].BoundingBox().xmin == bbox.xmin
    assert session.counters["imports_completed"] == 1
    bad = deepcopy(m); bad["sources"][0]["sha256"] = "0" * 64
    with pytest.raises(ValueError): session.hydrate(bad)
    assert hashlib.sha256(PLATE.read_bytes()).hexdigest() == SHA


def test_step_export_retains_geometry_and_declares_metadata_loss(tmp_path):
    cq = pytest.importorskip("cadquery")
    session = ProjectSession(); m = manifest()
    dest = tmp_path / "roundtrip.step"
    report = session.export_step(m, dest)
    imported = cq.importers.importStep(str(dest)).val()
    assert imported.Volume() == pytest.approx(10 * 120 * 120, rel=1e-9)
    assert report["exported_occurrences"] == 1
    assert "analysis_inputs_and_results" in report["unsupported_metadata"]
    with pytest.raises(FileExistsError): session.export_step(m, dest)


@pytest.mark.parametrize("operation", ["characterize", "query", "tessellate", "export"])
def test_source_drift_during_native_action_rejected_at_completion(tmp_path, monkeypatch, operation):
    """Fake native adapters mutate only a temporary source after hydration.

    A completed measurement/render/export must not make a stale source identity
    acceptable. Native imports are replaced before the public method is called.
    """
    import sys
    from types import SimpleNamespace

    source = tmp_path / "temporary-authored-source.step"
    source.write_bytes(b"inert authored-source fixture; never imported as CAD")
    m = manifest()
    m["sources"][0].update(path=str(source.resolve()), sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    second = deepcopy(m["occurrences"][0])
    second["id"] = "p2"
    m["occurrences"].append(second)
    manifest_before = content_hash(m)
    session, events = ProjectSession(), []

    class Shape:
        def Solids(self):
            return [self]
        def BoundingBox(self):
            return SimpleNamespace(xmin=0, ymin=0, zmin=0, xmax=1, ymax=2, zmax=3)

    rows = [{"id": identity, "source_id": "plate", "source_sha256": m["sources"][0]["sha256"],
             "source_revision": "authored-control-v1", "group_index": 0,
             "source_name": "fake-authored-group", "placement": deepcopy(IDENTITY), "shape": Shape()}
            for identity in ("p1", "p2")]
    def hydrate(value):
        session.verify_sources(value)  # Prove the source was valid before the action.
        events.append("hydrated")
        return rows
    monkeypatch.setattr(session, "hydrate", hydrate)

    def drift():
        events.append("native_action")
        source.write_bytes(b"changed while the fake native action was running")
    def characterize(*args, **kwargs):
        drift()
        return {"execution_status": "completed"}
    def query(*args, **kwargs):
        drift()
        return {"execution_status": "completed", "relation": "separated"}
    class Scene:
        def close(self):
            events.append("scene_closed")
    def tessellate(*args, **kwargs):
        drift()
        return Scene()
    class Assembly:
        def __init__(self, **kwargs):
            pass
        def add(self, *args, **kwargs):
            pass
        def save(self, path):
            Path(path).write_bytes(b"inert fake export; no CAD generated")
            drift()

    monkeypatch.setitem(sys.modules, "cadclaw.characterization", SimpleNamespace(
        characterize_solid=characterize, aggregate_characterizations=lambda *args, **kwargs: {"execution_status": "completed"},
        condition_physical_properties=lambda result, **kwargs: result))
    monkeypatch.setitem(sys.modules, "cadclaw.geometry_queries", SimpleNamespace(query_solid_pair=query))
    monkeypatch.setitem(sys.modules, "cadclaw.render", SimpleNamespace(prepare_step_scene=tessellate))
    monkeypatch.setitem(sys.modules, "cadquery", SimpleNamespace(Assembly=Assembly))
    actions = {"characterize": lambda: session.characterize(m),
               "query": lambda: session.selected_pair_queries(m, [("p1", 0, "p2", 0)]),
               "tessellate": lambda: session.prepare_review(m),
               "export": lambda: session.export_step(m, tmp_path / "not-accepted.step")}
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        actions[operation]()
    assert events[0] == "hydrated" and "native_action" in events
    assert content_hash(m) == manifest_before  # Failure never rewrites the bound identity.
    assert hashlib.sha256(source.read_bytes()).hexdigest() != m["sources"][0]["sha256"]
    if operation == "tessellate":
        assert events.count("scene_closed") == 1
    if operation == "query":
        assert session.counters["query_attempts"] == session.counters["query_completed"] == 1
    if operation == "characterize":
        assert session.counters["property_attempts"] == session.counters["property_completed"] == 2



def test_native_material_changes_recondition_cached_geometry_without_reimport():
    pytest.importorskip("cadquery")
    from cadclaw.engineering_materials import normalize_material_record

    before = hashlib.sha256(PLATE.read_bytes()).hexdigest()
    assert before == SHA
    def assumed(value, unit=None):
        item = dict(value=value, status="assumed", provenance=["Synthetic cache control"])
        if unit:
            item.update(unit=unit, applicability={})
        return item

    material = normalize_material_record({
        "schema": "cadclaw.engineering_material.v1", "material_id": "illustrative-isotropic",
        "revision": "1", "name": "Synthetic cache control",
        "properties": {"density": assumed(1200., "kg/m^3"),
                       "youngs_modulus": assumed(2e9, "Pa"),
                       "poisson_ratio": assumed(.35, "1"), "yield_strength": assumed(30e6, "Pa")},
        "metadata": {"process": assumed("homogeneous_continuum_idealization"),
                     "grade": assumed("no_actual_grade_assigned"), "anisotropy": assumed("isotropic")},
    })
    m = manifest()
    m["engineering_records"] = {
        "materials": [material],
        "assignments": [{"schema": "cadclaw.engineering_material_assignment.v1",
                         "assignment_id": "plate-illustrative", "material_id": material["material_id"],
                         "material_revision": material["revision"], "scope": "occurrence",
                         "source_ref": "plate", "source_sha256": SHA,
                         "source_revision": "authored-control-v1", "instance_id": "p1",
                         "applicability_context": {}}],
        "distributions": {"p1": "uniform"},
    }
    session = ProjectSession()
    first = session.characterize(m)["groups"][0]
    first_geometry = deepcopy(first["solids"])
    attempts = session.counters["property_attempts"]
    assert attempts == first["solid_count"] == 1
    physical = first["component_sum"]["physical"]
    assert physical["status"] == "computed" and physical["assumed"]
    assert physical["mass_kg"] == pytest.approx(first["component_sum"]["volume_m3"] * 1200.0)

    denser = deepcopy(m)
    denser["engineering_records"]["materials"][0]["properties"]["density"]["value"] = 2400.0
    second = session.characterize(denser)["groups"][0]
    assert second["component_sum"]["physical"]["mass_kg"] == pytest.approx(2 * physical["mass_kg"])
    assert second["component_sum"]["cache_key"] != first["component_sum"]["cache_key"]
    assert second["solids"] == first_geometry

    no_distribution = deepcopy(denser)
    no_distribution["engineering_records"]["distributions"] = {}
    third = session.characterize(no_distribution)["groups"][0]
    assert third["component_sum"]["physical"]["mass_kg"] is None
    assert third["component_sum"]["physical"]["center_of_mass_m"] is None
    assert not third["component_sum"]["physical"]["coverage_complete"]

    overridden = deepcopy(denser)
    overridden["engineering_records"]["assignments"][0]["mass_override"] = {
        "value": 0.75, "unit": "kg", "status": "assumed",
        "provenance": ["explicit numerical control; not measured authored-part mass"], "applicability": {}}
    fourth = session.characterize(overridden)["groups"][0]
    override = fourth["component_sum"]["physical"]
    assert override["mass_kg"] == pytest.approx(0.75)
    assert override["mass_basis"] == "mass_override" and override["conditioning_scope"] == "component_sum"
    assert "group_mass_override_applies_once" in override["assumptions"]
    # The group override conditions the sum only; cached constituent geometry
    # retains missing physical mass instead of copying the override onto solids.
    assert fourth["solids"] == first_geometry
    assert all(solid["physical"]["mass_kg"] is None for solid in fourth["solids"])

    assert session.counters["imports_completed"] == 1
    assert session.counters["source_cache_hits"] == 3
    assert session.counters["property_attempts"] == attempts
    assert session.counters["property_cache_hits"] == 3
    assert first["component_sum"]["physical"] == physical
    assert hashlib.sha256(PLATE.read_bytes()).hexdigest() == before
