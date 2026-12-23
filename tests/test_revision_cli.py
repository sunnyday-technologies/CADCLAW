"""Pure revision CLI controls: no child process, native geometry, or renderer runs."""
from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from cadclaw import revision_cli as cli
from cadclaw.build_snapshot import make_build_snapshot, write_build_snapshot
from cadclaw.project import IDENTITY, world_placements

# Reuse the explicitly inert numerical fixtures without requiring tests to be a
# package or collecting/executing its separately named native authored-STEP test.
_spec = importlib.util.spec_from_file_location("_revision_cli_evidence", Path(__file__).with_name("test_build_snapshot.py"))
_evidence = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_evidence)


def _output(tmp_path, name="worker"):
    path = tmp_path / name
    path.mkdir()
    return path


def _pair(tmp_path, mode="complete"):
    before = _evidence.snapshot()
    manifest = deepcopy(before["manifest"])
    if mode == "ambiguous":
        manifest["sources"][0]["sha256"] = "a" * 64
    geometry = _evidence.evidence(manifest)
    if mode == "incomplete":
        geometry.update(groups=[], group_count=0, solid_count=0)
    after = make_build_snapshot(manifest, geometry, lineage_id=before["lineage_id"], revision="build-r2")
    old, new = tmp_path / "before.json", tmp_path / "after.json"
    write_build_snapshot(old, before)
    write_build_snapshot(new, after)
    return old, new, before, after


@pytest.mark.parametrize("mode,expected", [("complete", 0), ("incomplete", 2), ("ambiguous", 2)])
def test_compare_worker_exit_matches_full_comparison_coverage(tmp_path, mode, expected):
    old, new, before, after = _pair(tmp_path, mode)
    output = _output(tmp_path)
    assert cli.main(["compare", "--before", str(old), "--after", str(new),
                     "--out", str(output), "--worker"]) == expected
    summary = json.loads((output / "summary.json").read_text())
    report = json.loads((output / "report.json").read_text())
    selected = json.loads((output / "review.json").read_text())
    assert summary["comparison_complete"] is (mode == "complete")
    assert summary["before_snapshot_id"] == before["snapshot_id"]
    assert summary["after_snapshot_id"] == after["snapshot_id"]
    assert selected["meta"]["revision"]["summary"] == report["meta"]["revision"]["summary"]
    assert not (output / "WORKER_FAILURE.json").exists()
    if mode == "incomplete":
        assert report["overall"] == selected["overall"] == "fail"
    if mode == "ambiguous":
        assert report["meta"]["revision"]["summary"]["identity_ambiguous"] is True


def test_zero_detail_preserves_global_failure_and_visible_omission(tmp_path):
    old, new, _, _ = _pair(tmp_path, "incomplete")
    output = _output(tmp_path)
    assert cli.main(["compare", "--before", str(old), "--after", str(new),
                     "--out", str(output), "--limit", "0", "--worker"]) == 2
    selected = json.loads((output / "review.json").read_text())
    assert selected["findings"] == [] and selected["overall"] == "fail"
    selection = selected["meta"]["revision"]["selection"]
    assert selection["omitted_events"] > 0 and selection["detail_complete"] is False
    markdown = (output / "review.md").read_text(encoding="utf-8")
    assert '"omitted_events":' in markdown and '"detail_complete": false' in markdown
    assert '"comparison_complete": false' in markdown


@pytest.mark.parametrize("selection", [["--instance", "unknown"], ["--event", "unknown"],
                                        ["--limit", "-1"], ["--limit", "10001"],
                                        ["--instance", "part", "--instance", "part"]])
def test_invalid_compare_selection_fails_before_writing_reports(tmp_path, selection):
    old, new, _, _ = _pair(tmp_path)
    output = _output(tmp_path)
    assert cli.main(["compare", "--before", str(old), "--after", str(new),
                     "--out", str(output), *selection, "--worker"]) == 1
    failure = json.loads((output / "WORKER_FAILURE.json").read_text())
    assert failure["results_not_accepted"] is True
    assert failure["error_code"] == "revision_operation_failed"
    assert not (output / "report.json").exists()


