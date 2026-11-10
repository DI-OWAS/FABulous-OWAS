# LibreLane's drt.tcl with the routing layer ranges applied to the post-DRT antenna repair.
#
# drt.tcl runs repair_antennas (diode insertion plus incremental global routing of the
# touched nets) in a session that never calls set_routing_layers, so the re-routed nets
# ignore RT_MIN/MAX_LAYER and RT_CLOCK_MIN/MAX_LAYER (a clock spine on TopMetal1 came back
# on Metal3). Set the ranges right before every repair, then run the unchanged drt.tcl.
rename repair_antennas fabulous_drt_repair_antennas
proc repair_antennas {args} {
    source $::env(SCRIPTS_DIR)/openroad/common/set_routing_layers.tcl
    return [uplevel 1 [list fabulous_drt_repair_antennas {*}$args]]
}
source $::env(SCRIPTS_DIR)/openroad/drt.tcl
