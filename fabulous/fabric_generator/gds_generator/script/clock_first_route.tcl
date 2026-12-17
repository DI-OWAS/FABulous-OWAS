# Clock-first routing (fishbone clock): the clock-port nets alone, before the normal global and
# detailed routing of all nets. A strip net (UserCLK = UserCLKo feed-through, both edge pins on one
# layer and track) is drawn as one straight wire on that layer; only its drops to the sinks (leaf
# buffers, clock diode) are routed (clock_strip.tcl). Other clock-port nets are routed as a whole.
# The following GlobalRouting/DetailedRouting steps route the other nets around them (global
# routing skips nets that have a wire; the detailed routing keeps the strips FIXED).
source $::env(SCRIPTS_DIR)/openroad/common/io.tcl
source [file join [file dirname [info script]] clock_strip.tcl]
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
# Strip fence (clock_strip.tcl): the layers between RT_MIN_LAYER and the clock max layer are
# blocked outside the clock pin columns for this routing only
set fence_layers {}
set margin 0
if { [info exists ::env(FABULOUS_CLOCK_STRIP_FENCE)] && $::env(FABULOUS_CLOCK_STRIP_FENCE) != ""
     && $::env(FABULOUS_CLOCK_STRIP_FENCE) > 0 } {
    set lo [[$::tech findLayer $::env(RT_MIN_LAYER)] getRoutingLevel]
    set hi [[$::tech findLayer $cf_max] getRoutingLevel]
    foreach layer [$::tech getLayers] {
        if { [$layer getType] == "ROUTING" && [$layer getRoutingLevel] >= $lo && [$layer getRoutingLevel] < $hi } {
            lappend fence_layers $layer
        }
    }
    set margin [expr {int($::env(FABULOUS_CLOCK_STRIP_FENCE) * [$block getDbUnitsPerMicron])}]
}
set cf_min [expr {[info exists ::env(FABULOUS_CLOCK_FIRST_MIN_LAYER)] && $::env(FABULOUS_CLOCK_FIRST_MIN_LAYER) != "" ? $::env(FABULOUS_CLOCK_FIRST_MIN_LAYER) : [expr {[info exists ::env(RT_CLOCK_MIN_LAYER)] ? $::env(RT_CLOCK_MIN_LAYER) : $::env(RT_MIN_LAYER)}]}]
set iters [expr {[info exists ::env(GRT_OVERFLOW_ITERS)] ? $::env(GRT_OVERFLOW_ITERS) : 50}]
# The drop nets are created here, outside the STA clock network: global routing gives them the
# signal range, not the clock range. Without a floor a drop may run long on Metal2 and, FIXED
# in the main routing, block the pin access of the cells under it.
set drop_min [expr {[info exists ::env(FABULOUS_CLOCK_FIRST_DROP_MIN_LAYER)] ? $::env(FABULOUS_CLOCK_FIRST_DROP_MIN_LAYER) : ""}]

# Route NETS (names) alone: global routing, then detailed routing up to the clock max layer
# (signals may stop lower; DRT takes its range from set_routing_layers, -top_routing_layer is
# rejected: DRT-0510). SIG_MIN: lowest layer of both routings, else signals keep RT_MIN_LAYER.
# The routing layer ranges of this step are restored afterwards.
proc clock_first_route {nets tag {sig_min ""}} {
    global cf_min cf_max iters
    set_nets_to_route $nets
    if { $sig_min != "" } {
        puts "\[INFO\] clock-first routing: $tag on layers $sig_min-$cf_max"
        set_routing_layers -signal $sig_min-$cf_max -clock $cf_min-$cf_max
    } else {
        set sig_min $::env(RT_MIN_LAYER)
    }
    global_route -congestion_iterations $iters -allow_congestion -verbose
    set_routing_layers -signal $sig_min-$cf_max -clock $cf_min-$cf_max
    detailed_route -droute_end_iter $::env(DRT_OPT_ITERS) -or_seed 42 -verbose 1 \
        -output_drc $::env(STEP_DIR)/clock_first_$tag.drc
    source $::env(SCRIPTS_DIR)/openroad/common/set_routing_layers.tcl
}

