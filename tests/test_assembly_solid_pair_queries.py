"""Opt-in assembly caller contracts; only the explicitly named native test loads CAD."""
from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
import yaml

from cadclaw import assembly_compiler as compiler
from cadclaw.findings import ConfidenceBudget, Finding, Report, Severity


def _completed_meta(relation="separated"):
    query = {"schema": "cadclaw.solid_pair_query.v1", "execution_status": "completed",
             "relation": relation, "minimum_distance_mm": 2.0 if relation == "separated" else 0.0,
             "intersection_volume_mm3": 0.25 if relation == "intersecting" else 0.0,
             "opaque_test_field": {"preserve": True}}
    return {"schema": "cadclaw.selected_solid_pair_queries.v1", "checked": True,
            "execution_complete": True, "coverage_complete": True, "error_code": None,
            "counts": {"requested": 1, "returned": 1, "qualified": 1, "unresolved": 0,
                       "failed": 0, "timed_out": 0, "cancelled": 0, "not_attempted": 0},
            "pair_results": [{"pair": ["a", "b"], "status": "returned", "error_code": None,
                              "request_sha256": "a" * 64, "query": query}],
            "settings": {}, "limits": {}}


@pytest.fixture
def caller_environment(monkeypatch, tmp_path):
    source = tmp_path / "authored.step"
    source.write_bytes(b"inert source fixture; fake tests never load CAD")
    manifest = tmp_path / "components.yaml"
    manifest.write_text("components: []\n", encoding="utf-8")
    connector = tmp_path / "connectors.yaml"
    connector.write_text("schema_version: connector_metadata.v0.1\ncomponents: []\n", encoding="utf-8")
    override = tmp_path / "override.yaml"
    override.write_bytes(connector.read_bytes())
    spec_file = tmp_path / "assembly.yaml"
    spec = {"schema_version": "assembly_spec.v0.1",
            "meta": {"project": "Caller control", "assembly_id": "caller-control"},
            "manifests": [manifest.as_posix()], "connector_metadata": connector.as_posix(),
            "outputs": {"step": (tmp_path / "out.step").as_posix(), "views_dir": (tmp_path / "views").as_posix()},
            "instances": [{"id": name, "role": "fixture", "source_path": source.as_posix(),
                           "transform": {"translate_mm": [index * 12, 0, 0]}}
                          for index, name in enumerate(("a", "b", "c"))],
            "validation": {"run_checks": ["solid_pair_queries"],
                           "solid_pair_queries": {"pairs": [["a", "b"]]}}}
    def save():
        spec_file.write_text(yaml.safe_dump(spec), encoding="utf-8")
    save()
    state = SimpleNamespace(spec=spec, spec_file=spec_file, source=source, manifest=manifest,
                            connector=connector, override=override, calls=[], save=save,
                            build_overall=Severity.PASS, on_build=None, on_dispatch=None,
                            response=_completed_meta(), transform_override=None, identity_override=None)
    def build(path, **kwargs):
        plan = compiler.plan_assembly_build(path, connector_metadata_path=kwargs.get("connector_metadata_path"))
        if kwargs.get("_source_geometry") is not None:
            kwargs["_source_geometry"].capture_plan(plan)
        instances = [asdict(value) for value in plan.instances]
        if state.transform_override is not None:
            instances[1]["transform"] = state.transform_override
        if state.on_build:
            state.on_build()
        return Report(overall=state.build_overall,
                      findings=[Finding(id="test.build_failed", category="assemble", severity=Severity.FAIL,
                                        message="Fake build failed")] if state.build_overall == Severity.FAIL else [],
                      confidence_budget=ConfidenceBudget(not_checked=["interference"]),
                      meta={"resolved_instances": instances, "assembly_id": state.identity_override or "caller-control",
                            "active_variant": None})
    def dispatch(plan, config, **kwargs):
        state.calls.append({"plan": deepcopy(plan), "config": deepcopy(config), **kwargs})
        if state.on_dispatch:
            state.on_dispatch()
        return deepcopy(state.response)
    monkeypatch.setattr(compiler, "run_assembly_build", build)
    monkeypatch.setitem(sys.modules, "cadclaw.geometry_query_jobs", SimpleNamespace(run_selected_solid_pairs=dispatch))
    def unexpected_native(*args, **kwargs):
        pytest.fail("the selected-pair caller must not import placed shapes in its parent")
    monkeypatch.setattr(compiler, "_placed_instance_shapes", unexpected_native)
    return state


