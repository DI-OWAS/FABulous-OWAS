# STA_EXTRA_CORNER_TCL_FILE of OpenROAD.STAPostPNR in FABulous tiles: max-slew, max-capacitance and max-fanout
# violations of the functional nets. Configuration nets are static in operation and not counted: frame data/strobe
# nets (FABulous names) and every net with a pin on a latch (in a FABulous tile all latches are configuration latches).
# Writes design__functional_max_{slew,cap,fanout}_violation__count__corner:<corner> for the
# FABulous.FunctionalMax{Slew,Cap,Fanout}Violations checkers.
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

proc functional_slew_net_of { pin } {
    # get_nets gives NULL for a top-level port pin, its net hangs on the port's term
    if { [$pin is_top_level_port] } { return [[$pin term] net] }
    return [get_nets -of_objects $pin]
}

proc functional_slew_count { kind pins } {
    set count 0
    foreach pin $pins {
        set net [functional_slew_net_of $pin]
        if { [functional_slew_is_config_net $net] } { continue }
        incr count
        puts "functional max $kind violation: [get_full_name $pin] ([get_full_name $net])"
    }
    puts "functional max $kind violation count $count"
    return $count
}

set functional_slew_corner [sta::cmd_corner]
write_metric_int "design__functional_max_slew_violation__count__corner:$corner_name" \
    [functional_slew_count slew [sta::check_slew_limits NULL 1 $functional_slew_corner max]]
write_metric_int "design__functional_max_cap_violation__count__corner:$corner_name" \
    [functional_slew_count cap [sta::check_capacitance_limits NULL 1 $functional_slew_corner max]]
# fanout limits have no corner; counted per corner so each checker reads the same metric shape
write_metric_int "design__functional_max_fanout_violation__count__corner:$corner_name" \
    [functional_slew_count fanout [sta::check_fanout_limits NULL 1 max]]
