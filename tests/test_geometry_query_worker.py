"""Worker protocol and snapshot tests; native imports are replaced with fakes."""
import copy
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadclaw import geometry_query_worker as worker


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def request_file(tmp_path):
    source = tmp_path / "authored.step"
    source.write_bytes(b"frozen authored bytes; never parsed by a native library")
    request = {
        "schema": "cadclaw.solid_pair_job.v1", "pair": ["a", "b"],
        "operands": [{"instance_id": name, "role": "authored", "source_ref": "opaque:../not-a-path",
                      "resolved_path": str(source), "source_sha256": _digest(source), "transform": {}}
                     for name in ("a", "b")],
        "context": {}, "tolerances": {"linear_mm": 1e-6, "volume_mm3": 1e-9},
    }
    request["request_sha256"] = worker.request_digest(request)
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request), encoding="utf-8")
    return path, request, source


def _save(path, request, *, resign=True):
    if resign:
        request["request_sha256"] = worker.request_digest(request)
    path.write_text(json.dumps(request), encoding="utf-8")


def _query():
    return {"schema": "cadclaw.solid_pair_query.v1", "execution_status": "completed",
            "relation": "separated", "minimum_distance_mm": 2.0, "intersection_volume_mm3": 0.0,
            "witnesses": {"point_a_mm": [0, 0, 0], "point_b_mm": [2, 0, 0]},
            "tolerances": {"linear_mm": 1e-6, "volume_mm3": 1e-9}, "native_tolerance_floor_mm": 1e-7,
            "backend": {"name": "OCP", "version": "fake-unit-only", "authoritative": True},
            "scope": "single_valid_solids_in_shared_mm_frame", "stage": "complete", "error_code": None,
            "limitations": ["fake-unit-only"]}


def _fake_api(monkeypatch, *, kinds=("Solid",), on_load=None, on_place=None, on_query=None, query=None):
    calls = {"imports": [], "transforms": [], "queries": [], "validated": 0}
    answer = _query() if query is None else query
    class Context:
        def load(self, path):
            calls["imports"].append((path, path.read_bytes()))
            if on_load:
                on_load(path)
            return SimpleNamespace(vals=lambda: [SimpleNamespace(ShapeType=lambda kind=kind: kind) for kind in kinds])
        def validate(self):
            calls["validated"] += 1
    class Transform:
        @staticmethod
        def model_validate(value):
            calls["transforms"].append(copy.deepcopy(value))
            return value
    def place(imported, transform):
        if on_place:
            on_place(imported, transform)
        return imported
    def run_query(*shapes, **kwargs):
        calls["queries"].append((shapes, kwargs))
        if on_query:
            on_query()
        return answer
    monkeypatch.setattr(worker, "_load_geometry_api", lambda: SimpleNamespace(
        Context=Context, Transform=Transform, place=place, query=run_query))
    return calls, answer


def _failed(response, code, status="failed"):
    assert response["status"] == status
    assert response["error_code"] == code
    assert response["query"] is None
    assert set(response) == {"schema", "request_sha256", "pair", "status", "error_code", "query"}
    assert "DO_NOT_LOG_NATIVE_EXCEPTION" not in json.dumps(response, allow_nan=False)


def test_imports_only_verified_snapshots_and_preserves_primitive(request_file, monkeypatch, tmp_path):
    path, request, source = request_file
    before = source.read_bytes()
    calls, answer = _fake_api(monkeypatch)
    other_directory = tmp_path / "unrelated-cwd"
    other_directory.mkdir()
    monkeypatch.chdir(other_directory)
    response = worker.process_request(path)
    assert response["status"] == "returned" and response["error_code"] is None
    assert response["query"] is answer
    assert response["request_sha256"] == request["request_sha256"] and response["pair"] == ["a", "b"]
    assert calls["transforms"] == [{}, {}]  # Empty Transform is the declared identity.
    assert len(calls["imports"]) == 2 and calls["validated"] == 1
    for snapshot, contents in calls["imports"]:
        assert snapshot.is_absolute() and snapshot != source and contents == before
        assert not snapshot.exists()  # Owned immutable inputs are cleaned after completion.
    assert source.read_bytes() == before
    assert calls["queries"][0][1] == {"linear_tolerance_mm": 1e-6, "volume_tolerance_mm3": 1e-9}
    assert not list(path.parent.glob("solid-pair-inputs-*"))


