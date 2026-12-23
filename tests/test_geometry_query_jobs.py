"""Real stdlib child-process controls; no native geometry or source imports."""
from copy import deepcopy
import json
import math
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from cadclaw import geometry_query_jobs as jobs


def _inputs(tmp_path, pairs=None):
    instances = [{"id": name, "role": "authored", "source_ref": f"{name}.step",
                  "resolved_path": str((tmp_path / f"{name}.step").resolve()),
                  "transform": {"translate_mm": [0, 0, 0], "rotate_deg": [0, 0, 0],
                                "source_origin_mm": [0, 0, 0], "scale": 1}}
                 for name in ("a", "b", "c", "d")]
    return {"instances": instances}, {"pairs": pairs or [["a", "b"]]}, {
        item["resolved_path"]: "a" * 64 for item in instances}, {"assembly_id": "test"}


def _query(request, relation="separated", execution="completed"):
    result = {"schema": "cadclaw.solid_pair_query.v1", "execution_status": execution,
              "relation": relation, "minimum_distance_mm": 2.0, "intersection_volume_mm3": 0.0,
              "witnesses": {"point_a_mm": [0, 0, 0], "point_b_mm": [2, 0, 0]},
              "tolerances": request["tolerances"], "native_tolerance_floor_mm": 1e-7,
              "backend": {"name": "OCP", "version": "fake-only", "authoritative": True},
              "scope": "single_valid_solids_in_shared_mm_frame", "stage": "complete",
              "error_code": None, "limitations": ["static_pair_only_no_motion_or_physical_validation"]}
    if relation == "unresolved":
        result.update(stage="classification", error_code="contact_not_confirmed")
    if execution != "completed":
        result.update(relation="unresolved", stage="distance_perform", error_code="distance_perform_failed",
                      minimum_distance_mm=None, intersection_volume_mm3=None, witnesses=None)
    return result


CHILD = r'''
import json, pathlib, sys, time
request = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))
options = json.loads(sys.argv[3])
mode = options.get('mode', 'return')
if mode == 'hang':
    time.sleep(60)
if mode == 'crash':
    sys.exit(7)
if mode == 'malformed':
    pathlib.Path(sys.argv[2]).write_text('{bad json', encoding='utf-8')
    sys.exit(0)
if mode == 'oversized':
    pathlib.Path(sys.argv[2]).write_bytes(b'x' * (1024 * 1024 + 1))
    sys.exit(0)
if options.get('delay'):
    time.sleep(options['delay'])
response = options['response']
pathlib.Path(sys.argv[2]).write_text(json.dumps(response, allow_nan=True), encoding='utf-8')
'''


def _fake_workers(monkeypatch, modes=None, mutate=None):
    processes, requests, directories = [], [], []
    modes = modes or [{}]

    def start(request_path, result_path):
        request = json.loads(request_path.read_text(encoding="utf-8"))
        requests.append(request)
        directories.append(request_path.parent)
        options = deepcopy(modes[min(len(processes), len(modes) - 1)])
        query = _query(request, options.pop("relation", "separated"), options.pop("execution", "completed"))
        response = {"schema": "cadclaw.solid_pair_job_result.v1", "request_sha256": request["request_sha256"],
                    "pair": request["pair"], "status": "returned", "error_code": None, "query": query}
        if mutate:
            mutate(response)
        options["response"] = response
        process = subprocess.Popen([sys.executable, "-c", CHILD, str(request_path), str(result_path),
                                    json.dumps(options)], **jobs._process_options())
        processes.append(process)
        return process

    monkeypatch.setattr(jobs, "_start_worker", start)
    return processes, requests, directories


def _run(tmp_path, config=None, pairs=None, **kwargs):
    plan, base, snapshots, context = _inputs(tmp_path, pairs)
    base.update(config or {})
    return jobs.run_selected_solid_pairs(plan, base, source_snapshots=snapshots, context=context, **kwargs)


def _reaped(processes, directories):
    assert processes and all(process.poll() is not None for process in processes)
    assert all(not path.exists() for path in directories)


