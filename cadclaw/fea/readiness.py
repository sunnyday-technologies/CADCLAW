"""Deterministic input-completeness checks, with no geometry or solver execution.

A complete declaration is not a validated model, strength pass, or permission to
use illustrative assumptions as confirmed engineering data.
"""
from __future__ import annotations

import json
import math

from ..engineering_materials import (
    evidence_digest, normalize_material_record, normalize_material_assignment,
    normalize_source_identity, normalize_property, property_applies,
    fea_material_adapter_readiness,
)

INPUT_SCHEMA = "cadclaw.analysis_readiness_inputs.v1"
REPORT_SCHEMA = "cadclaw.analysis_readiness.v1"
ANALYSIS_KINDS = ("static_beam_stiffness", "gravity", "dynamics", "strength")
_SECTION_UNITS = {"A": "m^2", "Iy": "m^4", "Iz": "m^4", "J": "m^4", "Sy": "m^3", "Sz": "m^3"}
_LIMITATIONS = ["input_completeness_not_model_correctness_or_physical_validation",
                "no_solver_execution", "source_hashes_declared_not_read",
                "constraints_loads_and_connections_require_independent_model_review",
                "current_fea_adapter_is_isotropic_linear_elastic_beam_only"]


def _supplied(value, *, unit=None, validator=lambda value: True):
    if value is None:
        return "missing", None, "not_supplied"
    allowed = {"value", "status", "provenance", "applicability"} | ({"unit"} if unit else set())
    if not isinstance(value, dict) or set(value) - allowed:
        return "invalid", None, "invalid_evidence"
    status, data, provenance = value.get("status"), value.get("value"), value.get("provenance", [])
    if status not in {"confirmed", "assumed", "missing"}:
        return "invalid", value, "invalid_evidence_status"
    if status == "missing":
        return ("missing", value, "not_supplied") if data is None else ("invalid", value, "missing_with_value")
    if (data is None or not isinstance(provenance, list) or not provenance
            or any(not isinstance(item, str) or not item.strip() for item in provenance)
            or (unit is not None and value.get("unit") != unit)):
        return "invalid", value, "invalid_provenance_or_unit"
    try:
        valid = validator(data)
    except (TypeError, ValueError, KeyError, OverflowError):
        valid = False
    if not valid:
        return "invalid", value, "invalid_evidence_value"
    return "present" if status == "confirmed" else "assumed", value, None


