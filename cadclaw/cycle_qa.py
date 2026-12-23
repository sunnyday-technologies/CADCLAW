"""Representation-independent decisions for sampled, stationary-object grasp trials.

Only consumes measurements. A trace cannot supply its own requirements or verdict.
"""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .qa_plan import Contract, Name, Nonnegative, Pin, SHA, Text, parse, read_pin, require, sha

UnitCommand = Annotated[float, Field(ge=0, le=1)]


class Pair(Contract):
    parts: list[Name] = Field(min_length=2, max_length=2)
    role: Literal["contact", "keep_clear"]


class CyclePlan(Contract):
    schema_version: Literal["cadclaw.cycle.v1"]
    revision: Name
    configuration_sha256: SHA
    object_id: Name
    pairs: dict[Name, Pair]
    primary: Pin
    comparison: Pin | None = None
    step_ms: int = Field(gt=0)
    close_ms: int = Field(gt=0)
    hold_ms: int = Field(gt=0)
    release_ms: int = Field(gt=0)
    stop: float = Field(gt=0, le=1)
    open_mm: float = Field(gt=0)
    contact_mm: Nonnegative
    clear_mm: float = Field(gt=0)
    max_common_mm3: Nonnegative
    agreement_mm: Nonnegative

    @model_validator(mode="after")
    def validate_scenario(self):
        durations = (self.close_ms, self.hold_ms, self.release_ms)
        contacts = [pair for pair in self.pairs.values() if pair.role == "contact"]
        identities = {frozenset(pair.parts) for pair in self.pairs.values()}
        if (
            any(t % self.step_ms for t in durations)
            or sum(durations) // self.step_ms >= 10000
            or min(self.open_mm, self.clear_mm) <= self.contact_mm
            or any(len(key) != 2 for key in identities)
            or len(identities) != len(self.pairs)
            or len(contacts) < 2
            or any(self.object_id not in pair.parts for pair in contacts)
        ):
            raise ValueError("invalid cycle or contact mapping")
        return self

    @property
    def last_ms(self):
        return self.close_ms + self.hold_ms + self.release_ms


class Reading(Contract):
    gap_mm: Nonnegative
    common_mm3: Nonnegative | None = None
    gap_error_mm: Nonnegative | None = None


class Frame(Contract):
    ms: int = Field(ge=0)
    command: UnitCommand
    readings: dict[Name, Reading]


class Trace(Contract):
    schema_version: Literal["cadclaw.cycle_trace.v1"]
    revision: Name
    configuration_sha256: SHA
    method: Text
    version: Text
    pairs: dict[Name, list[Name]]
    frames: list[Frame] = Field(min_length=1, max_length=10000)


