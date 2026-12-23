# Compiler build receipts and revision adapter (R2)

This opt-in adapter captures an actual assembly compiler build and maps its
resolved occurrences into the existing canonical-project/R1 snapshot contract.
OCP remains the numerical geometry authority; NVIDIA remains optional and is
not selected. Existing compiler, CLI, MCP, project schema and defaults are unchanged.

## Capture and compare

Use an existing assembly spec whose declared STEP output and `.cadclaw.json`
sidecar do not exist. Use a dedicated output location owned by this invocation.
The receipt directory must also be new. The adapter does not rewrite the spec.

```text
python -m cadclaw.compiler_cli --spec before.yaml --lineage example --revision r1 --out receipt-r1
python -m cadclaw.compiler_cli --spec after.yaml --lineage example --revision r2 --out receipt-r2
python -m cadclaw.revision_cli compare --before receipt-r1/build.json --after receipt-r2/build.json --out revision-detail
```

The compiler command writes `receipt.json`, `mapping.json` and, only after completed capture,
`build.json`/`project.json`. A snapshot retained inside a failed receipt remains
diagnostic; it is not emitted as a standalone accepted build. The STEP output stays at the path declared by the spec.
`REQUEST.json`, `RESULT.json` and the worker log retain each bounded attempt.
The qualified supervisor uses a 360-second deadline, owned-process cleanup and no
automatic retry. Exit zero requires a completed capture and successful cleanup.
Failed or unsupported captures retain diagnostic evidence; partial artifacts do
not establish accepted geometry. Existing outputs are refused before building.
The underlying compiler exporter is not an atomic create-only filesystem API:
the dedicated destination must not have a concurrent writer.

Use `mapping.json` to find source-group child IDs, then select those IDs with the
existing `revision_cli review --snapshot ... --instance ... --out ...` command.
Compiler parent IDs are hierarchy nodes and cannot themselves be render selections.
All parent transforms remain applied to their children. Review rechecks the
snapshot's historical source hashes; offline comparison does not reopen sources.

## Identity and coverage

Every compiler instance keeps its original ID as a hierarchy root. Every source
group becomes an identity-transform child, including the singleton case. The
receipt retains an explicit compiler-instance to child/group mapping and source
provenance. Child IDs are deterministic within this adapter; a source edit does
not establish continued group or topology identity.

The compiler imports each whole STEP. A canonical project instead uses XCAF
groups (or the qualified plain-STEP fallback). The adapter admits neither a
silent group-zero shortcut nor bbox deduplication. It compares every source's
whole compiler import against all canonical groups using a bijection of valid
solid measurements, including counts, bounds, volume, area, centroid and
centroidal unit-density inertia. Coincident equal-metric solids require separate
matches. Missing/duplicated coverage, unsupported free lower-dimensional geometry,
invalid solids and unmatched measurements fail qualification. Qualification is
numerical coverage under frozen tolerances, not a proof of exact geometric or
persistent topology identity. The per-source solid and group limits are 256, and the canonical expansion is
limited to 2048 total parent/child occurrences. Topology traversal is bounded to
4096 nodes and depth 64. The `cg_` child-ID namespace is reserved; caller IDs in
that namespace are rejected rather than silently renamed. Qualification receipts
retain per-metric maximum absolute residuals as well as counts and match selectors.

Rigid placement preserves compiler order: subtract source origin, rotate X then
Y then Z, translate. The canonical matrix is `Rz * Ry * Rx`; SI translation is
`(translate_mm - R * source_origin_mm) / 1000`. Nonunit scale is unsupported at
this gate. Resolved relative-placement dependencies already give world transforms;
they are not reinterpreted as an assembly hierarchy.

R1 occurrence counts include compiler parents **and** source-group children.
They are not compiler-part counts. A three-part singleton-source build has six
canonical occurrences and three geometric groups. A datum move can produce six
moved occurrences. Existing R1 ambiguity and incomplete-coverage behavior remains
unchanged; do not interpret `Report.passed` as complete comparison or physical
acceptance.

## Provenance and failure handling

The wrapper binds the actual `run_assembly_build` result to pre/post hashes of the
spec, source manifests, both relevant connector inputs, authored STEP sources,
exported STEP and its occurrence sidecar. It checks actual resolved instances
against the frozen prebuild plan and rejects dry-run, failed, stale or mismatched
results. An arbitrary saved Report is not accepted as a historical build receipt.

Source revisions may be supplied explicitly through the Python API. Otherwise,
`sha256:<digest>` is labeled as a derived content revision, not an authored VCS
revision. Roles, source references, the effective rigid transforms and dependency
context remain in the receipt. No material properties are inferred from compiler
roles, colors or names. Missing engineering/physical information stays missing.

`capture_compiler_build` is synchronous; use the CLI for the process deadline.
Receipt IO validates finite content, its digest and snapshot linkage, limits JSON
size, rejects duplicate keys and refuses overwrites. Digests detect content drift;
they are not signatures or proof that a supplied claim is physically true.

## Gate and remaining scope

The native controls use the committed STEP files under
`examples/relative_placement/parts`; they do not execute the fixture generator.
The relative-placement chain is compiled, shifted through its datum, and its
export reused as a nested multi-group source with rotations and a source origin.
The nested result is selectable through the existing review path. A separate
control changes a source reference to another committed STEP and requires visible
source-identity ambiguity. Snapshot measurements are compared
with an independent import of the compiler's actual output. Pure tests cover
identity/transform validation, coverage, drift, failures and receipt integrity.

```text
python -m pytest -q tests/test_compiler_adapter.py tests/test_compiler_snapshot.py tests/test_compiler_workflow.py
```

This first adapter gate leaves production revision qualification and the
interactive review surface for separate scoped work. Non-rigid scaling, arbitrary
STEP correspondence, topology matching, healing, physical validation and default
migration remain outside scope. Existing source/generation rules still apply.
The exact local receipts establish which platform and regressions passed;
registration in CI is not a claim that Linux CI has run. Nothing in this workflow
publishes, pushes or deploys an artifact.
