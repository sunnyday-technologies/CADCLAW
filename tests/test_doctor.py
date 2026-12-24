"""Tests for cadclaw/doctor.py."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cadclaw.doctor import (
    probe_dependencies,
    probe_mcp_inproc,
    probe_python,
    probe_repo_signals,
    probe_venv,
    run_doctor,
)
from cadclaw.findings import Severity


class TestProbePython(unittest.TestCase):
    def test_python_310_passes(self):
        findings = probe_python()
        self.assertTrue(any(f.id == "doctor.python_ok" for f in findings))


class TestProbeVenv(unittest.TestCase):
    def test_no_pyvenv_cfg_is_pass(self):
        with tempfile.TemporaryDirectory() as td:
            findings = probe_venv(prefix=td)
            self.assertEqual(findings[0].id, "doctor.no_venv")
            self.assertEqual(findings[0].severity, Severity.PASS)

    def test_broken_pyvenv_cfg_fails(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prefix = root / "original venv"
            prefix.mkdir()
            missing_home = root / "missing python"
            cfg = prefix / "pyvenv.cfg"
            original = f"home = {missing_home}\n".encode()
            cfg.write_bytes(original)
            marker = prefix / "keep.txt"
            marker.write_bytes(b"preserve me")

            with patch("subprocess.Popen", side_effect=AssertionError("process launch")), \
                 patch("os.system", side_effect=AssertionError("shell launch")), \
                 patch("shutil.rmtree", side_effect=AssertionError("directory cleanup")):
                finding, = probe_venv(prefix=str(prefix))

            self.assertEqual(finding.id, "doctor.pyvenv_broken")
            self.assertEqual(finding.severity, Severity.FAIL)
            self.assertEqual(finding.evidence, {
                "pyvenv_cfg": str(cfg), "home": str(missing_home), "venv_prefix": str(prefix),
            })
            self.assertEqual(set(root.rglob("*")), {prefix, cfg, marker})
            self.assertEqual(cfg.read_bytes(), original)
            self.assertEqual(marker.read_bytes(), b"preserve me")
            self.assertIn("unused path", finding.suggested_fix)
            self.assertNotIn("rm -rf", finding.suggested_fix)
            self.assertIn(r".\.venv-recovery\Scripts\cadclaw.exe doctor", finding.suggested_fix)
            self.assertIn("./.venv-recovery/bin/cadclaw doctor", finding.suggested_fix)

    def test_pyvenv_pointing_at_existing_dir_passes(self):
        with tempfile.TemporaryDirectory() as venv_dir, \
             tempfile.TemporaryDirectory() as fake_python_home:
            # Create a fake python.exe so the probe sees something
            fake_exe = Path(fake_python_home) / "python.exe"
            fake_exe.write_text("")
            cfg = Path(venv_dir) / "pyvenv.cfg"
            cfg.write_text(f"home = {fake_python_home}\n", encoding="utf-8")
            findings = probe_venv(prefix=venv_dir)
            self.assertEqual(findings[0].id, "doctor.venv_ok")

    def test_pyvenv_with_no_home_line_warns(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "pyvenv.cfg"
            cfg.write_text("version = 3.11\n", encoding="utf-8")
            findings = probe_venv(prefix=td)
            self.assertEqual(findings[0].id, "doctor.pyvenv_no_home")


class TestProbeDependencies(unittest.TestCase):
    def test_includes_cadquery_check(self):
        findings = probe_dependencies()
        # All findings have a module name in evidence
        modules = {f.evidence.get("module") for f in findings}
        self.assertIn("cadquery", modules)
        self.assertIn("yaml", modules)
        self.assertIn("pydantic", modules)


class TestProbeMcpInproc(unittest.TestCase):
    def test_returns_at_least_one_finding(self):
        findings = probe_mcp_inproc()
        self.assertTrue(len(findings) >= 1)


class TestProbeRepoSignals(unittest.TestCase):
    def test_info_only_finding(self):
        with tempfile.TemporaryDirectory() as td:
            findings = probe_repo_signals(repo=td)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.PASS)
            self.assertEqual(findings[0].evidence["step_count"], 0)


class TestRunDoctor(unittest.TestCase):
    def test_run_doctor_returns_report(self):
        report = run_doctor()
        self.assertEqual(report.schema_version, "0.7")
        self.assertGreater(len(report.findings), 0)
        # Confidence budget is populated
        self.assertGreater(len(report.confidence_budget.checked), 0)
        self.assertGreater(len(report.confidence_budget.not_checked), 0)

    def test_run_doctor_with_broken_pyvenv_overall_fail(self):
        with tempfile.TemporaryDirectory() as venv_dir:
            cfg = Path(venv_dir) / "pyvenv.cfg"
            cfg.write_text(
                "home = /nonexistent/path/to/python\n", encoding="utf-8")
            report = run_doctor(prefix=venv_dir)
            self.assertEqual(report.overall, Severity.FAIL)
            self.assertTrue(any(f.id == "doctor.pyvenv_broken"
                                for f in report.findings))


if __name__ == "__main__":
    unittest.main()
