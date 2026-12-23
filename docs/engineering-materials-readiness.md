# Engineering materials and analysis input readiness

The opt-in material layer stores supplied engineering evidence. It does not infer
physical properties from STEP colours, USD appearance, names, geometry, or a
material catalogue. It does not change the existing frame model or solver.

`cadclaw.engineering_materials` exposes:

- `normalize_material_record(record)`: validate and copy a versioned JSON record.
- `normalize_material_assignment(assignment)`: validate a source or occurrence assignment.
- `resolve_material_assignment(materials, assignments, *, source_ref,
  source_sha256, source_revision, instance_id=None)`: bind the exact source identity.
- `fea_material_adapter_readiness(record, *, allow_assumed=False,
  applicability_context=None)`: explain compatibility with the existing Material constructor.
- `to_fea_material(...)`: explicitly construct the existing `cadclaw.fea.Material`.

All validation errors use fixed `ValueError` codes. No automatic unit conversion
or catalogue fallback occurs. Returned JSON is independent of caller-owned input.

## Versioned material records

A record has `schema: cadclaw.engineering_material.v1`, `material_id`, `revision`,
`name`, `properties`, and `metadata`. A numeric property contains:

```json
{
  "value": null,
  "unit": "kg/m^3",
  "status": "missing",
  "provenance": [],
  "applicability": {}
}
```

For a supplied value, status must be `confirmed` or `assumed`, the value must be
finite, and provenance must be a nonempty list of descriptions or references.
`confirmed` means the caller declared it confirmed; this layer does not certify
that evidence. Missing values remain null. Booleans and strings are not numbers.
Applicability is a string-to-string map of restrictions, such as a process or
grade. Readiness and the FEA adapter require each restriction to match the
assignment's explicit applicability context. An empty map means no restriction
was supplied, not universal experimentally established validity.

| Property | Required SI unit | Supported scalar range |
| --- | --- | --- |
| density | kg/m^3 | positive |
| youngs_modulus | Pa | positive |
| poisson_ratio | 1 | greater than -1 and less than 0.5 |
| shear_modulus | Pa | positive |
| yield_strength | Pa | positive |
| ultimate_strength | Pa | positive |

`metadata` contains `process`, `grade`, `print_orientation`, and `anisotropy`.
Each descriptor has `value`, `status`, and `provenance`; omitted descriptors are
explicitly missing. Anisotropy may be `isotropic`, `orthotropic`, `anisotropic`,
or `unknown`. The record can preserve anisotropy declarations, but the existing
scalar Material adapter accepts only explicitly declared isotropy. It does not
implement directional stiffness, printed-layer failure, or a composite model.

Appearance fields are rejected in these records. Keep USD/renderer material
bindings in a separate visual-material field or store.

## Assignment and identity

An assignment has schema `cadclaw.engineering_material_assignment.v1` and fields:

- `assignment_id`, `material_id`, `material_revision`;
- `scope`: `source` or `occurrence`;
- `source_ref`, `source_sha256` (lowercase SHA-256), `source_revision`;
- `instance_id`: null for a source assignment, required for an occurrence;
- optional `applicability_context` and `mass_override`.

One occurrence assignment overrides one source assignment only when source
reference, hash and revision all match. Duplicate assignments at either scope
and duplicate material revisions are errors. No match returns `status: missing`.
The resolver does not read source files; the caller must verify the supplied
hash against the preserved source before using the result.

`mass_override` uses the same numeric evidence structure with unit `kg`.
It is the mass of each assigned occurrence, not the total mass of all copies.
A measured mass does not establish centre of mass or inertia without a supported
mass-distribution model. It does not replace the density field required by the
existing FEA Material constructor.

## Existing Material adapter

The adapter requires supplied Young's modulus, Poisson's ratio, density and
yield strength, plus an isotropic declaration. It never inserts zero or typical
values for missing fields. `allow_assumed=True` permits explicitly supplied
assumptions; the default rejects them. If shear modulus is missing, the existing
isotropic Material relation derives it from E and nu. A supplied shear modulus
retains its own status, provenance and applicability checks.

The returned Material name is `material_id@revision` to prevent differently
versioned materials with the same display name from being merged by the solver.
The engineering record remains the evidence receipt; the legacy Material does
not itself carry provenance or status. Keep the receipt beside any model and
results produced from it.

