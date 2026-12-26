"""Local evidence interchange. Binding checks never attest engineering truth."""

from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from .engineering_materials import evidence_digest, resolve_material_assignment
from .fea.readiness import assess_readiness
from .qa_plan import Contract, Name, Pin, SHA, Text, parse, read_pin, require, Refusal

Discipline = Literal["mechanical", "electrical", "thermal", "structural", "fluid", "system"]
Kind = Literal["synthetic", "analysis", "bench", "physical", "inspection"]


class Quantity(Contract):
    value: float
    unit: Text
    provenance: Text


class Domain(Contract):
    unit: Text
    minimum: float
    maximum: float

    def contains(self, quantity):
        return self.unit == quantity.unit and self.minimum <= quantity.value <= self.maximum

    @model_validator(mode="after")
    def ordered(self):
        if self.minimum > self.maximum:
            raise ValueError("inverted domain")
        return self


class Exchange(Contract):
    source: Name
    output: Name
    receipt_sha256: SHA
    domain: Domain
    mapping: Text
    regime: Text
    coupling: Literal["one_way", "iterated", "planned"]
    assumptions: Text


class Method(Contract):
    name: Text
    version: Text


class Case(Contract):
    discipline: Discipline
    requirement: Text
    analysis_type: Text
    method: Method
    load_case: Text
    occurrences: list[Name] = Field(min_length=1)
    limits: Text
    assumptions: Text
    fallback: Text
    reviewer_role: Text
    inputs: dict[Name, Quantity] = Field(min_length=1)
    outputs: dict[Name, Domain] = Field(min_length=1)
    exchanges: dict[Name, Exchange] = Field(default_factory=dict)
    fea: dict | None = None
    required_kind: Kind
    required: bool


class Receipt(Contract):
    schema_version: Literal["cadclaw.case_result.v1"]
    case_id: Name
    handoff_sha256: SHA
    method: Method
    kind: Kind
    outputs: dict[Name, Quantity]
    evidence: list[Text] = Field(min_length=1)
    model_reviewer: Text
    solution_reviewer: Text
    applicability_reviewer: Text
    reference: Text
    verification: Literal["pending", "verified", "failed", "fixture_only"]
    engineering_review: Literal["pending", "reviewed", "rejected", "fixture_only"]
    applicability: Literal["pending", "reviewed", "rejected", "fixture_only"]
    executed_by: Text
    timestamp: Text


class Context(Contract):
    system: Text
    manufacturing: Text
    technology: Text
    deployment: Text
    duty_cycles: list[Text] = Field(min_length=1)
    failure_cases: list[Text] = Field(min_length=1)
    interfaces: list[Text] = Field(min_length=1)


class Lifecycle(Contract):
    requirement: Text
    occurrences: list[Name] = Field(min_length=1)
    requires: Literal["cad", "review", "physical"]
    evidence: Name | None = None
    gap: Text
    required: bool


class Criterion(Contract):
    assessor: Text
    timestamp: Text
    configuration: Name
    criterion: Text
    applicability: Text
    assumptions: Text
    evidence: list[Name]
    gaps: list[Text]
    disposition: Literal["not_assessed", "insufficient_evidence", "not_applicable", "reviewed"]


class Rubric(Contract):
    criteria_version: Text
    criteria: dict[Name, Criterion] = Field(min_length=1)


class Package(Contract):
    schema_version: Literal["cadclaw.system_review.v1"]
    revision: Name
    fixture_only: bool
    context: Context
    materials: list[dict]
    assignments: list[dict]
    assignment_source: Text
    uncertainty: Text
    environment: Text
    cases: dict[Name, Case]
    receipts: dict[Name, Pin]
    lifecycle: dict[Name, Lifecycle]
    process_gate: dict[Name, Name] | None = None
    trl: Rubric
    mrl: Rubric


def dated(value):
    require(
        datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None, "timestamp_requires_zone"
    )


def bindings(package, out):
    result = {}
    for oid, part in out["occurrences"].items():
        source = part["source"]
        identity = dict(
            source_ref=source["path"],
            source_sha256=source["sha256"],
            source_revision="sha256:" + source["sha256"],
            instance_id=oid,
        )
        try:
            record = resolve_material_assignment(package.materials, package.assignments, **identity)
        except (ValueError, TypeError, AttributeError):
            record = dict(status="invalid", source_identity=identity)
        result[oid] = {
            **part,
            **record,
            "units": "mm",
            "assignment_source": package.assignment_source,
            "uncertainty": package.uncertainty,
            "environment": package.environment,
        }
    return result


def check_exchange(edge, upstream, value):
    require(
        edge.coupling != "planned"
        and upstream["status"] in ("bound", "fixture_only")
        and edge.receipt_sha256 == upstream["receipt_sha256"],
        "stale_or_pending_exchange",
    )
    source = upstream["result"]["outputs"].get(edge.output)
    require(
        source
        and value
        and edge.domain.contains(value)
        and value.value == source["value"]
        and value.unit == source["unit"],
        "exchange_units_value_or_domain",
    )


