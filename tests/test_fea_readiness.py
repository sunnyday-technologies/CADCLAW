"""Supplied-input completeness controls; no geometry imports or FEA solves."""
from copy import deepcopy
import json
import math
import pytest
from cadclaw.fea.readiness import assess_readiness
from cadclaw.engineering_materials import evidence_digest


def evidence(value, unit=None, status="confirmed"):
    result = {"value": value, "status": status, "provenance": ["synthetic unit control"]}
    if unit:
        result.update(unit=unit, applicability={})
    return result


def inputs(kind="static_beam_stiffness"):
    identity = {"source_ref": "authored", "source_sha256": "a" * 64, "source_revision": "r1", "instance_id": "part1"}
    material = {"schema": "cadclaw.engineering_material.v1", "material_id": "synthetic", "revision": "r1", "name": "unit fixture",
                "properties": {"youngs_modulus": evidence(1e9, "Pa"), "poisson_ratio": evidence(.25, "1"),
                               "density": evidence(1000, "kg/m^3"), "yield_strength": evidence(1e6, "Pa")},
                "metadata": {"process": evidence("test_process"), "grade": evidence("test_grade"),
                             "anisotropy": evidence("isotropic")}}
    assignment = {"schema": "cadclaw.engineering_material_assignment.v1", "assignment_id": "assign1", "material_id": "synthetic",
                  "material_revision": "r1", "scope": "occurrence", **identity}
    return {"schema": "cadclaw.analysis_readiness_inputs.v1", "analysis_kind": kind,
            "source_identity": identity, "material": material, "assignment": assignment,
            "model_units": {"length": "m", "force": "N", "moment": "N*m"}, "idealization": evidence("beam_3d"),
            "section": {key: evidence(value, unit) for key, value, unit in (
                ("A", 1e-4, "m^2"), ("Iy", 1e-8, "m^4"), ("Iz", 1e-8, "m^4"), ("J", 2e-8, "m^4"),
                ("Sy", 1e-6, "m^3"), ("Sz", 1e-6, "m^3"))},
            "constraints": evidence({"supports": [{"node_id": "root", "restrained_dofs": ["DX", "DY", "DZ", "RX", "RY", "RZ"]}]}),
            "loads": evidence({"point_loads": [{"node_id": "tip", "force_N": [0, -1, 0], "moment_Nm": [0, 0, 0]}], "self_weight": False}),
            "joints": evidence({"model": "not_applicable", "reason": "single member control"}),
            "contacts": evidence({"model": "not_applicable", "reason": "single member control"}),
            "solver": evidence({"name": "PyniteFEA", "version": "synthetic-control", "available": True,
                                "capabilities": ["static_beam_stiffness", "gravity", "strength"]})}


def rows(report):
    return {item["key"]: item for item in report["requirements"]}


def test_complete_stiffness_inputs_are_not_a_strength_or_solver_result():
    result = assess_readiness(inputs())
    assert result["analysis_inputs_ready"] and result["adapter_ready"] and result["ready_for_analysis"]
    assert result["physical_strength_pass"] is None and not result["analysis_executed"]
    assert "material.density" not in rows(result) and "material.yield_strength" not in rows(result)
    json.dumps(result, allow_nan=False)


def test_stiffness_input_completeness_is_separate_from_legacy_adapter_fields():
    data = inputs()
    del data["material"]["properties"]["density"]
    del data["material"]["properties"]["yield_strength"]
    result = assess_readiness(data)
    assert result["analysis_inputs_ready"] and not result["adapter_ready"] and not result["ready_for_analysis"]
    assert result["adapter"]["blockers"] == ["density", "yield_strength"]


def test_illustrative_mode_freezes_only_supplied_assumptions():
    data = inputs()
    data["material"]["properties"]["youngs_modulus"]["status"] = "assumed"
    strict, illustrative = assess_readiness(data), assess_readiness(data, mode="illustrative")
    assert not strict["analysis_inputs_ready"] and illustrative["ready_for_analysis"]
    assert illustrative["label"] == "ILLUSTRATIVE ASSUMPTIONS ONLY"
    assert len(illustrative["assumptions"]) == 1
    digest = illustrative["input_sha256"]
    data["material"]["properties"]["youngs_modulus"]["value"] = 5
    assert illustrative["frozen_inputs"]["material"]["properties"]["youngs_modulus"]["value"] == 1e9
    assert digest == evidence_digest(illustrative["frozen_inputs"])
    del data["loads"]
    assert not assess_readiness(data, mode="illustrative")["analysis_inputs_ready"]


@pytest.mark.parametrize("key", ["constraints", "loads", "joints", "contacts", "idealization", "model_units"])
def test_required_model_evidence_is_not_guessed(key):
    data = inputs()
    del data[key]
    result = assess_readiness(data)
    assert rows(result)[key]["status"] == "missing" and not result["analysis_inputs_ready"]


def test_source_hash_revision_and_occurrence_binding_must_match():
    for key in ("source_sha256", "source_revision", "instance_id"):
        data = inputs()
        data["assignment"][key] = "b" * 64 if key == "source_sha256" else "different"
        result = assess_readiness(data)
        assert rows(result)["material_assignment"]["status"] == "invalid"
        assert not result["analysis_inputs_ready"]


@pytest.mark.parametrize("change", ["unit", "nonfinite", "applicability", "model_units"])
def test_invalid_units_values_and_applicability_do_not_pass(change):
    data = inputs()
    if change == "unit":
        data["section"]["Iy"]["unit"] = "mm^4"
    elif change == "nonfinite":
        data["loads"]["value"]["point_loads"][0]["force_N"][0] = math.inf
    elif change == "model_units":
        data["model_units"]["length"] = "mm"
    else:
        data["material"]["properties"]["youngs_modulus"]["applicability"] = {"process": "different"}
    result = assess_readiness(data)
    assert not result["analysis_inputs_ready"] and result["counts"]["invalid"] >= 1


