"""Pure record/adaptor controls; fixture numbers are synthetic, not material claims."""
from copy import deepcopy
import math
import pytest

from cadclaw.engineering_materials import (
    normalize_material_record, normalize_material_assignment, resolve_material_assignment,
    fea_material_adapter_readiness, to_fea_material,
)


def prop(value, unit, status="confirmed", **kwargs):
    return {"value": value, "unit": unit, "status": status, "provenance": ["synthetic unit control"],
            "applicability": {}, **kwargs}


def record():
    return {"schema": "cadclaw.engineering_material.v1", "material_id": "synthetic", "revision": "r1",
            "name": "synthetic unit fixture", "properties": {
                "youngs_modulus": prop(1e9, "Pa"), "poisson_ratio": prop(0.25, "1"),
                "density": prop(1000, "kg/m^3"), "yield_strength": prop(1e6, "Pa")},
            "metadata": {"anisotropy": {"value": "isotropic", "status": "confirmed",
                                         "provenance": ["synthetic unit control"]}}}


def assignment(scope="source", **kwargs):
    return {"schema": "cadclaw.engineering_material_assignment.v1", "assignment_id": scope,
            "material_id": "synthetic", "material_revision": "r1", "scope": scope,
            "source_ref": "authored", "source_sha256": "a" * 64, "source_revision": "s1",
            "instance_id": "part1" if scope == "occurrence" else None, **kwargs}


def resolve(assignments, **kwargs):
    return resolve_material_assignment([record()], assignments, source_ref="authored",
        source_sha256=kwargs.get("sha", "a" * 64), source_revision=kwargs.get("revision", "s1"), instance_id="part1")


def test_missing_remains_missing_and_normalization_copies_input():
    raw = record()
    del raw["properties"]["density"]
    result = normalize_material_record(raw)
    assert result["properties"]["density"] == {"value": None, "unit": "kg/m^3", "status": "missing",
                                                "provenance": [], "applicability": {}}
    assert result["metadata"]["grade"]["status"] == "missing"
    raw["properties"]["youngs_modulus"]["value"] = 2
    assert result["properties"]["youngs_modulus"]["value"] == 1e9


@pytest.mark.parametrize("value", [math.nan, math.inf, -1, 0, True, "1000"])
def test_invalid_numeric_properties_rejected(value):
    raw = record()
    raw["properties"]["density"]["value"] = value
    with pytest.raises(ValueError):
        normalize_material_record(raw)


@pytest.mark.parametrize("change", [
    {"unit": "g/cm^3"}, {"status": "missing"}, {"status": "verified"}, {"provenance": []},
    {"applicability": {"process": 123}}, {"value": None},
])
def test_evidence_is_not_inferred_or_silently_converted(change):
    raw = record()
    raw["properties"]["density"].update(change)
    with pytest.raises(ValueError):
        normalize_material_record(raw)


@pytest.mark.parametrize("value", [-1, 0.5, 2])
def test_scalar_poisson_range(value):
    raw = record()
    raw["properties"]["poisson_ratio"]["value"] = value
    with pytest.raises(ValueError, match="invalid_poisson_ratio"):
        normalize_material_record(raw)


def test_visual_material_is_not_an_engineering_property():
    raw = record()
    raw["base_color"] = [1, 0, 0]
    with pytest.raises(ValueError, match="invalid_material_record"):
        normalize_material_record(raw)


def test_occurrence_override_and_exact_source_revision_binding():
    result = resolve([assignment(), assignment("occurrence", mass_override=prop(2, "kg"))])
    assert result["assignment"]["scope"] == "occurrence"
    assert result["assignment"]["mass_override"]["value"] == 2
    assert resolve([assignment()], sha="b" * 64)["status"] == "missing"
    assert resolve([assignment()], revision="s2")["status"] == "missing"


def test_ambiguity_and_unknown_revision_rejected():
    with pytest.raises(ValueError, match="ambiguous_material_assignment"):
        resolve([assignment(), assignment(assignment_id="other")])
    with pytest.raises(ValueError, match="unknown_material_revision"):
        resolve([assignment(material_revision="missing")])
    with pytest.raises(ValueError, match="duplicate_material_revision"):
        resolve_material_assignment([record(), record()], [], source_ref="authored",
                                  source_sha256="a" * 64, source_revision="s1")


def test_occurrence_scope_requires_stable_instance_identity():
    with pytest.raises(ValueError, match="invalid_assignment_scope"):
        normalize_material_assignment(assignment("occurrence", instance_id=None))


def test_existing_material_adapter_preserves_values_and_derives_only_isotropic_shear():
    from cadclaw.fea import Material
    result = to_fea_material(record())
    assert isinstance(result, Material)
    assert (result.E, result.nu, result.rho, result.fy) == (1e9, 0.25, 1000, 1e6)
    assert result.name == "synthetic@r1" and result.shear_modulus == 4e8


def test_adapter_missing_density_is_not_replaced_by_mass_override_or_default():
    raw = record()
    del raw["properties"]["density"]
    assert fea_material_adapter_readiness(raw)["blockers"] == ["density"]
    with pytest.raises(ValueError, match="material_not_ready_for_fea_adapter"):
        to_fea_material(raw)


def test_assumptions_anisotropy_and_applicability_are_not_silently_accepted():
    raw = record()
    raw["properties"]["density"]["status"] = "assumed"
    assert not fea_material_adapter_readiness(raw)["adapter_ready"]
    assert to_fea_material(raw, allow_assumed=True).rho == 1000
    raw["properties"]["density"]["applicability"] = {"process": "FDM"}
    with pytest.raises(ValueError):
        to_fea_material(raw, allow_assumed=True)
    assert to_fea_material(raw, allow_assumed=True, applicability_context={"process": "FDM"}).rho == 1000
    raw["metadata"]["anisotropy"]["value"] = "orthotropic"
    with pytest.raises(ValueError):
        to_fea_material(raw, allow_assumed=True, applicability_context={"process": "FDM"})