def test_request_digest_is_canonical_and_excludes_only_itself():
    left = {"b": [1, 2], "a": "text", "request_sha256": "ignored"}
    assert jobs.request_digest(left) == jobs.request_digest({"a": "text", "b": [1, 2]})
    assert jobs.request_digest(left) != jobs.request_digest({"a": "text", "b": [2, 1]})


def test_real_workers_return_bound_results_and_no_native_parent_work(monkeypatch, tmp_path):
    processes, requests, directories = _fake_workers(monkeypatch)
    result = _run(tmp_path, pairs=[["a", "b"], ["c", "d"]])
    assert result["checked"] and result["coverage_complete"] and result["execution_complete"]
    assert result["counts"]["qualified"] == result["counts"]["returned"] == result["counts"]["requested"] == 2
    for request in requests:
        assert request["request_sha256"] == jobs.request_digest(request)
        assert all(Path(item["resolved_path"]).is_absolute() for item in request["operands"])
        assert all(item["source_sha256"] == "a" * 64 for item in request["operands"])
    assert result["limits"]["memory_bound"] is False
    _reaped(processes, directories)
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("config", [
    {"pairs": []}, {"pairs": [["a", "a"]]}, {"pairs": [["a", "missing"]]},
    {"pairs": [["a", "b"], ["b", "a"]]}, {"pairs": [["a", "b"]] * 33},
    {"pairs": ["ab"]}, {"command": "not_allowed"},
    *[{"pair_timeout_seconds": value} for value in (0, -1, 121, True, math.nan, math.inf, "30")],
    *[{"total_timeout_seconds": value} for value in (0, 301, math.inf)],
    *[{"linear_tolerance_mm": value} for value in (0, math.nan, True)],
    {"volume_tolerance_mm3": -1},
])
def test_invalid_config_launches_no_worker(monkeypatch, tmp_path, config):
    monkeypatch.setattr(jobs, "_start_worker", lambda *args: pytest.fail("must not launch"))
    result = _run(tmp_path, config)
    assert not result["checked"] and result["error_code"] == "invalid_configuration"
    assert not result["pair_results"]


def test_missing_snapshot_and_oversized_context_launch_no_worker(monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "_start_worker", lambda *args: pytest.fail("must not launch"))
    plan, config, snapshots, context = _inputs(tmp_path)
    missing = jobs.run_selected_solid_pairs(plan, config, source_snapshots={}, context=context)
    assert missing["error_code"] == "missing_source_snapshot"
    context["huge"] = "x" * jobs.MAX_JOB_JSON_BYTES
    oversized = jobs.run_selected_solid_pairs(plan, config, source_snapshots=snapshots, context=context)
    assert oversized["error_code"] == "request_too_large"


@pytest.mark.parametrize("mode,code", [("crash", "worker_crashed"), ("malformed", "invalid_worker_response"),
                                       ("oversized", "invalid_worker_response")])
def test_real_crash_or_bad_output_is_failed_and_reaped(monkeypatch, tmp_path, mode, code):
    processes, _, directories = _fake_workers(monkeypatch, [{"mode": mode}])
    result = _run(tmp_path)
    assert result["counts"]["failed"] == 1 and not result["checked"]
    assert result["pair_results"][0]["error_code"] == code
    _reaped(processes, directories)


def test_real_pair_timeout_preserves_prior_pair_and_leaves_tail_unattempted(monkeypatch, tmp_path):
    processes, _, directories = _fake_workers(monkeypatch, [{}, {"mode": "hang"}])
    result = _run(tmp_path, {"pair_timeout_seconds": 2.0}, pairs=[["a", "b"], ["a", "c"], ["a", "d"]])
    assert result["counts"]["qualified"] == result["counts"]["timed_out"] == result["counts"]["not_attempted"] == 1
    assert result["pair_results"][1]["error_code"] == "pair_timeout"
    assert not result["checked"] and not result["execution_complete"]
    _reaped(processes, directories)


def test_total_deadline_stops_hung_child(monkeypatch, tmp_path):
    processes, _, directories = _fake_workers(monkeypatch, [{"mode": "hang"}])
    result = _run(tmp_path, {"pair_timeout_seconds": 2, "total_timeout_seconds": 0.2})
    assert result["counts"]["timed_out"] == 1
    assert result["pair_results"][0]["error_code"] == "total_timeout"
    _reaped(processes, directories)


