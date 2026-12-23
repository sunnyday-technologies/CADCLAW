"""Pure compiler-receipt admission, drift and integrity controls; no CAD imports."""
from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from cadclaw import compiler_snapshot as receipts
from cadclaw import compiler_adapter as adapter
from cadclaw import assembly_compiler as compiler
from cadclaw.build_snapshot import make_build_snapshot
from cadclaw.findings import Report, Severity
from cadclaw.project import content_hash
from tests.test_build_snapshot import evidence


@pytest.fixture
def env(tmp_path, monkeypatch):
    source = tmp_path / "authored.step"
    source.write_bytes(b"inert authored source; never imported")
    manifest = tmp_path / "components.yaml"
    manifest.write_text("components: []\n", encoding="utf-8")
    connector = tmp_path / "connectors.yaml"
    connector.write_text("schema_version: connector_metadata.v0.1\ncomponents: []\n", encoding="utf-8")
    override = tmp_path / "override.yaml"
    override.write_bytes(connector.read_bytes())
    output, spec_file = tmp_path / "built.step", tmp_path / "assembly.yaml"
    spec = {"schema_version":"assembly_spec.v0.1", "meta":{"project":"Pure receipt controls", "assembly_id":"receipt-control"},
        "manifests":[str(manifest)], "connector_metadata":str(connector),
        "outputs":{"step":str(output), "views_dir":str(tmp_path / "views")},
        "instances":[{"id":"part", "role":"fixture", "source_path":str(source),
                      "transform":{"translate_mm":[12,0,0]}}]}
    state = SimpleNamespace(source=source, manifest=manifest, connector=connector, override=override,
        output=output, sidecar=compiler._step_provenance_path(output), spec=spec, spec_file=spec_file,
        calls=[], on_build=None, on_qualify=None, on_snapshot=None, alter_sidecar=None, alter_report=None,
        build_status=Severity.PASS, no_artifact=False, incomplete=False, qualify_status="completed")
    def save():
        spec_file.write_text(yaml.safe_dump(spec), encoding="utf-8")
    state.save = save
    save()
    def build(path, **kwargs):
        state.calls.append(kwargs)
        current = compiler._resolved_spec(path)
        plan = compiler.plan_assembly_build(path, connector_metadata_path=kwargs["connector_metadata_path"], dry_run=False)
        context = kwargs["_source_geometry"]
        assert kwargs["dry_run"] is False and kwargs["write_inventory"] is False
        assert isinstance(context, compiler.SourceGeometryContext)
        if not state.no_artifact:
            output.write_bytes(b"inert newly exported STEP")
            sidecar = {"schema":"cadclaw-step-occurrences.v0.1", "scope":"full",
                "step_sha256":context._digest(output), "geometry_sha256":compiler._geometry_identity(current, plan),
                "source_sha256":dict(context.snapshots), "occurrence_ids":[row.id for row in plan.instances]}
            if state.alter_sidecar:
                state.alter_sidecar(sidecar)
            state.sidecar.write_text(json.dumps(sidecar), encoding="utf-8")
        report = Report(overall=state.build_status, meta={"spec":str(path), "assembly_id":"receipt-control", "active_variant":None,
            "dry_run":False, "instances":len(plan.instances), "missing_sources":0, "output_step":str(output),
            "resolved_instances":[asdict(row) for row in plan.instances]})
        if state.alter_report:
            state.alter_report(report)
        if state.on_build:
            state.on_build()
        return report
    def qualify(rows, source_geometry, session):
        state.qualified_session = session
        if state.on_qualify:
            state.on_qualify()
        hashes = source_geometry.snapshots
        if state.qualify_status != "completed":
            return {"schema":"cadclaw.compiler_source_groups.v1", "execution_status":state.qualify_status,
                    "error_code":"source_geometry_mismatch", "group_counts":{}, "sources":[]}
        return {"schema":"cadclaw.compiler_source_groups.v1", "execution_status":"completed", "error_code":None,
            "method":"ocp_per_solid_numeric_bijection_flat_vs_all_project_groups",
            "tolerances":deepcopy(adapter.TOLERANCES),
            "limits":{"solids_per_source":adapter.MAX_SOLIDS_PER_SOURCE, "groups_per_source":adapter.MAX_GROUPS_PER_SOURCE,
                      "topology_nodes":adapter.MAX_TREE_NODES, "topology_depth":adapter.MAX_TREE_DEPTH},
            "group_counts":{path:1 for path in hashes}, "sources":[{"resolved_path":path, "source_sha256":sha,
              "execution_status":"completed", "error_code":None, "group_count":1, "flat_solids":1,
              "xcaf_solids":1, "coverage_complete":True,
              "matches":[{"flat_index":0,"group_index":0,"solid_index":0}],
              "maximum_absolute_residuals":{key:0. for key in ("volume_m3","area_m2","centroid_m","bounds_m","inertia_centroid_m5")}}
              for path,sha in hashes.items()], "not_attempted_source_paths":[]}
    def capture(manifest, *, lineage_id, revision, session):
        assert session is state.qualified_session
        geometry = evidence(manifest)
        if state.incomplete:
            geometry.update(groups=[], group_count=0, solid_count=0)
        if state.on_snapshot:
            state.on_snapshot()
        return make_build_snapshot(manifest, geometry, lineage_id=lineage_id, revision=revision)
    monkeypatch.setattr(compiler, "run_assembly_build", build)
    monkeypatch.setattr(receipts, "qualify_source_groups", qualify)
    monkeypatch.setattr(receipts, "ProjectSession", object)
    monkeypatch.setattr(receipts, "capture_build", capture)
    return state


