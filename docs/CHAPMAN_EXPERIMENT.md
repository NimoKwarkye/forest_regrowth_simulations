# Chapman comparison experiment

`study-chapman.json` extends the existing Slurm workflow. It preserves the established
cluster source, executable and instruction paths, but uses its own workspace and
prepared inputs. The original `study.json` and original input files are unchanged.

## Design and assumptions

- Simulate all **12,297 supplied Chapman-overlap grid points**, annually from 1800
  through 2041, following the normal spin-up. No forest threshold restricts the runs.
- The `Forest` stand uses natural establishment, with management starting in 1901:
  one common clearcut, no planting, no periodic cuts, fire/background disturbance
  suppressed during recovery. Land-use transitions continue. `NATURAL` is a separate
  land-cover class: its tree carbon is not included in the forest comparison.
- Both runs share pre-1901 forcing and the same prepared HILDA net fractions. The CF
  treatment repeats 1901–1910 weather from 1901 and freezes CO2 and N deposition
  at their 1901 values. FF uses historical forcing followed by an explicit extension:
  repeat 1994–2023 weather after 2023; hold CO2 at 2022 after 2022 and N deposition
  at 2020 after 2020. Neither is a future climate projection.
- In both prepared land-use products, FOREST is added to NATURAL and FOREST is
  set to zero for 1800–1899. Other fractions retain their source values. The dynamic
  product uses the original annual fractions from 1900 through 2020, then holds
  2020. The reference product repeats the original 1900 fractions from 1900 through
  2041. This freezes every land-cover column, not only forest.
- Restoring FOREST in 1900 is a model land-cover transition, not merely renaming
  mature forest. The existing 1901 clearcut remains configured. Interpretation of
  the pre-cut forest state must account for the model's 1900 transition handling.
- The six supplied classes are
  enabled. The existing `crop_n_hilda_plus.ins` profile supplies crop definitions;
  in the absence of crop-specific fractions, `frac_fixed_default_crops=1` uses the
  model's suitable rainfed defaults. External gross transitions and wood-harvest
  inputs are disabled. Net fractions cannot reconstruct hidden gross turnover.
- Standard FOREST expansion creates new stands (`expand_to_new_stand[FOREST]` in
  this source); `transfer_level=2`, `iftransfer_to_new_stand=0` retain the established
  pooled donor implementation. The age output therefore follows actual model patch
  resets, not individual tree ages or a stand's original identification number.
- Ten sites are sampled reproducibly **during analysis**, with seed 1901, from
  points with `FOREST > 0.30` in 1900. Exactly 30% is excluded. Maps and domain
  summaries use all simulated sites, irrespective of this selection.

## Source changes

The local source under `F:/post_doc/guess_model/european_applications` has been updated.
`model_changes/forest-age.patch` carries the same changes for the cluster copy.
It builds on the existing patched CFX forcing implementation used by this project.
Apply only if these changes are not already installed:

```bash
cd /bg/home/kwarkye-n/eu_applications/svn_eu/european_applications
patch --dry-run -p1 < /path/to/forest_regrowth_curves/model_changes/forest-age.patch
patch -p1 < /path/to/forest_regrowth_curves/model_changes/forest-age.patch
```

Rebuild the configured `build_new/guess` using the project's existing build procedure.
Do not run the new configuration with the previous binary. New declarations are
`file_forest_age` and `fixed_ndep_from_year`. The latter preserves the previous
whole-run behavior by default; the paired experiment supplies an explicit switch year.

`forest_age.out` contains `Lon Lat Year Age Area AGC`:

- `Age`: completed years after the patch reset; 1901 clearcut is age 0 at year-end,
  2041 is age 140 for the surviving original cohort. Age 0 can already contain that
  year's growth; it is not an instantaneous measurement immediately after cutting.
- `Area`: sum of patch fractions of **gridcell area** at this exact age.
- `AGC`: area-weighted live TREE carbon density within that forest age, kg C/m².
  It uses the existing source convention `0.78*(cmass_leaf + cmass_wood())`, with
  grasses excluded. This factor is an approximation, not a new biomass allometry.
- If FOREST area is absent, a single `Age=-1, Area=0, AGC=0` row proves coverage.

Output aggregates patches with identical ages to keep files manageable. It does not
preserve individual patch identities. Collection requires every cell/year, unique
cell/year/age rows, valid area sums, and no surviving forest older than elapsed time
since the common cut. Cells with no forest or zero growth remain valid. Mixed-use
harvest fluxes may occur after 1901 through land-use change; they are not treated as
unplanned periodic management cuts. The original controlled-regrowth checks remain.

## Prepare and run

The updated inputs are prepared in `prepared-chapman-natural-history/`. The earlier
`prepared-chapman/` directory is retained unchanged. To prepare
a fresh copy elsewhere, run `pip install -r requirements-chapman.txt`, update the three `chapman.source_*`
paths, then run:

```bash
python regrowth.py prepare-inputs --study study-chapman.json
# Equivalent standalone script:
python prepare_chapman.py --study study-chapman.json
```

Preparation refuses to overwrite an existing output directory. On Windows it retries
a busy-directory rename and can publish checksum-verified file copies instead. An
`INCOMPLETE` marker prevents simulation generation from using a partial copy; a
failed publication retains the complete staged product for recovery. It checks all four
raster bands at every point, preserves gridlist order and trailing site fields,
checks complete 1800–2020 land-use histories, and records source/product SHA256 hashes.
Copy `prepared-chapman-natural-history/`, the config, and the updated tool to the cluster together;
analysis does not need the original raster or its Windows path. Preparation data
and simulation results are excluded from Git.

