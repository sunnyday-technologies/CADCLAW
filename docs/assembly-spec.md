# The assembly spec

Reference for `assembly_spec.v0.1`, the declarative file `cadclaw assemble`
compiles into a STEP assembly.

A spec declares three things: **what parts** go in, **where they come from**,
and **how they seat against each other**. CADCLAW resolves it and compiles the
result with CadQuery. It places parts you authored in external CAD; it does not
generate geometry.

For a small, runnable version of everything below, see
[`examples/relative_placement/`](../examples/relative_placement/README.md).

## Minimal spec

```yaml
schema_version: assembly_spec.v0.1

meta:
  project: My Project
  assembly_id: frame_v1

component_roots:
  - examples/relative_placement       # where source_path is resolved from

outputs:
  step: build/frame.step
  views_dir: build/views

instances:
  - id: rail
    role: rail
    source_path: parts/rail_x.step
    transform:
      translate_mm: [0.0, 0.0, 0.0]
```

The schema is **strict**: an unknown key is a validation error, not a warning.
A typo in a field name fails loudly instead of being silently ignored.

Validate before compiling:

```bash
cadclaw assemble validate-spec my_spec.yaml
```

## Top-level fields

| Field | Purpose |
|-------|---------|
| `schema_version` | Must be `assembly_spec.v0.1`. |
| `meta` | `project`, `assembly_id`, `description`. |
| `component_roots` | Directories that `source_path` values resolve against. |
| `connector_metadata` | Path to the connector-frame file. Required for `place_relative_to`. |
| `manifests` | Component manifests indexing an authored STEP library. |
| `outputs` | `step`, `views_dir`, `report`, `design_inventory`, `bom`. |
| `protected_paths` | Paths a build must never overwrite. See below. |
| `instances` | The parts and their placement. |
| `review_views` | Named camera angles to render. |
| `assembly_sequence` | Ordered build steps for `render-sequence`. |
| `constraints` | Declared rules, with `severity` `info` / `warn` / `fail`. |
| `not_built_yet` | Work you know is missing, declared explicitly. |
| `assumptions` | Carried into every report's confidence budget. |
| `variants` / `active_variant` | Named configurations of the same assembly. |
| `bom` | BOM binding for the model-derived bill of materials. |

### `protected_paths`

Assembly outputs are non-authoritative by design. `protected_paths` stops a
build from writing over your real CAD exports — if an output path resolves
inside a protected path, validation fails before anything is written.

### `not_built_yet`

Rather than letting an incomplete assembly look finished, declare what is
missing:

```yaml
not_built_yet:
  - item: belt routing
    reason: Requires explicit path geometry and drive selection.
    required_for_release: true
```

These surface as warnings normally. Run
`cadclaw assemble validate-spec --release` and any item marked
`required_for_release: true` becomes a **failure**. That is the gate between
"in progress" and "shippable."

## Instances

Every instance needs an `id`, a `role`, and either a `component_id` (resolved
through a manifest) or a `source_path` (resolved against `component_roots`).

```yaml
- id: rail_x
  role: rail
  source_path: parts/rail_x.step
  transform:
    translate_mm: [0.0, 0.0, 0.0]
    rotate_deg: [0.0, 0.0, 0.0]
    scale: 1.0
  color_label: frame_black
  notes: Datum rail.
```

Position comes from **either** an absolute `transform` **or** a
`place_relative_to` block. Prefer the latter for everything except your datum.

## Constraint-based placement

`place_relative_to` seats a part against another part's connector frame instead
of typing its coordinates. Positions are then *solved* from the geometry in
front of them, so a change upstream carries the whole chain instead of
invalidating every number downstream.

```yaml
place_relative_to:
  ref: rail_x             # parent instance id
  parent_frame: end_pos_x # connector frame on the parent
  frame: face_neg_x       # connector frame on THIS part
  axis: x                 # handoff axis: x, y, or z
  side: positive          # positive or negative along that axis
  offset_mm: 0.0          # gap along the handoff axis
  lock: frame             # frame (3-axis seat) or axis (axis-only)
```

