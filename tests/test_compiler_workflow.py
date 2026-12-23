"""Compiler adapter acceptance from committed STEP inputs; no part generation."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil

import pytest
import yaml

from cadclaw.compiler_cli import main
from cadclaw.compiler_snapshot import capture_compiler_build, read_compiler_receipt, write_compiler_receipt
from cadclaw.revision_report import compare_builds, summarize_revision

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/relative_placement"


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _gantry(tmp_path):
    work = tmp_path / "source"
    (work / "parts").mkdir(parents=True)
    for name in ("plate", "rail_x", "rail_y"):
        shutil.copyfile(EXAMPLE / "parts" / (name + ".step"), work / "parts" / (name + ".step"))
    shutil.copyfile(EXAMPLE / "connectors.yaml", work / "connectors.yaml")
    data = yaml.safe_load((EXAMPLE / "gantry.yaml").read_text(encoding="utf-8"))
    data["component_roots"] = [str(work)]
    data["connector_metadata"] = str(work / "connectors.yaml")
    return data, work


def _spec(tmp_path, name, data):
    data = deepcopy(data)
    data["outputs"] = {"step": str(tmp_path / (name + ".step")), "views_dir": str(tmp_path / (name + "-views"))}
    path = tmp_path / (name + ".yaml")
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _capture(path, revision):
    result = capture_compiler_build(path, lineage_id="compiler-authored-control", revision=revision)
    assert result["execution_status"] == "completed", result["error_code"]
    assert result["snapshot"]["execution_status"] == "completed"
    write_compiler_receipt(Path(path).with_suffix(".receipt.json"), result)
    return result


def _per_part_bounds(snapshot):
    parents = {o["id"]: o["parent_id"] for o in snapshot["manifest"]["occurrences"]}
    return {parents[g["instance_id"]]: g["bounds_m"] for g in snapshot["geometry"]["groups"]}


def _assert_export_matches_snapshot(receipt):
    import cadquery as cq
    from cadclaw.characterization import characterize_solid
    # Reimport the actual output independently of canonical-project hydration.
    exported = cq.importers.importStep(receipt["artifact"]["step"]["path"])
    solids = []
    for shape in exported.vals():
        solids.extend(shape.Solids())
    actual = [characterize_solid(s, source_scale_to_m=.001) for s in solids]
    expected = [s for g in receipt["snapshot"]["geometry"]["groups"] for s in g["solids"]]
    assert len(actual) == len(expected)
    actual.sort(key=lambda s: tuple(round(v, 8) for v in s["centroid_m"]))
    expected.sort(key=lambda s: tuple(round(v, 8) for v in s["centroid_m"]))
    for a, b in zip(actual, expected):
        assert a["execution_status"] == b["execution_status"] == "completed"
        for field in ("volume_m3", "area_m2"):
            assert a[field] == pytest.approx(b[field], rel=1e-8)
        assert a["centroid_m"] == pytest.approx(b["centroid_m"], abs=1e-8)
        for ar, br in zip(a["inertia_centroid_m5"], b["inertia_centroid_m5"]):
            assert ar == pytest.approx(br, rel=1e-8, abs=1e-18)


def test_actual_compiler_chain_revision_nested_source_and_cli(tmp_path):
    data, work = _gantry(tmp_path)
    original = {str(p): _sha(p) for p in work.rglob("*") if p.is_file()}
    before = _capture(_spec(tmp_path, "before", data), "r1")
    assert before["snapshot"]["geometry"]["group_count"] == 3
    assert len(before["snapshot"]["manifest"]["occurrences"]) == 6
    expected = {"rail_x": [0, 0, 0, .6, .04, .04],
                "plate": [.6, -.04, -.04, .61, .08, .08],
                "rail_y": [.612, -.18, .04, .652, .22, .08]}
    for name, bounds in _per_part_bounds(before["snapshot"]).items():
        assert bounds == pytest.approx(expected[name], abs=1e-8)
    _assert_export_matches_snapshot(before)
    # A datum translation propagates through the existing relative-placement resolver.
    data["instances"][0]["transform"]["translate_mm"] = [100, 0, 0]
    after = _capture(_spec(tmp_path, "after", data), "r2")
    summary = summarize_revision(compare_builds(before["snapshot"], after["snapshot"]))
    assert summary["comparison_complete"] is True
    assert summary["counts"]["moved"] == 6  # Three compiler parents and three group children.
    assert summary["counts"]["added"] == summary["counts"]["removed"] == 0
    for name, bounds in _per_part_bounds(after["snapshot"]).items():
        prior = expected[name]
        assert bounds == pytest.approx([prior[0]+.1, prior[1], prior[2], prior[3]+.1, prior[4], prior[5]], abs=1e-8)
    saved = tmp_path / "before-receipt.json"
    write_compiler_receipt(saved, before)
    assert read_compiler_receipt(saved) == before
    # The compiler-produced assembly is reused as authored source content. All
    # three XCAF groups and their accumulated locations must survive the adapter.
    nested = {"schema_version": "assembly_spec.v0.1", "meta": {"project": "Control", "assembly_id": "nested"},
              "instances": [{"id": "nested", "role": "assembly", "source_path": before["artifact"]["step"]["path"],
                             "transform": {"translate_mm": [100, -30, 20], "rotate_deg": [23, -17, 31],
                                           "source_origin_mm": [3, 5, 7], "scale": 1}}]}
    nested_spec = _spec(tmp_path, "nested", nested)
    out = tmp_path / "nested-receipts"
    assert main(["--spec", str(nested_spec), "--lineage", "nested-control", "--revision", "r1", "--out", str(out)]) == 0
    result = read_compiler_receipt(out / "receipt.json")
    assert result["snapshot"]["geometry"]["group_count"] == 3
    assert len(result["snapshot"]["manifest"]["occurrences"]) == 4
    assert result["snapshot"]["geometry"]["solid_count"] == 3
    _assert_export_matches_snapshot(result)
    from cadclaw.revision_cli import review_instances
    child_ids = [o["id"] for o in result["snapshot"]["manifest"]["occurrences"] if o["source_id"] is not None]
    review = review_instances(result["snapshot"], child_ids, tmp_path / "nested-review.png")
    assert review["coverage"]["selected_occurrences"] == 3 and review["coverage"]["whole_assembly"] is True
    assert review["nvidia_selected"] is False
    (tmp_path / "nested-review.json").write_text(json.dumps(review, indent=2), encoding="utf-8")
    changed_data = deepcopy(data)
    effective = {i["id"]: i["transform"] for i in after["build_report"]["meta"]["resolved_instances"]}
    for instance in changed_data["instances"]:
        instance.pop("place_relative_to", None)
        instance["transform"] = effective[instance["id"]]
    changed_data["instances"][1]["source_path"] = "parts/rail_x.step"
    changed = _capture(_spec(tmp_path, "source-change", changed_data), "r3")
    changed_summary = summarize_revision(compare_builds(after["snapshot"], changed["snapshot"]))
    assert changed_summary["comparison_complete"] is False
    assert changed_summary["counts"]["ambiguous_occurrences"] >= 1
    # Existing compiler output and sidecar must survive another attempt unchanged.
    artifact_hashes = {item["path"]: _sha(item["path"]) for item in result["artifact"].values()}
    blocked = capture_compiler_build(nested_spec, lineage_id="nested-control", revision="r2")
    assert blocked["execution_status"] != "completed"
    assert {p: _sha(p) for p in artifact_hashes} == artifact_hashes
    # A new scaled build is outside this rigid-only gate, before writing geometry.
    nested["instances"][0]["transform"]["scale"] = 2
    scaled_spec = _spec(tmp_path, "scaled", nested)
    unsupported = capture_compiler_build(scaled_spec, lineage_id="nested-control", revision="scaled")
    assert unsupported["execution_status"] == "unsupported"
    assert not (tmp_path / "scaled.step").exists()
    assert {p: _sha(p) for p in original} == original


@pytest.mark.parametrize("status,cleanup,expected", [("completed", True, 0), ("failed", True, 1), ("cleanup_failed", False, 1)])
def test_cli_preserves_supervisor_admission(tmp_path, monkeypatch, status, cleanup, expected):
    from cadclaw import compiler_cli as cli
    def supervise(command, log):
        assert command[1:3] == ["-m", "cadclaw.compiler_cli"] and command[-1] == "--worker"
        return {"status": status, "cleanup_complete": cleanup, "exit_code": 0 if status == "completed" else 2}
    monkeypatch.setattr(cli, "_supervise", supervise)
    out = tmp_path / "attempt"
    args = ["--spec", "inert.yaml", "--lineage", "control", "--revision", "r1", "--out", str(out)]
    assert cli.main(args) == expected
    result = json.loads((out / "RESULT.json").read_text())
    assert result["status"] == status and result["cleanup_complete"] is cleanup
    with pytest.raises(FileExistsError):
        cli.main(args)


def test_cli_worker_redacts_exceptions(tmp_path, monkeypatch):
    from cadclaw import compiler_cli as cli
    def fail(args):
        raise RuntimeError("private-error-canary")
    monkeypatch.setattr(cli, "_worker", fail)
    out = tmp_path / "attempt"
    out.mkdir()
    assert cli.main(["--spec", "inert.yaml", "--lineage", "x", "--revision", "r1", "--out", str(out), "--worker"]) == 1
    text = (out / "WORKER_FAILURE.json").read_text()
    assert "private-error-canary" not in text
    assert json.loads(text)["results_not_accepted"] is True


@pytest.mark.parametrize("status", ["failed", "incomplete", "unsupported"])
def test_failed_capture_does_not_publish_standalone_snapshot(tmp_path, monkeypatch, status):
    from types import SimpleNamespace
    from cadclaw import compiler_cli as cli, compiler_snapshot as snapshots
    receipt = {"execution_status": status, "snapshot": {"execution_status": "completed"},
               "receipt_id": "a" * 64, "occurrence_map": {}}
    monkeypatch.setattr(snapshots, "capture_compiler_build", lambda *a, **kw: receipt)
    monkeypatch.setattr(snapshots, "write_compiler_receipt", lambda p, r: Path(p).write_text(json.dumps(r)))
    args = SimpleNamespace(out=str(tmp_path), spec="inert", lineage="x", revision="r1", connector_metadata=None)
    assert cli._worker(args) == 2
    assert (tmp_path / "receipt.json").exists() and (tmp_path / "mapping.json").exists()
    assert not (tmp_path / "build.json").exists() and not (tmp_path / "project.json").exists()