def run(state, **kwargs):
    return receipts.capture_compiler_build(state.spec_file, lineage_id="compiler-controls", revision="r1", **kwargs)


def rehash(receipt):
    receipt["receipt_id"] = content_hash({k:v for k,v in receipt.items() if k != "receipt_id"})
    return receipt


def test_actual_build_bound_to_sources_full_sidecar_mapping_and_snapshot(env):
    result = run(env, connector_metadata_path=env.override, source_revisions={str(env.source):"authored-r3"})
    assert result["execution_status"] == "completed" and result["error_code"] is None
    assert len(env.calls) == 1
    assert set(result["context"]["input_sha256"]) == {str(p) for p in (env.spec_file,env.manifest,env.connector,env.override)}
    assert result["artifact"]["step"]["sha256"] == compiler.SourceGeometryContext._digest(env.output)
    assert result["context"]["step_provenance"]["source_sha256"] == result["source_sha256"]
    assert result["occurrence_map"]["sources"][0]["revision_origin"] == "supplied"
    assert result["snapshot"]["manifest"]["analysis_references"]["compiler_build"]["artifact"] == result["artifact"]
    assert receipts.validate_compiler_receipt(result) == result
    result["context"]["resolved_instances"][0]["transform"]["translate_mm"][0] = 1
    with pytest.raises(ValueError, match="^invalid_compiler_receipt$"):
        receipts.validate_compiler_receipt(result)


@pytest.mark.parametrize("which", ["output","sidecar"])
def test_existing_outputs_preserved_and_no_build(env, which):
    path = getattr(env, which)
    path.write_bytes(b"prior evidence")
    result = run(env)
    assert result["execution_status"] == "failed" and result["error_code"] == "existing_output_artifact"
    assert path.read_bytes() == b"prior evidence" and not env.calls
    assert result["artifact"]["step"]["sha256"] is None


def test_input_source_cannot_be_output(env):
    original = env.source.read_bytes()
    env.spec["outputs"]["step"] = str(env.source)
    env.save()
    result = run(env)
    assert result["error_code"] == "output_matches_input" and not env.calls
    assert env.source.read_bytes() == original


@pytest.mark.parametrize("change,code", [("scale","non_rigid_compiler_scale"),("generated","generated_source_unsupported")])
def test_unsupported_before_build(env, change, code):
    if change == "scale":
        env.spec["instances"][0]["transform"]["scale"] = 2
    else:
        env.spec["instances"][0]["source_path"] = "generated:stand-in"
    env.save()
    result = run(env)
    assert result["execution_status"] == "unsupported" and result["error_code"] == code
    assert not env.calls and not env.output.exists()


@pytest.mark.parametrize("kind", ["failed_report","missing_artifact","native_exception"])
def test_build_failure_never_promoted_and_partial_outputs_preserved(env, kind):
    if kind == "failed_report":
        env.build_status = Severity.FAIL
    elif kind == "missing_artifact":
        env.no_artifact = True
    else:
        def fail(): raise RuntimeError("SECRET_CANARY_NATIVE")
        env.on_build = fail
    result = run(env)
    assert result["execution_status"] == "failed" and result["snapshot"] is None
    assert "SECRET_CANARY_NATIVE" not in json.dumps(result)
    if kind != "missing_artifact":
        assert result["artifact"]["step"]["sha256"] and env.output.exists()


