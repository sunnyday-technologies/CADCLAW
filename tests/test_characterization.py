"""Analytic tensor controls; native cases only import frozen tracked STEP assets."""
from copy import deepcopy
import hashlib
from io import BytesIO
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadclaw import characterization as ch

IDENTITY = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
RZ90 = [[0, -1, 0], [1, 0, 0], [0, 0, 1]]
SOURCE = {"source_ref": "authored/control.step", "source_sha256": "a"*64,
          "source_revision": "control-r1", "instance_id": "control-1"}


def material(density=1000, status="confirmed"):
    props = {} if density is None else {"density": {"value": density, "unit": "kg/m^3", "status": status,
                                                     "provenance": ["test supplied density"], "applicability": {}}}
    return {"schema": "cadclaw.engineering_material.v1", "material_id": "test-only", "revision": "1",
            "name": "Explicit test material", "properties": props}


class Shape:
    def __init__(self, dims=(2, 4, 6), center=(1, 2, 3), kind="Solid", valid=True):
        self.dims, self.center, self.kind, self.valid = dims, center, kind, valid
        self.wrapped = self
        self.touches = 0
    def ShapeType(self):
        return self.kind
    def IsNull(self):
        return False
    def copy(self):
        return deepcopy(self)
    def isValid(self):
        self.touches += 1
        return self.valid
    def exportBrep(self, stream):
        stream.write(json.dumps([self.dims, self.center, self.kind]).encode())
        return True


@pytest.fixture
def fake_native(monkeypatch):
    state = SimpleNamespace(volume=None, area=None, center=None, inertia=None, copies=[])
    def volume(shape, props, *flags):
        assert flags == (True, False, False)
        state.copies.append(shape)
        shape.touches += 1
        x, y, z = shape.dims
        mass = math.prod(shape.dims)
        tensor = [[mass*(y*y+z*z)/12, 0, 0], [0, mass*(x*x+z*z)/12, 0], [0, 0, mass*(x*x+y*y)/12]]
        values = state.center if state.center is not None else shape.center
        matrix = state.inertia if state.inertia is not None else tensor
        props.Mass = lambda: mass if state.volume is None else state.volume
        props.CentreOfMass = lambda: SimpleNamespace(X=lambda: values[0], Y=lambda: values[1], Z=lambda: values[2])
        props.MatrixOfInertia = lambda: SimpleNamespace(Value=lambda i, j: matrix[i-1][j-1])
    def area(shape, props, *flags):
        assert flags == (False, False)
        x, y, z = shape.dims
        props.Mass = lambda: 2*(x*y+x*z+y*z) if state.area is None else state.area
    monkeypatch.setattr(ch, "_load_ocp", lambda: SimpleNamespace(Properties=SimpleNamespace,
                        volume_properties=volume, surface_properties=area, version="fake-OCP"))
    return state


def characterize(shape=None, **kwargs):
    return ch.characterize_solid(shape or Shape(), source_scale_to_m=kwargs.pop("source_scale_to_m", 0.1),
                                 source_identity=kwargs.pop("source_identity", SOURCE), **kwargs)


def assert_tensor(actual, expected):
    for row, wanted in zip(actual, expected):
        assert row == pytest.approx(wanted, rel=1e-10, abs=1e-15)


def test_analytic_integrals_are_si_geometry_without_density_one_physical_default(fake_native):
    shape = Shape()
    before = deepcopy(shape.__dict__)
    result = characterize(shape)
    assert result["execution_status"] == "completed"
    assert result["volume_m3"] == pytest.approx(.048)
    assert result["area_m2"] == pytest.approx(.88)
    assert result["centroid_m"] == pytest.approx([.1, .2, .3])
    assert_tensor(result["inertia_centroid_m5"], [[.00208, 0, 0], [0, .0016, 0], [0, 0, .0008]])
    assert result["physical"]["status"] == "missing"
    assert result["physical"]["mass_kg"] is result["physical"]["center_of_mass_m"] is None
    assert shape.touches == 0 and all(value is not shape for value in fake_native.copies)
    assert shape.dims == before["dims"] and shape.center == before["center"]
    json.dumps(result, allow_nan=False)


def test_active_rotation_transforms_tensor_and_translation_only_moves_centroid(fake_native):
    angle = math.sqrt(.5)
    pose = {"rotation": [[angle, -angle, 0], [angle, angle, 0], [0, 0, 1]], "translation_m": [1, 2, 3]}
    result = characterize(placement=pose, frame="assembly")
    assert result["centroid_m"] == pytest.approx([1-.1*angle, 2+.3*angle, 3.3])
    assert_tensor(result["inertia_centroid_m5"], [[.00184, .00024, 0], [.00024, .00184, 0], [0, 0, .0008]])
    translated = characterize(placement={"rotation": IDENTITY, "translation_m": [99, -17, 3]})
    assert_tensor(translated["inertia_centroid_m5"], characterize()["inertia_centroid_m5"])
    assert result["frame"] == "assembly"