## Readiness input contract

`cadclaw.fea.readiness.assess_readiness(inputs, mode="strict")` performs no native
imports, geometry work or solver execution. Inputs use schema
`cadclaw.analysis_readiness_inputs.v1` and contain:

- `analysis_kind`: `static_beam_stiffness`, `gravity`, `dynamics`, or `strength`;
- `source_identity`, including a stable `instance_id`;
- the resolved `material` and `assignment`;
- `model_units: {"length": "m", "force": "N", "moment": "N*m"}`;
- `idealization`: evidence whose value is `beam_3d`;
- `section`: A in m^2, Iy/Iz/J in m^4, and Sy/Sz in m^3 for strength;
- `constraints`: evidence with `value.supports`, a nonempty list of
  `{node_id, restrained_dofs}` objects. Node IDs must be nonempty and unique;
  restrained DOFs must be a nonempty unique list drawn from DX/DY/DZ/RX/RY/RZ.
- `loads`: evidence with `value.point_loads`, a nonempty list of
  `{node_id, force_N, moment_Nm}` objects containing finite three-vectors,
  and an explicit boolean `value.self_weight`.
- `joints`, `contacts`: evidence with a nonempty `value.model` string, such as
  `none_single_member`;
- `solver`: evidence whose value includes `name: PyniteFEA`, a version string,
  boolean `available`, and an explicit list of analysis-kind `capabilities`.

Non-scalar evidence uses `{value, status, provenance}`. Numeric evidence adds
its explicit unit. Sections use the material scalar evidence structure. All
nested numeric inputs must be finite. A no-joint/no-contact model must be an
explicit declaration with its reason; omission is missing. Constraint, load,
joint and contact objects are checked for supplied evidence, not graph topology,
mechanical suitability, equilibrium, restraint sufficiency or correct node links.
The explicit support/load shape and SI vectors are validated; referenced graph
nodes and mechanical correctness are not. Those remain separate model-review
and solver-validation responsibilities.

| Analysis kind | Additional required supplied input |
| --- | --- |
| static_beam_stiffness | E, nu, process, grade and isotropy; base section/model declarations |
| gravity | density or assignment mass override; mass_distribution object; nonzero gravity vector in m/s^2 |
| dynamics | density or mass override; mass_distribution; symmetric positive-definite inertia in kg*m^2; nonnegative damping ratio with unit 1; dynamic_loads object |
| strength | yield_strength; Sy/Sz; acceptance_criterion with method `yield` and safety_factor at least 1 |

An explicit `loads.value.self_weight: true` adds the mass-distribution and
gravity-acceleration requirements in any analysis kind, including stiffness.

The named printed processes FDM, FFF, SLA, SLS and `additive_manufacturing` also
require a print-orientation declaration. The current isotropic adapter does not
become an anisotropic print solver because that declaration is supplied.

The existing solver path implements static beam analysis, so dynamics remains
`solver_ready: false` even with all dynamic inputs supplied. Availability is a
caller-supplied environment observation; the checker never imports or probes
PyNite. Installation alone does not qualify a model or a solver result.

## Report and illustrative mode

Schema `cadclaw.analysis_readiness.v1` lists every required field as `present`,
`assumed`, `missing` or `invalid`. These flags have separate meanings:

- `analysis_inputs_ready`: all required material/model inputs are supplied in the accepted status.
- `adapter_ready`: the existing Material constructor's additional fields are available.
- `solver_ready`: the supplied solver observation declares the implemented capability available.
- `ready_for_analysis`: all three above are true; this is still only declared-input completeness.

Static stiffness does not need density or yield strength as physical inputs,
although the legacy constructor requires both. The report preserves that
distinction instead of making up their values.

Strict mode accepts only confirmed required evidence. Illustrative mode accepts
explicit assumptions already present in the input. It never invents assumptions,
material facts, loads or supports. The conspicuous label is
`ILLUSTRATIVE ASSUMPTIONS ONLY`; the report preserves all assumptions, a deep
`frozen_inputs` snapshot and its canonical `input_sha256`. Missing facts stay
missing in either mode. A caller editing the original dictionaries cannot alter
the returned snapshot.

`analysis_executed` is always false and `physical_strength_pass` is always null,
including for complete strength inputs. Input completeness is not a strength,
clearance, stability, convergence, whole-machine or physical-validation pass.
