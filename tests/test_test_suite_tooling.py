"""Pure controls for the automated software-suite and package tooling."""

from pathlib import Path
import base64
import hashlib
import os
import subprocess
import sys
import time
from types import SimpleNamespace
import xml.etree.ElementTree as ET
import zipfile

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import installed_distribution_smoke as installed_smoke  # noqa: E402
import run_software_tests as suite  # noqa: E402
import validate_distributions as distributions  # noqa: E402


def _write_junit(path: Path) -> None:
    root = ET.Element("testsuites")
    testsuite = ET.SubElement(root, "testsuite")
    ET.SubElement(testsuite, "testcase", classname="one", name="pass")
    skipped = ET.SubElement(
        testsuite, "testcase", classname="tests.test_one", name="test_skip"
    )
    ET.SubElement(skipped, "skipped", message="expected optional runtime")
    failed = ET.SubElement(testsuite, "testcase", classname="one", name="fail")
    ET.SubElement(failed, "failure", message="controlled failure")
    errored = ET.SubElement(testsuite, "testcase", classname="two", name="error")
    ET.SubElement(errored, "error", message="controlled error")
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def test_junit_counts_and_skip_reasons_are_retained(tmp_path):
    path = tmp_path / "junit.xml"
    _write_junit(path)
    result = suite.parse_junit(path)
    assert result == {
        "tests": 4,
        "failures": 1,
        "errors": 1,
        "failure_node_sha256": [
            hashlib.sha256(b"one::fail").hexdigest()
        ],
        "error_node_sha256": [
            hashlib.sha256(b"two::error").hexdigest()
        ],
        "skipped": 1,
        "skipped_cases": [
            {
                "node_id": "tests.test_one::test_skip",
                "reason": "expected optional runtime",
            }
        ],
    }


def test_skip_admission_separates_expected_and_unexpected():
    expected = {
        "node_id": "tests.test_one::test_expected",
        "reason": "expected optional runtime",
    }
    unexpected = {
        "node_id": "tests.test_two::test_other",
        "reason": "native runtime missing",
    }
    decisions = suite.classify_skips(
        [expected, unexpected],
        {(expected["node_id"], expected["reason"])},
    )
    assert decisions["allowed"] == [expected]
    assert decisions["unexpected"] == [unexpected]


def test_job_object_skips_are_platform_specific(monkeypatch):
    reason = "Windows Job Object regression"
    node = "tests.test_test_suite_tooling::test_bounded_timeout_kills_spawned_descendant"
    for platform in ("nt", "posix"):
        monkeypatch.setattr(suite, "os", SimpleNamespace(name=platform))
        contracts = suite.allowed_skip_contracts([])
        assert ((node, reason) in contracts) == (platform == "posix")
        assert ("tests.test_other::test_timeout", reason) not in contracts
        assert (node, "missing dependency") not in contracts


def test_skip_admission_rejects_right_reason_on_wrong_node():
    case = {
        "node_id": "tests.test_unrelated::test_hidden_failure",
        "reason": suite.OPENUSD_SKIP_REASON,
    }
    decisions = suite.classify_skips(
        [case], suite.allowed_skip_contracts(["openusd"])
    )
    assert decisions["allowed"] == []
    assert decisions["unexpected"] == [case]


def test_skip_admission_rejects_duplicate_identity():
    case = {
        "node_id": "tests.test_one::test_expected",
        "reason": "expected optional runtime",
    }
    decisions = suite.classify_skips(
        [case, dict(case)], {(case["node_id"], case["reason"])}
    )
    assert decisions["allowed"] == [case]
    assert decisions["unexpected"] == [case]


@pytest.mark.parametrize(
    "case",
    [
        {"node_id": "", "reason": suite.OPENUSD_SKIP_REASON},
        {"node_id": "tests.test_usd_project::test_x", "reason": ""},
    ],
)
def test_skip_admission_rejects_malformed_identity(case):
    decisions = suite.classify_skips([case], set())
    assert decisions["allowed"] == []
    assert decisions["unexpected"] == [case]


