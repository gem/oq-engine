Read the .org files in this directory (one per mosaic model) and
extract the total runtime, total memory and precision information for
each version of the engine. Sort the models by total runtime and
prepare .png images, each one containing 2 models with 3 plots
each (resolution 1800x900): total runtime by version, total memory per core by
version, ps_grid_spacing errors by version.  For the ps_grid_spacing
errors use two bars, one for mean_err and one for p99_err for the
lowest PoE (highest return period). The unit of measure for the intensity is g.
Put the legend on the bottom.
At the end print the filenames of the generated images.
