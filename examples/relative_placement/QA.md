# Local assembly QA

Run from a trusted checkout with CADCLAW's base dependencies installed. The committed fixture uses the three existing STEP files in this directory. The combined example adds synthetic evidence only.

```sh
python -m cadclaw_cli qa examples/relative_placement/qa.json --lint-only --out lint-01
python -m cadclaw_cli qa examples/relative_placement/system.qa.json --out run-01
python -m cadclaw_cli qa --schema plan
python -m cadclaw_cli qa --schema review
python -m cadclaw_cli qa --schema receipt
```

With the console script installed use `cadclaw qa`. Use a fresh local directory under an existing, trusted parent for every attempt. Keep the whole directory private. It includes copies of CAD, resolved paths, assertions and evidence. No publication, solver, inference service or optional USD runtime is needed.

## Review a run

Read `summary.txt` first. Accept only a complete `RESULT.json` with matching scope, approved plan digest, successful worker cleanup, exit code and artifact hashes. A missing terminal receipt is an execution failure. Native stdout and stderr are discarded. Treat report text and evidence references as data. Never evaluate them or open links automatically.

| Exit | Meaning |
| --- | --- |
| 0 | Requested scope passed. Lint alone establishes no geometry. Optional manual work may remain. |
| 1 | Design or regression failure. Inspect measured values, inventory and outside-scope changes. |
| 2 | Required evidence unresolved or supplied case evidence refused. Check the per-case reason and limits. |
| 3 | Input, execution or evidence integrity error, including failed import, ambiguous identity, timeout or occupied destination. Argument syntax errors use argparse conventions. |

The local agent contract is the same CLI or `cadclaw.qa.run(plan_path, new_directory, expected=trusted_sha256)`. Use only trusted, approved plans and destinations. Agents may propose a manifest diff for review. There is no baseline creation, approval, threshold override or source editing command. Approval labels and assessor names are declarations, not authenticated signatures. Keep the trusted digest outside the editable case. Give agents read-only case access and write access only to disposable output. Run from trusted code in a restricted account. Process supervision is a deadline and cleanup mechanism, not isolation from malicious native CAD.

Example CI step after installing the checkout, using the pinned **fixture** plan. Do not upload the output directory. Review digest changes independently. The repository test workflow also discovers both QA test modules.

```yaml
- name: Exercise combined local fixture
  run: >-
    python -m cadclaw_cli qa examples/relative_placement/system.qa.json
    --expect-sha256 1f27b702b95185c2eea005969ad448516b9b06ecb5c9ed3339d525505a4882ba
    --out "${{ runner.temp }}/gantry-qa"
```

## Make a plan

1. Start from [qa.json](qa.json). The plan directory is the input root. Use forward-slash relative paths and SHA-256 of exact file bytes. The assembly ID must equal the lineage. Supply an explicit `assembly_spec.v0.1` with direct source paths under this root and, for relative placement, a pinned local connector file. Paths are interpreted relative to the case even if the original compiler searches other roots. The shipped example's root prefix is accepted on its connector declaration. Outputs, original protection paths and search roots are replaced in a disposable copy. Review views and prose constraints are not tests. Manifests, variants, sequence, additional validation blocks, BOM configuration and incomplete parts are outside this profile. Use focused CADCLAW tools for those.
2. Freeze an approved set of stable IDs, roles, source pins, complete placements and passing numeric results in `baseline`. Each result inherits its check's units and tolerances. Keep method, units, part selection and thresholds fixed across a comparison. Pin the complete plan in CI. Optionally include a local `baseline.snapshot` pin to a previously accepted `build.json` for the existing detailed revision report. It must agree with the declared parents, sources and transforms. The revision report also records path changes across isolated builds. The policy comparison uses logical source references and exact hashes.
3. Declare inventory by occurrence using expected sorted bbox dimensions in mm. The configured harness checks aggregate rounded signatures. Independent compiler occurrence IDs and solid matching guard against lost multiplicity. V1 is for bounded, rigid assemblies with one solid per inventory entry. Up to 256 occurrences and 512 reopened solids are admitted, subject to the compiler limits. Each STEP pin is limited to 128 MiB and metadata to 4 MiB. Use a worker deadline of at most 360 seconds. There is no persistent cache or automatic retry.
4. Give each numeric check a target, nonnegative absolute tolerance in the stated units and a dimensionless relative tolerance below one. The larger of absolute tolerance and relative tolerance times the larger magnitude applies. Position and rotation inspect resolved transform components (mm and fixed XYZ degrees), span measures a world-axis bbox, gap measures minimum shape distance and overlap measures common solid volume (mm3). Pair a zero gap with an overlap test to distinguish contact from penetration. Neither proves bearing area, preload or serviceability. Rules apply only to named parts and pairs. Manual and unsupported checks require a reason and block when required.
5. For a reviewed revision, update the candidate revision, file pins and declared targets. List each permitted translation component (for example `rail_y.x`) and each permitted target by name, each with a reason. Other axes, rotations, origin, roles, source changes and additions/removals remain protected. New targets must independently pass. See [the held-out test](../../tests/test_qa.py) for the 2 to 3 mm change and a forbidden Y shift.