def test_transform_identity_and_declared_values_are_not_reinterpreted(request_file, monkeypatch):
    path, request, _ = request_file
    transform = {"translate_mm": [1, 2, 3], "rotate_deg": [0, 90, 0], "scale": 2,
                 "source_origin_mm": [4, 5, 6]}
    request["operands"][1]["transform"] = transform
    _save(path, request)
    calls, _ = _fake_api(monkeypatch)
    assert worker.process_request(path)["status"] == "returned"
    assert calls["transforms"] == [{}, transform]


@pytest.mark.parametrize("kinds", [(), ("Solid", "Solid"), ("Solid", "Face"), ("Compound",), ("Face",)])
def test_complete_placed_object_list_rejects_unsupported_scope(request_file, monkeypatch, kinds):
    path, _, _ = request_file
    calls, _ = _fake_api(monkeypatch, kinds=kinds)
    _failed(worker.process_request(path), "unsupported_operand_scope", "unsupported")
    assert not calls["queries"]


def test_request_digest_binds_all_fields_before_native_import(request_file, monkeypatch):
    path, request, _ = request_file
    request["context"]["active_variant"] = "changed"
    _save(path, request, resign=False)
    monkeypatch.setattr(worker, "_load_geometry_api", lambda: pytest.fail("must reject before import"))
    _failed(worker.process_request(path), "request_digest_mismatch")


def test_relative_source_path_never_resolves_using_cwd(request_file, monkeypatch):
    path, request, _ = request_file
    request["operands"][0]["resolved_path"] = "authored.step"
    _save(path, request)
    monkeypatch.chdir(path.parent)
    _failed(worker.process_request(path), "invalid_source_path")


@pytest.mark.parametrize("transform", [
    {"translate_mm": [1, 2]}, {"rotate_deg": [0, True, 0]}, {"scale": 0},
    {"scale": -1}, {"scale": "nan"}, {"source_origin_mm": [0, "2", 0]}, {"unknown": 1},
])
def test_transform_validation_precedes_model_coercion(request_file, monkeypatch, transform):
    path, request, _ = request_file
    request["operands"][0]["transform"] = transform
    _save(path, request)
    monkeypatch.setattr(worker, "_load_geometry_api", lambda: pytest.fail("must reject before native import"))
    _failed(worker.process_request(path), "invalid_transform")


@pytest.mark.parametrize("invalid", [0, -1, True, "1e-6"])
def test_invalid_tolerance_is_rejected_before_native_import(request_file, invalid):
    path, request, _ = request_file
    request["tolerances"]["linear_mm"] = invalid
    _save(path, request)
    _failed(worker.process_request(path), "invalid_tolerance")


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_nonfinite_json_is_rejected_even_outside_tolerances(request_file, number):
    path, request, _ = request_file
    text = json.dumps(request).replace('"context": {}', '"context": {"value": ' + number + '}')
    path.write_text(text, encoding="utf-8")
    _failed(worker.process_request(path), "invalid_request")


def test_duplicate_json_keys_and_oversized_requests_are_rejected(request_file, monkeypatch):
    path, _, _ = request_file
    path.write_text('{"schema": "a", "schema": "b"}', encoding="utf-8")
    _failed(worker.process_request(path), "invalid_request")
    monkeypatch.setattr(worker, "MAX_JOB_JSON_BYTES", 8)
    _failed(worker.process_request(path), "request_too_large")


@pytest.mark.parametrize("when", ["initial", "copy", "import", "query"])
def test_source_drift_at_each_boundary_discards_query(request_file, monkeypatch, when):
    path, _, source = request_file
    change = lambda: source.write_bytes(b"changed source")
    if when == "initial":
        change()
    if when == "copy":
        original = worker._snapshot
        def changed_copy(*args):
            original(*args)
            change()
        monkeypatch.setattr(worker, "_snapshot", changed_copy)
    _fake_api(monkeypatch, on_load=(lambda _path: change()) if when == "import" else None,
              on_query=change if when == "query" else None)
    _failed(worker.process_request(path), "source_changed")


def test_snapshot_drift_is_rejected_even_when_original_stays_fixed(request_file, monkeypatch):
    path, _, source = request_file
    original = source.read_bytes()
    def corrupt(snapshot):
        snapshot.chmod(0o600)
        snapshot.write_bytes(b"changed snapshot")
    _fake_api(monkeypatch, on_load=corrupt)
    _failed(worker.process_request(path), "source_changed")
    assert source.read_bytes() == original


