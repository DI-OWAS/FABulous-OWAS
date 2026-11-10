# Detailed placement optimisation (OpenROAD improve_placement) on a legal placement.
source $::env(SCRIPTS_DIR)/openroad/common/io.tcl
read_current_odb
source $::env(SCRIPTS_DIR)/openroad/common/dpl_cell_pad.tcl

set args [list -random_seed $::env(FABULOUS_DPO_SEED)]
if { $::env(FABULOUS_DPO_MAX_DISPLACEMENT) > 0 } {
    set block [ord::get_db_block]
    set site_w [[[lindex [$block getRows] 0] getSite] getWidth]
    set d [expr {$::env(FABULOUS_DPO_MAX_DISPLACEMENT) * $site_w / double([$block getDbUnitsPerMicron])}]
    lappend args -max_displacement $d
}
log_cmd improve_placement {*}$args
check_placement -verbose

write_views
report_design_area_metrics
