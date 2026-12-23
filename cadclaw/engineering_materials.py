"""Versioned, supplied-only engineering material evidence (separate from appearance).

These JSON records enrich, rather than replace, ``cadclaw.fea.Material``.
No catalogue values, unit conversions, or material facts are inferred.
"""
from __future__ import annotations

import hashlib
import json
import math
import re

MATERIAL_SCHEMA = "cadclaw.engineering_material.v1"
ASSIGNMENT_SCHEMA = "cadclaw.engineering_material_assignment.v1"
PROPERTY_UNITS = {"density": "kg/m^3", "youngs_modulus": "Pa", "poisson_ratio": "1",
                  "shear_modulus": "Pa", "yield_strength": "Pa", "ultimate_strength": "Pa"}
DESCRIPTORS = ("process", "grade", "print_orientation", "anisotropy")
_STATUSES = {"confirmed", "assumed", "missing"}
_SHA = re.compile(r"[0-9a-f]{64}\Z")


def _freeze(value):
    try:
        return json.loads(json.dumps(value, allow_nan=False, sort_keys=True))
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("invalid_json_evidence") from None


def evidence_digest(value) -> str:
    """Digest a JSON snapshot, including all supplied assumptions and provenance."""
    frozen = _freeze(value)
    return hashlib.sha256(json.dumps(frozen, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _string_map(value):
    return isinstance(value, dict) and all(_text(k) and _text(v) for k, v in value.items())


def _evidence(value, *, unit=None):
    if value is None:
        result = {"value": None, "status": "missing", "provenance": []}
        if unit is not None:
            result.update(unit=unit, applicability={})
        return result
    allowed = {"value", "status", "provenance"} | ({"unit", "applicability"} if unit is not None else set())
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError("invalid_property_evidence")
    status, supplied = value.get("status"), value.get("value")
    provenance = value.get("provenance", [])
    if (status not in _STATUSES or not isinstance(provenance, list)
            or any(not _text(item) for item in provenance)
            or (status == "missing") != (supplied is None)
            or (status != "missing" and not provenance)):
        raise ValueError("invalid_property_evidence")
    result = {"value": supplied, "status": status, "provenance": provenance}
    if unit is not None:
        applicability = value.get("applicability", {})
        if value.get("unit") != unit or not _string_map(applicability):
            raise ValueError("invalid_property_unit_or_applicability")
        result.update(unit=unit, applicability=applicability)
        if supplied is not None and (isinstance(supplied, bool) or not isinstance(supplied, (float, int))
                                     or not math.isfinite(supplied)):
            raise ValueError("invalid_property_value")
    elif supplied is not None and not _text(supplied):
        raise ValueError("invalid_descriptor_value")
    return result


def normalize_property(value, *, unit: str, positive: bool = True) -> dict:
    """Validate an SI scalar evidence record; missing remains explicitly missing."""
    result = _evidence(_freeze(value), unit=unit)
    if result["value"] is not None and positive and result["value"] <= 0:
        raise ValueError("invalid_property_value")
    return result


def normalize_material_record(record: dict) -> dict:
    """Return an independent JSON copy; malformed evidence raises a fixed ValueError."""
    record = _freeze(record)
    allowed = {"schema", "material_id", "revision", "name", "properties", "metadata"}
    if (not isinstance(record, dict) or set(record) - allowed
            or record.get("schema") != MATERIAL_SCHEMA
            or any(not _text(record.get(key)) for key in ("material_id", "revision", "name"))):
        raise ValueError("invalid_material_record")
    properties, metadata = record.get("properties", {}), record.get("metadata", {})
    if (not isinstance(properties, dict) or set(properties) - set(PROPERTY_UNITS)
            or not isinstance(metadata, dict) or set(metadata) - set(DESCRIPTORS)):
        raise ValueError("invalid_material_fields")
    normalized = {}
    for name, unit in PROPERTY_UNITS.items():
        item = normalize_property(properties.get(name), unit=unit, positive=name != "poisson_ratio")
        if name == "poisson_ratio" and item["value"] is not None and not -1 < item["value"] < 0.5:
            raise ValueError("invalid_poisson_ratio")
        normalized[name] = item
    descriptors = {name: _evidence(metadata.get(name)) for name in DESCRIPTORS}
    if descriptors["anisotropy"]["value"] not in (None, "isotropic", "orthotropic", "anisotropic", "unknown"):
        raise ValueError("invalid_anisotropy")
    return {"schema": MATERIAL_SCHEMA, "material_id": record["material_id"], "revision": record["revision"],
            "name": record["name"], "properties": normalized, "metadata": descriptors}


def normalize_source_identity(identity: dict) -> dict:
    keys = {"source_ref", "source_sha256", "source_revision", "instance_id"}
    if (not isinstance(identity, dict) or set(identity) - keys
            or any(not _text(identity.get(key)) for key in keys - {"instance_id"})
            or not _SHA.fullmatch(identity["source_sha256"])
            or (identity.get("instance_id") is not None and not _text(identity["instance_id"]))):
        raise ValueError("invalid_source_identity")
    return {key: identity.get(key) for key in sorted(keys)}


def normalize_material_assignment(assignment: dict) -> dict:
    assignment = _freeze(assignment)
    allowed = {"schema", "assignment_id", "material_id", "material_revision", "scope", "source_ref",
               "source_sha256", "source_revision", "instance_id", "applicability_context", "mass_override"}
    if (not isinstance(assignment, dict) or set(assignment) - allowed
            or assignment.get("schema") != ASSIGNMENT_SCHEMA
            or assignment.get("scope") not in {"source", "occurrence"}
            or any(not _text(assignment.get(key)) for key in ("assignment_id", "material_id", "material_revision"))):
        raise ValueError("invalid_material_assignment")
    identity = normalize_source_identity({key: assignment.get(key) for key in
                                          ("source_ref", "source_sha256", "source_revision", "instance_id")})
    if (assignment["scope"] == "occurrence") != (identity["instance_id"] is not None):
        raise ValueError("invalid_assignment_scope")
    context = assignment.get("applicability_context", {})
    if not _string_map(context):
        raise ValueError("invalid_applicability_context")
    return {"schema": ASSIGNMENT_SCHEMA, "assignment_id": assignment["assignment_id"],
            "material_id": assignment["material_id"], "material_revision": assignment["material_revision"],
            "scope": assignment["scope"], **identity, "applicability_context": context,
            "mass_override": normalize_property(assignment.get("mass_override"), unit="kg")}


def resolve_material_assignment(materials, assignments, *, source_ref: str, source_sha256: str,
                                source_revision: str, instance_id: str | None = None) -> dict:
    """Exact source identity binding; one occurrence assignment overrides one source assignment.

    Ambiguous assignments or duplicate material revisions are rejected, never last-wins.
    A source mass override is the per-occurrence mass, not a total for every copy.
    """
    identity = normalize_source_identity(dict(source_ref=source_ref, source_sha256=source_sha256,
                                              source_revision=source_revision, instance_id=instance_id))
    records = [normalize_material_record(item) for item in materials]
    by_key = {(item["material_id"], item["revision"]): item for item in records}
    if len(by_key) != len(records):
        raise ValueError("duplicate_material_revision")
    candidates = []
    for raw in assignments:
        item = normalize_material_assignment(raw)
        if (all(item[key] == identity[key] for key in ("source_ref", "source_sha256", "source_revision"))
                and (item["scope"] == "source" or item["instance_id"] == instance_id)):
            candidates.append(item)
    for scope in ("source", "occurrence"):
        if sum(item["scope"] == scope for item in candidates) > 1:
            raise ValueError("ambiguous_material_assignment")
    chosen = next((item for item in candidates if item["scope"] == "occurrence"),
                  next(iter(candidates), None))
    if chosen is None:
        return {"status": "missing", "source_identity": identity, "material": None,
                "assignment": None, "applicability_context": {}}
    material = by_key.get((chosen["material_id"], chosen["material_revision"]))
    if material is None:
        raise ValueError("unknown_material_revision")
    return {"status": "assigned", "source_identity": identity, "material": material,
            "assignment": chosen, "applicability_context": chosen["applicability_context"]}


def property_applies(property_record: dict, context: dict) -> bool:
    """Match explicit applicability restrictions; this does not verify their truth."""
    return all(context.get(key) == value for key, value in property_record.get("applicability", {}).items())


def fea_material_adapter_readiness(record, *, allow_assumed=False, applicability_context=None) -> dict:
    """Report the existing isotropic Material constructor's needs, not physics requirements."""
    material = normalize_material_record(record)
    accepted = {"confirmed", "assumed"} if allow_assumed else {"confirmed"}
    context = applicability_context or {}
    blockers = []
    for name in ("youngs_modulus", "poisson_ratio", "density", "yield_strength"):
        item = material["properties"][name]
        if item["status"] not in accepted or not property_applies(item, context):
            blockers.append(name)
    shear = material["properties"]["shear_modulus"]
    if shear["status"] != "missing" and (shear["status"] not in accepted or not property_applies(shear, context)):
        blockers.append("shear_modulus")
    anisotropy = material["metadata"]["anisotropy"]
    if anisotropy["status"] not in accepted or anisotropy["value"] != "isotropic":
        blockers.append("isotropic_material_model")
    return {"adapter_ready": not blockers, "blockers": blockers,
            "boundary": "legacy_material_requires_density_and_yield_even_for_stiffness_only"}


def to_fea_material(record, *, allow_assumed=False, applicability_context=None):
    """Explicit conversion to existing Material; never supply placeholder rho or fy."""
    material = normalize_material_record(record)
    readiness = fea_material_adapter_readiness(material, allow_assumed=allow_assumed,
                                               applicability_context=applicability_context)
    if not readiness["adapter_ready"]:
        raise ValueError("material_not_ready_for_fea_adapter")
    from .fea.frame_model import Material
    values = material["properties"]
    return Material(name=material["material_id"] + "@" + material["revision"],
                    E=values["youngs_modulus"]["value"], nu=values["poisson_ratio"]["value"],
                    rho=values["density"]["value"], fy=values["yield_strength"]["value"],
                    G=values["shear_modulus"]["value"])
