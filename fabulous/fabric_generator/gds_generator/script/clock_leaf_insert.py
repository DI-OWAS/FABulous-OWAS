"""OpenDB script: insert clock leaf buffers on the clock port nets after placement.

The register BELs clock their flip-flops from the clock port net directly. This script
splits the sinks of each clock port net into groups of at most --max-fanout pins, in x
order of their global placement, and drives each group through its own leaf buffer
(instance clk_leaf_buf_<n>, net clk_leaf_<n>), placed at the centroid of its sinks.
FABulous.ClockBufferRow then moves the leaves under the clock strip.

Pins that stay on the clock port net: the tile ports, antenna diodes, and the instances
matching --keep (the pass buffer that drives the clock output port).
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
    "--keep",
    "keep_patterns",
    multiple=True,
    help="Instance name glob whose pins stay on the clock port net.",
)
@click.command()
@click_odb
def main(reader, clock_ports, cell, max_fanout, keep_patterns):  # noqa: ANN001, ANN201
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
        for it in net.getITerms():
            inst = it.getInst()
            if not it.isInputSignal():
                continue
            if inst.getMaster().getType() == "CORE_ANTENNACELL":
                continue
            if any(fnmatch.fnmatch(inst.getName(), p) for p in keep_patterns):
                continue
            sinks.append(it)
        if not sinks:
            print(
                f"[INFO] clock_leaf_insert: net {net.getName()} has no sinks to buffer"
            )
            continue

        sinks.sort(key=lambda it: _centre(it.getInst()))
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