@pytest.mark.parametrize("field,value", [("scope","subset"),("occurrence_ids",[]),
    ("occurrence_ids",["part","part"]),("step_sha256","0"*64),("geometry_sha256","0"*64),("source_sha256",{})])
def test_invalid_sidecar_cannot_qualify(env, field, value):
    env.alter_sidecar = lambda sidecar: sidecar.update({field:value})
    result = run(env)
    assert result["execution_status"] == "failed" and result["error_code"] == "invalid_step_provenance"
    assert result["snapshot"] is None and result["qualification"] is None


@pytest.mark.parametrize("field", ["dry_run", "identity", "placement"])
def test_actual_report_must_match_captured_build(env, field):
    def alter(report):
        if field == "dry_run":
            report.meta["dry_run"] = True
        elif field == "identity":
            report.meta["assembly_id"] = "different"
        else:
            report.meta["resolved_instances"][0]["transform"]["translate_mm"][0] += 1
    env.alter_report = alter
    result = run(env)
    assert result["execution_status"] == "failed" and result["snapshot"] is None


@pytest.mark.parametrize("field", ["spec_file","manifest","connector","override","source"])
@pytest.mark.parametrize("stage", ["on_build","on_snapshot"])
def test_context_or_source_drift_at_each_boundary_disqualifies(env, field, stage):
    def drift():
        path = getattr(env,field)
        path.write_bytes(path.read_bytes()+b"\n# changed")
    setattr(env,stage,drift)
    result = run(env, connector_metadata_path=env.override)
    assert result["execution_status"] == "failed"
    assert result["error_code"] == ("source_verification_failed" if field == "source" else "build_context_changed")
    if stage == "on_snapshot":
        assert result["snapshot"]["execution_status"] == "completed"


@pytest.mark.parametrize("which", ["output","sidecar"])
def test_artifact_drift_after_snapshot_preserves_original_bound_evidence(env, which):
    env.on_snapshot = lambda: getattr(env,which).write_bytes(b"altered after measurement")
    result = run(env)
    assert result["execution_status"] == "failed" and result["error_code"] == "build_artifact_changed"
    assert result["snapshot"]["execution_status"] == "completed"
    assert receipts.validate_compiler_receipt(result) == result


def test_unsupported_qualification_retained_without_snapshot(env):
    env.qualify_status = "unsupported"
    result = run(env)
    assert result["execution_status"] == "unsupported" and result["qualification"]["error_code"] == "source_geometry_mismatch"
    assert result["snapshot"] is None


def test_incomplete_snapshot_retained_without_completion(env):
    env.incomplete = True
    result = run(env)
    assert result["execution_status"] == "incomplete"
    assert result["snapshot"]["coverage"]["missing_occurrence_ids"]


@pytest.mark.parametrize("mutation", ["dry_run","failed_report","source_binding","mapping","snapshot_revision","qualification"])
def test_rehashed_envelope_cannot_promote_bad_evidence(env, mutation):
    result = run(env)
    if mutation == "dry_run":
        result["build_report"]["meta"]["dry_run"] = True
    elif mutation == "failed_report":
        result["build_report"]["overall"] = "fail"
    elif mutation == "source_binding":
        result["source_sha256"][str(env.source)] = "0"*64
    elif mutation == "mapping":
        result["occurrence_map"]["instances"][0]["children"] = []
    elif mutation == "snapshot_revision":
        result["snapshot"]["revision"] = "r2"
        result["snapshot"]["snapshot_id"] = content_hash({k:v for k,v in result["snapshot"].items() if k != "snapshot_id"})
    else:
        result["qualification"]["sources"][0]["matches"] = []
    with pytest.raises(ValueError, match="^invalid_compiler_receipt$"):
        receipts.validate_compiler_receipt(rehash(result))


def test_file_roundtrip_no_overwrite_bounded_duplicate_and_nonfinite_rejection(env, tmp_path, monkeypatch):
    result = run(env)
    path = tmp_path / "receipt.json"
    receipts.write_compiler_receipt(path,result)
    assert receipts.read_compiler_receipt(path) == result
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        receipts.write_compiler_receipt(path,result)
    assert path.read_bytes() == original
    invalid = tmp_path / "invalid.json"
    for raw in ('{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}'):
        invalid.write_text(raw,encoding="utf-8")
        with pytest.raises(ValueError,match="^invalid_compiler_receipt_file$"):
            receipts.read_compiler_receipt(invalid)
    monkeypatch.setattr(receipts,"MAX_RECEIPT_BYTES",16)
    with pytest.raises(ValueError,match="^invalid_compiler_receipt_file$"):
        receipts.read_compiler_receipt(path)


