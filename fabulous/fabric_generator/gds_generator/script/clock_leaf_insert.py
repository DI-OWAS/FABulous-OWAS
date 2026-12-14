"""OpenDB script: insert clock leaf buffers on the clock port nets.

The register BELs clock their flip-flops from the clock port net directly. This script
splits the sinks of each clock port net into groups of at most --max-fanout pins and
drives each group through its own leaf buffer (instance clk_leaf_buf_<n>, net
clk_leaf_<n>). FABulous.ClockBufferRow then moves the leaves under the clock strip.

--group-by position (after global placement): sinks in order along the longer side of
their bounding box (x in a wide row of flip-flops, y in a column), each leaf placed at
the centroid of its group.
--group-by name (before global placement): sinks in instance name order, leaves left
unplaced for the global placer. The placer then sees the same netlist as with leaves in
the RTL; synthesis numbers the flip-flops in BEL order, so name order gives the BEL
groups of the generated leaves (FLUT51PSDM: the RTL leaves perturb its placement less
than leaves added after global placement, which left the tile unroutable).

Pins that stay on the clock port net: the tile ports, antenna diodes, and the instances
matching --keep (the pass buffer that drives the clock output port).

A sink that is a buffer driving only tile output ports (a forwarded clock, e.g. the
buffer synthesis puts on `assign FAB_USER_CLK = UserCLK`) becomes a leaf of its own:
it is replaced by a leaf at its position, so the forwarded clock passes one leaf like
the flip-flops and is not delayed by a shared leaf plus its own buffer.
"""

# ruff: noqa: T201  # OpenROAD runs this script; LibreLane logs its stdout

import fnmatch
import math

import click
import odb
from librelane.scripts.odbpy.reader import click_odb

LEAF_INST_PREFIX = "clk_leaf_buf_"
LEAF_NET_PREFIX = "clk_leaf_"


def _centre(inst):  # noqa: ANN001, ANN202
    b = inst.getBBox()
    return (b.xMin() + b.xMax()) // 2, (b.yMin() + b.yMax()) // 2


def _drives_only_ports(inst):  # noqa: ANN001, ANN202
    ins = [it for it in inst.getITerms() if it.isInputSignal()]
    outs = [it for it in inst.getITerms() if it.isOutputSignal()]
    if len(ins) != 1 or len(outs) != 1 or outs[0].getNet() is None:
        return False
    out_net = outs[0].getNet()
    # OpenDB Python wrappers compare by object, not by instance: compare names
    loads = [
        it
        for it in out_net.getITerms()
        if it.getInst().getName() != inst.getName()
        and it.getInst().getMaster().getType() != "CORE_ANTENNACELL"
    ]
    return not loads and len(list(out_net.getBTerms())) > 0


def _signal_mterms(master, io_type):  # noqa: ANN001, ANN202
    return [
        m
        for m in master.getMTerms()
        if m.getSigType() == "SIGNAL" and m.getIoType() == io_type
    ]