def test_child_environment_uses_exact_allowlist_and_owned_directories(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("CADCLAW_TEST_FAKE_TOKEN", "synthetic-placeholder")
    monkeypatch.setenv("CADCLAW_UNKNOWN_BENIGN", "synthetic-benign-value")
    monkeypatch.setenv("DOCKER_AUTH_CONFIG", "synthetic-docker-auth")
    environment = suite.sanitized_environment(tmp_path)
    child = environment.values
    assert "CADCLAW_TEST_FAKE_TOKEN" not in child
    assert "CADCLAW_UNKNOWN_BENIGN" not in child
    assert "DOCKER_AUTH_CONFIG" not in child
    assert environment.withheld_variable_count >= 3
    assert environment.unapproved_parent_values_forwarded == 0
    assert environment.attestation()["policy_violation_count"] == 0
    assert environment.attestation()["retained_child_output"] == "metadata-only"
    assert child["TEMP"] == str(tmp_path / "tmp")
    assert child["HOME"] == str(tmp_path / "home")


def test_bounded_log_suppresses_arbitrary_child_output(tmp_path):
    placeholder = "synthetic-child-only-sensitive-value-24680"
    environment = suite.sanitized_environment(tmp_path / "child")
    log_path = tmp_path / "child.log"
    result = suite.run_bounded(
        [sys.executable, "-c", f"print({placeholder!r})"],
        cwd=tmp_path,
        env=environment.values,
        timeout_seconds=30,
        log_path=log_path,
    )
    retained = log_path.read_text(encoding="utf-8")
    assert result["exit_code"] == 0
    assert placeholder not in retained
    assert '"content_policy": "metadata-only"' in retained
    assert '"output_sha256":' in retained


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object regression")
def test_bounded_timeout_kills_spawned_descendant(tmp_path):
    from windows_job import windows_process_is_active

    parent_code = (
        "import pathlib,subprocess,sys,time;"
        "child=subprocess.Popen([sys.executable,'-S','-c',"
        "'import time; time.sleep(60)']);"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid),encoding='ascii');"
        "time.sleep(60)"
    )
    child_pid_path = tmp_path / "child.pid"
    environment = suite.sanitized_environment(tmp_path / "environment")
    result = suite.run_bounded(
        [sys.executable, "-S", "-c", parent_code, str(child_pid_path)],
        cwd=tmp_path,
        env=environment.values,
        timeout_seconds=2,
        log_path=tmp_path / "timeout.log",
    )
    assert result["timed_out"] is True
    assert child_pid_path.is_file()
    child_pid = int(child_pid_path.read_text(encoding="ascii"))
    deadline = time.monotonic() + 2.0
    while windows_process_is_active(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not windows_process_is_active(child_pid)


def test_safe_junit_evidence_suppresses_attributes_and_text(tmp_path):
    placeholder = "synthetic-child-only-junit-value-13579"
    raw_path = tmp_path / "raw-junit.xml"
    safe_path = tmp_path / "junit.xml"
    root = ET.Element("testsuite", name=placeholder)
    case = ET.SubElement(root, "testcase", classname=placeholder, name=placeholder)
    ET.SubElement(case, "system-out").text = placeholder
    ET.SubElement(case, "failure", message=placeholder).text = placeholder
    ET.ElementTree(root).write(raw_path, encoding="utf-8", xml_declaration=True)
    suite.write_safe_junit_evidence(raw_path, safe_path)
    retained = safe_path.read_text(encoding="utf-8")
    assert placeholder not in retained
    assert "failure details suppressed" in retained
    assert "system-out" not in retained


def test_assembly_diagnostics_keep_failed_trial_codes_only(tmp_path):
    private = "synthetic-private-diagnostic"
    root = ET.Element("testsuite")
    for module, tag in (("tests.test_qa", "failure"), ("tests.test_qa", None),
                        ("tests.test_other", "error"), ("tests.test_qa", "skipped")):
        case = ET.SubElement(root, "testcase", classname=module, name=private)
        props = ET.SubElement(case, "properties")
        for field, value in [
            ("trial", "original"), ("status", "pass"), ("trial", "attempt"),
            ("stage", "worker"), ("worker", "failed"), ("return", "1"),
            ("reason", private), (private, private), ("error", "none"),
        ]:
            ET.SubElement(props, "property", name=f"assembly_{field}", value=value)
        if tag:
            ET.SubElement(case, tag, message=private).text = f"{private}/tests\\test_qa.py:81: {private}"
    raw, safe = tmp_path / "raw.xml", tmp_path / "safe.xml"
    ET.ElementTree(root).write(raw)
    suite.write_safe_junit_evidence(raw, safe)
    assert private not in safe.read_text()
    result = ET.parse(safe)
    assert result.find(".//failure").get("assertion_line") == "81"
    assert [node.attrib for node in result.iter("assembly")] == [
        {"trial": "original", "status": "pass"},
        {"trial": "attempt", "stage": "worker", "worker": "failed",
         "return": "1", "reason": "other", "error": "none"},
    ]


def test_retained_unexpected_skip_decision_contains_only_hashes():
    placeholder = "synthetic-unexpected-sensitive-reason-97531"
    decisions = suite.retained_skip_decisions(
        {
            "allowed": [],
            "unexpected": [
                {"node_id": "tests.test_one::test_x", "reason": placeholder}
            ],
        }
    )
    retained = str(decisions)
    assert placeholder not in retained
    assert "reason_sha256" in retained


def test_collection_evidence_retains_expanded_count_and_modules(tmp_path):
    path = tmp_path / "collection.log"
    path.write_text(
        "tests/test_one.py::test_a\n"
        "tests/test_two.py::TestTwo::test_b\n"
        "2 tests collected in 0.12s\n",
        encoding="utf-8",
    )
    count, modules = suite.collection_evidence(path)
    assert count == 2
    assert modules == ["tests/test_one.py", "tests/test_two.py"]


def test_containing_git_worktree_finds_outer_repository(tmp_path):
    subprocess.run(
        ["git", "init", "--quiet", str(tmp_path)],
        check=True,
        timeout=30,
    )
    nested = tmp_path / "evidence" / "child-temp"
    nested.mkdir(parents=True)
    assert suite.containing_git_worktree(nested) == tmp_path.resolve()


def test_distribution_dependency_roots_exclude_source_paths(monkeypatch, tmp_path):
    source = tmp_path / "source"
    source_site = source / "embedded-site-packages"
    dependency_site = tmp_path / "approved-site-packages"
    source_site.mkdir(parents=True)
    dependency_site.mkdir()
    monkeypatch.setattr(
        distributions.site,
        "getsitepackages",
        lambda: [str(source_site), str(dependency_site), str(tmp_path / "missing")],
    )
    assert distributions.approved_dependency_roots(source) == [
        dependency_site.resolve()
    ]


@pytest.mark.parametrize(
    "name",
    [
        "../escape.py",
        "/absolute.py",
        "C:/absolute.py",
        "package/.env",
        "package/key.pem",
    ],
)
def test_distribution_archive_path_guard_rejects_unsafe_names(name):
    with pytest.raises(RuntimeError):
        distributions.validate_member_name(name)


def test_distribution_archive_inspection_accepts_minimal_safe_wheel(tmp_path):
    wheel = tmp_path / "cadclaw-0.11.0-py3-none-any.whl"
    members = {
        "cadclaw/__init__.py": b"__version__ = '0.11.0'\n",
        "cadclaw-0.11.0.dist-info/METADATA": b"Name: cadclaw\n",
    }
    record_name = "cadclaw-0.11.0.dist-info/RECORD"
    record_lines = []
    for name, content in members.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode(
            "ascii"
        ).rstrip("=")
        record_lines.append(f"{name},sha256={digest},{len(content)}")
    record_lines.append(f"{record_name},,")
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
        archive.writestr(record_name, "\n".join(record_lines) + "\n")
    result = distributions.inspect_distribution(wheel)
    assert result["name"] == wheel.name
    assert result["members_checked"] == 3
    assert len(result["sha256"]) == 64


def test_distribution_archive_inspection_rejects_tampered_wheel_record(tmp_path):
    wheel = tmp_path / "cadclaw-0.11.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("cadclaw/__init__.py", "changed\n")
        archive.writestr("cadclaw-0.11.0.dist-info/METADATA", "Name: cadclaw\n")
        archive.writestr(
            "cadclaw-0.11.0.dist-info/RECORD",
            "cadclaw/__init__.py,sha256=invalid,8\n"
            "cadclaw-0.11.0.dist-info/METADATA,sha256=invalid,14\n"
            "cadclaw-0.11.0.dist-info/RECORD,,\n",
        )
    with pytest.raises(RuntimeError, match="RECORD integrity mismatch"):
        distributions.inspect_distribution(wheel)


@pytest.mark.parametrize(
    "name",
    [
        "../escape.py",
        "/absolute.py",
        "C:/absolute.py",
        "../../Scripts/unrelated.exe",
        "site/../../Scripts/cadclaw.exe",
        "cadclaw/.env",
        "cadclaw/key.key",
    ],
)
def test_installed_file_manifest_guard_rejects_unsafe_names(name):
    with pytest.raises(RuntimeError):
        installed_smoke.validate_installed_file_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "../../Scripts/cadclaw.exe",
        "../../Scripts/cadclaw-mcp.exe",
        "../../../bin/cadclaw",
        "../../../bin/cadclaw-mcp",
    ],
)
def test_installed_file_manifest_allows_only_declared_launchers(name):
    installed_smoke.validate_installed_file_name(name)


