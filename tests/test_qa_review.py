"""Synthetic adapter controls, never a solver run."""

import json
from pathlib import Path
import shutil

import pytest

from cadclaw.qa import run
from cadclaw.qa_plan import Plan, Refusal, parse, sha
from cadclaw.qa_review import review

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "relative_placement"


@pytest.fixture
def fixture(tmp_path):
    root = tmp_path / "case"
    shutil.copytree(EXAMPLE, root, ignore=shutil.ignore_patterns("build"))
    plan = parse((root / "system.qa.json").read_bytes())
    package = parse((root / "review.json").read_bytes())
    model = Plan.model_validate(plan)
    out = {
        "occurrences": model.baseline.model_dump()["parts"],
        "geometry": "pass",
        "requirements": {"seat": {"parts": ["rail_x", "plate"], "status": "pass"}},
    }
    return root, plan, package, out


def pin(root, target, content):
    data = json.dumps(content, sort_keys=True).encode()
    (root / target["path"]).write_bytes(data)
    target["sha256"] = sha(data)


def assess(fixture):
    root, plan, package, out = fixture
    pin(root, plan["review"], package)
    return review(root, Plan.model_validate(plan), out)


def test_example_cli(fixture):
    root, plan, package, out = fixture
    result = run(root / "system.qa.json", root.parent / "combined")
    assert result["exit_code"] == 0
    summary = result["review"]
    assert summary["fixture_only"] and summary["local_solves"] == 0
    assert summary["lifecycle"]["assembly"] == "pass"
    assert summary["lifecycle"]["repair"] == "pending"
    assert summary["trl"] == summary["mrl"] == {"first": "not_assessed"}
    assert summary["cases"]["flow"] == "pending"
    for item in ("beam", "temperature", "loss"):
        assert summary["cases"][item] == "fixture_only"
    report = parse((root.parent / "combined/review.json").read_bytes())
    ready = report["cases"]["beam"]["readiness"]
    assert ready["analysis_inputs_ready"] and not ready["ready_for_analysis"]
    assert not ready["analysis_executed"] and ready["physical_strength_pass"] is None
    assert all(part["status"] == "assigned" for part in report["bindings"].values())
    package["cases"]["flow"]["required"] = True
    pin(root, plan["review"], package)
    (root / "system.qa.json").write_text(json.dumps(plan), encoding="utf-8")
    partial = run(root / "system.qa.json", root.parent / "partial")
    assert partial["geometry"] == "pass" and partial["exit_code"] == 2


@pytest.mark.parametrize(
    "mutation",
    [
        "geometry",
        "revision",
        "property",
        "constraints",
        "loads",
        "contact",
        "result",
        "version",
        "partial",
        "reference",
        "bytes",
    ],
)
def test_refuse_beam(fixture, mutation):
    root, plan, pkg, out = fixture
    target = pkg["receipts"]["beam"]
    fea = pkg["cases"]["beam"]["fea"]
    if mutation == "geometry":
        out["occurrences"]["rail_x"]["source"]["sha256"] = "f" * 64
    elif mutation == "revision":
        pkg["materials"][0]["revision"] = "r2"
    elif mutation == "property":
        pkg["materials"][0]["properties"]["youngs_modulus"]["status"] = "assumed"
    elif mutation in ("constraints", "loads", "contact"):
        del fea["contacts" if mutation == "contact" else mutation]
    elif mutation == "bytes":
        target["sha256"] = "a" * 64
    else:
        receipt = parse((root / target["path"]).read_bytes())
        if mutation == "result":
            receipt["handoff_sha256"] = "b" * 64
        elif mutation == "version":
            receipt["method"]["version"] = "2"
        elif mutation == "partial":
            receipt["outputs"] = {}
        else:
            del receipt["reference"]
        pin(root, target, receipt)
    report = assess(fixture)
    assert report["blocking"] and report["cases"]["beam"]["status"] == "refused"


