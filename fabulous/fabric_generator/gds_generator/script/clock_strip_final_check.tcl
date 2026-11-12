# Strip check after the final routing (fishbone clock): every clock-port net whose two outermost
# pins share a layer and a centre y must run on that layer from pin to pin. The clock-first
# check alone missed a strip that the main detailed routing broke later (fbt20_s NPU_ACCUM_S).
source $::env(SCRIPTS_DIR)/openroad/common/io.tcl
source [file join [file dirname [info script]] clock_strip.tcl]
read_current_odb
set block [ord::get_db_block]
set bad {}
foreach port $::env(FABULOUS_CLOCK_PORTS) {
    set bterm [$block findBTerm $port]
    if { $bterm == "NULL" } { continue }
    set net [$bterm getNet]
    if { $net == "NULL" } { continue }
    if { [clock_strip_check $block $net] > 0 } { lappend bad [$net getName] }
}
if { [llength [lsort -unique $bad]] } {
    if { $::env(FABULOUS_CLOCK_STRIP_CHECK_FAIL) } {
        puts "\[ERROR\] clock strip broken after final routing: [lsort -unique $bad]"
        exit 1
    }
    puts "\[WARNING\] clock strip broken after final routing: [lsort -unique $bad]"
}
write_views