def test_printed_process_needs_orientation_and_anisotropy_is_not_hidden():
    data = inputs()
    data["material"]["metadata"]["process"]["value"] = "FDM"
    result = assess_readiness(data)
    assert rows(result)["material.print_orientation"]["status"] == "missing"
    data["material"]["metadata"]["print_orientation"] = evidence("Z build axis")
    data["material"]["metadata"]["anisotropy"]["value"] = "orthotropic"
    assert rows(assess_readiness(data))["material.anisotropy"]["status"] == "invalid"


def test_gravity_requires_mass_distribution_and_acceleration_but_not_strength():
    data = inputs("gravity")
    result = assess_readiness(data)
    assert rows(result)["material.density"]["status"] == "present"
    assert rows(result)["mass_distribution"]["status"] == rows(result)["gravity"]["status"] == "missing"
    data.update(mass_distribution=evidence({"model": "homogeneous"}), gravity=evidence([0, -9.8, 0], "m/s^2"))
    assert assess_readiness(data)["analysis_inputs_ready"]
    del data["material"]["properties"]["density"]
    data["assignment"]["mass_override"] = evidence(.02, "kg")
    result = assess_readiness(data)
    assert result["analysis_inputs_ready"] and not result["adapter_ready"]
    assert rows(result)["mass_override"]["status"] == "present"


def test_strength_requires_explicit_criterion_and_yield_property():
    data = inputs("strength")
    assert rows(assess_readiness(data))["acceptance_criterion"]["status"] == "missing"
    data["acceptance_criterion"] = evidence({"method": "yield", "safety_factor": 2})
    assert assess_readiness(data)["analysis_inputs_ready"]
    del data["material"]["properties"]["yield_strength"]
    assert rows(assess_readiness(data))["material.yield_strength"]["status"] == "missing"


def test_dynamics_reports_input_needs_but_current_backend_is_not_implemented():
    data = inputs("dynamics")
    data.update(mass_distribution=evidence({"model": "homogeneous"}),
                inertia=evidence([[1, 0, 0], [0, 1, 0], [0, 0, 1]], "kg*m^2"),
                damping=evidence(0, "1"), dynamic_loads=evidence({"frequency_Hz": 1}))
    data["solver"]["value"]["capabilities"].append("dynamics")
    result = assess_readiness(data)
    assert result["analysis_inputs_ready"] and not result["solver_ready"]
    assert rows(result)["solver"]["reason_code"] == "solver_capability_not_implemented_or_declared"
    data["inertia"]["value"] = [[1, 2, 0], [2, 1, 0], [0, 0, 1]]
    assert rows(assess_readiness(data))["inertia"]["status"] == "invalid"


def test_unavailable_solver_is_separate_from_input_completeness():
    data = inputs()
    data["solver"]["value"]["available"] = False
    result = assess_readiness(data)
    assert result["analysis_inputs_ready"] and not result["solver_ready"] and not result["ready_for_analysis"]
    assert rows(result)["solver"]["reason_code"] == "solver_unavailable"


@pytest.mark.parametrize("value", [{}, {"arbitrary": True}, {"supports": []},
    {"supports": [{"node_id": "root", "restrained_dofs": []}]},
    {"supports": [{"node_id": "root", "restrained_dofs": ["DX", "DX"]}]},
    {"supports": [{"node_id": "root", "restrained_dofs": ["X"]}]},
    {"supports": [{"node_id": "", "restrained_dofs": ["DX"]}]}])
def test_constraints_require_actual_unique_explicit_restraints(value):
    data = inputs()
    data["constraints"]["value"] = value
    result = assess_readiness(data)
    assert rows(result)["constraints"]["status"] == "invalid" and not result["analysis_inputs_ready"]


@pytest.mark.parametrize("change", ["empty", "arbitrary", "bad_force", "bad_moment", "bool_force", "units", "self_weight", "node"])
def test_loads_require_explicit_si_vectors_and_self_weight_declaration(change):
    data = inputs()
    value = data["loads"]["value"]
    if change == "empty":
        value["point_loads"] = []
    elif change == "arbitrary":
        data["loads"]["value"] = {"force": 1}
    elif change == "bad_force":
        value["point_loads"][0]["force_N"] = [1, 2]
    elif change == "bad_moment":
        value["point_loads"][0]["moment_Nm"] = "0"
    elif change == "bool_force":
        value["point_loads"][0]["force_N"][0] = True
    elif change == "units":
        value["point_loads"][0]["force_kN"] = value["point_loads"][0].pop("force_N")
    elif change == "self_weight":
        value["self_weight"] = 1
    else:
        value["point_loads"][0]["node_id"] = ""
    result = assess_readiness(data)
    assert rows(result)["loads"]["status"] == "invalid" and not result["analysis_inputs_ready"]


@pytest.mark.parametrize("key", ["joints", "contacts"])
def test_connections_require_explicit_model_declaration(key):
    data = inputs()
    data[key]["value"] = {"arbitrary": True}
    assert rows(assess_readiness(data))[key]["status"] == "invalid"


def test_self_weight_adds_mass_and_gravity_needs_even_in_stiffness_mode():
    data = inputs()
    data["loads"]["value"]["self_weight"] = True
    del data["material"]["properties"]["density"]
    result = assess_readiness(data)
    assert not result["analysis_inputs_ready"]
    assert rows(result)["material.density"]["status"] == "missing"
    assert rows(result)["gravity"]["status"] == "missing"
