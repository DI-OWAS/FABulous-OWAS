# Strip check after the final routing (fishbone clock): every clock-port net whose two outermost
# pins share a layer and a centre y must run on that layer from pin to pin. The clock-first
# check alone missed a strip that the main detailed routing broke later (fbt20_s NPU_ACCUM_S).
source $::env(SCRIPTS_DIR)/openroad/common/io.tcl
source [file join [file dirname [info script]] clock_strip.tcl]
read_current_odb
set block [ord::get_db_block]
set bad {}
set removed {}
foreach port $::env(FABULOUS_CLOCK_PORTS) {
    set bterm [$block findBTerm $port]
    if { $bterm == "NULL" } { continue }
    set net [$bterm getNet]
    if { $net == "NULL" } { continue }
    # a gap inside one leaf drop column (two TopVia stacks and a few um of the layer below, a few
    # ohm) is harmless; a gap between leaves (fb_fish19: 17 um and more, 64-118 ohm) is not
    # -2: wiring on the strip layer off the strip line (a jog or a stub), never allowed
    set r [clock_strip_check $block $net]
    if { $r == -2.0 || $r > $::env(FABULOUS_CLOCK_STRIP_MAX_GAP) } { lappend bad [$net getName] }
    # the keep-out of FABulous.ClockFirstRouting ends with the routing
    if { $::env(FABULOUS_CLOCK_STRIP_KEEPOUT) > 0 && [clock_strip_ends $net] != ""
         && [lsearch -exact $removed [$net getName]] < 0 } {
        clock_strip_keepout_remove $block $net $::env(FABULOUS_CLOCK_STRIP_KEEPOUT)
        lappend removed [$net getName]
    }
}
if { [llength [lsort -unique $bad]] } {
    if { $::env(FABULOUS_CLOCK_STRIP_CHECK_FAIL) } {
        puts "\[ERROR\] clock strip broken after final routing (off the strip line or gap >\
            $::env(FABULOUS_CLOCK_STRIP_MAX_GAP) um): [lsort -unique $bad]"
        exit 1
    }
    puts "\[WARNING\] clock strip broken after final routing: [lsort -unique $bad]"
}
write_views
