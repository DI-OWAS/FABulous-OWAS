# Assign a spacing non-default rule to the clock nets.
# Clock nets: the nets of FABULOUS_CLOCK_PORTS (each must exist) plus every net reached through cells with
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
        puts "\[ERROR\] clock port $port not found or without a net"
        exit 1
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

# Spacing on all routing layers, or only on FABULOUS_CLOCK_NDR_LAYERS (wide spacing on the lowest
# layers can block pin access where clock nets cross dense logic)
set mult "*$::env(FABULOUS_CLOCK_NDR_SPACING)"
if { $::env(FABULOUS_CLOCK_NDR_LAYERS) != "" } {
    set spacing {}
    foreach layer $::env(FABULOUS_CLOCK_NDR_LAYERS) { lappend spacing $layer $mult }
    set desc "$::env(FABULOUS_CLOCK_NDR_SPACING)x spacing on $::env(FABULOUS_CLOCK_NDR_LAYERS)"
} else {
    set spacing [list $mult]
    set desc "$::env(FABULOUS_CLOCK_NDR_SPACING)x spacing"
}
set ndr_name fabulous_clock_ndr
if { [$block findNonDefaultRule $ndr_name] == "NULL" } {
    create_ndr -name $ndr_name -spacing $spacing
}
proc has_input_pin { net } {
    foreach bterm [$net getBTerms] {
        if { [$bterm getIoType] == "INPUT" } { return 1 }
    }
    return 0
}
# Scope: all = every clock net; spine = nets with a tile input pin (the short output stub is
# skipped: wider spacing at its pin collides with the edge obstructions); leaf = nets without any
# tile pin (buffer outputs to the flip-flops).
set scope $::env(FABULOUS_CLOCK_NDR_SCOPE)
foreach name [dict keys $clock_nets] {
    set net [dict get $clock_nets $name]
    if { $scope == "spine" && ![has_input_pin $net] } { continue }
    if { $scope == "leaf" && [llength [$net getBTerms]] > 0 } { continue }
    puts "\[INFO\] clock NDR ($desc, scope $scope) on net $name"
    assign_ndr -ndr $ndr_name -net $name
}

write_views