@pytest.mark.parametrize("completed,expected", [(True, 0), (False, 2)])
def test_build_wires_explicit_labels_and_preserves_failed_snapshot(tmp_path, monkeypatch, completed, expected):
    manifest = _evidence.manifest()
    calls = []
    monkeypatch.setattr(cli, "load_project", lambda path: deepcopy(manifest))
    def capture(value, *, lineage_id, revision):
        calls.append((value, lineage_id, revision))
        return make_build_snapshot(value, _evidence.evidence(value) if completed else None,
                                   lineage_id=lineage_id, revision=revision)
    monkeypatch.setattr(cli, "capture_build", capture)
    monkeypatch.setitem(sys.modules, "cadclaw.usd_project", None)
    output = _output(tmp_path)
    assert cli.main(["build", "--project", "inert.json", "--lineage", "explicit-lineage",
                     "--revision", "explicit-r1", "--out", str(output), "--worker"]) == expected
    frozen = json.loads((output / "build.json").read_text())
    assert calls == [(manifest, "explicit-lineage", "explicit-r1")]
    assert frozen["execution_status"] == ("completed" if completed else "failed")
    assert frozen["lineage_id"] == "explicit-lineage" and frozen["revision"] == "explicit-r1"


def test_worker_failure_is_redacted(tmp_path, monkeypatch, capsys):
    def fail(_):
        raise ValueError("PRIVATE_EXCEPTION_SENTINEL")
    monkeypatch.setattr(cli, "load_project", fail)
    output = _output(tmp_path)
    assert cli.main(["build", "--project", "inert.json", "--lineage", "a", "--revision", "r",
                     "--out", str(output), "--worker"]) == 1
    receipt = (output / "WORKER_FAILURE.json").read_text()
    assert "PRIVATE_EXCEPTION_SENTINEL" not in receipt + capsys.readouterr().out
    assert json.loads(receipt) == {"status": "failed", "error_type": "ValueError",
                                  "error_code": "revision_operation_failed", "results_not_accepted": True}


@pytest.mark.parametrize("status,cleanup,expected", [("completed", True, 0), ("failed", True, 1),
    ("timed_out", True, 1), ("cancelled", True, 1), ("cleanup_failed", False, 1), ("completed", False, 1)])
def test_parent_routes_fixed_owned_worker_and_preserves_supervision_outcome(tmp_path, monkeypatch, capsys,
                                                                          status, cleanup, expected):
    commands = []
    def supervise(command, log):
        commands.append(command)
        assert log.name.endswith("worker.log")
        return {"status": status, "cleanup_complete": cleanup, "exit_code": 0 if status == "completed" else None,
                "error_code": None, "elapsed_seconds": .1}
    monkeypatch.setattr(cli, "_supervise", supervise)
    monkeypatch.setattr(cli, "_worker", lambda _: pytest.fail("parent must not execute native worker logic"))
    output = tmp_path / "attempt"
    arguments = ["build", "--project", "inert.json", "--lineage", "a", "--revision", "r", "--out", str(output)]
    assert cli.main(arguments) == expected
    assert commands == [[sys.executable, "-m", "cadclaw.revision_cli", *arguments, "--worker"]]
    receipt = json.loads((output / "RESULT.json").read_text())
    request = json.loads((output / "REQUEST.json").read_text())
    assert receipt["status"] == status and receipt["cleanup_complete"] is cleanup
    assert receipt["artifacts"]["REQUEST.json"] == hashlib.sha256((output / "REQUEST.json").read_bytes()).hexdigest()
    assert request["timeout_seconds"] == 360 and request["no_automatic_retry"] is True
    assert json.loads(capsys.readouterr().out)["status"] == status


def test_existing_attempt_is_never_overwritten(tmp_path, monkeypatch):
    output = _output(tmp_path)
    (output / "preserve.txt").write_text("prior attempt")
    monkeypatch.setattr(cli, "_supervise", lambda *args: pytest.fail("must not launch"))
    with pytest.raises(FileExistsError):
        cli.main(["build", "--project", "inert.json", "--lineage", "a", "--revision", "r", "--out", str(output)])
    assert (output / "preserve.txt").read_text() == "prior attempt"


