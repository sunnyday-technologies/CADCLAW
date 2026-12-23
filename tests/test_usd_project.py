"""USD composition controls; pxr-dependent cases are skipped without the optional runtime."""
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import sys

import pytest

from cadclaw import usd_project as usd
from cadclaw.project import validate_project_manifest


IDENTITY = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
ROTATE_Z = [[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]]


def _transform(rotation=None, translation=None):
    return {"rotation": deepcopy(rotation or IDENTITY), "translation_m": translation or [0.0, 0.0, 0.0]}


@pytest.fixture
def manifest(tmp_path):
    source = tmp_path / "authored.step"
    source.write_bytes(b"inert source reference; USD controls do not load geometry")
    return {"schema": "cadclaw.project.v1", "units": "m", "up_axis": "Z",
            "sources": [{"id": "source-one", "path": str(source.resolve()),
                         "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                         "revision": "r1", "geometry_units": "mm"}],
            "occurrences": [
                {"id": "assembly", "source_id": None, "parent_id": None, "group_index": None,
                 "transform": _transform(ROTATE_Z, [1.0, 0.0, 0.0])},
                {"id": "plate-child", "source_id": "source-one", "parent_id": "assembly",
                 "group_index": 0, "transform": _transform(translation=[0.0, 2.0, 0.0])},
                {"id": "plate-copy", "source_id": "source-one", "parent_id": None, "group_index": 0,
                 "transform": _transform(translation=[0.12345678901234566, 0.0, 0.0])}],
            "engineering_records": {"supplied": {"value": 7800.0, "unit": "kg/m3"},
                                    "assumed": {"value": 0.3, "note": "unqualified assumption"},
                                    "missing": {"value": None}},
            "analysis_references": {"analysis-1": {"status": "not_run", "extra": [True, None]}}}


@pytest.fixture
def pxr():
    pytest.importorskip("pxr", reason="optional OpenUSD runtime required")
    return usd._usd()


def test_matrix_transpose_roundtrip_and_units_without_native_runtime():
    transform = _transform(ROTATE_Z, [0.12345678901234566, -2.0, 3.0])
    rows = usd._matrix_rows(transform)
    assert rows[:3] == [[0.0, 1.0, 0.0, 0.0], [-1.0, 0.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0]]
    assert rows[3] == [0.12345678901234566, -2.0, 3.0, 1.0]
    assert usd._transform(rows) == transform


@pytest.mark.parametrize("position,value", [((0, 3), 0.1), ((3, 3), 2.0), ((0, 0), math.nan), ((3, 0), math.inf)])
def test_nonaffine_or_nonfinite_matrix_rejected_without_native_runtime(position, value):
    rows = usd._matrix_rows(_transform())
    rows[position[0]][position[1]] = value
    with pytest.raises(usd.USDProjectError):
        usd._transform(rows)


@pytest.mark.parametrize("payload", ['{"a":1,"a":2}', '{"a":NaN}', '{"a":Infinity}', 'not JSON'])
def test_bad_engineering_json_rejected_without_native_runtime(payload):
    with pytest.raises(usd.USDProjectError):
        usd._json_value(payload)


def test_missing_runtime_is_explicit(monkeypatch):
    monkeypatch.setitem(sys.modules, "pxr", None)
    with pytest.raises(usd.USDUnavailableError, match="OpenUSD Python bindings"):
        usd._usd()


@pytest.mark.parametrize("mutation", [
    lambda m: m["occurrences"][1]["transform"]["rotation"].__setitem__(0, [2.0, 0.0, 0.0]),
    lambda m: m["occurrences"][1]["transform"]["translation_m"].__setitem__(0, math.nan),
    lambda m: m["occurrences"][1].update(id="assembly"),
    lambda m: m["occurrences"][0].update(parent_id="plate-child"),
    lambda m: m["sources"][0].update(path="https://example.invalid/source.step"),
])
def test_bad_manifest_rejected_before_optional_runtime(manifest, monkeypatch, tmp_path, mutation):
    mutation(manifest)
    monkeypatch.setattr(usd, "_usd", lambda: pytest.fail("invalid manifest must not load USD"))
    with pytest.raises(ValueError):
        usd.write_project(tmp_path / "bad.usda", manifest)


def _occurrence(stage, identity):
    return next(prim for prim in stage.Traverse()
                if prim.GetAttribute("cadclaw:occurrence:id") and prim.GetAttribute("cadclaw:occurrence:id").Get() == identity)


def test_roundtrip_preserves_metadata_hierarchy_instances_and_metre_units(pxr, manifest, tmp_path):
    path = tmp_path / "project.usda"
    usd.write_project(path, manifest)
    assert path.read_text(encoding="utf-8").startswith("#usda 1.0")
    assert usd.read_project(path) == validate_project_manifest(manifest)
    stage = pxr.Usd.Stage.Open(str(path))
    assert pxr.UsdGeom.GetStageMetersPerUnit(stage) == 1.0
    assert pxr.UsdGeom.GetStageUpAxis(stage) == "Z"
    assert len(stage.GetPrimAtPath("/Project/Sources").GetChildren()) == 1
    child = _occurrence(stage, "plate-child")
    assert child.GetParent() == _occurrence(stage, "assembly")
    instance = child.GetChild("Source")
    assert instance.IsInstanceable() and instance.IsInstance()
    assert instance.GetAttribute("cadclaw:source:geometry_units").Get() == "mm"
    world = pxr.UsdGeom.XformCache().GetLocalToWorldTransform(child)
    point = world.Transform(pxr.Gf.Vec3d(0, 0, 0))
    assert list(point) == pytest.approx([-1.0, 0.0, 0.0], abs=1e-12)
    assert not any(prim.IsA(pxr.UsdGeom.Mesh) for prim in stage.Traverse())
    assert all(not prim.GetAppliedSchemas() for prim in stage.Traverse())
    assert json.dumps(usd.read_project(path), allow_nan=False)


def test_reader_uses_edited_actual_transform_and_internal_reference(pxr, manifest, tmp_path):
    second = deepcopy(manifest["sources"][0])
    second.update(id="other-revision", revision="r2")
    manifest["sources"].append(second)
    path = tmp_path / "edit.usda"
    usd.write_project(path, manifest)
    stage = pxr.Usd.Stage.Open(str(path))
    child = _occurrence(stage, "plate-child")
    replacement = _transform(translation=[0.0, 7.0, 0.0])
    matrix = pxr.Gf.Matrix4d(*[value for row in usd._matrix_rows(replacement) for value in row])
    pxr.UsdGeom.Xformable(child).GetOrderedXformOps()[0].Set(matrix)
    source = child.GetChild("Source")
    source.GetReferences().SetReferences([pxr.Sdf.Reference(primPath="/Project/Sources/" + usd._name("s_", second["id"]))])
    stage.GetRootLayer().Save()
    expected = validate_project_manifest(manifest)
    expected["occurrences"][1].update(source_id=second["id"], transform=replacement)
    assert usd.read_project(path) == expected


@pytest.mark.parametrize("kind", ["scale", "shear", "reflection", "perspective", "reset", "animation", "unit", "up_axis", "duplicate", "override", "definition_transform", "unknown_prim"])
def test_tampered_scene_is_rejected(pxr, manifest, tmp_path, kind):
    path = tmp_path / "tamper.usda"
    usd.write_project(path, manifest)
    stage = pxr.Usd.Stage.Open(str(path))
    child = _occurrence(stage, "plate-child")
    xform = pxr.UsdGeom.Xformable(child)
    if kind in {"scale", "shear", "reflection", "perspective"}:
        rows = usd._matrix_rows(_transform())
        row, col, value = {"scale": (0, 0, 2.0), "shear": (0, 1, 0.2),
                           "reflection": (0, 0, -1.0), "perspective": (0, 3, 1.0)}[kind]
        rows[row][col] = value
        xform.GetOrderedXformOps()[0].Set(pxr.Gf.Matrix4d(*[x for r in rows for x in r]))
    elif kind == "reset":
        xform.SetResetXformStack(True)
    elif kind == "animation":
        xform.GetOrderedXformOps()[0].Set(pxr.Gf.Matrix4d(1), pxr.Usd.TimeCode(1))
    elif kind == "unit":
        pxr.UsdGeom.SetStageMetersPerUnit(stage, 0.001)
    elif kind == "up_axis":
        pxr.UsdGeom.SetStageUpAxis(stage, "Y")
    elif kind == "duplicate":
        child.GetAttribute("cadclaw:occurrence:id").Set("assembly")
    elif kind == "override":
        child.GetChild("Source").GetAttribute("cadclaw:source:sha256").Set("f" * 64)
    elif kind == "definition_transform":
        definition = stage.GetPrimAtPath("/Project/Sources").GetChildren()[0]
        pxr.UsdGeom.Xformable(definition).AddTranslateOp().Set((1, 0, 0))
    elif kind == "unknown_prim":
        pxr.UsdGeom.Mesh.Define(stage, "/Project/UnmodelledGeometry")
    stage.GetRootLayer().Save()
    with pytest.raises(ValueError):
        usd.read_project(path)


@pytest.mark.parametrize("kind", ["sublayer", "reference", "payload"])
def test_external_composition_rejected_before_stage_open(pxr, manifest, tmp_path, monkeypatch, kind):
    path = tmp_path / "external.usda"
    usd.write_project(path, manifest)
    layer = pxr.Sdf.Layer.FindOrOpen(str(path))
    external = str(tmp_path / "not-authorized.usda")
    if kind == "sublayer":
        layer.subLayerPaths.append(external)
    else:
        child_path = ("/Project/Occurrences/" + usd._name("o_", "assembly")
                      + "/" + usd._name("o_", "plate-child") + "/Source")
        spec = layer.GetPrimAtPath(child_path)
        if kind == "reference":
            spec.referenceList.prependedItems = [pxr.Sdf.Reference(external)]
        else:
            spec.payloadList.prependedItems = [pxr.Sdf.Payload(external)]
    layer.Save()
    class StageForbidden:
        @staticmethod
        def Open(*args):
            pytest.fail("must reject external composition before opening the stage")
    pxr.Usd = type("FakeUsd", (), {"Stage": StageForbidden})
    monkeypatch.setattr(usd, "_usd", lambda: pxr)
    with pytest.raises(usd.USDProjectError, match="composition|reference"):
        usd.read_project(path)


def test_existing_project_is_never_overwritten(pxr, manifest, tmp_path):
    path = tmp_path / "existing.usda"
    path.write_bytes(b"preserve existing artifact")
    with pytest.raises(FileExistsError):
        usd.write_project(path, manifest)
    assert path.read_bytes() == b"preserve existing artifact"
