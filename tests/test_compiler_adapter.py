"""Pure mapping and inert geometry qualification controls; no native jobs."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import json
import math
import subprocess
import sys

import pytest

from cadclaw import compiler_adapter as adapter
from cadclaw.project import IDENTITY, world_placements

PATH = str(Path(__file__).resolve().parent / "unread-authored.step")
SHA = "a"*64


def instance(oid="part", *, path=PATH, source_ref="authored.step"):
    return {"id": oid, "role": "authored", "source_ref": source_ref, "resolved_path": path,
            "exists": True, "transform": {"translate_mm": [0.,0.,0.], "rotate_deg": [0.,0.,0.],
                "scale": 1., "source_origin_mm": [0.,0.,0.]},
            "color_label": None, "connector_metadata": "not_checked"}


def project(items=None, *, count=1, digest=SHA, revisions=None):
    items = [instance()] if items is None else items
    paths = {i["resolved_path"] for i in items}
    return adapter.compiler_project(items, {p:digest for p in paths}, {p:count for p in paths},
                                    source_revisions=revisions)


def test_all_groups_expanded_including_singleton_and_original_metadata_retained():
    m, mapping = project()
    assert len(m["occurrences"]) == 2
    root, child = m["occurrences"]
    assert root == {"id":"part", "source_id":None, "parent_id":None,
                    "group_index":None, "transform": IDENTITY}
    assert child["parent_id"] == "part" and child["transform"] == IDENTITY
    assert child["group_index"] == 0
    row = mapping["instances"][0]
    assert row["instance_id"] == "part" and row["role"] == "authored"
    assert row["source_ref"] == "authored.step" and row["transform"] == instance()["transform"]
    assert row["children"] == [{"instance_id":child["id"], "group_index":0}]
    assert mapping["sources"][0]["revision_origin"] == "source_sha256"
    assert m["sources"][0]["revision"] == "sha256:"+SHA
    assert mapping["group_indices_are_persistent_topology_ids"] is False


def test_multiple_occurrences_share_sources_but_have_all_distinct_children():
    m, mapping = project([instance("a"), instance("b")], count=3)
    assert len(m["sources"]) == 1 and len(m["occurrences"]) == 8
    assert len({o["id"] for o in m["occurrences"]}) == 8
    assert mapping["counts"] == {"compiler_instances":2, "source_groups":3, "geometric_occurrences":6, "canonical_occurrences":8}
    assert all(len(row["children"]) == 3 for row in mapping["instances"])


def test_source_and_child_ids_stable_across_bytes_revision_and_instance_order():
    a, am = project([instance("b"), instance("a")], count=2)
    b, bm = project([instance("a"), instance("b")], count=2, digest="b"*64,
                    revisions={PATH:"native-author-rev"})
    assert [o["id"] for o in a["occurrences"]] == [o["id"] for o in b["occurrences"]]
    assert a["sources"][0]["id"] == b["sources"][0]["id"]
    assert bm["sources"][0]["revision_origin"] == "supplied"
    assert a["sources"][0]["sha256"] != b["sources"][0]["sha256"]
    assert am["instances"] == bm["instances"]


def test_transform_matches_existing_compiler_math_with_origin_and_all_axes():
    from cadclaw.assembly_compiler import _apply_transform_to_point
    from cadclaw.assembly_spec import Transform
    i = instance()
    i["transform"] = {"translate_mm":[11.,-22.,33.], "rotate_deg":[23.,47.,-61.],
                                      "scale":1., "source_origin_mm":[4.,5.,6.]}
    m, _ = project([i], count=2)
    poses = world_placements(m)
    for point in ([0.,0.,0.], [1.,2.,3.], [-7.,8.,9.]):
        expected = [v*.001 for v in _apply_transform_to_point(point, Transform(**i["transform"]))]
        for pose in poses.values():
            actual = [pose["translation_m"][k]+sum(pose["rotation"][k][j]*point[j]*.001 for j in range(3)) for k in range(3)]
            assert actual == pytest.approx(expected, abs=1e-14)


def test_mapping_detached_finite_and_source_aliases_explicit():
    items = [instance("a"), instance("b", source_ref="different-ref")]
    saved = deepcopy(items)
    m, mapping = project(items)
    assert len(m["sources"]) == 2 and m["sources"][0]["id"] != m["sources"][1]["id"]
    mapping["instances"][0]["transform"]["translate_mm"][0] = 9
    assert items == saved
    json.dumps(m, allow_nan=False)


@pytest.mark.parametrize("mutation", ["duplicate", "bad_id", "reserved", "missing_field", "extra_field", "missing_source",
    "relative", "remote", "parent_path", "bool_vector", "nonfinite", "scale", "bool_scale", "empty_ref", "generated",
    "ambiguous_ref"])
def test_invalid_instances_rejected_without_native_work(mutation):
    items = [instance()]
    i=items[0]
    if mutation == "duplicate":
        items.append(deepcopy(i))
    if mutation == "bad_id":
        i["id"] = "contains/slash"
    if mutation == "reserved":
        i["id"] = "cg_reserved"
    if mutation == "missing_field":
        del i["role"]
    if mutation == "extra_field":
        i["extra"] = 1
    if mutation == "missing_source":
        i["exists"] = False
    if mutation == "relative":
        i["resolved_path"] = "relative.step"
    if mutation == "remote":
        i["resolved_path"] = "https://invalid.example/part.step"
    if mutation == "parent_path":
        i["resolved_path"] = str(Path(PATH).parent / ".." / "part.step")
    if mutation == "bool_vector":
        i["transform"]["translate_mm"][0] = True
    if mutation == "nonfinite":
        i["transform"]["rotate_deg"][0] = float("nan")
    if mutation == "scale":
        i["transform"]["scale"] = .5
    if mutation == "bool_scale":
        i["transform"]["scale"] = True
    if mutation == "empty_ref":
        i["source_ref"] = " "
    if mutation == "generated":
        i["source_ref"] = "generated:stand-in"
    if mutation == "ambiguous_ref":
        items.append(instance("b",path=str(Path(PATH).with_name("different.step"))))
    with pytest.raises(ValueError):
        project(items)


@pytest.mark.parametrize("value", [0, -1, True, 257, 1.5, "1"])
def test_group_count_rejected(value):
    with pytest.raises(ValueError):
        project(count=value)


@pytest.mark.parametrize("hashes,counts,revisions", [({}, {PATH:1}, None), ({PATH:"bad"},{PATH:1},None),
    ({PATH:SHA},{},None), ({PATH:SHA},{PATH:1},[]), ({PATH:SHA},{PATH:1},{PATH:""}),
    ({PATH:SHA},{PATH:1},{"relative.step":"r"})])
def test_invalid_source_maps(hashes,counts,revisions):
    with pytest.raises(ValueError):
        adapter.compiler_project([instance()],hashes,counts,source_revisions=revisions)


def test_canonical_occurrence_limit_fails_before_child_allocation(monkeypatch):
    def forbidden(*_): pytest.fail("child allocation must follow total-count admission")
    monkeypatch.setattr(adapter,"_child_id",forbidden)
    with pytest.raises(ValueError):
        project([instance(str(i)) for i in range(9)],count=256)


def test_child_collision_is_rejected_even_if_hash_function_collides(monkeypatch):
    monkeypatch.setattr(adapter,"_child_id",lambda _id,_index:"same")
    with pytest.raises(ValueError):
        project(count=2)


class Shape:
    def __init__(self, token="solid", *, value=1., kind="Solid", children=(), copies=0):
        self.token,self.value,self.kind,self.children,self.copies = token,value,kind,list(children),copies
    def copy(self):
        other=deepcopy(self)
        def copied(shape):
            shape.copies += 1
            for child in shape.children:
                copied(child)
        copied(other)
        return other
    def ShapeType(self): return self.kind
    def __iter__(self): return iter(self.children)
    def Solids(self):
        def leaves(shape):
            if shape.kind == "Solid":
                yield shape
            else:
                for child in shape.children:
                    yield from leaves(child)
        unique={}
        for shape in leaves(self):
            unique.setdefault(shape.token,shape)
        return list(unique.values())
    def BoundingBox(self): return SimpleNamespace(xmin=0.,ymin=0.,zmin=0.,xmax=1.,ymax=1.,zmax=1.)


def metrics(shape):
    assert shape.copies > 0  # Qualification never traverses native-owned originals.
    return {"volume_m3":shape.value, "area_m2":6*shape.value, "centroid_m":[shape.value,0.,0.],
            "bounds_m":[0.,0.,0.,shape.value,1.,1.],
            "inertia_centroid_m5":[[shape.value,0.,0.],[0.,shape.value,0.],[0.,0.,shape.value]]}


class Context:
    def __init__(self, flat, *, fail_at=None):
        self.snapshots={PATH:SHA}
        self.prototypes={(SHA,"cadquery.importers.importStep:default"):tuple(flat)}
        self.calls=0
        self.fail_at=fail_at
    def validate(self):
        self.calls += 1
        if self.calls == self.fail_at:
            raise RuntimeError("PRIVATE ERROR DO NOT ECHO")


class Session:
    def __init__(self, groups):
        self.groups=groups
        self.calls=[]
        self.action=None
    def _groups(self, source):
        self.calls.append(deepcopy(source))
        if self.action:
            self.action()
        return self.groups


def qualify(monkeypatch, flat=None, groups=None, context=None, session=None):
    flat=[Shape()] if flat is None else flat
    context=Context(flat) if context is None else context
    session=Session([("g0",Shape())] if groups is None else groups) if session is None else session
    monkeypatch.setattr(adapter,"_solid_metrics",metrics)
    return adapter.qualify_source_groups([instance()],context,session),context,session


def test_multiple_groups_per_source_match_full_flat_import_in_reordered_bijection(monkeypatch):
    a,b=Shape("a",value=1.),Shape("b",value=2.)
    result,_,session=qualify(monkeypatch,[a,b],[("second",b),("first",a)])
    assert result["execution_status"] == "completed" and result["group_counts"] == {PATH:2}
    row=result["sources"][0]
    assert row["flat_solids"] == row["xcaf_solids"] == len(row["matches"]) == 2
    assert row["matches"] == [{"flat_index":0,"group_index":1,"solid_index":0},
                              {"flat_index":1,"group_index":0,"solid_index":0}]
    assert row["maximum_absolute_residuals"] == {key:0. for key in adapter.TOLERANCES}
    assert len(session.calls) == 1 and a.copies == b.copies == 0
    assert result["not_attempted_source_paths"] == []


def test_selectors_follow_actual_group_solid_order_not_reverse_tree_walk(monkeypatch):
    a,b=Shape("a",value=1.),Shape("b",value=2.)
    result,_,_=qualify(monkeypatch,[a,b],[("group",Shape(kind="Compound",children=[a,b]))])
    assert result["sources"][0]["matches"] == [{"flat_index":0,"group_index":0,"solid_index":0},
                                               {"flat_index":1,"group_index":0,"solid_index":1}]


def test_equal_metric_coincident_occurrences_remain_two_matches(monkeypatch):
    a,b=Shape("a"),Shape("b")
    result,_,_=qualify(monkeypatch,[a,b],[("one",a),("two",b)])
    assert result["execution_status"] == "completed"
    matches=result["sources"][0]["matches"]
    assert len(matches) == 2 and len({m["flat_index"] for m in matches}) == 2
    assert len({m["group_index"] for m in matches}) == 2


def test_topology_duplicates_that_project_would_drop_are_unsupported(monkeypatch):
    a=Shape("same")
    result,_,_=qualify(monkeypatch,[a,a],[("group",Shape(kind="Compound",children=[a,a]))])
    assert result["execution_status"] == "unsupported"
    assert result["error_code"] == "group_solid_enumeration_unsupported"


@pytest.mark.parametrize("kind",["Shell","Face","Wire","Edge","Vertex"])
@pytest.mark.parametrize("side",["flat","group"])
def test_free_non_solid_geometry_never_disappears(kind,side,monkeypatch):
    bad=Shape(kind="Compound",children=[Shape(),Shape(kind=kind)])
    result,_,_=qualify(monkeypatch,flat=[bad] if side=="flat" else None,
                      groups=[("group",bad)] if side=="group" else None)
    assert result["execution_status"] == "unsupported" and result["error_code"] == "non_solid_source_geometry"
    assert result["group_counts"] == {}


def test_empty_group_is_unsupported(monkeypatch):
    result,_,_=qualify(monkeypatch,groups=[("empty",Shape(kind="Compound"))])
    assert result["execution_status"] == "unsupported" and result["error_code"] == "empty_source_container"


@pytest.mark.parametrize("case",["count","values","nonfinite"])
def test_mismatch_and_malformed_metrics_do_not_qualify(case,monkeypatch):
    groups=[("one",Shape())]
    if case=="count":
        groups.append(("two",Shape("other")))
    if case=="values":
        groups=[("one",Shape(value=2.))]
    if case=="nonfinite":
        groups=[("one",Shape(value=float("nan")))]
    result,_,_=qualify(monkeypatch,groups=groups)
    assert result["execution_status"] != "completed" and result["group_counts"] == {}
    assert result["sources"][0]["coverage_complete"] is False


def test_solid_limit_stops_before_metrics(monkeypatch):
    flat=[Shape(str(i)) for i in range(257)]
    result,_,_=qualify(monkeypatch,flat=flat)
    assert result["execution_status"] == "unsupported" and result["error_code"] == "source_solid_limit"


def test_bijection_uses_augmenting_paths_not_greedy_first_match(monkeypatch):
    monkeypatch.setattr(adapter,"_compatible",lambda a,b: b in ({0,1} if a==0 else {0}))
    assert adapter._bijection([0,1],[0,1]) == [(0,1),(1,0)]


def test_frozen_metric_tolerances_and_boundary_controls():
    a=metrics(Shape(copies=1))
    b=deepcopy(a)
    b["centroid_m"][1]=.5e-8
    assert adapter._compatible(a,b)
    b["centroid_m"][1]=2e-8
    assert not adapter._compatible(a,b)
    b=deepcopy(a)
    b["inertia_centroid_m5"][0][1]=.5e-18
    assert adapter._compatible(a,b)
    b["inertia_centroid_m5"][0][1]=2e-18
    assert not adapter._compatible(a,b)
    assert adapter.TOLERANCES["volume_m3"] == {"relative":1e-8,"absolute":0.}


@pytest.mark.parametrize("fail_at",[1,2,3])
def test_source_drift_at_each_validation_boundary_is_not_accepted(fail_at,monkeypatch):
    result,context,session=qualify(monkeypatch,context=Context([Shape()],fail_at=fail_at))
    assert result["execution_status"] == "failed"
    assert "PRIVATE" not in json.dumps(result)
    if fail_at==1:
        assert not session.calls
    if fail_at==3:
        assert result["group_counts"] == {}


def test_snapshot_map_mutation_during_group_import_is_drift(monkeypatch):
    context=Context([Shape()])
    session=Session([("one",Shape())])
    session.action=lambda: context.snapshots.update({PATH:"b"*64})
    result,_,_=qualify(monkeypatch,context=context,session=session)
    assert result["execution_status"] == "failed" and result["error_code"] == "source_snapshot_changed"


def test_missing_captured_prototype_never_reimports_flat_geometry(monkeypatch):
    context=Context([Shape()])
    context.prototypes={}
    result,_,session=qualify(monkeypatch,context=context)
    assert result["execution_status"] == "unsupported"
    assert result["error_code"] == "captured_flat_prototype_unavailable" and not session.calls


def test_group_import_exception_redacted_and_final_source_check_runs(monkeypatch):
    session=Session([])
    def fail(): raise RuntimeError("PRIVATE ERROR DO NOT ECHO")
    session.action=fail
    result,context,_=qualify(monkeypatch,session=session)
    assert result["execution_status"] == "failed" and context.calls == 3
    assert "PRIVATE" not in json.dumps(result)


def test_native_metric_adapter_uses_guarded_primitive_without_native_import(monkeypatch):
    import cadclaw.characterization as characterization
    calls=[]
    def fake(solid,**kwargs):
        calls.append(kwargs)
        return {"execution_status":"completed", **metrics(solid)}
    monkeypatch.setattr(characterization,"characterize_solid",fake)
    measured=adapter._solid_metrics(Shape(copies=1))
    assert calls == [{"source_scale_to_m":.001}]
    assert measured["bounds_m"] == [0.,0.,0.,.001,.001,.001]


def test_module_import_is_native_dependency_free():
    root=str(Path(__file__).resolve().parents[1])
    code=("import sys;sys.path.insert(0,"+repr(root)+");import cadclaw.compiler_adapter;"
          "assert not any(k.split('.')[0] in {'OCP','cadquery','vtk','pxr','usd_brep'} for k in sys.modules)")
    result=subprocess.run([sys.executable,"-I","-c",code],capture_output=True,text=True,timeout=30)
    assert result.returncode == 0,result.stderr


def test_nonzero_admitted_residuals_remain_inspectable(monkeypatch):
    result,_,_=qualify(monkeypatch,groups=[("close",Shape(value=1.+1e-10))])
    assert result["execution_status"] == "completed"
    residuals=result["sources"][0]["maximum_absolute_residuals"]
    assert residuals["volume_m3"] == pytest.approx(1e-10,abs=1e-16)
    assert residuals["area_m2"] == pytest.approx(6e-10,abs=1e-15)
    assert all(value >= 0 and math.isfinite(value) for value in residuals.values())
