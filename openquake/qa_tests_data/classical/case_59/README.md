## Overview

Classical PSHA using `GridAdjustedGMPE` with `AkkarEtAlRjb2014` as the
underlying GMM. Three equal-weight branches share one HDF5
(`realizations.hdf5`), each selecting a distinct column of the term's
`dL2L_realizations` dataset via the `realization_index` kwarg
(0, 1, 2). Same file layout as `SungEtAl2022NonErgodic`: one `(n_cells, N)`
stack per term/IMT, column-sliced at compute time.

Companion to case_11, which exercises the alternative epsilon /
per-cell-SE propagation on the same GMPE.

Correction values are arbitrary.
