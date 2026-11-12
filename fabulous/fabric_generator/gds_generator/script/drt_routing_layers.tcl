# LibreLane's drt.tcl with the routing layer ranges applied to the post-DRT antenna repair.
#
# drt.tcl runs repair_antennas (diode insertion plus incremental global routing of the
# touched nets) in a session that never calls set_routing_layers, so the re-routed nets
# ignore RT_MIN/MAX_LAYER and RT_CLOCK_MIN/MAX_LAYER (a clock spine on TopMetal1 came back
# on Metal3). Set the ranges right before every repair, then run the unchanged drt.tcl.
#
# FABULOUS_DRT_TOP_LAYER: detailed routing up to that layer, for tiles whose signals stop at
# RT_MAX_LAYER (global routing) while the clock strip uses a higher layer.
#
# FIXED nets (the fishbone clock strip, FABulous.ClockFirstRouting): detailed routing leaves them
# alone, but repair_antennas cannot rebuild their wiring (ANT-0016 "Cannot create wire"). They are
# ROUTED only during the repair call and FIXED again after it, unless the repair attached a diode
# to the net (that new pin needs routing; the net then stays ROUTED, with a warning).
rename repair_antennas fabulous_drt_repair_antennas
proc repair_antennas {args} {
    source $::env(SCRIPTS_DIR)/openroad/common/set_routing_layers.tcl
    set fixed {}
    foreach net [[ord::get_db_block] getNets] {
        if { [$net getWireType] == "FIXED" } {
            lappend fixed [list $net [llength [$net getITerms]]]
            $net setWireType ROUTED
        }
    }
    set result [uplevel 1 [list fabulous_drt_repair_antennas {*}$args]]
    foreach item $fixed {
        lassign $item net n
        if { [llength [$net getITerms]] == $n && [$net getWire] != "NULL" } {
            $net setWireType FIXED
        } else {
            puts "\[WARNING\] antenna repair changed the FIXED net [$net getName]; it stays ROUTED"
        }
    }
    return $result
}
# Installed unconditionally and decided per call: the step variables only exist after drt.tcl
# sources io.tcl (which sources _TCL_ENV_IN), so a check here at load time sees none of them.
# detailed_route -top_routing_layer is rejected (DRT-0510): DRT takes the layer range from
# set_routing_layers (guides outside it: DRT-0155). Raise only the signal maximum, right before
# routing; the global routing guides (signals up to RT_MAX_LAYER) are already fixed.
rename detailed_route fabulous_detailed_route
proc detailed_route {args} {
    if { [info exists ::env(FABULOUS_DRT_TOP_LAYER)] && $::env(FABULOUS_DRT_TOP_LAYER) != "" } {
        set clk_min [expr {[info exists ::env(RT_CLOCK_MIN_LAYER)] ? $::env(RT_CLOCK_MIN_LAYER) : $::env(RT_MIN_LAYER)}]
        set clk_max [expr {[info exists ::env(RT_CLOCK_MAX_LAYER)] ? $::env(RT_CLOCK_MAX_LAYER) : $::env(RT_MAX_LAYER)}]
        puts "\[INFO\] detailed routing up to $::env(FABULOUS_DRT_TOP_LAYER) (FABULOUS_DRT_TOP_LAYER)"
        set_routing_layers -signal $::env(RT_MIN_LAYER)-$::env(FABULOUS_DRT_TOP_LAYER) -clock $clk_min-$clk_max
    }
    return [uplevel 1 [list fabulous_detailed_route {*}$args]]
}
source $::env(SCRIPTS_DIR)/openroad/drt.tcl
