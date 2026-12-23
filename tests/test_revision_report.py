"""Pure revision controls: authored identities, supplied evidence, no CAD jobs."""
from copy import deepcopy
import json
import math
from pathlib import Path
import subprocess
import sys

import pytest

from cadclaw.build_snapshot import make_build_snapshot
from cadclaw.characterization import _result, aggregate_characterizations
from cadclaw.findings import Report, Severity
from cadclaw.project import IDENTITY, world_placements
from cadclaw.revision_report import (compare_builds, select_revision, summarize_revision,
                                     TRANSLATION_TOLERANCE_M, ROTATION_MATRIX_TOLERANCE)


def manifest():
    return {"schema": "cadclaw.project.v1", "units": "m", "up_axis": "Z",
            "sources": [{"id": "source", "path": str(Path(__file__).resolve().parent / "unread.step"),
                         "sha256": "a"*64, "revision": "authored-v1", "geometry_units": "mm"}],
            "occurrences": [{"id": "part", "source_id": "source", "parent_id": None,
                             "group_index": 0, "transform": deepcopy(IDENTITY)}]}


def snapshot(m=None, *, revision="r1", missing=False, omit=(), fail=()):
    """Build complete synthetic numeric evidence through the actual validator."""
    m = manifest() if m is None else deepcopy(m)
    if missing:
        return make_build_snapshot(m, None, lineage_id="control", revision=revision)
    worlds = world_placements(m)
    sources = {s["id"]: s for s in m["sources"]}
    groups = []
    for o in m["occurrences"]:
        if o["source_id"] is None or o["id"] in omit:
            continue
        source = sources[o["source_id"]]
        solid = _result("world")
        solid["backend"]["version"] = "fake-control"
        if o["id"] in fail:
            solid["error_code"] = "native_control_failed"
        else:
            solid.update(execution_status="completed", validity={"status": "valid", "solid_count": 1},
                         volume_m3=1., area_m2=6., centroid_m=deepcopy(worlds[o["id"]]["translation_m"]),
                         inertia_centroid_m5=[[1., 0., 0.], [0., 1., 0.], [0., 0., 1.]],
                         identity={"source": {"source_sha256": source["sha256"],
                             "source_revision": source["revision"], "instance_id": o["id"],
                             "group_index": o["group_index"], "solid_index": 0},
                             "source_scale_to_m": .001, "placement": deepcopy(IDENTITY),
                             "frame": "world", "backend": deepcopy(solid["backend"])})
        center = worlds[o["id"]]["translation_m"]
        groups.append({"instance_id": o["id"], "source_id": source["id"],
            "source_sha256": source["sha256"], "source_revision": source["revision"],
            "source_name": "authored-control", "group_index": o["group_index"],
            "placement": worlds[o["id"]], "solid_count": 1, "solids": [solid],
            "material_assignment": {"status": "missing"},
            "component_sum": aggregate_characterizations([solid], semantics="component_sum"),
            "bounds_m": [v-.5 for v in center] + [v+.5 for v in center]})
    geometry = {"schema": "cadclaw.project_characterization.v1", "backend": "OCP",
                "geometry_authoritative": True, "group_count": len(groups),
                "solid_count": len(groups), "groups": groups,
                "semantics": "component_sums_not_geometric_union",
                "physical_properties": "per_group_explicit_assignments_only; unavailable_or_assumed_inputs_remain_visible"}
    return make_build_snapshot(m, geometry, lineage_id="control", revision=revision)


def events(report, kind):
    return [f for f in report.findings if f.id == "revision."+kind]


def counts(report):
    return summarize_revision(report)["counts"]


def reasons(report):
    return {c["reason"] for f in events(report, "modified") for c in f.evidence["changes"]}


def test_unchanged_complete_and_inputs_detached():
    a = snapshot(); before = deepcopy(a)
    report = compare_builds(a, a)
    assert report.overall == Severity.PASS
    assert report.findings == [] and counts(report)["unchanged"] == 1
    assert summarize_revision(report)["comparison_complete"] is True
    assert a == before
    result = summarize_revision(report); result["counts"]["unchanged"] = -1
    assert counts(report)["unchanged"] == 1
    json.dumps(report.to_dict(), allow_nan=False)


