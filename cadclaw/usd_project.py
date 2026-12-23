"""Optional OpenUSD composition adapter for authored STEP projects.

USD owns hierarchy, occurrence transforms and explicitly versioned custom
engineering metadata. Authored STEP bytes remain the geometry authority; this
adapter neither imports CAD nor maps custom records to UsdPhysics schemas.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace

from .project import validate_project_manifest

USD_SCHEMA = "cadclaw.usd_project.v1"
_ROOT = "/Project"
_SOURCES = _ROOT + "/Sources"
_OCCURRENCES = _ROOT + "/Occurrences"
_MATRIX_TOLERANCE = 1e-9


class USDUnavailableError(RuntimeError):
    """The optional OpenUSD Python runtime is unavailable."""


class USDProjectError(ValueError):
    """The USD document is outside the supported project composition contract."""


def _usd():
    try:
        from pxr import Gf, Sdf, Usd, UsdGeom
    except ImportError:
        raise USDUnavailableError("OpenUSD Python bindings (pxr) are required for USD project mode") from None
    return SimpleNamespace(Gf=Gf, Sdf=Sdf, Usd=Usd, UsdGeom=UsdGeom)


def _path(value):
    path = Path(value)
    if path.suffix.lower() not in {".usd", ".usda", ".usdc"}:
        raise USDProjectError("project path must use a local .usd, .usda or .usdc file")
    if str(value).startswith(("\\\\", "//")) or "://" in str(value):
        raise USDProjectError("nonlocal project paths are unsupported")
    return path.resolve()


def _name(prefix, identity):
    return prefix + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _json_value(text):
    def unique(items):
        result = {}
        for key, value in items:
            if key in result:
                raise USDProjectError("duplicate engineering metadata key")
            result[key] = value
        return result
    try:
        return json.loads(text, object_pairs_hook=unique,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (TypeError, ValueError, RecursionError):
        raise USDProjectError("invalid engineering metadata JSON") from None


def _matrix_rows(transform):
    # Gf uses row vectors. The public manifest uses active column vectors.
    rotation, translation = transform["rotation"], transform["translation_m"]
    return [[rotation[j][i] for j in range(3)] + [0.0] for i in range(3)] + [list(translation) + [1.0]]


def _transform(matrix):
    rows = [[float(matrix[i][j]) for j in range(4)] for i in range(4)]
    if (any(not math.isfinite(value) for row in rows for value in row)
            or any(abs(rows[i][3]) > _MATRIX_TOLERANCE for i in range(3))
            or abs(rows[3][3] - 1.0) > _MATRIX_TOLERANCE):
        raise USDProjectError("nonfinite or nonaffine occurrence transform")
    # Shared project validation rejects scale, shear and reflection in rotation.
    return {"rotation": [[rows[j][i] for j in range(3)] for i in range(3)],
            "translation_m": rows[3][:3]}


def _set(prim, name, kind, value):
    if not prim.CreateAttribute(name, kind, custom=True).Set(value):
        raise USDProjectError("could not author project attribute")


def write_project(path, manifest):
    """Write a genuine USD hierarchy with internal source instances.

    The destination must not exist. Source STEP files are referenced, never
    copied or reconstructed; source-byte validation belongs to the shared core.
    """
    manifest = validate_project_manifest(manifest)
    target = _path(path)
    if target.exists():
        raise FileExistsError("USD project destination already exists")
    api = _usd()
    stage = api.Usd.Stage.CreateInMemory()
    api.UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    api.UsdGeom.SetStageUpAxis(stage, api.UsdGeom.Tokens.z)
    root = api.UsdGeom.Scope.Define(stage, _ROOT).GetPrim()
    stage.SetDefaultPrim(root)
    kinds = api.Sdf.ValueTypeNames
    _set(root, "cadclaw:project:schema", kinds.String, USD_SCHEMA)
    _set(root, "cadclaw:project:manifestSchema", kinds.String, manifest["schema"])
    _set(root, "cadclaw:project:engineeringRecords", kinds.String, _json(manifest["engineering_records"]))
    _set(root, "cadclaw:project:analysisReferences", kinds.String, _json(manifest["analysis_references"]))
    api.UsdGeom.Scope.Define(stage, _SOURCES)
    api.UsdGeom.Scope.Define(stage, _OCCURRENCES)
    source_paths = {}
    for ordinal, source in enumerate(manifest["sources"]):
        source_path = _SOURCES + "/" + _name("s_", source["id"])
        source_paths[source["id"]] = source_path
        prim = api.UsdGeom.Xform.Define(stage, source_path).GetPrim()
        for key in ("id", "sha256", "revision", "geometry_units"):
            _set(prim, "cadclaw:source:" + key, kinds.String, source[key])
        _set(prim, "cadclaw:source:path", kinds.Asset, api.Sdf.AssetPath(source["path"]))
        _set(prim, "cadclaw:source:ordinal", kinds.Int, ordinal)
    by_id = {item["id"]: item for item in manifest["occurrences"]}
    occurrence_paths = {}
    def occurrence_path(identity):
        if identity not in occurrence_paths:
            parent = by_id[identity]["parent_id"]
            base = _OCCURRENCES if parent is None else occurrence_path(parent)
            occurrence_paths[identity] = base + "/" + _name("o_", identity)
        return occurrence_paths[identity]
    for ordinal, occurrence in enumerate(manifest["occurrences"]):
        prim_path = occurrence_path(occurrence["id"])
        xform = api.UsdGeom.Xform.Define(stage, prim_path)
        prim = xform.GetPrim()
        _set(prim, "cadclaw:occurrence:id", kinds.String, occurrence["id"])
        _set(prim, "cadclaw:occurrence:ordinal", kinds.Int, ordinal)
        if occurrence["group_index"] is not None:
            _set(prim, "cadclaw:occurrence:group_index", kinds.Int64, occurrence["group_index"])
        matrix = api.Gf.Matrix4d(*[value for row in _matrix_rows(occurrence["transform"]) for value in row])
        xform.AddTransformOp().Set(matrix)
        if occurrence["source_id"] is not None:
            instance = api.UsdGeom.Xform.Define(stage, prim_path + "/Source").GetPrim()
            instance.GetReferences().AddInternalReference(source_paths[occurrence["source_id"]])
            instance.SetInstanceable(True)
    # Export the actual stage using OpenUSD's file-format writer. Exclusive create
    # reserves the destination so an existing artifact is never replaced.
    with target.open("xb"):
        pass
    try:
        if not stage.GetRootLayer().Export(str(target)):
            raise USDProjectError("could not export USD project")
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def _check_layer(layer, api):
    # Inspect concrete Sdf arcs before stage composition. Asset-valued STEP
    # provenance is not a USD layer dependency and must remain usable.
    if layer.subLayerPaths:
        raise USDProjectError("external USD composition is unsupported")
    pending = list(layer.rootPrims)
    while pending:
        spec = pending.pop()
        pending.extend(spec.nameChildren.values())
        if (spec.specifier != api.Sdf.SpecifierDef or spec.active is False
                or len(spec.variantSets) or len(spec.variantSelections)
                or spec.inheritPathList.GetAddedOrExplicitItems()
                or spec.specializesList.GetAddedOrExplicitItems()
                or spec.payloadList.GetAddedOrExplicitItems() or spec.HasInfo("clips")):
            raise USDProjectError("unsupported USD composition")
        refs = spec.referenceList.GetAddedOrExplicitItems()
        if refs and (spec.name != "Source" or not str(spec.path).startswith(_OCCURRENCES + "/")):
            raise USDProjectError("references are only allowed on occurrence source instances")
        if len(refs) > 1 or any(ref.assetPath or ref.layerOffset != api.Sdf.LayerOffset() for ref in refs):
            raise USDProjectError("unsupported source reference")


def _properties(prim, expected, optional=()):
    actual = {str(prop.GetName()) for prop in prim.GetAuthoredProperties()}
    if not set(expected) <= actual or actual - set(expected) - set(optional):
        raise USDProjectError("unsupported or missing prim properties")
    if prim.GetAppliedSchemas():
        raise USDProjectError("applied schemas are outside the project metadata contract")
    for attribute in prim.GetAttributes():
        if attribute.GetNumTimeSamples() or attribute.GetConnections():
            raise USDProjectError("animated or connected attributes are unsupported")


def _get(prim, name, expected_type):
    attribute = prim.GetAttribute(name)
    if not attribute or attribute.GetTypeName() != expected_type:
        raise USDProjectError("incorrect project attribute type")
    value = attribute.Get()
    if value is None:
        raise USDProjectError("missing project attribute value")
    return value


def _ordered(records):
    ordinals = [ordinal for ordinal, _ in records]
    if sorted(ordinals) != list(range(len(records))):
        raise USDProjectError("duplicate or missing record ordinal")
    return [record for _, record in sorted(records)]


def read_project(path):
    """Reconstruct a validated manifest from actual USD prims and local matrices.

    Only this versioned, local, static composition subset is accepted. USD does
    not make STEP material/analysis data survive an ordinary geometry export.
    """
    api, source = _usd(), _path(path)
    layer = api.Sdf.Layer.OpenAsAnonymous(str(source))
    if not layer:
        raise USDProjectError("cannot open USD project")
    _check_layer(layer, api)
    stage = api.Usd.Stage.Open(layer)
    if (not stage or not stage.HasAuthoredMetadata("metersPerUnit")
            or api.UsdGeom.GetStageMetersPerUnit(stage) != 1.0
            or not stage.HasAuthoredMetadata("upAxis")
            or api.UsdGeom.GetStageUpAxis(stage) != api.UsdGeom.Tokens.z):
        raise USDProjectError("USD project requires explicit metre units and Z up axis")
    root = stage.GetPrimAtPath(_ROOT)
    if (not root or root.GetTypeName() != "Scope" or stage.GetDefaultPrim() != root
            or [str(prim.GetPath()) for prim in stage.GetPseudoRoot().GetChildren()] != [_ROOT]
            or {str(prim.GetPath()) for prim in root.GetChildren()} != {_SOURCES, _OCCURRENCES}):
        raise USDProjectError("unsupported project hierarchy")
    root_fields = {"cadclaw:project:" + name for name in
                   ("schema", "manifestSchema", "engineeringRecords", "analysisReferences")}
    _properties(root, root_fields)
    kinds = api.Sdf.ValueTypeNames
    if _get(root, "cadclaw:project:schema", kinds.String) != USD_SCHEMA:
        raise USDProjectError("unsupported USD project schema")
    manifest = {"schema": _get(root, "cadclaw:project:manifestSchema", kinds.String),
                "units": "m", "up_axis": "Z", "sources": [], "occurrences": [],
                "engineering_records": _json_value(_get(root, "cadclaw:project:engineeringRecords", kinds.String)),
                "analysis_references": _json_value(_get(root, "cadclaw:project:analysisReferences", kinds.String))}
    for path_name in (_SOURCES, _OCCURRENCES):
        scope = stage.GetPrimAtPath(path_name)
        if scope.GetTypeName() != "Scope":
            raise USDProjectError("invalid project scope")
        _properties(scope, ())
    source_fields = {"cadclaw:source:" + name for name in ("id", "path", "sha256", "revision", "geometry_units", "ordinal")}
    sources, source_by_path = [], {}
    for prim in stage.GetPrimAtPath(_SOURCES).GetChildren():
        if prim.GetTypeName() != "Xform" or prim.GetChildren() or prim.IsInstanceable():
            raise USDProjectError("invalid authored source definition")
        _properties(prim, source_fields)
        record = {key: _get(prim, "cadclaw:source:" + key, kinds.String)
                  for key in ("id", "sha256", "revision", "geometry_units")}
        record["path"] = _get(prim, "cadclaw:source:path", kinds.Asset).path
        ordinal = _get(prim, "cadclaw:source:ordinal", kinds.Int)
        sources.append((ordinal, record))
        source_by_path[str(prim.GetPath())] = record["id"]
    manifest["sources"] = _ordered(sources)
    occurrences = []
    pending = [(prim, None) for prim in stage.GetPrimAtPath(_OCCURRENCES).GetChildren()]
    while pending:
        prim, parent_id = pending.pop()
        if prim.GetTypeName() != "Xform" or prim.IsInstanceable():
            raise USDProjectError("invalid occurrence prim")
        fields = {"cadclaw:occurrence:id", "cadclaw:occurrence:ordinal", "xformOp:transform", "xformOpOrder"}
        _properties(prim, fields, ("cadclaw:occurrence:group_index",))
        xform = api.UsdGeom.Xformable(prim)
        operations = xform.GetOrderedXformOps()
        if (xform.GetResetXformStack() or len(operations) != 1
                or operations[0].GetOpName() != "xformOp:transform"
                or operations[0].IsInverseOp()):
            raise USDProjectError("unsupported occurrence transform stack")
        identity = _get(prim, "cadclaw:occurrence:id", kinds.String)
        record = {"id": identity, "parent_id": parent_id, "source_id": None, "group_index": None,
                  "transform": _transform(xform.GetLocalTransformation())}
        ordinal = _get(prim, "cadclaw:occurrence:ordinal", kinds.Int)
        if prim.HasAttribute("cadclaw:occurrence:group_index"):
            record["group_index"] = _get(prim, "cadclaw:occurrence:group_index", kinds.Int64)
        for child in prim.GetChildren():
            if child.GetName() != "Source":
                pending.append((child, identity))
                continue
            spec = layer.GetPrimAtPath(child.GetPath())
            refs = spec.referenceList.GetAddedOrExplicitItems()
            if (not child.IsInstanceable() or child.GetTypeName() != "Xform" or len(refs) != 1
                    or str(refs[0].primPath) not in source_by_path or child.GetChildren()
                    or len(spec.properties)):
                raise USDProjectError("invalid source instance composition")
            # Definitions contain source metadata only; occurrence-local opinions
            # cannot override the referenced source identity or add transforms.
            _properties(child, source_fields)
            record["source_id"] = source_by_path[str(refs[0].primPath)]
        occurrences.append((ordinal, record))
    manifest["occurrences"] = _ordered(occurrences)
    return validate_project_manifest(manifest)