def test_context_source_and_spec_hashes_are_checked_through_completion(request_file, monkeypatch, tmp_path):
    path, request, _ = request_file
    spec = tmp_path / "spec.yaml"
    spec.write_bytes(b"frozen spec")
    request["context"] = {"spec_path": str(spec), "spec_sha256": _digest(spec),
                          "input_sha256": {str(spec): _digest(spec)}}
    _save(path, request)
    _fake_api(monkeypatch, on_query=lambda: spec.write_bytes(b"changed spec"))
    _failed(worker.process_request(path), "source_changed")


def test_missing_or_oversized_source_fails_closed(request_file, monkeypatch):
    path, _, source = request_file
    monkeypatch.setattr(worker, "MAX_SOURCE_BYTES", 4)
    _failed(worker.process_request(path), "source_too_large")
    source.unlink()
    _failed(worker.process_request(path), "source_unavailable")


def test_native_exception_text_is_never_returned(request_file, monkeypatch):
    path, _, _ = request_file
    def fail(_path):
        raise RuntimeError("DO_NOT_LOG_NATIVE_EXCEPTION")
    _fake_api(monkeypatch, on_load=fail)
    _failed(worker.process_request(path), "worker_failed")


def test_source_drift_overrides_native_exception_at_completion(request_file, monkeypatch):
    path, _, source = request_file
    def change_and_fail():
        source.write_bytes(b"changed during failed query")
        raise RuntimeError("DO_NOT_LOG_NATIVE_EXCEPTION")
    calls, _ = _fake_api(monkeypatch, on_query=change_and_fail)
    _failed(worker.process_request(path), "source_changed")
    assert len(calls["queries"]) == 1


def test_source_drift_overrides_unsupported_placement_at_completion(request_file, monkeypatch):
    path, _, source = request_file
    calls, _ = _fake_api(monkeypatch, kinds=("Compound",),
                         on_place=lambda *_: source.write_bytes(b"changed during unsupported placement"))
    _failed(worker.process_request(path), "source_changed")
    assert not calls["queries"]


def test_failed_primitive_is_returned_unchanged_in_successful_protocol(request_file, monkeypatch):
    path, _, _ = request_file
    answer = _query()
    answer.update(execution_status="failed", relation="unresolved", minimum_distance_mm=None,
                  intersection_volume_mm3=None, witnesses=None, error_code="boolean_not_done", stage="common_status")
    _fake_api(monkeypatch, query=answer)
    response = worker.process_request(path)
    assert response["status"] == "returned" and response["error_code"] is None
    assert response["query"] is answer


@pytest.mark.parametrize("answer", [{"schema": "wrong"}, {"schema": "cadclaw.solid_pair_query.v1", "value": math.nan}])
def test_invalid_or_nonfinite_query_never_publishes_metrics(request_file, monkeypatch, answer):
    path, _, _ = request_file
    _fake_api(monkeypatch, query=answer)
    result = worker.process_request(path)
    assert result["status"] == "failed" and result["query"] is None
    json.dumps(result, allow_nan=False)


def test_cli_publishes_atomic_bounded_result_without_output(request_file, monkeypatch, capsys):
    path, request, _ = request_file
    _fake_api(monkeypatch)
    result_path = path.parent / "result.json"
    assert worker.main([str(path), str(result_path)]) == 0
    result = json.loads(result_path.read_bytes())
    assert result["status"] == "returned" and result["request_sha256"] == request["request_sha256"]
    assert not list(path.parent.glob("solid-pair-result-*"))
    assert capsys.readouterr() == ("", "")
    before = result_path.read_bytes()
    assert worker.main([str(path), str(result_path)]) == 2
    assert result_path.read_bytes() == before
    assert worker.main(["--request", str(path), "--result", str(result_path)]) == 2


def test_result_size_limit_discards_large_query_atomically(request_file, monkeypatch):
    path, request, _ = request_file
    response = worker._response(request)
    response.update(status="returned", query={"oversized": "x" * 2048})
    monkeypatch.setattr(worker, "MAX_JOB_JSON_BYTES", 512)
    result = path.parent / "result.json"
    worker._write_response(result, response)
    assert result.stat().st_size <= 512
    _failed(json.loads(result.read_bytes()), "result_too_large")


def test_result_publication_never_overwrites_existing_receipt(request_file):
    path, request, _ = request_file
    result = path.parent / "existing.json"
    result.write_bytes(b"preserve receipt")
    with pytest.raises(FileExistsError):
        worker._write_response(result, worker._response(request))
    assert result.read_bytes() == b"preserve receipt"
    assert not list(path.parent.glob("solid-pair-result-*"))
