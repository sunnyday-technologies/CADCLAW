# Optional USD project composition prototype

`cadclaw.usd_project.write_project(path, manifest)` writes a new local USD project;
`read_project(path)` reconstructs its canonical `cadclaw.project.v1` manifest.
The destination must not already exist. OpenUSD Python bindings (`pxr`) are an
optional runtime dependency, imported only by these calls. Missing bindings raise
`USDUnavailableError`. Existing command defaults and NVIDIA remain unchanged.

The common manifest uses metres for translations, active column-vector proper
3-by-3 rotation matrices, and Z as the up axis. Authored STEP geometry remains in
millimetres. Each source records its absolute local path, SHA256, revision and
`geometry_units: mm`. Occurrences name a source, an optional zero-based authored
group index, a parent occurrence and a rigid local transform. A null source names
a hierarchy-only node. Shared project validation and geometry hydration own the
source-byte checks and OCP source cache; the USD adapter never imports CAD.

The USD stage explicitly authors `metersPerUnit = 1` and `upAxis = Z`. It contains
one source definition per source record under `/Project/Sources`, and actual
nested Xform prims under `/Project/Occurrences`. Each sourced occurrence has an
instanceable child with an internal USD reference to its source definition.
Definitions contain STEP asset provenance, not editable geometry copies. The
adapter transposes the manifest's column-vector rotation into USD/Gf's row-vector
matrix convention without rounding or rescaling. Parent transforms compose in
USD; the shared core uses the same local transforms when hydrating STEP groups.

The root's `cadclaw:project:schema = cadclaw.usd_project.v1` identifies this custom
mapping. `cadclaw:project:engineeringRecords` and
`cadclaw:project:analysisReferences` hold finite JSON strings. Supplied, assumed,
and missing values, units, uncertainty and reference identifiers are retained
without interpretation. This is a versioned custom metadata contract; it is not
qualification of a UsdPhysics material, mass or mechanical-analysis schema.

Reading inspects Sdf before composing the stage and rejects external references,
sublayers, payloads and unsupported composition. It then reconstructs source
identity from actual internal references, parent identity from actual hierarchy,
and placement from actual xform matrices. It rejects animation, reset transform
stacks, scale, shear, reflection, nonfinite values, unknown geometry, local source
overrides and incompatible units. It does not recover a stored manifest JSON in
place of reading the scene. This first prototype accepts its documented local,
static composition subset, not arbitrary USD assets or remote asset resolvers.

A geometry-only STEP export does not preserve this USD hierarchy's engineering
material or analysis records. Keep the USD project and engineering sidecar with
the exported geometry; no material/analysis interoperability claim is made for
ordinary STEP exports. Static geometry and assigned properties do not establish
physical validation, simulation validity or whole-assembly clearance.

API references: [OpenUSD stage metrics](https://openusd.org/dev/user_guides/schemas/usdGeom/overview.html),
[internal references](https://openusd.org/release/api/class_usd_references.html),
[Sdf layer composition dependencies](https://openusd.org/release/api/class_sdf_layer.html),
and [hierarchical transform cache](https://openusd.org/24.08/api/class_usd_geom_xform_cache.html).
