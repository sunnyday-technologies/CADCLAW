"""Native R1 acceptance using committed authored STEP controls, never generated parts."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil

from cadclaw.build_snapshot import capture_build, write_build_snapshot
from cadclaw.project import IDENTITY, write_json_project
from cadclaw.revision_cli import main
from cadclaw.revision_report import compare_builds, summarize_revision

FIXTURES = Path(__file__).resolve().parents[1] / "examples/relative_placement/parts"


def _source(directory, name):
    path = directory / (name + ".step")
    shutil.copyfile(FIXTURES / (name + ".step"), path)
    return {"id": name, "path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "revision": "authored-control-v1", "geometry_units": "mm"}


def _occurrence(name, source="plate", x=0):
    placement = deepcopy(IDENTITY)
    placement["translation_m"][0] = x
    return {"id": name, "source_id": source, "parent_id": None, "group_index": 0,
            "transform": placement}


def test_authored_revision_workflow_and_historical_source_drift(tmp_path):
    sources = [_source(tmp_path, name) for name in ("plate", "rail_x", "rail_y")]
    before_manifest = {"schema": "cadclaw.project.v1", "units": "m", "up_axis": "Z",
                       "sources": sources, "occurrences": [_occurrence("keep"), _occurrence("move", x=.12),
                       _occurrence("remove", x=.24), _occurrence("modify", x=.36)],
                       "engineering_records": {}, "analysis_references": {}}
    after_manifest = deepcopy(before_manifest)
    after_manifest["occurrences"] = [_occurrence("keep"), _occurrence("move", x=.14),
                                     _occurrence("add", "rail_y", .24), _occurrence("modify", "rail_x", .36)]
    before = capture_build(before_manifest, lineage_id="authored-r1-control", revision="before")
    assert before["execution_status"] == "completed"
    before_file = tmp_path / "before.json"
    write_build_snapshot(before_file, before)
    project_file = tmp_path / "after-project.json"
    write_json_project(project_file, after_manifest)
    build_out = tmp_path / "build-after"
    assert main(["build", "--project", str(project_file), "--lineage", "authored-r1-control",
                 "--revision", "after", "--out", str(build_out)]) == 0
    after = json.loads((build_out / "build.json").read_text())
    report = compare_builds(before, after)
    summary = summarize_revision(report)
    counts = summary["counts"]
    assert counts["added"] == counts["removed"] == counts["moved"] == 1
    assert counts["modified"] == 2  # Moved local transforms are also modifications.
    assert counts["unchanged"] == 1
    assert summary["comparison_complete"] is False
    assert summary["execution_complete"] is True
    changed = [f for f in report.findings if f.id == "revision.modified" and f.evidence["instance_ids"] == ["modify"]]
    assert changed and changed[0].evidence["geometry_comparison"]["status"] == "not_comparable"
    comparison_out = tmp_path / "comparison"
    assert main(["compare", "--before", str(before_file), "--after", str(build_out / "build.json"),
                 "--instance", "move", "--limit", "1", "--out", str(comparison_out)]) == 1
    comparison_receipt = json.loads((comparison_out / "RESULT.json").read_text())
    assert comparison_receipt["exit_code"] == 2 and comparison_receipt["cleanup_complete"]
    selected = json.loads((comparison_out / "review.json").read_text())
    assert selected["meta"]["revision"]["comparison_complete"] is False
    assert len(selected["findings"]) == 1
    identical_out = tmp_path / "identical"
    assert main(["compare", "--before", str(before_file), "--after", str(before_file),
                 "--out", str(identical_out)]) == 0
    review_out = tmp_path / "review-before"
    assert main(["review", "--snapshot", str(before_file), "--instance", "remove",
                 "--out", str(review_out)]) == 0
    review = json.loads((review_out / "review.json").read_text())
    assert review["backend"] == "OCP" and review["nvidia_selected"] is False
    assert review["instance_ids"] == ["remove"] and review["coverage"]["whole_assembly"] is False
    assert review["snapshot_id"] == before["snapshot_id"]
    assert review["sha256"] == hashlib.sha256((review_out / "review.png").read_bytes()).hexdigest()
    from PIL import Image
    with Image.open(review_out / "review.png") as image:
        assert image.size == (640, 480)
    # Mutate only our temporary copy; the committed authored fixture stays intact.
    Path(sources[0]["path"]).write_bytes(b"changed temporary source")
    drift_out = tmp_path / "review-drift"
    assert main(["review", "--snapshot", str(before_file), "--instance", "remove",
                 "--out", str(drift_out)]) == 1
    failure = json.loads((drift_out / "WORKER_FAILURE.json").read_text())
    assert failure["results_not_accepted"] is True
    assert not (drift_out / "review.json").exists()
    failed = capture_build(before_manifest, lineage_id="authored-r1-control", revision="drift")
    assert failed["execution_status"] == "failed"
    # Offline comparison remains usable without reading now-stale source files.
    assert summarize_revision(compare_builds(before, before))["comparison_complete"] is True
