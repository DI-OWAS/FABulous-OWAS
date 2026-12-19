# Slew and fanout repair of selected nets after global placement (FABulous.TargetedRepair) or after
# global routing (FABulous.TargetedRepairPostGRT, FABULOUS_TARGETED_REPAIR_AFTER_GRT set).
# Same sequence as LibreLane's repair_design.tcl, with the targeted repair below in place
# of repair_design, which cannot be limited to selected nets.
source $::env(SCRIPTS_DIR)/openroad/common/io.tcl
source $::env(SCRIPTS_DIR)/openroad/common/resizer.tcl

read_current_odb

unset_propagated_clock [all_clocks]

set_dont_touch_objects

source $::env(SCRIPTS_DIR)/openroad/common/set_rc.tcl
set after_grt [info exists ::env(FABULOUS_TARGETED_REPAIR_AFTER_GRT)]
# FABulous.TargetedRepairPrePlace: unplaced cells, no wire estimate, so only fanout (and pin-load) limits act
set before_placement [info exists ::env(FABULOUS_TARGETED_REPAIR_BEFORE_PLACEMENT)]
# FABulous.TargetedRepairFanout: placed, repair_design on the nets over the fanout limit only
set fanout_only [info exists ::env(FABULOUS_TARGETED_REPAIR_FANOUT_ONLY)]
if { $after_grt } {
    # FABulous.TargetedRepairPostGRT: rerun global routing so the estimate sees the current routes
    source $::env(SCRIPTS_DIR)/openroad/common/grt.tcl
    estimate_parasitics -global_routing
} elseif { !$before_placement } {
    estimate_parasitics -placement
}

if { $::env(DESIGN_REPAIR_REMOVE_BUFFERS) } {
    remove_buffers
}
if { $::env(DESIGN_REPAIR_BUFFER_INPUT_PORTS) } {
    buffer_ports -inputs -buffer_cell [lindex [split $::env(SYNTH_BUFFER_CELL) "/"] 0]
}
if { $::env(DESIGN_REPAIR_BUFFER_OUTPUT_PORTS) } {
    buffer_ports -outputs -buffer_cell [lindex [split $::env(SYNTH_BUFFER_CELL) "/"] 0]
}

set max_fanout $::env(FABULOUS_TARGETED_REPAIR_MAX_FANOUT)
if { [info exists ::env(FABULOUS_TARGETED_REPAIR_SLEW_LIMIT)] } {
    set slew_limit $::env(FABULOUS_TARGETED_REPAIR_SLEW_LIMIT)
} else {
    set slew_limit [expr {$::env(MAX_TRANSITION_CONSTRAINT) * (1.0 - $::env(DESIGN_REPAIR_MAX_SLEW_PCT) / 100.0)}]
}
set use_repair_design [expr {[info exists ::env(FABULOUS_TARGETED_REPAIR_USE_REPAIR_DESIGN)] \
    && $::env(FABULOUS_TARGETED_REPAIR_USE_REPAIR_DESIGN)}]
# unplaced cells have no location for the table repair's buffer: always repair_design before placement
if { $before_placement || $fanout_only } { set use_repair_design 1 }
# nets matching this are buffered even when their driver has an upsize entry; unset matches nothing
set buffer_nets_rx {^$}
if { [info exists ::env(FABULOUS_TARGETED_REPAIR_BUFFER_NETS_RX)] } {
    set buffer_nets_rx $::env(FABULOUS_TARGETED_REPAIR_BUFFER_NETS_RX)
}
set dont_touch_rx $::env(RSZ_DONT_TOUCH_RX)
set skip_cells $::env(FABULOUS_TARGETED_REPAIR_SKIP_CELLS)
set upsize [dict create {*}$::env(FABULOUS_TARGETED_REPAIR_UPSIZE)]
lassign [split $::env(FABULOUS_TARGETED_REPAIR_BUFFER) "/"] buffer_cell buffer_in buffer_out

set db [ord::get_db]
set block [ord::get_db_block]
set buffer_master [$db findMaster $buffer_cell]
if { $buffer_master == "NULL" } {
    error "targeted repair: buffer cell $buffer_cell not found"
}
dict for {from to} $upsize {
    if { [$db findMaster $to] == "NULL" } {
        error "targeted repair: upsize target $to (for $from) not found"
    }
}

proc driver_slew { pin } {
    return [expr {max([get_property $pin slew_max_rise], [get_property $pin slew_max_fall])}]
}

proc skipped_cell { ref patterns } {
    foreach pattern $patterns {
        if { [string match $pattern $ref] } { return 1 }
    }
    return 0
}

set area_before [rsz::design_area]
set cells_before [llength [get_cells *]]

