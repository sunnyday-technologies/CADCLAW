"""Strict, versioned public contract for assembly QA. No geometry imports."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .assembly_spec import Transform

Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")]
SHA = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]
Nonnegative = Annotated[float, Field(ge=0)]
Relative = Annotated[float, Field(ge=0, lt=1)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Pin(Contract):
    path: Text
    sha256: SHA


class Part(Contract):
    source: Pin
    role: Text
    transform: Transform


class Check(Contract):
    kind: Literal["span", "position", "rotation", "gap", "overlap", "manual", "unsupported"]
    parts: list[Name] = Field(min_length=1)
    axis: Literal["x", "y", "z"] | None = None
    unit: Literal["mm", "deg", "mm3"] | None = None
    target: float | None = None
    absolute: Nonnegative | None = None
    relative: Relative | None = None
    required: bool = True
    reason: Text | None = None

    @model_validator(mode="after")
    def dimensions(self):
        if self.kind in ("manual", "unsupported"):
            if not self.reason or any(
                v is not None for v in (self.axis, self.unit, self.target, self.absolute, self.relative)
            ):
                raise ValueError("describe deferred evidence")
            return self
        pair = self.kind in ("gap", "overlap")
        unit = {"rotation": "deg", "overlap": "mm3"}.get(self.kind, "mm")
        if (
            len(self.parts) != 1 + pair
            or len(set(self.parts)) != len(self.parts)
            or (self.axis is None) != pair
            or self.unit != unit
            or None in (self.target, self.absolute, self.relative)
            or self.kind in ("gap", "span", "overlap")
            and self.target < 0
        ):
            raise ValueError("invalid dimension or interface")
        return self


class Baseline(Contract):
    revision: Name
    approval: Text
    parts: dict[Name, Part] = Field(min_length=1)
    results: dict[Name, float]
    translation_mm: Nonnegative
    rotation_deg: Nonnegative
    relative: Relative
    snapshot: Pin | None = None


class Plan(Contract):
    schema_version: Literal["cadclaw.qa.v1"]
    lineage: Name
    revision: Name
    units: Literal["mm"]
    spec: Pin
    connectors: Pin | None = None
    sources: dict[Text, SHA] = Field(min_length=1)
    inventory: dict[Name, Annotated[list[Annotated[float, Field(gt=0)]], Field(min_length=3, max_length=3)]]
    checks: dict[Name, Check] = Field(min_length=1)
    baseline: Baseline
    permitted_moves: dict[Name, Text] = Field(default_factory=dict)
    permitted_targets: dict[Name, Text] = Field(default_factory=dict)
    review: Pin | None = None

    @model_validator(mode="after")
    def references(self):
        numeric = {k for k, c in self.checks.items() if c.target is not None}
        if (
            not numeric
            or numeric != self.baseline.results.keys()
            or set(self.inventory) != set(self.baseline.parts)
            or not self.permitted_moves.keys()
            <= {f"{i}.{axis}" for i in self.baseline.parts for axis in "xyz"}
            or any(part.transform.scale != 1 for part in self.baseline.parts.values())
            or self.revision == self.baseline.revision
            and (self.permitted_moves or self.permitted_targets)
            or any(not self.checks[k].required for k in numeric)
            or not self.permitted_targets.keys() <= numeric
            or any(set(c.parts) - self.baseline.parts.keys() for c in self.checks.values())
        ):
            raise ValueError("unknown occurrence or requirement")
        return self


class Refusal(Exception):
    """Only fixed, non-sensitive reason codes may cross the worker boundary."""


def require(ok, code):
    if not ok:
        raise Refusal(code)


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(isinstance(key, str) and key not in result, "duplicate_or_invalid_key")
        result[key] = value
    return result


class Loader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        require(not self.check_event(yaml.AliasEvent), "yaml_alias")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        return unique(self.construct_pairs(node, deep=deep))


def parse(data, *, assembly=False):
    value = yaml.load(data, Loader=Loader) if assembly else json.loads(data, object_pairs_hook=unique)
    json.dumps(value, allow_nan=False)
    return value


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_pin(root: Path, pin: Pin, *, step=False):
    name = pin.path
    path = root / name
    require(
        not PureWindowsPath(name).drive
        and "\\" not in name
        and ":" not in name
        and all(
            p and p not in (".", "..") and not p.endswith((" ", ".")) and not PureWindowsPath(p).is_reserved()
            for p in name.split("/")
        )
        and path.resolve(strict=True) == path
        and path.is_file(),
        "unconfined_input",
    )
    limit = (128 if step else 4) * 1024**2
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit and sha(data) == pin.sha256, "stale_or_oversized_input")
    return data
