"""Pure, opt-in comparison of frozen project builds, not topology matching.

Occurrence IDs are caller-authored identity within an explicit lineage. Source
byte changes do not establish geometric changes or persistent group/face IDs.
The existing Report envelope carries diagnostic events and global coverage.
"""
from __future__ import annotations

from copy import deepcopy
import math

from .build_snapshot import validate_build_snapshot
from .findings import ConfidenceBudget, Finding, Report, Severity
from .project import content_hash, world_placements

SCHEMA = "cadclaw.revision_report.v1"
TRANSLATION_TOLERANCE_M = 1e-9
ROTATION_MATRIX_TOLERANCE = 1e-10
_METRICS = {"volume_m3": "m^3", "area_m2": "m^2", "centroid_m": "m",
            "inertia_centroid_m5": "m^5"}


def _groups(snapshot):
    geometry = snapshot["geometry"] or {}
    return {g["instance_id"]: (i, g) for i, g in enumerate(geometry.get("groups", []))}


def _side(snapshot, instance_id):
    occurrences = snapshot["manifest"]["occurrences"]
    found = next(((i, o) for i, o in enumerate(occurrences) if o["id"] == instance_id), None)
    if found is None:
        return {"snapshot_id": snapshot["snapshot_id"], "selector": None,
                "occurrence_pointer": None, "geometry_pointer": None}
    index, occurrence = found
    source = next((s for s in snapshot["manifest"]["sources"]
                   if s["id"] == occurrence["source_id"]), None)
    group = _groups(snapshot).get(instance_id)
    return {"snapshot_id": snapshot["snapshot_id"],
            "selector": {"instance_id": instance_id, "group_index": occurrence["group_index"]},
            "occurrence_pointer": f"/manifest/occurrences/{index}",
            "geometry_pointer": f"/geometry/groups/{group[0]}" if group else None,
            "source": {k: source[k] for k in ("id", "sha256", "revision")} if source else None}


def _placement_changed(a, b):
    return (any(abs(x-y) > TRANSLATION_TOLERANCE_M for x, y in zip(a["translation_m"], b["translation_m"]))
            or any(abs(a["rotation"][i][j]-b["rotation"][i][j]) > ROTATION_MATRIX_TOLERANCE
                   for i in range(3) for j in range(3)))


def _difference(a, b):
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [_difference(x, y) for x, y in zip(a, b)]
    if isinstance(a, bool) or isinstance(b, bool) or not isinstance(a, (float, int)) or not isinstance(b, (float, int)):
        raise ValueError("numeric evidence requires matching finite values")
    value = b-a
    if not math.isfinite(value):
        raise ValueError("numeric delta is not finite")
    return value


def _numeric_evidence(before, after, instance_id, comparable):
    if not comparable:
        return {"status": "not_comparable", "reason": "source_or_group_selector_changed", "metrics": {}}
    a, b = _groups(before).get(instance_id), _groups(after).get(instance_id)
    if not a or not b:
        return {"status": "unavailable", "reason": "missing_group_evidence", "metrics": {}}
    ga, gb = a[1], b[1]
    ca, cb = ga["component_sum"], gb["component_sum"]
    if any(c.get("execution_status") != "completed" or c.get("coverage", {}).get("complete_geometry") is not True
           for c in (ca, cb)):
        return {"status": "unavailable", "reason": "incomplete_geometry", "metrics": {}}
    values = {key: (ca[key], cb[key], unit) for key, unit in _METRICS.items()}
    values["bounds_m"] = (ga["bounds_m"], gb["bounds_m"], "m")
    metrics = {}
    for key, (old, new, unit) in values.items():
        try:
            delta = _difference(old, new)
        except ValueError:
            return {"status": "unavailable", "reason": "nonfinite_numeric_delta", "metrics": {}}
        metrics[key] = {"before": deepcopy(old), "after": deepcopy(new), "delta": delta, "unit": unit}
    return {"status": "compared", "scope": "group_component_sum_not_union", "frame": "world",
            "physical_properties_compared": False, "metrics": metrics}


