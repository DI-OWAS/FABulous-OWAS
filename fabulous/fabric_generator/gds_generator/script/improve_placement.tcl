# Detailed placement optimisation (OpenROAD improve_placement) on a legal placement.
source $::env(SCRIPTS_DIR)/openroad/common/io.tcl
read_current_odb
source $::env(SCRIPTS_DIR)/openroad/common/dpl_cell_pad.tcl

# fixed seed: the same placement gives the same result
set improve_placement_seed 1
log_cmd improve_placement -random_seed $improve_placement_seed
check_placement -verbose

write_views
report_design_area_metrics