@pytest.mark.parametrize("mutation", ["units", "stale", "changed", "range", "planned", "upstream"])
def test_exchange(fixture, mutation):
    root, plan, pkg, out = fixture
    sink = pkg["cases"]["temperature"]
    edge = sink["exchanges"]["heat"]
    if mutation == "units":
        sink["inputs"]["heat"]["unit"] = "kW"
    elif mutation == "stale":
        edge["receipt_sha256"] = "c" * 64
    elif mutation == "changed":
        pkg["cases"]["loss"]["inputs"]["duty"]["value"] = 0.1
    elif mutation == "range":
        edge["domain"]["maximum"] = 4
    elif mutation == "planned":
        edge["coupling"] = "planned"
    else:
        target = pkg["receipts"]["loss"]
        receipt = parse((root / target["path"]).read_bytes())
        receipt["outputs"]["loss"]["value"] = 6
        pin(root, target, receipt)
    report = assess(fixture)
    assert report["blocking"]
    assert report["cases"]["temperature"]["reason"] in (
        "exchange_units_value_or_domain",
        "stale_or_pending_exchange",
    )
    assert report["cases"]["beam"]["status"] == "fixture_only"


def test_rubrics_do_not_promote_or_share_levels(fixture):
    package = fixture[2]
    package["trl"]["criteria"]["first"]["disposition"] = "reviewed"
    package["mrl"]["criteria"]["first"].update(disposition="not_applicable", applicability="no production")
    result = assess(fixture)
    assert result["trl"]["level"] is result["mrl"]["level"] is None
    assert result["summary"]["trl"]["first"] == "insufficient_evidence"
    assert result["summary"]["mrl"]["first"] == "not_applicable"
    package["trl"]["criteria"]["first"]["configuration"] = "other"
    with pytest.raises(Refusal):
        assess(fixture)


def test_pending_structural_handoff(fixture):
    del fixture[2]["receipts"]["beam"]
    case = assess(fixture)["cases"]["beam"]
    assert case["status"] == "pending"
    assert case["handoff"]["occurrences"]["rail_x"]["source"]["sha256"]
    assert case["handoff"]["case"]["fea"]["constraints"]


def add_inspection(fixture, part="rail_x", value=0.05):
    """Bind a synthetic inspection to one occurrence and its unchanged handoff."""
    root, _, package, _ = fixture
    key = "inspect_" + part
    package["cases"][key] = dict(
        package["cases"]["loss"],
        discipline="system",
        occurrences=[part],
        requirement="Maximum absolute process deviation",
        analysis_type="synthetic inspection",
        limits="0.10 mm",
        outputs={"deviation": {"unit": "mm", "minimum": 0.0, "maximum": 0.10}},
    )
    handoff = assess(fixture)["cases"][key]["handoff_sha256"]
    if value is not None:
        receipt = parse((root / "loss.fixture.json").read_bytes())
        receipt.update(
            case_id=key,
            handoff_sha256=handoff,
            outputs={"deviation": {"value": value, "unit": "mm", "provenance": "synthetic"}},
        )
        target = package["receipts"][key] = {"path": key + ".json"}
        pin(root, target, receipt)
    return key


@pytest.mark.parametrize(
    ("value", "expected"), [(0.05, "met"), (0.10, "met"), (0.15, "failed"), (None, "inconclusive")]
)
def test_process_gate(fixture, value, expected):
    _, _, package, _ = fixture
    key = add_inspection(fixture, value=value)
    package["lifecycle"]["manufacturing"]["evidence"] = key
    before = assess(fixture)
    assert "process_gate" not in before["declared"] and "process_gate" not in before["summary"]
    assert before["blocking"] is (expected == "failed")
    package["process_gate"] = {"rail_x": key}
    after = assess(fixture)
    gate = after["summary"]["process_gate"]
    assert gate["status"] == expected and gate["may_advance"] is (expected == "met")
    assert gate["fixture_only"] and gate["scope"] == ["rail_x"]
    assert after["blocking"] is (expected != "met")
    for field in ("cases", "bindings", "lifecycle", "trl", "mrl"):
        assert before[field] == after[field]
    assert after["summary"]["physical_validation"] == "not_assessed"