def test_material_and_distribution_are_both_required_for_density_mass(fake_native):
    raw = material(status="assumed")
    before = deepcopy(raw)
    without_distribution = characterize(material=raw)
    assert without_distribution["physical"]["mass_kg"] is None
    result = characterize(material=raw, distribution="uniform")
    physical = result["physical"]
    assert physical["status"] == "computed" and physical["assumed"]
    assert physical["mass_kg"] == pytest.approx(48)
    assert physical["center_of_mass_m"] == pytest.approx(result["centroid_m"])
    assert_tensor(physical["inertia_centroid_kg_m2"], [[2.08, 0, 0], [0, 1.6, 0], [0, 0, .8]])
    assert physical["material"]["properties"]["youngs_modulus"]["status"] == "missing"
    assert physical["density_status"] == "assumed" and raw == before


def test_override_without_distribution_reports_only_mass(fake_native):
    result = characterize(mass_override_kg=12)
    assert result["physical"]["mass_kg"] == 12
    assert result["physical"]["status"] == "partial"
    assert result["physical"]["center_of_mass_m"] is result["physical"]["inertia_centroid_kg_m2"] is None
    result = characterize(material=material(None), distribution="uniform", mass_override_kg=12)
    assert result["physical"]["mass_kg"] == 12 and result["physical"]["status"] == "computed"
    assert "density" in result["physical"]["missing"]
    assert result["physical"]["mass_basis"] == "mass_override"
    assert_tensor(result["physical"]["inertia_centroid_kg_m2"], [[.52, 0, 0], [0, .4, 0], [0, 0, .2]])


def test_property_applicability_and_override_provenance_are_preserved(fake_native):
    raw = material()
    raw["properties"]["density"]["applicability"] = {"process": "solid-stock"}
    denied = characterize(material=raw, distribution="uniform")
    assert denied["physical"]["mass_kg"] is None
    assert "density_applicability" in denied["physical"]["missing"]
    allowed = characterize(material=raw, distribution="uniform", applicability_context={"process": "solid-stock"})
    assert allowed["physical"]["mass_kg"] == pytest.approx(48)
    override = {"value": 9, "unit": "kg", "status": "confirmed", "provenance": ["fixture scale measurement"],
                "applicability": {"process": "assembled"}}
    denied = characterize(mass_override_kg=override)
    assert denied["physical"]["mass_kg"] is None and "mass_override_applicability" in denied["physical"]["missing"]
    allowed = characterize(mass_override_kg=override, applicability_context={"process": "assembled"})
    assert allowed["physical"]["mass_override"] == override and allowed["physical"]["mass_kg"] == 9


def test_missing_override_record_does_not_invalidate_valid_geometry(fake_native):
    result = characterize(mass_override_kg={"value": None, "unit": "kg", "status": "missing", "provenance": []})
    assert result["physical"]["status"] == "missing" and result["physical"]["mass_kg"] is None


@pytest.mark.parametrize("kwargs", [
    {"source_scale_to_m": 0}, {"source_scale_to_m": -1}, {"source_scale_to_m": True},
    {"source_scale_to_m": math.inf}, {"source_scale_to_m": 1e-300}, {"source_scale_to_m": 1e300},
    {"placement": {"rotation": [[2, 0, 0], [0, 1, 0], [0, 0, 1]], "translation_m": [0, 0, 0]}},
    {"placement": {"rotation": [[-1, 0, 0], [0, 1, 0], [0, 0, 1]], "translation_m": [0, 0, 0]}},
    {"placement": {"rotation": IDENTITY, "translation_m": [math.nan, 0, 0]}},
    {"placement": {"rotation": IDENTITY, "translation_m": [0, 0, 0], "scale": 2}},
    {"source_identity": {"source_sha256": "bad"}}, {"frame": ""},
])
def test_invalid_units_and_nonrigid_placement_fail_before_native(monkeypatch, kwargs):
    monkeypatch.setattr(ch, "_load_ocp", lambda: pytest.fail("invalid inputs reached native boundary"))
    result = characterize(**kwargs)
    assert result["execution_status"] == "failed" and result["error_code"] == "invalid_inputs"
    assert result["volume_m3"] is None
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("field,value", [("volume", -1), ("volume", math.inf), ("area", 0),
    ("center", [0, math.nan, 0]), ("inertia", [[1, 0, 0], [0, 1, 0], [0, 0, 4]]),
    ("inertia", [[1, 1, 0], [0, 1, 0], [0, 0, 1]])])
