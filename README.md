# CADCLAW

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.19647390.svg)](https://doi.org/10.5281/zenodo.19647390)

**Build STEP CAD assemblies from authored parts, then check them automatically.**

![M3-CRETE radial explode animation](https://raw.githubusercontent.com/sunnyday-technologies/CADCLAW/v0.13.0/docs/media/m3crete_radial_spin.gif)

*Generated end-to-end with `render_radial_explode_gif("M3-2_Assembly.step", "out.gif")` — parts explode radially from the centroid, then camera orbits 360°. 99+ parts, no manual animation work.*

CADCLAW does two things. It **assembles**: a declarative spec places your authored STEP parts by connector frames and datum chains, compiles the assembly with CadQuery, and emits a design inventory, a model-derived BOM, review renders, and step-by-step build sequences. It **verifies**: automated gates (inventory, interference, adjacency, dimensional, orientation, floating-part, color/material, semantic PMI presence, opt-in AP242 round-trip preservation, structural, tolerance stacking, parity) plus a **BOM-vs-CAD audit** and an **honesty toolchain** (doctor, publish-audit, claim-audit).

CADCLAW places parts you authored in real CAD. It does not generate geometry: no parametric plates, no bolt-circle helpers, no hole patterns. You draw the parts, CADCLAW seats them against each other and checks the result.

Like pytest for mechanical design, *in spirit*. Real CAD has analog characteristics pytest doesn't have (a part isn't binary present/absent, it can be slightly the wrong size, slightly clipping, slightly misplaced), so CADCLAW reports findings with severity, evidence, and a confidence budget rather than just pass/fail.

CADCLAW is also the open verification engine behind **[MARB](https://marb.cadclaw.io)** — the Mechanical Assembly Readiness Benchmark — whose graders import CADCLAW's gates to score how well AI assembles a complete machine in CAD. See the [MARB repository](https://github.com/sunnyday-technologies/MARB).

## The Problem

CAD assemblies break silently. Parts clip into each other, BOMs drift from geometry, motor mounts end up 600mm from the motor. Engineers catch these errors by eye — if they catch them at all. CADCLAW automates the geometric checks. It does **not** replace engineering judgment, structural certification, or physical-build validation.

## What CADCLAW Does

### 1. Assemble

An assembly spec (`assembly_spec.v0.1`) declares the parts, where they come from, and how they seat against each other. `cadclaw assemble` resolves that spec and compiles it into a STEP assembly with CadQuery.

| Command | What it does |
|---------|--------------|
| `assemble validate-spec` | Validate a spec before compiling. Unknown keys fail; incomplete work is declared explicitly as `not_built_yet`. |
| `assemble build` | Resolve authored STEP sources and compile the assembly. `--dry-run` resolves paths without touching geometry. |
| `assemble check-round` | Build, inventory-check, render review views, and report one assembly round. The main iteration loop. |
| `assemble inspect-component` | Inspect one authored STEP component: bbox signature, part count, isolated review renders. |
| `assemble render-views` | Render the `review_views` a spec declares (iso, hero, front, side, top, and more). |
| `assemble render-sequence` | Export partial assembly STEPs, per-step review views, a BOM CSV, and an optional rotating GIF. |

Parts are placed **by constraint, not by hand-typed coordinates**. An instance declares `place_relative_to`: seat *this* connector frame against *that* parent frame, offset along an axis. The resolver walks the datum chain in topological order and solves each transform, reporting cycles and missing frames as findings. Absolute transforms still work, so migration is incremental. `lock: axis` solves only the handoff axis for parts that span the other two, like a gantry.

Connector frames (extrusion ends, mount faces, rail slots, wheel contacts, shaft axes, belt planes) are recorded per component in connector metadata. This is descriptive data about parts you authored. It does not generate contextual geometry.

Assembly outputs are non-authoritative by design: `protected_paths` stops a build from overwriting your real CAD exports.

**Docs:** [The assembly spec](https://github.com/sunnyday-technologies/CADCLAW/blob/v0.13.0/docs/assembly-spec.md) is the field-by-field reference. [`examples/relative_placement/`](https://github.com/sunnyday-technologies/CADCLAW/blob/v0.13.0/examples/relative_placement/README.md) is a small runnable example of constraint placement: three parts, one datum, both lock modes, with the solved coordinates asserted in tests.

```bash
cadclaw assemble check-round examples/relative_placement/gantry.yaml
```

### 2. Verify

CADCLAW validates STEP assemblies + BOM JSON through a chain of automated gates:

| Gate | What it catches |
|------|----------------|
| **Inventory** | Missing/extra parts. Labels by bbox signature, counts against expected. Per-region (axis-aligned) constraints supported. |
| **Interference** | Solid-solid overlaps. BRep boolean intersection, not just bbox. |
| **Adjacency** | Parts that should be near each other but aren't (motor 600mm from mount). |
| **Dimensional** | Wrong thickness, swapped `box()` args, impossible dimensions. |
| **Orientation** | Rotated/mis-faced parts where a label declares an expected face plane. |
| **Floating** | Parts isolated from configured structural labels beyond a max gap. |
| **Color/material** | STEP AP242 color metadata against expected label colors. |
| **PMI_PRESENT_SEMANTIC** | Presence or absence of each declared AP242 semantic PMI class: dimensions, geometric tolerances, and datums. Graphical PMI, material assignments, and process/general notes are excluded. |
| **ROUNDTRIP_STEP** | Opt-in AP242 import -> export -> reimport preservation checks for CADCLAW's deduplicated renderable-shape count, bounded geometry measures, declared interface gaps, and source-present supported semantic-PMI class counts. It does not establish native-model fidelity or standards conformance. |
| **Structural** | Beam deflection, motor torque budget, belt tension. Static load math, not motion-clearance or full-travel sweeps. |
| **Tolerance** | Worst-case, RSS, Monte Carlo tolerance stacking with Cpk and variance decomposition. |
| **Parity** | STEP-vs-STEP comparison; flags hidden/suppressed-part export drift. |
| **BOM audit** | BOM JSON ↔ CAD assembly: qty, mfg_type, required/forbidden text terms, CAD-side count. |
| **Disassembly** | Sequenced part removal, radial exploded views, animation frame export. |
| **Render** | STEP → PNG → animated GIF via offscreen VTK. |

The CLI harness runs the checks declared in `cadclaw.yaml`; geometry checks share the STEP export when possible, while parity, semantic PMI presence, AP242 round-trip preservation, render, disassembly, tolerance, and audits are also available as focused commands/APIs. Every report includes a **confidence budget** that lists what was checked, what was not, and what assumptions were made. Reports also carry a separate [gate-method version](https://github.com/sunnyday-technologies/CADCLAW/blob/v0.13.0/docs/gate-spec.md), so method changes do not silently relabel historical results or force a rules-schema migration.

CADCLAW 0.13.0 provides 24 local MCP tools, including `run_harness`. The stateless `run_harness` tool uses the same versioned gate registry and report contract as the library and CLI; the six `assemble_*` tools build and inspect assemblies; the remainder expose focused checks, analysis, audits, and rendering. It does not provide native-CAD application control, but it is **not a security sandbox**: path-taking tools can read specified files, assembly tools can write configured outputs, and the server inherits the local process account's filesystem permissions. Use a least-privilege working copy and review tool inputs and outputs.

The render-producing assembly tools return their PNGs as **inline images**, so the assistant can look at what it just built instead of trusting a path string. Every render is also written to disk, giving the human a per-step traceability artifact of what changed and when.

An approval-gated loop is: supply authored parts and a task, propose an assembly-spec edit, run `assemble check-round`, inspect the report and review renders, then have a qualified human decide whether to accept another iteration. A passing report means only that the configured gates passed.

## What CADCLAW Does NOT Prove

CADCLAW checks the geometry of a STEP file, the JSON of a BOM, and the text of your README against rules you write. It does **not** prove:

- That the **native CAD model** has no hidden or suppressed parts. CADCLAW reads the STEP export, which can silently drop invisible parts.
- That an AP242 file's PMI is graphically correct, completely constructed, standards-conformant, or faithful to the native model. `PMI_PRESENT_SEMANTIC` checks declared semantic class presence only.
- That a passing AP242 round trip proves native-CAD correctness, translator independence, PMI value/association fidelity, or interoperability compliance. `ROUNDTRIP_STEP` checks only its recorded STEP artifacts and declared evidence.
- That the **physical build** matches the CAD. CAD passing CADCLAW says nothing about whether the parts on your bench match the file.
- That a **vendor part is in stock**, available, or the price you assumed.
- That a **printed part is strong enough** for production use. CADCLAW's kinematics gates do bare-beam math; they don't simulate printed-PLA fatigue, layer adhesion, or thermal creep.
- That a **structural claim is physically certified**, unless you've attached measurement data with an evidence tag.
- That an **AI-generated CAD change is correct** without passing the gates. CADCLAW is the check; not passing it doesn't make a change correct, only "passed the gates we have."

Each report includes a **confidence budget** per gate: `checked`, `not_checked`, `assumptions`. Read it.

## Honesty toolchain

- `cadclaw doctor` — environment diagnostic. Run this first.
- `cadclaw publish-audit` — checks configured publication-boundary patterns before you commit; it is not a guarantee that every sensitive value is detected.
- `cadclaw claim-audit` — text linter that flags selected overclaim patterns and untagged numeric assertions in configured text surfaces.

These three tools exist because the truthfulness of CADCLAW's reports is only as good as the truthfulness of the docs and BOM that surround them.

## Using CADCLAW with an AI assistant

If an AI assistant is editing your CAD code, point it at [AGENTS.md](https://github.com/sunnyday-technologies/CADCLAW/blob/v0.13.0/AGENTS.md). The short version: **place authored parts; do not generate them.** CADCLAW verifies geometry the user authored in native CAD tools; only genuinely parametric stock (extrusion bars, V-wheels) should ever be generated by the assistant. AGENTS.md exists because field tests showed that AI-generated plates and motor mounts can ship with hole patterns that do not align with their assemblies.

For diagnostic queries (signature histogram, "what is this part", "what overlaps with X"), use `cadclaw inspect` rather than writing throwaway probe scripts.

## Quick Start

```bash
python -m pip install cadclaw==0.13.0
# cadquery, vtk, Pillow, pyyaml, pydantic are pulled in automatically.
# For the example plans and STEP fixtures, get the matching checkout:
#   git clone --branch v0.13.0 https://github.com/sunnyday-technologies/CADCLAW.git
#   cd CADCLAW
# To install from that checkout instead, run python -m pip install .

cadclaw doctor                          # verify your environment first
```

### Programmatic API

```python
from cadclaw.harness import Harness
from cadclaw.adjacency import AdjacencyRule

h = Harness("my_assembly.step")

h.add_inventory(
    labels={(40.0, 80.0, 1000.0): 'beam', (56.4, 56.4, 76.6): 'motor'},
    expected={'beam': 4, 'motor': 2, 'belt': 3}
)

h.add_interference(skip_labels={'belt', 'wheel'})

h.add_adjacency(rules=[
    AdjacencyRule('motor', 'bracket', max_distance=50)
])

report = h.run()
print(report)
# CAD HARNESS REPORT — PASSED
#   Parts: 42
#   Time:  3200ms
#
#   [PASS] inventory (120ms)
#   [PASS] interference (2800ms)
#   [PASS] adjacency (15ms)
```

### CLI workflow

From the root of the v0.13.0 checkout, run
`python -m cadclaw_cli qa examples/relative_placement/system.qa.json --out run-01`.
The [QA guide](https://github.com/sunnyday-technologies/CADCLAW/blob/v0.13.0/examples/relative_placement/QA.md) covers CI, regression scope,
reviewed evidence and the limits of the synthetic analysis example.
An optional `process_gate` reports whether each part meets its declared
inspection limits, independently of whether its placement passed.
To try a sampled grasp, hold and release, run
`python -m cadclaw_cli qa --cycle examples/relative_placement/cycle.json --out cycle-01`.

Configure once in `cadclaw.yaml` — labels, expected inventory, regions, BOM
rules, claim-audit terms, publish-audit globs — then drive everything from
the `cadclaw` console script. This example uses the scaffolding script from the v0.13.0 checkout.

```bash
cadclaw doctor                                    # 1. verify the environment
python examples/init_rules.py --step my.step --bom bom.json  # 2. scaffold cadclaw.yaml
cadclaw harness --rules cadclaw.yaml              # 3. run configured YAML-backed checks
cadclaw pmi-present --rules cadclaw.yaml          # semantic AP242 class presence only
cadclaw roundtrip-step --rules cadclaw.yaml       # opt-in AP242 preservation checks
cadclaw bom-audit --rules cadclaw.yaml            # or run a single gate
cadclaw publish-audit --rules cadclaw.yaml        # before `git push`
cadclaw claim-audit --rules cadclaw.yaml --report-format md -o report.md
```

For `cadclaw qa`, exit code `0` means the requested scope passed, `1` a design or regression failure, `2` unresolved or refused evidence and `3` an execution or integrity error. Argument parsing can also return `2`. The harness uses `2` for warnings.

### Semantic AP242 PMI presence

> Available since CADCLAW 0.11.0.

Declare only the semantic PMI classes the task requires:

```yaml
pmi_present:
  expected_classes:
    - dimensions
    - geometric_tolerances
    - datums
```

The gate emits a separate `present` or `absent` result for every declared
class. If the list is empty or the section is omitted, it reports
`not applicable — task has no declared PMI requirements` in the confidence
budget; it does not silently pass or open the STEP. Supported classes are
`dimensions`, `geometric_tolerances`, and `datums`.

Scope is deliberately narrow. The gate reads semantic AP242 tables through
OCCT XCAF, filters presentation-only dimension labels, and records the OCCT
reader version in report metadata. It does not inspect graphical annotation
presentation, material assignments, process or general notes, validation
properties, every GD&T construction subtype, or native-model-to-STEP fidelity.
It is a versioned declared check, not a PMI or interoperability certification.

### AP242 STEP round-trip preservation

> Available since CADCLAW 0.11.0.

The focused command, or the harness when explicitly enabled, performs an
actual OCCT XCAF import, AP242 export, and reimport. The source file is never
overwritten; omit `--roundtrip-out` to use a temporary derivative that is
removed after comparison.

```yaml
roundtrip_step:
  enabled: true
  source_translator:
    family: unknown       # unknown, occt, or non_occt
  bbox_tolerance_mm: 0.05
  interface_gap_tolerance_mm: 0.05
  interface_pairs:
    - id: rail_to_plate
      tolerance_mm: 0.02  # optional; otherwise uses the global gap tolerance
      a:
        label: rail
        near_mm: [100, 20, 10]
      b:
        label: plate
        near_mm: [100, 20, 14]
```

The gate compares the exact count of CADCLAW-deduplicated imported renderable
shapes, bounded assembly/per-part geometry measures, every declared
unambiguous interface gap, and counts for supported semantic PMI classes
present in the source. The renderable-shape loader collects solids and shells
and deduplicates coincident bbox signatures rounded to 0.1 mm; this is a
defined CADCLAW method count, not an authoritative STEP product count. A real
regression test exports the same authored NIST fixture with semantic PMI
disabled and verifies that the class-count loss fails while geometry remains
preserved.

`IFSelect_RetDone` is the normal OCCT writer result. Only
`IFSelect_RetError` can proceed provisionally, and only after the writer has
created a non-empty, non-symlink AP242 file that successfully reimports into
XCAF. Reports retain the raw writer status and provisional disposition; the
downstream geometry and supported semantic-PMI comparisons remain decisive.
This recovery does not validate writer-internal references, graphical PMI, or
standards conformance. Every other writer status and every failed provisional
check is an error.

Minimum-cost one-to-one part correspondence has a fixed method limit of 256
matched renderable shapes. A larger equal-count comparison returns the
explicit `roundtrip.part_count_limit_exceeded` error before allocating the
quadratic cost matrix; it is not silently sampled or treated as a pass.

Translator family is a declaration recorded as an assumption, not something
CADCLAW infers or verifies. Independence is not applicable for `unknown` or
`occt`; a named `non_occt` source is reported only as declared independent.
An optional `authoring_reference_step_proxy` enables a clearly labeled
STEP-to-STEP proxy comparison. It is never treated as native-CAD inspection.
The gate does not compare PMI values or associations, topology or surface
classes, graphical PMI, materials, process/general notes, or standards
conformance.

### BOM-vs-CAD audit (the v0.6 headline)

```yaml
# cadclaw.yaml fragment
bom_audit:
  bom_path: bom/data.json
  rules:
    - id: 5
      expected_qty: 12
      expected_label: connector_bar
      forbidden_terms: ["maximum rigidity", "primary stiffness"]
    - id: 65
      expected_qty: 3
      expected_unit: "bars (1.0m each)"
      expected_mfg_type: buy
      required_terms: ["1m", "friction-fit"]
      forbidden_terms: ["JB Weld", "West System", "custom 2m cut"]
```

The audit catches:

- BOM `qty` / `mfg_type` / `unit` mismatches
- Required-term-missing / forbidden-term-present in `name + description + notes`
- CAD-side count drift (CAD has 16 connectors, BOM expects 12)
- BOM items with no CAD geometry (suppressed for `mfg_type: consumable / electronic / fastener`)
- CAD parts with no covering BOM rule

Private BOM fields (`vendors`, `sku`, `unit_cost`, anything starting with `_`)
are dropped at the serializer level and never appear in any report.

## How It Works

Every solid in a STEP file has a bounding box. The sorted dimensions `(dx, dy, dz)` rounded to 0.1mm form a **signature** — a fingerprint that identifies part types without needing part names or metadata.

```
(40.0, 80.0, 1000.0) → "beam"     # 4080 C-beam extrusion
(56.4, 56.4, 76.6)   → "motor"    # NEMA23 stepper
(4.0, 80.0, 96.0)    → "mount"    # motor mount plate
```

This works because mechanical parts have characteristic dimensions. A NEMA23 is always 56.4mm square. A 4080 extrusion is always 40x80mm. The harness exploits this invariant to label, count, and validate without parsing STEP metadata.

## Author

CADCLAW is authored and maintained by [Sunnyday Technologies](https://sunn3d.com), led by Nicholas Sonnentag ([ORCID 0009-0002-1897-384X](https://orcid.org/0009-0002-1897-384X)). Development uses Sunnyday Technologies' LLM-assisted engineering practice; design decisions, engineering judgment, test fixtures, and direction are owned by the Sunnyday Technologies team.

Contact: `info@sunn3d.com`

## Citation

If you use CADCLAW in published research or derivative work, please cite:

```
Sonnentag, N. (2026). CADCLAW: Automated validation framework for
STEP-based CAD assemblies. Sunnyday Technologies.
https://github.com/sunnyday-technologies/CADCLAW
DOI: 10.5281/zenodo.19647390
```

A [`CITATION.cff`](https://github.com/sunnyday-technologies/CADCLAW/blob/v0.13.0/CITATION.cff) file is included for automated citation tooling.

## Origin Story

CADCLAW was developed alongside the [M3-CRETE](https://github.com/sunnyday-technologies/M3-CRETE) open-source concrete 3D printer project to make checks over a large, part-dense authored assembly repeatable. Historical development observations motivated the inventory, interference, adjacency, dimensional, parity, and publication-boundary checks. Treat those observations as test-design inputs, not as proof of avoided fabrication costs, prevented defects, physical validation, or universal performance. The current repository tests and versioned reports are the controlling evidence for specific behavior.

See [examples/m3_crete/](https://github.com/sunnyday-technologies/CADCLAW/tree/v0.13.0/examples/m3_crete/) for the reference implementation.

## Modules

### `cadclaw.assembly_spec`
The declarative contract a human or LLM edits before compilation. Strict pydantic schema: unknown keys fail validation, generated outputs cannot overwrite protected CAD exports, and incomplete work is represented explicitly as `not_built_yet`. Defines `Instance`, `Transform`, `RelativePlacement`, and `ReviewView`.

### `cadclaw.assembly_compiler`
Resolves a spec into geometry. `resolve_relative_placements()` walks the datum chain topologically and solves constraint-placed transforms; `run_assembly_build()` compiles the STEP; `run_assembly_check_round()` builds, checks, and renders one iteration; `run_assembly_sequence()` exports the step-by-step build. Also writes the design inventory and BOM CSV.

### `cadclaw.connector_metadata`
Local coordinate frames per authored component: extrusion ends, mount faces, rail slots, wheel contacts, shaft axes, belt planes. The bridge between an authored STEP asset and reliable constraint placement. Descriptive only; it does not author geometry.

### `cadclaw.component_manifest`
Observational index of an authored STEP library: where assets live, their bbox signatures, and which entries still lack BOM or connector metadata.

### `cadclaw.inventory`
Label parts by bbox signature, count them, compare to expected inventory.

### `cadclaw.interference`
Pairwise solid-solid overlap using OCC `BRepAlgoAPI_Common`. Bbox pre-filter for performance. Reports overlap volume in mm^3.

### `cadclaw.adjacency`
Validate that parts of type A have a part of type B within N mm. Catches misplaced/scattered components.

### `cadclaw.dimensional`
Check part dimensions against expected ranges. Catches wrong thickness, swapped args, scaling errors.

### `cadclaw.pmi`
Read declared semantic AP242 PMI class presence through OCCT XCAF and report
each class independently. Graphical PMI, process/general notes, validation
properties, and standards conformance are outside this gate.

### `cadclaw.roundtrip`
Export an imported STEP document as AP242, reimport it, and compare bounded
geometry, declared interface-gap, and supported semantic-PMI class-count
evidence. Reports translator provenance and optional authoring-reference STEP
proxy comparison without claiming native-model fidelity or conformance.

### `cadclaw.kinematics`
Structural load math from assembly parameters: beam deflection (Euler-Bernoulli), motor torque budget, and belt tension against breaking/working limits. Static analysis only; it does not sweep range of motion or check clearance through travel.

### `cadclaw.tolerance`
Tolerance stack analysis: define dimension chains, compute worst-case / RSS / Monte Carlo accumulation, report Cpk process capability and per-dimension variance contribution. Identifies which dimension dominates the stack.

### `cadclaw.disassembly`
Disassembly sequence generation: auto-orders parts by type priority and distance from centroid, computes radial explosion vectors, exports individual STEP frames for animation or a single exploded-view STEP.

### `cadclaw.render`
Offscreen VTK rendering of STEP files to PNG, plus GIF stitching. `make_disassembly_gif(step, gif)` is one call — generates the disassembly frames, rasterizes them, and writes an animated GIF.

### `cadclaw.harness`
The runner. Chains gates, loads parts once, reports pass/fail with timing.

### `cadclaw_mcp/`
CADCLAW 0.13.0 provides 24 local MCP tools, including `run_harness`. `run_harness` is a stateless wrapper over the same configured-harness library entry point used by the CLI. The six `assemble_*` tools cover spec validation, compilation, the check round, component inspection, review rendering, and sequence export; the remainder run focused checks and audits. Render-producing tools return PNGs inline and can write configured output files. The server runs with the local process account's permissions and is not a security sandbox.

## CI/CD Integration

```yaml
# .github/workflows/cad-check.yml
- name: Validate assembly
  run: |
    pip install cadclaw
    python check.py assembly.step
```

Exit code 0 = passed. Exit code 1 = failed. Works in any CI system.

## Who This Is For

- **Open-source hardware projects** — evaluate configured assembly checks before release
- **CadQuery/FreeCAD users** — add repeatable checks over exported STEP assemblies
- **Small manufacturing teams** — support human QA between design and procurement
- **AI-assisted CAD workflows** — test proposed placement changes against declared gates

## Running Tests

```bash
git clone https://github.com/sunnyday-technologies/CADCLAW.git
cd CADCLAW
python -m venv .venv
.\.venv\Scripts\python -m pip install --upgrade pip
.\.venv\Scripts\python -m pip install -e .

# From a clean disposable checkout, prepare synthetic software-control
# fixtures and run every tracked pytest/unittest test through one entry point.
# Evidence is kept outside every Git checkout (collection, JUnit, logs and
# coverage), so temporary repository-classification tests stay isolated.
.\.venv\Scripts\python scripts/run_software_tests.py `
  --artifacts ..\cadclaw-test-artifacts `
  --disposable-checkout --coverage
```

The L1-L3 and v0.9 generated STEP files are software controls, not authored
production geometry or physical-validation evidence. The driver verifies that
fixture preparation does not change tracked fixture bytes, admits only exact
test-node and reason pairs for the intentional separate-MARB skips by default,
and fails on missing native/runtime coverage or any other unexpected skip. The
child process environment uses an explicit non-credential allowlist, owned
temporary/configuration roots, metadata-only child logs, and JUnit status
evidence stripped of child-controlled text. CI runs the full optional-runtime suite on
Windows and Linux with Python 3.11, plus base-package compatibility lanes on
Python 3.10 and 3.12. Those lanes become evidence only when their retained runs
pass; workflow configuration alone is not a platform qualification.

Wheel and sdist integrity are checked from an exact-commit archive. Each
artifact is installed into a temporary environment and exercised outside the
source checkout. Every loaded CADCLAW first-party module and both declared
launchers must belong to the selected distribution manifest; CLI help is
executed through the installed launcher without starting the MCP server:

```powershell
.\.venv\Scripts\python scripts/validate_distributions.py `
  --source-root . --output-root ..\cadclaw-package-artifacts
```

Most geometry fixtures are generated from CadQuery. Two attributed NIST AP242
files are committed under `tests/fixtures/pmi_semantic/`, so tests still need
no network access. Three generated tiers provide increasing complexity:

| Level | Parts | Tests |
|-------|-------|-------|
| L1: Bracket assembly | 5 | Inventory, interference |
| L2: Motor mount | 10 | Inventory, adjacency |
| L3: Gantry corner | 18 | Full 4-gate harness |

Each level has a "good" variant (should pass) and "bad" variant (deliberate errors
for the harness to catch: clipping, missing parts, scattered motors).

The suite also exercises tolerance stacking math against hand-calculated answers,
the full disassembly pipeline, the MCP server over real JSON-RPC, and end-to-end
GIF rendering.

## Requirements

- Python 3.10+; Python 3.11 is the current CADCLAW development runtime
- CadQuery 2.7+ (provides the OCCT/STEP layer; see [License](#license) for the third-party chain)
- VTK 9.3+ for rendering, plus Pillow 10+, pyyaml 6+, and pydantic 2.5+ (pulled in automatically)
- No commercial CAD software needed for CADCLAW's own checks. Validation that depends on the native CAD application — feature-tree review, native-format parametric checks — is outside CADCLAW's scope.

Run `cadclaw doctor` after install to verify your environment.

## License

MIT License. Copyright (c) 2026 Sunnyday Technologies.

The MIT grant covers CADCLAW's own source. CADCLAW is pure Python and
redistributes no third-party code: the published wheel and sdist contain no
compiled libraries. Dependencies are resolved and installed from PyPI by your
package manager, under their own licenses.

### Third-party components

CADCLAW's STEP handling is built on Open CASCADE Technology, reached through
CadQuery and the OCP bindings. **This software makes use of, and is based on,
facilities provided by the Open CASCADE Technology software.**

| Component | Role in CADCLAW | License |
| --- | --- | --- |
| [CadQuery](https://github.com/CadQuery/cadquery) | assembly, STEP import/export | Apache-2.0 |
| [OCP (`cadquery-ocp`)](https://github.com/CadQuery/OCP) | Python bindings to OCCT | Apache-2.0 |
| [Open CASCADE Technology](https://dev.opencascade.org/) | B-rep kernel, STEP reader | LGPL-2.1 with the Open CASCADE Exception |
| [CasADi](https://web.casadi.org/) (pulled in by CadQuery) | constraint solving | LGPL-3.0-or-later |
| [VTK](https://vtk.org/) | render pipeline | BSD-3-Clause |
| [Pillow](https://python-pillow.org/) | image output | MIT-CMU |
| PyYAML, pydantic | spec loading and validation | MIT |
| [PyniteFEA](https://github.com/JWock82/Pynite) (`[fea]` extra) | frame FEA | MIT |

`pip install cadclaw` therefore places LGPL-licensed binaries in your
environment (OCCT via `cadquery-ocp`, CasADi via CadQuery). CADCLAW loads them
as ordinary Python imports, modifies nothing, and redistributes nothing; you
are free to replace either install. If you bundle CADCLAW into a frozen or
containerised artifact that embeds those libraries, the LGPL terms attach to
that artifact and are yours to satisfy.

Developed alongside the [M3-CRETE](https://m3-crete.com) open-source concrete
3D-printer reference project. Project-specific geometric findings require review and do not establish physical validation, avoided cost, or production readiness.
