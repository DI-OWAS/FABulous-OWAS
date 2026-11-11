# LibreLane's drt.tcl with the routing layer ranges applied to the post-DRT antenna repair.
#
# drt.tcl runs repair_antennas (diode insertion plus incremental global routing of the
# touched nets) in a session that never calls set_routing_layers, so the re-routed nets
# ignore RT_MIN/MAX_LAYER and RT_CLOCK_MIN/MAX_LAYER (a clock spine on TopMetal1 came back
# on Metal3). Set the ranges right before every repair, then run the unchanged drt.tcl.
#
# FABULOUS_DRT_TOP_LAYER: detailed routing gets -top_routing_layer, for tiles whose signals
# stop at RT_MAX_LAYER (global routing) while the clock strip uses a higher layer.
rename repair_antennas fabulous_drt_repair_antennas
proc repair_antennas {args} {
    source $::env(SCRIPTS_DIR)/openroad/common/set_routing_layers.tcl
    return [uplevel 1 [list fabulous_drt_repair_antennas {*}$args]]
}
if { [info exists ::env(FABULOUS_DRT_TOP_LAYER)] && $::env(FABULOUS_DRT_TOP_LAYER) != "" } {
    rename detailed_route fabulous_detailed_route
    proc detailed_route {args} {
        puts "\[INFO\] detailed routing up to $::env(FABULOUS_DRT_TOP_LAYER) (FABULOUS_DRT_TOP_LAYER)"
        return [uplevel 1 [list fabulous_detailed_route {*}$args -top_routing_layer $::env(FABULOUS_DRT_TOP_LAYER)]]
    }
}
source $::env(SCRIPTS_DIR)/openroad/drt.tcl
