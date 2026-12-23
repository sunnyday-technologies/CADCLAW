"""Only committed STEP controls. All mutations are disposable manifest copies."""

import json
from pathlib import Path
import shutil

import pytest
import yaml
from pydantic import ValidationError

from cadclaw.qa import run
from cadclaw.qa_plan import Plan, parse, sha, Refusal

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "relative_placement"


@pytest.fixture
def case(tmp_path, request):
    root = tmp_path / "input"
    shutil.copytree(EXAMPLE, root, ignore=shutil.ignore_patterns("build"))
    plan = parse((root / "qa.json").read_bytes())
    spec = yaml.safe_load((root / "gantry.yaml").read_bytes())
    return root, plan, spec, request.node.user_properties


def execute(case, dest="attempt", **options):
    root, plan, spec, properties = case
    data = yaml.safe_dump(spec).encode()
    (root / "gantry.yaml").write_bytes(data)
    plan["spec"]["sha256"] = sha(data)
    path = root / "qa.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    before = {p: sha(p.read_bytes()) for p in root.rglob("*") if p.is_file()}
    directory = root.parent / dest
    # Store only the phase and outcome. The suite drops raw pytest reports
    # and removes this entire work directory, even on a failed assertion.
    properties.append(("assembly_trial", dest))
    result = run(path, directory, **options)
    execution = result["execution"]
    properties.extend((
        ("assembly_stage", result["stage"]),
        ("assembly_status", result["status"]),
        ("assembly_worker", execution["status"]),
        ("assembly_return", str(execution["exit_code"])),
        ("assembly_error", execution["error_code"] or "none"),
        ("assembly_reason", result.get("reason") or "none"),
    ))
    assert before == {p: sha(p.read_bytes()) for p in root.rglob("*") if p.is_file()}
    assert result == parse((directory / "RESULT.json").read_bytes())
    return result


def test_control_recovery_and_exclusive_outputs(case):
    root, plan, spec, _ = case
    spec["outputs"]["step"] = str(root / "parts/plate.step")
    timed = execute(case, "timeout", timeout=0.001)
    assert timed["reason"] == "timed_out" and timed["exit_code"] == 3
    assert timed["execution"]["cleanup_complete"]
    result = execute(case)
    assert result["exit_code"] == 0 and result["solids"] == 3
    assert result["requirements"]["seat"]["actual"] == 0
    assert result["requirements"]["access"]["status"] == "pending"
    with pytest.raises(FileExistsError):
        execute(case)
    assert result == parse((root.parent / "attempt/RESULT.json").read_bytes())
    retry = execute(case, "repeat")
    for key in ("requirements", "regression", "occurrences"):
        assert result[key] == retry[key]


def test_held_out_change(case):
    root, plan, spec, _ = case
    baseline = execute(case, "original")
    assert baseline["status"] == "pass"
    snapshot = (root.parent / "original/build.json").read_bytes()
    (root / "before.json").write_bytes(snapshot)
    plan["baseline"]["snapshot"] = dict(path="before.json", sha256=sha(snapshot))
    plan["revision"] = "r2"
    plan["permitted_moves"] = {"rail_y.x": "one mm standoff increase"}
    plan["permitted_targets"] = {"location": "derived location", "running": "new requirement"}
    plan["checks"]["running"]["target"] = 3
    plan["checks"]["location"]["target"] = 613
    spec["instances"][2]["place_relative_to"]["offset_mm"] = 3
    result = execute(case)
    assert result["exit_code"] == 0 and result["regression"]["moved"] == ["rail_y"]
    assert result["regression"]["revision"]["comparison_complete"]
    assert result["requirements"]["running"]["actual"] == pytest.approx(3)
    spec["instances"][2]["transform"]["translate_mm"][1] += 1
    wrong = execute(case, "outside")
    assert wrong["exit_code"] == 1
    assert "rail_y.translate_mm.y" in wrong["regression"]["outside_scope"]