| Field | Default | Meaning |
|-------|---------|---------|
| `ref` | required | The parent instance's `id`. |
| `parent_frame` | required | Connector frame on the parent. |
| `frame` | required | Connector frame on this instance. |
| `axis` | required | Handoff axis: `x`, `y`, or `z`. |
| `side` | `positive` | Direction of `offset_mm` along `axis`. |
| `offset_mm` | `0.0` | Gap between the seated frames. |
| `lock` | `frame` | How many axes to solve. |
| `rotate_deg` | `[0,0,0]` | Orientation. `lock: frame` only. |
| `scale` | `1.0` | Scale. `lock: frame` only. |
| `source_origin_mm` | `[0,0,0]` | Source-origin correction. `lock: frame` only. |

### `lock: frame` — full 3-axis seat

The child frame origin is made to coincide with the parent frame origin, then
offset along `axis`. All three translation components are solved, so the part
self-centers on the parent's frame.

The instance must **not** also carry an explicit `transform`; author
orientation in the placement block instead. This keeps one source of truth for
where the part is.

### `lock: axis` — axis-only lock

Only the `axis` translation is solved. The instance keeps its own `transform`
for orientation and the two free axes. Use it for a part that hands off along
one axis while spanning the other two, such as a gantry beam that has no
meaningful "seat" in the spanning directions.

The authored value on the locked axis is ignored, since it is solved. In this
mode `rotate_deg`, `scale`, and `source_origin_mm` must stay unset on the
placement block, because orientation lives in the instance `transform`.

### How the chain resolves

`resolve_relative_placements()` walks the datum chain in topological order, so
a parent is always solved before its children and chains can be any depth. The
resolver reports these as findings rather than raising:

| Finding | Cause |
|---------|-------|
| `assemble.relative_placement_cycle` | The chain loops back on itself. |
| `assemble.relative_placement_ref_missing` | `ref` names an instance that does not exist. |
| `assemble.relative_placement_parent_frame_missing` | Parent has no such connector frame. |
| `assemble.relative_placement_frame_missing` | This part has no such connector frame. |

Absolute transforms still work, so migrating an existing assembly is
incremental: convert the parts that are actually coupled and leave the rest.

## Connector metadata

Connector frames are **descriptive data about parts you authored elsewhere**:
extrusion ends, mount faces, rail slots, wheel contacts, shaft axes, belt
planes. CADCLAW reads them to seat parts. It never generates geometry from them.

```yaml
schema_version: connector_metadata.v0.1
components:
  - id: rail_x
    source_path: parts/rail_x.step
    frames:
      - id: end_pos_x
        kind: extrusion_end
        origin_mm: [600.0, 20.0, 20.0]   # in the part's LOCAL coordinates
        tags: [datum, extrusion_end]
        verified: true
```

`verified: false` means the frame is a first pass that has not been checked
against the source CAD. Verify frames against rendered views before trusting
them for placement.

## Review views

`review_views` declares named camera angles. `cadclaw assemble render-views`
renders them to PNG; `check-round` renders them after a successful build.

```yaml
review_views:
  - name: iso
    view: iso        # front, back, side, top, bottom, hero,
                     # iso, iso_left, iso_below, iso_below_left
    width: 1280
    height: 720
    azimuth: 0.0
    elevation: 0.0
    opacity_by_component: {frame_rail: 0.15}
    opacity_by_instance: {target_rail: 1.0}
```

Opacity selectors use declared `component_id` or occurrence `id` values.
Values range from 0 (invisible) to 1 (opaque); unspecified occurrences are
opaque and per-instance values take precedence. The example assumes those
IDs exist in the spec. Ghost surrounding parts to inspect an opaque target's
alignment. Opacity changes visualization only; exact interference and
alignment checks still use the full geometry.

MCP `assemble_render_views` and `assemble_check_round` accept the same opacity
maps as overrides and return images plus each view's resolved occurrence IDs,
opacity and observed translucency backend state. Selective views use explicit
placed occurrence records, preserving coincident parts. An explicit STEP
override remains the rendered artifact; selective opacity requires verified
occurrence mapping and is rejected when that mapping is unavailable. Face
selectors and persistent face IDs are not supported.

Review cameras share prepared meshes within an invocation. Transparent views
request depth peeling with alpha planes and MSAA disabled; the report records
whether the backend actually used depth peeling. A transparent view fails
explicitly if depth peeling is unavailable. Review the images before relying
on hidden-feature visibility. These controls use the
core CadQuery/OCP and VTK runtime and require no USD package.