def _round(state, **kwargs):
    return compiler.run_assembly_check_round(state.spec_file, render_views=False, write_inventory=False, **kwargs)


def test_configuration_section_alone_does_not_enable_queries(caller_environment):
    state = caller_environment
    state.spec["validation"]["run_checks"] = []
    state.save()
    report = _round(state)
    assert not state.calls
    assert "solid_pair_queries" not in report.meta["validation"]
    assert not any("solid-pair" in text for text in report.confidence_budget.checked + report.confidence_budget.not_checked)


def test_opt_in_binds_actual_build_identities_sources_and_context(caller_environment):
    state = caller_environment
    # An independently resolved build can differ from the caller's initial parsed transforms.
    state.transform_override = {"translate_mm": [55, 2, 3], "rotate_deg": [0, 0, 90],
                                "scale": 1.0, "source_origin_mm": [0, 0, 0]}
    cancel = lambda: False
    report = _round(state, connector_metadata_path=state.override, solid_pair_cancel_requested=cancel)
    assert len(state.calls) == 1
    call = state.calls[0]
    assert call["plan"]["instances"][1]["transform"] == state.transform_override
    assert all(Path(item["resolved_path"]).is_absolute() for item in call["plan"]["instances"])
    assert call["source_snapshots"] == {str(state.source.resolve()): hashlib.sha256(state.source.read_bytes()).hexdigest()}
    context = call["context"]
    assert context["assembly_id"] == "caller-control" and context["active_variant"] is None
    assert set(context["input_sha256"]) == {str(p.resolve()) for p in (state.spec_file, state.manifest, state.connector, state.override)}
    assert context["spec_sha256"] == hashlib.sha256(state.spec_file.read_bytes()).hexdigest()
    assert call["cancel_requested"] is cancel
    result = report.meta["validation"]["solid_pair_queries"]
    assert result == state.response  # Primitive payload is not rewritten by the caller.
    assert "selected solid-pair static geometry queries" in report.confidence_budget.checked
    assert "interference" in report.confidence_budget.not_checked
    assert "whole-assembly clearance from selected solid pairs" in report.confidence_budget.not_checked
    assert not any("solid_pair_queries (not yet wired" in text for text in report.confidence_budget.not_checked)


@pytest.mark.parametrize("reason", ["dry_run", "build_failed"])
def test_skipped_round_never_dispatches(caller_environment, reason):
    state = caller_environment
    if reason == "build_failed":
        state.build_overall = Severity.FAIL
    report = _round(state, dry_run=reason == "dry_run")
    assert not state.calls
    meta = report.meta["validation"]["solid_pair_queries"]
    assert not meta["checked"] and not meta["coverage_complete"] and not meta["execution_complete"]
    assert meta["error_code"] == reason
    assert meta["counts"]["not_attempted"] == meta["counts"]["requested"] == 1
    assert not any("selected solid-pair" in item for item in report.confidence_budget.checked)


@pytest.mark.parametrize("dependency", ["spec_file", "manifest", "connector", "override", "source"])
def test_dependency_change_during_build_blocks_dispatch(caller_environment, dependency):
    state = caller_environment
    path = getattr(state, dependency)
    state.on_build = lambda: path.write_bytes(path.read_bytes() + b"\n# changed during fake build\n")
    report = _round(state, connector_metadata_path=state.override)
    assert not state.calls
    meta = report.meta["validation"]["solid_pair_queries"]
    assert meta["error_code"] == "caller_context_changed"
    assert not meta["checked"] and report.overall == Severity.FAIL


