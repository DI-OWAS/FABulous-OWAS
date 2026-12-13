# Fishbone clock strip helpers (sourced by clock_first_route.tcl and clock_strip_final_check.tcl).
#
# The strip is drawn, not routed: one straight wire on the layer of the west clock pin, at its
# centre y, from that pin to the east pin on the same line, or to the last drop where the strip
# ends inside the tile (NPU_SLICE: pass buffer and leaves; term tiles: UserCLKo on a lower layer
# at the east edge, routed as a drop). A routed strip followed the leaf pins: the clock-first router ran it on the pin-layer
# track nearest to the leaf buffer pins between the first and the last leaf (fb_fish25bw249: rows
# moved by 2.1 um, the strip jogged from 172.64 to 174.92), and where two leaves sat close
# together it dipped to Metal3 under both (fb_fish19: 64-118 ohm per tile instead of ~3).
# Only the drops are routed, each sink as its own temporary two-pin net (sink pin + a pin-layer
# box on the strip track above it) while the pin layer is blocked outside the strip channel, so
# each drop is a via stack that lands on the strip track. A net that already has a wire cannot be
# completed by the router (global routing skips it, detailed routing leaves its pins open), hence
# the temporary nets. clock_strip_fence keeps the drops in narrow columns; clock_strip_check
# fails on any pin-layer wiring off the strip line and on gaps in the pin-to-pin span.

# Pin boxes of a net: list of {layer xmin ymin xmax ymax bterm}
proc clock_strip_pins {net} {
    set pins {}
    foreach bterm [$net getBTerms] {
        foreach bpin [$bterm getBPins] {
            foreach box [$bpin getBoxes] {
                lappend pins [list [$box getTechLayer] [$box xMin] [$box yMin] [$box xMax] [$box yMax] $bterm]
            }
        }
    }
    return $pins
}

# Strip ends of a clock net: {W E} with W the pin on the die's west edge (the highest layer if
# there are several) and E the pin on the east edge on the same layer and centre y, or "" if the
# strip ends inside the tile. "" if the net has no pin on the west edge.
proc clock_strip_ends {net} {
    set die [[$net getBlock] getDieArea]
    set w ""
    foreach p [clock_strip_pins $net] {
        if { [lindex $p 1] != [$die xMin] } { continue }
        if { $w == "" || [[lindex $p 0] getRoutingLevel] > [[lindex $w 0] getRoutingLevel] } { set w $p }
    }
    if { $w == "" } { return "" }
    set e ""
    foreach p [clock_strip_pins $net] {
        if { [lindex $p 3] == [$die xMax] && [lindex $p 0] == [lindex $w 0]
             && [lindex $p 2] + [lindex $p 4] == [lindex $w 2] + [lindex $w 4] } { set e $p }
    }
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
    return [clock_strip_fence_windows $block $win $layers]
}