def test_invalid_native_integrals_never_publish_partial_metrics(fake_native, field, value):
    setattr(fake_native, field, value)
    result = characterize()
    assert result["execution_status"] == "failed"
    assert all(result[key] is None for key in ("volume_m3", "area_m2", "centroid_m", "inertia_centroid_m5"))
    assert result["cache_key"] is None
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("kwargs", [{"material": {}}, {"mass_override_kg": -1}, {"mass_override_kg": math.nan},
                                    {"distribution": "unknown"}, {"applicability_context": {"process": 3}},
                                    {"applicability_context": []},
                                    {"distribution": {"type": "uniform", "status": "confirmed", "provenance": []}}])
def test_invalid_physical_inputs_remain_separate_from_valid_geometry(fake_native, kwargs):
    result = characterize(**kwargs)
    assert result["execution_status"] == "completed" and result["volume_m3"] > 0
    assert result["physical"]["status"] == "invalid" and result["physical"]["mass_kg"] is None
    assert result["cache_key"] is None


def test_scope_validation_copy_failures_and_native_redaction(fake_native, monkeypatch):
    assert characterize(Shape(kind="Compound"))["execution_status"] == "unsupported"
    assert characterize(Shape(valid=False))["validity"]["status"] == "invalid"
    shape = Shape()
    def fail():
        raise RuntimeError("DO_NOT_EXPOSE_NATIVE_DETAIL")
    shape.copy = fail
    result = characterize(shape)
    assert result["error_code"] == "operand_copy_failed"
    assert "DO_NOT_EXPOSE_NATIVE_DETAIL" not in json.dumps(result)
    monkeypatch.setattr(ch, "_load_ocp", fail)
    assert characterize()["execution_status"] == "unavailable"


def test_identity_binds_source_geometry_material_pose_units_runtime_and_context(fake_native, monkeypatch):
    base = characterize(material=material(), distribution="uniform")
    assert base["cache_key"] == characterize(material=material(), distribution="uniform")["cache_key"]
    variants = [dict(source_identity={**SOURCE, "source_revision": "2"}), dict(material=material(1001)),
                dict(placement={"rotation": IDENTITY, "translation_m": [1, 0, 0]}),
                dict(source_scale_to_m=.01), dict(applicability_context={"process": "x"}), dict(mass_override_kg=9)]
    for changes in variants:
        kwargs = dict(material=material(), distribution="uniform")
        kwargs.update(changes)
        assert characterize(**kwargs)["cache_key"] != base["cache_key"]
    assert characterize(Shape(dims=(3, 4, 6)), material=material(), distribution="uniform")["cache_key"] != base["cache_key"]
    monkeypatch.setattr(ch.platform, "python_version", lambda: "runtime-other")
    assert characterize(material=material(), distribution="uniform")["cache_key"] != base["cache_key"]


def test_mixed_material_parallel_axis_sum_uses_mass_com_not_geometric_centroid(fake_native):
    cube = Shape(dims=(1, 1, 1), center=(0, 0, 0))
    a = characterize(cube, source_scale_to_m=1, material=material(1000), distribution="uniform")
    b = characterize(cube, source_scale_to_m=1, material=material(2000), distribution="uniform",
                     placement={"rotation": IDENTITY, "translation_m": [2, 0, 0]})
    originals = deepcopy([a, b])
    result = ch.aggregate_characterizations([a, b], semantics="declared_non_overlapping")
    assert result["volume_m3"] == 2 and result["area_m2"] == 12
    assert result["centroid_m"] == [1, 0, 0]
    assert_tensor(result["inertia_centroid_m5"], [[1/3, 0, 0], [0, 7/3, 0], [0, 0, 7/3]])
    physical = result["physical"]
    assert physical["mass_kg"] == 3000
    assert physical["center_of_mass_m"] == pytest.approx([4/3, 0, 0])
    assert_tensor(physical["inertia_centroid_kg_m2"], [[500, 0, 0], [0, 9500/3, 0], [0, 0, 9500/3]])
    assert result["coverage"]["complete_physical"] and [a, b] == originals
    assert "non_overlap_not_tested" in result["limitations"]


