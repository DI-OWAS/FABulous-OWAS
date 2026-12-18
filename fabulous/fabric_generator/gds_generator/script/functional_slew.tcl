# STA_EXTRA_CORNER_TCL_FILE of OpenROAD.STAPostPNR in FABulous tiles: max-slew violations of the functional nets.
# Configuration nets are static in operation and not counted: frame data/strobe nets (FABulous names) and every
# net with a pin on a latch (in a FABulous tile all latches are configuration latches).
# Writes design__functional_max_slew_violation__count__corner:<corner> for FABulous.FunctionalMaxSlewViolations.
set functional_slew_frame_rx {Frame(Data|Strobe)}

proc functional_slew_is_latch { cell } {
    global functional_slew_latch_cells
    set ref [get_property $cell ref_name]
    if { ![info exists functional_slew_latch_cells($ref)] } {
        set is_latch 0
        set lib_cell [get_lib_cells -quiet */$ref]
        if { $lib_cell ne "" } {
            foreach arc_set [[lindex $lib_cell 0] timing_arc_sets] {
                if { [$arc_set role] eq "Latch En to Q" } { set is_latch 1 }
            }
        }
        set functional_slew_latch_cells($ref) $is_latch
    }
    return $functional_slew_latch_cells($ref)
}

proc functional_slew_is_config_net { net } {
    global functional_slew_frame_rx
    if { [regexp $functional_slew_frame_rx [get_full_name $net]] } { return 1 }
    foreach pin [get_pins -quiet -of_objects $net] {
        # top-level port pins have no cell
        if { [$pin is_top_level_port] } { continue }
        if { [functional_slew_is_latch [get_cells -of_objects $pin]] } { return 1 }
    }
    return 0
}

set functional_slew_count 0
foreach pin [sta::check_slew_limits NULL 1 [sta::cmd_corner] max] {
    if { [$pin is_top_level_port] } {
        # get_nets gives NULL for a top-level port pin, its net hangs on the port's term
        set net [[$pin term] net]
    } else {
        set net [get_nets -of_objects $pin]
    }
    if { [functional_slew_is_config_net $net] } { continue }
    incr functional_slew_count
    puts "functional max slew violation: [get_full_name $pin] ([get_full_name $net])"
}
puts "functional max slew violation count $functional_slew_count"
write_metric_int "design__functional_max_slew_violation__count__corner:$corner_name" $functional_slew_count