# The upsize/buffer repair needs a driving cell pin; repair_design also handles input-port nets.
set selected {}
set excluded {}
foreach net [get_nets *] {
    set driver [get_pins -quiet -of_objects $net -filter "direction == output"]
    if { [regexp $dont_touch_rx [get_full_name $net]] } {
        lappend excluded $net
        continue
    }
    if { $driver eq "" } {
        # an input-port net is left to repair_design (which buffers at the port), power nets to nobody;
        # odb terms, as OpenSTA's port direction query crashes on the power ports
        set input_port 0
        set odb_net [sta::sta_to_db_net $net]
        if { [$odb_net getSigType] ni {POWER GROUND} } {
            foreach bterm [$odb_net getBTerms] {
                if { [$bterm getIoType] eq "INPUT" } { set input_port 1 }
            }
        }
        if { !$input_port } { lappend excluded $net }
        continue
    }
    set driver [lindex $driver 0]
    set inst [get_cells -of_objects $driver]
    if { [regexp $dont_touch_rx [get_full_name $inst]] \
        || [skipped_cell [get_property $inst ref_name] $skip_cells] } {
        lappend excluded $net
        continue
    }
    set fanout [llength [get_pins -quiet -of_objects $net -filter "direction == input"]]
    foreach port [get_ports -quiet -of_objects $net] {
        if { [get_property $port direction] eq "output" } { incr fanout }
    }
    set slew [driver_slew $driver]
    # After global routing only the routed slew counts: the fanout rule already ran after placement.
    set over_fanout [expr {!$after_grt && $fanout > $max_fanout}]
    # before placement only the fanout limit is meaningful: repair_design may not touch nets within it
    if { ($before_placement || $fanout_only) && !$over_fanout } {
        lappend excluded $net
        continue
    }
    if { $slew > $slew_limit || $over_fanout } {
        lappend selected [list $net $driver $inst $fanout $slew]
    }
}
puts "targeted repair: slew limit [format %.3f $slew_limit] ns, fanout limit $max_fanout, [llength $selected] nets selected"

set resized 0
set buffered 0
set buffer_index 1
if { $use_repair_design } {
    # OpenROAD repairs slew, cap and fanout (load splitting) of every net the filters above let through;
    # its slew target is the selection limit, as the estimate falls short of the routed slew
    foreach net $excluded { set_dont_touch $net }
    set slew_margin [expr {100.0 * (1.0 - $slew_limit / $::env(MAX_TRANSITION_CONSTRAINT))}]
    # unplaced loads all sit at the origin: without -pre_placement repair_design leaves their fanout alone
    set placement_flag [expr {$before_placement ? "-pre_placement" : ""}]
    repair_design -verbose {*}$placement_flag -slew_margin $slew_margin -cap_margin $::env(DESIGN_REPAIR_MAX_CAP_PCT)
    foreach net $excluded { unset_dont_touch $net }
    set selected {}
}
foreach entry $selected {
    lassign $entry net driver inst fanout slew
    set ref [get_property $inst ref_name]
    set name [get_full_name $inst]
    if { [dict exists $upsize $ref] && ![regexp $buffer_nets_rx [get_full_name $net]] } {
        replace_cell $inst [dict get $upsize $ref]
        puts "targeted repair: resize $name $ref -> [dict get $upsize $ref] (fanout $fanout, slew [format %.3f $slew])"
        incr resized
    } else {
        # No stronger size of this cell: one buffer right after the driver, legalised below.
        set odb_inst [$block findInst $name]
        set odb_net [$block findNet [get_full_name $net]]
        set iterm [$odb_inst findITerm [get_property $driver lib_pin_name]]
        incr buffered
        # names stay unique across the placed and the post-GRT pass
        while { [$block findNet "targeted_repair_net_$buffer_index"] != "NULL" \
            || [$block findInst "targeted_repair_buf_$buffer_index"] != "NULL" } {
            incr buffer_index
        }
        set new_net [odb::dbNet_create $block "targeted_repair_net_$buffer_index"]
        set buffer [odb::dbInst_create $block $buffer_master "targeted_repair_buf_$buffer_index"]
        $iterm disconnect
        $iterm connect $new_net
        [$buffer findITerm $buffer_in] connect $new_net
        [$buffer findITerm $buffer_out] connect $odb_net
        set location [$odb_inst getLocation]
        $buffer setLocation [lindex $location 0] [lindex $location 1]
        $buffer setPlacementStatus PLACED
        puts "targeted repair: buffer $name ($ref, fanout $fanout, slew [format %.3f $slew]) -> targeted_repair_buf_$buffer_index"
    }
}
global_connect
puts "targeted repair: resized $resized, buffered $buffered"
puts [format "targeted repair: cells %d -> %d, area %.1f -> %.1f um2" \
    $cells_before [llength [get_cells *]] \
    [expr {$area_before * 1e12}] [expr {[rsz::design_area] * 1e12}]]

if { $::env(DESIGN_REPAIR_TIE_FANOUT) } {
    repair_tie_fanout -verbose -separation $::env(DESIGN_REPAIR_TIE_SEPARATION) $::env(SYNTH_TIELO_CELL)
    repair_tie_fanout -verbose -separation $::env(DESIGN_REPAIR_TIE_SEPARATION) $::env(SYNTH_TIEHI_CELL)
}

report_floating_nets -verbose

# before placement the global placer places the new buffers
if { !$before_placement } {
    source $::env(SCRIPTS_DIR)/openroad/common/dpl.tcl
}

unset_dont_touch_objects

source $::env(SCRIPTS_DIR)/openroad/common/set_rc.tcl
if { $after_grt } {
    # routes for the new and moved cells, as LibreLane's repair_design_postgrt.tcl
    source $::env(SCRIPTS_DIR)/openroad/common/grt.tcl
} elseif { !$before_placement } {
    estimate_parasitics -placement
}

write_views
