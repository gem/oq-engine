## Overview

Classical PSHA using `GridAdjustedGMPE` with the per-column
`realization_index` kwarg. Companion to case_11 (epsilon/per-cell-SE
pattern): where case_11 shifts the mean by `epsilon * mean_se` on a
three-point Gauss-Hermite logic tree, this case propagates epistemic
uncertainty via N equal-weight branches that each read a different
column of a multi-realization HDF5.

The underlying GMM is `AkkarEtAlRjb2014`. A single hypo-based term
(`dL2L`) is adjusted for PGA and SA(0.5); no sigma adjustment and no
epsilon shift (all branches use `epsilons = {}`).

## HDF5 layout: `realizations.hdf5`

Per term × IMT group:

- `cell_id`, `cell_lat`, `cell_lon`: shared across central and realizations.
- `dL2L`: shape `(n_cells,)` 1D central posterior mean (used when
  `realization_index` is not set).
- `dL2L_realizations`: shape `(n_cells, N)` — the N joint posterior
  draws. Column `r` is one coherent realization.
- Group attr `dL2L_sig` would hold the aleatory scalar (none here since
  `sig_adjustment = "none"`).

In this case `N = 3` and the realization columns are the central mean
±0.05 (PGA) / ±0.04 (SA(0.5)) at each cell. Each column is one row of
the gmmLT with `realization_index` 0, 1, or 2.

## Logic tree: `gmcLT.xml`

Three equal-weight branches, all pointing at the same
`realizations.hdf5`, each specifying a distinct `realization_index`:

```
[GridAdjustedGMPE]
gmpe_name = "AkkarEtAlRjb2014"
grid_hdf5_file = "realizations.hdf5"
realization_index = 0  # (or 1, or 2)
```

The engine's `_GRID_CACHE` is keyed by
`(path, mtime, ctime, size, realization_index)`, so the HDF5 is read
once per realization column across all branches sharing it (same pattern
as `SungEtAl2022NonErgodic`).

## What this case exercises end-to-end

1. `GridAdjustedGMPE(realization_index=r)` parses correctly from the
   gmmLT XML as both an integer and the empty-string default.
2. Three branches sharing one `grid_hdf5_file` load independently and
   are cached per-column.
3. Mean hazard over three equal-weight branches matches the arithmetic
   mean of the branch-wise mean shifts applied to the backbone.

## Additional Information

See `openquake/hazardlib/gsim/mgmpe/grid_adjusted_gmpe.py` for the
`realization_index` kwarg and the `{term}_realizations` dataset schema.
See case_11 for the alternative epsilon-shift propagation. The
realization-index pattern is the one used by `SungEtAl2022NonErgodic`
(see `openquake/hazardlib/gsim/sung_2022.py`).

The correction values provided in this test are arbitrary.