def test_reordered_records_are_not_added_removed_or_modified():
    m = manifest(); extra = deepcopy(m["occurrences"][0]); extra["id"] = "second"
    m["occurrences"].append(extra)
    a = snapshot(m); m["occurrences"].reverse(); b = snapshot(m)
    report = compare_builds(a, b)
    assert not report.findings and counts(report)["unchanged"] == 2


def test_add_remove_are_explicit_and_never_auto_rename():
    a = snapshot(); m = manifest(); m["occurrences"][0]["id"] = "replacement"
    report = compare_builds(a, snapshot(m))
    assert counts(report)["added"] == counts(report)["removed"] == 1
    assert counts(report)["matched"] == 0
    ambiguity = events(report, "ambiguous")[0]
    assert ambiguity.evidence["rename_inferred"] is False
    assert counts(report)["ambiguous_occurrences"] == 2
    assert summarize_revision(report)["comparison_complete"] is False
    assert events(report, "removed")[0].evidence["after"]["selector"] is None
    assert events(report, "added")[0].evidence["before"]["selector"] is None


def test_unmatched_different_source_is_not_rename_candidate():
    m = manifest(); m["occurrences"][0]["id"] = "new"
    m["sources"][0]["sha256"] = "b"*64
    report = compare_builds(snapshot(), snapshot(m))
    assert not events(report, "ambiguous")
    assert summarize_revision(report)["comparison_complete"] is True


@pytest.mark.parametrize("field,value,reason,ambiguous", [
    ("sha256", "b"*64, "source_bytes", True),
    ("path", str(Path(__file__).resolve().parent / "renamed.step"), "source_path", False),
    ("revision", "new-author-revision", "source_revision", False)])
def test_source_changes_are_labeled(field, value, reason, ambiguous):
    m = manifest(); m["sources"][0][field] = value
    report = compare_builds(snapshot(), snapshot(m))
    assert reason in reasons(report)
    assert bool(events(report, "ambiguous")) is ambiguous
    evidence = events(report, "modified")[0].evidence["geometry_comparison"]
    assert evidence["status"] == ("not_comparable" if ambiguous else "compared")
    if ambiguous: assert evidence["metrics"] == {}


def test_source_id_changes_preserve_byte_comparability():
    m = manifest(); m["sources"][0]["id"] = "renamed-source"
    m["occurrences"][0]["source_id"] = "renamed-source"
    report = compare_builds(snapshot(), snapshot(m))
    assert "source_id" in reasons(report) and not events(report, "ambiguous")
    assert events(report, "modified")[0].evidence["geometry_comparison"]["status"] == "compared"


def test_group_selector_change_is_not_comparable():
    m = manifest(); m["occurrences"][0]["group_index"] = 1
    report = compare_builds(snapshot(), snapshot(m))
    assert "group_selector" in reasons(report) and events(report, "ambiguous")
    assert events(report, "modified")[0].evidence["geometry_comparison"]["metrics"] == {}


def test_move_and_source_modification_can_overlap():
    m = manifest(); m["occurrences"][0]["transform"]["translation_m"] = [1., 2., 3.]
    m["sources"][0]["sha256"] = "b"*64
    report = compare_builds(snapshot(), snapshot(m))
    assert counts(report)["moved"] == counts(report)["modified"] == 1
    assert {"local_transform", "source_bytes"} <= reasons(report)
    assert events(report, "moved")[0].evidence["geometry_comparison"]["metrics"] == {}