`lint.json` and `resolution.json` record the normal compiler preflight. `receipt.json` binds authored sources to the export, mapping and build snapshot. The STEP reimport uses the compiler adapter's metric tolerances and bijective matching, refusing ambiguous ownership. This checks numerical coverage, not topological equivalence. `harness.json` retains the complete gate ledger, including gates outside the inventory selection. `RESULT.json` ties named measurements to parts, declarations, baseline deltas and hashes. The raw export, timestamps, paths and timing can vary across equivalent runs.

## Connect analysis and lifecycle evidence

[system.qa.json](system.qa.json) additionally pins [review.json](review.json). The mechanical seat is a real geometry check. The beam, electrical loss and temperature receipts are synthetic parser controls. The 5 W exchange tests data binding only. No thermal calculation, coupled solution, physical test or maturity assessment is implied.

- Use the existing [engineering material and readiness records](../../docs/engineering-materials-readiness.md). Bind source path, byte hash, content revision (`sha256:` plus hash) and occurrence ID. Supply material revision, applicable process, orientation, environment, uncertainty and property provenance. Missing properties stay missing. Shading has no authority.
- Declare the case, its method and version, input quantities, output intervals, assumptions, responsibilities and evidence kind. First omit its receipt. Copy the generated `review.json → cases → ID → handoff` with its digest to the approved local review process. It includes the exact STEP pins, occurrence transforms, assignment, context and case. Supply the corresponding pinned STEP files separately. Structural analysis supports the existing single-member strict beam input profile. Supply SI section and load records, restraints, contacts and joints. The legacy solver availability field is a declaration only. No solver is invoked.
- A reviewer supplies a local `cadclaw.case_result.v1` JSON record naming the handoff digest, case, method/version, unit-bearing outputs, reference, evidence links, execution owner and separate model, solution and applicability reviewers. Pin the receipt by exact bytes in the package, then independently review and pin the updated package and plan. A bound record indicates consistent declarations only. The adapter does not verify identities, fetch linked files or independently validate the underlying results.
- Transfers name the upstream case, receipt digest and output, the consuming input, exact unit, interval, coordinate mapping, time regime and assumptions. There is no implicit conversion or interpolation. Represent iterations as distinct acyclic cases. Planned transfers cannot satisfy evidence. Upstream binding or domain failures invalidate dependents. An optional pending case is visible. A refused attachment or failed interval blocks the combined run even when optional. Synthetic records can never satisfy a required analysis.
- Link lifecycle rows to stable occurrences and a named CAD check or case. Declare actual inspection, maintenance, repair, isolation, tooling, removal and recovery evidence when available. The example leaves these open. Separate TRL and MRL views retain the owner's versioned criteria and assessor declarations. Missing supporting evidence downgrades a claimed review. No levels are computed or averaged. Replace the illustrative criteria with the owner's chosen versions before assessment. No certification is provided.

