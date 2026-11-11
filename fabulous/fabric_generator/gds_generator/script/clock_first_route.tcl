# Clock-first routing (fishbone clock): route the clock-port nets alone, before the normal
# global and detailed routing of all nets. The strip net (UserCLK = UserCLKo feed-through)
# gets the straight track on the clock pin layer while that layer is still free; the PDN
# bands are fixed obstructions anyway. The following GlobalRouting/DetailedRouting steps
# route the other nets around it and keep this wiring when it is DRC clean (clock-first
# test on the 249.60 FLUT, 2026-11-11: the pre-routed clock survived the full routing).
source $::env(SCRIPTS_DIR)/openroad/common/io.tcl
read_current_odb
# set_layer_adjustments.tcl expects these globals
if { ![info exists ::tech] } { set ::tech [[ord::get_db] getTech] }
if { ![info exists ::block] } { set ::block [ord::get_db_block] }

source $::env(SCRIPTS_DIR)/openroad/common/set_routing_layers.tcl
source $::env(SCRIPTS_DIR)/openroad/common/set_layer_adjustments.tcl
# Clock layer floor for this step only (the strip stays on the pin layer; CTS tree nets of
# the later routing keep RT_CLOCK_MIN_LAYER, raising that broke their pin access: DRT-1231)
set cf_max [expr {[info exists ::env(RT_CLOCK_MAX_LAYER)] ? $::env(RT_CLOCK_MAX_LAYER) : $::env(RT_MAX_LAYER)}]
if { [info exists ::env(FABULOUS_CLOCK_FIRST_MIN_LAYER)] && $::env(FABULOUS_CLOCK_FIRST_MIN_LAYER) != "" } {
    puts "\[INFO\] clock-first routing: clock layers $::env(FABULOUS_CLOCK_FIRST_MIN_LAYER)-$cf_max"
    set_routing_layers -signal $::env(RT_MIN_LAYER)-$::env(RT_MAX_LAYER) -clock $::env(FABULOUS_CLOCK_FIRST_MIN_LAYER)-$cf_max
}

set block [ord::get_db_block]
set names {}
foreach port $::env(FABULOUS_CLOCK_PORTS) {
    set bterm [$block findBTerm $port]
    if { $bterm == "NULL" || [$bterm getNet] == "NULL" } {
        puts "\[WARNING\] clock-first routing: clock port $port not found"
        continue
    }
    set name [[$bterm getNet] getName]
    if { [lsearch -exact $names $name] < 0 } { lappend names $name }
}
if { [llength $names] == 0 } {
    puts "\[ERROR\] clock-first routing: no clock net found for ports $::env(FABULOUS_CLOCK_PORTS)"
    exit 1
}
puts "\[INFO\] clock-first routing of: $names"

set iters [expr {[info exists ::env(GRT_OVERFLOW_ITERS)] ? $::env(GRT_OVERFLOW_ITERS) : 50}]
set_nets_to_route $names
global_route -congestion_iterations $iters -allow_congestion -verbose
# only clock nets are routed here: DRT up to the clock max layer (signals may stop lower; DRT
# takes its range from set_routing_layers, -top_routing_layer is rejected: DRT-0510)
set cf_min [expr {[info exists ::env(FABULOUS_CLOCK_FIRST_MIN_LAYER)] && $::env(FABULOUS_CLOCK_FIRST_MIN_LAYER) != "" ? $::env(FABULOUS_CLOCK_FIRST_MIN_LAYER) : [expr {[info exists ::env(RT_CLOCK_MIN_LAYER)] ? $::env(RT_CLOCK_MIN_LAYER) : $::env(RT_MIN_LAYER)}]}]
set_routing_layers -signal $::env(RT_MIN_LAYER)-$cf_max -clock $cf_min-$cf_max
detailed_route -droute_end_iter $::env(DRT_OPT_ITERS) -or_seed 42 -verbose 1 \
    -output_drc $::env(STEP_DIR)/clock_first.drc

# per-layer wire length of the pre-routed clock nets (straight strip = only the pin layer
# plus short drops to the leaf buffers)
proc clock_first_report {block names} {
foreach name $names {
    set net [$block findNet $name]
    set wire [$net getWire]
    if { $wire == "NULL" } {
        puts "\[WARNING\] clock-first routing: $name has no wire"
        continue
    }
    set len [dict create]
    set dec [odb::dbWireDecoder]
    $dec begin $wire
    set prev ""
    while { 1 } {
        set op [$dec next]
        if { $op == $odb::dbWireDecoder_END_DECODE } { break }
        if { $op in [list $odb::dbWireDecoder_POINT $odb::dbWireDecoder_POINT_EXT] } {
            set pt [$dec getPoint]
            set layer [[$dec getLayer] getName]
            if { $prev != "" && [lindex $prev 2] == $layer } {
                set d [expr {abs([lindex $pt 0] - [lindex $prev 0]) + abs([lindex $pt 1] - [lindex $prev 1])}]
                dict incr len $layer $d
            }
            set prev [list {*}$pt $layer]
        } elseif { $op in [list $odb::dbWireDecoder_PATH $odb::dbWireDecoder_JUNCTION $odb::dbWireDecoder_SHORT $odb::dbWireDecoder_VWIRE] } {
            set prev ""
        }
    }
    set dbu [$block getDbUnitsPerMicron]
    set parts {}
    dict for {l d} $len { lappend parts "$l [format %.1f [expr {double($d) / $dbu}]]" }
    puts "\[INFO\] clock-first routing: $name wire (um): [join $parts {, }]"
}
}
if { [catch {clock_first_report $block $names} err] } {
    puts "\[WARNING\] clock-first routing: wire report failed: $err"
}

write_views
