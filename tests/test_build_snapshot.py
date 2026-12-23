"""Snapshot evidence controls; native tests only import tracked authored STEP."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from cadclaw import build_snapshot as snapshots
from cadclaw.characterization import _result, aggregate_characterizations
from cadclaw.project import IDENTITY, ProjectSession, content_hash, world_placements

ROOT = Path(__file__).resolve().parents[1]
PLATE = ROOT / "examples/relative_placement/parts/plate.step"
PLATE_SHA = "0318632ddd9fb62a2539837f968088a53166b454bd86b6aed38a0f43f2923aa8"


def manifest():
    return {"schema": "cadclaw.project.v1", "units": "m", "up_axis": "Z",
            "sources": [{"id": "authored", "path": str(PLATE), "sha256": PLATE_SHA,
                         "revision": "authored-v1", "geometry_units": "mm"}],
            "occurrences": [{"id": "part", "source_id": "authored", "parent_id": None,
                             "group_index": 0, "transform": deepcopy(IDENTITY)}]}


def evidence(m=None):
    """Inert numerical evidence fixture; no native shape is created or imported."""
    m = manifest() if m is None else m
    groups = []
    sources = {source["id"]: source for source in m["sources"]}
    for occurrence in m["occurrences"]:
        if occurrence["source_id"] is None:
            continue
        source = sources[occurrence["source_id"]]
        solid = _result("world")
        backend = {"name": "OCP", "version": "fake-evidence-v1", "authoritative": True}
        source_identity = {"source_sha256": source["sha256"], "source_revision": source["revision"],
                           "instance_id": occurrence["id"], "group_index": occurrence["group_index"], "solid_index": 0}
        solid.update(execution_status="completed", stage="complete", volume_m3=2., area_m2=10.,
                     centroid_m=[0., 0., 0.], inertia_centroid_m5=[[2.,0.,0.],[0.,2.,0.],[0.,0.,2.]],
                     validity={"status": "valid", "solid_count": 1}, backend=backend,
                     identity={"source": source_identity, "source_scale_to_m": .001,
                               "placement": deepcopy(IDENTITY), "frame": "world", "backend": deepcopy(backend)})
        groups.append({"instance_id": occurrence["id"], "source_id": source["id"],
                       "source_sha256": source["sha256"], "source_revision": source["revision"],
                       "source_name": "inert-evidence", "group_index": occurrence["group_index"],
                       "placement": world_placements(m)[occurrence["id"]], "solid_count": 1,
                       "bounds_m": [-1.,-1.,-1.,1.,1.,1.], "solids": [solid],
                       "component_sum": aggregate_characterizations([solid], semantics="component_sum"),
                       "material_assignment": {"status": "missing"}})
    return {"schema": "cadclaw.project_characterization.v1", "backend": "OCP", "geometry_authoritative": True,
            "group_count": len(groups), "solid_count": len(groups), "groups": groups,
            "physical_properties": "per_group_explicit_assignments_only; unavailable_or_assumed_inputs_remain_visible",
            "semantics": "component_sums_not_geometric_union"}


def snapshot(m=None, geometry=None):
    m = manifest() if m is None else m
    return snapshots.make_build_snapshot(m, evidence(m) if geometry is None else geometry,
                                         lineage_id="authored-project", revision="build-r1")


def test_completed_snapshot_is_deterministic_detached_and_digest_bound():
    m, geometry = manifest(), evidence()
    original = deepcopy((m, geometry))
    a = snapshot(m, geometry)
    assert a == snapshot(m, geometry) == snapshots.validate_build_snapshot(a)
    assert a["snapshot_id"] == content_hash({k:v for k,v in a.items() if k != "snapshot_id"})
    assert a["manifest_sha256"] == content_hash(a["manifest"])
    assert a["execution_status"] == "completed" and a["error_code"] is None
    assert a["coverage"] == {"expected_groups":1,"reported_groups":1,"completed_groups":1,"failed_groups":0,
                             "missing_occurrence_ids":[],"unexpected_occurrence_ids":[],
                             "reported_solids":1,"completed_solids":1,"failed_solids":0}
    a["geometry"]["groups"][0]["source_name"] = "changed detached copy"
    a["manifest"]["occurrences"][0]["transform"]["translation_m"][0] = 9
    assert (m, geometry) == original


def test_hierarchy_world_placement_required_not_local_placement():
    m = manifest()
    m["occurrences"].append({"id":"root","source_id":None,"parent_id":None,"group_index":None,
                              "transform":{"rotation":[[0,-1,0],[1,0,0],[0,0,1]],"translation_m":[1,2,3]}})
    m["occurrences"][0]["parent_id"] = "root"
    m["occurrences"][0]["transform"]["translation_m"] = [4,5,6]
    g = evidence(m)
    assert snapshot(m,g)["geometry"]["groups"][0]["placement"]["translation_m"] == [-4,6,9]
    g["groups"][0]["placement"] = deepcopy(m["occurrences"][0]["transform"])
    with pytest.raises(ValueError): snapshot(m,g)


def test_missing_group_is_incomplete_and_never_invented_as_reported_failure():
    m = manifest(); other = deepcopy(m["occurrences"][0]); other["id"] = "other"
    m["occurrences"].append(other)
    result = snapshot(m,evidence())
    assert result["execution_status"] == "incomplete"
    assert result["coverage"]["missing_occurrence_ids"] == ["other"]
    assert result["coverage"]["reported_groups"] == result["coverage"]["completed_groups"] == 1
    assert result["coverage"]["failed_groups"] == 0
    assert snapshots.validate_build_snapshot(result) == result


def test_failed_native_evidence_is_retained_as_incomplete():
    g = evidence(); group = g["groups"][0]
    failed = _result("world"); failed.update(stage="volume_properties",error_code="volume_properties_failed")
    group["solids"] = [failed]
    group["component_sum"] = aggregate_characterizations([failed],semantics="component_sum")
    result = snapshot(geometry=g)
    assert result["execution_status"] == "incomplete"
    assert result["coverage"]["failed_groups"] == result["coverage"]["failed_solids"] == 1
    assert result["geometry"]["groups"][0]["solids"][0] == failed
    assert snapshots.validate_build_snapshot(result) == result


def test_not_run_is_failed_even_without_geometry_occurrences():
    m = manifest(); m["occurrences"][0].update(source_id=None,group_index=None)
    complete = snapshot(m,evidence(m))
    assert complete["execution_status"] == "completed"
    assert complete["coverage"]["reported_solids"] == complete["coverage"]["expected_groups"] == 0
    missing = snapshots.make_build_snapshot(m,None,lineage_id="a",revision="r")
    assert missing["execution_status"] == "failed" and missing["error_code"] == "geometry_not_available"


@pytest.mark.parametrize("field,value", [("lineage_id","../unsafe"),("lineage_id","a"*129),
    ("revision",""),("revision"," " ),("revision","a"*257),("error_code","secret content here")])
def test_bad_labels_and_error_codes_rejected_without_echo(field,value):
    arguments = {"lineage_id":"a","revision":"r","error_code":None};arguments[field]=value
    with pytest.raises(ValueError,match="^invalid_build_snapshot_evidence$"):
        snapshots.make_build_snapshot(manifest(),None,**arguments)


@pytest.mark.parametrize("mutation", ["duplicate","unexpected","group_count","solid_count","group_solids",
    "backend","authority","source_hash","revision","group_index","solid_identity","scale","solid_frame",
    "solid_placement","aggregate_count","aggregate_metrics","bad_inertia","nonfinite","negative_bounds",
    "boolean_identity","boolean_validity","unknown_timer","missing_metric"])
def test_malformed_or_misattributed_evidence_rejected(mutation):
    g = evidence(); group = g["groups"][0]; solid = group["solids"][0]
    if mutation == "duplicate": g["groups"].append(deepcopy(group));g["group_count"]=2;g["solid_count"]=2
    if mutation == "unexpected": group["instance_id"] = "unknown"
    if mutation == "group_count": g["group_count"] = 2
    if mutation == "solid_count": g["solid_count"] = True
    if mutation == "group_solids": group["solid_count"] = 0
    if mutation == "backend": g["backend"] = "NVIDIA"
    if mutation == "authority": solid["backend"]["authoritative"] = False
    if mutation == "source_hash": group["source_sha256"] = "0"*64
    if mutation == "revision": group["source_revision"] = "wrong"
    if mutation == "group_index": group["group_index"] = True
    if mutation == "solid_identity": solid["identity"]["source"]["solid_index"] = 3
    if mutation == "scale": solid["identity"]["source_scale_to_m"] = 1
    if mutation == "solid_frame": solid["frame"] = "local"
    if mutation == "solid_placement": solid["identity"]["placement"]["translation_m"][0] = 1
    if mutation == "aggregate_count": group["component_sum"]["coverage"]["requested"] = 2
    if mutation == "aggregate_metrics": group["component_sum"]["volume_m3"] = 3
    if mutation == "bad_inertia": solid["inertia_centroid_m5"][0][0] = -1
    if mutation == "nonfinite": group["bounds_m"][0] = float("nan")
    if mutation == "negative_bounds": group["bounds_m"][0] = 10
    if mutation == "boolean_identity": solid["identity"]["source"]["solid_index"] = False
    if mutation == "boolean_validity": solid["validity"]["solid_count"] = True
    if mutation == "unknown_timer": g["elapsed_seconds"] = 1.2
    if mutation == "missing_metric": solid.pop("volume_m3")
    with pytest.raises(ValueError): snapshot(geometry=g)


def test_digest_tampering_and_rehashed_false_coverage_both_rejected():
    result = snapshot()
    result["revision"] = "edited"
    with pytest.raises(ValueError): snapshots.validate_build_snapshot(result)
    result = snapshot(); result["coverage"]["completed_groups"] = 9
    result["snapshot_id"] = content_hash({k:v for k,v in result.items() if k != "snapshot_id"})
    with pytest.raises(ValueError): snapshots.validate_build_snapshot(result)


def test_snapshot_identity_changes_with_requested_revision_material_and_pose():
    first = snapshot()
    second = snapshots.make_build_snapshot(manifest(),evidence(),lineage_id="authored-project",revision="build-r2")
    m = manifest(); m["engineering_records"] = {"unassigned_material_note":"explicit missing"}
    third = snapshot(m)
    m["occurrences"][0]["transform"]["translation_m"][0] = .001
    fourth = snapshot(m)
    assert len({r["snapshot_id"] for r in [first,second,third,fourth]}) == 4


class FakeSession:
    def __init__(self, *, fail=False):
        self.events=[];self.fail=fail
    def verify_sources(self,m):
        self.events.append("verify")
    def characterize(self,m):
        self.events.append("characterize")
        if self.fail: raise RuntimeError("private-canary-never-echo")
        return evidence(m)


def test_capture_native_exception_redacted_and_postcheck_still_runs():
    session=FakeSession(fail=True)
    result=snapshots.capture_build(manifest(),lineage_id="a",revision="r",session=session)
    assert session.events == ["verify","characterize","verify"]
    assert result["execution_status"] == "failed" and result["error_code"] == "characterization_failed"
    assert result["geometry"] is None and "private-canary" not in json.dumps(result)


def test_capture_completed_and_bad_return_rejected(monkeypatch):
    session=FakeSession()
    result=snapshots.capture_build(manifest(),lineage_id="a",revision="r",session=session)
    assert result["execution_status"] == "completed"
    monkeypatch.setattr(session,"characterize",lambda m:{"false_success":True})
    result=snapshots.capture_build(manifest(),lineage_id="a",revision="r",session=session)
    assert result["execution_status"] == "failed" and result["error_code"] == "invalid_geometry_evidence"


@pytest.mark.parametrize("drift",["edit","unlink"])
def test_capture_source_drift_fails_closed_preserving_requested_manifest(tmp_path,drift):
    path=tmp_path/"source.step";path.write_bytes(b"inert source bytes, never native geometry")
    m=manifest();m["sources"][0].update(path=str(path),sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    original=deepcopy(m)
    class Session(FakeSession):
        verify_sources=staticmethod(ProjectSession.verify_sources)
        def characterize(self,value):
            answer=evidence(value)
            if drift=="edit": path.write_bytes(b"changed")
            else: path.unlink()
            value["sources"][0]["revision"]="attempted mutation of detached input"
            return answer
    result=snapshots.capture_build(m,lineage_id="a",revision="r",session=Session())
    assert result["execution_status"] == "failed" and result["error_code"] == "source_verification_failed"
    assert result["manifest"]["sources"] == original["sources"] and m == original


def test_file_roundtrip_detached_no_overwrite_and_no_invalid_partial_write(tmp_path):
    path=tmp_path/"snapshot.json";value=snapshot()
    snapshots.write_build_snapshot(path,value)
    before=path.read_bytes()
    assert snapshots.read_build_snapshot(path) == value
    with pytest.raises(FileExistsError): snapshots.write_build_snapshot(path,value)
    assert path.read_bytes() == before
    bad=deepcopy(value);bad["snapshot_id"]="0"*64
    missing=tmp_path/"invalid.json"
    with pytest.raises(ValueError): snapshots.write_build_snapshot(missing,bad)
    assert not missing.exists()


def test_bounded_read_duplicate_keys_and_nonfinite_json(tmp_path,monkeypatch):
    path=tmp_path/"snapshot.json";value=snapshot()
    raw=json.dumps(value)
    path.write_text(raw[:-1]+',"snapshot_id":'+json.dumps(value["snapshot_id"])+"}")
    with pytest.raises(ValueError): snapshots.read_build_snapshot(path)
    path.write_text('{"bad": NaN}')
    with pytest.raises(ValueError): snapshots.read_build_snapshot(path)
    assert snapshots.MAX_SNAPSHOT_BYTES == 32*1024*1024
    monkeypatch.setattr(snapshots,"MAX_SNAPSHOT_BYTES",16)
    path.write_bytes(b" "*17)
    with pytest.raises(ValueError): snapshots.read_build_snapshot(path)


def test_native_authored_plate_capture_nested_placement_and_source_preservation(tmp_path):
    pytest.importorskip("cadquery")
    assert hashlib.sha256(PLATE.read_bytes()).hexdigest() == PLATE_SHA
    m=manifest();m["occurrences"].append({"id":"root","source_id":None,"parent_id":None,"group_index":None,
        "transform":{"rotation":[[0,-1,0],[1,0,0],[0,0,1]],"translation_m":[.01,.02,.03]}})
    m["occurrences"][0]["parent_id"]="root"
    original=deepcopy(m)
    result=snapshots.capture_build(m,lineage_id="tracked-plate",revision="native-r1")
    assert result["execution_status"] == "completed"
    assert result["coverage"]["completed_solids"] == result["coverage"]["completed_groups"] == 1
    assert result["geometry"]["groups"][0]["component_sum"]["volume_m3"] == pytest.approx(.000144,rel=1e-9)
    assert result["geometry"]["groups"][0]["placement"] == world_placements(m)["part"]
    target=tmp_path/"actual-build.json";snapshots.write_build_snapshot(target,result)
    assert snapshots.read_build_snapshot(target) == result
    assert m == original and hashlib.sha256(PLATE.read_bytes()).hexdigest() == PLATE_SHA


def test_empty_sourced_group_is_incomplete_not_hierarchy_only_success():
    g=evidence();group=g["groups"][0]
    group.update(solid_count=0,solids=[],component_sum=aggregate_characterizations([],semantics="component_sum"))
    g["solid_count"]=0
    result=snapshot(geometry=g)
    assert result["execution_status"] == "incomplete"
    assert result["coverage"]["failed_groups"] == 1
    assert result["coverage"]["reported_solids"] == 0


def test_source_precheck_failure_prevents_characterization():
    class Session(FakeSession):
        def verify_sources(self,m):
            self.events.append("verify")
            raise RuntimeError("private-canary")
    session=Session()
    result=snapshots.capture_build(manifest(),lineage_id="a",revision="r",session=session)
    assert session.events == ["verify"]
    assert result["execution_status"] == "failed" and result["error_code"] == "source_verification_failed"
    assert "private-canary" not in json.dumps(result)