def test_same_source_move_has_unit_labeled_numeric_evidence():
    m = manifest(); m["occurrences"][0]["transform"]["translation_m"][0] = .02
    report = compare_builds(snapshot(), snapshot(m))
    evidence = events(report, "moved")[0].evidence
    metric = evidence["geometry_comparison"]["metrics"]["centroid_m"]
    assert metric == {"before": [0.,0.,0.], "after": [.02,0.,0.], "delta": [.02,0.,0.], "unit": "m"}
    assert evidence["geometry_comparison"]["physical_properties_compared"] is False
    assert evidence["before"]["geometry_pointer"] == "/geometry/groups/0"
    assert evidence["before"]["occurrence_pointer"] == "/manifest/occurrences/0"


def hierarchy():
    m = manifest(); m["occurrences"][0]["parent_id"] = "root"
    m["occurrences"].append({"id": "root", "source_id": None, "parent_id": None,
                             "group_index": None, "transform": deepcopy(IDENTITY)})
    return m


def test_nested_parent_moves_both_world_occurrences():
    m = hierarchy(); a = snapshot(m)
    m["occurrences"][1]["transform"]["translation_m"][0] = 2.
    report = compare_builds(a, snapshot(m))
    assert counts(report)["moved"] == 2
    root = next(f for f in events(report, "moved") if f.evidence["instance_ids"] == ["root"])
    assert root.evidence["geometry_comparison"]["status"] == "not_applicable"
    assert root.evidence["before"]["geometry_pointer"] is None


def test_reparenting_same_world_pose_is_metadata_change():
    m = hierarchy(); a = snapshot(m); m["occurrences"][0]["parent_id"] = None
    report = compare_builds(a, snapshot(m))
    assert counts(report)["moved"] == 0 and "hierarchy" in reasons(report)


@pytest.mark.parametrize("ratio,moved", [(0.5,False),(1.,False),(2.,True)])
def test_translation_tolerance(ratio, moved):
    m = manifest(); m["occurrences"][0]["transform"]["translation_m"][0] = ratio*TRANSLATION_TOLERANCE_M
    assert bool(events(compare_builds(snapshot(), snapshot(m)), "moved")) is moved


@pytest.mark.parametrize("angle,moved", [(0.5e-10,False),(2e-10,True),(2*math.pi,False)])
def test_rotation_tolerance_and_equivalent_full_turn(angle, moved):
    m = manifest(); c, s = math.cos(angle), math.sin(angle)
    m["occurrences"][0]["transform"]["rotation"] = [[c,-s,0.],[s,c,0.],[0.,0.,1.]]
    report = compare_builds(snapshot(), snapshot(m))
    assert bool(events(report, "moved")) is moved
    assert report.meta["revision"]["tolerances"]["rotation_matrix"] == ROTATION_MATRIX_TOLERANCE


@pytest.mark.parametrize("field", ["engineering_records", "analysis_references"])
def test_engineering_and_analysis_metadata_do_not_claim_physical_change(field):
    m = manifest(); m[field] = {"supplied": {"status": "assumed"}}
    report = compare_builds(snapshot(), snapshot(m))
    assert field in reasons(report) and counts(report)["project_metadata_changed"] is True
    event = events(report, "modified")[0]
    assert event.evidence["scope"] == "project_metadata" and event.evidence["instance_ids"] == []
    assert "geometry_comparison" not in event.evidence


def test_build_revision_label_is_separate_from_occurrence_change():
    report = compare_builds(snapshot(), snapshot(revision="r2"))
    assert reasons(report) == {"build_revision"}
    assert counts(report)["modified"] == 0 and counts(report)["unchanged"] == 1


@pytest.mark.parametrize("failure", ["none", "missing", "native"])
def test_incomplete_geometry_is_fail_even_with_unchanged_declarations(failure):
    b = snapshot(missing=failure == "none", omit=("part",) if failure == "missing" else (),
                 fail=("part",) if failure == "native" else ())
    report = compare_builds(snapshot(), b)
    assert report.overall == Severity.FAIL and events(report, "incomplete")
    assert summarize_revision(report)["comparison_complete"] is False
    selected = select_revision(report, instance_ids=["part"], limit=0)
    assert selected.findings == [] and selected.overall == Severity.FAIL
    assert summarize_revision(selected)["overall"] == "fail"
    assert selected.meta["revision"]["summary"] == report.meta["revision"]["summary"]
    assert selected.meta["revision"]["selection"]["omitted_events"] == len(report.findings)


