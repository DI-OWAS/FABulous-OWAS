# LibreLane's drt.tcl, unchanged, with repair_antennas and detailed_route wrapped.
#
# repair_antennas: drt.tcl never calls set_routing_layers, so the nets it re-routes ignore
# RT_MIN/MAX_LAYER and RT_CLOCK_MIN/MAX_LAYER; set the ranges before every repair. The repair
# rewrites the wires of the routed nets from the router's result: a FIXED net (the clock strip of
# FABulous.ClockFirstRouting) fails there (ANT-0016), a ROUTED one loses its wire. So each FIXED
# wire is saved on a temporary net, the net is ROUTED for the call, then the wire is restored and
# the net FIXED again; if the repair connected a diode to it, it stays ROUTED for the next round.
#
# detailed_route: FABULOUS_DRT_TOP_LAYER raises the signal maximum (tiles whose clock strip is
# above RT_MAX_LAYER), and tagged clock strips are made FIXED.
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
# sources io.tcl, so a check at load time sees none of them. -top_routing_layer is rejected
# (DRT-0510): DRT takes its range from set_routing_layers (guides outside it: DRT-0155).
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
