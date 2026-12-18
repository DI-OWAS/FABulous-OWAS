# Detailed placement optimisation (OpenROAD improve_placement) on a legal placement.
source $::env(SCRIPTS_DIR)/openroad/common/io.tcl
read_current_odb
source $::env(SCRIPTS_DIR)/openroad/common/dpl_cell_pad.tcl

log_cmd improve_placement -random_seed $::env(FABULOUS_DPO_SEED)
check_placement -verbose

write_views
report_design_area_metrics
