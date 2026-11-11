# Assign a spacing non-default rule to the clock nets.
# Clock nets: the nets of FABULOUS_CLOCK_PORTS plus every net reached through cells with
# exactly one signal input and one signal output (buffers, inverters).
source $::env(SCRIPTS_DIR)/openroad/common/io.tcl
read_current_odb

set block [ord::get_db_block]

proc signal_mterms { master dir } {
    set result {}
    foreach mt [$master getMTerms] {
        if { [$mt getSigType] in {POWER GROUND} } { continue }
        if { [$mt getIoType] == $dir } { lappend result $mt }
    }
    return $result
}

set todo {}
foreach port $::env(FABULOUS_CLOCK_PORTS) {
    set bterm [$block findBTerm $port]
    if { $bterm == "NULL" || [$bterm getNet] == "NULL" } {
        puts "\[WARNING\] clock port $port not found"
        continue
    }
    lappend todo [$bterm getNet]
}

set clock_nets [dict create]
while { [llength $todo] > 0 } {
    set net [lindex $todo 0]
    set todo [lrange $todo 1 end]
    if { [dict exists $clock_nets [$net getName]] } { continue }
    dict set clock_nets [$net getName] $net
    foreach iterm [$net getITerms] {
        if { [[$iterm getMTerm] getIoType] != "INPUT" } { continue }
        set inst [$iterm getInst]
        set master [$inst getMaster]
        set outs [signal_mterms $master OUTPUT]
        if { [llength [signal_mterms $master INPUT]] == 1 && [llength $outs] == 1 } {
            set out_net [[$inst getITerm [lindex $outs 0]] getNet]
            if { $out_net != "NULL" } { lappend todo $out_net }
        }
    }
}

set ndr_name fabulous_clock_ndr
if { [$block findNonDefaultRule $ndr_name] == "NULL" } {
    create_ndr -name $ndr_name -spacing [list "*$::env(FABULOUS_CLOCK_NDR_SPACING)"]
}
proc has_input_pin { net } {
    foreach bterm [$net getBTerms] {
        if { [$bterm getIoType] == "INPUT" } { return 1 }
    }
    return 0
}
foreach name [dict keys $clock_nets] {
    # spine only: the net from the clock input pin to the buffers. Leaf nets end at the
    # flip-flops inside the tile; the output stub (pass buffer to the clock output pin) is
    # too short to matter, and the wider spacing at its pin collides with the edge obstructions.
    if { $::env(FABULOUS_CLOCK_NDR_SPINE_ONLY) && ![has_input_pin [dict get $clock_nets $name]] } { continue }
    puts "\[INFO\] clock NDR ($::env(FABULOUS_CLOCK_NDR_SPACING)x spacing) on net $name"
    assign_ndr -ndr $ndr_name -net $name
}

write_views