def compare_builds(before, after) -> Report:
    """Compare validated snapshots in one lineage without reading source files.

    Added/removed/moved/modified counts concern explicit occurrence declarations;
    events can overlap. Unchanged means no detected declaration/reported-metric
    change, never physical equivalence. Malformed snapshots or incompatible
    lineages raise ValueError; valid incomplete builds return a FAIL report.
    """
    before, after = validate_build_snapshot(before), validate_build_snapshot(after)
    if before["lineage_id"] != after["lineage_id"]:
        raise ValueError("revision comparison requires the same explicit lineage_id")
    ma, mb = before["manifest"], after["manifest"]
    oa = {o["id"]: o for o in ma["occurrences"]}
    ob = {o["id"]: o for o in mb["occurrences"]}
    sa = {s["id"]: s for s in ma["sources"]}
    sb = {s["id"]: s for s in mb["sources"]}
    wa, wb = world_placements(ma), world_placements(mb)
    all_ids = sorted(oa.keys() | ob.keys())
    added, removed = sorted(ob.keys()-oa.keys()), sorted(oa.keys()-ob.keys())
    moved, modified, unchanged, ambiguous = set(), set(), set(), set()
    findings = []

    def emit(kind, evidence, *, severity=Severity.WARN):
        evidence = deepcopy(evidence)
        evidence.setdefault("before_snapshot_id", before["snapshot_id"])
        evidence.setdefault("after_snapshot_id", after["snapshot_id"])
        evidence["event_id"] = "revision-" + content_hash({"kind": kind, "evidence": evidence})
        findings.append(Finding(id="revision." + kind, category="revision", severity=severity,
                                message="Build revision " + kind.replace("_", " "), evidence=evidence))

    complete = before["execution_status"] == after["execution_status"] == "completed"
    if not complete:
        emit("incomplete", {"instance_ids": [], "before_status": before["execution_status"],
             "after_status": after["execution_status"], "before_coverage": before["coverage"],
             "after_coverage": after["coverage"]}, severity=Severity.FAIL)
    for kind, ids in (("added", added), ("removed", removed)):
        for oid in ids:
            emit(kind, {"instance_ids": [oid], "before": _side(before, oid), "after": _side(after, oid)})
    for oid in sorted(oa.keys() & ob.keys()):
        a, b = oa[oid], ob[oid]
        source_a, source_b = sa.get(a["source_id"]), sb.get(b["source_id"])
        evidence = {"instance_ids": [oid], "before": _side(before, oid), "after": _side(after, oid)}
        comparable = bool(source_a and source_b and source_a["sha256"] == source_b["sha256"]
                          and a["group_index"] == b["group_index"])
        numeric = (_numeric_evidence(before, after, oid, comparable) if source_a or source_b
                   else {"status": "not_applicable", "reason": "hierarchy_only", "metrics": {}})
        if _placement_changed(wa[oid], wb[oid]):
            moved.add(oid)
            emit("moved", {**evidence, "world_placement_before": wa[oid], "world_placement_after": wb[oid],
                           "geometry_comparison": numeric})
        changes = []
        for field, reason in (("source_id", "source_id"), ("group_index", "group_selector"),
                              ("parent_id", "hierarchy")):
            if a[field] != b[field]:
                changes.append({"reason": reason, "before": a[field], "after": b[field]})
        if _placement_changed(a["transform"], b["transform"]):
            changes.append({"reason": "local_transform", "before": a["transform"], "after": b["transform"]})
        if source_a and source_b:
            for field, reason in (("sha256", "source_bytes"), ("path", "source_path"), ("revision", "source_revision")):
                if source_a[field] != source_b[field]:
                    changes.append({"reason": reason, "before": source_a[field], "after": source_b[field]})
            if not comparable:
                ambiguous.add(oid)
                emit("ambiguous", {**evidence, "reason": "unverified_group_continuity",
                                   "geometry_comparison": numeric})
        if numeric["status"] == "compared" and any(v["before"] != v["after"] for v in numeric["metrics"].values()):
            changes.append({"reason": "reported_geometry_values", "meaning": "numeric_evidence_change_not_topology_proof"})
        if numeric.get("reason") == "nonfinite_numeric_delta":
            complete = False
            emit("incomplete", {**evidence, "reason": "nonfinite_numeric_delta"}, severity=Severity.FAIL)
        if changes:
            modified.add(oid)
            emit("modified", {**evidence, "changes": changes, "geometry_comparison": numeric})
        elif oid not in moved:
            unchanged.add(oid)

    # Candidate buckets avoid a quadratic all-pairs matching search. No rename
    # is accepted, including the apparently unique one-to-one case.
    def buckets(ids, occurrences, sources):
        result = {}
        for oid in ids:
            o = occurrences[oid]
            if o["source_id"] is not None:
                key = (sources[o["source_id"]]["sha256"], o["group_index"])
                result.setdefault(key, []).append(oid)
        return result
    old, new = buckets(removed, oa, sa), buckets(added, ob, sb)
    for key in sorted(old.keys() & new.keys()):
        ids = sorted(old[key] + new[key]); ambiguous.update(ids)
        emit("ambiguous", {"instance_ids": ids, "reason": "unmatched_occurrence_identity_candidates",
             "source_sha256": key[0], "group_index": key[1], "rename_inferred": False,
             "before_candidates": [_side(before, oid) for oid in old[key]],
             "after_candidates": [_side(after, oid) for oid in new[key]]})

    global_changes = []
    if before["revision"] != after["revision"]:
        global_changes.append({"reason": "build_revision", "before": before["revision"], "after": after["revision"]})
    for key in ("engineering_records", "analysis_references"):
        if ma[key] != mb[key]:
            global_changes.append({"reason": key, "before_sha256": content_hash(ma[key]),
                                   "after_sha256": content_hash(mb[key]), "pointer": "/manifest/" + key})
    unused_a = {key: value for key, value in sa.items() if key not in {o["source_id"] for o in oa.values()}}
    unused_b = {key: value for key, value in sb.items() if key not in {o["source_id"] for o in ob.values()}}
    if unused_a != unused_b:
        global_changes.append({"reason": "unreferenced_sources", "before_sha256": content_hash(unused_a),
                               "after_sha256": content_hash(unused_b), "pointer": "/manifest/sources"})
    if global_changes:
        emit("modified", {"instance_ids": [], "scope": "project_metadata", "changes": global_changes})
    findings.sort(key=lambda f: (tuple(f.evidence["instance_ids"]), f.id, f.evidence["event_id"]))
    summary = {"occurrences_before": len(oa), "occurrences_after": len(ob),
               "matched": len(oa.keys() & ob.keys()), "added": len(added), "removed": len(removed),
               "moved": len(moved), "modified": len(modified), "unchanged": len(unchanged),
               "ambiguous_occurrences": len(ambiguous), "project_metadata_changed": bool(global_changes),
               "events_total": len(findings), "execution_complete": complete,
               "identity_ambiguous": bool(ambiguous), "comparison_complete": complete and not ambiguous}
    confidence = ConfidenceBudget(
        checked=["snapshot content digests and evidence bindings", "explicit occurrence IDs within declared lineage",
                 "declared source bytes, metadata and rigid world placements"],
        not_checked=["persistent topology or face identity", "geometric equivalence from changed source bytes",
                     "physical correctness, strength, clearance or safety", "inferred occurrence renames"],
        assumptions=["lineage and occurrence IDs are supplied by the caller",
                     "unchanged counts concern declarations and supplied measurements, not physical equivalence"])
    if not complete:
        confidence.not_checked.append("complete build geometry coverage")
    if ambiguous:
        confidence.not_checked.append("ambiguous source/group or unmatched occurrence continuity")
    report = Report(findings=findings, confidence_budget=confidence, meta={"revision": {
        "schema": SCHEMA, "lineage_id": before["lineage_id"],
        "comparison_complete": bool(summary["comparison_complete"]), "execution_complete": complete,
        "before_snapshot_id": before["snapshot_id"], "after_snapshot_id": after["snapshot_id"],
        "before_revision": before["revision"], "after_revision": after["revision"],
        "summary": summary, "instance_ids": all_ids,
        "tolerances": {"translation_m": TRANSLATION_TOLERANCE_M, "rotation_matrix": ROTATION_MATRIX_TOLERANCE},
        "selection": {"requested_instance_ids": None, "requested_event_ids": None, "limit": None,
                      "matched_events": len(findings), "returned_events": len(findings), "omitted_events": 0,
                      "detail_complete": True}}})
    report.overall = report.compute_overall()
    report.meta["revision"]["full_overall"] = report.overall.value
    return report