@pytest.mark.parametrize("mutation", ["missing", "extra", "collision", "datum", "miss", "changed"])
def test_defect(case, mutation):
    root, plan, spec, _ = case
    instances = spec["instances"]
    if mutation == "missing":
        instances.pop()
        del plan["sources"]["parts/rail_y.step"]
    elif mutation == "extra":
        instances.append(dict(instances[0], id="extra", transform={"translate_mm": [0, 0, 1000]}))
    elif mutation == "collision":
        instances[2]["place_relative_to"]["offset_mm"] = -1
    elif mutation == "datum":
        instances[0]["transform"]["translate_mm"][0] += 1
    elif mutation == "miss":
        instances[2]["place_relative_to"]["offset_mm"] = 2.1
    else:
        instances[0]["role"] = "unexpected"
    result = execute(case)
    assert result["exit_code"] == 1
    delta = result["regression"]
    if mutation == "missing":
        assert delta["removed"] == ["rail_y"]
        assert result["requirements"]["running"]["status"] == "inconclusive"
    elif mutation == "extra":
        assert delta["added"] == ["extra"]
    elif mutation == "collision":
        assert result["requirements"]["running_volume"]["actual"] > 0
    elif mutation == "datum":
        assert set(delta["moved"]) == {"rail_x", "plate", "rail_y"}
    elif mutation == "miss":
        assert delta["results"]["running"]["new_failure"]
    else:
        assert delta["changed"] == ["rail_x"]


@pytest.mark.parametrize("kind", ["manual", "unsupported"])
def test_incomplete(case, kind):
    case[1]["checks"]["access"].update(required=True, kind=kind)
    assert execute(case)["exit_code"] == 2


@pytest.mark.parametrize("mutation", ["stale", "outside", "broken", "duplicate", "missing", "wrong_frame"])
def test_refusal(case, mutation):
    root, plan, spec, _ = case
    if mutation == "stale":
        plan["connectors"]["sha256"] = "a" * 64
    elif mutation == "outside":
        plan["connectors"]["path"] = spec["connector_metadata"] = "../frames.yaml"
    elif mutation == "broken":
        (root / "parts/plate.step").write_bytes(b"invalid")
        plan["sources"]["parts/plate.step"] = sha(b"invalid")
    elif mutation == "duplicate":
        spec["instances"].append(spec["instances"][0].copy())
    elif mutation == "missing":
        (root / "parts/plate.step").unlink()
    else:
        spec["instances"][1]["place_relative_to"]["frame"] = "absent"
    result = execute(case)
    assert result["exit_code"] == 3 and result["stage"] == ("smoke" if mutation == "broken" else "lint")


def test_public_plan(case):
    plan = case[1]
    assert Plan.model_json_schema()["additionalProperties"] is False
    with pytest.raises(Refusal):
        parse(b'{"a":1,"a":2}')
    for bad in (
        dict(units="in"),
        dict(override=True),
        dict(schema_version="unknown"),
        dict(permitted_moves={"rail_y.x": "same revision"}),
    ):
        with pytest.raises(ValidationError):
            Plan.model_validate({**plan, **bad})
    for bad in (dict(unit="mm3"), dict(relative=1), dict(absolute=-1), dict(parts=["unknown"])):
        with pytest.raises(ValidationError):
            Plan.model_validate(
                {**plan, "checks": {**plan["checks"], "seat": {**plan["checks"]["seat"], **bad}}}
            )


def test_external_approval_and_lint(case):
    result = execute(case, expected="0" * 64)
    assert result["reason"] == "plan_digest_mismatch" and result["exit_code"] == 3
    lint = execute(case, "lint", lint_only=True, expected=result["plan_sha256"])
    assert lint["exit_code"] == 0 and lint["geometry"] == "not_checked"
    assert "assembly.step" not in lint["artifacts"]
