"""Serial, opt-in process supervision for explicitly selected solid pairs.

This module is stdlib-only: native import, placement and measurement occur in
one fresh fixed worker per pair. Deadlines do not cover an earlier assembly
build, and this is process isolation, not a memory limit or security sandbox.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from typing import Callable, Mapping

MAX_JOB_JSON_BYTES = 1024 * 1024
MAX_SELECTED_PAIRS = 32
_CODE = re.compile(r"[a-z][a-z0-9_]{0,95}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_QUERY_KEYS = {"schema", "execution_status", "relation", "minimum_distance_mm",
               "intersection_volume_mm3", "witnesses", "tolerances", "native_tolerance_floor_mm",
               "backend", "scope", "stage", "error_code", "limitations"}
_LIMITATIONS = ["build_and_planning_outside_worker_deadlines", "no_memory_bound",
                "mcp_transport_cancellation_unsupported", "cancellation_callback_must_return_promptly"]


def request_digest(payload: dict) -> str:
    """Digest canonical JSON excluding only the digest field itself."""
    value = {key: value for key, value in payload.items() if key != "request_sha256"}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=True, allow_nan=False).encode("utf-8")).hexdigest()


def _number(value, *, positive=False) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and (value > 0 if positive else value >= 0))


def _field(value, key):
    return value[key] if isinstance(value, Mapping) else getattr(value, key)


def _prepare(plan, config, source_snapshots, context):
    allowed = {"pairs", "linear_tolerance_mm", "volume_tolerance_mm3",
               "pair_timeout_seconds", "total_timeout_seconds"}
    if not isinstance(config, dict) or set(config) - allowed:
        raise ValueError("invalid_configuration")
    pairs = config.get("pairs")
    if not isinstance(pairs, list) or not 1 <= len(pairs) <= MAX_SELECTED_PAIRS:
        raise ValueError("invalid_configuration")
    settings = {"linear_tolerance_mm": 1e-6, "volume_tolerance_mm3": 1e-9,
                "pair_timeout_seconds": 30.0, "total_timeout_seconds": 60.0}
    for key, default in settings.items():
        value = config.get(key, default)
        if not _number(value, positive=True):
            raise ValueError("invalid_configuration")
        settings[key] = float(value)
    if settings["pair_timeout_seconds"] > 120 or settings["total_timeout_seconds"] > 300:
        raise ValueError("invalid_configuration")
    instances = _field(plan, "instances")
    by_id = {}
    for instance in instances:
        identity = _field(instance, "id")
        if not isinstance(identity, str) or not identity or identity in by_id:
            raise ValueError("invalid_plan")
        by_id[identity] = instance
    seen = set()
    for pair in pairs:
        if (not isinstance(pair, list) or len(pair) != 2
                or any(not isinstance(item, str) or item not in by_id for item in pair)
                or pair[0] == pair[1] or tuple(sorted(pair)) in seen):
            raise ValueError("invalid_configuration")
        seen.add(tuple(sorted(pair)))
    if not isinstance(source_snapshots, dict) or not isinstance(context, dict):
        raise ValueError("invalid_job_context")
    if any(not isinstance(path, str) or not Path(path).is_absolute() for path in source_snapshots):
        raise ValueError("invalid_job_context")
    snapshots = {str(Path(path).resolve()): digest for path, digest in source_snapshots.items()}
    requests = []
    for pair in pairs:
        operands = []
        for identity in pair:
            instance = by_id[identity]
            raw_path = _field(instance, "resolved_path")
            if not isinstance(raw_path, str) or not Path(raw_path).is_absolute():
                raise ValueError("invalid_plan")
            path = str(Path(raw_path).resolve())
            digest = snapshots.get(path)
            if not isinstance(digest, str) or not _SHA.fullmatch(digest):
                raise ValueError("missing_source_snapshot")
            role, source_ref = _field(instance, "role"), _field(instance, "source_ref")
            transform = _field(instance, "transform")
            if not isinstance(role, str) or not isinstance(source_ref, str) or not isinstance(transform, dict):
                raise ValueError("invalid_plan")
            operands.append({"instance_id": identity, "role": role, "source_ref": source_ref,
                             "resolved_path": path, "source_sha256": digest, "transform": transform})
        request = {"schema": "cadclaw.solid_pair_job.v1", "pair": list(pair), "operands": operands,
                   "context": context, "tolerances": {"linear_mm": settings["linear_tolerance_mm"],
                                                        "volume_mm3": settings["volume_tolerance_mm3"]}}
        request["request_sha256"] = request_digest(request)
        encoded = json.dumps(request, allow_nan=False).encode("utf-8")
        if len(encoded) > MAX_JOB_JSON_BYTES:
            raise ValueError("request_too_large")
        # Freeze caller-owned mutable structures before any process is started.
        requests.append(json.loads(encoded))
    return requests, settings


def _validate_query(query, request):
    if not isinstance(query, dict) or set(query) != _QUERY_KEYS:
        raise ValueError("invalid_worker_response")
    if (query["schema"] != "cadclaw.solid_pair_query.v1"
            or query["scope"] != "single_valid_solids_in_shared_mm_frame"
            or query["tolerances"] != request["tolerances"]):
        raise ValueError("invalid_worker_response")
    if (not isinstance(query["tolerances"], dict)
            or set(query["tolerances"]) != {"linear_mm", "volume_mm3"}
            or any(not _number(value, positive=True) for value in query["tolerances"].values())):
        raise ValueError("invalid_worker_response")
    backend = query["backend"]
    if (not isinstance(backend, dict) or set(backend) != {"name", "version", "authoritative"}
            or backend["name"] != "OCP" or backend["authoritative"] is not True
            or not (backend["version"] is None or isinstance(backend["version"], str)
                    and 0 < len(backend["version"]) <= 96)):
        raise ValueError("invalid_worker_response")
    if (not isinstance(query["stage"], str) or not _CODE.fullmatch(query["stage"])
            or not isinstance(query["limitations"], list) or not 1 <= len(query["limitations"]) <= 16
            or any(not isinstance(item, str) or not _CODE.fullmatch(item) for item in query["limitations"])):
        raise ValueError("invalid_worker_response")
    error = query["error_code"]
    if error is not None and (not isinstance(error, str) or not _CODE.fullmatch(error)):
        raise ValueError("invalid_worker_response")
    for key in ("minimum_distance_mm", "intersection_volume_mm3", "native_tolerance_floor_mm"):
        if query[key] is not None and not _number(query[key]):
            raise ValueError("invalid_worker_response")
    execution, relation = query["execution_status"], query["relation"]
    if execution not in {"completed", "failed", "unsupported", "unavailable"}:
        raise ValueError("invalid_worker_response")
    if relation not in {"separated", "touching_within_tolerance", "intersecting", "unresolved"}:
        raise ValueError("invalid_worker_response")
    gap, volume, witnesses = query["minimum_distance_mm"], query["intersection_volume_mm3"], query["witnesses"]
    if execution != "completed":
        if relation != "unresolved" or error is None or any(item is not None for item in (gap, volume, witnesses)):
            raise ValueError("invalid_worker_response")
        return
    if (gap is None or volume is None or query["native_tolerance_floor_mm"] is None
            or query["native_tolerance_floor_mm"] > request["tolerances"]["linear_mm"]
            or backend["version"] is None):
        raise ValueError("invalid_worker_response")
    linear, volume_limit = request["tolerances"]["linear_mm"], request["tolerances"]["volume_mm3"]
    if witnesses is not None:
        if not isinstance(witnesses, dict) or set(witnesses) != {"point_a_mm", "point_b_mm"}:
            raise ValueError("invalid_worker_response")
        for point in witnesses.values():
            if (not isinstance(point, list) or len(point) != 3
                    or any(not isinstance(value, (int, float)) or isinstance(value, bool)
                           or not math.isfinite(value) for value in point)):
                raise ValueError("invalid_worker_response")
        witness_gap = math.dist(witnesses["point_a_mm"], witnesses["point_b_mm"])
        if not math.isfinite(witness_gap) or abs(witness_gap - gap) > linear:
            raise ValueError("invalid_worker_response")
    if relation == "unresolved":
        if error is None:
            raise ValueError("invalid_worker_response")
    elif error is not None or query["stage"] != "complete":
        raise ValueError("invalid_worker_response")
    elif relation == "intersecting":
        if volume <= volume_limit or gap > linear:
            raise ValueError("invalid_worker_response")
    elif (volume != 0 or witnesses is None
          or (relation == "separated" and gap <= linear)
          or (relation == "touching_within_tolerance" and gap > linear)):
        raise ValueError("invalid_worker_response")


def _unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _read_response(path: Path, request: dict) -> dict:
    with path.open("rb") as handle:
        data = handle.read(MAX_JOB_JSON_BYTES + 1)
    if len(data) > MAX_JOB_JSON_BYTES:
        raise ValueError("worker_response_too_large")
    response = json.loads(data, object_pairs_hook=_unique_object,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite_json")))
    if (not isinstance(response, dict)
            or set(response) != {"schema", "request_sha256", "pair", "status", "error_code", "query"}
            or response["schema"] != "cadclaw.solid_pair_job_result.v1"
            or response["request_sha256"] != request["request_sha256"] or response["pair"] != request["pair"]
            or response["status"] not in {"returned", "failed", "unsupported"}):
        raise ValueError("invalid_worker_response")
    if response["status"] == "returned":
        if response["error_code"] is not None:
            raise ValueError("invalid_worker_response")
        _validate_query(response["query"], request)
    elif (response["query"] is not None or not isinstance(response["error_code"], str)
          or not _CODE.fullmatch(response["error_code"])):
        raise ValueError("invalid_worker_response")
    row = _row(request, response["status"], response["error_code"])
    row["query"] = response["query"]
    return row


def _process_options():
    options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
               "cwd": str(Path(__file__).resolve().parents[1]), "shell": False}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        options["start_new_session"] = True
    return options


def _start_worker(request_path: Path, result_path: Path):
    return subprocess.Popen([sys.executable, "-m", "cadclaw.geometry_query_worker",
                             str(request_path), str(result_path)], **_process_options())


@contextmanager
def _defer_launch_interrupt():
    """Retain Ctrl-C until the caller owns the newly launched process."""
    pending = [False]
    previous_handler = None
    def defer_interrupt(_signum, _frame):
        pending[0] = True
    try:
        previous_handler = signal.signal(signal.SIGINT, defer_interrupt)
    except ValueError:  # Non-main threads cannot receive Python KeyboardInterrupt.
        pass
    try:
        yield pending
    finally:
        if previous_handler is not None:
            signal.signal(signal.SIGINT, previous_handler)


def _stop_worker(process) -> bool:
    """Stop and reap only our owned process/session; never match process names."""
    previous_handler = None
    try:
        previous_handler = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except ValueError:  # Non-main threads cannot receive Python KeyboardInterrupt.
        pass
    try:
        return _reap_worker(process)
    except (Exception, KeyboardInterrupt):
        return False
    finally:
        if previous_handler is not None:
            signal.signal(signal.SIGINT, previous_handler)


def _reap_worker(process) -> bool:
    for force, grace in ((False, 0.2), (True, 1.0)):
        if process.poll() is not None:
            return True
        try:
            if os.name == "nt":
                process.kill() if force else process.terminate()
            else:
                os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        except OSError:
            pass  # Still attempt bounded wait and force-kill before reporting failure.
        try:
            process.wait(timeout=grace)
            return True
        except subprocess.TimeoutExpired:
            pass
    return process.poll() is not None


def _row(request, status, code):
    return {"pair": list(request["pair"]), "request_sha256": request["request_sha256"],
            "operands": deepcopy(request["operands"]), "status": status, "error_code": code, "query": None}


def _run_job(request, pair_timeout, total_deadline, cancel_requested):
    process = None
    directory = None
    cleanup_complete = True
    row, stop_reason = _row(request, "failed", "worker_start_failed"), None
    started = time.monotonic()
    pair_deadline = started + pair_timeout
    try:
        directory = tempfile.TemporaryDirectory(prefix="cadclaw-solid-pair-")
        request_path, result_path = Path(directory.name) / "request.json", Path(directory.name) / "result.json"
        request_path.write_text(json.dumps(request, allow_nan=False), encoding="utf-8")
        try:
            with _defer_launch_interrupt() as pending_interrupt:
                process = _start_worker(request_path, result_path)
            if pending_interrupt[0]:
                raise KeyboardInterrupt
            while True:
                if cancel_requested is not None and cancel_requested():
                    row, stop_reason = _row(request, "cancelled", "cancel_requested"), "cancelled"
                    break
                now = time.monotonic()
                if now >= min(pair_deadline, total_deadline):
                    code = "total_timeout" if now >= total_deadline else "pair_timeout"
                    row, stop_reason = _row(request, "timed_out", code), code
                    break
                returncode = process.poll()
                if returncode is not None:
                    if returncode != 0:
                        row = _row(request, "failed", "worker_crashed")
                    else:
                        try:
                            row = _read_response(result_path, request)
                        except Exception:
                            row = _row(request, "failed", "invalid_worker_response")
                    # Parsing/validation is inside the deadline too; a late
                    # success must not become an accepted geometry result.
                    now = time.monotonic()
                    if cancel_requested is not None and cancel_requested():
                        row, stop_reason = _row(request, "cancelled", "cancel_requested"), "cancelled"
                    elif now >= min(pair_deadline, total_deadline):
                        code = "total_timeout" if now >= total_deadline else "pair_timeout"
                        row, stop_reason = _row(request, "timed_out", code), code
                    break
                time.sleep(min(0.025, pair_deadline - now, total_deadline - now))
        except KeyboardInterrupt:
            row, stop_reason = _row(request, "cancelled", "keyboard_interrupt"), "cancelled"
        except Exception:
            row, stop_reason = _row(request, "failed", "worker_supervision_failed"), "supervision_failed"
        finally:
            if process is not None:
                try:
                    cleanup_complete = _stop_worker(process)
                except (Exception, KeyboardInterrupt):
                    cleanup_complete = False
    except KeyboardInterrupt:
        row, stop_reason = _row(request, "cancelled", "keyboard_interrupt"), "cancelled"
    except Exception:
        row, stop_reason = _row(request, "failed", "worker_supervision_failed"), "supervision_failed"
    finally:
        if directory is not None:
            try:
                directory.cleanup()
            except (Exception, KeyboardInterrupt):
                cleanup_complete = False
    if not cleanup_complete:
        row, stop_reason = _row(request, "failed", "worker_cleanup_failed"), "cleanup_failed"
    row["elapsed_seconds"] = max(0.0, time.monotonic() - started)
    return row, stop_reason, cleanup_complete


def run_selected_solid_pairs(plan, config, *, source_snapshots: dict[str, str], context: dict,
                             cancel_requested: Callable[[], bool] | None = None) -> dict:
    """Run at most 32 explicitly selected pairs; retain accepted partial results.

    Cancellation callbacks must be nonblocking. Ctrl-C is recorded as cancelled
    after cleanup. Worker time includes import, snapshot copy and native query;
    the preceding assembly build/planning is outside this supervisor's deadline.
    """
    meta = {"schema": "cadclaw.selected_solid_pair_queries.v1", "checked": False,
            "coverage_complete": False, "execution_complete": False, "counts": {key: 0 for key in
                ("requested", "returned", "qualified", "unresolved", "timed_out", "cancelled", "failed", "not_attempted")},
            "pair_results": [], "settings": {}, "limits": {"max_pairs": MAX_SELECTED_PAIRS,
                "max_job_json_bytes": MAX_JOB_JSON_BYTES, "memory_bound": False, "cleanup_grace_seconds": 1.2},
            "limitations": list(_LIMITATIONS), "context": None, "error_code": None, "cleanup_complete": True}
    try:
        requests, settings = _prepare(plan, config, source_snapshots, context)
    except Exception as exc:
        known = {"invalid_configuration", "invalid_plan", "invalid_job_context",
                 "missing_source_snapshot", "request_too_large"}
        meta["error_code"] = str(exc) if type(exc) is ValueError and str(exc) in known else "invalid_configuration"
        return meta
    meta["settings"] = settings
    meta["context"] = deepcopy(requests[0]["context"])
    meta["counts"]["requested"] = len(requests)
    deadline = time.monotonic() + settings["total_timeout_seconds"]
    stop_reason = None
    try:
        for request in requests:
            if stop_reason is None:
                try:
                    if cancel_requested is not None and cancel_requested():
                        stop_reason = "cancelled"
                    elif time.monotonic() >= deadline:
                        stop_reason = "total_timeout"
                except KeyboardInterrupt:
                    stop_reason = "cancelled"
                except Exception:
                    stop_reason = "cancellation_check_failed"
            if stop_reason is not None:
                meta["pair_results"].append(_row(request, "not_attempted", stop_reason))
                continue
            row, stop_reason, cleanup = _run_job(request, settings["pair_timeout_seconds"], deadline, cancel_requested)
            meta["cleanup_complete"] = meta["cleanup_complete"] and cleanup
            meta["pair_results"].append(row)
    except KeyboardInterrupt:
        # A signal between jobs must retain earlier accepted rows too.
        stop_reason = "cancelled"
        for request in requests[len(meta["pair_results"]):]:
            meta["pair_results"].append(_row(request, "not_attempted", stop_reason))
    counts = Counter()
    for row in meta["pair_results"]:
        if row["status"] == "returned":
            counts["returned"] += 1
            query = row["query"]
            if query["execution_status"] != "completed":
                counts["failed"] += 1
            else:
                counts["unresolved" if query["relation"] == "unresolved" else "qualified"] += 1
        elif row["status"] in {"failed", "unsupported"}:
            counts["failed"] += 1
        else:
            counts[row["status"]] += 1
    meta["counts"].update(counts)
    meta["execution_complete"] = counts["qualified"] + counts["unresolved"] == len(requests)
    meta["checked"] = counts["qualified"] == len(requests) and meta["cleanup_complete"]
    meta["coverage_complete"] = meta["checked"]
    meta["error_code"] = stop_reason or (None if meta["checked"] else "incomplete_pair_queries")
    return meta
