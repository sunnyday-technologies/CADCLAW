# Geometric characterization and conditioned physical estimates

`cadclaw.characterization.characterize_solid` is an opt-in Python primitive for
one valid authored CadQuery `Solid`. It copies the operand before native checks
and computes OCP volume and surface integrals without healing or generating parts.
It has no NVIDIA dependency. Native imports are lazy; process limits and scheduling
remain the caller's responsibility.

```python
record = characterize_solid(
    authored_solid,
    source_scale_to_m=0.001,
    placement={"rotation": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
               "translation_m": [0, 0, 0]},
    frame="assembly",
    source_identity={"source_ref": "parts/authored.step",
                     "source_sha256": verified_digest,
                     "source_revision": "r1", "instance_id": "part-1"},
)
```

The source scale is required and converts source coordinate lengths to metres.
Placement accepts only a proper rigid rotation and SI translation, using active
column vectors: `p_out = rotation @ p_source_m + translation_m`. Placement does not
rescale geometry. Invalid units, nonfinite inputs, reflection, shear and nonuniform
scale are rejected. Coordinates and tensors use the named output frame; the tensor
origin is the reported centroid, with axes parallel to that frame's axes.

The `cadclaw.characterization.v1` result separates:

- `volume_m3`, `area_m2`, `centroid_m` and `inertia_centroid_m5`: geometric integrals.
  The inertia is normalized by density, with units m^5. It is not physical inertia.
- `physical`: material evidence, distribution assumptions, mass in kg, COM in m and
  centroidal inertia in kg*m^2. Missing or invalid physical inputs remain visible
  without discarding otherwise valid geometric measurements.
- `execution_status`, `validity`, `stage` and `error_code`: execution and shape status.
  Exceptions use fixed codes; no native exception text is returned.

Physical estimates require an explicit engineering material and an explicit
uniform volumetric mass distribution. `distribution="uniform"` is recorded as an
assumption. A distribution evidence dictionary may specify `type="uniform"`, a
`status` and a provenance list. Density retains its supplied `confirmed`, `assumed`
or `missing` status; no density-one physical default is supplied. Property
applicability restrictions must match `applicability_context` before use.

`mass_override_kg` accepts a positive number or a kg property evidence record.
A number is marked assumed. An override alone supplies mass, not COM or inertia.
With an explicit material and uniform distribution, the override scales the
geometric inertia by `mass / volume`; the result records that this effective
density does not come from the material density. Missing material properties,
including density when an override is used, remain visible. These calculations
are conditional estimates and do not establish as-built density, infill, material
homogeneity or physical validation.

`aggregate_characterizations(components, semantics=..., frame=...)` combines
records already expressed in the same frame. `semantics` must be
`component_sum` or `declared_non_overlapping`. The latter records a caller assertion;
it does not test overlap. Neither computes a Boolean union. Areas include internal
and contact surfaces; overlapping components are counted separately. Geometric
centroid uses volume weights, physical COM uses supplied component mass weights,
and both centroidal tensors use the parallel-axis theorem.

Coverage reports requested, geometrically completed, mass-available and fully
characterized physical component counts. Incomplete geometric coverage leaves
whole-group geometric quantities null. Missing mass leaves whole-group mass null;
known masses with unknown distributions may be summed, but COM and inertia remain
null. Every input component and its missing/assumed/error evidence is retained.
No missing component is silently omitted from a claimed complete total.

`cache_key` binds source identity, the copied BREP serialization hash, material and
distribution evidence, applicability, placement, units, frame, OCP/Python versions
and algorithm settings. There is no persistent cache. Source identity is supplied
by the caller; the primitive does not reread a STEP path or verify a claimed source
file hash. Invalid physical inputs have no reusable cache key. Aggregate keys bind
all component records and aggregation semantics.

The implementation uses OCP's centroidal inertia convention and converts each
integral by its dimensional power of the source scale. See the primary
[GProp_GProps reference](https://occt3d.com/dev/doc/refman/html/class_g_prop___g_props.html)
and [BRepGProp reference](https://occt3d.com/dev/doc/refman/html/class_b_rep_g_prop.html).


`condition_physical_properties(geometric_result, material=..., distribution=...,
mass_override_kg=..., applicability_context=...)` is a pure, copy-returning API
for reusing completed geometric measurements after material or assumption changes.
It performs no native query. It accepts validated single-solid records or complete
component-group records, validates the finite SI integrals and frame, and binds a
new cache key to the geometric identity and new physical inputs. Invalid or
incomplete geometry produces an explicit unsupported physical result.

For a group, one mass override applies to the entire component sum exactly once.
A uniform assumption applies to that summed volume measure, so overlapping regions
are counted separately for each component. This is mathematically a weighted
component sum, not a union or proof of a realizable assembly. `physical.conditioning_scope`
and `physical.coverage_complete` describe the new whole-group estimate. Original
component-level `coverage` and component evidence remain unchanged; the method does
not invent per-component material assignments. A missing uniform assumption keeps
COM and inertia unavailable even when an override supplies total mass.