def _validate_report(report):
    if not isinstance(report, Report) or report.meta.get("revision", {}).get("schema") != SCHEMA:
        raise ValueError("a revision Report is required")


def summarize_revision(report) -> dict:
    """Compact full-build coverage; a selected view never redefines totals."""
    _validate_report(report)
    meta = report.meta["revision"]
    return deepcopy({"schema": SCHEMA, "lineage_id": meta["lineage_id"],
        "before_snapshot_id": meta["before_snapshot_id"], "after_snapshot_id": meta["after_snapshot_id"],
        "before_revision": meta["before_revision"], "after_revision": meta["after_revision"],
        "overall": meta["full_overall"], "counts": meta["summary"],
        "comparison_complete": meta["comparison_complete"], "execution_complete": meta["execution_complete"],
        "tolerances": meta["tolerances"], "selection": meta["selection"]})


def select_revision(report, *, instance_ids=None, event_ids=None, limit=50) -> Report:
    """Filter details, AND-ing selectors, while retaining global failure/coverage.

    Selection operates on the supplied view only. Its available detail count is
    explicit; selecting a previously omitted event requires the original report.
    """
    _validate_report(report)
    meta = report.meta["revision"]
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 <= limit <= 10000:
        raise ValueError("limit must be an integer from 0 through 10000")
    def checked(values, known, label):
        if values is None:
            return None
        if (not isinstance(values, (list, tuple, set)) or any(not isinstance(v, str) for v in values)
                or len(values) != len(set(values)) or set(values) - known):
            raise ValueError("invalid or unknown " + label)
        return set(values)
    instances = checked(instance_ids, set(meta["instance_ids"]), "instance selectors")
    events = checked(event_ids, {f.evidence["event_id"] for f in report.findings}, "event selectors")
    matches = [f for f in report.findings
               if (instances is None or instances.intersection(f.evidence["instance_ids"]))
               and (events is None or f.evidence["event_id"] in events)]
    selected = deepcopy(report)
    selected.findings = deepcopy(matches[:limit])
    selected.overall = Severity(meta["full_overall"])
    selected.meta["revision"]["selection"] = {
        "requested_instance_ids": sorted(instances) if instances is not None else None,
        "requested_event_ids": sorted(events) if events is not None else None,
        "limit": limit, "available_events": len(report.findings), "matched_events": len(matches),
        "returned_events": len(selected.findings),
        "omitted_events": meta["summary"]["events_total"] - len(selected.findings),
        "detail_complete": len(selected.findings) == meta["summary"]["events_total"]}
    return selected
