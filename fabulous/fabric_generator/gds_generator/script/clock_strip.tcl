# Fishbone clock strip helpers (sourced by clock_first_route.tcl).
#
# Left alone, the clock-first detailed routing treats the strip like any net and saves vias:
# where two leaf buffers sit close together it takes the strip down to Metal3 under both
# leaves and back up (fb_fish19: strip resistance 64-118 ohm per tile instead of ~3 ohm,
# the N/S rows ended 80-145 ps late). clock_strip_fence blocks the layers below the strip
# outside narrow columns around the clock pins for this routing, so the only horizontal
# path is the strip layer and each drop goes straight down; clock_strip_check reports any
# part of the pin-to-pin span that is not on the pin layer. (Pre-drawing the strip does not
# work: global routing skips a net that has a wire, detailed routing then leaves the leaf
# pins unconnected.)

# Pin boxes of a net: list of {layer xmin ymin xmax ymax}
proc clock_strip_pins {net} {
    set pins {}
    foreach bterm [$net getBTerms] {
        foreach bpin [$bterm getBPins] {
            foreach box [$bpin getBoxes] {
                lappend pins [list [$box getTechLayer] [$box xMin] [$box yMin] [$box xMax] [$box yMax]]
            }
        }
    }
    return $pins
}

# The two outermost pins of a strip net if they share a layer and a centre y, else ""
proc clock_strip_ends {net} {
    set pins [lsort -integer -index 1 [clock_strip_pins $net]]
    if { [llength $pins] < 2 } { return "" }
    set w [lindex $pins 0]
    set e [lindex $pins end]
    if { [lindex $w 0] != [lindex $e 0] } { return "" }
    if { [lindex $w 2] + [lindex $w 4] != [lindex $e 2] + [lindex $e 4] } { return "" }
    return [list $w $e]
}

# Obstructions on LAYERS outside the columns of the clock pins (ITerms and ports, widened by
# MARGIN dbu) of the nets NAMES; returns them for odb::dbObstruction_destroy
proc clock_strip_fence {block names layers margin} {
    set win {}
    foreach name $names {
        set net [$block findNet $name]
        foreach iterm [$net getITerms] {
            set box [$iterm getBBox]
            lappend win [list [expr {[$box xMin] - $margin}] [expr {[$box xMax] + $margin}]]
        }
        foreach pin [clock_strip_pins $net] {
            lappend win [list [expr {[lindex $pin 1] - $margin}] [expr {[lindex $pin 3] + $margin}]]
        }
    }
    set die [$block getDieArea]
    set cols {}
    set x [$die xMin]
    foreach w [lsort -integer -index 0 $win] {
        if { [lindex $w 0] > $x } { lappend cols [list $x [lindex $w 0]] }
        if { [lindex $w 1] > $x } { set x [lindex $w 1] }
    }
    if { [$die xMax] > $x } { lappend cols [list $x [$die xMax]] }
    set obs {}
    foreach layer $layers {
        foreach c $cols {
            lappend obs [odb::dbObstruction_create $block $layer [lindex $c 0] [$die yMin] [lindex $c 1] [$die yMax]]
        }
    }
    puts "\[INFO\] clock strip fence: [llength $cols] blocked columns on [llength $layers] layers\
        ([llength $win] pin columns)"
    return $obs
}

# Merged x intervals of the horizontal pin-layer wiring and pins must cover the pin-to-pin span
proc clock_strip_check {block net} {
    set ends [clock_strip_ends $net]
    if { $ends == "" || [$net getWire] == "NULL" } { return -1.0 }
    lassign $ends w e
    set layer [lindex $w 0]
    set iv [list [list [lindex $w 1] [lindex $w 3]] [list [lindex $e 1] [lindex $e 3]]]
    set dec [odb::dbWireDecoder]
    $dec begin [$net getWire]
    set prev ""
    while { 1 } {
        set op [$dec next]
        if { $op == $odb::dbWireDecoder_END_DECODE } { break }
        if { $op in [list $odb::dbWireDecoder_POINT $odb::dbWireDecoder_POINT_EXT] } {
            set pt [$dec getPoint]
            if { $prev != "" && [$dec getLayer] == $layer && [lindex $pt 1] == [lindex $prev 1] } {
                lappend iv [lsort -integer [list [lindex $pt 0] [lindex $prev 0]]]
            }
            set prev $pt
        } elseif { $op in [list $odb::dbWireDecoder_PATH $odb::dbWireDecoder_JUNCTION $odb::dbWireDecoder_SHORT $odb::dbWireDecoder_VWIRE] } {
            set prev ""
        }
    }
    set dbu [$block getDbUnitsPerMicron]
    set gaps {}
    set longest 0.0
    set reach [lindex $w 3]
    foreach i [lsort -integer -index 0 $iv] {
        lassign $i a b
        if { $a > $reach } {
            lappend gaps "[expr {double($reach) / $dbu}]-[expr {double($a) / $dbu}]"
            set longest [expr {max($longest, double($a - $reach) / $dbu)}]
        }
        if { $b > $reach } { set reach $b }
    }
    if { [llength $gaps] } {
        puts "\[WARNING\] clock strip [$net getName]: leaves [$layer getName] at x [join $gaps {, }] um\
            (lower-layer wiring in series with the strip, longest [format %.2f $longest] um)"
    } else {
        puts "\[INFO\] clock strip [$net getName]: continuous on [$layer getName]"
    }
    return $longest
}
