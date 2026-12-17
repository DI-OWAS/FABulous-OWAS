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
# alone, but after a detailed routing repair_antennas rewrites the wires of the routed nets from the
# router's own result: a FIXED net fails there (ANT-0016 "Cannot create wire"), a ROUTED one loses
# its wire and the next round reroutes it (fbt20_s NPU_ACCUM_S: strip off TopMetal1). So each
# FIXED wire is saved on a temporary net (dbWire::append), the net is ROUTED for the repair call,
# then its wire is restored and it is FIXED again. If the repair connected a diode to the net, the
# restored wire is kept but the net stays ROUTED so the next round can connect the diode.
rename repair_antennas fabulous_drt_repair_antennas
proc repair_antennas {args} {
    source $::env(SCRIPTS_DIR)/openroad/common/set_routing_layers.tcl
    set block [ord::get_db_block]
    set saved {}
    foreach net [$block getNets] {
        if { [$net getWireType] != "FIXED" || [$net getWire] == "NULL" } { continue }
        set tmp [odb::dbNet_create $block "_fabulous_saved_[llength $saved]"]
        [odb::dbWire_create $tmp] append [$net getWire]
        lappend saved [list $net $tmp [llength [$net getITerms]]]
        $net setWireType ROUTED
    }
    set result [uplevel 1 [list fabulous_drt_repair_antennas {*}$args]]
    foreach item $saved {
        lassign $item net tmp n
        if { [$net getWire] != "NULL" } { odb::dbWire_destroy [$net getWire] }
        [odb::dbWire_create $net] append [$tmp getWire]
        odb::dbNet_destroy $tmp
        if { [llength [$net getITerms]] == $n } {
            $net setWireType FIXED
            puts "\[INFO\] antenna repair: wire of FIXED net [$net getName] restored"
        } else {
            puts "\[WARNING\] antenna repair connected [expr {[llength [$net getITerms]] - $n}] pin(s) to\
                the FIXED net [$net getName]: wire restored, net left ROUTED"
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
    # clock nets tagged by FABulous.ClockFirstRouting (strips) or FABulous.ClockViaArray:
    # FIXED, so no round reroutes them
    foreach net [[ord::get_db_block] getNets] {
        set prop [odb::dbBoolProperty_find $net fabulous_clock_strip]
        if { $prop != "NULL" && [$prop getValue] && [$net getWire] != "NULL" && [$net getWireType] != "FIXED" } {
            $net setWireType FIXED
            puts "\[INFO\] detailed routing: clock strip [$net getName] FIXED"
        }
    }
    return [uplevel 1 [list fabulous_detailed_route {*}$args]]
}
source $::env(SCRIPTS_DIR)/openroad/drt.tcl