def test_unavailable_spec_and_invalid_label_do_not_load_native(env):
    env.spec_file.unlink()
    result = run(env)
    assert result["execution_status"] == "failed" and result["context"] is None and not env.calls
    with pytest.raises(ValueError):
        receipts.capture_compiler_build(env.spec_file,lineage_id="../bad",revision="r")

@pytest.mark.parametrize("revisions", [[], {"relative.step":"r"}, {"https://invalid/source":"r"}, {"C:\\source.step":1}])
def test_invalid_revision_inputs_rejected_before_build(env, revisions):
    with pytest.raises(ValueError,match="^invalid_compiler_source_revisions$"):
        run(env,source_revisions=revisions)
    assert not env.calls and not env.output.exists()


@pytest.mark.parametrize("field", ["method","tolerances","limits","maximum_absolute_residuals"])
def test_rehashed_qualification_policy_changes_rejected(env, field):
    result = run(env)
    if field == "maximum_absolute_residuals":
        result["qualification"]["sources"][0][field]["volume_m3"] = -1
    elif field == "method":
        result["qualification"][field] = "unqualified_method"
    else:
        result["qualification"][field] = {}
    # Also update the snapshot binding and its digest, so this tests policy
    # validation rather than only a stale enclosing digest.
    snap = result["snapshot"]
    snap["manifest"]["analysis_references"]["compiler_build"]["qualification"] = deepcopy(result["qualification"])
    snap["manifest_sha256"] = content_hash(snap["manifest"])
    snap["snapshot_id"] = content_hash({k:v for k,v in snap.items() if k != "snapshot_id"})
    with pytest.raises(ValueError,match="^invalid_compiler_receipt$"):
        receipts.validate_compiler_receipt(rehash(result))


def test_rehashed_qualification_cannot_claim_more_solids_than_snapshot(env):
    result = run(env)
    row = result["qualification"]["sources"][0]
    row.update(flat_solids=2, xcaf_solids=2)
    row["matches"].append({"flat_index":1,"group_index":0,"solid_index":1})
    snap = result["snapshot"]
    snap["manifest"]["analysis_references"]["compiler_build"]["qualification"] = deepcopy(result["qualification"])
    snap["manifest_sha256"] = content_hash(snap["manifest"])
    snap["snapshot_id"] = content_hash({k:v for k,v in snap.items() if k != "snapshot_id"})
    with pytest.raises(ValueError,match="^invalid_compiler_receipt$"):
        receipts.validate_compiler_receipt(rehash(result))


def test_new_output_between_checks_is_preserved(env, monkeypatch):
    original = compiler.SourceGeometryContext.validate
    def validate(context):
        original(context)
        env.output.write_bytes(b"concurrent owner evidence")
    monkeypatch.setattr(compiler.SourceGeometryContext,"validate",validate)
    result = run(env)
    assert result["error_code"] == "existing_output_artifact" and not env.calls
    assert env.output.read_bytes() == b"concurrent owner evidence"


def test_declared_dangling_leaf_and_alias_sidecar_are_rejected(env, monkeypatch):
    # Simulate a dangling link without relying on platform symlink privileges.
    # resolve() maps it elsewhere, while lexists sees the declared directory entry.
    original_resolve, original_lexists = Path.resolve, receipts.os.path.lexists
    target = env.output.parent / "absent-target.step"
    env.sidecar.write_bytes(b"existing alias sidecar")
    def resolve(path, *args, **kwargs):
        return target if path == env.output else original_resolve(path,*args,**kwargs)
    def lexists(path):
        return True if Path(path) == env.output else original_lexists(path)
    monkeypatch.setattr(Path,"resolve",resolve)
    monkeypatch.setattr(receipts.os.path,"lexists",lexists)
    result = run(env)
    assert result["error_code"] == "existing_output_artifact" and not env.calls
    assert result["artifact"]["step"]["path"] == str(env.output)
    assert env.sidecar.read_bytes() == b"existing alias sidecar" and not target.exists()
