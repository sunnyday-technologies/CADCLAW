"""Run the complete CADCLAW software suite with auditable admission controls.

This driver is intended for a disposable checkout.  It prepares only synthetic
software-control STEP fixtures, runs pytest once over every tracked test module,
and retains collection, JUnit, log, coverage, timeout, and skip evidence.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

from windows_job import CREATE_SUSPENDED, WindowsKillOnCloseJob


DEFAULT_TIMEOUT_SECONDS = 2_400
MARB_SKIP_REASON = (
    "MARB benchmark content lives in the separate (firewalled) MARB repo; "
    "skipping benchmark-script tests when that content is absent."
)
ALLOWED_PARENT_ENVIRONMENT_NAMES = frozenset(
    {
        "CI",
        "COLORTERM",
        "COMSPEC",
        "DISPLAY",
        "DYLD_LIBRARY_PATH",
        "GALLIUM_DRIVER",
        "GITHUB_ACTIONS",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LD_LIBRARY_PATH",
        "LIBGL_ALWAYS_SOFTWARE",
        "MESA_GL_VERSION_OVERRIDE",
        "MKL_NUM_THREADS",
        "NO_COLOR",
        "NUMBER_OF_PROCESSORS",
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "OS",
        "PATH",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_IDENTIFIER",
        "QT_PLUGIN_PATH",
        "QT_QPA_PLATFORM",
        "RUNNER_ARCH",
        "RUNNER_OS",
        "SYSTEMROOT",
        "TERM",
        "TZ",
        "WAYLAND_DISPLAY",
        "WINDIR",
        "XAUTHORITY",
    }
)
MARB_SKIP_NODES = frozenset(
    {
        "tests.test_m3_benchmark_scripts.TestM3BenchmarkScripts::"
        "test_benchmark_yaml_loads",
        "tests.test_m3_benchmark_scripts.TestM3BenchmarkScripts::"
        "test_score_report_hard_fails_on_missing_source",
        "tests.test_m3_benchmark_scripts.TestM3BenchmarkScripts::"
        "test_score_report_warns_without_hard_fail",
    }
)
OPENUSD_SKIP_REASON = "optional OpenUSD runtime required"
OPENUSD_SKIP_NODES = frozenset(
    {
        "tests.test_usd_project::"
        "test_roundtrip_preserves_metadata_hierarchy_instances_and_metre_units",
        "tests.test_usd_project::"
        "test_reader_uses_edited_actual_transform_and_internal_reference",
        "tests.test_usd_project::test_existing_project_is_never_overwritten",
        *(
            f"tests.test_usd_project::test_tampered_scene_is_rejected[{kind}]"
            for kind in (
                "scale",
                "shear",
                "reflection",
                "perspective",
                "reset",
                "animation",
                "unit",
                "up_axis",
                "duplicate",
                "override",
                "definition_transform",
                "unknown_prim",
            )
        ),
        *(
            "tests.test_usd_project::"
            f"test_external_composition_rejected_before_stage_open[{kind}]"
            for kind in ("sublayer", "reference", "payload")
        ),
    }
)
SKIP_SETS = {
    "openusd": frozenset((node, OPENUSD_SKIP_REASON) for node in OPENUSD_SKIP_NODES)
}


@dataclass(frozen=True)
class SanitizedEnvironment:
    values: dict[str, str]
    withheld_variable_count: int
    inherited_variable_count: int
    unapproved_parent_values_forwarded: int

    def attestation(self) -> dict[str, object]:
        return {
            "policy": "explicit-allowlist-v1",
            "inherited_parent_variable_count": self.inherited_variable_count,
            "withheld_parent_variable_count": self.withheld_variable_count,
            "policy_violation_count": self.unapproved_parent_values_forwarded,
            "retained_child_output": "metadata-only",
        }


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sanitized_environment(temp_root: Path | None = None) -> SanitizedEnvironment:
    """Build a child environment from an exact, non-credential allowlist."""
    inherited_names = {
        name for name in ALLOWED_PARENT_ENVIRONMENT_NAMES if name in os.environ
    }
    child = {name: os.environ[name] for name in inherited_names}
    withheld_names = set(os.environ) - inherited_names
    child.update(
        {
            "CADCLAW_TEST_OFFLINE": "1",
            "NO_COLOR": "1",
            "PIP_NO_INDEX": "1",
            "PYTHONHASHSEED": "0",
            "PYTHONIOENCODING": "utf-8",
            "UV_OFFLINE": "1",
        }
    )
    if temp_root is not None:
        temp_root.mkdir(parents=True, exist_ok=True)
        owned_directories = {
            "TMP": temp_root / "tmp",
            "TEMP": temp_root / "tmp",
            "TMPDIR": temp_root / "tmp",
            "HOME": temp_root / "home",
            "USERPROFILE": temp_root / "home",
            "APPDATA": temp_root / "config" / "roaming",
            "LOCALAPPDATA": temp_root / "config" / "local",
            "XDG_CACHE_HOME": temp_root / "cache",
            "XDG_CONFIG_HOME": temp_root / "config",
            "XDG_DATA_HOME": temp_root / "data",
            "MPLCONFIGDIR": temp_root / "matplotlib",
        }
        for name, directory in owned_directories.items():
            directory.mkdir(parents=True, exist_ok=True)
            child[name] = str(directory)
    unapproved = inherited_names - ALLOWED_PARENT_ENVIRONMENT_NAMES
    if unapproved:
        raise RuntimeError("child environment admitted an unapproved parent variable")
    return SanitizedEnvironment(
        values=child,
        withheld_variable_count=len(withheld_names),
        inherited_variable_count=len(inherited_names),
        unapproved_parent_values_forwarded=len(unapproved),
    )


_ASSEMBLY_FIELDS = {
    "trial": {"original", "attempt", "outside", "repeat", "timeout", "lint"},
    "stage": {"start", "lint", "smoke", "test", "regression", "review", "complete", "worker"},
    "status": {"pass", "fail", "inconclusive", "error"},
    "worker": {"completed", "failed", "timed_out", "cleanup_failed", "cancelled"},
    "return": {"None", "0", "1", "2", "3", "-9", "-11", "3221225477", "3221225495"},
    "error": {"none", "worker_launch_or_wait_failed"},
    "reason": {
        "none", "invalid_worker_receipt", "timed_out", "cleanup_failed", "failed", "cancelled",
        "compiler_capture_incomplete", "incomplete_comparison", "invalid_or_incomplete_export",
        "source_mismatch", "source_changed_after_capture", "ambiguous_export_identity",
        "export_mismatch", "invalid_assembly_or_placement", "plan_digest_mismatch",
        "stale_or_oversized_input", "yaml_alias", "unconfined_input", "FileNotFoundError",
        "OSError", "PermissionError", "RuntimeError", "KeyError", "TypeError", "ValueError",
        "ValidationError", "MemoryError", "ImportError", "ModuleNotFoundError",
    },
}


def _assembly_evidence(case: ET.Element, failure: ET.Element, retained: ET.Element) -> None:
    """Retain bounded trial codes only. Never forward a child message or path."""
    if case.get("classname") != "tests.test_qa":
        return
    site = re.search(r"tests[/\\]test_qa\.py:([1-9][0-9]{0,3}):", failure.text or "")
    if site:
        retained.set("assertion_line", site.group(1))
    trial = None
    for item in case.iterfind("properties/property"):
        prefix, _, field = item.get("name", "").partition("_")
        if prefix != "assembly" or field not in _ASSEMBLY_FIELDS:
            continue
        if field == "trial":
            if len(retained) >= 4:
                break
            trial = ET.SubElement(retained, "assembly")
        if trial is not None:
            value = item.get("value")
            trial.set(field, value if value in _ASSEMBLY_FIELDS[field] else "other")


def write_safe_junit_evidence(source: Path, destination: Path) -> None:
    """Retain JUnit status structure without arbitrary child-controlled text."""
    source_root = ET.parse(source).getroot()
    source_cases = source_root.findall(".//testcase")
    suite = ET.Element(
        "testsuite",
        {
            "name": "cadclaw-software-suite-redacted",
            "tests": str(len(source_cases)),
            "failures": str(
                sum(case.find("failure") is not None for case in source_cases)
            ),
            "errors": str(sum(case.find("error") is not None for case in source_cases)),
            "skipped": str(
                sum(case.find("skipped") is not None for case in source_cases)
            ),
        },
    )
    for index, source_case in enumerate(source_cases, start=1):
        retained = ET.SubElement(
            suite,
            "testcase",
            classname="redacted",
            name=f"case-{index:06d}",
        )
        for tag in ("failure", "error", "skipped"):
            outcome = source_case.find(tag)
            if outcome is not None:
                detail = ET.SubElement(retained, tag, message=f"{tag} details suppressed")
                if tag != "skipped":
                    _assembly_evidence(source_case, outcome, detail)
                break
    ET.ElementTree(suite).write(
        destination, encoding="utf-8", xml_declaration=True
    )


def _terminate_process_tree(
    process: subprocess.Popen[str], windows_job: WindowsKillOnCloseJob | None
) -> None:
    if os.name == "nt":
        if windows_job is None:
            raise RuntimeError("Windows child is missing its owned Job Object")
        try:
            windows_job.terminate()
        finally:
            windows_job.close()
    else:
        if process.poll() is None:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except (OSError, ProcessLookupError):
                process.kill()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("bounded child process tree did not terminate") from exc


def run_bounded(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: int,
    log_path: Path,
    retained_output_mode: str = "metadata",
) -> dict[str, object]:
    """Run a child with an owned process group and a finite outer deadline."""
    popen_options: dict[str, object] = {}
    windows_job = None
    if os.name == "nt":
        windows_job = WindowsKillOnCloseJob()
        popen_options["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED
        )
    else:
        popen_options["start_new_session"] = True
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_options,
        )
        if windows_job is not None:
            windows_job.assign(process)
            windows_job.resume(process)
    except BaseException:
        try:
            if "process" in locals() and process.poll() is None:
                process.kill()
                process.wait(timeout=2)
        finally:
            if windows_job is not None:
                windows_job.close()
        raise
    timed_out = False
    try:
        output, _ = process.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        partial = exc.output or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", errors="replace")
        _terminate_process_tree(process, windows_job)
        windows_job = None
        remainder, _ = process.communicate()
        output = partial + (remainder or "")
    finally:
        if windows_job is not None:
            windows_job.close()
    duration = round(time.monotonic() - started, 3)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    output_bytes = output.encode("utf-8", errors="replace")
    retained_lines: list[str] = []
    if retained_output_mode == "collection":
        modules: set[str] = set()
        collected_count: str | None = None
        for line in output.splitlines():
            node = line.split("::", 1)[0].replace("\\", "/")
            if re.fullmatch(r"tests/test_[^/]+\.py", node):
                modules.add(node)
            matches = re.findall(r"(\d+) tests? collected", line)
            if matches:
                collected_count = matches[-1]
        retained_lines.extend(sorted(modules))
        if collected_count is not None:
            retained_lines.append(f"{collected_count} tests collected")
    elif retained_output_mode != "metadata":
        raise ValueError("unsupported retained-output mode")
    retained_lines.append(
        json.dumps(
            {
                "schema": "cadclaw.child_output_metadata.v1",
                "content_policy": f"{retained_output_mode}-only",
                "exit_code": process.returncode,
                "timed_out": timed_out,
                "output_bytes": len(output_bytes),
                "output_sha256": hashlib.sha256(output_bytes).hexdigest(),
            },
            sort_keys=True,
        )
    )
    log_path.write_text("\n".join(retained_lines) + "\n", encoding="utf-8")
    return {
        "exit_code": process.returncode,
        "timed_out": timed_out,
        "duration_seconds": duration,
        "log": log_path.name,
    }


def git_output(source_root: Path, *arguments: str) -> str:
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(source_root), *arguments],
        text=True,
        encoding="utf-8",
        errors="strict",
        stderr=subprocess.DEVNULL,
        timeout=30,
    ).strip()


def containing_git_worktree(path: Path) -> Path | None:
    """Return the containing worktree root, if Git classifies ``path`` in one."""
    completed = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(path),
            "rev-parse",
            "--show-toplevel",
        ],
        text=True,
        encoding="utf-8",
        errors="strict",
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )
    if completed.returncode != 0:
        return None
    return Path(completed.stdout.strip()).resolve()


def tracked_test_files(source_root: Path) -> list[str]:
    output = git_output(source_root, "ls-files", "tests/test_*.py")
    return sorted(line.replace("\\", "/") for line in output.splitlines() if line)


def tracked_fixture_hashes(source_root: Path) -> dict[str, str]:
    output = subprocess.check_output(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(source_root),
            "ls-files",
            "-z",
            "--",
            "tests/fixtures",
        ],
        timeout=30,
    )
    result: dict[str, str] = {}
    for raw_name in output.split(b"\0"):
        if not raw_name:
            continue
        name = raw_name.decode("utf-8").replace("\\", "/")
        result[name] = sha256(source_root / name)
    return result


def prepare_synthetic_fixtures(
    source_root: Path,
    artifacts: Path,
    env: dict[str, str],
) -> dict[str, object]:
    before = tracked_fixture_hashes(source_root)
    generators = ["tests/generate_fixtures.py", "tests/generate_v09_sandbox.py"]
    runs = []
    for index, relative in enumerate(generators, start=1):
        run = run_bounded(
            [sys.executable, relative],
            cwd=source_root,
            env=env,
            timeout_seconds=600,
            log_path=artifacts / f"fixture-{index}.log",
        )
        runs.append({"generator": relative, **run})
        if run["timed_out"] or run["exit_code"] != 0:
            raise RuntimeError(f"synthetic fixture generator failed: {relative}")
    after = tracked_fixture_hashes(source_root)
    if before != after:
        changed = sorted(set(before) | set(after))
        changed = [name for name in changed if before.get(name) != after.get(name)]
        raise RuntimeError(
            "fixture preparation changed tracked fixture bytes: "
            + ", ".join(changed)
        )
    required = [
        *(f"tests/fixtures/L{level}_{kind}.step" for level in range(1, 4)
          for kind in ("good", "bad")),
        "tests/fixtures/v09_sandbox/v09_assembly.step",
    ]
    missing = [
        name
        for name in required
        if not (source_root / name).is_file() or (source_root / name).stat().st_size == 0
    ]
    if missing:
        raise RuntimeError("required synthetic fixtures are missing: " + ", ".join(missing))
    return {
        "classification": "synthetic_software_controls_not_production_geometry",
        "tracked_fixture_files_preserved": len(before),
        "generated_files": required,
        "runs": runs,
    }


def collection_evidence(log_path: Path) -> tuple[int, list[str]]:
    text = log_path.read_text(encoding="utf-8", errors="replace")
    matches = re.findall(r"(?m)(\d+) tests? collected(?:\s+in\s+[0-9.]+s)?", text)
    if not matches:
        raise RuntimeError("pytest collection count was not found")
    modules: set[str] = set()
    for line in text.splitlines():
        node = line.split("::", 1)[0].replace("\\", "/")
        if re.fullmatch(r"tests/test_[^/]+\.py", node):
            modules.add(node)
    return int(matches[-1]), sorted(modules)


def parse_junit(path: Path) -> dict[str, object]:
    root = ET.parse(path).getroot()
    cases = root.findall(".//testcase")
    failures = sum(case.find("failure") is not None for case in cases)
    errors = sum(case.find("error") is not None for case in cases)
    failure_node_hashes: list[str] = []
    error_node_hashes: list[str] = []
    skipped_cases = []
    for case in cases:
        classname = (case.get("classname") or "").strip()
        name = (case.get("name") or "").strip()
        node_id = f"{classname}::{name}" if classname and name else ""
        if case.find("failure") is not None:
            failure_node_hashes.append(
                hashlib.sha256(node_id.encode("utf-8")).hexdigest()
            )
        if case.find("error") is not None:
            error_node_hashes.append(
                hashlib.sha256(node_id.encode("utf-8")).hexdigest()
            )
        skipped = case.find("skipped")
        if skipped is None:
            continue
        reason = (skipped.get("message") or skipped.text or "").strip()
        skipped_cases.append({"node_id": node_id, "reason": reason})
    return {
        "tests": len(cases),
        "failures": failures,
        "errors": errors,
        "failure_node_sha256": sorted(failure_node_hashes),
        "error_node_sha256": sorted(error_node_hashes),
        "skipped": len(skipped_cases),
        "skipped_cases": skipped_cases,
    }


def classify_skips(
    cases: list[dict[str, str]], allowed_contracts: set[tuple[str, str]]
) -> dict[str, list[dict[str, str]]]:
    allowed: list[dict[str, str]] = []
    unexpected: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for case in cases:
        identity = (case.get("node_id", ""), case.get("reason", ""))
        malformed = not all(identity) or identity in seen
        destination = allowed if identity in allowed_contracts and not malformed else unexpected
        destination.append(case)
        seen.add(identity)
    return {"allowed": allowed, "unexpected": unexpected}


def allowed_skip_contracts(skip_sets: list[str]) -> set[tuple[str, str]]:
    contracts = {(node, MARB_SKIP_REASON) for node in MARB_SKIP_NODES}
    if os.name != "nt":
        contracts.update((node, "Windows Job Object regression") for node in (
            "tests.test_harness.TestMCPServer::test_nonresponsive_server_kills_spawned_descendant",
            "tests.test_test_suite_tooling::test_bounded_timeout_kills_spawned_descendant",
        ))
    for name in skip_sets:
        contracts.update(SKIP_SETS[name])
    return contracts


def retained_skip_decisions(
    decisions: dict[str, list[dict[str, str]]],
) -> dict[str, list[dict[str, str]]]:
    """Keep approved public contracts; hash all unexpected child-controlled text."""
    return {
        "allowed": list(decisions["allowed"]),
        "unexpected": [
            {
                "node_id_sha256": hashlib.sha256(
                    case.get("node_id", "").encode("utf-8")
                ).hexdigest(),
                "reason_sha256": hashlib.sha256(
                    case.get("reason", "").encode("utf-8")
                ).hexdigest(),
            }
            for case in decisions["unexpected"]
        ],
    }


def _coverage_summary(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    totals = data.get("totals", {})
    return {
        key: totals.get(key)
        for key in (
            "covered_lines",
            "num_statements",
            "percent_covered",
            "covered_branches",
            "num_branches",
        )
    }


def execute_suite(arguments: argparse.Namespace) -> dict[str, object]:
    source_root = arguments.source_root.resolve()
    artifacts = arguments.artifacts.resolve()
    if artifacts == source_root or source_root in artifacts.parents:
        raise RuntimeError("artifact directory must be outside the source checkout")
    artifacts.mkdir(parents=True, exist_ok=True)
    artifact_worktree = containing_git_worktree(artifacts)
    if artifact_worktree is not None:
        raise RuntimeError(
            "artifact directory must be outside every Git worktree so temporary "
            "repository-classification tests remain isolated"
        )
    if not arguments.disposable_checkout:
        raise RuntimeError("--disposable-checkout acknowledgement is required")
    initial_status = git_output(source_root, "status", "--porcelain")
    if initial_status and not arguments.allow_dirty:
        raise RuntimeError("checkout is dirty; commit first or use --allow-dirty")

    environment = sanitized_environment(artifacts / "child-temp")
    env = environment.values
    commit = git_output(source_root, "rev-parse", "HEAD")
    tests = tracked_test_files(source_root)
    summary: dict[str, object] = {
        "schema": "cadclaw.software_test_suite.v2",
        "accepted": False,
        "commit": commit,
        "python": {
            "implementation": sys.implementation.name,
            "version": ".".join(str(item) for item in sys.version_info[:3]),
        },
        "platform": sys.platform,
        "tracked_test_files": len(tests),
        "child_environment": environment.attestation(),
        "outer_deadline_seconds": arguments.timeout_seconds,
    }
    summary["fixtures"] = prepare_synthetic_fixtures(source_root, artifacts, env)

    collection = run_bounded(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--basetemp={artifacts / 'pytest-tmp'}",
            "tests",
        ],
        cwd=source_root,
        env=env,
        timeout_seconds=min(600, arguments.timeout_seconds),
        log_path=artifacts / "collection.log",
        retained_output_mode="collection",
    )
    summary["collection_run"] = collection
    if collection["timed_out"] or collection["exit_code"] != 0:
        raise RuntimeError("pytest collection failed")
    collected_count, collected_modules = collection_evidence(
        artifacts / "collection.log"
    )
    missing_modules = sorted(set(tests) - set(collected_modules))
    extra_modules = sorted(set(collected_modules) - set(tests))
    summary["collection"] = {
        "expanded_tests": collected_count,
        "collected_test_files": len(collected_modules),
        "missing_tracked_test_files": missing_modules,
        "unexpected_test_files": extra_modules,
    }
    if missing_modules or extra_modules:
        raise RuntimeError("pytest collection did not match tracked test modules")

    transient_root = artifacts / ".transient"
    transient_root.mkdir(parents=True, exist_ok=True)
    raw_junit = transient_root / "junit.xml"
    junit = artifacts / "junit.xml"
    pytest_arguments = [
        "-m",
        "pytest",
        "-ra",
        "-p",
        "no:cacheprovider",
        "--strict-markers",
        "--durations=25",
        f"--basetemp={artifacts / 'pytest-tmp'}",
        f"--junitxml={raw_junit}",
        "tests",
    ]
    if arguments.coverage:
        command = [
            sys.executable,
            "-m",
            "coverage",
            "run",
            "--branch",
            "--source=cadclaw,cadclaw_cli,cadclaw_mcp,cadharness",
            f"--data-file={artifacts / '.coverage'}",
            *pytest_arguments,
        ]
    else:
        command = [sys.executable, *pytest_arguments]
    test_run = run_bounded(
        command,
        cwd=source_root,
        env=env,
        timeout_seconds=arguments.timeout_seconds,
        log_path=artifacts / "pytest.log",
    )
    summary["test_run"] = test_run
    if not raw_junit.is_file():
        raise RuntimeError("pytest did not produce JUnit evidence")
    try:
        junit_counts = parse_junit(raw_junit)
        junit_counts["additional_nodes_beyond_collection"] = max(
            0, junit_counts["tests"] - collected_count
        )
        skip_decisions = classify_skips(
            junit_counts.pop("skipped_cases"),
            allowed_skip_contracts(arguments.allow_skip_set),
        )
        write_safe_junit_evidence(raw_junit, junit)
    finally:
        raw_junit.unlink(missing_ok=True)
    summary["junit"] = junit_counts
    summary["skips"] = retained_skip_decisions(skip_decisions)

    if arguments.coverage and (artifacts / ".coverage").is_file():
        coverage_runs = []
        for kind, output in (
            ("xml", artifacts / "coverage.xml"),
            ("json", artifacts / "coverage.json"),
        ):
            coverage_run = run_bounded(
                [
                    sys.executable,
                    "-m",
                    "coverage",
                    kind,
                    f"--data-file={artifacts / '.coverage'}",
                    "-o",
                    str(output),
                ],
                cwd=source_root,
                env=env,
                timeout_seconds=180,
                log_path=artifacts / f"coverage-{kind}.log",
            )
            coverage_runs.append({"format": kind, **coverage_run})
        summary["coverage_runs"] = coverage_runs
        if (artifacts / "coverage.json").is_file():
            summary["coverage"] = _coverage_summary(artifacts / "coverage.json")

    accepted = all(
        (
            not test_run["timed_out"],
            test_run["exit_code"] == 0,
            junit_counts["tests"] >= collected_count,
            junit_counts["failures"] == 0,
            junit_counts["errors"] == 0,
            not skip_decisions["unexpected"],
            not missing_modules,
            not extra_modules,
        )
    )
    if arguments.coverage:
        accepted = accepted and bool(summary.get("coverage")) and all(
            run["exit_code"] == 0 and not run["timed_out"]
            for run in summary.get("coverage_runs", [])
        )
    final_commit = git_output(source_root, "rev-parse", "HEAD")
    final_status = git_output(source_root, "status", "--porcelain")
    checkout_preserved = final_commit == commit and final_status == initial_status
    summary["checkout_preserved"] = checkout_preserved
    accepted = accepted and checkout_preserved
    summary["accepted"] = accepted
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--disposable-checkout", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--coverage", action="store_true")
    parser.add_argument(
        "--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS
    )
    parser.add_argument(
        "--allow-skip-set",
        action="append",
        choices=sorted(SKIP_SETS),
        default=[],
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    artifacts = arguments.artifacts.resolve()
    if artifacts.exists() and any(artifacts.iterdir()):
        print(json.dumps({"accepted": False, "error": "artifact directory is not empty"}))
        return 2
    artifacts.mkdir(parents=True, exist_ok=True)
    try:
        summary = execute_suite(arguments)
    except BaseException as exc:
        summary = {
            "schema": "cadclaw.software_test_suite.v2",
            "accepted": False,
            "error": {"type": type(exc).__name__, "details_retained": False},
        }
    finally:
        shutil.rmtree(artifacts / ".transient", ignore_errors=True)
        shutil.rmtree(artifacts / "child-temp", ignore_errors=True)
        shutil.rmtree(artifacts / "pytest-tmp", ignore_errors=True)
        (artifacts / ".coverage").unlink(missing_ok=True)
    (artifacts / "suite-summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "accepted": summary.get("accepted", False),
                "summary": str(artifacts / "suite-summary.json"),
            }
        )
    )
    return 0 if summary.get("accepted") else 1


if __name__ == "__main__":
    raise SystemExit(main())