def test_selected_entry_points_come_from_selected_distribution(monkeypatch):
    monkeypatch.setattr(
        installed_smoke.metadata,
        "entry_points",
        lambda **_kwargs: pytest.fail("global entry-point lookup must not be used"),
    )
    distribution = SimpleNamespace(
        entry_points=[
            SimpleNamespace(
                group="console_scripts", name=name, value=value
            )
            for name, value in installed_smoke.EXPECTED_ENTRY_POINTS.items()
        ]
    )
    assert (
        installed_smoke.selected_console_entry_points(distribution)
        == installed_smoke.EXPECTED_ENTRY_POINTS
    )


def test_selected_entry_points_reject_duplicate_names():
    duplicate = SimpleNamespace(
        group="console_scripts", name="cadclaw", value="cadclaw_cli.main:main"
    )
    distribution = SimpleNamespace(entry_points=[duplicate, duplicate])
    with pytest.raises(RuntimeError, match="duplicate console-script"):
        installed_smoke.selected_console_entry_points(distribution)


def test_loaded_first_party_module_rejects_parent_origin(tmp_path):
    environment = tmp_path / "environment"
    environment.mkdir()
    parent_module = tmp_path / "parent" / "cadclaw" / "__init__.py"
    parent_module.parent.mkdir(parents=True)
    parent_module.write_text("", encoding="utf-8")
    with pytest.raises(RuntimeError, match="left the selected environment"):
        installed_smoke.validate_loaded_first_party_modules(
            set(),
            environment,
            {"cadclaw": SimpleNamespace(__file__=str(parent_module))},
        )