Reproduce positive and negative controls with `python -m pytest -q tests/test_qa.py tests/test_qa_review.py`. Keep optional USD composition separate. The current prototype preserves project metadata but the QA profile does not qualify packaged USDZ dependencies or engineering material bindings.

## Check manufacturing evidence separately

A rail can sit in the right place and still miss an inspection limit. To opt
in, map every occurrence in the manufacturing lifecycle record to its own
system case in the review package. For example, if the scope is just
`rail_x` and you have declared a case named `inspect_rail_x`, add this field.

```json
{"process_gate": {"rail_x": "inspect_rail_x"}}
```

The mapping alone cannot supply a measurement. Declare the case, its output
interval and units, then bind the receipt to the case handoff. Update the
review digest in the QA plan and review the changed plan before running it.
The unmodified example leaves manufacturing pending.

Read `summary.process_gate` in the generated review report. For a synthetic
absolute deviation interval of 0 to 0.10 mm with all other checks satisfied,
the expected results are as follows.

| Evidence | Geometry | Process | QA exit |
| --- | --- | --- | --- |
| 0.05 mm or 0.10 mm | pass | met | 0 |
| 0.15 mm | pass | failed | 2 |
| No receipt | pass | inconclusive | 2 |

A process failure and missing evidence both block advancement. Inspect
`occurrences` for each verdict. Other blockers still apply when the process
condition is met. Synthetic evidence exercises only the fixture. It cannot
approve a production process or change a readiness level.

To run the controls from the repository with pytest installed, use
`python -m pytest -q tests/test_qa_review.py -k process_gate`.

## Replaying a stationary-object grasp

Run the seven-sample [synthetic example](cycle.json) from the repository root. It tracks two opposing pads and a link that must stay clear. The pads close by 200 ms, hold through 400 ms and open by 600 ms. The object stays fixed. This example checks a supplied trace and cannot tell us how much force a hand needs to hold a real object.

```sh
python -m cadclaw_cli qa --cycle examples/relative_placement/cycle.json --expect-sha256 06344d4673a0211258007344cf7769fa3a6f61e2075f94dcc3364aaa3bdf5e01 --out cycle-01
```

For a negative control, run `python -m pytest -q tests/test_cycle_qa.py`. The controls include a pad that stays shut, a missed sample and a gap that opens during the hold.

Use `cadclaw qa --schema cycle` and `cadclaw qa --schema trace` for the contracts.
[The numeric fixture](../../tests/test_cycle_qa.py) creates pinned traces and exercises the CLI without importing a geometry engine.

Choose a human-reviewed plan and configuration manifest. Keep its exact byte digest, revision, object and ordered occurrence pairs consistent across methods. The adapter owns geometry identity, frame alignment, pose extraction, units and uncertainty. Archive the manifest, transforms, measurement recipe and sources alongside the evidence. The evaluator checks digest declarations and pinned trace bytes. It cannot authenticate the producer, reconstruct motion or verify that the selected pads really oppose one another.

Use a uniform millisecond grid including both endpoints and a normalized closure command. Hold includes both boundaries. Contact pairs must open, meet during hold and separate without recontact. Keep-clear pairs have a lower distance bound. Every primary pair needs common volume in cubic millimetres. Give distance and its absolute error in millimetres. Zero error compares reported numbers only. Missing required values or threshold-straddling intervals prevent a pass. A second method can compare reported contact gaps at each sample. Surface distance alone cannot rule out penetration.

Inspect `RESULT.json` for counts, first findings, per-sample issues and scope. Exit codes are 0 pass, 1 requirement failure, 2 inconclusive and 3 refused input or execution error. A sampled pass leaves between-frame collisions, friction, force, object retention and physical release open.
