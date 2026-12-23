"""QA adapter for the compiler receipt, OCP round trip and configured harness."""

import math
from pathlib import Path

from . import assembly_compiler as compiler
from .assembly_spec import AssemblySpec
from .compiler_adapter import _bijection, _solid_metrics, _placement, _source_id, _compatible
from .compiler_snapshot import capture_compiler_build
from .connector_metadata import ConnectorMetadata
from .qa_plan import Name, Pin, parse, read_pin, require, sha
from .rules import RuleSet
from pydantic import TypeAdapter

SPEC = Path("assembly.yaml")
STEP = Path("assembly.step")


def prepare(root, plan, out, write):
    """The worker cwd is a fresh directory. Never execute author-controlled paths."""
    raw = parse(read_pin(root, plan.spec), assembly=True)
    require(raw.get("schema_version") == "assembly_spec.v0.1", "assembly_version")
    spec = AssemblySpec.model_validate(raw)
    require(
        not (
            spec.manifests
            or spec.variants
            or spec.active_variant
            or spec.reference_assets
            or spec.validation
            or spec.not_built_yet
            or spec.assembly_sequence
            or raw.get("bom")
        ),
        "unsupported_spec_sections",
    )
    require(spec.meta.assembly_id == plan.lineage, "wrong_lineage")
    require(len(spec.instances) in range(1, 257), "occurrence_limit")
    ids = [i.id for i in spec.instances]
    for item in spec.instances:
        TypeAdapter(Name).validate_python(item.id)
        require(
            item.source_path
            and item.source_path in plan.sources
            and item.transform.scale == 1
            and not item.id.startswith("cg_"),
            "unbound_occurrence",
        )
    require(len(ids) == len(set(ids)), "duplicate_occurrence")
    require(set(plan.sources) == {i.source_path for i in spec.instances}, "unused_source")
    require(bool(plan.connectors) == bool(spec.connector_metadata), "connector_binding")
    if plan.connectors:
        # Shipped examples use a repository-relative prefix. Only the explicitly
        # pinned local file is admitted, with the same declared component root.
        declared = {plan.connectors.path}
        declared.update(f"{r}/{plan.connectors.path}" for r in spec.component_roots)
        require(spec.connector_metadata in declared, "connector_binding")
        metadata = parse(read_pin(root, plan.connectors), assembly=True)
        require(metadata.get("schema_version") == "connector_metadata.v0.1", "connector_version")
        connectors = ConnectorMetadata.model_validate(metadata)
        keys = [
            key for c in connectors.components for key in set((c.id, c.source_path, c.component_id)) if key
        ]
        require(len(set(keys)) == len(keys), "ambiguous_connector")
        write("frames.yaml", metadata)
        raw["connector_metadata"] = str(Path("frames.yaml").resolve())
    require(
        all(not i.place_relative_to or i.place_relative_to.scale == 1 for i in spec.instances),
        "non_rigid_transform",
    )
    # Original output and protection paths are never accessed. All export
    # destinations are owned and created in this invocation.
    raw["protected_paths"] = []
    raw["component_roots"] = []
    raw["outputs"] = {"step": str(STEP.resolve()), "views_dir": str(Path("views").resolve())}
    # The compiler resolves relative source names from cwd first.
    for name, digest in plan.sources.items():
        path = Path(name)
        require(path.suffix.lower() in (".step", ".stp") and path != STEP, "unsupported_source")
        data = read_pin(root, Pin(path=name, sha256=digest), step=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
    write(SPEC, raw)
    lint = compiler.validate_assembly_spec(SPEC)
    dry = compiler.run_assembly_build(SPEC, dry_run=True)
    write("lint.json", lint.to_dict())
    write("resolution.json", dry.to_dict())
    require(
        lint.overall.value == "pass" and dry.overall.value not in ("fail", "error"),
        "invalid_assembly_or_placement",
    )
    resolved = compiler._resolved_spec(SPEC)
    require(all(i.transform.scale == 1 for i in resolved.instances), "non_rigid_transform")
    out["assumptions"] = spec.assumptions
    out["occurrences"] = {
        i.id: {
            "source": {"path": i.source_path, "sha256": plan.sources[i.source_path]},
            "role": i.role,
            "transform": i.transform.model_dump(),
        }
        for i in resolved.instances
    }
    labels, counts = {}, {}
    for oid, sig in plan.inventory.items():
        key = tuple(sorted(sig))
        label = labels.setdefault(key, oid)
        counts[label] = counts.get(label, 0) + 1
    rules = RuleSet.model_validate(
        {
            "meta": {"step": str(STEP.resolve())},
            "belt_heuristic": False,
            "labels": {v: list(k) for k, v in labels.items()},
            "expected_inventory": counts,
        }
    )
    write("rules.yaml", rules.model_dump(mode="json", exclude_unset=True))
    return resolved


def smoke(plan, resolved, out, write):
    import cadquery as cq

    receipt = capture_compiler_build(SPEC, lineage_id=plan.lineage, revision=plan.revision)
    write("receipt.json", receipt)
    require(receipt["execution_status"] == "completed", "compiler_capture_incomplete")
    require(
        {Path(k).relative_to(Path.cwd()).as_posix(): v for k, v in receipt["source_sha256"].items()}
        == plan.sources,
        "source_mismatch",
    )
    out["export_sha256"] = receipt["artifact"]["step"]["sha256"]
    exported = cq.importers.importStep(str(STEP))
    solids = [s for shape in exported.vals() for s in shape.Solids()]
    expected, owners = [], []
    cache = compiler.SourceGeometryContext()
    for part in resolved.instances:
        source = cache.load(Path(part.source_path))
        placed = compiler._apply_transform(source, part.transform)
        group = [s for shape in placed.vals() for s in shape.Solids()]
        require(group, "empty_occurrence")
        expected.extend(_solid_metrics(s) for s in group)
        owners.extend([part.id] * len(group))
    require(
        0 < len(solids) == len(expected) <= 512 and all(s.isValid() for s in solids),
        "invalid_or_incomplete_export",
    )
    cache.validate()
    require(cache.snapshots == receipt["source_sha256"], "source_changed_after_capture")
    actual = [_solid_metrics(s) for s in solids]
    pairs = _bijection(expected, actual)
    for item in actual:
        matches = {owners[i] for i, metric in enumerate(expected) if _compatible(metric, item)}
        require(len(matches) == 1, "ambiguous_export_identity")
    require(pairs is not None and sha(STEP.read_bytes()) == out["export_sha256"], "export_mismatch")
    out["solids"] = len(solids)
    groups = {i.id: [] for i in resolved.instances}
    for a, b in pairs:
        groups[owners[a]].append(solids[b])
    return {k: cq.Compound.makeCompound(v) for k, v in groups.items()}, receipt["snapshot"]


def measure(rule, shapes, occurrences):
    first = rule.parts[0]
    shape = shapes[first]
    if rule.kind == "gap":
        return shape.distance(shapes[rule.parts[1]])
    if rule.kind == "overlap":
        common = shape.intersect(shapes[rule.parts[1]])
        require(common.isValid(), "invalid_intersection")
        return sum(s.Volume() for s in common.Solids())
    if rule.kind == "span":
        return getattr(shape.BoundingBox(), rule.axis + "len")
    key = "translate_mm" if rule.kind == "position" else "rotate_deg"
    return occurrences[first]["transform"][key]["xyz".index(rule.axis)]


def close(a, b, absolute, relative):
    return math.isclose(a, b, abs_tol=absolute, rel_tol=relative)


def test_design(plan, out, shapes, write):
    from .harness import run_configured_harness

    report = run_configured_harness("rules.yaml", only=["inventory"])
    write("harness.json", report.to_dict())
    registry = out["registry"] = report.meta["gate_registry"]
    status = registry["aggregate_status"]
    require(
        status in ("pass", "fail") and "inventory" in registry["checked_gate_ids"], "inventory_inconclusive"
    )
    out["inventory"] = status
    for key, rule in plan.checks.items():
        row = out["requirements"][key]
        if rule.kind in ("manual", "unsupported"):
            row["status"] = "pending" if rule.kind == "manual" else "unsupported"
        elif any(k not in shapes for k in rule.parts):
            row.update(status="inconclusive", reason="missing_occurrence")
        else:
            actual = measure(rule, shapes, out["occurrences"])
            require(math.isfinite(actual), "nonfinite_measurement")
            ok = close(actual, rule.target, rule.absolute, rule.relative)
            row.update(status="pass" if ok else "fail", actual=actual)


def compare(plan, out, previous, snapshot, write):
    base = plan.baseline
    old, now = base.parts, out["occurrences"]
    delta = out["regression"] = dict(
        added=sorted(now.keys() - old.keys()),
        removed=sorted(old.keys() - now.keys()),
        moved=[],
        changed=[],
        outside_scope=[],
        results={},
    )
    for key in sorted(now.keys() & old.keys()):
        a, b = old[key].model_dump(), now[key]
        if a["role"] != b["role"] or a["source"] != b["source"]:
            delta["changed"].append(key)
        for field, tol in (
            ("rotate_deg", base.rotation_deg),
            ("translate_mm", base.translation_mm),
            ("source_origin_mm", base.translation_mm),
        ):
            for axis, x, y in zip("xyz", a["transform"][field], b["transform"][field]):
                if close(x, y, tol, base.relative):
                    continue
                if key not in delta["moved"]:
                    delta["moved"].append(key)
                if field != "translate_mm" or f"{key}.{axis}" not in plan.permitted_moves:
                    delta["outside_scope"].append(f"{key}.{field}.{axis}")
    for key, value in base.results.items():
        row, rule = out["requirements"][key], plan.checks[key]
        within = row["status"] == "pass" and close(value, row["actual"], rule.absolute, rule.relative)
        delta["results"][key] = {
            "before": value,
            "after": row.get("actual"),
            "within_tolerance": within,
            "new_failure": row["status"] == "fail",
        }
        if (
            not within or not close(value, rule.target, rule.absolute, rule.relative)
        ) and key not in plan.permitted_targets:
            delta["outside_scope"].append("requirement/" + key)
    if previous:
        from .revision_report import compare_builds, summarize_revision

        report = compare_builds(previous, snapshot)
        write("revision.json", report.to_dict())
        delta["revision"] = summarize_revision(report)
        require(delta["revision"]["comparison_complete"], "incomplete_comparison")
    return any(delta[k] for k in ("added", "removed", "changed", "outside_scope"))


def verify_baseline(base, previous):
    manifest = previous["manifest"]
    parents = {row["id"]: row for row in manifest["occurrences"] if row["parent_id"] is None}
    sources = {s["id"]: s["sha256"] for s in manifest["sources"]}
    require(parents.keys() == base.parts.keys(), "baseline_ids")
    for key, part in base.parts.items():
        children = {c["source_id"] for c in manifest["occurrences"] if c["parent_id"] == key}
        sid = _source_id(part.source.path)
        require(
            children == {sid}
            and sources[sid] == part.source.sha256
            and parents[key]["transform"] == _placement(part.transform.model_dump()),
            "baseline_identity",
        )