def test_loaded_transitive_first_party_module_requires_selected_manifest(tmp_path):
    environment = tmp_path / "environment"
    package = environment / "Lib" / "site-packages" / "cadclaw"
    package.mkdir(parents=True)
    root_module = package / "__init__.py"
    root_module.write_text("", encoding="utf-8")
    transitive_module = package / "transitive.py"
    transitive_module.write_text("", encoding="utf-8")
    modules = {
        "cadclaw": SimpleNamespace(__file__=str(root_module)),
        "cadclaw.transitive": SimpleNamespace(__file__=str(transitive_module)),
    }
    with pytest.raises(RuntimeError, match="absent from selected distribution"):
        installed_smoke.validate_loaded_first_party_modules(
            {root_module.resolve()}, environment, modules
        )


def test_loaded_first_party_modules_accept_exact_selected_manifest(tmp_path):
    environment = tmp_path / "environment"
    package = environment / "Lib" / "site-packages" / "cadclaw"
    package.mkdir(parents=True)
    module_path = package / "__init__.py"
    module_path.write_text("", encoding="utf-8")
    checked = installed_smoke.validate_loaded_first_party_modules(
        {module_path.resolve()},
        environment,
        {"cadclaw": SimpleNamespace(__file__=str(module_path))},
    )
    assert checked == 1