These renders serve two audiences. For a person, they are the traceability
artifact for a round: what the assembly looked like at that point. For an AI
assistant driving CADCLAW over MCP, the render-producing tools return the PNGs
as inline images, so the model can *see* what it built rather than trusting a
report. See [the MCP server](../README.md#mcp-server).

## Opt-in selected solid-pair diagnostics

`assemble check-round` and the MCP `assemble_check_round` tool can measure explicitly
selected instance pairs using the authoritative OCP solid-pair query. Enable the
check in `run_checks`; a configuration section alone does not enable it:

```yaml
validation:
  run_checks: [solid_pair_queries]
  solid_pair_queries:
    pairs: [[rail_a, plate_a]]
    linear_tolerance_mm: 0.000001
    volume_tolerance_mm3: 0.000000001
    pair_timeout_seconds: 30
    total_timeout_seconds: 60
```

Pairs must name two distinct existing instance IDs. At most 32 pairs are accepted.
The shown tolerances and deadlines are defaults. Tolerances must be finite and
positive; the pair deadline must be greater than zero and at most 120 seconds,
and the total deadline greater than zero and at most 300 seconds. Invalid
configuration does not launch pair-query workers. Dry runs and failed builds also
skip workers. Existing interference checks retain their own policies and are not
replaced or implicitly enabled by this diagnostic.

Each pair runs in an isolated child, including source import and placement.
Request and result JSON are limited to 1 MiB; each source or dependency file is
limited to 256 MiB. After placement each operand must be exactly one Solid;
Compound and multiple-object inputs are rejected, and no healing is performed.
These input limits are not memory limits. The caller binds source hashes, resolved transforms and spec/manifest/connector
snapshots to the actual build. Changed dependencies invalidate acceptance while
retaining any returned pair evidence. Results appear in
`meta.validation.solid_pair_queries`; each returned `query` retains the primitive
measurement, backend version, numerical tolerances and limitations. Aggregate
`execution_complete` means every requested native query completed execution;
`coverage_complete` and `checked` additionally require every relation to be resolved
and worker cleanup confirmed. If `result_identity_valid` is false, retained measurements
and operation counts (including `qualified`) are disqualified evidence, not accepted
results. None of these fields is a whole-assembly clearance or physical-validation claim. Intersections produce a
warning diagnostic; incomplete and unresolved work remains explicit in findings
and the confidence budget. Within-tolerance contact does not assert exact tangency.

The Python `run_assembly_check_round(..., solid_pair_cancel_requested=callback)`
argument allows cancellation of the pair phase; the callback must be nonblocking.
Deadlines and cancellation cover that phase only: the preceding build/export,
other checks and rendering remain outside its worker deadline. Process termination
and reaping have a wait grace of up to 1.2 seconds beyond the worker deadline; failed
cleanup is reported explicitly. Temporary-file cleanup and OS scheduling can add
overhead, so this is not a hard end-to-end wall-clock guarantee. The worker does not
impose a memory bound. The
synchronous MCP transport does not support responsive client cancellation of an
in-progress call; its configured pair deadlines still apply. No NVIDIA backend,
GPU acceleration, motion analysis or automatic all-pairs campaign is enabled.

## The iteration loop

```bash
cadclaw assemble check-round my_spec.yaml
```

One round: build, run the inventory and placement checks, render the review
views, and report. Edit the spec, run it again, look at the renders, repeat.

Exit codes are `0` pass, `1` fail, `2` warn-only, `3` internal error, so the
same command works unchanged in CI.

## Commands

| Command | What it does |
|---------|--------------|
| `assemble validate-spec` | Schema and path checks, no geometry. `--release` gates on `not_built_yet`. |
| `assemble build` | Resolve sources and compile. `--dry-run` resolves without touching geometry. |
| `assemble check-round` | Build, check, render, report. The main loop. |
| `assemble inspect-component` | One component's signature, part count, isolated renders. |
| `assemble render-views` | Render the declared `review_views`. |
| `assemble render-sequence` | Per-step STEPs, per-step renders, BOM CSV, optional GIF. |

Each has an `assemble_*` MCP equivalent.
