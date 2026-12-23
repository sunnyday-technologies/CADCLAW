# Build snapshots and revision reporting (R1)

This opt-in prototype captures canonical-project builds and compares explicit
occurrence declarations in one caller-supplied lineage. OCP remains the geometry
authority. NVIDIA is optional and is not selected by this workflow. Existing
CADCLAW commands, dependencies, provider choices and defaults are unchanged.

## Run

Use an existing `cadclaw.project.v1` JSON manifest with authored STEP sources,
exact source SHA-256 values, explicit occurrence IDs and rigid placements.
Source paths are absolute; snapshot files retain the manifest and its provenance.
A USD project can be read through the existing optional `usd` extra; it does not
replace the authored STEP source or OCP characterization.

```text
python -m cadclaw.revision_cli build --project before-project.json --lineage example-build --revision r1 --out build-r1
python -m cadclaw.revision_cli build --project after-project.json --lineage example-build --revision r2 --out build-r2
python -m cadclaw.revision_cli compare --before build-r1/build.json --after build-r2/build.json --out comparison
python -m cadclaw.revision_cli compare --before build-r1/build.json --after build-r2/build.json --instance part-01 --limit 10 --out selected-detail
python -m cadclaw.revision_cli review --snapshot build-r1/build.json --instance part-01 --view iso --out selected-before
```

Every output directory must be new. Each attempt has `REQUEST.json`, a worker
log and `RESULT.json` with artifact hashes. The existing owned-worker supervisor
bounds execution to 360 seconds and reports cleanup. No automatic retry occurs.
Exit 0 means completed within that command's reporting scope; nonzero means the
result is not accepted as complete. Comparison uncertainty yields worker exit 2
and outer CLI exit 1 even when useful diagnostic reports were written. Timeout,
cancellation or cleanup failure also prevents acceptance. Review images from
failed attempts are diagnostic only.

`build` writes `build.json`, including failed or incomplete geometry coverage.
`compare` writes the full `report.json`, compact `summary.json`, and selected
`review.json`/`review.md`. Repeat `--instance` or `--event` to select details;
when both are supplied they intersect. `--limit` defaults to 50 (0 through 10000
accepted). Global counts, overall status and uncertainty remain visible even
when all event details are omitted. An unknown or duplicate selector fails.

`review` renders only the explicit geometric occurrence IDs. Hierarchy-only
nodes cannot be selected, but their transforms are retained when placing children.
It writes a 640 x 480 OCP/VTK image and a receipt binding the image hash, snapshot,
selection, source hashes, group selectors and world placements. Available views
are `iso`, `front` and `top`. Display tessellation uses 0.5 mm tolerance and 0.3
angular tolerance. Display colors do not imply engineering materials. Review
requires a complete snapshot and unchanged, available source bytes before and
after rendering. Removed occurrences are reviewed from the **before** snapshot;
stale or missing historical files fail instead of substituting current geometry.
Comparison itself is offline and does not reopen geometry sources.

## Contracts and interpretation

`cadclaw.build_snapshot.v1` binds lineage, revision, canonical manifest hash,
OCP characterization evidence and explicit coverage to a deterministic snapshot
ID. The ID excludes timing and is a content digest, not a signature or proof of
physical truth. Reader validation checks the digest, source/occurrence bindings,
world placements, aggregate evidence and counts. Duplicate JSON keys, nonfinite
values, unexpected or duplicated groups and inconsistent evidence are rejected.
Snapshot files are limited to 32 MiB and are written without overwriting.

A missing expected group or unsuccessful solid remains incomplete; a failed
capture retains the requested manifest and a stable redacted error code. Completed
geometry does not mean material properties are known or an analysis is ready.
Existing characterization statuses and assumptions remain in the snapshot.

Revision reports use the existing `Report` envelope, with extension data under
`meta.revision`. `summarize_revision` returns global `counts`, `execution_complete`
and `comparison_complete`. Consumers must use these explicit fields rather than
interpreting `Report.passed` as complete comparison or physical acceptance.

- Identity matches only an exact occurrence ID in the same explicit lineage.
  The caller owns continuity of those declarations. There is no automatic rename.
- Added, removed, moved and modified counts can overlap. A local transform edit
  is both a move and a modification; movement inherited from a parent is detected
  from world placement. Hierarchy nodes are counted explicitly alongside geometry.
- World placement thresholds are 1e-9 m for translation and 1e-10 for rotation
  matrix elements. Reported numerical property differences remain visible.
- Changed source bytes or group selectors establish a declaration modification;
  they do not prove persistent part topology. Such comparisons retain explicit
  ambiguity and suppress same-part numerical deltas. Shared byte hashes and group
  selectors permit before/after group component-sum evidence, not face matching.
- Unmatched removed/added IDs with the same source hash and group selector remain
  separate events with candidate identity ambiguity, even for a unique pair.
- Source paths, revision labels, hierarchy, engineering records and analysis
  references are reported as metadata changes. A changed source revision with
  unchanged bytes does not itself prove different geometry.
- Missing/failed geometry yields a FAIL report. Ambiguity yields WARN and makes
  `comparison_complete` false. Two failed builds never qualify as a complete,
  unchanged comparison. Selected detail retains global status and omitted counts.
- Stable event IDs and JSON pointers link changes to exact frozen evidence.
  There are no invented persistent face IDs. An unchanged count describes supplied
  declarations and measurements, not physical equivalence or safety.

Python APIs are `capture_build`, `make_build_snapshot`, `validate_build_snapshot`,
`read_build_snapshot`, `write_build_snapshot`, `compare_builds`,
`summarize_revision` and `select_revision`. Native capture/review API calls are
synchronous; use the CLI for the bounded process lifecycle.

## Validation gate and remaining work

R1 acceptance uses the committed authored `plate.step`, `rail_x.step` and
`rail_y.step` controls under `examples/relative_placement/parts`. It covers real
OCP snapshots, additions/removals, placement changes, changed-source ambiguity,
selected review, source drift failure and offline historical comparison. Pure
controls cover digest/evidence rejection, hierarchy, incomplete coverage,
selection, CLI failure receipts and optional dependency isolation. Existing
geometry, project, material, USD and assembly regressions remain required.

```text
python -m pytest -q tests/test_build_snapshot.py tests/test_revision_report.py tests/test_revision_cli.py tests/test_revision_workflow.py
```

This is the first validation gate, not the entire reporting roadmap. Next work
requires a separate bounded decision: adapt assembly compiler build receipts to
this identity contract, qualify representative authored production revisions,
and decide the interactive review surface. General STEP correspondence, topology
matching, automatic occurrence reconciliation, whole-assembly physical validation,
and defaults migration are outside R1. This implementation does not run new
solvers, generate authored geometry, push, deploy or integrate itself into another
checkout. Local exact-commit receipts define the evidence actually obtained; CI
configuration alone is not a claim that Linux CI passed.