# Obstructions on LAYERS outside the x windows WIN ({xmin xmax} dbu, may overlap)
proc clock_strip_fence_windows {block win layers} {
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

# Draw the strip of NET: one wire on the layer of its west pin, at its centre y, from the west
# edge of the west pin to the east edge of the east pin, or to X1 (dbu) if the strip has no east
# pin (no end extension: the pins sit on the die edges). Appended to the net's wire (regular
# wiring, never special wiring: write_def drops special wiring of a non-special net).
proc clock_strip_draw {block net {x1 ""}} {
    lassign [clock_strip_ends $net] w e
    set layer [lindex $w 0]
    set y [expr {([lindex $w 2] + [lindex $w 4]) / 2}]
    if { $e != "" } { set x1 [lindex $e 3] }
    if { $x1 == "" } {
        puts "\[ERROR\] clock strip [$net getName]: no east pin and no drop, nothing to draw"
        return
    }
    # The strip is the FIRST path of the wire and FIXED: the detailed router takes the type of the
    # first path for the whole net (io.cpp: decoder.getWireType() == FIXED -> frNet::setFixed),
    # never rips a fixed net up and never writes it back; the net-level wire type is not read.
    # With a ROUTED first path the router rerouted the whole net in its repair iterations
    # (fb_fish26bw249: strip broken, 40 um of TopMetal1 replaced by 68 um of Metal3).
    set tmp [odb::dbNet_create $block "_fabulous_strip_draw"]
    set enc [odb::dbWireEncoder]
    $enc begin [odb::dbWire_create $tmp]
    $enc newPath $layer FIXED
    $enc addPoint [lindex $w 1] $y 0
    $enc addPoint $x1 $y 0
    $enc end
    if { [$net getWire] != "NULL" } {
        [$tmp getWire] append [$net getWire]
        odb::dbWire_destroy [$net getWire]
    }
    [odb::dbWire_create $net] append [$tmp getWire]
    odb::dbNet_destroy $tmp
    # global routing guide along the strip: later steps that read the guides (repair_antennas,
    # estimate_parasitics) take a net with a wire and no guides for a detailed-routed design
    odb::dbGuide_create $net $layer $layer [odb::new_Rect [lindex $w 1] [lindex $w 2] $x1 [lindex $w 4]] 0
    set dbu [$block getDbUnitsPerMicron]
    puts "\[INFO\] clock strip [$net getName]: drawn on [$layer getName] at y [expr {double($y) / $dbu}],\
        x [expr {double([lindex $w 1]) / $dbu}]-[expr {double($x1) / $dbu}]"
}

# Keep-out beside the strip of NET: the KEEPOUT tracks of the strip layer above and below it, die
# wide and clipped to the die, as {layer x0 y0 x1 y1} (dbu). With the track pitch at width plus
# spacing, signals on the next track run at minimum spacing along the whole strip and couple onto
# the clock; a wire on the first free track keeps the minimum spacing to the keep-out.
proc clock_strip_keepout_rects {block net keepout} {
    lassign [clock_strip_ends $net] w e
    set layer [lindex $w 0]
    set pitch ""
    foreach grid [$block getTrackGrids] {
        if { [[$grid getTechLayer] getName] == [$layer getName] } {
            set ys [$grid getGridY]
            set pitch [expr {[lindex $ys 1] - [lindex $ys 0]}]
        }
    }
    if { $pitch == "" } {
        puts "\[ERROR\] clock strip [$net getName]: no track grid on [$layer getName]"
        exit 1
    }
    set y0 [lindex $w 2]
    set y1 [lindex $w 4]
    set die [$block getDieArea]
    set rects {}
    foreach {lo hi} [list [expr {$y0 + $pitch}] [expr {$y1 + $keepout * $pitch}] \
                         [expr {$y0 - $keepout * $pitch}] [expr {$y1 - $pitch}]] {
        set lo [expr {max($lo, [$die yMin])}]
        set hi [expr {min($hi, [$die yMax])}]
        if { $hi > $lo } { lappend rects [list $layer [$die xMin] $lo [$die xMax] $hi] }
    }
    return $rects
}

# Create the keep-out obstructions of NET (clock_strip_keepout_rects)
proc clock_strip_keepout_add {block net keepout} {
    set dbu [$block getDbUnitsPerMicron]
    foreach r [clock_strip_keepout_rects $block $net $keepout] {
        lassign $r layer x0 y0 x1 y1
        odb::dbObstruction_create $block $layer $x0 $y0 $x1 $y1
        puts "\[INFO\] clock strip [$net getName]: keep-out on [$layer getName] y\
            [expr {double($y0) / $dbu}]-[expr {double($y1) / $dbu}]"
    }
}

# Destroy the keep-out obstructions of NET; one that is missing is an error
proc clock_strip_keepout_remove {block net keepout} {
    foreach r [clock_strip_keepout_rects $block $net $keepout] {
        lassign $r layer x0 y0 x1 y1
        set found ""
        foreach obs [$block getObstructions] {
            set b [$obs getBBox]
            if { [[$b getTechLayer] getName] == [$layer getName] && [$b xMin] == $x0 && [$b yMin] == $y0
                 && [$b xMax] == $x1 && [$b yMax] == $y1 } { set found $obs }
        }
        if { $found == "" } {
            puts "\[ERROR\] clock strip [$net getName]: keep-out obstruction on [$layer getName] at\
                [list $x0 $y0 $x1 $y1] (dbu) not found"
            exit 1
        }
        odb::dbObstruction_destroy $found
    }
}

# Split the sinks of the strip nets NETS (ITerms, and pins off the strip line) onto temporary nets
# for the drop routing: sinks whose boxes (HALF dbu each side of the sink's x centre, on the strip
# track, kept clear of the edge pins and the east die edge) would come closer than the layer
# spacing share one net and one box. Returns {net sinks bterm tmpnet box_xmax} per temporary net
# (sinks: ITerms and BTerms), blocks the pin layers outside the strip channels
# and FENCE_LAYERS outside a column around each drop (sinks and box, widened by MARGIN dbu);
# the obstructions are appended to the list named OBSVAR.
proc clock_strip_split_drops {block nets half obsvar fence_layers margin} {
    upvar 1 $obsvar obs
    set drops {}
    set chans {}
    set win {}
    set n 0
    foreach net $nets {
        lassign [clock_strip_ends $net] w e
        set layer [lindex $w 0]
        set sp [$layer getSpacing]
        set y0 [lindex $w 2]
        set y1 [lindex $w 4]
        lappend chans [list $layer [expr {$y0 - $sp}] [expr {$y1 + $sp}]]
        # box centres on the manufacturing grid (HALF is a multiple of it: half the strip width)
        set g [[$block getTech] getManufacturingGrid]
        set lo [expr {[lindex $w 3] + $sp + $half}]
        set hi [expr {($e != "" ? [lindex $e 1] : [[$block getDieArea] xMax]) - $sp - $half}]
        set sinks {}
        foreach it [$net getITerms] {
            set bb [$it getBBox]
            set xc [expr {min(max(([$bb xMin] + [$bb xMax]) / 2, $lo), $hi) / $g * $g}]
            lappend sinks [list $xc $it [$bb xMin] [$bb xMax]]
        }
        foreach p [clock_strip_pins $net] {
            set bt [lindex $p 5]
            if { $bt == [lindex $w 5] || ($e != "" && $bt == [lindex $e 5]) } { continue }
            set xc [expr {min(max(([lindex $p 1] + [lindex $p 3]) / 2, $lo), $hi) / $g * $g}]
            lappend sinks [list $xc $bt [lindex $p 1] [lindex $p 3]]
        }
        set groups {}
        foreach s [lsort -integer -index 0 $sinks] {
            set xc [lindex $s 0]
            if { [llength $groups] && $xc - [lindex $groups end 1] < 2 * $half + $sp } {
                lset groups end 1 $xc
                lset groups end 2 [concat [lindex $groups end 2] [list $s]]
            } else {
                lappend groups [list $xc $xc [list $s]]
            }
        }
        foreach g $groups {
            lassign $g xa xb group
            set tmp [odb::dbNet_create $block "_fabulous_strip_drop_$n"]
            $tmp setSigType CLOCK
            set its {}
            foreach s $group {
                set it [lindex $s 1]
                lappend its $it
                $it disconnect
                $it connect $tmp
            }
            set bt [odb::dbBTerm_create $tmp "_fabulous_strip_drop_pin_$n"]
            $bt setIoType INPUT
            set bp [odb::dbBPin_create $bt]
            odb::dbBox_create $bp $layer [expr {$xa - $half}] $y0 [expr {$xb + $half}] $y1
            $bp setPlacementStatus FIRM
            lappend drops [list $net $its $bt $tmp [expr {$xb + $half}]]
            # fence column: the sinks and the box (a box kept clear of an edge pin can sit beside its sink)
            set x0 [expr {$xa - $half}]
            set x1 [expr {$xb + $half}]
            foreach s $group {
                set x0 [expr {min($x0, [lindex $s 2])}]
                set x1 [expr {max($x1, [lindex $s 3])}]
            }
            lappend win [list [expr {$x0 - $margin}] [expr {$x1 + $margin}]]
            incr n
        }
    }
    if { [llength $fence_layers] && [llength $win] } {
        lappend obs {*}[clock_strip_fence_windows $block $win $fence_layers]
    }
    # pin layer blocked outside the channels (strip width plus spacing on each side)
    set die [$block getDieArea]
    foreach layer [lsort -unique [lmap c $chans {lindex $c 0}]] {
        set y [$die yMin]
        foreach c [lsort -integer -index 1 [lsearch -all -inline -index 0 $chans $layer]] {
            lassign $c - a b
            if { $a > $y } { lappend obs [odb::dbObstruction_create $block $layer [$die xMin] $y [$die xMax] $a] }
            set y [expr {max($y, $b)}]
        }
        if { [$die yMax] > $y } { lappend obs [odb::dbObstruction_create $block $layer [$die xMin] $y [$die xMax] [$die yMax]] }
    }
    return $drops
}

# Rectangle the drawn strip of NET will cover: {layer x0 y0 x1 y1} (dbu), from the west pin to the
# east pin, or to X1 if the strip has no east pin (as clock_strip_draw)
proc clock_strip_rect {net {x1 ""}} {
    lassign [clock_strip_ends $net] w e
    if { $e != "" } { set x1 [lindex $e 3] }
    if { $x1 == "" } { return "" }
    return [list [lindex $w 0] [lindex $w 1] [lindex $w 2] $x1 [lindex $w 4]]
}

# Count the violations in the detailed router report DRC that are not inside one of the strip
# rectangles RECTS (clock_strip_rect) on its layer. Inside a strip rectangle the drawn strip
# covers the shape later: e.g. a TopVia pad that sticks out of its drop box by less than the
# minimum width is a sliver only until the strip is drawn over box and pad
# (fbz248rdT NPU_ACCUM_S: via 0.08 um off the box centre, 0.01 um sliver).
# Returns {uncovered covered}.
proc clock_strip_drc_uncovered {drc block rects} {
    set dbu [$block getDbUnitsPerMicron]
    set f [open $drc]
    set txt [read $f]
    close $f
    set unc 0
    set cov 0
    foreach v [lrange [regexp -all -inline -indices -line {^violation type} $txt] 0 end] {
        set from [lindex $v 0]
        set rest [string range $txt $from end]
        if { ![regexp {bbox = \(([-0-9.]+), ([-0-9.]+)\) - \(([-0-9.]+), ([-0-9.]+)\) on Layer (\S+)} $rest - a b c d lname] } {
            incr unc
            continue
        }
        set in 0
        foreach r $rects {
            lassign $r layer x0 y0 x1 y1
            if { [$layer getName] == $lname
                 && round($a * $dbu) >= $x0 && round($c * $dbu) <= $x1
                 && round($b * $dbu) >= $y0 && round($d * $dbu) <= $y1 } { set in 1 }
        }
        if { $in } { incr cov } else { incr unc }
    }
    return [list $unc $cov]
}

# Move the routed drop wires and their guides onto their strip nets, reconnect the sinks, remove
# the temporary nets and pins. Returns the number of drops without a wire.
proc clock_strip_merge_drops {drops} {
    set open 0
    foreach d $drops {
        lassign $d net its bt tmp
        if { [$tmp getWire] == "NULL" } {
            puts "\[ERROR\] clock strip [$net getName]: drop [$tmp getName] not routed"
            incr open
        } else {
            if { [$net getWire] == "NULL" } { odb::dbWire_create $net }
            [$net getWire] append [$tmp getWire]
        }
        # keep the drop's global routing guides on the strip net (see clock_strip_draw)
        foreach g [$tmp getGuides] {
            odb::dbGuide_create $net [$g getLayer] [$g getViaLayer] [$g getBox] [$g isCongested]
        }
        foreach it $its {
            $it disconnect
            $it connect $net
        }
        odb::dbBTerm_destroy $bt
        odb::dbNet_destroy $tmp
    }
    return $open
}

# The strip must be one straight wire: every pin-layer segment of the net on the strip line, their
# merged x intervals (plus the pins) covering the span from the west pin to the east pin (or to
# the east end of the strip if it has no east pin). Pin-layer wiring off the line
# (a jog or a stub) is reported and returned as -2; otherwise the longest gap in um.
proc clock_strip_check {block net} {
    set ends [clock_strip_ends $net]
    if { $ends == "" || [$net getWire] == "NULL" } { return -1.0 }
    lassign $ends w e
    set layer [lindex $w 0]
    set iv [list [list [lindex $w 1] [lindex $w 3]]]
    if { $e != "" } { lappend iv [list [lindex $e 1] [lindex $e 3]] }
    set ys [expr {[lindex $w 2] + [lindex $w 4]}]
    set off {}
    set dec [odb::dbWireDecoder]
    $dec begin [$net getWire]
    set prev ""
    while { 1 } {
        set op [$dec next]
        if { $op == $odb::dbWireDecoder_END_DECODE } { break }
        if { $op in [list $odb::dbWireDecoder_POINT $odb::dbWireDecoder_POINT_EXT] } {
            set pt [$dec getPoint]
            if { $prev != "" && [$dec getLayer] == $layer && $pt != $prev } {
                if { 2 * [lindex $pt 1] == $ys && 2 * [lindex $prev 1] == $ys } {
                    lappend iv [lsort -integer [list [lindex $pt 0] [lindex $prev 0]]]
                } else {
                    lappend off "([join $prev ,])-([join $pt ,])"
                }
            }
            set prev $pt
        } elseif { $op in [list $odb::dbWireDecoder_PATH $odb::dbWireDecoder_JUNCTION $odb::dbWireDecoder_SHORT $odb::dbWireDecoder_VWIRE] } {
            set prev ""
        }
    }
    set dbu [$block getDbUnitsPerMicron]
    if { [llength $off] } {
        puts "\[WARNING\] clock strip [$net getName]: [$layer getName] wiring off the strip line\
            (dbu): [join $off {, }]"
        return -2.0
    }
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