@click.option("--clock-port", "clock_ports", multiple=True, required=True)
@click.option(
    "--cell",
    required=True,
    help="Standard cell of the leaf buffers (one input, one output).",
)
@click.option(
    "--max-fanout", type=int, required=True, help="Most sink pins per leaf buffer."
)
@click.option(
    "--group-by",
    type=click.Choice(["position", "name"]),
    required=True,
    help="position: after global placement; name: before it, leaves unplaced.",
)
@click.option(
    "--keep",
    "keep_patterns",
    multiple=True,
    help="Instance name glob whose pins stay on the clock port net.",
)
@click.command()
@click_odb
def main(reader, clock_ports, cell, max_fanout, group_by, keep_patterns):  # noqa: ANN001, ANN201, C901
    """Insert the leaf buffers and move the clock sinks onto them."""
    if max_fanout < 1:
        raise SystemExit(
            f"clock_leaf_insert: --max-fanout must be at least 1, got {max_fanout}"
        )
    block = reader.block
    dbu = block.getDbUnitsPerMicron()
    master = reader.db.findMaster(cell)
    if master is None:
        raise SystemExit(
            f"clock_leaf_insert: cell {cell} not found in the loaded libraries"
        )
    ins = _signal_mterms(master, "INPUT")
    outs = _signal_mterms(master, "OUTPUT")
    if len(ins) != 1 or len(outs) != 1:
        raise SystemExit(
            f"clock_leaf_insert: {cell} needs one signal input and one output, "
            f"has {len(ins)} and {len(outs)}"
        )
    in_pin, out_pin = ins[0].getName(), outs[0].getName()

    existing = [i.getName() for i in block.getInsts() if "clk_leaf_buf" in i.getName()]
    if existing:
        raise SystemExit(
            f"clock_leaf_insert: leaf buffers already present ({existing[0]}, ...): "
            "the RTL or an earlier run inserted them"
        )

    n_leaf = 0
    done_nets = set()
    for port in clock_ports:
        bterm = block.findBTerm(port)
        if bterm is None:
            raise SystemExit(f"clock_leaf_insert: no clock port {port}")
        net = bterm.getNet()
        if net is None or net.getName() in done_nets:
            continue
        done_nets.add(net.getName())

        sinks = []
        port_drivers = []
        for it in net.getITerms():
            inst = it.getInst()
            if not it.isInputSignal():
                continue
            if inst.getMaster().getType() == "CORE_ANTENNACELL":
                continue
            if any(fnmatch.fnmatch(inst.getName(), p) for p in keep_patterns):
                continue
            if _drives_only_ports(inst):
                port_drivers.append(inst)
            else:
                sinks.append(it)

        # dbInst.swapMaster would need the liberty cells (STA callback), which this
        # script does not load: replace the driver instead
        for inst in port_drivers:
            old_name, old_cell = inst.getName(), inst.getMaster().getName()
            out_it = next(it for it in inst.getITerms() if it.isOutputSignal())
            out_net = out_it.getNet()
            placed = inst.isPlaced()
            x, y = inst.getLocation()
            if group_by == "position" and not placed:
                raise SystemExit(
                    f"clock_leaf_insert: {old_name} is not placed: --group-by position "
                    "runs after global placement"
                )
            odb.dbInst_destroy(inst)
            name = f"{LEAF_INST_PREFIX}{n_leaf}"
            leaf = odb.dbInst_create(block, master, name)
            leaf.findITerm(in_pin).connect(net)
            leaf.findITerm(out_pin).connect(out_net)
            if placed:
                leaf.setLocation(x, y)
                leaf.setPlacementStatus("PLACED")
            print(
                f"[INFO] clock_leaf_insert: port driver {old_name} ({old_cell}) on "
                f"{net.getName()} -> {name} ({cell})"
            )
            n_leaf += 1

        if not sinks:
            print(
                f"[INFO] clock_leaf_insert: net {net.getName()} has no sinks to buffer"
            )
            continue

        if group_by == "name":
            sinks.sort(key=lambda it: (it.getInst().getName(), it.getMTerm().getName()))
        else:
            unplaced = [
                it.getInst().getName() for it in sinks if not it.getInst().isPlaced()
            ]
            if unplaced:
                raise SystemExit(
                    f"clock_leaf_insert: {unplaced[0]} is not placed: --group-by "
                    "position runs after global placement"
                )
            # x order splits a column of flip-flops into groups spanning its height
            xs, ys = zip(*(_centre(it.getInst()) for it in sinks), strict=True)
            along_y = max(ys) - min(ys) > max(xs) - min(xs)
            sinks.sort(key=lambda it: _centre(it.getInst())[:: -1 if along_y else 1])
        n_groups = math.ceil(len(sinks) / max_fanout)
        base, extra = divmod(len(sinks), n_groups)
        start = 0
        for g in range(n_groups):
            group = sinks[start : start + base + (1 if g < extra else 0)]
            start += len(group)
            name = f"{LEAF_INST_PREFIX}{n_leaf}"
            leaf_net = odb.dbNet_create(block, f"{LEAF_NET_PREFIX}{n_leaf}")
            leaf = odb.dbInst_create(block, master, name)
            leaf.findITerm(in_pin).connect(net)
            leaf.findITerm(out_pin).connect(leaf_net)
            for it in group:
                it.disconnect()
                it.connect(leaf_net)
            if group_by == "name":
                print(
                    f"[INFO] clock_leaf_insert: {name} on {net.getName()} drives "
                    f"{len(group)} pins {group[0].getInst().getName()} .. "
                    f"{group[-1].getInst().getName()} (unplaced)"
                )
            else:
                xs, ys = zip(*(_centre(it.getInst()) for it in group), strict=True)
                x = sum(xs) // len(xs) - master.getWidth() // 2
                y = sum(ys) // len(ys) - master.getHeight() // 2
                leaf.setLocation(x, y)
                leaf.setPlacementStatus("PLACED")
                print(
                    f"[INFO] clock_leaf_insert: {name} on {net.getName()} drives "
                    f"{len(group)} pins at ({x / dbu:.2f}, {y / dbu:.2f})"
                )
            n_leaf += 1
    if n_leaf == 0:
        raise SystemExit(f"clock_leaf_insert: no leaf buffer inserted on {clock_ports}")
    print(f"[INFO] clock_leaf_insert: {n_leaf} leaf buffers inserted")


if __name__ == "__main__":
    main()