@pytest.mark.parametrize(
    "fault", ["missing", "extra", "wrong", "stale", "physical", "geometry", "unreviewed", "partial"]
)
def test_process_gate_holds(fixture, fault):
    root, _, package, out = fixture
    key = add_inspection(fixture, value=0.15 if fault in ("unreviewed", "partial") else 0.05)
    mapping = package["process_gate"] = {"rail_x": key}
    target = package["receipts"][key]
    if fault == "missing":
        mapping.clear()
    elif fault == "extra":
        mapping["plate"] = key
    elif fault == "wrong":
        mapping["rail_x"] = "loss"
    elif fault == "stale":
        target["sha256"] = "a" * 64
    elif fault == "physical":
        package["lifecycle"]["manufacturing"]["requires"] = "physical"
    elif fault == "geometry":
        out["geometry"] = "fail"
    else:
        receipt = parse((root / target["path"]).read_bytes())
        if fault == "unreviewed":
            receipt["applicability"] = "pending"
        else:
            receipt["outputs"] = {}
        pin(root, target, receipt)
    report = assess(fixture)
    gate = report["summary"]["process_gate"]
    assert report["blocking"] and not gate["may_advance"] and gate["status"] == "inconclusive"


@pytest.mark.parametrize(("value", "status"), [(0.05, "met"), (0.15, "failed"), (None, "inconclusive")])
def test_process_gate_every_occurrence(fixture, value, status):
    _, _, package, _ = fixture
    first = add_inspection(fixture)
    other = add_inspection(fixture, "plate", value)
    package["lifecycle"]["manufacturing"]["occurrences"].append("plate")
    package["process_gate"] = {"rail_x": first, "plate": other}
    report = assess(fixture)
    gate = report["summary"]["process_gate"]
    assert gate["status"] == status and gate["may_advance"] is (status == "met")
    assert gate["scope"] == ["plate", "rail_x"]
    package["process_gate"]["plate"] = first
    assert assess(fixture)["blocking"]


def test_process_gate_respects_other_blockers(fixture):
    _, _, package, _ = fixture
    package["process_gate"] = {"rail_x": add_inspection(fixture)}
    package["cases"]["flow"]["required"] = True
    report = assess(fixture)
    gate = report["summary"]["process_gate"]
    assert gate["status"] == "met" and report["blocking"] and not gate["may_advance"]


@pytest.mark.parametrize(
    ("kind", "reviewed", "value", "expected"),
    [
        ("inspection", True, 0.05, "met"),
        ("inspection", True, 0.15, "failed"),
        ("inspection", False, 0.15, "inconclusive"),
        ("inspection", False, 0.05, "inconclusive"),
        ("analysis", True, 0.05, "inconclusive"),
    ],
)
def test_process_gate_review_contract(fixture, kind, reviewed, value, expected):
    """Mock receipt fields to test binding logic only. No inspection was performed."""
    root, _, package, _ = fixture
    key = add_inspection(fixture, value=None)
    package["fixture_only"] = False
    package["cases"] = {name: package["cases"][name] for name in (key, "operation")}
    package["receipts"] = {}
    package["cases"][key]["required_kind"] = kind
    package["process_gate"] = {"rail_x": key}
    handoff = assess(fixture)["cases"][key]["handoff_sha256"]
    receipt = parse((root / "loss.fixture.json").read_bytes())
    receipt.update(
        case_id=key,
        handoff_sha256=handoff,
        kind=kind,
        verification="verified",
        applicability="reviewed" if reviewed else "pending",
        engineering_review="reviewed",
        outputs={"deviation": {"value": value, "unit": "mm", "provenance": "mock only"}},
    )
    target = package["receipts"][key] = {"path": "mock.json"}
    pin(root, target, receipt)
    report = assess(fixture)
    gate = report["summary"]["process_gate"]
    assert gate["status"] == expected and gate["may_advance"] is (expected == "met")
    assert report["summary"]["physical_validation"] == "not_assessed"