def test_overlapping_component_sum_is_explicit_and_never_union(fake_native):
    item = characterize()
    result = ch.aggregate_characterizations([item, item], semantics="component_sum")
    assert result["volume_m3"] == pytest.approx(2*item["volume_m3"])
    assert result["area_m2"] == pytest.approx(2*item["area_m2"])
    assert "component_sum_is_not_union" in result["limitations"]
    assert not result["coverage"]["complete_physical"]
    assert result["physical"]["mass_kg"] is None


def test_incomplete_group_preserves_every_component_without_whole_group_totals(fake_native):
    good = characterize(material=material(), distribution="uniform")
    failed = characterize(Shape(valid=False))
    result = ch.aggregate_characterizations([good, failed], semantics="component_sum")
    assert result["execution_status"] == "partial"
    assert result["volume_m3"] is result["physical"]["mass_kg"] is None
    assert result["coverage"]["geometric_completed"] == 1
    assert result["coverage"]["requested"] == 2
    assert result["components"] == [good, failed]
    override = characterize(mass_override_kg=10)
    result = ch.aggregate_characterizations([good, override], semantics="component_sum")
    assert result["physical"]["mass_kg"] == pytest.approx(58)
    assert result["physical"]["center_of_mass_m"] is None
    assert result["physical"]["missing_distribution_indices"] == [1]


@pytest.mark.parametrize("components,semantics", [([], "component_sum"), ([None], "component_sum"), ([{}], "union")])
def test_invalid_group_input_is_explicit(components, semantics):
    result = ch.aggregate_characterizations(components, semantics=semantics)
    assert result["execution_status"] == "failed" and result["error_code"] == "invalid_inputs"


def test_cross_frame_and_nonfinite_records_cannot_be_aggregated(fake_native):
    a = characterize()
    b = characterize(frame="other")
    result = ch.aggregate_characterizations([a, b], semantics="component_sum")
    assert result["execution_status"] == "partial" and result["volume_m3"] is None
    b["volume_m3"] = math.nan
    result = ch.aggregate_characterizations([a, b], semantics="component_sum")
    assert result["error_code"] == "invalid_inputs"
    json.dumps(result, allow_nan=False)


def _brep_hash(shape):
    data = BytesIO()
    assert shape.exportBrep(data)
    return hashlib.sha256(data.getvalue()).hexdigest()


@pytest.fixture
def native_plate():
    cq = pytest.importorskip("cadquery")
    path = Path(__file__).resolve().parents[1] / "examples/relative_placement/parts/plate.step"
    digest = "0318632ddd9fb62a2539837f968088a53166b454bd86b6aed38a0f43f2923aa8"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    solids = cq.importers.importStep(str(path)).vals()
    assert len(solids) == 1 and solids[0].ShapeType() == "Solid"
    yield solids[0]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


def _native_identity():
    return {"source_ref": "examples/relative_placement/parts/plate.step",
            "source_sha256": "0318632ddd9fb62a2539837f968088a53166b454bd86b6aed38a0f43f2923aa8",
            "source_revision": "tracked-fixture", "instance_id": "plate"}


def test_native_authored_plate_si_integrals_and_physical_assumption(native_plate):
    before = _brep_hash(native_plate)
    result = characterize(native_plate, source_scale_to_m=.001, material=material(), distribution="uniform",
                          source_identity=_native_identity())
    assert result["execution_status"] == "completed", result
    assert result["volume_m3"] == pytest.approx(.000144, rel=1e-9)
    assert result["area_m2"] == pytest.approx(.0336, rel=1e-9)
    assert result["centroid_m"] == pytest.approx([.005, .06, .06], abs=1e-10)
    assert_tensor(result["inertia_centroid_m5"], [[3.456e-7, 0, 0], [0, 1.74e-7, 0], [0, 0, 1.74e-7]])
    assert result["physical"]["mass_kg"] == pytest.approx(.144)
    assert _brep_hash(native_plate) == before
    json.dumps(result, allow_nan=False)


def test_native_authored_placement_matches_rigidly_transformed_shape_and_preserves_brep(native_plate):
    before = _brep_hash(native_plate)
    c = math.sqrt(.5)
    pose = {"rotation": [[c, -c, 0], [c, c, 0], [0, 0, 1]], "translation_m": [1, -2, 3]}
    result = characterize(native_plate, source_scale_to_m=.001, placement=pose, source_identity=_native_identity())
    transformed = native_plate.copy().rotate((0, 0, 0), (0, 0, 1), 45).translate((1000, -2000, 3000))
    transformed_before = _brep_hash(transformed)
    direct = characterize(transformed, source_scale_to_m=.001, source_identity=_native_identity())
    assert result["execution_status"] == direct["execution_status"] == "completed"
    assert result["centroid_m"] == pytest.approx(direct["centroid_m"], abs=1e-10)
    assert result["centroid_m"] == pytest.approx([1-.055*c, -2+.065*c, 3.06], abs=1e-10)
    assert_tensor(result["inertia_centroid_m5"], direct["inertia_centroid_m5"])
    assert result["inertia_centroid_m5"][0][1] == pytest.approx(8.58e-8, rel=1e-9)
    assert _brep_hash(native_plate) == before and _brep_hash(transformed) == transformed_before



