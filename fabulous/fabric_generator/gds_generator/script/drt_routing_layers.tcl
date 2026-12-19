# LibreLane's drt.tcl, unchanged, with repair_antennas and detailed_route wrapped.
#
# repair_antennas: drt.tcl never calls set_routing_layers, so the nets it re-routes ignore
# RT_MIN/MAX_LAYER and RT_CLOCK_MIN/MAX_LAYER; set the ranges before every repair. The repair
# rewrites the wires of the routed nets from the router's result: a FIXED net (the clock strip of
# FABulous.ClockFirstRouting) fails there (ANT-0016), a ROUTED one loses its wire. So each FIXED
# wire is saved on a temporary net, the net is ROUTED for the call, then the wire is restored and
# the net FIXED again; if the repair connected a diode to it, it stays ROUTED and loses its strip
# tag, so the next detailed_route routes the new pin.
#
# detailed_route: the tagged clock nets are made FIXED.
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
            set prop [odb::dbBoolProperty_find $net fabulous_clock_strip]
            if { $prop != "NULL" } { $prop setValue 0 }
            puts "\[WARNING\] antenna repair connected [expr {[llength [$net getITerms]] - $n}] pin(s) to\
                the FIXED net [$net getName]: wire restored, net left ROUTED"
        }
    }
    return $result
}
rename detailed_route fabulous_detailed_route
proc detailed_route {args} {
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
