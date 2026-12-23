"""Private-process entry point for one bounded, authored STEP pair query.

Only this worker imports and places native geometry. Request/result JSON is
bounded to 1 MiB, and each source/dependency file to 256 MiB. These are input
bounds, not a process memory sandbox; the supervisor owns timeouts/termination.
No paths, native exceptions, request contents or tracebacks are printed.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from types import SimpleNamespace

from .geometry_query_jobs import MAX_JOB_JSON_BYTES, request_digest


MAX_SOURCE_BYTES = 256 * 1024 * 1024
MAX_CONTEXT_FILES = 4096
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_REQUEST_KEYS = {"schema", "pair", "operands", "context", "tolerances", "request_sha256"}
_OPERAND_KEYS = {"instance_id", "role", "source_ref", "resolved_path", "source_sha256", "transform"}


class _Rejected(Exception):
    def __init__(self, code, status="failed"):
        self.code, self.status = code, status


def _load_geometry_api():
    from .assembly_compiler import SourceGeometryContext, _apply_transform
    from .assembly_spec import Transform
    from .geometry_queries import query_solid_pair

    return SimpleNamespace(Context=SourceGeometryContext, Transform=Transform,
                           place=_apply_transform, query=query_solid_pair)


def _finite_number(value, *, positive=False):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value) and (not positive or value > 0)
    except (ValueError, OverflowError):
        return False


def _finite_json(value, depth=0):
    if depth > 64:
        raise _Rejected("invalid_request")
    if isinstance(value, dict):
        for item in value.values():
            _finite_json(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _finite_json(item, depth + 1)
    elif type(value) in (int, float) and not _finite_number(value):
        raise _Rejected("invalid_request")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _Rejected("invalid_request")
        result[key] = value
    return result


def _reject_constant(_value):
    raise _Rejected("invalid_request")


def _read_request(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_JOB_JSON_BYTES + 1)
    if len(data) > MAX_JOB_JSON_BYTES:
        raise _Rejected("request_too_large")
    try:
        value = json.loads(data, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        _finite_json(value)
    except _Rejected:
        raise
    except Exception:
        raise _Rejected("invalid_request") from None
    return value


def _absolute_path(value):
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise _Rejected("invalid_source_path")
    # Do not resolve source_ref or reinterpret a relative path against the cwd.
    return Path(value)


def _digest_string(value):
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _validate_transform(value):
    if not isinstance(value, dict) or set(value) - {"translate_mm", "rotate_deg", "scale", "source_origin_mm"}:
        raise _Rejected("invalid_transform")
    for name in ("translate_mm", "rotate_deg", "source_origin_mm"):
        vector = value.get(name, [0, 0, 0])
        if not isinstance(vector, list) or len(vector) != 3 or not all(_finite_number(x) for x in vector):
            raise _Rejected("invalid_transform")
    if not _finite_number(value.get("scale", 1), positive=True):
        raise _Rejected("invalid_transform")


def _validate_request(request):
    if not isinstance(request, dict) or set(request) != _REQUEST_KEYS:
        raise _Rejected("invalid_request")
    if request["schema"] != "cadclaw.solid_pair_job.v1":
        raise _Rejected("invalid_request")
    pair, operands, context = request["pair"], request["operands"], request["context"]
    if (not isinstance(pair, list) or len(pair) != 2
            or not all(isinstance(x, str) and x and len(x) <= 4096 for x in pair)
            or pair[0] == pair[1] or not isinstance(operands, list) or len(operands) != 2
            or not isinstance(context, dict)):
        raise _Rejected("invalid_request")
    if not _digest_string(request["request_sha256"]) or request_digest(request) != request["request_sha256"]:
        raise _Rejected("request_digest_mismatch")
    tolerances = request["tolerances"]
    if (not isinstance(tolerances, dict) or set(tolerances) != {"linear_mm", "volume_mm3"}
            or not all(_finite_number(value, positive=True) for value in tolerances.values())):
        raise _Rejected("invalid_tolerance")
    sources = []
    for index, operand in enumerate(operands):
        if (not isinstance(operand, dict) or set(operand) != _OPERAND_KEYS
                or operand["instance_id"] != pair[index]
                or not all(isinstance(operand[name], str) for name in ("role", "source_ref"))
                or not _digest_string(operand["source_sha256"])):
            raise _Rejected("invalid_request")
        _validate_transform(operand["transform"])
        sources.append((_absolute_path(operand["resolved_path"]), operand["source_sha256"]))
    dependency_map = context.get("input_sha256", {})
    if not isinstance(dependency_map, dict) or len(dependency_map) > MAX_CONTEXT_FILES:
        raise _Rejected("invalid_context")
    dependencies = []
    for path, digest in dependency_map.items():
        if not _digest_string(digest):
            raise _Rejected("invalid_context")
        dependencies.append((_absolute_path(path), digest))
    if "spec_path" in context or "spec_sha256" in context:
        if not _digest_string(context.get("spec_sha256")):
            raise _Rejected("invalid_context")
        dependencies.append((_absolute_path(context.get("spec_path")), context["spec_sha256"]))
    return sources, dependencies


def _hash_file(path):
    digest, count = hashlib.sha256(), 0
    try:
        with path.open("rb") as source:
            if os.fstat(source.fileno()).st_size > MAX_SOURCE_BYTES:
                raise _Rejected("source_too_large")
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                count += len(chunk)
                if count > MAX_SOURCE_BYTES:
                    raise _Rejected("source_too_large")
                digest.update(chunk)
    except _Rejected:
        raise
    except Exception:
        raise _Rejected("source_unavailable") from None
    return digest.hexdigest()


def _check_files(files):
    for path, expected in files:
        if _hash_file(path) != expected:
            raise _Rejected("source_changed")


def _snapshot(source, target, expected):
    digest, count = hashlib.sha256(), 0
    try:
        with source.open("rb") as incoming, target.open("xb") as outgoing:
            for chunk in iter(lambda: incoming.read(1024 * 1024), b""):
                count += len(chunk)
                if count > MAX_SOURCE_BYTES:
                    raise _Rejected("source_too_large")
                digest.update(chunk)
                outgoing.write(chunk)
        if digest.hexdigest() != expected:
            raise _Rejected("source_changed")
        target.chmod(stat.S_IRUSR)
    except _Rejected:
        raise
    except Exception:
        raise _Rejected("snapshot_failed") from None


def _execute(request, sources, dependencies, temp_parent):
    originals = sources + dependencies
    _check_files(originals)
    with tempfile.TemporaryDirectory(prefix="solid-pair-inputs-", dir=temp_parent) as directory:
        snapshots = [(Path(directory) / f"operand-{i}.step", digest) for i, (_, digest) in enumerate(sources)]
        try:
            for (source, expected), (target, _) in zip(sources, snapshots):
                _check_files(originals)
                _snapshot(source, target, expected)
                _check_files(originals + [(target, expected)])
            api = _load_geometry_api()
            context = api.Context()
            shapes = []
            for operand, (snapshot, _) in zip(request["operands"], snapshots):
                _check_files(originals + snapshots)
                imported = context.load(snapshot)
                _check_files(originals + snapshots)
                transform = api.Transform.model_validate(operand["transform"])
                placed = api.place(imported, transform)
                values = list(placed.vals())
                if len(values) != 1 or values[0].ShapeType() != "Solid":
                    raise _Rejected("unsupported_operand_scope", "unsupported")
                shapes.append(values[0])
            _check_files(originals + snapshots)
            query = api.query(*shapes, linear_tolerance_mm=request["tolerances"]["linear_mm"],
                              volume_tolerance_mm3=request["tolerances"]["volume_mm3"])
            _check_files(originals + snapshots)
            context.validate()
            return query
        finally:
            # Only owned snapshot files become writable again for temp cleanup.
            for path, _ in snapshots:
                if path.exists():
                    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def _response(request=None):
    request = request if isinstance(request, dict) else {}
    pair = request.get("pair")
    return {"schema": "cadclaw.solid_pair_job_result.v1",
            "request_sha256": request.get("request_sha256") if _digest_string(request.get("request_sha256")) else None,
            "pair": pair if isinstance(pair, list) and len(pair) == 2 and all(isinstance(x, str) for x in pair) else None,
            "status": "failed", "error_code": None, "query": None}


def process_request(request_path):
    """Return a redacted protocol envelope; does not print native error text."""
    request, response, originals = None, _response(), []
    try:
        path = _absolute_path(str(request_path))
        request = _read_request(path)
        response = _response(request)
        sources, dependencies = _validate_request(request)
        originals = sources + dependencies
        query = _execute(request, sources, dependencies, path.parent)
        if not isinstance(query, dict) or query.get("schema") != "cadclaw.solid_pair_query.v1":
            raise _Rejected("invalid_query_result")
        # Never rewrite primitive statuses, tolerances, limitations or evidence.
        json.dumps(query, allow_nan=False)
        _check_files(originals)
        response.update(status="returned", query=query)
    except _Rejected as exc:
        response.update(status=exc.status, error_code=exc.code, query=None)
    except Exception:
        response.update(status="failed", error_code="worker_failed", query=None)
    # Recheck originals on failed/unsupported paths too; never hide source drift.
    if originals:
        try:
            _check_files(originals)
        except _Rejected as exc:
            response.update(status="failed", error_code=exc.code, query=None)
    return response


def _write_response(path, response):
    data = json.dumps(response, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")
    if len(data) > MAX_JOB_JSON_BYTES:
        response = {**response, "status": "failed", "error_code": "result_too_large", "query": None}
        data = json.dumps(response, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")
    if len(data) > MAX_JOB_JSON_BYTES:
        raise _Rejected("result_too_large")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix="solid-pair-result-", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        # Atomic publication without replacing any existing receipt.
        os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        return 2
    try:
        request_path, result_path = (_absolute_path(value) for value in args)
        if result_path.exists() or request_path == result_path:
            return 2
        _write_response(result_path, process_request(request_path))
        return 0
    except Exception:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