def evaluate(plan: CyclePlan, primary: Trace, comparison: Trace | None = None):
    """Apply the same rules to any admitted method, without a CAD runtime."""
    require(bool(plan.comparison) == (comparison is not None), "comparison_binding")
    expected = {k: p.parts for k, p in plan.pairs.items()}
    contacts = {k for k, p in plan.pairs.items() if p.role == "contact"}
    for trace in (primary, comparison):
        if trace is None:
            continue
        require(
            trace.revision == plan.revision and trace.configuration_sha256 == plan.configuration_sha256,
            "stale_configuration",
        )
        require(all(expected.get(k) == v for k, v in trace.pairs.items()), "pair_mismatch")
        require(all(f.readings.keys() <= trace.pairs.keys() for f in trace.frames), "unmapped_reading")
        require(
            all(f.ms == i * plan.step_ms for i, f in enumerate(trace.frames))
            and trace.frames[-1].ms == plan.last_ms,
            "incomplete_timeline",
        )
    if comparison:
        require(primary.method != comparison.method, "duplicate_method")
        require(
            all(a.command == b.command for a, b in zip(primary.frames, comparison.frames)), "command_mismatch"
        )

    checks = {}
    samples = []
    previous = 0.0
    released = set()
    release_missing = set()
    worst = {}

    def check(key, ok, value=None, limit=None):
        row = checks.setdefault(key, {"pass": 0, "fail": 0, "inconclusive": 0})
        status = "inconclusive" if ok is None else "pass" if ok else "fail"
        row[status] += 1
        if status != "pass":
            finding = dict(requirement=key, status=status, ms=frame.ms, phase=phase, value=value, limit=limit)
            row.setdefault("first_issue", finding)
            issues.append(finding)

    for i, frame in enumerate(primary.frames):
        issues = []
        hold_end = plan.close_ms + plan.hold_ms
        phase = "close" if frame.ms < plan.close_ms else "hold" if frame.ms <= hold_end else "release"
        if frame.ms in (0, plan.last_ms):
            check("command.open", frame.command == 0, frame.command, 0)
        if phase == "hold":
            check("command.hold", frame.command == plan.stop, frame.command, plan.stop)
        elif phase == "close":
            check("command.close", previous <= frame.command <= plan.stop, frame.command, plan.stop)
        else:
            check("command.release", frame.command <= previous, frame.command, previous)
        previous = frame.command
        for key, pair in plan.pairs.items():
            r = frame.readings.get(key)
            prefix = key + "."
            volume = r.common_mm3 if r else None
            check(
                prefix + "overlap",
                None if volume is None else volume <= plan.max_common_mm3,
                volume,
                plan.max_common_mm3,
            )
            if not r:
                check(prefix + "gap", None)
                if phase == "release":
                    release_missing.add(key)
                continue
            gap = r.gap_mm
            error = r.gap_error_mm
            if phase == "release" and error is None:
                release_missing.add(key)

            def maximum(limit):
                if error is None:
                    return None
                return True if gap + error <= limit else False if gap - error > limit else None

            def minimum(limit):
                if error is None:
                    return None
                return True if gap - error >= limit else False if gap + error < limit else None

            if pair.role == "keep_clear":
                check(prefix + "clearance", minimum(plan.clear_mm), gap, plan.clear_mm)
                continue
            if frame.ms in (0, plan.last_ms):
                check(prefix + "open", minimum(plan.open_mm), gap, plan.open_mm)
            if phase == "hold":
                check(prefix + "contact", maximum(plan.contact_mm), gap, plan.contact_mm)
            if phase == "release":
                if key in released:
                    check(
                        prefix + "no_recontact",
                        None if maximum(plan.contact_mm) is None else not maximum(plan.contact_mm),
                        gap,
                        plan.contact_mm,
                    )
                if maximum(plan.contact_mm) is False:
                    released.add(key)
            if comparison:
                other = comparison.frames[i].readings.get(key)
                delta = abs(gap - other.gap_mm) if other else None
                check(
                    prefix + "agreement",
                    None if delta is None else delta <= plan.agreement_mm,
                    delta,
                    plan.agreement_mm,
                )
                if delta is not None:
                    worst[key] = max(worst.get(key, 0), delta)
        samples.append({"ms": frame.ms, "phase": phase, "issues": issues})
    for key in sorted(contacts):
        check(key + ".disengaged", True if key in released else None if key in release_missing else False)
    status = (
        "fail"
        if any(r["fail"] for r in checks.values())
        else ("inconclusive" if any(r["inconclusive"] for r in checks.values()) else "pass")
    )
    return dict(
        status=status,
        checks=checks,
        samples=samples,
        max_difference_mm=worst,
        scope="sampled geometric contact with a stationary object",
        not_checked=[
            "continuous sweep",
            "force",
            "friction",
            "object retention",
            "slip",
            "actuation timing",
            "physical release",
            "unlisted occurrences",
        ],
    )


def run_cycle(path, directory, expected=""):
    from .qa import write
    from .qa_plan import Refusal

    require(not any(str(p).startswith(("//", "\\\\")) for p in (path, directory)), "invalid_path")
    out = Path(directory)
    out.mkdir(exist_ok=False)
    report = {"schema": "cadclaw.cycle_result.v1", "status": "error"}
    try:
        source = Path(path).resolve(strict=True)
        require(source.is_file() and source.stat().st_size <= 2**22, "invalid_plan")
        data = source.read_bytes()
        report["plan_sha256"] = sha(data)
        require(not expected or expected == sha(data), "plan_digest_mismatch")
        plan = CyclePlan.model_validate(parse(data))
        report["plan"] = plan.model_dump()
        traces = [
            Trace.model_validate(parse(read_pin(source.parent, p)))
            for p in (plan.primary, plan.comparison)
            if p
        ]
        report["methods"] = [{"method": t.method, "version": t.version} for t in traces]
        report.update(evaluate(plan, *traces))
    except Refusal as exc:
        report["reason"] = str(exc)
    except (ValueError, TypeError, OSError, RecursionError, OverflowError) as exc:
        report["reason"] = type(exc).__name__
    report["exit_code"] = {"pass": 0, "fail": 1, "inconclusive": 2, "error": 3}[report["status"]]
    write(out / "RESULT.json", report)
    return report