def test_pure_conditioning_changes_material_identity_without_native_or_geometry_mutation(fake_native, monkeypatch):
    geometry = characterize()
    original = deepcopy(geometry)
    monkeypatch.setattr(ch, "_load_ocp", lambda: pytest.fail("conditioning must not load OCP"))
    a = ch.condition_physical_properties(geometry, material=material(1000), distribution="uniform")
    b = ch.condition_physical_properties(geometry, material=material(2000), distribution="uniform")
    again = ch.condition_physical_properties(a, material=material(2000), distribution="uniform")
    assert a["physical"]["mass_kg"] == pytest.approx(48)
    assert b["physical"]["mass_kg"] == pytest.approx(96)
    assert a["cache_key"] != b["cache_key"] and again["cache_key"] == b["cache_key"]
    assert geometry == original
    for key in ("volume_m3", "area_m2", "centroid_m", "inertia_centroid_m5", "frame", "validity"):
        assert a[key] == b[key] == geometry[key]
    a["centroid_m"][0] += 10
    assert geometry == original


def test_pure_group_override_applied_once_to_component_sum_with_explicit_uniform_assumption(fake_native, monkeypatch):
    a = characterize()
    b = characterize(placement={"rotation": IDENTITY, "translation_m": [2, 0, 0]})
    group = ch.aggregate_characterizations([a, b], semantics="component_sum")
    original = deepcopy(group)
    monkeypatch.setattr(ch, "_load_ocp", lambda: pytest.fail("group conditioning must be pure"))
    conditioned = ch.condition_physical_properties(group, material=material(None), distribution="uniform", mass_override_kg=12)
    physical = conditioned["physical"]
    assert physical["mass_kg"] == 12  # One occurrence override, not 12 kg per source solid.
    assert physical["center_of_mass_m"] == pytest.approx(group["centroid_m"])
    ratio = 12/group["volume_m3"]
    assert_tensor(physical["inertia_centroid_kg_m2"], [[value*ratio for value in row] for row in group["inertia_centroid_m5"]])
    assert "uniform_over_component_sum_measure" in physical["assumptions"]
    assert physical["coverage_complete"] and physical["conditioning_scope"] == "component_sum"
    assert conditioned["coverage"] == group["coverage"]  # Component evidence is not retrospectively invented.
    assert conditioned["components"] == group["components"] and group == original
    missing_distribution = ch.condition_physical_properties(group, material=material(), mass_override_kg=12)
    assert missing_distribution["physical"]["mass_kg"] == 12
    assert missing_distribution["physical"]["center_of_mass_m"] is None
    assert not missing_distribution["physical"]["coverage_complete"]


@pytest.mark.parametrize("damage", ["partial", "frame", "volume", "tensor", "union"])
def test_pure_conditioning_rejects_incomplete_or_invalid_geometric_record(fake_native, damage):
    group = ch.aggregate_characterizations([characterize()], semantics="component_sum")
    if damage == "partial":
        group["coverage"]["complete_geometry"] = False
    elif damage == "frame":
        group["frame"] = ""
    elif damage == "volume":
        group["volume_m3"] = -1
    elif damage == "tensor":
        group["inertia_centroid_m5"] = [[-1, 0, 0], [0, 1, 0], [0, 0, 1]]
    else:
        group["semantics"] = "union"
    original = deepcopy(group)
    result = ch.condition_physical_properties(group, material=material(), distribution="uniform")
    assert result["physical"]["status"] == "unsupported"
    assert result["physical"]["mass_kg"] is None and result["cache_key"] is None
    assert group == original


@pytest.mark.parametrize("malformed", [None, []])
def test_malformed_component_physical_record_is_explicit_incomplete_coverage(fake_native, malformed):
    item = characterize()
    item["physical"] = malformed
    result = ch.aggregate_characterizations([item], semantics="component_sum")
    assert result["execution_status"] == "completed" and result["volume_m3"] > 0
    assert not result["coverage"]["complete_physical"]
    assert result["physical"]["error_code"] == "invalid_component_physical"
    assert result["physical"]["invalid_component_physical_indices"] == [0]
    assert result["physical"]["mass_kg"] is None