def test_ambiguity_preserved_with_no_details():
    m = manifest(); m["sources"][0]["sha256"] = "b"*64
    report = compare_builds(snapshot(), snapshot(m))
    selected = select_revision(report, event_ids=[], limit=0)
    assert not selected.findings and selected.overall == Severity.WARN
    assert summarize_revision(selected)["comparison_complete"] is False
    assert counts(selected)["identity_ambiguous"] is True


def test_selection_is_deterministic_bounded_and_detached():
    m = manifest(); m["occurrences"][0]["transform"]["translation_m"][0] = 1.
    report = compare_builds(snapshot(), snapshot(m)); original = deepcopy(report.to_dict())
    selected = select_revision(report, instance_ids=["part"], limit=1)
    assert len(selected.findings) == 1
    selection = selected.meta["revision"]["selection"]
    assert selection["matched_events"] == len(report.findings)
    assert selection["omitted_events"] == len(report.findings)-1
    eid = selected.findings[0].evidence["event_id"]
    assert select_revision(report, event_ids=[eid], instance_ids=["part"]).findings == selected.findings
    selected.findings[0].evidence["instance_ids"].append("changed")
    assert report.to_dict() == original
    assert compare_builds(snapshot(), snapshot(m)).to_dict() == original


@pytest.mark.parametrize("kwargs", [{"instance_ids":["unknown"]}, {"event_ids":["unknown"]},
    {"instance_ids":"part"}, {"instance_ids":["part","part"]}, {"event_ids":[None]},
    {"limit":True}, {"limit":-1}, {"limit":10001}, {"limit":1.5}])
def test_unknown_or_malformed_selections_fail(kwargs):
    with pytest.raises(ValueError): select_revision(compare_builds(snapshot(), snapshot()), **kwargs)


def test_selected_view_cannot_restore_an_omitted_event_silently():
    report = compare_builds(snapshot(), snapshot(revision="r2"))
    event_id = report.findings[0].evidence["event_id"]
    with pytest.raises(ValueError): select_revision(select_revision(report, limit=0), event_ids=[event_id])


def test_different_lineage_is_rejected():
    b = snapshot(); b = make_build_snapshot(b["manifest"], b["geometry"], lineage_id="different", revision="r1")
    with pytest.raises(ValueError, match="lineage_id"): compare_builds(snapshot(), b)


@pytest.mark.parametrize("mutation", ["digest", "duplicate", "coverage", "nonfinite"])
def test_malformed_snapshot_cannot_be_compared(mutation):
    b = snapshot()
    if mutation == "digest": b["snapshot_id"] = "0"*64
    if mutation == "duplicate": b["manifest"]["occurrences"].append(deepcopy(b["manifest"]["occurrences"][0]))
    if mutation == "coverage": b["coverage"]["completed_groups"] = 999
    if mutation == "nonfinite": b["geometry"]["groups"][0]["bounds_m"][0] = float("nan")
    with pytest.raises(ValueError): compare_builds(snapshot(), b)


def test_summary_has_no_source_paths_or_geometry_coordinates():
    a = snapshot(); report = compare_builds(a, snapshot(revision="r2"))
    text = json.dumps(summarize_revision(report), allow_nan=False)
    assert a["manifest"]["sources"][0]["path"] not in text
    assert "centroid_m" not in text and "bounds_m" not in text


def test_wrong_report_kind_rejected():
    with pytest.raises(ValueError): summarize_revision(Report())
    with pytest.raises(ValueError): select_revision(Report())


def test_public_import_has_no_native_backend_dependencies():
    root = str(Path(__file__).resolve().parents[1])
    code = ("import sys; sys.path.insert(0,"+repr(root)+"); import cadclaw.revision_report; "
            "assert not any(k.split('.')[0] in {'OCP','cadquery','vtk','pxr','usd_brep','Pynite'} for k in sys.modules)")
    result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