def check_result(case, receipt, identity, key, fixture):
    require(
        receipt.case_id == key and receipt.handoff_sha256 == identity and receipt.method == case.method,
        "result_binding",
    )
    require(receipt.kind == case.required_kind and (fixture or receipt.kind != "synthetic"), "evidence_kind")
    require(receipt.outputs.keys() == case.outputs.keys(), "partial_result")
    dated(receipt.timestamp)
    for name, value in receipt.outputs.items():
        require(value.unit == case.outputs[name].unit, "result_units")
        if not case.outputs[name].contains(value):
            return "outside_limits"
    if fixture:
        require(receipt.kind == "synthetic", "fixture_only")
    if receipt.kind == "synthetic":
        require(
            receipt.verification == receipt.applicability == receipt.engineering_review == "fixture_only",
            "synthetic_overclaim",
        )
        return "fixture_only"
    if (receipt.verification, receipt.engineering_review, receipt.applicability) != (
        "verified",
        "reviewed",
        "reviewed",
    ):
        return "insufficient_evidence"
    return "bound"


def assess_case(root, key, case, package, parts, prior, geometry):
    row = {"status": "pending", "local_execution": False}
    try:
        require(all(i in parts for i in case.occurrences), "missing_occurrence")
        mapping = {i: parts[i] for i in case.occurrences}
        handoff = dict(
            schema_version="cadclaw.handoff.v1",
            case_id=key,
            revision=package.revision,
            fixture_only=package.fixture_only,
            context=package.context.model_dump(),
            occurrences=mapping,
            case=case.model_dump(),
            geometry=geometry,
        )
        row.update(handoff=handoff, handoff_sha256=evidence_digest(handoff))
        if case.discipline == "structural" and case.required_kind in ("analysis", "synthetic"):
            require(case.fea and len(mapping) == 1, "single_member_inputs_required")
            member = next(iter(mapping.values()))
            require(member["status"] == "assigned", "material_binding")
            require(
                case.fea.get("analysis_kind") == case.analysis_type
                and not {"material", "assignment", "source_identity"}.intersection(case.fea),
                "fea_identity",
            )
            inputs = {**case.fea, **{k: member[k] for k in ("material", "assignment", "source_identity")}}
            if "solver" in inputs:
                solver = inputs["solver"]["value"]
                require(
                    (solver["name"], solver["version"]) == (case.method.name, case.method.version),
                    "solver_identity",
                )
            ready = row["readiness"] = assess_readiness(inputs)
            require(ready["analysis_inputs_ready"], "incomplete_model")
        for name, edge in case.exchanges.items():
            require(edge.source in prior, "unresolved_dependency")
            require(package.fixture_only or prior[edge.source]["status"] == "bound", "unverified_dependency")
            check_exchange(edge, prior[edge.source], case.inputs.get(name))
        require(geometry["status"] == "pass", "geometry_unaccepted")
        if key in package.receipts:
            pin = package.receipts[key]
            receipt = Receipt.model_validate(parse(read_pin(root, pin)))
            row.update(receipt_sha256=pin.sha256, result=receipt.model_dump())
            row["status"] = check_result(case, receipt, row["handoff_sha256"], key, package.fixture_only)
    except Refusal as exc:
        row.update(status="refused", reason=str(exc))
    except (ValueError, TypeError, OSError, AttributeError, KeyError):
        row.update(status="refused", reason="invalid_case_evidence")
    return row


def lifecycle(package, out, cases):
    records = {}
    for name, item in package.lifecycle.items():
        ids = set(item.occurrences)
        if not ids <= out["occurrences"].keys():
            records[name] = {**item.model_dump(), "status": "inconclusive"}
            continue
        status = "pending"
        if item.evidence and item.requires == "cad":
            check = out["requirements"].get(item.evidence)
            require(check and ids <= set(check["parts"]), "invalid_service_check")
            status = check["status"]
        elif item.evidence:
            case = package.cases.get(item.evidence)
            require(case and ids <= set(case.occurrences), "invalid_service_case")
            if cases[item.evidence]["status"] == "bound" and (
                item.requires != "physical" or case.required_kind == "physical"
            ):
                status = "review_record_attached"
        records[name] = {**item.model_dump(), "status": status}
    return records


def rubric(view, revision, records, fixture):
    result = view.model_dump()
    result["level"] = None
    for key, item in view.criteria.items():
        dated(item.timestamp)
        require(item.configuration == revision and set(item.evidence) <= records.keys(), "criterion_binding")
        disposition = item.disposition
        if disposition == "reviewed" and (
            fixture
            or not item.evidence
            or item.gaps
            or any(records[e]["status"] not in ("pass", "review_record_attached") for e in item.evidence)
        ):
            disposition = "insufficient_evidence"
        result["criteria"][key]["effective_disposition"] = disposition
    return result


