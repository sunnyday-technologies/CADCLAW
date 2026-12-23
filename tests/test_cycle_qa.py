"""Portable numeric controls. No proprietary model or native geometry runtime."""

import json
import subprocess
import sys

import pytest

from cadclaw.cycle_qa import run_cycle
from cadclaw.qa_plan import sha


def pinned(path, data):
    path.write_bytes(json.dumps(data).encode())
    return dict(path=path.name, sha256=sha(path.read_bytes()))


def fixture(tmp_path, fault=None, compare=False):
    pairs = {"left": ["pad1", "object"], "right": ["pad2", "object"], "link": ["link", "object"]}
    rows = []
    for i, command in enumerate((0, 0.4, 0.8, 0.8, 0.8, 0.4, 0)):
        rows.append(
            dict(
                ms=i * 100,
                command=command,
                readings={
                    k: dict(
                        gap_mm=10 if k == "link" else 10 * (1 - command / 0.8),
                        common_mm3=0,
                        gap_error_mm=0.001,
                    )
                    for k in pairs
                },
            )
        )
    identity = dict(revision="r1", configuration_sha256="f" * 64)
    trace = dict(
        schema_version="cadclaw.cycle_trace.v1",
        method="control",
        version="v1",
        pairs=pairs,
        frames=rows,
        **identity,
    )
    other = json.loads(json.dumps(trace))
    other["method"] = "surface"
    if fault == "clip":
        rows[1]["readings"]["left"]["common_mm3"] = 0.1
    if fault == "link":
        rows[2]["readings"]["link"]["gap_mm"] = 0.01
    if fault == "drift":
        rows[3]["readings"]["right"]["gap_mm"] = 0.1
    if fault == "stuck":
        rows[-1]["readings"]["left"]["gap_mm"] = 0
    if fault == "no_volume":
        del rows[3]["readings"]["left"]["common_mm3"]
    if fault == "uncertain":
        rows[3]["readings"]["left"]["gap_error_mm"] = 0.1
    if fault == "missing":
        del rows[3]["readings"]["left"]
    if fault == "late":
        rows[2]["ms"] += 1
    if fault == "stale":
        trace["revision"] = "r0"
    if fault == "empty":
        rows.pop()
    if fault == "reverse":
        rows[1]["command"] = 0.9
    if fault == "mismatch":
        other["frames"][1]["readings"]["left"]["gap_mm"] += 1
    if fault == "incomplete":
        del other["frames"][2]["readings"]["left"]
    plan = dict(
        schema_version="cadclaw.cycle.v1",
        **identity,
        object_id="object",
        pairs={k: dict(parts=v, role="keep_clear" if k == "link" else "contact") for k, v in pairs.items()},
        primary=pinned(tmp_path / "trace.json", trace),
        step_ms=100,
        close_ms=200,
        hold_ms=200,
        release_ms=200,
        stop=0.8,
        open_mm=5,
        contact_mm=0.01,
        clear_mm=1,
        max_common_mm3=1e-6,
        agreement_mm=0.02,
    )
    if compare:
        plan["comparison"] = pinned(tmp_path / "other.json", other)
    path = tmp_path / "plan.json"
    pinned(path, plan)
    return path


@pytest.mark.parametrize(
    "fault,code",
    [
        (None, 0),
        ("clip", 1),
        ("drift", 1),
        ("stuck", 1),
        ("link", 1),
        ("no_volume", 2),
        ("uncertain", 2),
        ("missing", 2),
        ("late", 3),
        ("stale", 3),
        ("empty", 3),
        ("reverse", 1),
    ],
)
def test_cycle(tmp_path, fault, code):
    plan = fixture(tmp_path, fault)
    report = run_cycle(plan, tmp_path / "out")
    assert report["exit_code"] == code
    if fault == "clip":
        assert report["checks"]["left.overlap"]["first_issue"]["ms"] == 100
    assert json.loads((tmp_path / "out/RESULT.json").read_bytes()) == report


@pytest.mark.parametrize("fault,code", [(None, 0), ("mismatch", 1), ("incomplete", 2)])
def test_cross_method(tmp_path, fault, code):
    path = fixture(tmp_path, fault, compare=True)
    assert run_cycle(path, tmp_path / "result")["exit_code"] == code


def test_source_pins_and_output_ownership(tmp_path):
    path = fixture(tmp_path)
    assert run_cycle(path, tmp_path / "out", "a" * 64)["exit_code"] == 3
    with pytest.raises(FileExistsError):
        run_cycle(path, tmp_path / "out")
    (tmp_path / "trace.json").write_text("{}", encoding="utf8")
    assert run_cycle(path, tmp_path / "fresh")["exit_code"] == 3


def test_cli_without_geometry_imports(tmp_path):
    path = fixture(tmp_path)
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from cadclaw_cli.main import main; "
                "assert main(sys.argv[1:])==0; "
                "assert not {'cadquery','OCP','vtk','pxr','numpy'}.intersection(sys.modules)"
            ),
            "qa",
            "--cycle",
            str(path),
            "--out",
            str(tmp_path / "out"),
        ],
        check=True,
        timeout=30,
    )
