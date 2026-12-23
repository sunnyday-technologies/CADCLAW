"""CadQuery assembly compiler skeleton for CADCLAW assembly specs.

The first implementation slice focuses on deterministic source resolution and
dry-run reporting. Full geometry export is deliberately small and explicit:
place authored STEP assets with declared transforms, then write the configured
non-authoritative STEP path.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass, field
import csv
import hashlib
from itertools import combinations
import math
import os
from pathlib import Path
import json
import time
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import yaml

from .assembly_spec import AssemblySpec, Instance, ReviewView, Transform, load_assembly_spec
from .connector_metadata import ConnectorMetadata, load_connector_metadata
from .findings import ConfidenceBudget, Finding, Report, Severity


DESIGN_INVENTORY_VERSION = "design_inventory.v0.1"
GENERATED_SOURCE_PREFIXES = ("generated:", "parametric:", "placeholder:")
_INTERFERENCE_PAIR_DETAIL_LIMIT = 10_000


@dataclass(frozen=True)
class ResolvedInstance:
    id: str
    role: str
    source_ref: str
    resolved_path: str
    exists: bool
    transform: Dict[str, object]
    color_label: Optional[str] = None
    connector_metadata: str = "not_checked"


@dataclass(frozen=True)
class AssemblyBuildPlan:
    spec_path: str
    output_step: str
    dry_run: bool
    instances: List[ResolvedInstance]
    connector_metadata_path: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "schema_version": DESIGN_INVENTORY_VERSION,
            "spec_path": self.spec_path,
            "output_step": self.output_step,
            "dry_run": self.dry_run,
            "connector_metadata_path": self.connector_metadata_path,
            "instances": [asdict(instance) for instance in self.instances],
        }


@dataclass(frozen=True)
class ReviewViewOutput:
    name: str
    view: str
    output_path: str
    width: int
    height: int
    rendered: bool
    message: Optional[str] = None
    view_state: Dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class AssemblySequenceStepOutput:
    id: str
    title: str
    step_index: int
    instance_ids: List[str]
    cumulative_instance_ids: List[str]
    output_step: Optional[str]
    review_views: List[ReviewViewOutput]
    validation_status: str = "not_run"
    repair_suggestions: List[str] = field(default_factory=list)
    notes: Optional[str] = None
    validation: Dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class PlacedInstanceShape:
    id: str
    role: str
    source_ref: str
    shape: object


@dataclass
class SourceGeometryContext:
    """Invocation-scoped authored prototypes, keyed by bytes and import settings.

    CadQuery transforms copy geometry; callers receive a new Workplane container
    and never change the stored prototype. A source changed during the invocation
    is rejected, including on transformed-shape cache hits. No state survives a
    build/check/sequence invocation.
    """

    snapshots: Dict[str, str] = field(default_factory=dict)
    prototypes: Dict[Tuple[str, str], Tuple[object, ...]] = field(default_factory=dict)
    imports: int = 0
    hits: int = 0

    @staticmethod
    def _digest(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def capture_plan(self, plan: AssemblyBuildPlan) -> None:
        for value in sorted({instance.resolved_path for instance in plan.instances if instance.exists}):
            path = Path(value).resolve()
            key = str(path)
            digest = self._digest(path)
            previous = self.snapshots.setdefault(key, digest)
            if previous != digest:
                raise RuntimeError(f"authored STEP changed during invocation: {_display_path(path)}")

    def validate(self) -> None:
        for value, expected in self.snapshots.items():
            path = Path(value)
            if self._digest(path) != expected:
                raise RuntimeError(f"authored STEP changed during invocation: {_display_path(path)}")

    def load(self, source_path: Path):
        import cadquery as cq

        path = source_path.resolve()
        digest = self._digest(path)
        expected = self.snapshots.setdefault(str(path), digest)
        if digest != expected:
            raise RuntimeError(f"authored STEP changed during invocation: {_display_path(path)}")
        key = (digest, "cadquery.importers.importStep:default")
        prototype = self.prototypes.get(key)
        if prototype is None:
            source = cq.importers.importStep(str(path))
            if self._digest(path) != digest:
                raise RuntimeError(f"authored STEP changed during import: {_display_path(path)}")
            prototype = tuple(source.vals())
            self.prototypes[key] = prototype
            self.imports += 1
        else:
            self.hits += 1
        return cq.Workplane("XY").newObject(list(prototype))


@dataclass
class GeometryShapeCache:
    """Per-run cache for transformed instance shapes used by validation gates."""

    records_by_key: Dict[Tuple[str, ...], Tuple[List[PlacedInstanceShape], List[Finding]]] = field(
        default_factory=dict
    )
    requests: int = 0
    hits: int = 0
    misses: int = 0
    loaded_instances: int = 0
    source_geometry: SourceGeometryContext = field(default_factory=SourceGeometryContext)

    def key_for(self, instance_ids: Iterable[str] | None) -> Tuple[str, ...]:
        if instance_ids is None:
            return ("<all>",)
        return tuple(sorted(set(str(value) for value in instance_ids)))

    def to_dict(self) -> dict:
        return {
            "requests": self.requests,
            "hits": self.hits,
            "misses": self.misses,
            "loaded_instances": self.loaded_instances,
            "cached_instance_sets": len(self.records_by_key),
            "source_imports": self.source_geometry.imports,
            "source_hits": self.source_geometry.hits,
        }


@dataclass(frozen=True)
class CylindricalFeature:
    instance_id: str
    source_ref: str
    center_mm: Tuple[float, float, float]
    axis: Tuple[float, float, float]
    radius_mm: float


@dataclass(frozen=True)
class InterferenceRepair:
    target_id: str
    axis: str
    shift_mm: float
    overlap_dims: Tuple[float, float, float]
    basis: str


def _shape_bbox(shape) -> List[float]:
    bb = shape.BoundingBox()
    return [
        round(bb.xmin, 3),
        round(bb.ymin, 3),
        round(bb.zmin, 3),
        round(bb.xmax, 3),
        round(bb.ymax, 3),
        round(bb.zmax, 3),
    ]


def _as_posix(path: Path) -> str:
    return path.as_posix()


def _display_path(path: Path) -> str:
    if path.is_absolute():
        try:
            return Path(os.path.relpath(path, Path.cwd())).as_posix()
        except ValueError:
            return path.as_posix()
    return path.as_posix()


def _resolve_config_path(value: str, spec_dir: Path) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    cwd_candidate = Path.cwd() / path
    if cwd_candidate.exists():
        return cwd_candidate
    return spec_dir / path


def _resolve_output_path(value: str) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    return Path.cwd() / path


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a.resolve(strict=False))) == os.path.normcase(
        str(b.resolve(strict=False))
    )


def _ordered_unique(values: Iterable[str]) -> List[str]:
    seen = set()
    ordered: List[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered


def _has_explicit_spacers(spec: AssemblySpec) -> bool:
    return any("spacer" in instance.role.lower() for instance in spec.instances)


def _requested_validation_checks(spec: AssemblySpec) -> set[str]:
    raw = spec.validation.get("run_checks", [])
    if not isinstance(raw, list):
        return set()
    return {str(item).strip().lower() for item in raw if str(item).strip()}


def _validation_section(spec: AssemblySpec, name: str) -> dict:
    raw = spec.validation.get(name, {})
    return raw if isinstance(raw, dict) else {}


def _load_manifest_sources(manifest_paths: Iterable[str], spec_dir: Path) -> Dict[str, str]:
    sources: Dict[str, str] = {}
    for manifest_path in manifest_paths:
        path = _resolve_config_path(manifest_path, spec_dir)
        if not path.exists():
            continue
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        for entry in data.get("components", []):
            entry_id = entry.get("id")
            source_path = entry.get("source_path")
            if entry_id and source_path:
                sources[str(entry_id)] = str(source_path)
    return sources


def _protected_output_findings(spec: AssemblySpec, spec_dir: Path) -> List[Finding]:
    output = _resolve_output_path(spec.outputs.step)
    findings: List[Finding] = []
    for protected_value in spec.protected_paths:
        protected = _resolve_config_path(protected_value, spec_dir)
        if _same_path(output, protected):
            findings.append(Finding(
                id="assemble.protected_output_path",
                category="assemble",
                severity=Severity.FAIL,
                message=f"output STEP would overwrite protected CAD export: {spec.outputs.step}",
                suggested_fix="Set outputs.step to a generated build path outside protected CAD exports.",
                evidence={
                    "output_step": _display_path(output),
                    "protected_path": _display_path(protected),
                },
            ))
    return findings


def _generation_policy_findings(plan: AssemblyBuildPlan) -> List[Finding]:
    findings: List[Finding] = []
    for instance in plan.instances:
        source = instance.source_ref.strip().lower()
        if source.startswith(GENERATED_SOURCE_PREFIXES):
            findings.append(Finding(
                id="assemble.generated_geometry_blocked",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{instance.id}: generated geometry source is not allowed in assembly specs",
                suggested_fix=(
                    "Use an authored STEP source_path/component_id, or explicitly add a "
                    "future stock-only generator contract for this part."
                ),
                evidence={
                    "instance": instance.id,
                    "source_ref": instance.source_ref,
                    "blocked_prefixes": list(GENERATED_SOURCE_PREFIXES),
                },
            ))
    return findings


def _candidate_paths(source_ref: str, spec: AssemblySpec, spec_dir: Path) -> List[Path]:
    source = Path(source_ref)
    if source.is_absolute():
        return [source]

    candidates: List[Path] = [
        Path.cwd() / source,
        spec_dir / source,
    ]
    source_posix = source.as_posix()
    for root_value in spec.component_roots:
        root = _resolve_config_path(root_value, spec_dir)
        candidates.append(root / source)
        if source_posix.startswith("CAD/"):
            candidates.append(root.parent / source)
            candidates.append(root / Path(source_posix.removeprefix("CAD/")))
    return candidates


def resolve_source_path(source_ref: str, spec: AssemblySpec, spec_dir: Path) -> Path:
    candidates = _candidate_paths(source_ref, spec, spec_dir)
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def _instance_source_ref(
    instance: Instance,
    manifest_sources: Dict[str, str],
) -> Optional[str]:
    if instance.source_path:
        return instance.source_path
    if instance.component_id:
        return manifest_sources.get(instance.component_id)
    return None


def _metadata_status(
    instance: Instance,
    source_ref: str,
    metadata: Optional[ConnectorMetadata],
) -> str:
    if metadata is None:
        return "not_provided"
    keys = metadata.component_keys()
    if instance.component_id and instance.component_id in keys:
        return "available"
    if source_ref in keys or Path(source_ref).as_posix() in keys:
        return "available"
    return "missing"


def plan_assembly_build(
    spec_path: str | Path,
    connector_metadata_path: str | Path | None = None,
    dry_run: bool = True,
) -> AssemblyBuildPlan:
    spec_file = Path(spec_path)
    spec_dir = spec_file.resolve().parent
    spec = _resolved_spec(spec_file)
    manifest_sources = _load_manifest_sources(spec.manifests, spec_dir)
    metadata_value = connector_metadata_path or spec.connector_metadata
    metadata_path = (
        _resolve_config_path(str(metadata_value), spec_dir)
        if metadata_value else None
    )
    metadata = load_connector_metadata(metadata_path) if metadata_path else None

    resolved: List[ResolvedInstance] = []
    for instance in spec.instances:
        source_ref = _instance_source_ref(instance, manifest_sources)
        if source_ref is None:
            source_ref = instance.component_id or "<missing-source>"
            resolved_path = Path(source_ref)
            exists = False
        else:
            resolved_path = resolve_source_path(source_ref, spec, spec_dir)
            exists = resolved_path.exists()
        transform = instance.transform.model_dump()
        resolved.append(ResolvedInstance(
            id=instance.id,
            role=instance.role,
            source_ref=source_ref,
            resolved_path=_display_path(resolved_path),
            exists=exists,
            transform=transform,
            color_label=instance.color_label,
            connector_metadata=_metadata_status(instance, source_ref, metadata),
        ))

    return AssemblyBuildPlan(
        spec_path=_as_posix(spec_file),
        output_step=spec.outputs.step,
        dry_run=dry_run,
        instances=resolved,
        connector_metadata_path=_display_path(metadata_path) if metadata_path else None,
    )


def _apply_transform(workplane, transform: Transform):
    rx, ry, rz = transform.rotate_deg
    tx, ty, tz = transform.translate_mm
    ox, oy, oz = transform.source_origin_mm
    result = workplane
    if ox or oy or oz:
        result = result.translate((-ox, -oy, -oz))
    if transform.scale != 1.0:
        import cadquery as cq

        result = cq.Workplane("XY").newObject([
            shape.scale(transform.scale) for shape in result.vals()
        ])
    if rx:
        result = result.rotate((0, 0, 0), (1, 0, 0), rx)
    if ry:
        result = result.rotate((0, 0, 0), (0, 1, 0), ry)
    if rz:
        result = result.rotate((0, 0, 0), (0, 0, 1), rz)
    return result.translate((tx, ty, tz))


def _rotate_point(
    point: Tuple[float, float, float],
    axis: str,
    degrees: float,
) -> Tuple[float, float, float]:
    if not degrees:
        return point
    radians = math.radians(degrees)
    c = math.cos(radians)
    s = math.sin(radians)
    x, y, z = point
    if axis == "x":
        return (x, y * c - z * s, y * s + z * c)
    if axis == "y":
        return (x * c + z * s, y, -x * s + z * c)
    return (x * c - y * s, x * s + y * c, z)


def _apply_transform_to_point(
    point: Iterable[float],
    transform: Transform,
) -> Tuple[float, float, float]:
    x, y, z = [float(value) for value in point]
    rx, ry, rz = transform.rotate_deg
    tx, ty, tz = transform.translate_mm
    ox, oy, oz = transform.source_origin_mm
    scaled = (
        (x - ox) * transform.scale,
        (y - oy) * transform.scale,
        (z - oz) * transform.scale,
    )
    rotated = _rotate_point(scaled, "x", rx)
    rotated = _rotate_point(rotated, "y", ry)
    rotated = _rotate_point(rotated, "z", rz)
    return (rotated[0] + tx, rotated[1] + ty, rotated[2] + tz)


def _apply_transform_to_vector(
    vector: Iterable[float],
    transform: Transform,
) -> Tuple[float, float, float]:
    x, y, z = [float(value) for value in vector]
    rx, ry, rz = transform.rotate_deg
    rotated = _rotate_point((x, y, z), "x", rx)
    rotated = _rotate_point(rotated, "y", ry)
    return _rotate_point(rotated, "z", rz)


def _normalize_vector(vector: Iterable[float]) -> Tuple[float, float, float] | None:
    x, y, z = [float(value) for value in vector]
    mag = math.sqrt(x * x + y * y + z * z)
    if mag <= 1e-9:
        return None
    return (x / mag, y / mag, z / mag)


def _angle_between_vectors(
    a: Tuple[float, float, float],
    b: Tuple[float, float, float],
) -> float:
    dot = max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b))))
    return math.degrees(math.acos(dot))


def _connector_components_by_source(
    spec: AssemblySpec,
    spec_path: Path,
) -> Dict[str, object]:
    if not spec.connector_metadata:
        return {}
    metadata_path = _resolve_config_path(
        spec.connector_metadata, spec_path.resolve().parent
    )
    if not metadata_path.exists():
        return {}
    try:
        metadata = load_connector_metadata(metadata_path)
    except Exception:
        return {}
    by_key: Dict[str, object] = {}
    for component in metadata.components:
        by_key[component.id] = component
        if component.component_id:
            by_key[component.component_id] = component
        if component.source_path:
            by_key[Path(component.source_path).as_posix()] = component
    return by_key


def _instance_source_ref_for_matching(
    instance: Instance,
    manifest_sources: Dict[str, str],
) -> Optional[str]:
    if instance.source_path:
        return Path(instance.source_path).as_posix()
    if instance.component_id and instance.component_id in manifest_sources:
        return Path(manifest_sources[instance.component_id]).as_posix()
    return None


def _connector_frame_origin(
    spec: AssemblySpec,
    spec_path: Path,
    component_by_key: Dict[str, object],
    manifest_sources: Dict[str, str],
    instance: Instance,
    frame_id: str,
) -> Optional[Tuple[float, float, float]]:
    keys = []
    if instance.component_id:
        keys.append(instance.component_id)
    source_ref = _instance_source_ref_for_matching(instance, manifest_sources)
    if source_ref:
        keys.append(source_ref)
    component = None
    for key in keys:
        component = component_by_key.get(key)
        if component is not None:
            break
    if component is None:
        return None
    for frame in component.frames:
        if frame.id == frame_id:
            return _apply_transform_to_point(frame.origin_mm, instance.transform)
    return None


def _component_for_instance(
    component_by_key: Dict[str, object],
    manifest_sources: Dict[str, str],
    instance: Instance,
) -> Optional[object]:
    keys: List[str] = []
    if instance.component_id:
        keys.append(instance.component_id)
    source_ref = _instance_source_ref_for_matching(instance, manifest_sources)
    if source_ref:
        keys.append(source_ref)
    for key in keys:
        component = component_by_key.get(key)
        if component is not None:
            return component
    return None


def _frame_local_origin(component: object, frame_id: str) -> Optional[Tuple[float, float, float]]:
    for frame in component.frames:
        if frame.id == frame_id:
            return tuple(float(value) for value in frame.origin_mm)
    return None


def _topo_order_instances(
    instances: List[Instance],
) -> Tuple[List[str], set[str]]:
    """Return (resolved_order, cycle_ids): parents (place_relative_to.ref) first."""
    by_id = {instance.id: instance for instance in instances}
    state: Dict[str, int] = {}
    order: List[str] = []
    cycle_ids: set[str] = set()

    def visit(instance_id: str, stack: List[str]) -> None:
        status = state.get(instance_id, 0)
        if status == 2:
            return
        if status == 1:
            start = stack.index(instance_id) if instance_id in stack else 0
            cycle_ids.update(stack[start:] + [instance_id])
            return
        instance = by_id.get(instance_id)
        if instance is None:
            return
        state[instance_id] = 1
        placement = instance.place_relative_to
        if placement is not None and placement.ref in by_id:
            visit(placement.ref, stack + [instance_id])
        state[instance_id] = 2
        order.append(instance_id)

    for instance in instances:
        visit(instance.id, [])
    return order, cycle_ids


def resolve_relative_placements(
    spec: AssemblySpec,
    spec_path: str | Path,
) -> Tuple[AssemblySpec, List[Finding]]:
    """Solve absolute transforms for instances that declare place_relative_to.

    Walks the datum chain in topological order (each parent resolved before its
    children) and computes each relatively-placed instance's transform from the
    parent's resolved transform + connector frames + the declared tolerance
    offset. Instances that keep an absolute ``transform`` are passed through, so
    migration to constraint placement is incremental. Returns the resolved spec
    plus findings for unresolved references, frames, or cycles.
    """
    instances = list(spec.instances)
    if not any(instance.place_relative_to is not None for instance in instances):
        return spec, []

    spec_file = Path(spec_path)
    spec_dir = spec_file.resolve().parent
    manifest_sources = _load_manifest_sources(spec.manifests, spec_dir)
    component_by_key = _connector_components_by_source(spec, spec_file)
    by_id = {instance.id: instance for instance in instances}
    order, cycle_ids = _topo_order_instances(instances)

    findings: List[Finding] = []
    resolved_by_id: Dict[str, Instance] = {}

    def _passthrough(instance: Instance) -> None:
        resolved_by_id[instance.id] = instance

    for instance_id in order:
        instance = by_id[instance_id]
        placement = instance.place_relative_to
        if placement is None:
            _passthrough(instance)
            continue
        if instance_id in cycle_ids:
            findings.append(Finding(
                id="assemble.relative_placement_cycle",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{instance_id}: place_relative_to forms a dependency cycle",
                suggested_fix=(
                    "Break the datum cycle so each instance places from a part "
                    "that is itself rooted in an absolute transform."
                ),
                evidence={"instance": instance_id, "ref": placement.ref},
            ))
            _passthrough(instance)
            continue
        parent = resolved_by_id.get(placement.ref)
        if parent is None:
            findings.append(Finding(
                id="assemble.relative_placement_ref_missing",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{instance_id}: place_relative_to.ref {placement.ref!r} "
                    "is not a known instance"
                ),
                suggested_fix="Point place_relative_to.ref at an existing instance id.",
                evidence={"instance": instance_id, "ref": placement.ref},
            ))
            _passthrough(instance)
            continue

        parent_world = _connector_frame_origin(
            spec, spec_file, component_by_key, manifest_sources,
            parent, placement.parent_frame,
        )
        if parent_world is None:
            findings.append(Finding(
                id="assemble.relative_placement_parent_frame_missing",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{instance_id}: parent frame {placement.parent_frame!r} "
                    f"was not found on {placement.ref}"
                ),
                suggested_fix=(
                    "Add the connector frame to the parent's component in the "
                    "connector metadata, or fix place_relative_to.parent_frame."
                ),
                evidence={
                    "instance": instance_id,
                    "ref": placement.ref,
                    "parent_frame": placement.parent_frame,
                },
            ))
            _passthrough(instance)
            continue

        child_component = _component_for_instance(
            component_by_key, manifest_sources, instance
        )
        child_local = (
            _frame_local_origin(child_component, placement.frame)
            if child_component is not None else None
        )
        if child_local is None:
            findings.append(Finding(
                id="assemble.relative_placement_frame_missing",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{instance_id}: connector frame {placement.frame!r} was "
                    "not found on this instance's component"
                ),
                suggested_fix=(
                    "Add the connector frame to this instance's component in "
                    "the connector metadata, or fix place_relative_to.frame."
                ),
                evidence={"instance": instance_id, "frame": placement.frame},
            ))
            _passthrough(instance)
            continue

        axis_idx = _axis_index(placement.axis)
        sign = -1.0 if placement.side == "negative" else 1.0
        target_axis = parent_world[axis_idx] + sign * placement.offset_mm

        if placement.lock == "axis":
            # Axis-only lock: keep the instance's authored transform for
            # orientation and the two free (non-handoff) axes; solve ONLY the
            # handoff-axis translation so the child's mating frame sits
            # offset_mm off the parent frame along axis. The authored value of
            # the locked axis cancels out (the result depends only on the
            # child frame and the target), so it may be left at 0.0.
            base = instance.transform
            child_world = _apply_transform_to_point(child_local, base)
            translate = list(base.translate_mm)
            translate[axis_idx] += target_axis - child_world[axis_idx]
            resolved_transform = Transform(
                translate_mm=translate,
                rotate_deg=list(base.rotate_deg),
                scale=base.scale,
                source_origin_mm=list(base.source_origin_mm),
            )
        else:
            # Full frame lock: seat the child frame origin on the parent frame
            # origin in all three axes, then offset along the handoff axis.
            rotation_only = Transform(
                translate_mm=[0.0, 0.0, 0.0],
                rotate_deg=list(placement.rotate_deg),
                scale=placement.scale,
                source_origin_mm=list(placement.source_origin_mm),
            )
            child_seated = _apply_transform_to_point(child_local, rotation_only)
            target = list(parent_world)
            target[axis_idx] = target_axis
            translate = [target[i] - child_seated[i] for i in range(3)]
            resolved_transform = Transform(
                translate_mm=translate,
                rotate_deg=list(placement.rotate_deg),
                scale=placement.scale,
                source_origin_mm=list(placement.source_origin_mm),
            )
        resolved_by_id[instance_id] = instance.model_copy(update={
            "transform": resolved_transform,
            "place_relative_to": None,
        })

    new_instances = [resolved_by_id[instance.id] for instance in instances]
    return spec.model_copy(update={"instances": new_instances}), findings


def _load_resolved_spec(spec_path: str | Path) -> Tuple[AssemblySpec, List[Finding]]:
    spec_file = Path(spec_path)
    spec = load_assembly_spec(spec_file)
    return resolve_relative_placements(spec, spec_file)


def _resolved_spec(spec_path: str | Path) -> AssemblySpec:
    spec, _ = _load_resolved_spec(spec_path)
    return spec


def _export_step(
    spec: AssemblySpec,
    spec_path: Path,
    plan: AssemblyBuildPlan,
    output_path: str | Path | None = None,
    instance_ids: Iterable[str] | None = None,
    source_geometry: SourceGeometryContext | None = None,
) -> Path:
    import cadquery as cq
    from cadquery import Assembly

    assy = Assembly()
    spec_dir = spec_path.resolve().parent
    manifest_sources = _load_manifest_sources(spec.manifests, spec_dir)
    by_id = {instance.id: instance for instance in spec.instances}
    wanted = set(instance_ids) if instance_ids is not None else None
    if wanted == set(by_id):
        wanted = None
    if source_geometry is not None:
        source_geometry.capture_plan(plan)
        source_geometry.validate()
    for resolved in plan.instances:
        if wanted is not None and resolved.id not in wanted:
            continue
        if not resolved.exists:
            continue
        instance = by_id[resolved.id]
        source_ref = _instance_source_ref(instance, manifest_sources)
        if source_ref is None:
            continue
        source_path = resolve_source_path(source_ref, spec, spec_dir)
        source = (
            source_geometry.load(source_path) if source_geometry is not None
            else cq.importers.importStep(str(source_path))
        )
        placed = _apply_transform(source, instance.transform)
        assy.add(placed, name=resolved.id)

    output = Path(output_path) if output_path is not None else _resolve_output_path(spec.outputs.step)
    if not output.is_absolute():
        output = _resolve_output_path(str(output))
    output.parent.mkdir(parents=True, exist_ok=True)
    assy.save(str(output))
    if source_geometry is not None:
        source_geometry.validate()
        # Selective standalone reviews must be bound to the exported artifact,
        # rather than silently drawing a newer spec over an older STEP file.
        provenance = {
            "schema": "cadclaw-step-occurrences.v0.1",
            "step_sha256": SourceGeometryContext._digest(output),
            "geometry_sha256": _geometry_identity(spec, plan, instance_ids=wanted),
            "source_sha256": dict(source_geometry.snapshots),
            "occurrence_ids": [resolved.id for resolved in plan.instances
                               if wanted is None or resolved.id in wanted],
            "scope": "full" if wanted is None else "subset",
        }
        _step_provenance_path(output).write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
    return output


def _step_provenance_path(step: Path) -> Path:
    return step.with_name(step.name + ".cadclaw.json")


def _geometry_identity(spec: AssemblySpec, plan: AssemblyBuildPlan, instance_ids=None) -> str:
    data = {"instances": [instance.model_dump() for instance in spec.instances],
            "resolved_paths": [str(Path(instance.resolved_path).resolve()) for instance in plan.instances],
            "export_scope": sorted(instance_ids) if instance_ids is not None else None}
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _verified_occurrence_records(spec, spec_file, step, shape_cache=None, instance_ids=None):
    try:
        known = {instance.id for instance in spec.instances}
        if instance_ids is not None and set(instance_ids) == known:
            instance_ids = None
        provenance = json.loads(_step_provenance_path(step).read_text(encoding="utf-8"))
        plan = plan_assembly_build(spec_file, dry_run=False)
        cache = shape_cache or GeometryShapeCache()
        cache.source_geometry.capture_plan(plan)
        if (provenance.get("schema") != "cadclaw-step-occurrences.v0.1"
                or provenance.get("step_sha256") != SourceGeometryContext._digest(step)
                or provenance.get("geometry_sha256") != _geometry_identity(spec, plan, instance_ids=instance_ids)
                or provenance.get("source_sha256") != cache.source_geometry.snapshots):
            raise ValueError("STEP/spec/source identity mismatch")
        ids = provenance.get("occurrence_ids")
        expected = set(instance_ids) if instance_ids is not None else known
        if (not isinstance(ids, list) or len(ids) != len(set(ids)) or set(ids) != expected
                or provenance.get("scope") != ("full" if instance_ids is None else "subset")):
            raise ValueError("invalid STEP occurrence map")
        records, findings = _placed_instance_shapes(spec, spec_file, plan,
                                                   instance_ids=None if set(ids) == known else ids, shape_cache=cache)
        if findings or {record.id for record in records} != set(ids):
            raise ValueError("mapped authored occurrences cannot be loaded")
        return records
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        raise ValueError(f"selective opacity requires a current hash-bound STEP occurrence map; rebuild the assembly: {exc}") from exc


def _placed_instance_shapes(
    spec: AssemblySpec,
    spec_path: Path,
    plan: AssemblyBuildPlan,
    instance_ids: Iterable[str] | None = None,
    shape_cache: GeometryShapeCache | None = None,
) -> Tuple[List[PlacedInstanceShape], List[Finding]]:
    import cadquery as cq

    cache_key: Tuple[str, ...] | None = None
    if shape_cache is not None:
        shape_cache.requests += 1
        # A changed transform/rule/spec can never hit the old subset-only key.
        cache_key = (json.dumps(spec.model_dump(), sort_keys=True), *shape_cache.key_for(instance_ids))
        try:
            shape_cache.source_geometry.capture_plan(plan)
            shape_cache.source_geometry.validate()
        except (OSError, RuntimeError) as exc:
            shape_cache.records_by_key.clear()
            shape_cache.misses += 1
            return [], [Finding(
                id="assemble.source_snapshot_changed", category="assemble", severity=Severity.FAIL,
                message=f"authored STEP snapshot is no longer valid for this invocation: {exc}",
                evidence={"instance_ids": list(instance_ids) if instance_ids is not None else None},
            )]
        cached = shape_cache.records_by_key.get(cache_key)
        if cached is not None:
            shape_cache.hits += 1
            return cached

    spec_dir = spec_path.resolve().parent
    manifest_sources = _load_manifest_sources(spec.manifests, spec_dir)
    by_id = {instance.id: instance for instance in spec.instances}
    wanted = set(instance_ids) if instance_ids is not None else None
    records: List[PlacedInstanceShape] = []
    findings: List[Finding] = []

    for resolved in plan.instances:
        if wanted is not None and resolved.id not in wanted:
            continue
        if not resolved.exists:
            continue
        instance = by_id[resolved.id]
        source_ref = _instance_source_ref(instance, manifest_sources)
        if source_ref is None:
            continue
        source_path = resolve_source_path(source_ref, spec, spec_dir)
        try:
            source = (
                shape_cache.source_geometry.load(source_path) if shape_cache is not None
                else cq.importers.importStep(str(source_path))
            )
            placed = _apply_transform(source, instance.transform)
            records.append(PlacedInstanceShape(
                id=resolved.id,
                role=resolved.role,
                source_ref=source_ref,
                shape=placed.val(),
            ))
        except Exception as exc:
            findings.append(Finding(
                id="assemble.placed_shape_load_failed",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{resolved.id}: failed to load transformed STEP shape: {exc}",
                evidence={
                    "instance": resolved.id,
                    "source_ref": source_ref,
                    "resolved_path": _display_path(source_path),
                },
            ))
    if shape_cache is not None and cache_key is not None:
        shape_cache.misses += 1
        shape_cache.loaded_instances += len(records)
        shape_cache.records_by_key[cache_key] = (records, findings)
    return records, findings


def _bbox_tuple(shape) -> Tuple[float, float, float, float, float, float]:
    bb = shape.BoundingBox()
    return (bb.xmin, bb.ymin, bb.zmin, bb.xmax, bb.ymax, bb.zmax)


def _bbox_center_from_tuple(
    bb: Tuple[float, float, float, float, float, float],
) -> Tuple[float, float, float]:
    return ((bb[0] + bb[3]) / 2.0, (bb[1] + bb[4]) / 2.0, (bb[2] + bb[5]) / 2.0)


def _bbox_overlaps(
    a: Tuple[float, float, float, float, float, float],
    b: Tuple[float, float, float, float, float, float],
    tol: float = -0.5,
) -> bool:
    return (
        a[0] < b[3] + tol and b[0] < a[3] + tol and
        a[1] < b[4] + tol and b[1] < a[4] + tol and
        a[2] < b[5] + tol and b[2] < a[5] + tol
    )


def _pair_key(a: str, b: str) -> str:
    return "||".join(sorted([a, b]))


def _role_move_rank(role: str) -> int:
    role_l = role.lower()
    if "spacer" in role_l or "shim" in role_l:
        return 10
    if "plate" in role_l or "carriage" in role_l or "mount" in role_l:
        return 20
    if "actuator" in role_l or "gantry" in role_l:
        return 40
    if "beam" in role_l or "rail" in role_l:
        return 60
    if "post" in role_l or "frame" in role_l:
        return 80
    return 50


def _repair_candidate_score(
    record: PlacedInstanceShape,
    preferred_movable_ids: set[str],
) -> Tuple[int, int, str]:
    step_rank = 0 if record.id in preferred_movable_ids else 1
    return (step_rank, _role_move_rank(record.role), record.id)


def _choose_interference_repair(
    a: PlacedInstanceShape,
    bb_a: Tuple[float, float, float, float, float, float],
    b: PlacedInstanceShape,
    bb_b: Tuple[float, float, float, float, float, float],
    clearance: float,
    preferred_movable_ids: set[str] | None = None,
) -> InterferenceRepair:
    from .interference import _suggest_clear_shift

    preferred = preferred_movable_ids or set()
    axis_a, shift_a, overlap = _suggest_clear_shift(bb_a, bb_b, clearance)
    axis_b, shift_b, _ = _suggest_clear_shift(bb_b, bb_a, clearance)
    score_a = _repair_candidate_score(a, preferred)
    score_b = _repair_candidate_score(b, preferred)

    if score_a < score_b:
        basis = "current_step" if a.id in preferred and b.id not in preferred else "role"
        return InterferenceRepair(a.id, axis_a, shift_a, overlap, basis)
    basis = "current_step" if b.id in preferred and a.id not in preferred else "role"
    return InterferenceRepair(b.id, axis_b, shift_b, overlap, basis)


def _axis_index(axis: object) -> Optional[int]:
    if not isinstance(axis, str):
        return None
    return {"x": 0, "y": 1, "z": 2}.get(axis.lower())


def _bbox_axis_min(
    bbox: Tuple[float, float, float, float, float, float],
    axis_index: int,
) -> float:
    return bbox[axis_index]


def _bbox_axis_max(
    bbox: Tuple[float, float, float, float, float, float],
    axis_index: int,
) -> float:
    return bbox[axis_index + 3]


def _bbox_axis_len(
    bbox: Tuple[float, float, float, float, float, float],
    axis_index: int,
) -> float:
    return _bbox_axis_max(bbox, axis_index) - _bbox_axis_min(bbox, axis_index)


def _bbox_axis_center(
    bbox: Tuple[float, float, float, float, float, float],
    axis_index: int,
) -> float:
    return (_bbox_axis_min(bbox, axis_index) + _bbox_axis_max(bbox, axis_index)) / 2.0


def _bbox_axis_overlap(
    a: Tuple[float, float, float, float, float, float],
    b: Tuple[float, float, float, float, float, float],
    axis_index: int,
) -> float:
    return min(_bbox_axis_max(a, axis_index), _bbox_axis_max(b, axis_index)) - max(
        _bbox_axis_min(a, axis_index), _bbox_axis_min(b, axis_index)
    )


def _as_float(value: object, default: float) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    return default


def _handoff_id(raw: object, index: int) -> str:
    if isinstance(raw, dict) and raw.get("id"):
        return str(raw["id"])
    return f"handoff_{index}"


def _handoff_instance(raw: dict, *names: str) -> Optional[str]:
    for name in names:
        value = raw.get(name)
        if value:
            return str(value)
    return None


def _side_value(raw: object) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    side = raw.lower()
    if side in {"negative", "neg", "-"}:
        return "negative"
    if side in {"positive", "pos", "+"}:
        return "positive"
    return None


def _side_label(side: str, axis: str) -> str:
    return f"{'-' if side == 'negative' else '+'}{axis.upper()}"


def _axis_label(axis_index: int) -> str:
    return ("x", "y", "z")[axis_index]


def _candidate_spacer_values(raw: object) -> List[float]:
    if isinstance(raw, (list, tuple)):
        return [float(value) for value in raw if isinstance(value, (int, float))]
    return []


def _axis_unit_vector(axis_index: int) -> Tuple[float, float, float]:
    if axis_index == 0:
        return (1.0, 0.0, 0.0)
    if axis_index == 1:
        return (0.0, 1.0, 0.0)
    return (0.0, 0.0, 1.0)


def _axis_parallel(
    vector: Tuple[float, float, float],
    axis_index: int,
    tolerance_deg: float,
) -> bool:
    target = _axis_unit_vector(axis_index)
    dot = abs(
        vector[0] * target[0] + vector[1] * target[1] + vector[2] * target[2]
    )
    return dot >= math.cos(math.radians(tolerance_deg))


def _planar_point(
    point: Tuple[float, float, float],
    axis_index: int,
) -> Tuple[float, float]:
    if axis_index == 0:
        return (point[1], point[2])
    if axis_index == 1:
        return (point[0], point[2])
    return (point[0], point[1])


def _planar_distance(
    a: Tuple[float, float, float],
    b: Tuple[float, float, float],
    axis_index: int,
) -> float:
    a2 = _planar_point(a, axis_index)
    b2 = _planar_point(b, axis_index)
    return math.hypot(a2[0] - b2[0], a2[1] - b2[1])


def _cylindrical_features(
    record: PlacedInstanceShape,
    axis_index: int,
    axis_tolerance_deg: float,
    radius_min: float,
    radius_max: float,
) -> List[CylindricalFeature]:
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder

    features: List[CylindricalFeature] = []
    for face in record.shape.Faces():
        try:
            surface = BRepAdaptor_Surface(face.wrapped, True)
            if surface.GetType() != GeomAbs_Cylinder:
                continue
            cylinder = surface.Cylinder()
            radius = float(cylinder.Radius())
            if radius < radius_min or radius > radius_max:
                continue
            axis = cylinder.Axis()
            direction = axis.Direction()
            vector = (
                float(direction.X()),
                float(direction.Y()),
                float(direction.Z()),
            )
            if not _axis_parallel(vector, axis_index, axis_tolerance_deg):
                continue
            location = axis.Location()
            features.append(CylindricalFeature(
                instance_id=record.id,
                source_ref=record.source_ref,
                center_mm=(
                    float(location.X()),
                    float(location.Y()),
                    float(location.Z()),
                ),
                axis=vector,
                radius_mm=radius,
            ))
        except Exception:
            continue
    return features


def _match_cylindrical_features(
    from_features: List[CylindricalFeature],
    to_features: List[CylindricalFeature],
    axis_index: int,
    max_error_mm: float,
    radius_tolerance_mm: float,
) -> Tuple[List[dict], Optional[dict]]:
    candidates: List[tuple[float, int, int]] = []
    for from_index, from_feature in enumerate(from_features):
        for to_index, to_feature in enumerate(to_features):
            if abs(from_feature.radius_mm - to_feature.radius_mm) > radius_tolerance_mm:
                continue
            error = _planar_distance(
                from_feature.center_mm,
                to_feature.center_mm,
                axis_index,
            )
            candidates.append((error, from_index, to_index))

    matches: List[dict] = []
    used_from: set[int] = set()
    used_to: set[int] = set()
    closest: Optional[dict] = None
    for error, from_index, to_index in sorted(candidates, key=lambda item: item[0]):
        if closest is None:
            closest = {
                "from_center_mm": [
                    round(value, 3) for value in from_features[from_index].center_mm
                ],
                "to_center_mm": [
                    round(value, 3) for value in to_features[to_index].center_mm
                ],
                "error_mm": round(error, 3),
            }
        if error > max_error_mm:
            continue
        if from_index in used_from or to_index in used_to:
            continue
        used_from.add(from_index)
        used_to.add(to_index)
        matches.append({
            "from_center_mm": [
                round(value, 3) for value in from_features[from_index].center_mm
            ],
            "to_center_mm": [
                round(value, 3) for value in to_features[to_index].center_mm
            ],
            "error_mm": round(error, 3),
            "radius_mm": round(from_features[from_index].radius_mm, 3),
        })
    return matches, closest


def _dedupe_cylindrical_features(
    features: List[CylindricalFeature],
    axis_index: int,
) -> List[CylindricalFeature]:
    unique: List[CylindricalFeature] = []
    seen: set[tuple[float, float, float]] = set()
    for feature in features:
        planar = _planar_point(feature.center_mm, axis_index)
        key = (
            round(planar[0], 3),
            round(planar[1], 3),
            round(feature.radius_mm, 3),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(feature)
    return unique


def _bbox_center(
    bbox: Tuple[float, float, float, float, float, float],
) -> Tuple[float, float, float]:
    return (
        _bbox_axis_center(bbox, 0),
        _bbox_axis_center(bbox, 1),
        _bbox_axis_center(bbox, 2),
    )


def _match_wheel_centers_to_holes(
    wheel_centers: List[tuple[str, Tuple[float, float, float]]],
    hole_features: List[CylindricalFeature],
    axis_index: int,
    max_error_mm: float,
) -> Tuple[List[dict], Optional[dict]]:
    candidates: List[tuple[float, int, int]] = []
    for wheel_index, (_wheel_id, wheel_center) in enumerate(wheel_centers):
        for hole_index, hole in enumerate(hole_features):
            error = _planar_distance(wheel_center, hole.center_mm, axis_index)
            candidates.append((error, wheel_index, hole_index))

    matches: List[dict] = []
    used_wheels: set[int] = set()
    used_holes: set[int] = set()
    closest: Optional[dict] = None
    for error, wheel_index, hole_index in sorted(candidates, key=lambda item: item[0]):
        wheel_id, wheel_center = wheel_centers[wheel_index]
        hole = hole_features[hole_index]
        if closest is None:
            closest = {
                "wheel_instance": wheel_id,
                "wheel_center_mm": [round(value, 3) for value in wheel_center],
                "hole_center_mm": [round(value, 3) for value in hole.center_mm],
                "error_mm": round(error, 3),
                "hole_radius_mm": round(hole.radius_mm, 3),
            }
        if error > max_error_mm:
            continue
        if wheel_index in used_wheels or hole_index in used_holes:
            continue
        used_wheels.add(wheel_index)
        used_holes.add(hole_index)
        matches.append({
            "wheel_instance": wheel_id,
            "wheel_center_mm": [round(value, 3) for value in wheel_center],
            "hole_center_mm": [round(value, 3) for value in hole.center_mm],
            "error_mm": round(error, 3),
            "hole_radius_mm": round(hole.radius_mm, 3),
        })
    return matches, closest


def _run_hole_alignment(
    spec: AssemblySpec,
    spec_path: Path,
    plan: AssemblyBuildPlan,
    instance_ids: Iterable[str] | None = None,
    shape_cache: GeometryShapeCache | None = None,
) -> tuple[List[Finding], dict]:
    config = _validation_section(spec, "hole_alignment")
    groups_raw = config.get("groups", config.get("pairs", []))
    findings: List[Finding] = []
    if not isinstance(groups_raw, list):
        findings.append(Finding(
            id="hole_alignment.config_invalid",
            category="assemble",
            severity=Severity.FAIL,
            message="validation.hole_alignment.groups must be a list",
        ))
        return findings, {"checked": False, "reason": "config_invalid"}

    records, shape_findings = _placed_instance_shapes(
        spec, spec_path, plan, instance_ids=instance_ids, shape_cache=shape_cache
    )
    findings.extend(shape_findings)
    by_id = {record.id: record for record in records}

    default_max_error = _as_float(config.get("max_error_mm"), 0.75)
    default_min_matches = int(config.get("min_matches", 1))
    default_radius_min = _as_float(config.get("radius_min_mm"), 1.0)
    default_radius_max = _as_float(config.get("radius_max_mm"), 10.0)
    default_radius_tol = _as_float(config.get("radius_tolerance_mm"), 0.35)
    default_axis_tol = _as_float(config.get("axis_tolerance_deg"), 5.0)

    checked_groups: List[str] = []
    partial_groups: List[str] = []
    skipped_groups: List[str] = []
    feature_counts: Dict[str, int] = {}

    for index, raw in enumerate(groups_raw, start=1):
        group_id = _handoff_id(raw, index)
        if not isinstance(raw, dict):
            findings.append(Finding(
                id="hole_alignment.group_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{group_id}: group entry must be a mapping",
            ))
            continue

        from_id = _handoff_instance(raw, "from_instance", "current_instance")
        to_id = _handoff_instance(raw, "to_instance", "plate_instance", "next_instance")
        axis = str(raw.get("axis", raw.get("handoff_axis", ""))).lower()
        axis_idx = _axis_index(axis)
        if not from_id or not to_id or axis_idx is None:
            findings.append(Finding(
                id="hole_alignment.group_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{group_id}: requires from_instance, to_instance, and axis"
                ),
                evidence={"group": group_id},
            ))
            continue

        if from_id not in by_id or to_id not in by_id:
            if instance_ids is not None:
                partial_groups.append(group_id)
            else:
                skipped_groups.append(group_id)
            continue

        checked_groups.append(group_id)
        max_error = _as_float(raw.get("max_error_mm"), default_max_error)
        min_matches = int(raw.get("min_matches", default_min_matches))
        radius_min = _as_float(raw.get("radius_min_mm"), default_radius_min)
        radius_max = _as_float(raw.get("radius_max_mm"), default_radius_max)
        radius_tol = _as_float(raw.get("radius_tolerance_mm"), default_radius_tol)
        axis_tol = _as_float(raw.get("axis_tolerance_deg"), default_axis_tol)

        from_features = _cylindrical_features(
            by_id[from_id], axis_idx, axis_tol, radius_min, radius_max
        )
        to_features = _cylindrical_features(
            by_id[to_id], axis_idx, axis_tol, radius_min, radius_max
        )
        feature_counts[from_id] = len(from_features)
        feature_counts[to_id] = len(to_features)
        matches, closest = _match_cylindrical_features(
            from_features,
            to_features,
            axis_idx,
            max_error,
            radius_tol,
        )
        if len(matches) < min_matches:
            findings.append(Finding(
                id="hole_alignment.insufficient_matches",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{group_id}: only {len(matches)} authored cylindrical "
                    f"feature matches found between {from_id} and {to_id}; "
                    f"expected at least {min_matches}"
                ),
                suggested_fix=(
                    f"Move or rotate {to_id} until its authored holes align "
                    f"with {from_id} in the plane perpendicular to "
                    f"{axis.upper()}."
                ),
                evidence={
                    "group": group_id,
                    "from_instance": from_id,
                    "to_instance": to_id,
                    "axis": axis,
                    "max_error_mm": max_error,
                    "min_matches": min_matches,
                    "from_feature_count": len(from_features),
                    "to_feature_count": len(to_features),
                    "closest_pair": closest,
                    "matches": matches[:10],
                },
            ))

    return findings, {
        "checked": True,
        "checked_groups": checked_groups,
        "partial_groups": sorted(set(partial_groups)),
        "skipped_groups": skipped_groups,
        "feature_counts": feature_counts,
        "max_error_mm": default_max_error,
        "min_matches": default_min_matches,
        "radius_min_mm": default_radius_min,
        "radius_max_mm": default_radius_max,
    }


def _run_wheel_alignment(
    spec: AssemblySpec,
    spec_path: Path,
    plan: AssemblyBuildPlan,
    instance_ids: Iterable[str] | None = None,
    shape_cache: GeometryShapeCache | None = None,
) -> tuple[List[Finding], dict]:
    config = _validation_section(spec, "wheel_alignment")
    groups_raw = config.get("groups", [])
    findings: List[Finding] = []
    if not isinstance(groups_raw, list):
        findings.append(Finding(
            id="wheel_alignment.config_invalid",
            category="assemble",
            severity=Severity.FAIL,
            message="validation.wheel_alignment.groups must be a list",
        ))
        return findings, {"checked": False, "reason": "config_invalid"}

    records, shape_findings = _placed_instance_shapes(
        spec, spec_path, plan, instance_ids=instance_ids, shape_cache=shape_cache
    )
    findings.extend(shape_findings)
    by_id = {record.id: record for record in records}
    bboxes = {record.id: _bbox_tuple(record.shape) for record in records}
    included = set(instance_ids) if instance_ids is not None else None

    default_expected_count = int(config.get("expected_wheels_per_plate", 4))
    default_max_error = _as_float(config.get("max_hole_error_mm"), 1.0)
    default_radius_min = _as_float(config.get("radius_min_mm"), 1.0)
    default_radius_max = _as_float(config.get("radius_max_mm"), 10.0)
    default_axis_tol = _as_float(config.get("axis_tolerance_deg"), 5.0)
    default_standoff = (
        float(config["plate_face_to_wheel_inner_face_mm"])
        if isinstance(config.get("plate_face_to_wheel_inner_face_mm"), (int, float))
        else None
    )
    default_standoff_tol = _as_float(config.get("standoff_tolerance_mm"), 0.5)
    default_eccentric_allowance = _as_float(
        config.get("eccentric_adjustment_allowance_mm"), 0.0
    )

    checked_groups: List[str] = []
    partial_groups: List[str] = []
    skipped_groups: List[str] = []
    hole_feature_counts: Dict[str, int] = {}

    for index, raw in enumerate(groups_raw, start=1):
        group_id = _handoff_id(raw, index)
        if not isinstance(raw, dict):
            findings.append(Finding(
                id="wheel_alignment.group_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{group_id}: group entry must be a mapping",
            ))
            continue

        plate_id = _handoff_instance(raw, "plate_instance")
        wheel_values = raw.get("wheel_instances", [])
        axis = str(raw.get("axis", raw.get("hole_axis", ""))).lower()
        axis_idx = _axis_index(axis)
        side = _side_value(raw.get("side"))
        if (
            not plate_id
            or axis_idx is None
            or not isinstance(wheel_values, list)
            or not all(isinstance(value, str) and value for value in wheel_values)
        ):
            findings.append(Finding(
                id="wheel_alignment.group_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{group_id}: requires plate_instance, wheel_instances, "
                    "and axis"
                ),
                evidence={"group": group_id},
            ))
            continue

        wheel_ids = [str(value) for value in wheel_values]
        expected_count = int(raw.get("expected_wheel_count", default_expected_count))
        if len(wheel_ids) != expected_count:
            findings.append(Finding(
                id="wheel_alignment.count_mismatch",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{group_id}: {plate_id} declares {len(wheel_ids)} wheels, "
                    f"expected {expected_count}"
                ),
                suggested_fix=(
                    f"Declare exactly {expected_count} wheel instances for "
                    f"{plate_id}; V-slot gantry plates use four wheels."
                ),
                evidence={
                    "group": group_id,
                    "plate_instance": plate_id,
                    "wheel_instances": wheel_ids,
                    "expected_wheel_count": expected_count,
                },
            ))

        required_ids = [plate_id, *wheel_ids]
        if included is not None and any(instance_id not in included for instance_id in required_ids):
            partial_groups.append(group_id)
            continue

        missing_ids = [instance_id for instance_id in required_ids if instance_id not in by_id]
        if missing_ids:
            skipped_groups.append(group_id)
            findings.append(Finding(
                id="wheel_alignment.instance_missing",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{group_id}: referenced instance(s) not found",
                evidence={"group": group_id, "missing_instances": missing_ids},
            ))
            continue

        checked_groups.append(group_id)
        max_error = _as_float(raw.get("max_hole_error_mm"), default_max_error)
        min_matches = int(raw.get("min_matches", expected_count))
        radius_min = _as_float(raw.get("radius_min_mm"), default_radius_min)
        radius_max = _as_float(raw.get("radius_max_mm"), default_radius_max)
        axis_tol = _as_float(raw.get("axis_tolerance_deg"), default_axis_tol)
        standoff = (
            float(raw["plate_face_to_wheel_inner_face_mm"])
            if isinstance(raw.get("plate_face_to_wheel_inner_face_mm"), (int, float))
            else default_standoff
        )
        standoff_tol = _as_float(raw.get("standoff_tolerance_mm"), default_standoff_tol)
        eccentric_allowance = _as_float(
            raw.get("eccentric_adjustment_allowance_mm"),
            default_eccentric_allowance,
        )
        allowed_error = max(max_error, eccentric_allowance)

        hole_features = _dedupe_cylindrical_features(
            _cylindrical_features(
                by_id[plate_id],
                axis_idx,
                axis_tol,
                radius_min,
                radius_max,
            ),
            axis_idx,
        )
        hole_feature_counts[plate_id] = len(hole_features)
        wheel_centers = [
            (wheel_id, _bbox_center(bboxes[wheel_id]))
            for wheel_id in wheel_ids
        ]
        matches, closest = _match_wheel_centers_to_holes(
            wheel_centers,
            hole_features,
            axis_idx,
            allowed_error,
        )
        if len(matches) < min_matches:
            findings.append(Finding(
                id="wheel_alignment.hole_center_mismatch",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{group_id}: only {len(matches)} wheel center(s) align "
                    f"with authored holes on {plate_id}; expected at least "
                    f"{min_matches}"
                ),
                suggested_fix=(
                    "Move the wheel centers onto the authored corner holes "
                    "of the gantry plate before using that plate to locate "
                    "the rail slot."
                ),
                evidence={
                    "group": group_id,
                    "plate_instance": plate_id,
                    "wheel_instances": wheel_ids,
                    "axis": axis,
                    "max_hole_error_mm": max_error,
                    "eccentric_adjustment_allowance_mm": eccentric_allowance,
                    "min_matches": min_matches,
                    "plate_hole_feature_count": len(hole_features),
                    "closest_pair": closest,
                    "matches": matches[:10],
                },
            ))
        elif eccentric_allowance > max_error:
            adjusted_matches = [
                match for match in matches
                if float(match["error_mm"]) > max_error
            ]
            if adjusted_matches:
                findings.append(Finding(
                    id="wheel_alignment.eccentric_adjustment_used",
                    category="assemble",
                    severity=Severity.WARN,
                    message=(
                        f"{group_id}: {len(adjusted_matches)} wheel center(s) "
                        "need eccentric-washer adjustment beyond the target "
                        f"{max_error:g}mm hole-center error"
                    ),
                    suggested_fix=(
                        "Where possible, shift the plate or wheel placement "
                        "closer to the authored hole centers before relying "
                        "on eccentric washer adjustment."
                    ),
                    evidence={
                        "group": group_id,
                        "plate_instance": plate_id,
                        "axis": axis,
                        "max_hole_error_mm": max_error,
                        "eccentric_adjustment_allowance_mm": eccentric_allowance,
                        "adjusted_matches": adjusted_matches[:10],
                    },
                ))

        if standoff is not None:
            if side is None:
                findings.append(Finding(
                    id="wheel_alignment.group_invalid",
                    category="assemble",
                    severity=Severity.FAIL,
                    message=(
                        f"{group_id}: side is required when a wheel standoff "
                        "distance is declared"
                    ),
                    evidence={"group": group_id},
                ))
                continue
            plate_bbox = bboxes[plate_id]
            plate_face = (
                _bbox_axis_min(plate_bbox, axis_idx)
                if side == "negative"
                else _bbox_axis_max(plate_bbox, axis_idx)
            )
            for wheel_id in wheel_ids:
                wheel_bbox = bboxes[wheel_id]
                wheel_inner_face = (
                    _bbox_axis_max(wheel_bbox, axis_idx)
                    if side == "negative"
                    else _bbox_axis_min(wheel_bbox, axis_idx)
                )
                actual_standoff = (
                    plate_face - wheel_inner_face
                    if side == "negative"
                    else wheel_inner_face - plate_face
                )
                if abs(actual_standoff - standoff) > standoff_tol:
                    findings.append(Finding(
                        id="wheel_alignment.standoff_out_of_range",
                        category="assemble",
                        severity=Severity.FAIL,
                        message=(
                            f"{group_id}: {wheel_id} is {actual_standoff:.2f}mm "
                            f"from the {plate_id} plate face, expected "
                            f"{standoff:g}mm"
                        ),
                        suggested_fix=(
                            f"Move {wheel_id} along {axis.upper()} so the "
                            "6mm spacer plus 1mm washer stack sits between "
                            "the plate face and wheel."
                        ),
                        evidence={
                            "group": group_id,
                            "plate_instance": plate_id,
                            "wheel_instance": wheel_id,
                            "axis": axis,
                            "side": side,
                            "actual_standoff_mm": round(actual_standoff, 3),
                            "expected_standoff_mm": standoff,
                            "standoff_tolerance_mm": standoff_tol,
                        },
                    ))

    return findings, {
        "checked": True,
        "checked_groups": checked_groups,
        "partial_groups": sorted(set(partial_groups)),
        "skipped_groups": skipped_groups,
        "hole_feature_counts": hole_feature_counts,
        "expected_wheels_per_plate": default_expected_count,
        "max_hole_error_mm": default_max_error,
        "plate_face_to_wheel_inner_face_mm": default_standoff,
        "standoff_tolerance_mm": default_standoff_tol,
        "eccentric_adjustment_allowance_mm": default_eccentric_allowance,
        "radius_min_mm": default_radius_min,
        "radius_max_mm": default_radius_max,
    }


def _run_vslot_stackup(
    spec: AssemblySpec,
    spec_path: Path,
    plan: AssemblyBuildPlan,
    instance_ids: Iterable[str] | None = None,
    shape_cache: GeometryShapeCache | None = None,
) -> tuple[List[Finding], dict]:
    config = _validation_section(spec, "vslot_stackup")
    handoffs_raw = config.get("handoffs", [])
    findings: List[Finding] = []
    if not isinstance(handoffs_raw, list):
        findings.append(Finding(
            id="vslot_stackup.config_invalid",
            category="assemble",
            severity=Severity.FAIL,
            message="validation.vslot_stackup.handoffs must be a list",
        ))
        return findings, {"checked": False, "reason": "config_invalid"}

    records, shape_findings = _placed_instance_shapes(
        spec, spec_path, plan, instance_ids=instance_ids, shape_cache=shape_cache
    )
    findings.extend(shape_findings)
    by_id = {record.id: record for record in records}
    bboxes = {record.id: _bbox_tuple(record.shape) for record in records}
    by_instance = {instance.id: instance for instance in spec.instances}
    manifest_sources = _load_manifest_sources(
        spec.manifests, spec_path.resolve().parent
    )
    connector_by_key = _connector_components_by_source(spec, spec_path)

    default_plate_thickness = _as_float(config.get("plate_thickness_mm"), 3.0)
    default_running_gap = _as_float(config.get("running_gap_mm"), 1.0)
    thickness_tol = _as_float(config.get("thickness_tolerance_mm"), 0.5)
    position_tol = _as_float(config.get("position_tolerance_mm"), 1.0)
    spacer_min = _as_float(config.get("min_spacer_mm"), 0.0)
    spacer_target = _as_float(config.get("target_spacer_mm"), 0.0)
    spacer_candidates = _candidate_spacer_values(config.get("candidate_spacer_mm"))
    known_too_small = _candidate_spacer_values(config.get("known_too_small_mm"))

    checked_handoffs: List[str] = []
    partial_handoffs: List[str] = []
    skipped_handoffs: List[str] = []

    for index, raw in enumerate(handoffs_raw, start=1):
        handoff_id = _handoff_id(raw, index)
        if not isinstance(raw, dict):
            findings.append(Finding(
                id="vslot_stackup.handoff_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{handoff_id}: handoff entry must be a mapping",
            ))
            continue

        current_id = _handoff_instance(raw, "current_instance", "rail_instance")
        plate_id = _handoff_instance(raw, "plate_instance")
        axis = str(raw.get("axis", raw.get("handoff_axis", ""))).lower()
        axis_idx = _axis_index(axis)
        side = _side_value(raw.get("side"))
        if not current_id or not plate_id or axis_idx is None or not side:
            findings.append(Finding(
                id="vslot_stackup.handoff_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{handoff_id}: requires current_instance, "
                    "plate_instance, axis, and side"
                ),
                evidence={"handoff": handoff_id},
            ))
            continue

        if current_id not in by_id or plate_id not in by_id:
            skipped_handoffs.append(handoff_id)
            continue

        checked_handoffs.append(handoff_id)
        current = by_id[current_id]
        plate = by_id[plate_id]
        bb_current = bboxes[current_id]
        bb_plate = bboxes[plate_id]
        plate_thickness = _as_float(
            raw.get("plate_thickness_mm"), default_plate_thickness
        )
        running_gap = _as_float(raw.get("running_gap_mm"), default_running_gap)
        plate_gap = _as_float(raw.get("plate_gap_mm"), 0.0)

        actual_plate_thickness = _bbox_axis_len(bb_plate, axis_idx)
        if abs(actual_plate_thickness - plate_thickness) > thickness_tol:
            findings.append(Finding(
                id="vslot_stackup.plate_axis_misaligned",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{handoff_id}: {plate_id} is {actual_plate_thickness:.2f}mm "
                    f"thick along {axis.upper()}, expected {plate_thickness:g}mm"
                ),
                suggested_fix=(
                    f"Rotate {plate_id} so the gantry plate's thin axis is "
                    f"aligned to {_side_label(side, axis)} before placing the "
                    "next V-slot axis."
                ),
                evidence={
                    "handoff": handoff_id,
                    "current_instance": current.id,
                    "plate_instance": plate.id,
                    "axis": axis,
                    "side": side,
                    "actual_plate_thickness_mm": round(actual_plate_thickness, 3),
                    "expected_plate_thickness_mm": plate_thickness,
                    "bbox_plate": [round(value, 3) for value in bb_plate],
                },
            ))

        current_frame = raw.get("current_frame")
        current_end_from = "bbox"
        if current_frame:
            origin = _connector_frame_origin(
                spec,
                spec_path,
                connector_by_key,
                manifest_sources,
                by_instance[current_id],
                str(current_frame),
            )
            if origin is None:
                findings.append(Finding(
                    id="vslot_stackup.connector_frame_missing",
                    category="assemble",
                    severity=Severity.FAIL,
                    message=(
                        f"{handoff_id}: connector frame {current_frame!r} "
                        f"was not found for {current_id}"
                    ),
                    suggested_fix=(
                        "Add/verify connector metadata for the authored STEP "
                        "or remove current_frame so the check falls back to "
                        "the full placed bbox."
                    ),
                    evidence={
                        "handoff": handoff_id,
                        "current_instance": current_id,
                        "current_frame": str(current_frame),
                    },
                ))
                continue
            current_end = origin[axis_idx]
            current_end_from = f"connector_frame:{current_frame}"
        elif side == "negative":
            current_end = _bbox_axis_min(bb_current, axis_idx)
        else:
            current_end = _bbox_axis_max(bb_current, axis_idx)

        if side == "negative":
            plate_inner = _bbox_axis_max(bb_plate, axis_idx)
            actual_plate_gap = current_end - plate_inner
        else:
            plate_inner = _bbox_axis_min(bb_plate, axis_idx)
            actual_plate_gap = plate_inner - current_end
        if abs(actual_plate_gap - plate_gap) > position_tol:
            findings.append(Finding(
                id="vslot_stackup.plate_not_on_end_face",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{handoff_id}: {plate_id} is "
                    f"{actual_plate_gap:.2f}mm from the "
                    f"{_side_label(side, axis)} end face of {current_id}, "
                    f"expected {plate_gap:g}mm"
                ),
                suggested_fix=(
                    f"Move {plate_id} along {axis.upper()} until its inner "
                    f"face has the declared {plate_gap:g}mm V-slot handoff "
                    f"gap from {current_id}."
                ),
                evidence={
                    "handoff": handoff_id,
                    "current_instance": current.id,
                    "plate_instance": plate.id,
                    "axis": axis,
                    "side": side,
                    "current_end_from": current_end_from,
                    "actual_plate_gap_mm": round(actual_plate_gap, 3),
                    "expected_plate_gap_mm": plate_gap,
                    "position_tolerance_mm": position_tol,
                },
            ))

        spacer_id = _handoff_instance(raw, "spacer_instance")
        if spacer_id:
            if spacer_id not in by_id:
                partial_handoffs.append(handoff_id)
            else:
                spacer = by_id[spacer_id]
                bb_spacer = bboxes[spacer_id]
                actual_spacer = _bbox_axis_len(bb_spacer, axis_idx)
                target = _as_float(raw.get("spacer_mm"), spacer_target)
                minimum = _as_float(raw.get("min_spacer_mm"), spacer_min)
                candidates = _candidate_spacer_values(
                    raw.get("candidate_spacer_mm")
                ) or spacer_candidates
                too_small = _candidate_spacer_values(
                    raw.get("known_too_small_mm")
                ) or known_too_small
                if minimum and actual_spacer + thickness_tol < minimum:
                    findings.append(Finding(
                        id="vslot_stackup.spacer_too_small",
                        category="assemble",
                        severity=Severity.FAIL,
                        message=(
                            f"{handoff_id}: {spacer_id} is "
                            f"{actual_spacer:.2f}mm along {axis.upper()}, "
                            f"below the {minimum:g}mm minimum"
                        ),
                        suggested_fix=(
                            f"Use a V-slot handoff spacer in the tested "
                            f"{candidates or [target]}mm range; avoid "
                            f"{too_small or [4.0]}mm where movement tolerance "
                            "is insufficient."
                        ),
                        evidence={
                            "handoff": handoff_id,
                            "spacer_instance": spacer.id,
                            "axis": axis,
                            "actual_spacer_mm": round(actual_spacer, 3),
                            "min_spacer_mm": minimum,
                            "known_too_small_mm": too_small,
                        },
                    ))
                elif target and not any(
                    abs(actual_spacer - candidate) <= thickness_tol
                    for candidate in (candidates or [target])
                ):
                    findings.append(Finding(
                        id="vslot_stackup.spacer_not_candidate",
                        category="assemble",
                        severity=Severity.WARN,
                        message=(
                            f"{handoff_id}: {spacer_id} is "
                            f"{actual_spacer:.2f}mm, outside candidate "
                            f"spacer values {candidates or [target]}"
                        ),
                        evidence={
                            "handoff": handoff_id,
                            "spacer_instance": spacer.id,
                            "axis": axis,
                            "actual_spacer_mm": round(actual_spacer, 3),
                            "candidate_spacer_mm": candidates or [target],
                        },
                    ))

                if side == "negative":
                    plate_outer = _bbox_axis_min(bb_plate, axis_idx)
                    spacer_inner = _bbox_axis_max(bb_spacer, axis_idx)
                    spacer_flush = spacer_inner - plate_outer
                else:
                    plate_outer = _bbox_axis_max(bb_plate, axis_idx)
                    spacer_inner = _bbox_axis_min(bb_spacer, axis_idx)
                    spacer_flush = plate_outer - spacer_inner
                if abs(spacer_flush) > position_tol:
                    findings.append(Finding(
                        id="vslot_stackup.spacer_not_on_plate_face",
                        category="assemble",
                        severity=Severity.FAIL,
                        message=(
                            f"{handoff_id}: {spacer_id} is not stacked "
                            f"against the outer face of {plate_id}"
                        ),
                        suggested_fix=(
                            f"Move {spacer_id} along {axis.upper()} so the "
                            f"{target or actual_spacer:g}mm spacer sits "
                            "directly outside the gantry plate."
                        ),
                        evidence={
                            "handoff": handoff_id,
                            "plate_instance": plate.id,
                            "spacer_instance": spacer.id,
                            "axis": axis,
                            "side": side,
                            "flush_delta_mm": round(spacer_flush, 3),
                        },
                    ))

        next_id = _handoff_instance(raw, "next_instance", "to_instance")
        if next_id:
            if next_id not in by_id:
                partial_handoffs.append(handoff_id)
            else:
                next_record = by_id[next_id]
                bb_next = bboxes[next_id]
                reference_id = plate.id
                bb_reference = bb_plate
                expected_gap = _as_float(raw.get("next_gap_mm"), running_gap)
                if spacer_id and spacer_id in by_id:
                    reference_id = spacer_id
                    bb_reference = bboxes[spacer_id]
                    expected_gap = _as_float(raw.get("next_gap_mm"), 0.0)
                if side == "negative":
                    reference_outer = _bbox_axis_min(bb_reference, axis_idx)
                    next_near = _bbox_axis_max(bb_next, axis_idx)
                    actual_gap = reference_outer - next_near
                else:
                    reference_outer = _bbox_axis_max(bb_reference, axis_idx)
                    next_near = _bbox_axis_min(bb_next, axis_idx)
                    actual_gap = next_near - reference_outer
                if abs(actual_gap - expected_gap) > position_tol:
                    findings.append(Finding(
                        id="vslot_stackup.running_gap_out_of_range",
                        category="assemble",
                        severity=Severity.FAIL,
                        message=(
                            f"{handoff_id}: gap from {reference_id} to "
                            f"{next_id} is {actual_gap:.2f}mm, expected "
                            f"{expected_gap:g}mm"
                        ),
                        suggested_fix=(
                            f"Move {next_id} along {axis.upper()} so it sits "
                            f"outside {reference_id} with the "
                            f"{expected_gap:g}mm V-slot stack gap."
                        ),
                        evidence={
                            "handoff": handoff_id,
                            "reference_instance": reference_id,
                            "plate_instance": plate.id,
                            "next_instance": next_record.id,
                            "axis": axis,
                            "side": side,
                            "actual_gap_mm": round(actual_gap, 3),
                            "expected_gap_mm": expected_gap,
                            "position_tolerance_mm": position_tol,
                        },
                    ))

    return findings, {
        "checked": True,
        "checked_handoffs": checked_handoffs,
        "partial_handoffs": sorted(set(partial_handoffs)),
        "skipped_handoffs": skipped_handoffs,
        "instance_ids": list(instance_ids) if instance_ids is not None else None,
        "plate_thickness_mm": default_plate_thickness,
        "running_gap_mm": default_running_gap,
        "min_spacer_mm": spacer_min or None,
        "target_spacer_mm": spacer_target or None,
        "known_too_small_mm": known_too_small,
    }


def _run_frame_adjacency(
    spec: AssemblySpec,
    spec_path: Path,
    plan: AssemblyBuildPlan,
    instance_ids: Iterable[str] | None = None,
    shape_cache: GeometryShapeCache | None = None,
) -> tuple[List[Finding], dict]:
    config = _validation_section(spec, "frame_adjacency")
    joints_raw = config.get("joints", [])
    findings: List[Finding] = []
    if not isinstance(joints_raw, list):
        findings.append(Finding(
            id="frame_adjacency.config_invalid",
            category="assemble",
            severity=Severity.FAIL,
            message="validation.frame_adjacency.joints must be a list",
        ))
        return findings, {"checked": False, "reason": "config_invalid"}

    records, shape_findings = _placed_instance_shapes(
        spec, spec_path, plan, instance_ids=instance_ids, shape_cache=shape_cache
    )
    findings.extend(shape_findings)
    by_id = {record.id: record for record in records}
    bboxes = {record.id: _bbox_tuple(record.shape) for record in records}

    default_gap = _as_float(config.get("gap_mm"), 0.0)
    position_tol = _as_float(config.get("position_tolerance_mm"), 0.5)
    default_min_overlap = _as_float(config.get("min_overlap_mm"), 1.0)

    checked_joints: List[str] = []
    partial_joints: List[str] = []
    skipped_joints: List[str] = []
    gap_failures_by_member: Dict[tuple[str, int], List[dict]] = {}

    for index, raw in enumerate(joints_raw, start=1):
        joint_id = _handoff_id(raw, index)
        if not isinstance(raw, dict):
            findings.append(Finding(
                id="frame_adjacency.joint_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{joint_id}: joint entry must be a mapping",
            ))
            continue

        from_id = _handoff_instance(raw, "from_instance", "a_instance")
        to_id = _handoff_instance(raw, "to_instance", "b_instance")
        axis = str(raw.get("axis", "")).lower()
        axis_idx = _axis_index(axis)
        side = _side_value(raw.get("side"))
        if not from_id or not to_id or axis_idx is None or not side:
            findings.append(Finding(
                id="frame_adjacency.joint_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{joint_id}: requires from_instance, to_instance, "
                    "axis, and side"
                ),
                evidence={"joint": joint_id},
            ))
            continue

        if from_id not in by_id or to_id not in by_id:
            if instance_ids is not None:
                partial_joints.append(joint_id)
            else:
                skipped_joints.append(joint_id)
            continue

        checked_joints.append(joint_id)
        from_record = by_id[from_id]
        to_record = by_id[to_id]
        bb_from = bboxes[from_id]
        bb_to = bboxes[to_id]
        expected_gap = _as_float(raw.get("gap_mm"), default_gap)
        min_overlap = _as_float(raw.get("min_overlap_mm"), default_min_overlap)

        if side == "positive":
            from_face = _bbox_axis_max(bb_from, axis_idx)
            to_near = _bbox_axis_min(bb_to, axis_idx)
            actual_gap = to_near - from_face
            move_delta = expected_gap - actual_gap
        else:
            from_face = _bbox_axis_min(bb_from, axis_idx)
            to_near = _bbox_axis_max(bb_to, axis_idx)
            actual_gap = from_face - to_near
            move_delta = actual_gap - expected_gap

        if abs(actual_gap - expected_gap) > position_tol:
            sign = "+" if move_delta >= 0 else "-"
            gap_record = {
                "joint": joint_id,
                "from_instance": from_record.id,
                "to_instance": to_record.id,
                "axis": axis,
                "side": side,
                "actual_gap_mm": round(actual_gap, 3),
                "expected_gap_mm": expected_gap,
                "move_delta_mm": round(move_delta, 3),
            }
            gap_failures_by_member.setdefault((to_record.id, axis_idx), []).append(
                gap_record
            )
            findings.append(Finding(
                id="frame_adjacency.gap_out_of_range",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{joint_id}: static frame joint gap between {from_id} "
                    f"and {to_id} is {actual_gap:.2f}mm along "
                    f"{axis.upper()}, expected {expected_gap:g}mm"
                ),
                suggested_fix=(
                    f"Move {to_id} {sign}{axis.upper()} by "
                    f"{abs(move_delta):.2f}mm or add an authored connector/"
                    "spacer STEP declared in the assembly spec."
                ),
                evidence={
                    "joint": joint_id,
                    "from_instance": from_record.id,
                    "to_instance": to_record.id,
                    "axis": axis,
                    "side": side,
                    "actual_gap_mm": round(actual_gap, 3),
                    "expected_gap_mm": expected_gap,
                    "position_tolerance_mm": position_tol,
                    "bbox_from": [round(value, 3) for value in bb_from],
                    "bbox_to": [round(value, 3) for value in bb_to],
                },
            ))

        overlap_failures = []
        for other_idx in range(3):
            if other_idx == axis_idx:
                continue
            overlap = _bbox_axis_overlap(bb_from, bb_to, other_idx)
            if overlap + position_tol < min_overlap:
                overlap_failures.append({
                    "axis": _axis_label(other_idx),
                    "overlap_mm": round(overlap, 3),
                })
        if overlap_failures:
            findings.append(Finding(
                id="frame_adjacency.insufficient_bearing",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{joint_id}: {from_id} and {to_id} do not have enough "
                    "overlap on the structural bearing axes"
                ),
                suggested_fix=(
                    f"Align {to_id} so the mated C-Beam/post faces overlap "
                    f"by at least {min_overlap:g}mm on the axes perpendicular "
                    f"to {axis.upper()}."
                ),
                evidence={
                    "joint": joint_id,
                    "from_instance": from_record.id,
                    "to_instance": to_record.id,
                    "axis": axis,
                    "side": side,
                    "min_overlap_mm": min_overlap,
                    "overlap_failures": overlap_failures,
                },
            ))

    for (member_id, axis_idx), gaps in sorted(gap_failures_by_member.items()):
        sides = {str(gap["side"]) for gap in gaps}
        if not {"positive", "negative"}.issubset(sides):
            continue
        excess_gap = sum(
            max(0.0, float(gap["actual_gap_mm"]) - float(gap["expected_gap_mm"]))
            for gap in gaps
        )
        if excess_gap <= position_tol:
            continue
        axis = _axis_label(axis_idx)
        findings.append(Finding(
            id="frame_adjacency.member_too_short_for_span",
            category="assemble",
            severity=Severity.FAIL,
            message=(
                f"{member_id}: static frame member cannot close its declared "
                f"{axis.upper()} joints by translation; paired gaps total "
                f"{excess_gap:.2f}mm"
            ),
            suggested_fix=(
                f"Resolve {member_id} with an authored connector/spacer STEP, "
                "a declared splice/second rail, or a corrected frame datum; "
                "do not hide this by adding clearance to a static frame joint."
            ),
            evidence={
                "member_instance": member_id,
                "axis": axis,
                "paired_gap_total_mm": round(excess_gap, 3),
                "gap_findings": gaps,
            },
        ))

    return findings, {
        "checked": True,
        "checked_joints": checked_joints,
        "partial_joints": sorted(set(partial_joints)),
        "skipped_joints": skipped_joints,
        "instance_ids": list(instance_ids) if instance_ids is not None else None,
        "gap_mm": default_gap,
        "position_tolerance_mm": position_tol,
        "min_overlap_mm": default_min_overlap,
    }


def _run_open_channel_orientation(
    spec: AssemblySpec,
    spec_path: Path,
    plan: AssemblyBuildPlan,
    instance_ids: Iterable[str] | None = None,
) -> tuple[List[Finding], dict]:
    config = _validation_section(spec, "open_channel_orientation")
    requirements = config.get("requirements", [])
    findings: List[Finding] = []
    if not isinstance(requirements, list):
        findings.append(Finding(
            id="open_channel_orientation.config_invalid",
            category="assemble",
            severity=Severity.FAIL,
            message="validation.open_channel_orientation.requirements must be a list",
        ))
        return findings, {"checked": False, "reason": "config_invalid"}

    by_id = {instance.id: instance for instance in spec.instances}
    included = set(instance_ids) if instance_ids is not None else None
    tolerance = _as_float(config.get("angle_tolerance_deg"), 8.0)
    checked: List[str] = []
    partial: List[str] = []
    skipped: List[str] = []

    for index, raw in enumerate(requirements, start=1):
        requirement_id = _handoff_id(raw, index)
        if not isinstance(raw, dict):
            findings.append(Finding(
                id="open_channel_orientation.requirement_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{requirement_id}: requirement entry must be a mapping",
            ))
            continue

        instance_id = str(raw.get("instance", "")).strip()
        local_axis = raw.get("local_open_axis")
        expected_axis = raw.get("expected_global_axis")
        if not instance_id or local_axis is None or expected_axis is None:
            findings.append(Finding(
                id="open_channel_orientation.requirement_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{requirement_id}: requires instance, local_open_axis, "
                    "and expected_global_axis"
                ),
                evidence={"requirement": requirement_id},
            ))
            continue
        if included is not None and instance_id not in included:
            partial.append(requirement_id)
            continue
        instance = by_id.get(instance_id)
        if instance is None:
            skipped.append(requirement_id)
            findings.append(Finding(
                id="open_channel_orientation.instance_missing",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{requirement_id}: instance {instance_id!r} not found",
                evidence={"requirement": requirement_id, "instance": instance_id},
            ))
            continue

        try:
            local = _normalize_vector(local_axis)
            expected = _normalize_vector(expected_axis)
        except Exception:
            local = None
            expected = None
        if local is None or expected is None:
            findings.append(Finding(
                id="open_channel_orientation.requirement_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{requirement_id}: local/expected axes must be nonzero vectors",
                evidence={"requirement": requirement_id},
            ))
            continue

        actual = _normalize_vector(_apply_transform_to_vector(local, instance.transform))
        if actual is None:
            findings.append(Finding(
                id="open_channel_orientation.requirement_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{requirement_id}: transformed open-channel vector is zero",
                evidence={"requirement": requirement_id},
            ))
            continue

        checked.append(requirement_id)
        angle = _angle_between_vectors(actual, expected)
        if angle > tolerance:
            findings.append(Finding(
                id="open_channel_orientation.channel_not_inward",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"{requirement_id}: {instance_id} open-channel normal is "
                    f"{angle:.1f} degrees from the expected inward direction"
                ),
                suggested_fix=(
                    f"Rotate {instance_id} around its gantry axis so the "
                    "C-Beam open channel faces the inside of the printer."
                ),
                evidence={
                    "requirement": requirement_id,
                    "instance": instance_id,
                    "actual_global_axis": [round(value, 6) for value in actual],
                    "expected_global_axis": [round(value, 6) for value in expected],
                    "angle_deg": round(angle, 3),
                    "angle_tolerance_deg": tolerance,
                },
            ))

    return findings, {
        "checked": True,
        "checked_requirements": checked,
        "partial_requirements": sorted(set(partial)),
        "skipped_requirements": skipped,
        "instance_ids": list(instance_ids) if instance_ids is not None else None,
        "angle_tolerance_deg": tolerance,
    }


def _run_bbox_alignment(
    spec: AssemblySpec,
    spec_path: Path,
    plan: AssemblyBuildPlan,
    instance_ids: Iterable[str] | None = None,
    shape_cache: GeometryShapeCache | None = None,
) -> tuple[List[Finding], dict]:
    config = _validation_section(spec, "bbox_alignment")
    checks_raw = config.get("checks", [])
    findings: List[Finding] = []
    if not isinstance(checks_raw, list):
        findings.append(Finding(
            id="bbox_alignment.config_invalid",
            category="assemble",
            severity=Severity.FAIL,
            message="validation.bbox_alignment.checks must be a list",
        ))
        return findings, {"checked": False, "reason": "config_invalid"}

    records, shape_findings = _placed_instance_shapes(
        spec, spec_path, plan, instance_ids=instance_ids, shape_cache=shape_cache
    )
    findings.extend(shape_findings)
    bboxes = {record.id: _bbox_tuple(record.shape) for record in records}
    included = set(instance_ids) if instance_ids is not None else None
    tolerance = _as_float(config.get("tolerance_mm"), 0.5)
    checked: List[str] = []
    partial: List[str] = []
    skipped: List[str] = []

    for index, raw in enumerate(checks_raw, start=1):
        check_id = _handoff_id(raw, index)
        if not isinstance(raw, dict):
            findings.append(Finding(
                id="bbox_alignment.check_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{check_id}: bbox alignment check must be a mapping",
            ))
            continue

        instance_id = str(raw.get("instance", "")).strip()
        axis = str(raw.get("axis", "")).lower()
        axis_idx = _axis_index(axis)
        if not instance_id or axis_idx is None:
            findings.append(Finding(
                id="bbox_alignment.check_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{check_id}: requires instance and axis",
                evidence={"check": check_id},
            ))
            continue

        reference_id = str(raw.get("reference_instance", "")).strip()
        if included is not None and (
            instance_id not in included or (reference_id and reference_id not in included)
        ):
            partial.append(check_id)
            continue
        bbox = bboxes.get(instance_id)
        if bbox is None:
            skipped.append(check_id)
            findings.append(Finding(
                id="bbox_alignment.instance_missing",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{check_id}: instance {instance_id!r} not found",
                evidence={"check": check_id, "instance": instance_id},
            ))
            continue

        checked.append(check_id)
        expected_size_raw = raw.get("expected_size_mm")
        if isinstance(expected_size_raw, (int, float)):
            expected_size = float(expected_size_raw)
            actual_size = _bbox_axis_len(bbox, axis_idx)
            delta = actual_size - expected_size
            if abs(delta) > tolerance:
                findings.append(Finding(
                    id="bbox_alignment.size_mismatch",
                    category="assemble",
                    severity=Severity.FAIL,
                    message=(
                        f"{check_id}: {instance_id} {_axis_label(axis_idx).upper()} "
                        f"size is {actual_size:.3f} mm, expected {expected_size:.3f} mm"
                    ),
                    suggested_fix=(
                        f"Rotate or replace {instance_id} so its "
                        f"{expected_size:g} mm dimension is aligned to "
                        f"global {_axis_label(axis_idx).upper()}."
                    ),
                    evidence={
                        "check": check_id,
                        "instance": instance_id,
                        "axis": _axis_label(axis_idx),
                        "actual_size_mm": round(actual_size, 3),
                        "expected_size_mm": expected_size,
                        "delta_mm": round(delta, 3),
                        "tolerance_mm": tolerance,
                    },
                ))

        if reference_id:
            side = _side_value(raw.get("side"))
            reference_side = _side_value(raw.get("reference_side"))
            if not side or not reference_side:
                findings.append(Finding(
                    id="bbox_alignment.check_invalid",
                    category="assemble",
                    severity=Severity.FAIL,
                    message=(
                        f"{check_id}: reference checks require side and "
                        "reference_side"
                    ),
                    evidence={"check": check_id},
                ))
                continue
            reference_bbox = bboxes.get(reference_id)
            if reference_bbox is None:
                skipped.append(check_id)
                findings.append(Finding(
                    id="bbox_alignment.reference_missing",
                    category="assemble",
                    severity=Severity.FAIL,
                    message=f"{check_id}: reference instance {reference_id!r} not found",
                    evidence={"check": check_id, "reference_instance": reference_id},
                ))
                continue
            face = (
                _bbox_axis_max(bbox, axis_idx)
                if side == "positive" else _bbox_axis_min(bbox, axis_idx)
            )
            reference_face = (
                _bbox_axis_max(reference_bbox, axis_idx)
                if reference_side == "positive"
                else _bbox_axis_min(reference_bbox, axis_idx)
            )
            expected_offset = _as_float(raw.get("expected_offset_mm"), 0.0)
            delta = face - reference_face - expected_offset
            if abs(delta) > tolerance:
                shift = -delta
                sign = "+" if shift >= 0 else "-"
                findings.append(Finding(
                    id="bbox_alignment.face_mismatch",
                    category="assemble",
                    severity=Severity.FAIL,
                    message=(
                        f"{check_id}: {instance_id} {_side_label(side, axis)} face "
                        f"is offset {delta:.3f} mm from {reference_id} "
                        f"{_side_label(reference_side, axis)} face"
                    ),
                    suggested_fix=(
                        f"Shift {instance_id} {sign}{_axis_label(axis_idx).upper()} "
                        f"by {abs(shift):.3f} mm or update the declared datum."
                    ),
                    evidence={
                        "check": check_id,
                        "instance": instance_id,
                        "reference_instance": reference_id,
                        "axis": _axis_label(axis_idx),
                        "side": side,
                        "reference_side": reference_side,
                        "actual_face_mm": round(face, 3),
                        "reference_face_mm": round(reference_face, 3),
                        "expected_offset_mm": expected_offset,
                        "delta_mm": round(delta, 3),
                        "tolerance_mm": tolerance,
                    },
                ))

    return findings, {
        "checked": True,
        "checked_checks": checked,
        "partial_checks": sorted(set(partial)),
        "skipped_checks": skipped,
        "instance_ids": list(instance_ids) if instance_ids is not None else None,
        "tolerance_mm": tolerance,
    }


def _run_spec_interference(
    spec: AssemblySpec,
    spec_path: Path,
    plan: AssemblyBuildPlan,
    instance_ids: Iterable[str] | None = None,
    preferred_movable_ids: Iterable[str] | None = None,
    shape_cache: GeometryShapeCache | None = None,
) -> tuple[List[Finding], dict]:
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    # Preserve the historical reporting threshold and bbox screen. Screening
    # is not an exact query, and a zero intersection volume is not clearance proof.
    from .bbox import validate_bbox

    config = _validation_section(spec, "interference")
    min_volume = float(config.get("min_volume_mm3", config.get("min_volume", 1.0)))
    clearance = float(config.get("min_clearance_mm", 1.0))
    max_findings = int(config.get("max_findings", 50))
    skip_roles = {str(value) for value in config.get("skip_roles", [])}
    skip_instances = {str(value) for value in config.get("skip_instances", [])}
    skip_pairs = {
        _pair_key(str(pair[0]), str(pair[1]))
        for pair in config.get("skip_pairs", [])
        if isinstance(pair, list) and len(pair) == 2
    }
    selected_ids = list(instance_ids) if instance_ids is not None else None
    selected = set(selected_ids) if selected_ids is not None else None
    scoped_instances = [item for item in spec.instances if selected is None or item.id in selected]
    records, findings = _placed_instance_shapes(
        spec, spec_path, plan, instance_ids=selected_ids, shape_cache=shape_cache
    )
    # Shape-cache findings belong to the importer, not this query invocation.
    findings = list(findings)
    by_id = {record.id: record for record in records}
    missing_ids = sorted(item.id for item in scoped_instances if item.id not in by_id)
    bboxes = {}
    invalid_bbox_ids = []
    for record in records:
        try:
            bboxes[record.id] = validate_bbox(_bbox_tuple(record.shape))
        except Exception:
            invalid_bbox_ids.append(record.id)
    preferred = {str(value) for value in preferred_movable_ids or []}
    pair_results = []
    counts = Counter()
    reason_counts = Counter()
    below_threshold_overlap_pairs = 0
    checked_pairs = 0
    clip_count = 0
    max_findings_reached = False
    execution_error_limit_reached = False
    bulk_not_attempted_pairs = 0
    detail_limit = _INTERFERENCE_PAIR_DETAIL_LIMIT
    total_pairs = len(scoped_instances) * (len(scoped_instances) - 1) // 2

    def record_pair(pair: dict, **result) -> None:
        nonlocal below_threshold_overlap_pairs
        pair.update(result)
        counts[pair["status"]] += 1
        if "reason" in pair:
            reason_counts[pair["reason"]] += 1
        if pair["status"] == "successful_overlap" and not pair["above_threshold"]:
            below_threshold_overlap_pairs += 1
        if len(pair_results) < detail_limit:
            pair_results.append(pair)

    # Small scopes retain the complete ordered ledger. For large scopes, count
    # whole excluded sets without visiting every excluded pair. Guard unusual
    # duplicate/delimiter IDs to preserve the existing _pair_key semantics.
    scoped_ids = {item.id for item in scoped_instances}
    bulk_scope = (total_pairs > detail_limit and len(scoped_ids) == len(scoped_instances)
                  and all("||" not in instance_id for instance_id in scoped_ids))
    candidate_instances = scoped_instances
    remaining_configured_pairs = set()
    if bulk_scope:
        instance_allowed = [item for item in scoped_instances if item.id not in skip_instances]
        candidate_instances = [item for item in instance_allowed if item.role not in skip_roles]
        instance_allowed_pairs = len(instance_allowed) * (len(instance_allowed) - 1) // 2
        candidate_pairs = len(candidate_instances) * (len(candidate_instances) - 1) // 2
        reason_counts["configured_instance"] = total_pairs - instance_allowed_pairs
        reason_counts["configured_role"] = instance_allowed_pairs - candidate_pairs
        counts["skipped"] = total_pairs - candidate_pairs
        candidate_ids = {item.id for item in candidate_instances}
        remaining_configured_pairs = {
            _pair_key(str(pair[0]), str(pair[1]))
            for pair in config.get("skip_pairs", [])
            if isinstance(pair, list) and len(pair) == 2
            and str(pair[0]) != str(pair[1])
            and str(pair[0]) in candidate_ids and str(pair[1]) in candidate_ids
        }

    for instance_a, instance_b in combinations(candidate_instances, 2):
        # After a reporting cap, unvisited pairs have no bbox or exact-query
        # result. Preserve policy exclusions; conservatively count the rest as
        # not attempted instead of traversing the potentially quadratic tail.
        if bulk_scope and (max_findings_reached or counts["failed"] >= detail_limit):
            stop_reason = "max_findings_reached" if max_findings_reached else "execution_error_limit_reached"
            execution_error_limit_reached = stop_reason == "execution_error_limit_reached"
            skipped_remaining = len(remaining_configured_pairs)
            bulk_not_attempted_pairs = total_pairs - sum(counts.values()) - skipped_remaining
            counts["skipped"] += skipped_remaining
            reason_counts["configured_pair"] += skipped_remaining
            counts["not_attempted"] += bulk_not_attempted_pairs
            reason_counts[stop_reason] += bulk_not_attempted_pairs
            break
        pair = {"instance_a": instance_a.id, "instance_b": instance_b.id}
        if instance_a.id in skip_instances or instance_b.id in skip_instances:
            record_pair(pair, status="skipped", reason="configured_instance")
            continue
        if instance_a.role in skip_roles or instance_b.role in skip_roles:
            record_pair(pair, status="skipped", reason="configured_role")
            continue
        pair_key = _pair_key(instance_a.id, instance_b.id)
        if pair_key in skip_pairs:
            record_pair(pair, status="skipped", reason="configured_pair")
            remaining_configured_pairs.discard(pair_key)
            continue
        if instance_a.id not in by_id or instance_b.id not in by_id:
            record_pair(pair, status="not_attempted", reason="missing_shape")
            continue
        if instance_a.id not in bboxes or instance_b.id not in bboxes:
            record_pair(pair, status="not_attempted", reason="invalid_bbox")
            continue
        a, b = by_id[instance_a.id], by_id[instance_b.id]
        bb_a, bb_b = bboxes[a.id], bboxes[b.id]
        if not _bbox_overlaps(bb_a, bb_b):
            record_pair(pair, status="skipped", reason="bbox_screened")
            continue
        if max_findings_reached:
            record_pair(pair, status="not_attempted", reason="max_findings_reached")
            continue

        # checked_pairs retains its historical attempted-call meaning.
        # Successful completion is separately counted below.
        checked_pairs += 1
        stage = "constructor"
        try:
            common = BRepAlgoAPI_Common(a.shape.wrapped, b.shape.wrapped)
            stage = "build"
            common.Build()
            stage = "is_done"
            if not common.IsDone():
                stage = "boolean_not_done"
                raise ValueError("boolean did not complete")
            stage = "volume"
            props = GProp_GProps()
            BRepGProp.VolumeProperties_s(common.Shape(), props)
            volume = float(props.Mass())
            if not math.isfinite(volume) or volume < 0:
                stage = "invalid_volume"
                raise ValueError("invalid intersection volume")
        except Exception:
            reason = stage if stage in {"boolean_not_done", "invalid_volume"} else f"{stage}_failed"
            record_pair(pair, status="failed", reason=reason)
            if counts["failed"] <= detail_limit:
                findings.append(Finding(
                    id="interference.execution_error",
                    category="interference",
                    severity=Severity.FAIL,
                    message=f"Exact intersection query failed for {a.id} and {b.id}",
                    evidence={**pair, "backend": "OCP", "stage": stage},
                ))
            continue
        record_pair(pair,
            status="successful_overlap" if volume > 0 else "successful_empty",
            volume_mm3=volume,
            above_threshold=volume > min_volume,
        )
        if volume <= min_volume:
            continue
        repair = _choose_interference_repair(
            a,
            bb_a,
            b,
            bb_b,
            clearance,
            preferred_movable_ids=preferred,
        )
        sign = "+" if repair.shift_mm >= 0 else "-"
        suggestion = (
            f"shift {repair.target_id} {sign}{repair.axis.upper()} "
            f"by {abs(repair.shift_mm):.2f}mm to clear the paired part "
            f"with {clearance:g}mm clearance"
        )
        findings.append(Finding(
            id="interference.clip",
            category="interference",
            severity=Severity.FAIL,
            message=(
                f"{a.id} ({a.role}) clips {b.id} ({b.role}) "
                f"by {volume:.0f} mm3"
            ),
            suggested_fix=suggestion,
            evidence={
                "instance_a": a.id,
                "role_a": a.role,
                "source_ref_a": a.source_ref,
                "instance_b": b.id,
                "role_b": b.role,
                "source_ref_b": b.source_ref,
                "volume_mm3": round(volume, 1),
                "center_a": [round(value, 3) for value in _bbox_center_from_tuple(bb_a)],
                "center_b": [round(value, 3) for value in _bbox_center_from_tuple(bb_b)],
                "bbox_a": [round(value, 3) for value in bb_a],
                "bbox_b": [round(value, 3) for value in bb_b],
                "overlap_dims_mm": [round(value, 3) for value in repair.overlap_dims],
                "suggest_shift": {
                    "target_instance": repair.target_id,
                    "axis": repair.axis,
                    "mm": round(repair.shift_mm, 3),
                    "clearance_mm": clearance,
                    "basis": repair.basis,
                },
            },
        ))
        clip_count += 1
        if clip_count >= max_findings:
            max_findings_reached = True

    screened_pairs = reason_counts["bbox_screened"]
    policy_skipped_pairs = counts["skipped"] - screened_pairs
    eligible_pairs = total_pairs - policy_skipped_pairs
    successful_pairs = counts["successful_empty"] + counts["successful_overlap"]
    incomplete = bool(counts["failed"] or counts["not_attempted"] or missing_ids or invalid_bbox_ids
                      or any(finding.severity == Severity.FAIL for finding in findings
                             if finding.id != "interference.clip"))
    if incomplete:
        findings.append(Finding(
            id="interference.incomplete",
            category="interference",
            severity=Severity.FAIL,
            message="Instance interference coverage is incomplete; unresolved pairs are not clear",
            evidence={"failed_pairs": counts["failed"],
                      "not_attempted_pairs": counts["not_attempted"],
                      "missing_instance_ids": missing_ids,
                      "invalid_bbox_instance_ids": sorted(invalid_bbox_ids)},
        ))
    reason = ("incomplete" if incomplete else "no_eligible_pairs" if not eligible_pairs
              else "screening_only" if not checked_pairs else "completed")
    return findings, {
        "checked": successful_pairs > 0 and not incomplete,
        "checked_pairs": checked_pairs,
        "checked_pairs_semantics": "attempted_exact_intersections",
        "exact_attempted_pairs": checked_pairs,
        "exact_successful_pairs": successful_pairs,
        "exact_failed_pairs": counts["failed"],
        "successful_empty_pairs": counts["successful_empty"],
        "successful_overlap_pairs": counts["successful_overlap"],
        "below_threshold_overlap_pairs": below_threshold_overlap_pairs,
        "screened_pairs": screened_pairs,
        "policy_skipped_pairs": policy_skipped_pairs,
        "not_attempted_pairs": counts["not_attempted"],
        "total_pairs": total_pairs,
        "eligible_pairs": eligible_pairs,
        "coverage_complete": not incomplete,
        "exact_coverage_complete": eligible_pairs > 0 and successful_pairs == eligible_pairs and not incomplete,
        "reason": reason,
        "successful_empty_semantics": "zero_intersection_volume_not_clearance_proof",
        "pair_results": pair_results,
        "pair_results_limit": detail_limit,
        "pair_results_omitted": total_pairs - len(pair_results),
        "pair_results_complete": len(pair_results) == total_pairs,
        "pair_status_counts": dict(counts),
        "pair_reason_counts": {reason: count for reason, count in reason_counts.items() if count},
        "bulk_not_attempted_pairs": bulk_not_attempted_pairs,
        "bulk_not_attempted_semantics": "unvisited_pairs_not_bbox_screened",
        "execution_error_limit_reached": execution_error_limit_reached,
        "execution_error_detail_limit": detail_limit,
        "execution_error_details_omitted": max(0, counts["failed"] - detail_limit),
        "placed_instances": len(records),
        "missing_instance_ids": missing_ids,
        "invalid_bbox_instance_ids": sorted(invalid_bbox_ids),
        "max_findings_reached": max_findings_reached,
        "min_volume_mm3": min_volume,
        "bbox_screen_tolerance_mm": -0.5,
        "instance_ids": selected_ids,
        "preferred_movable_ids": sorted(preferred) or None,
    }


def _with_sequence_step(finding: Finding, step_id: str) -> Finding:
    return Finding(
        id=finding.id,
        category=finding.category,
        severity=finding.severity,
        message=f"{step_id}: {finding.message}",
        suggested_fix=finding.suggested_fix,
        evidence={**finding.evidence, "sequence_step": step_id},
    )


def write_design_inventory(plan: AssemblyBuildPlan, output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(plan.to_dict(), f, indent=2)
        f.write("\n")


def write_assembly_bom_csv(
    plan: AssemblyBuildPlan,
    output_path: str | Path,
    instance_ids: Iterable[str] | None = None,
) -> None:
    path = Path(output_path)
    if not path.is_absolute():
        path = _resolve_output_path(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)

    wanted = set(instance_ids) if instance_ids is not None else None
    rows: Dict[tuple, dict] = {}
    for instance in plan.instances:
        if wanted is not None and instance.id not in wanted:
            continue
        key = (
            instance.source_ref,
            instance.role,
            instance.color_label or "",
            instance.connector_metadata,
        )
        row = rows.setdefault(key, {
            "quantity": 0,
            "role": instance.role,
            "source_ref": instance.source_ref,
            "resolved_path": instance.resolved_path,
            "color_label": instance.color_label or "",
            "connector_metadata": instance.connector_metadata,
            "instance_ids": [],
        })
        row["quantity"] += 1
        row["instance_ids"].append(instance.id)

    with path.open("w", encoding="utf-8", newline="") as f:
        fieldnames = [
            "quantity",
            "role",
            "source_ref",
            "resolved_path",
            "color_label",
            "connector_metadata",
            "instance_ids",
        ]
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in sorted(rows.values(), key=lambda r: (r["role"], r["source_ref"])):
            writer.writerow({
                **row,
                "instance_ids": ";".join(row["instance_ids"]),
            })


def inspect_component(
    spec_path: str | Path,
    component_id: str | None = None,
    source_path: str | Path | None = None,
    render_views: bool = False,
    views: Optional[List[str]] = None,
    views_dir: str | Path | None = None,
    renderer: Optional[Callable[..., str]] = None,
) -> Report:
    start = time.time()
    spec_file = Path(spec_path)
    spec_dir = spec_file.resolve().parent
    spec = _resolved_spec(spec_file)
    manifest_sources = _load_manifest_sources(spec.manifests, spec_dir)

    findings: List[Finding] = []
    if bool(component_id) == bool(source_path):
        findings.append(Finding(
            id="assemble.inspect_component_selector_invalid",
            category="assemble",
            severity=Severity.FAIL,
            message="provide exactly one of component_id or source_path",
        ))
        source_ref = "<invalid-selector>"
        resolved = Path(source_ref)
    elif component_id:
        if component_id not in manifest_sources:
            findings.append(Finding(
                id="assemble.inspect_component_missing_manifest_entry",
                category="assemble",
                severity=Severity.FAIL,
                message=f"component_id not found in manifests: {component_id}",
                evidence={"component_id": component_id},
            ))
            source_ref = component_id
            resolved = Path(component_id)
        else:
            source_ref = manifest_sources[component_id]
            resolved = resolve_source_path(source_ref, spec, spec_dir)
    else:
        source_ref = str(source_path)
        resolved = resolve_source_path(source_ref, spec, spec_dir)

    exists = resolved.exists()
    part_summaries: List[dict] = []
    signature_histogram: Dict[str, int] = {}
    render_outputs: List[ReviewViewOutput] = []
    if not exists:
        findings.append(Finding(
            id="assemble.inspect_component_source_missing",
            category="assemble",
            severity=Severity.FAIL,
            message=f"component STEP not found: {source_ref}",
            evidence={
                "source_ref": source_ref,
                "resolved_path": _display_path(resolved),
            },
        ))
    elif source_ref.strip().lower().startswith(GENERATED_SOURCE_PREFIXES):
        findings.extend(_generation_policy_findings(AssemblyBuildPlan(
            spec_path=str(spec_path),
            output_step=spec.outputs.step,
            dry_run=True,
            instances=[ResolvedInstance(
                id=component_id or "source_path",
                role="component",
                source_ref=source_ref,
                resolved_path=_display_path(resolved),
                exists=True,
                transform={"translate_mm": [0.0, 0.0, 0.0], "rotate_deg": [0.0, 0.0, 0.0]},
            )],
        )))
    else:
        from .inventory import center, load_and_dedup, sig

        parts = load_and_dedup(str(resolved))
        if not parts:
            findings.append(Finding(
                id="assemble.inspect_component_empty",
                category="assemble",
                severity=Severity.FAIL,
                message=f"component STEP loaded but no solids/shells were found: {source_ref}",
                evidence={"resolved_path": _display_path(resolved)},
            ))
        for index, part in enumerate(parts):
            signature = sig(part)
            key = ",".join(f"{value:g}" for value in signature)
            signature_histogram[key] = signature_histogram.get(key, 0) + 1
            part_summaries.append({
                "index": index,
                "signature_mm": list(signature),
                "center_mm": [round(value, 3) for value in center(part)],
                "bbox_mm": _shape_bbox(part),
            })

        if render_views:
            view_names = views or ["front", "side", "top", "iso"]
            out_dir = (
                Path(views_dir)
                if views_dir is not None
                else _resolve_output_path(spec.outputs.views_dir) / "components"
            )
            if not out_dir.is_absolute():
                out_dir = _resolve_output_path(str(out_dir))
            safe_id = component_id or Path(source_ref).stem
            safe_id = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in safe_id)
            out_dir.mkdir(parents=True, exist_ok=True)
            if renderer is None:
                from .render import render_step_to_png as renderer
            for view_name in view_names:
                output = out_dir / f"{safe_id}_{view_name}.png"
                try:
                    renderer(
                        str(resolved),
                        str(output),
                        width=900,
                        height=700,
                        view=view_name,
                    )
                    render_outputs.append(ReviewViewOutput(
                        name=f"{safe_id}_{view_name}",
                        view=view_name,
                        output_path=_display_path(output),
                        width=900,
                        height=700,
                        rendered=output.exists(),
                    ))
                    if not output.exists():
                        findings.append(Finding(
                            id="assemble.inspect_component_render_missing_output",
                            category="assemble",
                            severity=Severity.FAIL,
                            message=f"{view_name}: renderer completed but no PNG was written",
                            evidence={"output_path": _display_path(output)},
                        ))
                except Exception as exc:
                    findings.append(Finding(
                        id="assemble.inspect_component_render_failed",
                        category="assemble",
                        severity=Severity.FAIL,
                        message=f"{view_name}: component render failed: {exc}",
                        evidence={"view": view_name, "output_path": _display_path(output)},
                    ))
                    render_outputs.append(ReviewViewOutput(
                        name=f"{safe_id}_{view_name}",
                        view=view_name,
                        output_path=_display_path(output),
                        width=900,
                        height=700,
                        rendered=False,
                        message=str(exc),
                    ))

    report = Report(
        findings=findings,
        confidence_budget=ConfidenceBudget(
            checked=[
                "component source path resolution",
                "STEP loadability" if exists else "STEP path presence",
                "bbox signature extraction" if part_summaries else "bbox signature extraction not completed",
            ],
            not_checked=[] if render_views else ["component review rendering"],
            assumptions=list(spec.assumptions),
        ),
        duration_ms=(time.time() - start) * 1000,
        meta={
            "spec": str(spec_path),
            "component_id": component_id,
            "source_ref": source_ref,
            "resolved_path": _display_path(resolved),
            "exists": exists,
            "part_count": len(part_summaries),
            "signature_histogram": signature_histogram,
            "parts": part_summaries,
            "rendered_views": [asdict(output) for output in render_outputs],
        },
    )
    report.overall = report.compute_overall()
    return report


def _sequence_output_dir(spec: AssemblySpec, output_dir: str | Path | None) -> Path:
    if output_dir is not None:
        path = Path(output_dir)
    else:
        step_path = _resolve_output_path(spec.outputs.step)
        path = step_path.parent / "sequence"
    if not path.is_absolute():
        path = _resolve_output_path(str(path))
    return path


def _review_views_for_names(spec: AssemblySpec, view_names: List[str]) -> List[ReviewView]:
    by_key: Dict[str, ReviewView] = {}
    for view in spec.review_views:
        by_key[view.name] = view
        by_key[view.view] = view

    resolved: List[ReviewView] = []
    for name in view_names:
        if name in by_key:
            view = by_key[name]
            resolved.append(ReviewView(
                name=name,
                view=view.view,
                width=view.width,
                height=view.height,
                azimuth=view.azimuth,
                elevation=view.elevation,
                notes=view.notes,
                opacity_by_instance=view.opacity_by_instance,
                opacity_by_component=view.opacity_by_component,
            ))
        else:
            resolved.append(ReviewView(name=name, view=name, width=1400, height=900))
    return resolved


def run_assembly_sequence(
    spec_path: str | Path,
    output_dir: str | Path | None = None,
    view_names: Optional[List[str]] = None,
    dry_run: bool = False,
    render_views: bool = True,
    rotate_final: bool = False,
    bom_csv_path: str | Path | None = None,
    write_bom: bool = True,
    stop_on_validation_fail: bool = True,
    renderer: Optional[Callable[..., str]] = None,
    gif_renderer: Optional[Callable[..., int]] = None,
) -> Report:
    start = time.time()
    spec_file = Path(spec_path)
    spec, resolve_findings = _load_resolved_spec(spec_file)
    out_dir = _sequence_output_dir(spec, output_dir)
    steps_dir = out_dir / "steps"
    views_dir = out_dir / "views"
    final_dir = out_dir / "final"
    view_names = view_names or ["front", "side", "top", "hero", "iso"]
    review_views = _review_views_for_names(spec, view_names)
    requested_checks = _requested_validation_checks(spec)
    validate_interference = "interference" in requested_checks
    validate_vslot_stackup = "vslot_stackup" in requested_checks
    validate_frame_adjacency = "frame_adjacency" in requested_checks
    validate_hole_alignment = "hole_alignment" in requested_checks
    validate_wheel_alignment = "wheel_alignment" in requested_checks
    validate_open_channel = "open_channel_orientation" in requested_checks
    validate_bbox_alignment = "bbox_alignment" in requested_checks

    plan = plan_assembly_build(spec_file, dry_run=dry_run)
    shape_cache = GeometryShapeCache() if not dry_run else None
    findings: List[Finding] = []
    findings.extend(resolve_findings)
    findings.extend(_protected_output_findings(spec, spec_file.resolve().parent))
    findings.extend(_generation_policy_findings(plan))
    missing = [instance for instance in plan.instances if not instance.exists]
    for instance in missing:
        findings.append(Finding(
            id="assemble.source_missing",
            category="assemble",
            severity=Severity.FAIL,
            message=f"{instance.id}: source STEP not found",
            evidence={
                "instance": instance.id,
                "source_ref": instance.source_ref,
                "resolved_path": instance.resolved_path,
            },
        ))

    if not spec.assembly_sequence:
        findings.append(Finding(
            id="assemble.sequence_not_provided",
            category="assemble",
            severity=Severity.FAIL,
            message="assembly_sequence is required to render assembly process steps",
        ))

    cumulative: List[str] = []
    step_outputs: List[AssemblySequenceStepOutput] = []
    blocking = any(f.severity == Severity.FAIL for f in findings)
    sequence_interference_checked = (
        validate_interference and not dry_run and not blocking
    )
    sequence_vslot_stackup_checked = (
        validate_vslot_stackup and not dry_run and not blocking
    )
    sequence_frame_adjacency_checked = (
        validate_frame_adjacency and not dry_run and not blocking
    )
    sequence_hole_alignment_checked = (
        validate_hole_alignment and not dry_run and not blocking
    )
    sequence_wheel_alignment_checked = (
        validate_wheel_alignment and not dry_run and not blocking
    )
    sequence_open_channel_checked = (
        validate_open_channel and not dry_run and not blocking
    )
    sequence_bbox_alignment_checked = (
        validate_bbox_alignment and not dry_run and not blocking
    )
    sequence_blocked_at: Optional[str] = None
    for index, step in enumerate(spec.assembly_sequence, start=1):
        if sequence_blocked_at:
            break
        cumulative = _ordered_unique([*cumulative, *step.instance_ids])
        safe_id = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in step.id)
        step_prefix = f"{index:02d}_{safe_id}"
        step_path = steps_dir / f"{step_prefix}.step"
        rendered: List[ReviewViewOutput] = []
        validation_status = "not_run"
        repair_suggestions: List[str] = []
        step_validation = {}
        if validate_interference:
            step_validation["interference"] = {
                "checked": False, "reason": "dry_run" if dry_run else "build_failed",
            }

        if not dry_run and not blocking:
            written_step = _export_step(
                spec,
                spec_file,
                plan,
                output_path=step_path,
                instance_ids=cumulative,
                source_geometry=shape_cache.source_geometry if shape_cache is not None else None,
            )
        else:
            written_step = None

        step_failed = False
        validation_ran = False
        if sequence_interference_checked:
            validation_ran = True
            step_findings, _step_meta = _run_spec_interference(
                spec,
                spec_file,
                plan,
                instance_ids=cumulative,
                preferred_movable_ids=step.instance_ids,
                shape_cache=shape_cache,
            )
            step_validation["interference"] = _step_meta
            tagged_findings = [
                _with_sequence_step(finding, step.id)
                for finding in step_findings
            ]
            findings.extend(tagged_findings)
            step_failed = any(
                finding.severity == Severity.FAIL
                for finding in tagged_findings
            )
            validation_status = "fail" if step_failed else "pass"
            repair_suggestions = [
                finding.suggested_fix
                for finding in tagged_findings
                if finding.severity == Severity.FAIL and finding.suggested_fix
            ]
        if sequence_vslot_stackup_checked:
            validation_ran = True
            step_findings, _step_meta = _run_vslot_stackup(
                spec,
                spec_file,
                plan,
                instance_ids=cumulative,
                shape_cache=shape_cache,
            )
            tagged_findings = [
                _with_sequence_step(finding, step.id)
                for finding in step_findings
            ]
            findings.extend(tagged_findings)
            step_failed = step_failed or any(
                finding.severity == Severity.FAIL
                for finding in tagged_findings
            )
            repair_suggestions.extend(
                finding.suggested_fix
                for finding in tagged_findings
                if finding.severity == Severity.FAIL and finding.suggested_fix
            )
            validation_status = "fail" if step_failed else "pass"
        if sequence_frame_adjacency_checked:
            validation_ran = True
            step_findings, _step_meta = _run_frame_adjacency(
                spec,
                spec_file,
                plan,
                instance_ids=cumulative,
                shape_cache=shape_cache,
            )
            tagged_findings = [
                _with_sequence_step(finding, step.id)
                for finding in step_findings
            ]
            findings.extend(tagged_findings)
            step_failed = step_failed or any(
                finding.severity == Severity.FAIL
                for finding in tagged_findings
            )
            repair_suggestions.extend(
                finding.suggested_fix
                for finding in tagged_findings
                if finding.severity == Severity.FAIL and finding.suggested_fix
            )
            validation_status = "fail" if step_failed else "pass"
        if sequence_hole_alignment_checked:
            validation_ran = True
            step_findings, _step_meta = _run_hole_alignment(
                spec,
                spec_file,
                plan,
                instance_ids=cumulative,
                shape_cache=shape_cache,
            )
            tagged_findings = [
                _with_sequence_step(finding, step.id)
                for finding in step_findings
            ]
            findings.extend(tagged_findings)
            step_failed = step_failed or any(
                finding.severity == Severity.FAIL
                for finding in tagged_findings
            )
            repair_suggestions.extend(
                finding.suggested_fix
                for finding in tagged_findings
                if finding.severity == Severity.FAIL and finding.suggested_fix
            )
            validation_status = "fail" if step_failed else "pass"
        if sequence_wheel_alignment_checked:
            validation_ran = True
            step_findings, _step_meta = _run_wheel_alignment(
                spec,
                spec_file,
                plan,
                instance_ids=cumulative,
                shape_cache=shape_cache,
            )
            tagged_findings = [
                _with_sequence_step(finding, step.id)
                for finding in step_findings
            ]
            findings.extend(tagged_findings)
            step_failed = step_failed or any(
                finding.severity == Severity.FAIL
                for finding in tagged_findings
            )
            repair_suggestions.extend(
                finding.suggested_fix
                for finding in tagged_findings
                if finding.severity == Severity.FAIL and finding.suggested_fix
            )
            validation_status = "fail" if step_failed else "pass"
        if sequence_open_channel_checked:
            validation_ran = True
            step_findings, _step_meta = _run_open_channel_orientation(
                spec,
                spec_file,
                plan,
                instance_ids=cumulative,
            )
            tagged_findings = [
                _with_sequence_step(finding, step.id)
                for finding in step_findings
            ]
            findings.extend(tagged_findings)
            step_failed = step_failed or any(
                finding.severity == Severity.FAIL
                for finding in tagged_findings
            )
            repair_suggestions.extend(
                finding.suggested_fix
                for finding in tagged_findings
                if finding.severity == Severity.FAIL and finding.suggested_fix
            )
            validation_status = "fail" if step_failed else "pass"
        if sequence_bbox_alignment_checked:
            validation_ran = True
            step_findings, _step_meta = _run_bbox_alignment(
                spec,
                spec_file,
                plan,
                instance_ids=cumulative,
                shape_cache=shape_cache,
            )
            tagged_findings = [
                _with_sequence_step(finding, step.id)
                for finding in step_findings
            ]
            findings.extend(tagged_findings)
            step_failed = step_failed or any(
                finding.severity == Severity.FAIL
                for finding in tagged_findings
            )
            repair_suggestions.extend(
                finding.suggested_fix
                for finding in tagged_findings
                if finding.severity == Severity.FAIL and finding.suggested_fix
            )
            validation_status = "fail" if step_failed else "pass"
        elif validation_ran:
            validation_status = "fail" if step_failed else "pass"

        if (sequence_interference_checked and not step_failed
                and not step_validation["interference"].get("checked")
                and not any((sequence_vslot_stackup_checked, sequence_frame_adjacency_checked,
                             sequence_hole_alignment_checked, sequence_wheel_alignment_checked,
                             sequence_open_channel_checked, sequence_bbox_alignment_checked))):
            validation_status = "not_checked"

        if render_views and written_step is not None:
            for view, output, view_state, error in _render_declared_views(
                spec, spec_file, written_step, review_views,
                lambda view: views_dir / f"{step_prefix}_{view.name}.png",
                renderer=renderer, shape_cache=shape_cache,
                instance_ids=cumulative,
            ):
                try:
                    if error is not None:
                        raise error
                    rendered.append(ReviewViewOutput(
                        name=view.name,
                        view=view.view,
                        output_path=_display_path(output),
                        width=view.width,
                        height=view.height,
                        rendered=output.exists(),
                        view_state=view_state,
                    ))
                    if not output.exists():
                        findings.append(Finding(
                            id="assemble.sequence_view_missing_output",
                            category="assemble",
                            severity=Severity.FAIL,
                            message=f"{step.id}/{view.name}: renderer completed but no PNG was written",
                            evidence={"output_path": _display_path(output)},
                        ))
                except Exception as exc:
                    findings.append(Finding(
                        id="assemble.sequence_view_render_failed",
                        category="assemble",
                        severity=Severity.FAIL,
                        message=f"{step.id}/{view.name}: render failed: {exc}",
                        evidence={"step": step.id, "view": view.view},
                    ))
                    rendered.append(ReviewViewOutput(
                        name=view.name,
                        view=view.view,
                        output_path=_display_path(output),
                        width=view.width,
                        height=view.height,
                        rendered=False,
                        message=str(exc),
                        view_state=view_state,
                    ))
        elif render_views:
            findings.append(Finding(
                id="assemble.sequence_view_render_skipped",
                category="assemble",
                severity=Severity.WARN,
                message=f"{step.id}: review views skipped because STEP export did not run",
                evidence={"step": step.id, "dry_run": dry_run, "blocking": blocking},
            ))

        step_outputs.append(AssemblySequenceStepOutput(
            id=step.id,
            title=step.title,
            step_index=index,
            instance_ids=list(step.instance_ids),
            cumulative_instance_ids=list(cumulative),
            output_step=_display_path(written_step) if written_step else None,
            review_views=rendered,
            validation_status=validation_status,
            repair_suggestions=repair_suggestions,
            notes=step.notes,
            validation=step_validation,
        ))

        if step_failed and stop_on_validation_fail:
            sequence_blocked_at = step.id
            findings.append(Finding(
                id="assemble.sequence_blocked",
                category="assemble",
                severity=Severity.FAIL,
                message=(
                    f"assembly sequence stopped at {step.id} because declared "
                    "validation failed"
                ),
                suggested_fix=(
                    "Review the step's validation findings, edit the assembly "
                    "spec transforms or connector metadata, rerun this step, "
                    "then continue only after the gate passes."
                ),
                evidence={
                    "step": step.id,
                    "stop_on_validation_fail": stop_on_validation_fail,
                    "remaining_steps": [
                        remaining.id
                        for remaining in spec.assembly_sequence[index:]
                    ],
                },
            ))

    bom_output = None
    if write_bom:
        bom_value = bom_csv_path or spec.bom.output_path or spec.outputs.bom
        bom_output = Path(bom_value) if bom_value else out_dir / "assembly_bom.csv"
        if not bom_output.is_absolute():
            bom_output = _resolve_output_path(str(bom_output))
        write_assembly_bom_csv(plan, bom_output, instance_ids=cumulative or None)

    final_step_output = None
    final_export_ready = (
        not dry_run
        and not blocking
        and not sequence_blocked_at
        and bool(cumulative)
    )
    if final_export_ready:
        final_dir.mkdir(parents=True, exist_ok=True)
        final_step = final_dir / "final_sequence_assembly.step"
        final_step_output = _export_step(
            spec,
            spec_file,
            plan,
            output_path=final_step,
            instance_ids=cumulative,
            source_geometry=shape_cache.source_geometry if shape_cache is not None else None,
        )

    rotation_output = None
    if rotate_final:
        if not final_step_output:
            findings.append(Finding(
                id="assemble.sequence_rotation_skipped",
                category="assemble",
                severity=Severity.WARN,
                message="final rotation GIF skipped because final STEP export did not run",
                evidence={
                    "dry_run": dry_run,
                    "blocking": blocking,
                    "sequence_blocked_at": sequence_blocked_at,
                },
            ))
        else:
            rotation_output = final_dir / "final_rotate.gif"
            try:
                if gif_renderer is None:
                    from .render import render_radial_explode_gif as gif_renderer
                gif_renderer(
                    str(final_step_output),
                    str(rotation_output),
                    expansion=0.0,
                    explode_frames=1,
                    hold_frames=1,
                    rotate_frames=48,
                    fps=12,
                    width=960,
                    height=720,
                    view="hero",
                    gif_width=960,
                    gif_height=540,
                )
            except Exception as exc:
                findings.append(Finding(
                    id="assemble.sequence_rotation_failed",
                    category="assemble",
                    severity=Severity.FAIL,
                    message=f"final rotation GIF failed: {exc}",
                    evidence={"output_path": _display_path(rotation_output)},
                ))

    manifest = {
        "schema_version": "assembly_sequence_manifest.v0.1",
        "spec": str(spec_path),
        "project": spec.meta.project,
        "assembly_id": spec.meta.assembly_id,
        "active_variant": spec.active_variant,
        "output_dir": _display_path(out_dir),
        "steps": [
            {
                **asdict(step),
                "review_views": [asdict(view) for view in step.review_views],
            }
            for step in step_outputs
        ],
        "final_step": _display_path(final_step_output) if final_step_output else None,
        "bom_csv": _display_path(bom_output) if bom_output else None,
        "rotation_gif": _display_path(rotation_output) if rotation_output else None,
        "sequence_blocked_at": sequence_blocked_at,
        "stop_on_validation_fail": stop_on_validation_fail,
        "geometry_cache": shape_cache.to_dict() if shape_cache is not None else None,
    }
    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = out_dir / "assembly_sequence_manifest.json"
        with manifest_path.open("w", encoding="utf-8", newline="\n") as f:
            json.dump(manifest, f, indent=2)
            f.write("\n")
    else:
        manifest_path = None

    interference_steps = [step.validation.get("interference", {}) for step in step_outputs]
    sequence_exact_complete = (sequence_interference_checked and bool(interference_steps)
                               and all(item.get("coverage_complete") for item in interference_steps)
                               and any(item.get("exact_successful_pairs", 0) for item in interference_steps))
    confidence = ConfidenceBudget(
        checked=[
            "assembly sequence declaration",
            "instance source path resolution",
            "authored STEP placement policy",
            *(
                ["sequence instance-level interference"]
                if sequence_exact_complete else []
            ),
            *(
                ["sequence V-slot handoff stackup"]
                if sequence_vslot_stackup_checked else []
            ),
            *(
                ["sequence static frame adjacency"]
                if sequence_frame_adjacency_checked else []
            ),
            *(
                ["sequence authored hole alignment"]
                if sequence_hole_alignment_checked else []
            ),
            *(
                ["sequence wheel-to-plate alignment"]
                if sequence_wheel_alignment_checked else []
            ),
            *(
                ["sequence C-Beam open-channel orientation"]
                if sequence_open_channel_checked else []
            ),
            *(
                ["sequence bbox alignment"]
                if sequence_bbox_alignment_checked else []
            ),
            "BOM CSV generation" if write_bom else "BOM CSV skipped by request",
            *([] if not final_step_output else ["final sequence STEP export"]),
            *(
                ["explicit spacer placement declarations"]
                if _has_explicit_spacers(spec) else []
            ),
        ],
        not_checked=[
            *([] if not dry_run else ["sequence STEP export"]),
            *([] if final_step_output else ["final sequence STEP export"]),
            *([] if render_views else ["sequence review rendering"]),
            *([] if rotate_final else ["final rotation GIF"]),
            *(
                [] if sequence_exact_complete
                else ["sequence instance-level interference"]
                if validate_interference else []
            ),
            *(
                [] if sequence_vslot_stackup_checked
                else ["sequence V-slot handoff stackup"]
                if validate_vslot_stackup else []
            ),
            *(
                [] if sequence_frame_adjacency_checked
                else ["sequence static frame adjacency"]
                if validate_frame_adjacency else []
            ),
            *(
                [] if sequence_hole_alignment_checked
                else ["sequence authored hole alignment"]
                if validate_hole_alignment else []
            ),
            *(
                [] if sequence_wheel_alignment_checked
                else ["sequence wheel-to-plate alignment"]
                if validate_wheel_alignment else []
            ),
            *(
                [] if sequence_open_channel_checked
                else ["sequence C-Beam open-channel orientation"]
                if validate_open_channel else []
            ),
            *(
                [] if sequence_bbox_alignment_checked
                else ["sequence bbox alignment"]
                if validate_bbox_alignment else []
            ),
            *(
                [] if _has_explicit_spacers(spec)
                else ["spacer requirement inference"]
            ),
            "website BOM parity",
        ],
        assumptions=list(spec.assumptions),
    )
    for item in spec.not_built_yet:
        findings.append(Finding(
            id="assemble.not_built_yet",
            category="assemble",
            severity=Severity.WARN,
            message=f"{item.item}: {item.reason}",
            evidence={
                "item": item.item,
                "required_for_release": item.required_for_release,
            },
        ))

    if any(item.get("screened_pairs", 0) for item in interference_steps):
        confidence.checked.append("sequence interference bbox screening")
        confidence.not_checked.append("exact interference for bbox-screened sequence pairs")
    if any(item.get("policy_skipped_pairs", 0) for item in interference_steps):
        confidence.not_checked.append("sequence interference pairs excluded by configuration")

    report = Report(
        findings=findings,
        confidence_budget=confidence,
        duration_ms=(time.time() - start) * 1000,
        meta={
            "spec": str(spec_path),
            "project": spec.meta.project,
            "assembly_id": spec.meta.assembly_id,
            "active_variant": spec.active_variant,
            "dry_run": dry_run,
            "output_dir": _display_path(out_dir),
            "manifest": _display_path(manifest_path) if manifest_path else None,
            "steps": manifest["steps"],
            "final_step": manifest["final_step"],
            "bom_csv": manifest["bom_csv"],
            "rotation_gif": manifest["rotation_gif"],
            "sequence_blocked_at": sequence_blocked_at,
            "stop_on_validation_fail": stop_on_validation_fail,
            "geometry_cache": manifest["geometry_cache"],
        },
    )
    report.overall = report.compute_overall()
    return report


def _validate_expected_inventory(spec: AssemblySpec) -> tuple[List[Finding], dict]:
    expected_raw = spec.validation.get("expected_inventory")
    counts = Counter(instance.role for instance in spec.instances)
    inventory = dict(sorted(counts.items()))
    findings: List[Finding] = []
    if not expected_raw:
        findings.append(Finding(
            id="assemble.expected_inventory_not_provided",
            category="assemble",
            severity=Severity.WARN,
            message="spec.validation.expected_inventory was not provided",
        ))
        return findings, inventory

    if not isinstance(expected_raw, dict):
        findings.append(Finding(
            id="assemble.expected_inventory_invalid",
            category="assemble",
            severity=Severity.FAIL,
            message="spec.validation.expected_inventory must be a mapping of role to count",
            evidence={"expected_inventory_type": type(expected_raw).__name__},
        ))
        return findings, inventory

    expected: Dict[str, int] = {}
    for role, value in expected_raw.items():
        if not isinstance(value, int) or value < 0:
            findings.append(Finding(
                id="assemble.expected_inventory_invalid",
                category="assemble",
                severity=Severity.FAIL,
                message=f"expected count for role {role!r} must be a non-negative integer",
                evidence={"role": role, "value": value},
            ))
            continue
        expected[str(role)] = value

    for role in sorted(set(expected) | set(inventory)):
        got = inventory.get(role, 0)
        want = expected.get(role, 0)
        if got != want:
            findings.append(Finding(
                id="assemble.expected_inventory_mismatch",
                category="assemble",
                severity=Severity.FAIL,
                message=f"{role}: spec has {got}, expected {want}",
                evidence={"role": role, "got": got, "expected": want},
            ))
    return findings, inventory


def _view_output_path(views_dir: Path, view: ReviewView) -> Path:
    safe_name = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in view.name)
    return views_dir / f"{safe_name or view.view}.png"


def _view_opacities(spec, view, instance_override, component_override, occurrence_ids):
    known = {instance.id for instance in spec.instances}
    components = {instance.component_id for instance in spec.instances if instance.component_id}
    instance_values = {**view.opacity_by_instance, **(instance_override or {})}
    component_values = {**view.opacity_by_component, **(component_override or {})}
    if set(instance_values) - known or set(component_values) - components:
        raise ValueError("unknown instance/component opacity selector")
    if any(not math.isfinite(value) or not 0 <= value <= 1
           for value in [*instance_values.values(), *component_values.values()]):
        raise ValueError("opacity must be finite and between zero and one")
    resolved = {instance.id: component_values[instance.component_id]
                for instance in spec.instances if instance.component_id in component_values}
    resolved.update(instance_values)
    return {instance_id: value for instance_id, value in resolved.items() if instance_id in occurrence_ids}


def _render_declared_views(spec, spec_file, step, views, output_for, *, renderer=None, shape_cache=None,
                           opacity_by_instance=None, opacity_by_component=None, instance_ids=None):
    """Prepare one scene even when opacity/camera state differs among views."""
    selective = bool(opacity_by_instance or opacity_by_component or any(
        view.opacity_by_instance or view.opacity_by_component for view in views
    ))
    scene = None
    try:
        for view in views:
            output = output_for(view)
            state = {}
            try:
                output.parent.mkdir(parents=True, exist_ok=True)
                if renderer is not None:
                    if selective:
                        raise ValueError("custom renderer has no verified occurrence opacity contract")
                    renderer(str(step), str(output), width=view.width, height=view.height,
                             view=view.view, azimuth=view.azimuth, elevation=view.elevation)
                else:
                    from .render import prepare_step_scene
                    if scene is None:
                        named = None
                        if selective:
                            records = _verified_occurrence_records(spec, spec_file, step, shape_cache=shape_cache,
                                                                   instance_ids=instance_ids)
                            named = [(record.id, record.shape) for record in records]
                        scene = prepare_step_scene(str(step), instance_shapes=named)
                    opacities = _view_opacities(spec, view, opacity_by_instance, opacity_by_component,
                                               set(scene.view_state["occurrence_ids"])) if selective else {}
                    scene.render_to_png(str(output), width=view.width, height=view.height, view=view.view,
                                        azimuth=view.azimuth, elevation=view.elevation, opacity_by_instance=opacities)
                    state = deepcopy(scene.view_state)
                    state["geometry_source"] = "hash-bound authored occurrences" if selective else "declared STEP artifact"
                    state["opacity_by_component"] = {**view.opacity_by_component, **(opacity_by_component or {})}
                    state["requested_opacity_by_instance"] = {**view.opacity_by_instance, **(opacity_by_instance or {})}
                yield view, output, state, None
            except Exception as exc:
                if scene is not None:
                    state = deepcopy(scene.view_state)
                yield view, output, state, exc
    finally:
        if scene is not None:
            scene.close()


def render_review_views(
    spec_path: str | Path,
    step_path: str | Path | None = None,
    views_dir: str | Path | None = None,
    renderer: Optional[Callable[..., str]] = None,
    opacity_by_instance: Dict[str, float] | None = None,
    opacity_by_component: Dict[str, float] | None = None,
    _shape_cache: GeometryShapeCache | None = None,
) -> Report:
    start = time.time()
    spec_file = Path(spec_path)
    spec = _resolved_spec(spec_file)
    step = Path(step_path) if step_path is not None else _resolve_output_path(spec.outputs.step)
    if not step.is_absolute():
        step = _resolve_output_path(str(step))
    out_dir = Path(views_dir) if views_dir is not None else _resolve_output_path(spec.outputs.views_dir)
    if not out_dir.is_absolute():
        out_dir = _resolve_output_path(str(out_dir))

    findings: List[Finding] = []
    outputs: List[ReviewViewOutput] = []
    if not spec.review_views:
        findings.append(Finding(
            id="assemble.review_views_not_provided",
            category="assemble",
            severity=Severity.WARN,
            message="no review_views were declared in the assembly spec",
        ))

    if not step.exists():
        findings.append(Finding(
            id="assemble.step_missing_for_render",
            category="assemble",
            severity=Severity.FAIL,
            message=f"cannot render review views because STEP does not exist: {step}",
            evidence={"step": _display_path(step)},
        ))
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
        for view, output, view_state, error in _render_declared_views(
            spec, spec_file, step, spec.review_views, lambda view: _view_output_path(out_dir, view),
            renderer=renderer, shape_cache=_shape_cache, opacity_by_instance=opacity_by_instance,
            opacity_by_component=opacity_by_component,
        ):
            try:
                if error is not None:
                    raise error
                rendered = output.exists()
                if not rendered:
                    findings.append(Finding(
                        id="assemble.review_view_missing_output",
                        category="assemble",
                        severity=Severity.FAIL,
                        message=f"{view.name}: renderer completed but no PNG was written",
                        evidence={"output_path": _display_path(output)},
                    ))
                outputs.append(ReviewViewOutput(
                    name=view.name,
                    view=view.view,
                    output_path=_display_path(output),
                    width=view.width,
                    height=view.height,
                    rendered=rendered,
                    view_state=view_state,
                ))
            except Exception as exc:
                findings.append(Finding(
                    id="assemble.review_view_render_failed",
                    category="assemble",
                    severity=Severity.FAIL,
                    message=f"{view.name}: review view render failed: {exc}",
                    evidence={
                        "view": view.view,
                        "output_path": _display_path(output),
                    },
                ))
                outputs.append(ReviewViewOutput(
                    name=view.name,
                    view=view.view,
                    output_path=_display_path(output),
                    width=view.width,
                    height=view.height,
                    rendered=False,
                    message=str(exc),
                    view_state=view_state,
                ))

    report = Report(
        findings=findings,
        confidence_budget=ConfidenceBudget(
            checked=["review view declarations", "STEP path presence"],
            not_checked=[] if step.exists() else ["rendered view alignment"],
            assumptions=list(spec.assumptions),
        ),
        duration_ms=(time.time() - start) * 1000,
        meta={
            "spec": str(spec_path),
            "step": _display_path(step),
            "views_dir": _display_path(out_dir),
            "review_views": [asdict(output) for output in outputs],
        },
    )
    report.overall = report.compute_overall()
    return report


def validate_assembly_spec(
    spec_path: str | Path,
    release: bool = False,
) -> Report:
    """Validate an assembly spec without compiling any geometry.

    Checks the schema (via ``load_assembly_spec``) plus the presence of every
    path the spec points at: reference assets, component manifests, connector
    metadata, and component roots. Declared ``not_built_yet`` items surface as
    warnings, or as failures when ``release`` is set and the item is marked
    ``required_for_release``.

    Shared by ``cadclaw assemble validate-spec`` and the MCP server so both
    report identically.
    """
    spec = load_assembly_spec(spec_path)
    findings: List[Finding] = []

    for ref in spec.reference_assets:
        if not Path(ref.path).exists():
            findings.append(Finding(
                id="assemble.reference_missing",
                category="assemble",
                severity=Severity.WARN,
                message=f"reference asset not found: {ref.path}",
                evidence={"path": ref.path, "role": ref.role},
            ))

    for manifest in spec.manifests:
        if not Path(manifest).exists():
            findings.append(Finding(
                id="assemble.manifest_missing",
                category="assemble",
                severity=Severity.WARN,
                message=f"component manifest not found: {manifest}",
                evidence={"path": manifest},
            ))

    if spec.connector_metadata and not Path(spec.connector_metadata).exists():
        findings.append(Finding(
            id="assemble.connector_metadata_missing",
            category="assemble",
            severity=Severity.WARN,
            message=f"connector metadata not found: {spec.connector_metadata}",
            evidence={"path": spec.connector_metadata},
        ))

    for root in spec.component_roots:
        if not Path(root).exists():
            findings.append(Finding(
                id="assemble.component_root_missing",
                category="assemble",
                severity=Severity.WARN,
                message=f"component root not found: {root}",
                evidence={"path": root},
            ))

    missing_release_items = []
    for item in spec.not_built_yet:
        severity = Severity.FAIL if release and item.required_for_release else Severity.WARN
        if item.required_for_release:
            missing_release_items.append(item.item)
        findings.append(Finding(
            id="assemble.not_built_yet",
            category="assemble",
            severity=severity,
            message=f"{item.item}: {item.reason}",
            evidence={
                "item": item.item,
                "required_for_release": item.required_for_release,
            },
        ))

    for constraint in spec.constraints:
        if constraint.severity == "info":
            severity = Severity.PASS
        elif constraint.severity == "warn":
            severity = Severity.WARN
        else:
            # A constraint is not a failure merely by existing; it is a rule the
            # future compiler must enforce. Surface it as checked context here.
            continue
        findings.append(Finding(
            id="assemble.constraint_declared",
            category="assemble",
            severity=severity,
            message=constraint.rule,
            evidence={
                "constraint_id": constraint.id,
                "applies_to_variants": constraint.applies_to_variants,
            },
        ))

    confidence = ConfidenceBudget(
        checked=[
            "assembly spec schema",
            "protected output path validation",
            "reference asset path presence",
            "component manifest path presence",
            "connector metadata path presence",
            "component root path presence",
            "variant declaration",
        ],
        not_checked=[
            "CadQuery geometry compilation",
            "connector metadata completeness",
            "interference",
            "BOM-vs-CAD parity",
            "rendered view alignment",
        ],
        assumptions=list(spec.assumptions),
    )
    report = Report(
        findings=findings,
        confidence_budget=confidence,
        meta={
            "spec": str(spec_path),
            "project": spec.meta.project,
            "assembly_id": spec.meta.assembly_id,
            "active_variant": spec.active_variant,
            "variants": [
                {"id": v.id, "envelope_mm": v.envelope_mm}
                for v in spec.variants
            ],
            "instances": len(spec.instances),
            "not_built_yet": len(spec.not_built_yet),
            "missing_release_items": missing_release_items,
            "outputs": spec.outputs.model_dump(exclude_none=True),
            "connector_metadata": spec.connector_metadata,
            "bom": spec.bom.model_dump(exclude_none=True),
        },
    )
    report.overall = report.compute_overall()
    return report


def run_assembly_build(
    spec_path: str | Path,
    connector_metadata_path: str | Path | None = None,
    dry_run: bool = True,
    write_inventory: bool = False,
    _source_geometry: SourceGeometryContext | None = None,
) -> Report:
    start = time.time()
    spec_file = Path(spec_path)
    spec, resolve_findings = _load_resolved_spec(spec_file)
    metadata_value = connector_metadata_path or spec.connector_metadata
    plan = plan_assembly_build(
        spec_file,
        connector_metadata_path=metadata_value,
        dry_run=dry_run,
    )

    findings: List[Finding] = []
    findings.extend(resolve_findings)
    findings.extend(_protected_output_findings(spec, spec_file.resolve().parent))
    findings.extend(_generation_policy_findings(plan))
    missing = [instance for instance in plan.instances if not instance.exists]
    for instance in missing:
        findings.append(Finding(
            id="assemble.source_missing",
            category="assemble",
            severity=Severity.FAIL,
            message=f"{instance.id}: source STEP not found",
            evidence={
                "instance": instance.id,
                "source_ref": instance.source_ref,
                "resolved_path": instance.resolved_path,
            },
        ))

    if metadata_value:
        missing_meta = [
            instance for instance in plan.instances
            if instance.connector_metadata == "missing"
        ]
        for instance in missing_meta:
            findings.append(Finding(
                id="assemble.connector_metadata_missing",
                category="assemble",
                severity=Severity.WARN,
                message=f"{instance.id}: no connector frames for source",
                evidence={
                    "instance": instance.id,
                    "source_ref": instance.source_ref,
                },
            ))
    else:
        findings.append(Finding(
            id="assemble.connector_metadata_not_provided",
            category="assemble",
            severity=Severity.WARN,
            message="connector metadata was not provided for this build round",
        ))

    for item in spec.not_built_yet:
        findings.append(Finding(
            id="assemble.not_built_yet",
            category="assemble",
            severity=Severity.WARN,
            message=f"{item.item}: {item.reason}",
            evidence={
                "item": item.item,
                "required_for_release": item.required_for_release,
            },
        ))

    blocking = [
        finding for finding in findings
        if finding.severity == Severity.FAIL
    ]
    if not dry_run and not missing and not blocking:
        source_geometry = _source_geometry or SourceGeometryContext()
        _export_step(spec, spec_file, plan, source_geometry=source_geometry)

    if write_inventory and spec.outputs.design_inventory:
        write_design_inventory(plan, spec.outputs.design_inventory)

    confidence = ConfidenceBudget(
        checked=[
            "assembly spec schema",
            "instance source path resolution",
            "protected output path validation",
            "authored STEP placement policy",
            "connector metadata presence"
            if metadata_value else "connector metadata omission",
            *(
                ["explicit spacer placement declarations"]
                if _has_explicit_spacers(spec) else []
            ),
        ],
        not_checked=[
            "interference",
            "BOM-vs-CAD parity",
            "rendered view alignment",
            *(
                [] if _has_explicit_spacers(spec)
                else ["spacer requirement inference"]
            ),
            *(
                ["CadQuery STEP export"]
                if dry_run else []
            ),
        ],
        assumptions=list(spec.assumptions),
    )
    report = Report(
        findings=findings,
        confidence_budget=confidence,
        duration_ms=(time.time() - start) * 1000,
        meta={
            "spec": str(spec_path),
            "project": spec.meta.project,
            "assembly_id": spec.meta.assembly_id,
            "active_variant": spec.active_variant,
            "dry_run": dry_run,
            "output_step": spec.outputs.step,
            "instances": len(plan.instances),
            "missing_sources": len(missing),
            "connector_metadata": plan.connector_metadata_path,
            "resolved_instances": [asdict(instance) for instance in plan.instances],
        },
    )
    report.overall = report.compute_overall()
    return report



def _solid_pair_not_run(config, reason: str) -> dict:
    pairs = config.get("pairs", []) if isinstance(config, dict) else []
    requested = len(pairs) if isinstance(pairs, list) else 0
    return {
        "schema": "cadclaw.selected_solid_pair_queries.v1",
        "checked": False, "execution_complete": False, "coverage_complete": False, "error_code": reason,
        "counts": {"requested": requested, "returned": 0, "qualified": 0,
                   "unresolved": 0, "failed": 0, "timed_out": 0,
                   "cancelled": 0, "not_attempted": requested},
        "pair_results": [], "pair_results_omitted": requested,
        "settings": {}, "limits": {},
    }


def _capture_solid_pair_context(spec_file: Path, spec: AssemblySpec, connector_override) -> dict:
    paths = {spec_file.resolve()}
    paths.update(_resolve_config_path(value, spec_file.resolve().parent).resolve()
                 for value in spec.manifests)
    # Relative placement can use the spec connector even when build metadata has an override.
    for value in (spec.connector_metadata, connector_override):
        if value:
            paths.add(_resolve_config_path(str(value), spec_file.resolve().parent).resolve())
    snapshots = {str(path): SourceGeometryContext._digest(path) for path in sorted(paths)}
    # Bind the parsed settings to the same dependency snapshot used for the build.
    if _resolved_spec(spec_file).model_dump() != spec.model_dump():
        raise RuntimeError("assembly context changed before build")
    context = {"assembly_id": spec.meta.assembly_id, "active_variant": spec.active_variant,
               "spec_path": str(spec_file.resolve()),
               "spec_sha256": snapshots[str(spec_file.resolve())], "input_sha256": snapshots}
    _validate_solid_pair_context(context)
    return context


def _validate_solid_pair_context(context: dict) -> None:
    for value, digest in context["input_sha256"].items():
        if SourceGeometryContext._digest(Path(value)) != digest:
            raise RuntimeError("assembly context snapshot changed")


def _run_selected_solid_pair_validation(
    spec: AssemblySpec, build_report: Report, source_geometry: SourceGeometryContext | None,
    context: dict | None, context_error: str | None, dry_run: bool,
    cancel_requested: Callable[[], bool] | None,
) -> dict:
    config = spec.validation.get("solid_pair_queries", {})
    if dry_run:
        return _solid_pair_not_run(config, "dry_run")
    if build_report.overall == Severity.FAIL:
        return _solid_pair_not_run(config, "build_failed")
    if context_error or context is None:
        return _solid_pair_not_run(config, context_error or "caller_context_unavailable")
    try:
        _validate_solid_pair_context(context)
        if source_geometry is None:
            raise RuntimeError("source snapshot unavailable")
        source_geometry.validate()
        if (build_report.meta.get("assembly_id") != context["assembly_id"]
                or build_report.meta.get("active_variant") != context["active_variant"]):
            raise RuntimeError("build identity differs from frozen context")
        # These are the instances actually exported by run_assembly_build, not a new plan.
        instances = deepcopy(build_report.meta["resolved_instances"])
        for instance in instances:
            instance["resolved_path"] = str(Path(instance["resolved_path"]).resolve())
        plan = {"instances": instances}
    except Exception:
        return _solid_pair_not_run(config, "caller_context_changed")
    try:
        from .geometry_query_jobs import run_selected_solid_pairs
        meta = run_selected_solid_pairs(
            plan, config, source_snapshots=dict(source_geometry.snapshots),
            context=deepcopy(context), cancel_requested=cancel_requested,
        )
    except Exception:
        meta = _solid_pair_not_run(config, "supervisor_failed")
        # A failed supervisor cannot establish which requests reached native execution.
        meta["counts"].update(failed=meta["counts"]["requested"], not_attempted=0)
        meta["attempts_unknown"] = True
        return meta
    try:
        _validate_solid_pair_context(context)
        source_geometry.validate()
    except Exception:
        # Retain already consumed pair outcomes, but never accept drifting identities.
        meta.update(checked=False, coverage_complete=False, error_code="caller_context_changed",
                    result_identity_valid=False)
    return meta


def _solid_pair_query_findings(meta: dict) -> List[Finding]:
    findings = []
    counts = meta.get("counts", {})
    reason = meta.get("error_code")
    if not meta.get("checked"):
        incomplete = (reason not in (None, "dry_run", "build_failed")
                      or any(counts.get(key, 0) for key in ("failed", "timed_out", "cancelled", "not_attempted")))
        findings.append(Finding(
            id="solid_pair_queries.incomplete" if incomplete else "solid_pair_queries.unresolved",
            category="geometry", severity=Severity.WARN if reason in ("dry_run", "build_failed") or not incomplete else Severity.FAIL,
            message="Selected solid-pair diagnostics are incomplete or unresolved; no clearance pass is established",
            evidence={"reason": reason, "counts": counts},
        ))
    overlaps = [{"pair": row.get("pair"), "request_sha256": row.get("request_sha256"),
                 "intersection_volume_mm3": row["query"]["intersection_volume_mm3"]}
                for row in meta.get("pair_results", [])
                if isinstance(row.get("query"), dict) and row["query"].get("relation") == "intersecting"]
    if overlaps:
        findings.append(Finding(
            id="solid_pair_queries.intersecting", category="geometry", severity=Severity.WARN,
            message="Selected authored solid pairs intersect; review the measured diagnostic evidence",
            evidence={"pairs": overlaps},
        ))
    return findings


def run_assembly_check_round(
    spec_path: str | Path,
    connector_metadata_path: str | Path | None = None,
    dry_run: bool = False,
    write_inventory: bool = True,
    render_views: bool = True,
    write_report: bool = False,
    opacity_by_instance: Dict[str, float] | None = None,
    opacity_by_component: Dict[str, float] | None = None,
    solid_pair_cancel_requested: Callable[[], bool] | None = None,
) -> Report:
    start = time.time()
    spec_file = Path(spec_path)
    spec = _resolved_spec(spec_file)
    requested_checks = _requested_validation_checks(spec)
    pair_context, pair_context_error = None, None
    if "solid_pair_queries" in requested_checks and not dry_run:
        try:
            pair_context = _capture_solid_pair_context(spec_file, spec, connector_metadata_path)
        except Exception:
            pair_context_error = "caller_context_unavailable"
    source_geometry = SourceGeometryContext() if not dry_run else None
    build_report = run_assembly_build(
        spec_file,
        connector_metadata_path=connector_metadata_path,
        dry_run=dry_run,
        write_inventory=write_inventory,
        _source_geometry=source_geometry,
    )
    findings = list(build_report.findings)
    inventory_findings, role_inventory = _validate_expected_inventory(spec)
    findings.extend(inventory_findings)
    validation_meta: Dict[str, object] = {}
    if "solid_pair_queries" in requested_checks:
        pair_meta = _run_selected_solid_pair_validation(
            spec, build_report, source_geometry, pair_context, pair_context_error,
            dry_run, solid_pair_cancel_requested,
        )
        validation_meta["solid_pair_queries"] = pair_meta
        findings.extend(_solid_pair_query_findings(pair_meta))
    geometry_plan: Optional[AssemblyBuildPlan] = None
    shape_cache = GeometryShapeCache(source_geometry=source_geometry) if source_geometry is not None else None

    def _get_geometry_plan() -> AssemblyBuildPlan:
        nonlocal geometry_plan
        if geometry_plan is None:
            geometry_plan = plan_assembly_build(
                spec_file,
                connector_metadata_path=connector_metadata_path or spec.connector_metadata,
                dry_run=False,
            )
        return geometry_plan

    if "interference" in requested_checks:
        if dry_run:
            validation_meta["interference"] = {
                "checked": False,
                "reason": "dry_run",
            }
        elif build_report.overall == Severity.FAIL:
            validation_meta["interference"] = {
                "checked": False,
                "reason": "build_failed",
            }
        else:
            interference_findings, interference_meta = _run_spec_interference(
                spec,
                spec_file,
                _get_geometry_plan(),
                shape_cache=shape_cache,
            )
            findings.extend(interference_findings)
            validation_meta["interference"] = interference_meta

    if "vslot_stackup" in requested_checks:
        if dry_run:
            validation_meta["vslot_stackup"] = {
                "checked": False,
                "reason": "dry_run",
            }
        elif build_report.overall == Severity.FAIL:
            validation_meta["vslot_stackup"] = {
                "checked": False,
                "reason": "build_failed",
            }
        else:
            stackup_findings, stackup_meta = _run_vslot_stackup(
                spec,
                spec_file,
                _get_geometry_plan(),
                shape_cache=shape_cache,
            )
            findings.extend(stackup_findings)
            validation_meta["vslot_stackup"] = stackup_meta

    if "frame_adjacency" in requested_checks:
        if dry_run:
            validation_meta["frame_adjacency"] = {
                "checked": False,
                "reason": "dry_run",
            }
        elif build_report.overall == Severity.FAIL:
            validation_meta["frame_adjacency"] = {
                "checked": False,
                "reason": "build_failed",
            }
        else:
            frame_findings, frame_meta = _run_frame_adjacency(
                spec,
                spec_file,
                _get_geometry_plan(),
                shape_cache=shape_cache,
            )
            findings.extend(frame_findings)
            validation_meta["frame_adjacency"] = frame_meta

    if "hole_alignment" in requested_checks:
        if dry_run:
            validation_meta["hole_alignment"] = {
                "checked": False,
                "reason": "dry_run",
            }
        elif build_report.overall == Severity.FAIL:
            validation_meta["hole_alignment"] = {
                "checked": False,
                "reason": "build_failed",
            }
        else:
            hole_findings, hole_meta = _run_hole_alignment(
                spec,
                spec_file,
                _get_geometry_plan(),
                shape_cache=shape_cache,
            )
            findings.extend(hole_findings)
            validation_meta["hole_alignment"] = hole_meta

    if "wheel_alignment" in requested_checks:
        if dry_run:
            validation_meta["wheel_alignment"] = {
                "checked": False,
                "reason": "dry_run",
            }
        elif build_report.overall == Severity.FAIL:
            validation_meta["wheel_alignment"] = {
                "checked": False,
                "reason": "build_failed",
            }
        else:
            wheel_findings, wheel_meta = _run_wheel_alignment(
                spec,
                spec_file,
                _get_geometry_plan(),
                shape_cache=shape_cache,
            )
            findings.extend(wheel_findings)
            validation_meta["wheel_alignment"] = wheel_meta

    if "open_channel_orientation" in requested_checks:
        if dry_run:
            validation_meta["open_channel_orientation"] = {
                "checked": False,
                "reason": "dry_run",
            }
        elif build_report.overall == Severity.FAIL:
            validation_meta["open_channel_orientation"] = {
                "checked": False,
                "reason": "build_failed",
            }
        else:
            channel_findings, channel_meta = _run_open_channel_orientation(
                spec,
                spec_file,
                _get_geometry_plan(),
            )
            findings.extend(channel_findings)
            validation_meta["open_channel_orientation"] = channel_meta

    if "bbox_alignment" in requested_checks:
        if dry_run:
            validation_meta["bbox_alignment"] = {
                "checked": False,
                "reason": "dry_run",
            }
        elif build_report.overall == Severity.FAIL:
            validation_meta["bbox_alignment"] = {
                "checked": False,
                "reason": "build_failed",
            }
        else:
            bbox_findings, bbox_meta = _run_bbox_alignment(
                spec,
                spec_file,
                _get_geometry_plan(),
                shape_cache=shape_cache,
            )
            findings.extend(bbox_findings)
            validation_meta["bbox_alignment"] = bbox_meta

    render_report: Optional[Report] = None
    render_skipped_reason: Optional[str] = None
    if render_views:
        if dry_run:
            render_skipped_reason = "dry_run"
            findings.append(Finding(
                id="assemble.review_render_skipped",
                category="assemble",
                severity=Severity.WARN,
                message="review views were skipped because this check round is a dry run",
            ))
        elif build_report.overall == Severity.FAIL:
            render_skipped_reason = "build_failed"
            findings.append(Finding(
                id="assemble.review_render_skipped",
                category="assemble",
                severity=Severity.WARN,
                message="review views were skipped because assembly build failed",
            ))
        else:
            render_report = render_review_views(spec_file, opacity_by_instance=opacity_by_instance,
                                                opacity_by_component=opacity_by_component, _shape_cache=shape_cache)
            findings.extend(render_report.findings)

    confidence = ConfidenceBudget(
        checked=list(build_report.confidence_budget.checked),
        not_checked=list(build_report.confidence_budget.not_checked),
        assumptions=list(build_report.confidence_budget.assumptions),
    )
    for item in ["spec role inventory"]:
        if item not in confidence.checked:
            confidence.checked.append(item)
    if validation_meta.get("interference", {}).get("checked"):
        if "interference" in confidence.not_checked:
            confidence.not_checked.remove("interference")
        if "instance-level interference" not in confidence.checked:
            confidence.checked.append("instance-level interference")
    elif "interference" in requested_checks:
        reason = validation_meta.get("interference", {}).get("reason", "not_run")
        label = f"interference ({reason})"
        if label not in confidence.not_checked:
            confidence.not_checked.append(label)
    interference_meta = validation_meta.get("interference", {})
    if interference_meta.get("screened_pairs", 0):
        confidence.checked.append("instance-level interference bbox screening")
        confidence.not_checked.append("exact interference for bbox-screened pairs")
    if interference_meta.get("policy_skipped_pairs", 0):
        confidence.not_checked.append("interference pairs excluded by configuration")
    if validation_meta.get("vslot_stackup", {}).get("checked"):
        if "V-slot handoff stackup" not in confidence.checked:
            confidence.checked.append("V-slot handoff stackup")
    elif "vslot_stackup" in requested_checks:
        reason = validation_meta.get("vslot_stackup", {}).get("reason", "not_run")
        label = f"V-slot handoff stackup ({reason})"
        if label not in confidence.not_checked:
            confidence.not_checked.append(label)
    if validation_meta.get("frame_adjacency", {}).get("checked"):
        if "static frame adjacency" not in confidence.checked:
            confidence.checked.append("static frame adjacency")
    elif "frame_adjacency" in requested_checks:
        reason = validation_meta.get("frame_adjacency", {}).get(
            "reason", "not_run"
        )
        label = f"static frame adjacency ({reason})"
        if label not in confidence.not_checked:
            confidence.not_checked.append(label)
    if validation_meta.get("hole_alignment", {}).get("checked"):
        if "authored hole alignment" not in confidence.checked:
            confidence.checked.append("authored hole alignment")
    elif "hole_alignment" in requested_checks:
        reason = validation_meta.get("hole_alignment", {}).get("reason", "not_run")
        label = f"authored hole alignment ({reason})"
        if label not in confidence.not_checked:
            confidence.not_checked.append(label)
    if validation_meta.get("wheel_alignment", {}).get("checked"):
        if "wheel-to-plate alignment" not in confidence.checked:
            confidence.checked.append("wheel-to-plate alignment")
    elif "wheel_alignment" in requested_checks:
        reason = validation_meta.get("wheel_alignment", {}).get("reason", "not_run")
        label = f"wheel-to-plate alignment ({reason})"
        if label not in confidence.not_checked:
            confidence.not_checked.append(label)
    if validation_meta.get("open_channel_orientation", {}).get("checked"):
        if "C-Beam open-channel orientation" not in confidence.checked:
            confidence.checked.append("C-Beam open-channel orientation")
    elif "open_channel_orientation" in requested_checks:
        reason = validation_meta.get(
            "open_channel_orientation", {}
        ).get("reason", "not_run")
        label = f"C-Beam open-channel orientation ({reason})"
        if label not in confidence.not_checked:
            confidence.not_checked.append(label)
    if validation_meta.get("bbox_alignment", {}).get("checked"):
        if "bbox alignment" not in confidence.checked:
            confidence.checked.append("bbox alignment")
    elif "bbox_alignment" in requested_checks:
        reason = validation_meta.get("bbox_alignment", {}).get(
            "reason", "not_run"
        )
        label = f"bbox alignment ({reason})"
        if label not in confidence.not_checked:
            confidence.not_checked.append(label)
    if "solid_pair_queries" in requested_checks:
        pair_meta = validation_meta["solid_pair_queries"]
        if pair_meta.get("checked"):
            confidence.checked.append("selected solid-pair static geometry queries")
        else:
            confidence.not_checked.append("selected solid-pair queries (incomplete or unresolved)")
        confidence.not_checked.extend([
            "whole-assembly clearance from selected solid pairs",
            "motion and physical validation from selected solid pairs",
        ])
        confidence.assumptions.append("solid-pair query operands use the resolved shared assembly millimetre frame")
    for check_name in sorted(
        requested_checks - {
            "inventory",
            "interference",
            "solid_pair_queries",
            "vslot_stackup",
            "frame_adjacency",
            "hole_alignment",
            "wheel_alignment",
            "open_channel_orientation",
            "bbox_alignment",
        }
    ):
        label = f"{check_name} (not yet wired for assembly specs)"
        if label not in confidence.not_checked:
            confidence.not_checked.append(label)
    if render_report:
        confidence.merge(render_report.confidence_budget)
    elif render_views:
        label = f"review view rendering ({render_skipped_reason})"
        if label not in confidence.not_checked:
            confidence.not_checked.append(label)

    report = Report(
        findings=findings,
        confidence_budget=confidence,
        duration_ms=(time.time() - start) * 1000,
        meta={
            "spec": str(spec_path),
            "project": spec.meta.project,
            "assembly_id": spec.meta.assembly_id,
            "active_variant": spec.active_variant,
            "dry_run": dry_run,
            "build": build_report.meta,
            "role_inventory": role_inventory,
            "validation": validation_meta,
            "geometry_cache": shape_cache.to_dict() if shape_cache is not None else None,
            "render": render_report.meta if render_report else {
                "skipped": bool(render_views),
                "reason": render_skipped_reason,
            },
        },
    )
    report.overall = report.compute_overall()

    if write_report and spec.outputs.report:
        path = _resolve_output_path(spec.outputs.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as f:
            json.dump(report.to_dict(), f, indent=2)
            f.write("\n")
    return report


__all__ = [
    "AssemblyBuildPlan",
    "AssemblySequenceStepOutput",
    "DESIGN_INVENTORY_VERSION",
    "GeometryShapeCache",
    "ResolvedInstance",
    "inspect_component",
    "plan_assembly_build",
    "render_review_views",
    "resolve_relative_placements",
    "run_assembly_sequence",
    "resolve_source_path",
    "run_assembly_check_round",
    "run_assembly_build",
    "write_assembly_bom_csv",
    "write_design_inventory",
]