def load_package(root, plan):
    package = Package.model_validate(parse(read_pin(root, plan.review)))
    require(
        package.revision == plan.revision and package.receipts.keys() <= package.cases.keys(),
        "review_revision_or_case",
    )
    for case in package.cases.values():
        require(set(case.occurrences) <= plan.baseline.parts.keys(), "unknown_case_occurrence")
        require(set(case.exchanges) <= case.inputs.keys(), "unknown_exchange_input")
    return package


def process_gate(package, cases, geometry, blocking):
    """Evaluate a strict per-occurrence inspection gate for the declared manufacturing scope.

    Each occurrence needs its own system case. A fixture verdict advances only
    the fixture exercise. It cannot change a lifecycle record or authorize production.
    """
    item = package.lifecycle.get("manufacturing")
    scope = sorted(set(item.occurrences)) if item else []
    mapping = package.process_gate
    valid = (
        item is not None
        and item.requires != "cad"
        and len(scope) == len(item.occurrences)
        and set(scope) == mapping.keys()
        and (not item.evidence or set(mapping.values()) == {item.evidence})
    )
    verdicts = {part: "inconclusive" for part in scope}
    if valid and geometry == "pass":
        for part, key in mapping.items():
            case = package.cases.get(key)
            if not case or case.discipline != "system" or case.occurrences != [part]:
                continue
            if item.requires == "physical" and case.required_kind != "physical":
                continue
            row = cases[key]
            if row["status"] not in ("bound", "fixture_only", "outside_limits"):
                continue
            # The legacy result can report a limit violation before checking
            # every unit and review flag. Require complete evidence either way.
            result = row["result"]
            if any(result["outputs"][k]["unit"] != domain.unit for k, domain in case.outputs.items()):
                continue
            flags = (result["verification"], result["engineering_review"], result["applicability"])
            if package.fixture_only:
                if result["kind"] != "synthetic" or flags != ("fixture_only",) * 3:
                    continue
            elif result["kind"] not in ("inspection", "physical", "bench") or flags != (
                "verified", "reviewed", "reviewed"
            ):
                continue
            verdicts[part] = "failed" if row["status"] == "outside_limits" else "met"
    states = set(verdicts.values())
    status = "failed" if "failed" in states else "met" if states == {"met"} else "inconclusive"
    return dict(
        scope=scope,
        occurrences=verdicts,
        status=status,
        may_advance=status == "met" and not blocking,
        fixture_only=package.fixture_only,
    )


def review(root, plan, out, package=None):
    package = package or load_package(root, plan)
    parts = bindings(package, out)
    geometry = dict(
        lineage=plan.lineage,
        spec=plan.spec.model_dump(),
        sources=plan.sources,
        connectors=plan.connectors.model_dump() if plan.connectors else None,
        occurrences_sha256=evidence_digest(out["occurrences"]),
        status=out["geometry"],
    )
    cases = {}
    # JSON object order is irrelevant. Iterations must be unrolled as versioned cases.
    pending = set(package.cases)
    while pending:
        ready = sorted(
            k for k in pending if all(e.source in cases for e in package.cases[k].exchanges.values())
        )
        require(ready, "cycle_or_missing_source")
        for key in ready:
            cases[key] = assess_case(root, key, package.cases[key], package, parts, cases, geometry)
            pending.remove(key)
    records = lifecycle(package, out, cases)
    views = {
        k: rubric(getattr(package, k), package.revision, records, package.fixture_only)
        for k in ("trl", "mrl")
    }
    blocking = any(
        row["status"] in ("refused", "outside_limits")
        or package.cases[k].required
        and row["status"] != "bound"
        for k, row in cases.items()
    )
    blocking |= any(
        row["required"] and row["status"] not in ("pass", "review_record_attached")
        for row in records.values()
    )
    summary = {
        "fixture_only": package.fixture_only,
        "local_solves": 0,
        "case_reasons": {k: row["reason"] for k, row in cases.items() if "reason" in row},
        "material_status": {k: row["status"] for k, row in parts.items()},
        "physical_validation": "not_assessed",
        "cases": {k: row["status"] for k, row in cases.items()},
        "lifecycle": {k: row["status"] for k, row in records.items()},
        **{k: {i: r["effective_disposition"] for i, r in v["criteria"].items()} for k, v in views.items()},
    }
    if package.process_gate is not None:
        gate = process_gate(package, cases, out["geometry"], blocking)
        summary["process_gate"] = gate
        blocking |= not gate["may_advance"]
    return dict(
        schema_version="cadclaw.review_result.v1",
        declared=package.model_dump(exclude={"process_gate"} if package.process_gate is None else set()),
        bindings=parts,
        cases=cases,
        lifecycle=records,
        summary=summary,
        blocking=blocking,
        **views,
    )