@pytest.fixture
def review(tmp_path, monkeypatch):
    manifest = _evidence.manifest()
    manifest["occurrences"][0]["parent_id"] = "root"
    root = {"id": "root", "source_id": None, "parent_id": None, "group_index": None,
            "transform": deepcopy(IDENTITY)}
    root["transform"]["translation_m"] = [1, 2, 3]
    other = deepcopy(manifest["occurrences"][0]); other["id"] = "other"
    manifest["occurrences"].extend([root, other])
    frozen = _evidence.snapshot(manifest)
    state = SimpleNamespace(verify_calls=0, hydrate_calls=0, renders=[], closed=0, drift=False, missing=False)
    rows = []
    for occurrence in manifest["occurrences"]:
        if occurrence["source_id"] is None:
            continue
        rows.append({"id": occurrence["id"], "shape": object(), "source_sha256": manifest["sources"][0]["sha256"],
                     "source_revision": "authored-v1", "group_index": 0,
                     "placement": world_placements(manifest)[occurrence["id"]]})
    class Session:
        def verify_sources(self, value):
            assert value == frozen["manifest"]
            state.verify_calls += 1
            if state.drift and state.verify_calls == 2:
                raise ValueError("PRIVATE_SOURCE_DRIFT_SENTINEL")
        def hydrate(self, value):
            assert value == frozen["manifest"]
            state.hydrate_calls += 1
            return [] if state.missing else rows
    class Scene:
        def __enter__(self): return self
        def __exit__(self, *args): state.closed += 1
        def render_to_png(self, path, **settings):
            state.renders.append(settings)
            Path(path).write_bytes(b"inert image fixture, no renderer")
    def prepare(path, **settings):
        state.prepared = (path, settings)
        return Scene()
    monkeypatch.setitem(sys.modules, "cadclaw.render", SimpleNamespace(prepare_step_scene=prepare))
    monkeypatch.setattr(cli, "ProjectSession", Session)
    return frozen, Session(), state, rows


@pytest.mark.parametrize("ids,whole", [(["part"], False), (["part", "other"], True)])
def test_review_retains_hierarchy_and_reports_exact_selected_coverage(tmp_path, review, ids, whole):
    frozen, session, state, rows = review
    output = tmp_path / "review.png"
    result = cli.review_instances(frozen, ids, output, session=session)
    assert result["coverage"] == {"selected_occurrences": len(ids), "total_geometric_occurrences": 2,
                                   "whole_assembly": whole}
    assert result["backend"] == "OCP" and result["nvidia_selected"] is False
    assert result["snapshot_id"] == frozen["snapshot_id"] and result["source_unchanged"] is True
    assert all(item["placement"]["translation_m"] == [1, 2, 3] for item in result["evidence"])
    assert state.verify_calls == 2 and state.hydrate_calls == 1 and state.closed == 1
    assert state.prepared[1]["instance_shapes"] == [(r["id"], r["shape"]) for r in rows if r["id"] in ids]
    assert result["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()


@pytest.mark.parametrize("ids", [[], ["root"], ["unknown"], ["part", "part"]])
def test_review_rejects_invalid_or_hierarchy_selection_before_native_work(tmp_path, review, ids):
    frozen, session, state, _ = review
    with pytest.raises(ValueError): cli.review_instances(frozen, ids, tmp_path / "review.png", session=session)
    assert state.verify_calls == state.hydrate_calls == 0


def test_missing_selected_row_never_claims_completed_review(tmp_path, review):
    frozen, session, state, _ = review
    state.missing = True
    with pytest.raises(ValueError): cli.review_instances(frozen, ["part"], tmp_path / "review.png", session=session)
    assert not state.renders


def test_post_render_drift_keeps_image_diagnostic_and_receipt_failed(tmp_path, review):
    frozen, _, state, _ = review
    state.drift = True
    source = tmp_path / "build.json"
    write_build_snapshot(source, frozen)
    output = _output(tmp_path)
    assert cli.main(["review", "--snapshot", str(source), "--instance", "part", "--out", str(output), "--worker"]) == 1
    assert (output / "review.png").exists() and not (output / "review.json").exists()
    assert state.closed == 1 and state.verify_calls == 2
    assert "PRIVATE_SOURCE_DRIFT_SENTINEL" not in (output / "WORKER_FAILURE.json").read_text()