def test_deleted_dependency_blocks_dispatch(caller_environment):
    state = caller_environment
    state.on_build = state.manifest.unlink
    report = _round(state)
    assert not state.calls
    assert report.meta["validation"]["solid_pair_queries"]["error_code"] == "caller_context_changed"


def test_snapshot_failure_is_redacted_and_never_dispatches(caller_environment, monkeypatch):
    state = caller_environment
    def fail(*args, **kwargs):
        raise RuntimeError("DO_NOT_LOG_CONTEXT_EXCEPTION")
    monkeypatch.setattr(compiler, "_capture_solid_pair_context", fail)
    report = _round(state)
    assert not state.calls
    assert report.meta["validation"]["solid_pair_queries"]["error_code"] == "caller_context_unavailable"
    assert "DO_NOT_LOG_CONTEXT_EXCEPTION" not in json.dumps(report.to_dict())


def test_mismatched_build_identity_blocks_dispatch(caller_environment):
    state = caller_environment
    state.identity_override = "other-assembly"
    report = _round(state)
    assert not state.calls
    assert report.meta["validation"]["solid_pair_queries"]["error_code"] == "caller_context_changed"


@pytest.mark.parametrize("dependency", ["spec_file", "source"])
def test_post_dispatch_drift_retains_consumed_results_but_invalidates_acceptance(caller_environment, dependency):
    state = caller_environment
    path = getattr(state, dependency)
    state.on_dispatch = lambda: path.write_bytes(path.read_bytes() + b"\nchanged during query\n")
    report = _round(state)
    assert len(state.calls) == 1
    meta = report.meta["validation"]["solid_pair_queries"]
    assert not meta["checked"] and not meta["coverage_complete"]
    assert meta["result_identity_valid"] is False
    assert meta["pair_results"] == state.response["pair_results"]
    assert meta["error_code"] == "caller_context_changed"
    assert report.overall == Severity.FAIL


@pytest.mark.parametrize("outcome", ["unresolved", "failed", "timed_out", "cancelled", "not_attempted"])
def test_partial_or_unresolved_queries_never_claim_selected_pair_clearance(caller_environment, outcome):
    state = caller_environment
    state.response["checked"] = False
    state.response["coverage_complete"] = False
    state.response["counts"]["qualified"] = 0
    state.response["counts"][outcome] = 1
    if outcome == "unresolved":
        state.response["pair_results"][0]["query"]["relation"] = "unresolved"
    else:
        state.response["execution_complete"] = False
        state.response["counts"]["returned"] = 0
        state.response["pair_results"][0].update(status=outcome, query=None)
    report = _round(state)
    assert report.overall in (Severity.WARN, Severity.FAIL)
    assert any(item.id.startswith("solid_pair_queries.") for item in report.findings)
    assert "selected solid-pair static geometry queries" not in report.confidence_budget.checked
    assert report.meta["validation"]["solid_pair_queries"] == state.response


def test_intersecting_is_a_warning_diagnostic_without_rewriting_measurement(caller_environment):
    state = caller_environment
    state.response = _completed_meta("intersecting")
    report = _round(state)
    assert report.overall == Severity.WARN
    finding = next(item for item in report.findings if item.id == "solid_pair_queries.intersecting")
    assert finding.evidence["pairs"][0]["intersection_volume_mm3"] == 0.25
    assert report.meta["validation"]["solid_pair_queries"] == state.response


def test_new_check_does_not_replace_legacy_interference(caller_environment, monkeypatch):
    state = caller_environment
    state.spec["validation"]["run_checks"].append("interference")
    state.save()
    legacy = {"checked": False, "reason": "screening_only", "screened_pairs": 3}
    monkeypatch.setattr(compiler, "_run_spec_interference", lambda *args, **kwargs: ([], legacy))
    report = _round(state)
    assert report.meta["validation"]["interference"] == legacy
    assert report.meta["validation"]["solid_pair_queries"] == state.response
    assert "exact interference for bbox-screened pairs" in report.confidence_budget.not_checked