def _positive(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _object(value):
    return isinstance(value, dict) and bool(value)


def _vector(value):
    return (isinstance(value, list) and len(value) == 3 and all(
        isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(item) for item in value))



def _constraints(value):
    if not isinstance(value, dict) or set(value) != {"supports"}:
        return False
    supports = value["supports"]
    if not isinstance(supports, list) or not supports:
        return False
    seen = set()
    for support in supports:
        if not isinstance(support, dict) or set(support) != {"node_id", "restrained_dofs"}:
            return False
        node, dofs = support["node_id"], support["restrained_dofs"]
        if (not isinstance(node, str) or not node.strip() or node in seen
                or not isinstance(dofs, list) or not dofs
                or any(not isinstance(dof, str) or dof not in {"DX", "DY", "DZ", "RX", "RY", "RZ"} for dof in dofs)
                or len(set(dofs)) != len(dofs)):
            return False
        seen.add(node)
    return True


def _loads(value):
    if (not isinstance(value, dict) or set(value) != {"point_loads", "self_weight"}
            or not isinstance(value["self_weight"], bool)
            or not isinstance(value["point_loads"], list) or not value["point_loads"]):
        return False
    return all(isinstance(load, dict) and set(load) == {"node_id", "force_N", "moment_Nm"}
               and isinstance(load["node_id"], str) and bool(load["node_id"].strip())
               and _vector(load["force_N"]) and _vector(load["moment_Nm"]) for load in value["point_loads"])


def _connection(value):
    return (_object(value) and isinstance(value.get("model"), str) and bool(value["model"].strip()))


def _inertia(value):
    return (isinstance(value, list) and len(value) == 3 and all(_vector(row) for row in value)
            and all(value[i][i] > 0 for i in range(3))
            and all(math.isclose(value[i][j], value[j][i], rel_tol=1e-10, abs_tol=1e-15)
                    for i in range(3) for j in range(3))
            and value[0][0] * value[1][1] - value[0][1] ** 2 > 0
            and (value[0][0] * (value[1][1] * value[2][2] - value[1][2] * value[2][1])
                 - value[0][1] * (value[1][0] * value[2][2] - value[1][2] * value[2][0])
                 + value[0][2] * (value[1][0] * value[2][1] - value[1][1] * value[2][0])) > 0)


def _assumptions(value, path="inputs"):
    result = []
    if isinstance(value, dict):
        if value.get("status") == "assumed":
            result.append({"path": path, "evidence": value})
        else:
            for key in sorted(value):
                result.extend(_assumptions(value[key], path + "." + key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            result.extend(_assumptions(item, path + f"[{index}]"))
    return result


def assess_readiness(inputs: dict, mode: str = "strict") -> dict:
    """Check supplied evidence only. Illustrative mode accepts, but never fills, assumptions.

    ``analysis_inputs_ready`` excludes solver/legacy-constructor availability.
    ``ready_for_analysis`` additionally requires the existing adapter and solver.
    Neither flag evaluates strength, stability, convergence or physical acceptance.
    """
    if mode not in {"strict", "illustrative"}:
        raise ValueError("invalid_readiness_mode")
    report = {"schema": REPORT_SCHEMA, "mode": mode, "analysis_kind": None,
              "label": "ILLUSTRATIVE ASSUMPTIONS ONLY" if mode == "illustrative" else "SUPPLIED CONFIRMED INPUTS ONLY",
              "analysis_inputs_ready": False, "adapter_ready": False, "solver_ready": False,
              "ready_for_analysis": False, "analysis_executed": False, "physical_strength_pass": None,
              "requirements": [], "adapter": None, "assumptions": [], "frozen_inputs": None,
              "input_sha256": None, "limitations": list(_LIMITATIONS),
              "counts": {key: 0 for key in ("present", "assumed", "missing", "invalid")}}
    rows = report["requirements"]
    def add(key, status, evidence=None, reason=None):
        rows.append({"key": key, "required": True, "status": status, "evidence": evidence, "reason_code": reason})
        report["counts"][status] += 1
    def supplied(key, *, unit=None, validator=lambda value: True):
        status, evidence, reason = _supplied(inputs.get(key), unit=unit, validator=validator)
        add(key, status, evidence, reason)
    try:
        frozen = json.loads(json.dumps(inputs, sort_keys=True, allow_nan=False))
    except (TypeError, ValueError, OverflowError, RecursionError):
        add("inputs", "invalid", reason="nonfinite_or_non_json_input")
        return report
    allowed = {"schema", "analysis_kind", "model_units", "source_identity", "material", "assignment", "idealization", "section",
               "constraints", "loads", "joints", "contacts", "solver", "mass_distribution", "gravity",
               "inertia", "damping", "dynamic_loads", "acceptance_criterion"}
    if (not isinstance(frozen, dict) or set(frozen) - allowed or frozen.get("schema") != INPUT_SCHEMA
            or frozen.get("analysis_kind") not in ANALYSIS_KINDS):
        add("inputs", "invalid", reason="invalid_input_schema_or_analysis_kind")
        return report
    inputs = frozen
    report.update(frozen_inputs=frozen, input_sha256=evidence_digest(frozen),
                  assumptions=_assumptions(frozen), analysis_kind=inputs["analysis_kind"])
    kind = inputs["analysis_kind"]
    units = inputs.get("model_units")
    add("model_units", "present" if units == {"length": "m", "force": "N", "moment": "N*m"}
        else "missing" if units is None else "invalid", units, None if units is not None else "not_supplied")
    identity = material = assignment = None
    try:
        identity = normalize_source_identity(inputs.get("source_identity"))
        if identity["instance_id"] is None:
            raise ValueError("occurrence_identity_required")
        add("source_identity", "present", identity)
    except (ValueError, TypeError):
        add("source_identity", "invalid" if inputs.get("source_identity") is not None else "missing",
            reason="invalid_or_missing_source_identity")
    try:
        material = normalize_material_record(inputs.get("material"))
        add("material_record", "present", {key: material[key] for key in ("material_id", "revision", "name")})
    except ValueError:
        add("material_record", "invalid" if inputs.get("material") is not None else "missing", reason="invalid_or_missing_material")
    try:
        assignment = normalize_material_assignment(inputs.get("assignment"))
        if (identity is None or material is None
                or any(assignment[key] != identity[key] for key in ("source_ref", "source_sha256", "source_revision"))
                or assignment["scope"] == "occurrence" and assignment["instance_id"] != identity["instance_id"]
                or (assignment["material_id"], assignment["material_revision"]) != (material["material_id"], material["revision"])):
            raise ValueError("assignment_binding_mismatch")
        add("material_assignment", "present", assignment)
    except (ValueError, TypeError):
        assignment = None
        add("material_assignment", "invalid" if inputs.get("assignment") is not None else "missing",
            reason="invalid_or_missing_assignment_binding")
    context = assignment["applicability_context"] if assignment else {}
    def material_property(name):
        if material is None:
            add("material." + name, "missing", reason="material_unavailable")
            return
        value = material["properties"][name]
        status = {"confirmed": "present", "assumed": "assumed", "missing": "missing"}[value["status"]]
        applies = property_applies(value, context)
        add("material." + name, status if applies else "invalid", value,
            None if applies else "property_applicability_mismatch")
    for name in ("youngs_modulus", "poisson_ratio"):
        material_property(name)
    for name in ("process", "grade", "anisotropy"):
        value = material["metadata"][name] if material else None
        status, evidence, reason = _supplied(value, validator=lambda value: isinstance(value, str) and bool(value.strip()))
        if name == "anisotropy" and status in {"present", "assumed"} and evidence["value"] != "isotropic":
            status, reason = "invalid", "anisotropic_constitutive_model_not_supported"
        add("material." + name, status, evidence, reason)
    if material and material["metadata"]["process"]["value"] in {"FDM", "FFF", "SLA", "SLS", "additive_manufacturing"}:
        status, evidence, reason = _supplied(material["metadata"]["print_orientation"],
                                            validator=lambda value: isinstance(value, str) and bool(value.strip()))
        add("material.print_orientation", status, evidence, reason)
    supplied("idealization", validator=lambda value: value == "beam_3d")
    section = inputs.get("section", {})
    for name in ("A", "Iy", "Iz", "J") + (("Sy", "Sz") if kind == "strength" else ()):
        try:
            value = normalize_property(section.get(name), unit=_SECTION_UNITS[name])
            status = {"confirmed": "present", "assumed": "assumed", "missing": "missing"}[value["status"]]
            applies = property_applies(value, context)
            add("section." + name, status if applies else "invalid", value,
                None if applies else "section_applicability_mismatch")
        except (ValueError, AttributeError):
            add("section." + name, "invalid", reason="invalid_section_property")
    supplied("constraints", validator=_constraints)
    supplied("loads", validator=_loads)
    for key in ("joints", "contacts"):
        supplied(key, validator=_connection)
    load_evidence = inputs.get("loads")
    load_value = load_evidence.get("value") if isinstance(load_evidence, dict) else None
    uses_self_weight = isinstance(load_value, dict) and load_value.get("self_weight") is True
    if kind in {"gravity", "dynamics"} or uses_self_weight:
        override = assignment["mass_override"] if assignment else None
        if override and override["status"] != "missing":
            applies = property_applies(override, context)
            add("mass_override", ("present" if override["status"] == "confirmed" else "assumed") if applies else "invalid",
                override, None if applies else "property_applicability_mismatch")
        else:
            material_property("density")
        supplied("mass_distribution", validator=_object)
    if kind == "gravity" or uses_self_weight:
        supplied("gravity", unit="m/s^2", validator=lambda value: _vector(value) and any(value))
    if kind == "dynamics":
        supplied("inertia", unit="kg*m^2", validator=_inertia)
        supplied("damping", unit="1", validator=lambda value: isinstance(value, (int, float))
                 and not isinstance(value, bool) and math.isfinite(value) and value >= 0)
        supplied("dynamic_loads", validator=_object)
    if kind == "strength":
        material_property("yield_strength")
        supplied("acceptance_criterion", validator=lambda value: _object(value)
                 and value.get("method") == "yield" and _positive(value.get("safety_factor"))
                 and value["safety_factor"] >= 1)
    accepted = {"present", "assumed"} if mode == "illustrative" else {"present"}
    report["analysis_inputs_ready"] = all(row["status"] in accepted for row in rows)
    if material is not None:
        report["adapter"] = fea_material_adapter_readiness(material, allow_assumed=mode == "illustrative",
                                                           applicability_context=context)
        report["adapter_ready"] = report["adapter"]["adapter_ready"] and assignment is not None
    status, evidence, reason = _supplied(inputs.get("solver"), validator=lambda value: _object(value)
        and value.get("name") == "PyniteFEA" and isinstance(value.get("available"), bool)
        and isinstance(value.get("version"), str) and bool(value["version"].strip())
        and isinstance(value.get("capabilities"), list) and all(isinstance(item, str) for item in value["capabilities"]))
    if status in {"present", "assumed"}:
        if not evidence["value"]["available"]:
            status, reason = "missing", "solver_unavailable"
        elif kind == "dynamics" or kind not in evidence["value"]["capabilities"]:
            status, reason = "invalid", "solver_capability_not_implemented_or_declared"
    add("solver", status, evidence, reason)
    report["solver_ready"] = status in accepted
    report["ready_for_analysis"] = all(report[key] for key in ("analysis_inputs_ready", "adapter_ready", "solver_ready"))
    report["counts"] = {key: sum(row["status"] == key for row in rows) for key in ("present", "assumed", "missing", "invalid")}
    return report