def test_late_response_validation_cannot_accept_success(monkeypatch, tmp_path):
    processes, _, directories = _fake_workers(monkeypatch)
    original = jobs._read_response
    real_monotonic, real_sleep = time.monotonic, time.sleep
    offset = [0.0]
    # Isolate the virtual clock to this module; subprocess and pytest retain real time.
    monkeypatch.setattr(jobs, "time", SimpleNamespace(
        monotonic=lambda: real_monotonic() + offset[0], sleep=real_sleep))
    reads = []
    def slow_read(*args):
        result = original(*args)
        reads.append(True)
        offset[0] += 31.0
        return result
    monkeypatch.setattr(jobs, "_read_response", slow_read)
    result = _run(tmp_path, {"pair_timeout_seconds": 30.0})
    assert reads == [True]
    assert result["counts"]["timed_out"] == 1 and result["counts"]["qualified"] == 0
    assert result["pair_results"][0]["error_code"] == "pair_timeout"
    _reaped(processes, directories)


@pytest.mark.parametrize("interrupt", [False, True, "exception"])
def test_cancel_interrupt_and_callback_error_reap_owned_child(monkeypatch, tmp_path, interrupt):
    processes, _, directories = _fake_workers(monkeypatch, [{"mode": "hang"}])
    def cancel():
        if not processes:
            return False
        if interrupt is True:
            raise KeyboardInterrupt
        if interrupt == "exception":
            raise RuntimeError("PRIVATE_NATIVE_SENTINEL")
        return True
    result = _run(tmp_path, pairs=[["a", "b"], ["a", "c"]], cancel_requested=cancel)
    assert result["counts"]["not_attempted"] == 1
    assert result["counts"]["failed" if interrupt == "exception" else "cancelled"] == 1
    assert not result["checked"] and result["cleanup_complete"]
    assert "PRIVATE_NATIVE_SENTINEL" not in json.dumps(result)
    _reaped(processes, directories)


def test_cancel_before_dispatch_leaves_all_unattempted(monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "_start_worker", lambda *args: pytest.fail("must not launch"))
    result = _run(tmp_path, cancel_requested=lambda: True)
    assert result["counts"]["not_attempted"] == 1 and result["counts"]["cancelled"] == 0
    assert result["error_code"] == "cancelled"


@pytest.mark.parametrize("options,count,execution_complete", [
    ({"relation": "unresolved"}, "unresolved", True), ({"execution": "failed"}, "failed", False)])
def test_returned_does_not_imply_qualified(monkeypatch, tmp_path, options, count, execution_complete):
    processes, _, directories = _fake_workers(monkeypatch, [options])
    result = _run(tmp_path)
    assert result["counts"]["returned"] == result["counts"][count] == 1
    assert not result["checked"] and not result["coverage_complete"]
    assert result["execution_complete"] is execution_complete
    _reaped(processes, directories)


@pytest.mark.parametrize("mutation", [
    lambda row: row.update(request_sha256="b" * 64),
    lambda row: row.update(pair=["b", "a"]),
    lambda row: row["query"].update(minimum_distance_mm=math.nan),
    lambda row: row["query"].update(intersection_volume_mm3=-1),
    lambda row: row["query"]["backend"].update(name="NVIDIA"),
    lambda row: row["query"].update(relation="intersecting"),
    lambda row: row["query"].update(error_code="PRIVATE NATIVE TEXT"),
])
def test_identity_nonfinite_and_inconsistent_responses_are_rejected(monkeypatch, tmp_path, mutation):
    processes, _, directories = _fake_workers(monkeypatch, mutate=mutation)
    result = _run(tmp_path)
    assert result["counts"]["failed"] == 1 and result["counts"]["returned"] == 0
    assert result["pair_results"][0]["error_code"] == "invalid_worker_response"
    _reaped(processes, directories)



