"""OCP geometric integrals and explicitly conditioned physical estimates.

Native imports are lazy. Inputs are copied before native validation or queries.
Rigid placements map source metres into the declared output frame with column
vectors: p_out = R @ (source_scale_to_m * p_source) + translation_m.
There is no persistent cache, material inference, healing, or Boolean union.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
from io import BytesIO
import json
import math
import platform
import re
from types import SimpleNamespace

SCHEMA = "cadclaw.characterization.v1"
_SETTINGS = {"algorithm": "ocp-gprops-centroidal-v1", "use_triangulation": False,
             "only_closed_volume": True, "skip_shared": False}
_IDENTITY = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
_LIMITATIONS = ["numerical_geometry_not_physical_validation", "no_healing_or_boolean_union",
                "centroidal_tensors_in_declared_frame_axes", "caller_supplies_source_units_and_identity"]


def _load_ocp():
    import OCP
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    return SimpleNamespace(Properties=GProp_GProps, volume_properties=BRepGProp.VolumeProperties_s,
                           surface_properties=BRepGProp.SurfaceProperties_s, version=str(OCP.__version__))


def _number(value, *, positive=False):
    if type(value) not in (int, float):
        raise ValueError("invalid_number")
    value = float(value)
    if not math.isfinite(value) or (positive and value <= 0):
        raise ValueError("invalid_number")
    return value


def _vector(value):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError("invalid_vector")
    return [_number(item) for item in value]


def _matrix(value):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError("invalid_matrix")
    return [_vector(row) for row in value]


def _det(a):
    return (a[0][0] * (a[1][1]*a[2][2] - a[1][2]*a[2][1])
            - a[0][1] * (a[1][0]*a[2][2] - a[1][2]*a[2][0])
            + a[0][2] * (a[1][0]*a[2][1] - a[1][1]*a[2][0]))


def _positive_semidefinite(a):
    scale = max(abs(value) for row in a for value in row)
    if scale == 0:
        return True
    a = [[value / scale for value in row] for row in a]
    return (all(a[i][i] >= -1e-9 for i in range(3))
            and all(a[i][i]*a[j][j] - a[i][j]**2 >= -1e-9 for i, j in ((0, 1), (0, 2), (1, 2)))
            and _det(a) >= -1e-9)


def _tensor(value):
    a = _matrix(value)
    scale = max(abs(value) for row in a for value in row)
    if scale == 0 or any(abs(a[i][j]-a[j][i]) > scale*1e-9 for i in range(3) for j in range(3)):
        raise ValueError("invalid_inertia")
    a = [[(a[i][j]+a[j][i])/2 for j in range(3)] for i in range(3)]
    # A volume inertia tensor and its recovered second-moment matrix must be PSD.
    half_trace = sum(a[i][i] / 2 for i in range(3))
    second = [[(half_trace if i == j else 0)-a[i][j] for j in range(3)] for i in range(3)]
    if not _positive_semidefinite(a) or not _positive_semidefinite(second):
        raise ValueError("invalid_inertia")
    return a


def _placement(value):
    if value is None:
        value = {"rotation": _IDENTITY, "translation_m": [0.0, 0.0, 0.0]}
    if not isinstance(value, dict) or set(value) != {"rotation", "translation_m"}:
        raise ValueError("invalid_placement")
    rotation, translation = _matrix(value["rotation"]), _vector(value["translation_m"])
    if any(abs(sum(rotation[k][i]*rotation[k][j] for k in range(3))-(1 if i == j else 0)) > 1e-9
           for i in range(3) for j in range(3)) or abs(_det(rotation)-1) > 1e-9:
        raise ValueError("non_rigid_placement")
    return {"rotation": rotation, "translation_m": translation}


def _json_copy(value):
    # Reject non-string keys and non-JSON objects rather than silently coercing identity.
    def check(item):
        if item is None or type(item) in (str, bool):
            return
        if type(item) in (int, float):
            _number(item)
        elif type(item) is list:
            for child in item:
                check(child)
        elif type(item) is dict and all(type(key) is str for key in item):
            for child in item.values():
                check(child)
        else:
            raise ValueError("invalid_json")
    check(value)
    return json.loads(json.dumps(value, allow_nan=False))


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode("utf-8")).hexdigest()


def _distribution(value):
    if value is None:
        return None
    if value == "uniform":
        return {"type": "uniform", "status": "assumed", "provenance": []}
    if (not isinstance(value, dict) or set(value) != {"type", "status", "provenance"}
            or value["type"] != "uniform" or value["status"] not in ("confirmed", "assumed")
            or not isinstance(value["provenance"], list)
            or not all(isinstance(item, str) and item.strip() for item in value["provenance"])
            or (value["status"] == "confirmed" and not value["provenance"])):
        raise ValueError("invalid_distribution")
    return _json_copy(value)


def _mass_override(value):
    if value is None:
        return None
    if isinstance(value, dict):
        from .engineering_materials import normalize_property
        return normalize_property(value, unit="kg")
    return {"value": _number(value, positive=True), "unit": "kg", "status": "assumed", "provenance": []}


def _empty_physical():
    return {"status": "missing", "mass_kg": None, "center_of_mass_m": None,
            "inertia_centroid_kg_m2": None, "mass_basis": None, "density_kg_m3": None,
            "density_status": "missing", "material": None, "distribution": None,
            "mass_override": None, "assumed": False, "assumptions": [], "missing": [], "error_code": None}


def _physical(volume, center, inertia, material, distribution, override, applicability_context):
    result = _empty_physical()
    try:
        if material is not None:
            from .engineering_materials import normalize_material_record
            result["material"] = normalize_material_record(material)
        result["distribution"] = _distribution(distribution)
        result["mass_override"] = _mass_override(override)
        context = _json_copy({} if applicability_context is None else applicability_context)
        if not isinstance(context, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in context.items()):
            raise ValueError("invalid_applicability_context")
        result["applicability_context"] = context
    except Exception:
        result.update(status="invalid", error_code="invalid_physical_inputs")
        return result
    density = result["material"]["properties"]["density"] if result["material"] else None
    if density is not None:
        result.update(density_kg_m3=density["value"], density_status=density["status"])
    if result["material"] is None:
        result["missing"].append("material")
    if result["distribution"] is None:
        result["missing"].append("uniform_distribution_assumption")
    if density is None or density["value"] is None:
        result["missing"].append("density")
    density_applies = density is not None and all(context.get(k) == v for k, v in density["applicability"].items())
    if density is not None and not density_applies:
        result["missing"].append("density_applicability")
    override_record = result["mass_override"]
    override_applies = override_record is not None and all(context.get(k) == v for k, v in override_record.get("applicability", {}).items())
    if override_record is not None and not override_applies:
        result["missing"].append("mass_override_applicability")
    if override_record is not None and override_record["value"] is not None and override_applies:
        result.update(mass_kg=result["mass_override"]["value"], mass_basis="mass_override", status="partial")
        result["assumed"] = result["mass_override"]["status"] == "assumed"
        result["assumptions"].append("mass_override_does_not_establish_distribution")
    uniform = result["material"] is not None and result["distribution"] is not None
    if uniform and (result["mass_kg"] is not None or (result["density_kg_m3"] is not None and density_applies)):
        try:
            mass = result["mass_kg"] if result["mass_kg"] is not None else _number(volume * result["density_kg_m3"], positive=True)
            ratio = _number(mass / volume, positive=True)
            physical_inertia = _tensor([[value*ratio for value in row] for row in inertia])
            result.update(status="computed", mass_kg=mass, center_of_mass_m=list(center),
                          inertia_centroid_kg_m2=physical_inertia,
                          mass_basis=result["mass_basis"] or "material_density")
            result["assumed"] |= result["distribution"]["status"] == "assumed"
            if result["mass_basis"] == "material_density":
                result["assumed"] |= result["density_status"] == "assumed"
            result["assumptions"].append("uniform_volumetric_mass_distribution")
            if result["mass_basis"] == "mass_override":
                result["assumptions"].append("effective_density_from_override_not_material_density")
        except Exception:
            result.update(status="invalid", mass_kg=None, center_of_mass_m=None,
                          inertia_centroid_kg_m2=None, error_code="invalid_physical_properties")
    return result


def _result(frame):
    return {"schema": SCHEMA, "execution_status": "failed", "scope": "single_valid_solid",
            "volume_m3": None, "area_m2": None, "centroid_m": None, "inertia_centroid_m5": None,
            "frame": frame if isinstance(frame, str) else None,
            "validity": {"status": "unavailable", "solid_count": None}, "physical": _empty_physical(),
            "backend": {"name": "OCP", "version": None, "authoritative": True},
            "identity": None, "cache_key": None, "stage": "input", "error_code": None,
            "limitations": list(_LIMITATIONS)}


def characterize_solid(shape, *, source_scale_to_m, placement=None, frame="world", material=None,
                       distribution=None, mass_override_kg=None, source_identity=None, applicability_context=None) -> dict:
    """Characterize one authored CadQuery Solid without changing it.

    ``distribution='uniform'`` is an explicit assumption, never an inferred
    material property. A positive mass override alone reports mass only. A dict
    override may retain value/unit/status/provenance. OCP integrals are geometric
    quantities: density-normalized inertia is m^5, not physical kg*m^2.
    """
    result = _result(frame)
    stage = "input"
    try:
        scale = _number(source_scale_to_m, positive=True)
        for exponent in (2, 3, 5):
            _number(scale**exponent, positive=True)
        pose = _placement(placement)
        if not isinstance(frame, str) or not frame.strip() or len(frame) > 256:
            raise ValueError("invalid_frame")
        source = _json_copy(source_identity)
        if source is not None:
            if not isinstance(source, dict):
                raise ValueError("invalid_source_identity")
            for key in ("sha256", "source_sha256"):
                if key in source and (not isinstance(source[key], str) or not re.fullmatch(r"[0-9a-f]{64}", source[key])):
                    raise ValueError("invalid_source_identity")
    except Exception:
        result["error_code"] = "invalid_inputs"
        return result
    try:
        ocp = _load_ocp()
        result["backend"]["version"] = str(ocp.version)
    except Exception:
        result.update(execution_status="unavailable", stage="backend", error_code="backend_unavailable")
        return result
    try:
        stage = "operand_validation"
        if (not all(hasattr(shape, name) for name in ("wrapped", "ShapeType", "copy"))
                or shape.ShapeType() != "Solid"):
            result.update(execution_status="unsupported", stage=stage, error_code="single_solid_required")
            return result
        if shape.wrapped.IsNull():
            raise ValueError("null_operand")
        stage = "operand_copy"
        isolated = shape.copy()
        stage = "operand_validation"
        if not isolated.isValid():
            result["validity"]["status"] = "invalid"
            raise ValueError("invalid_operand")
        stage = "geometry_identity"
        serialized = BytesIO()
        if not isolated.exportBrep(serialized):
            raise ValueError("serialization_failed")
        brep_sha = hashlib.sha256(serialized.getvalue()).hexdigest()
        stage = "volume_properties"
        props = ocp.Properties()
        ocp.volume_properties(isolated.wrapped, props, True, False, False)
        volume = _number(float(props.Mass()) * scale**3, positive=True)
        point = props.CentreOfMass()
        center = [float(point.X())*scale, float(point.Y())*scale, float(point.Z())*scale]
        center = _vector(center)
        matrix = props.MatrixOfInertia()
        inertia = _tensor([[float(matrix.Value(i+1, j+1))*scale**5 for j in range(3)] for i in range(3)])
        stage = "surface_properties"
        surface = ocp.Properties()
        ocp.surface_properties(isolated.wrapped, surface, False, False)
        area = _number(float(surface.Mass()) * scale**2, positive=True)
        stage = "placement"
        rotation, translation = pose["rotation"], pose["translation_m"]
        center = _vector([sum(rotation[i][j]*center[j] for j in range(3))+translation[i] for i in range(3)])
        inertia = _tensor([[sum(rotation[i][k]*inertia[k][l]*rotation[j][l] for k in range(3) for l in range(3))
                            for j in range(3)] for i in range(3)])
        physical = _physical(volume, center, inertia, material, distribution, mass_override_kg, applicability_context)
        stage = "result_identity"
        identity = {"source": source, "operand_brep_sha256": brep_sha, "source_scale_to_m": scale,
                    "placement": pose, "frame": frame, "material": physical["material"],
                    "distribution": physical["distribution"], "mass_override": physical["mass_override"],
                    "applicability_context": physical.get("applicability_context"),
                    "settings": dict(_SETTINGS), "backend": deepcopy(result["backend"]),
                    "python_version": platform.python_version()}
        # Invalid physical inputs cannot alias the identity of missing physical inputs.
        cache_key = None if physical["status"] == "invalid" else _digest(identity)
        result.update(execution_status="completed", volume_m3=volume, area_m2=area,
                      centroid_m=center, inertia_centroid_m5=inertia, physical=physical,
                      validity={"status": "valid", "solid_count": 1}, identity=identity,
                      cache_key=cache_key, stage="complete")
        return result
    except Exception:
        result.update(stage=stage, error_code=stage + "_failed")
        return result


def _combine(weights, centers, tensors):
    total = _number(math.fsum(weights), positive=True)
    center = _vector([math.fsum(weight/total * point[i] for weight, point in zip(weights, centers)) for i in range(3)])
    shifted = []
    for weight, point, tensor in zip(weights, centers, tensors):
        delta = [point[i]-center[i] for i in range(3)]
        square = math.fsum(value*value for value in delta)
        shifted.append([[tensor[i][j]+weight*((square if i == j else 0)-delta[i]*delta[j])
                         for j in range(3)] for i in range(3)])
    inertia = _tensor([[math.fsum(a[i][j] for a in shifted) for j in range(3)] for i in range(3)])
    return total, center, inertia


def aggregate_characterizations(components, *, semantics, frame="world") -> dict:
    """Sum component integrals in one frame, never compute a geometric union.

    ``declared_non_overlapping`` records a caller assertion; no overlap test is
    performed. Component-sum area includes internal/contact surfaces. Incomplete
    coverage leaves whole-group quantities null and retains every component.
    """
    result = _result(frame)
    result.update(scope="component_group", semantics=semantics if isinstance(semantics, str) else None,
                  components=[], coverage={"requested": 0, "geometric_completed": 0,
                    "physical_mass_available": 0, "physical_full_available": 0,
                    "complete_geometry": False, "complete_physical": False})
    result["limitations"].extend(["component_sum_is_not_union", "surface_area_includes_internal_and_contact_faces",
                                 "non_overlap_not_tested"])
    try:
        if semantics not in ("component_sum", "declared_non_overlapping"):
            raise ValueError("invalid_semantics")
        if not isinstance(frame, str) or not frame.strip() or len(frame) > 256:
            raise ValueError("invalid_frame")
        if not isinstance(components, list) or not components or not all(isinstance(item, dict) for item in components):
            raise ValueError("invalid_components")
        result["components"] = _json_copy(components)
    except Exception:
        result["error_code"] = "invalid_inputs"
        return result
    coverage = result["coverage"]
    coverage["requested"] = len(components)
    volumes, areas, centers, inertias, masses, coms, physical_tensors = [], [], [], [], [], [], []
    invalid, missing_mass, missing_full, invalid_physical = [], [], [], []
    for index, item in enumerate(result["components"]):
        try:
            if (item.get("schema") != SCHEMA or item.get("execution_status") != "completed"
                    or item.get("frame") != frame or item.get("validity", {}).get("status") != "valid"
                    or item.get("backend", {}).get("name") != "OCP"
                    or item.get("backend", {}).get("authoritative") is not True):
                raise ValueError("invalid_component")
            volume, area = _number(item["volume_m3"], positive=True), _number(item["area_m2"], positive=True)
            center, inertia = _vector(item["centroid_m"]), _tensor(item["inertia_centroid_m5"])
            volumes.append(volume); areas.append(area); centers.append(center); inertias.append(inertia)
        except Exception:
            invalid.append(index)
            missing_mass.append(index); missing_full.append(index)
            continue
        physical = item.get("physical", {})
        if not isinstance(physical, dict):
            invalid_physical.append(index)
            physical = {}
        try:
            mass = _number(physical["mass_kg"], positive=True)
            if physical.get("status") not in ("computed", "partial"):
                raise ValueError("invalid_mass")
            masses.append(mass)
        except Exception:
            missing_mass.append(index); missing_full.append(index)
            continue
        try:
            com, tensor = _vector(physical["center_of_mass_m"]), _tensor(physical["inertia_centroid_kg_m2"])
            if physical.get("status") != "computed":
                raise ValueError("invalid_distribution")
            coms.append(com); physical_tensors.append(tensor)
        except Exception:
            missing_full.append(index)
    coverage.update(geometric_completed=len(volumes), physical_mass_available=len(masses),
                    physical_full_available=len(coms), complete_geometry=not invalid, complete_physical=not missing_full)
    result["validity"] = {"status": "partial" if invalid else "valid", "solid_count": None,
                          "invalid_component_indices": invalid}
    physical = result["physical"]
    physical.update(assumed=semantics == "declared_non_overlapping" or any(
                        item["physical"].get("assumed", False) for item in result["components"]
                        if isinstance(item.get("physical"), dict)),
                    assumptions=[semantics, "parallel_axis_sum_of_component_estimates", "non_overlap_not_tested"],
                    missing=[name for name, items in (("component_masses", missing_mass), ("component_distributions", missing_full)) if items],
                    missing_mass_indices=missing_mass, missing_distribution_indices=missing_full, mass_basis="component_sum",
                    invalid_component_physical_indices=invalid_physical,
                    error_code="invalid_component_physical" if invalid_physical else None)
    try:
        if not invalid:
            volume, center, inertia = _combine(volumes, centers, inertias)
            result.update(volume_m3=volume, area_m2=_number(math.fsum(areas), positive=True),
                          centroid_m=center, inertia_centroid_m5=inertia)
        if not missing_mass:
            physical.update(mass_kg=_number(math.fsum(masses), positive=True), status="partial")
        if not missing_full:
            mass, center, inertia = _combine(masses, coms, physical_tensors)
            physical.update(status="computed", mass_kg=mass, center_of_mass_m=center, inertia_centroid_kg_m2=inertia)
        result["identity"] = {"components_sha256": _digest(result["components"]), "semantics": semantics,
                              "frame": frame, "settings": dict(_SETTINGS), "python_version": platform.python_version()}
        result["cache_key"] = _digest(result["identity"])
        result.update(execution_status="partial" if invalid else "completed", stage="complete",
                      error_code="incomplete_geometry" if invalid else None)
    except Exception:
        result.update(volume_m3=None, area_m2=None, centroid_m=None, inertia_centroid_m5=None,
                      physical=_empty_physical(), execution_status="failed", stage="aggregation", error_code="aggregation_failed")
        coverage.update(complete_geometry=False, complete_physical=False)
    return result


def condition_physical_properties(geometric_result, *, material=None, distribution=None,
                                  mass_override_kg=None, applicability_context=None) -> dict:
    """Apply supplied physical assumptions to a copied geometric record, without OCP.

    For groups, uniformity is over the component-sum volume measure: overlapping
    component regions count once per component, never as a union. An override is
    a single group mass. Original component-level coverage is retained separately
    from ``physical.coverage_complete`` for this group-level conditioning.
    """
    try:
        result = _json_copy(geometric_result)
        if not isinstance(result, dict) or result.get("schema") != SCHEMA:
            raise ValueError("invalid_geometry_record")
    except Exception:
        result = _result(None)
        result.update(stage="physical_conditioning", error_code="invalid_geometry_record")
        return result
    scope = result.get("scope")
    try:
        if (result.get("execution_status") != "completed" or result.get("validity", {}).get("status") != "valid"
                or not isinstance(result.get("frame"), str) or not result["frame"].strip()
                or result.get("backend", {}).get("name") != "OCP"
                or result.get("backend", {}).get("authoritative") is not True):
            raise ValueError("incomplete_geometry")
        if scope == "single_valid_solid":
            if result["validity"].get("solid_count") != 1:
                raise ValueError("invalid_solid_count")
        elif scope == "component_group":
            if (result.get("semantics") not in ("component_sum", "declared_non_overlapping")
                    or result.get("coverage", {}).get("complete_geometry") is not True):
                raise ValueError("incomplete_component_sum")
        else:
            raise ValueError("unsupported_geometry_scope")
        volume = _number(result["volume_m3"], positive=True)
        _number(result["area_m2"], positive=True)
        center, inertia = _vector(result["centroid_m"]), _tensor(result["inertia_centroid_m5"])
    except Exception:
        result["physical"] = _empty_physical()
        result["physical"].update(status="unsupported", error_code="complete_valid_geometry_required",
                                  conditioning_scope=scope, coverage_complete=False)
        result["cache_key"] = None
        return result
    physical = _physical(volume, center, inertia, material, distribution, mass_override_kg, applicability_context)
    physical.update(conditioning_scope="component_sum" if scope == "component_group" else "single_solid",
                    coverage_complete=physical["status"] == "computed")
    if scope == "component_group":
        physical["assumptions"].extend(["group_mass_override_applies_once", "component_sum_is_not_union"])
        if physical["status"] == "computed":
            physical["assumptions"].extend(["uniform_over_component_sum_measure",
                                            "overlapping_component_regions_counted_per_component"])
        if result["semantics"] == "declared_non_overlapping":
            physical["assumptions"].append("non_overlap_is_caller_asserted_not_tested")
            physical["assumed"] = True
    result["physical"] = physical
    previous_identity = result.get("identity")
    if isinstance(previous_identity, dict) and previous_identity.get("conditioning_algorithm") == "uniform-physical-v1":
        previous_identity = previous_identity.get("geometric_input_identity")
    elif isinstance(previous_identity, dict):
        previous_identity = {key: value for key, value in previous_identity.items()
                             if key not in {"material", "distribution", "mass_override", "applicability_context"}}
    identity = {"conditioning_algorithm": "uniform-physical-v1", "geometric_input_identity": previous_identity,
                "geometry": {key: result.get(key) for key in ("scope", "volume_m3", "area_m2", "centroid_m",
                            "inertia_centroid_m5", "frame", "validity", "backend", "semantics")},
                "material": physical["material"], "distribution": physical["distribution"],
                "mass_override": physical["mass_override"], "applicability_context": physical.get("applicability_context"),
                "python_version": platform.python_version()}
    result["identity"] = identity
    result["cache_key"] = None if physical["status"] == "invalid" else _digest(identity)
    return result