The command runs before loading any cluster instructions, so preparation works locally
without the Linux model directories. `--dry-run` prints the intended years and output
paths without loading raster dependencies or writing files. The implementation is
`lpjregrowth/chapman_inputs.py`; `prepare_chapman.py` is a convenient wrapper.

Both simulation land-use files have exactly the supplied column order, a whitespace
separator and decimal numeric years (for example `1900.0`):

```text
Lon Lat Year URBAN CROPLAND PASTURE FOREST NATURAL BARREN
```

Unchanged source fraction tokens retain their precision. Tiny numerical values just
outside [0,1] are clamped within the existing tolerance. No CSV delimiters, extra
columns or comment lines are added. `forest_reference.csv` remains separate site
selection metadata; it is not a land-use file supplied to LPJ-GUESS.

`prepared_landuse.dynamic` points to `landuse_dynamic.txt` and
`prepared_landuse.reference` points to `landuse_reference.txt`. Each controlled-landuse
scenario chooses one with `"landuse_product": "dynamic"` or `"reference"`. CF and FF
currently both select dynamic, preserving the environmental forcing comparison.
To run that pair under reference land use, set both to reference. Different land-use
histories between CF and FF would confound the forcing contrast and are rejected.

The configuration retains the established cluster paths. Existing placeholder
partitions still need real values in `examples/cluster.json`. The new config leaves
`executable_compatibility_confirmed` and `landcover_audit_confirmed` false until the
rebuilt binary and the generated mixed land-cover setup have been checked. These
are the existing submission checks, not a new approval mechanism.

```bash
python regrowth.py validate --study study-chapman.json
python regrowth.py generate --study study-chapman.json
# After verifying the rebuilt binary and mixed land-cover inputs:
python regrowth.py prepare --study study-chapman.json
python regrowth.py submit --study study-chapman.json --watch
python regrowth.py analyze --study study-chapman.json
python regrowth.py plot --study study-chapman.json
```

`prepare` snapshots the reference parameter/fraction tables along with generated
land use. Analysis rejects changed references, changed experiment definitions,
incomplete archives, or different area-by-age histories between the paired runs.
A real cluster pilot is still needed to verify the reset and land-cover behavior;
local C++ syntax checking and synthetic integration tests do not replace it.

## Interpretation of products

The raster's band order is A, b, c, d. The reference equation is
`B(age) = A*(1-exp(-b*age))**c + d`, in dry biomass Mg/ha. Multiplication by
`0.1 * carbon_fraction` converts to kg C/m². The assumed carbon fraction is explicitly
0.5. No extra carbon conversion is applied to LPJ-GUESS carbon outputs.

For each cell/year, the reference is evaluated at **each actual forest age** and
then weighted by its model area. Using the average forest age instead would bias
this nonlinear comparison. Neither model's forest-density estimate is defined
when no forest exists; its forest contribution per gridcell area is zero.

Under `chapman-workspace/results/`:

- `chapman.sqlite`: exact annual age records, cell aggregates, paired contrasts and
  20-year age-band summaries. Missing age-year combinations remain missing.
- `chapman_cell_year.csv`: both forest-density and gridcell-contribution estimates
  and biases, including zero-forest cells.
- `chapman_metrics.csv`: per-cell mean bias and RMSE over post-cut occupied age-year
  samples, weighted by forest fraction. This is not a fit of a timeless growth curve.
- `chapman_domain_metrics.csv`: annual area-weighted bias and RMSE of forest carbon
  per gridcell area across the full sampled domain.
- `chapman_age_year_bins.csv`: forest-area-weighted means by calendar year and
  20-year age band; different climate years are not silently pooled.
- `environment_cell_year.csv`: FF minus CF on matching age-area histories. This is
  a combined forcing contrast, including interactions, not isolated CO2 attribution.
- `selected_sites.csv`: the reproducible ten-site analysis sample.
- `chapman-analysis.json`: provenance, definitions, assumptions and limitations.
- `chapman_plots/`: selected-site original-cohort curves and exact-age/year heatmaps;
  whole-domain age-band/year heatmaps; paired maps and difference maps every 20 years
  from 1901 to 2041. All biomass maps use gridcell area, including cells with no forest.

A 1961 map is 60 years after the common reset, but later forest cohorts in that map
can be younger than 60. Each is compared against its own Chapman age. The original
1901-cohort curves show only surviving area of that cohort; land-use removal can
change the composition of the surviving patches. The Chapman reference has no
calendar-year forcing dimension, uncertainty bands or age-fit support metadata.
The 12,297-point domain is the overlap sample, not complete global forest coverage.

### Rounded zero-area output rows

Area is printed to 12 decimal places, so a tiny positive forest cohort can be
reported with Area=0 while its per-forest-area AGC remains positive. Collection
accepts these rows and reports their count as `zero_area_rows` in validation.json.
They retain site/year coverage and contribute zero to gridcell biomass. Analysis
excludes them from occupied-age counts, age-band statistics, site curves and
heatmaps, and ignores zero-area-only differences in paired age coverage. A cell
with no positive reported forest area has zero gridcell forest carbon and undefined
forest-density carbon. Negative area, invalid carbon, duplicate rows and impossible
post-cut ages remain errors; raw outputs are not modified.

For runs previously rejected for zero reported area, update the tool and rerun
`collect` with the original execution manifest using the updated repository's
`regrowth.py`. There is no need to prepare or submit new simulations. Keep the
original work directories; collection merges their rank outputs again. Previous
partial archives are retained. Then rerun analysis and plotting.