set strips {}
set others {}
foreach name $names {
    if { [clock_strip_ends [$block findNet $name]] != "" } { lappend strips $name } else { lappend others $name }
}
if { [llength $others] } {
    puts "\[INFO\] clock-first routing (routed, no strip): $others"
    set fence [expr {[llength $fence_layers] ? [clock_strip_fence $block $others $fence_layers $margin] : {}}]
    clock_first_route $others nets
    foreach obs $fence { odb::dbObstruction_destroy $obs }
}
if { [llength $strips] } {
    puts "\[INFO\] clock-first routing (drawn strip, routed drops): $strips"
    set fence {}
    # drop box: as wide as the strip (room for one TopVia on a few Metal4 tracks); wider boxes
    # widen the fence columns and the drops take side steps on Metal3
    set half [expr {[[lindex [clock_strip_ends [$block findNet [lindex $strips 0]]] 0 0] getWidth] / 2}]
    set drops [clock_strip_split_drops $block [lmap n $strips {$block findNet $n}] $half fence $fence_layers $margin]
    puts "\[INFO\] clock-first routing: [llength $drops] drop net(s)"
    if { [llength $drops] } {
        clock_first_route [lmap d $drops {[lindex $d 3] getName}] drops $drop_min
        # the strip nets are FIXED in the main detailed routing: a violation left here stays,
        # unless the strip drawn below covers it (inside the strip rectangle on the strip layer)
        set drc $::env(STEP_DIR)/clock_first_drops.drc
        if { [file exists $drc] } {
            set rects {}
            foreach name $strips {
                set x1 ""
                foreach d $drops {
                    if { [[lindex $d 0] getName] == $name } { set x1 [expr {$x1 == "" ? [lindex $d 4] : max($x1, [lindex $d 4])}] }
                }
                set r [clock_strip_rect [$block findNet $name] $x1]
                if { $r != "" } { lappend rects $r }
            }
            lassign [clock_strip_drc_uncovered $drc $block $rects] n cov
            if { $cov } {
                puts "\[INFO\] clock-first routing: $cov drop DRC violation(s) inside the strip rectangle, covered by the drawn strip"
            }
            if { $n } {
                puts "\[ERROR\] clock-first routing: $n DRC violation(s) left in the drops ($drc)"
                exit 1
            }
        }
    }
    foreach obs $fence { odb::dbObstruction_destroy $obs }
    set open [clock_strip_merge_drops $drops]
    foreach name $strips {
        # a strip without an east pin ends at its last drop box
        set x1 ""
        foreach d $drops {
            if { [[lindex $d 0] getName] == $name } { set x1 [expr {$x1 == "" ? [lindex $d 4] : max($x1, [lindex $d 4])}] }
        }
        clock_strip_draw $block [$block findNet $name] $x1
        # kept through the main global and detailed routing, removed by FABulous.ClockStripCheck
        if { $::env(FABULOUS_CLOCK_STRIP_KEEPOUT) > 0 } {
            clock_strip_keepout_add $block [$block findNet $name] $::env(FABULOUS_CLOCK_STRIP_KEEPOUT)
        }
    }
    if { $open } {
        puts "\[ERROR\] clock-first routing: $open drop(s) not routed"
        exit 1
    }
}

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
foreach name $strips {
    set r [clock_strip_check $block [$block findNet $name]]
    if { $r == -2.0 || $r > 0 } {
        puts "\[ERROR\] clock-first routing: strip $name is not one straight wire"
        exit 1
    }
}

# The antenna rounds of the detailed routing reroute every net, the pre-routed strip included
# (fbt20_s NPU_ACCUM_S: strip at 17.60 split at x 695-715 and 1045-1062 in the first round,
# 143 ohm instead of ~16). Tag the strip nets; the detailed routing step (drt_routing_layers.tcl)
# makes them FIXED right before routing and keeps their wire through the antenna repairs. Not
# FIXED here: the antenna repair after global routing cannot handle FIXED nets (ANT-0016).
if { ![info exists ::env(FABULOUS_CLOCK_STRIP_FIXED)] || $::env(FABULOUS_CLOCK_STRIP_FIXED) } {
    foreach name $names {
        set net [$block findNet $name]
        if { [clock_strip_ends $net] == "" || [$net getWire] == "NULL" } { continue }
        odb::dbBoolProperty_create $net fabulous_clock_strip 1
        puts "\[INFO\] clock-first routing: $name tagged as clock strip (FIXED during detailed routing)"
    }
}

write_views