def test_trusted_provenance_survives_success_timeout_and_unattempted_rows(monkeypatch, tmp_path):
    processes, requests, directories = _fake_workers(monkeypatch, [{}, {"mode": "hang"}])
    result = _run(tmp_path, {"pair_timeout_seconds": 2.0}, pairs=[["a", "b"], ["a", "c"], ["a", "d"]])
    assert result["context"] == {"assembly_id": "test"}
    assert result["limits"]["cleanup_grace_seconds"] == 1.2
    assert len(result["pair_results"]) == 3
    for row in result["pair_results"]:
        assert [item["instance_id"] for item in row["operands"]] == row["pair"]
        assert all(item["source_sha256"] == "a" * 64 and item["transform"]["scale"] == 1
                   for item in row["operands"])
    _reaped(processes, directories)


@pytest.mark.parametrize("raises", [False, True])
def test_cleanup_failure_is_not_reported_complete(monkeypatch, tmp_path, raises):
    processes, _, directories = _fake_workers(monkeypatch)
    real_stop = jobs._stop_worker
    def failed_stop(process):
        assert real_stop(process)  # Real test process is always reaped, even under injected failure.
        if raises:
            raise RuntimeError("PRIVATE_NATIVE_SENTINEL")
        return False
    monkeypatch.setattr(jobs, "_stop_worker", failed_stop)
    result = _run(tmp_path, pairs=[["a", "b"], ["a", "c"]])
    assert not result["cleanup_complete"] and not result["checked"]
    assert result["counts"]["failed"] == result["counts"]["not_attempted"] == 1
    assert result["pair_results"][0]["error_code"] == "worker_cleanup_failed"
    assert "PRIVATE_NATIVE_SENTINEL" not in json.dumps(result)
    _reaped(processes, directories)


@pytest.mark.parametrize("relative_target", ["operand", "snapshot"])
def test_relative_source_paths_are_rejected_before_launch(monkeypatch, tmp_path, relative_target):
    monkeypatch.setattr(jobs, "_start_worker", lambda *args: pytest.fail("must not launch"))
    plan, config, snapshots, context = _inputs(tmp_path)
    if relative_target == "operand":
        plan["instances"][0]["resolved_path"] = "a.step"
    else:
        snapshots["a.step"] = "a" * 64
    result = jobs.run_selected_solid_pairs(plan, config, source_snapshots=snapshots, context=context)
    assert result["error_code"] == ("invalid_plan" if relative_target == "operand" else "invalid_job_context")
    assert not result["checked"] and not result["pair_results"]


def test_interrupt_during_launch_retains_ownership_and_reaps_child(monkeypatch, tmp_path):
    processes, _, directories = _fake_workers(monkeypatch, [{"mode": "hang"}])
    launch = jobs._start_worker
    original_handler = signal.getsignal(signal.SIGINT)
    def interrupting_launch(*args):
        process = launch(*args)
        signal.raise_signal(signal.SIGINT)  # After spawn, before the caller owns the Popen object.
        return process
    monkeypatch.setattr(jobs, "_start_worker", interrupting_launch)
    try:
        result = _run(tmp_path, pairs=[["a", "b"], ["a", "c"]])
        assert result["counts"]["cancelled"] == result["counts"]["not_attempted"] == 1
        assert result["pair_results"][0]["error_code"] == "keyboard_interrupt"
        assert result["cleanup_complete"] and not result["checked"]
        assert signal.getsignal(signal.SIGINT) == original_handler
        _reaped(processes, directories)
    finally:
        # A failing regression control must not leave its fake sleeping child running.
        for process in processes:
            jobs._stop_worker(process)


def test_temporary_directory_cleanup_failure_is_reported(monkeypatch, tmp_path):
    processes, _, directories = _fake_workers(monkeypatch)
    real_directory = jobs.tempfile.TemporaryDirectory
    class FailingCleanup(real_directory):
        def cleanup(self):
            super().cleanup()  # The control does not actually leak a temporary directory.
            raise OSError("PRIVATE_NATIVE_SENTINEL")
    monkeypatch.setattr(jobs.tempfile, "TemporaryDirectory", FailingCleanup)
    result = _run(tmp_path, pairs=[["a", "b"], ["a", "c"]])
    assert not result["cleanup_complete"] and not result["checked"]
    assert result["counts"]["failed"] == result["counts"]["not_attempted"] == 1
    assert result["pair_results"][0]["error_code"] == "worker_cleanup_failed"
    assert "PRIVATE_NATIVE_SENTINEL" not in json.dumps(result)
    _reaped(processes, directories)