def test_invalid_configuration_supervisor_result_is_not_a_pass(caller_environment):
    state = caller_environment
    state.response.update(checked=False, coverage_complete=False, error_code="invalid_configuration")
    state.response["counts"].update(returned=0, qualified=0, not_attempted=1)
    state.response["pair_results"] = []
    report = _round(state)
    assert report.overall == Severity.FAIL
    assert report.meta["validation"]["solid_pair_queries"]["error_code"] == "invalid_configuration"


def test_native_authored_two_part_check_round_uses_isolated_pair_query(tmp_path):
    cq = pytest.importorskip("cadquery")
    from cadclaw.geometry_queries import query_solid_pair
    source = Path(__file__).resolve().parents[1] / "examples/relative_placement/parts/plate.step"
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    assert before == "0318632ddd9fb62a2539837f968088a53166b454bd86b6aed38a0f43f2923aa8"
    spec = {"schema_version": "assembly_spec.v0.1", "meta": {"project": "Native caller control", "assembly_id": "native-pair"},
            "outputs": {"step": (tmp_path / "assembly.step").as_posix(), "views_dir": (tmp_path / "views").as_posix()},
            "instances": [{"id": name, "role": "authored", "source_path": source.as_posix(),
                           "transform": {"translate_mm": [offset, 0, 0]}} for name, offset in (("a", 0), ("b", 12))],
            "validation": {"run_checks": ["solid_pair_queries"], "solid_pair_queries": {"pairs": [["a", "b"]]}}}
    path = tmp_path / "assembly.yaml"
    path.write_text(yaml.safe_dump(spec), encoding="utf-8")
    report = compiler.run_assembly_check_round(path, render_views=False, write_inventory=False)
    meta = report.meta["validation"]["solid_pair_queries"]
    assert meta["checked"] and meta["coverage_complete"], meta
    assert meta["counts"]["requested"] == meta["counts"]["returned"] == meta["counts"]["qualified"] == 1
    row = meta["pair_results"][0]
    assert row["pair"] == ["a", "b"] and len(row["request_sha256"]) == 64
    assert row["query"]["execution_status"] == "completed" and row["query"]["relation"] == "separated"
    assert row["query"]["minimum_distance_mm"] == pytest.approx(2, abs=1e-7)
    assert row["query"]["intersection_volume_mm3"] == pytest.approx(0, abs=1e-10)
    built = {item["id"]: item for item in report.meta["build"]["resolved_instances"]}
    assert [item["instance_id"] for item in row["operands"]] == ["a", "b"]
    for operand in row["operands"]:
        assert operand["source_sha256"] == before
        assert Path(operand["resolved_path"]) == source.resolve()
        assert operand["source_ref"] == source.as_posix()
        assert operand["transform"] == built[operand["instance_id"]]["transform"]
    imported = cq.importers.importStep(str(source)).solids().vals()
    assert len(imported) == 1
    direct = query_solid_pair(imported[0].copy(), imported[0].translate((12, 0, 0)))
    assert row["query"]["relation"] == direct["relation"]
    assert row["query"]["execution_status"] == direct["execution_status"]
    assert row["query"]["tolerances"] == direct["tolerances"]
    assert row["query"]["minimum_distance_mm"] == pytest.approx(direct["minimum_distance_mm"], abs=1e-7)
    assert row["query"]["intersection_volume_mm3"] == pytest.approx(direct["intersection_volume_mm3"], abs=1e-10)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    json.dumps(report.to_dict(), allow_nan=False)


def test_unexpected_supervisor_failure_is_redacted_without_inventing_unattempted_work(caller_environment):
    state = caller_environment
    def fail():
        raise RuntimeError("DO_NOT_LOG_SUPERVISOR_EXCEPTION")
    state.on_dispatch = fail
    report = _round(state)
    meta = report.meta["validation"]["solid_pair_queries"]
    assert meta["error_code"] == "supervisor_failed" and meta["attempts_unknown"] is True
    assert meta["counts"]["failed"] == 1 and meta["counts"]["not_attempted"] == 0
    assert not meta["checked"] and report.overall == Severity.FAIL
    assert "DO_NOT_LOG_SUPERVISOR_EXCEPTION" not in json.dumps(report.to_dict())
