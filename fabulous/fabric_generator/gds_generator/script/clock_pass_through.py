"""OpenDB script: turn the clock pass buffer into a feed-through wire.

For the "fishbone" fabric clock, one driver per row feeds a strip that runs unbuffered
through all tiles of the row. In the other tiles the clock pass buffer (UserCLK ->
UserCLKo) is removed and every connection of its output net moves to its input net, so
UserCLK and UserCLKo become one net that the leaf buffers tap. Physical only: the RTL
keeps clk_buf, whose simulation model is a wire.

--replace-with CELL: swap the pass buffer for this (small) cell instead, for tiles whose
UserCLKo pin drives nothing and sits far from the strip: a feed-through would hang that
wire on the strip.

--outputs GLOB: find the pass buffers by connectivity, from each matching output port
back through one-input/one-output cells to an input port net (supertiles chain one per
subtile). Needed when synthesis buffers the clk_buf feed-through with anonymous cells. A
swapped cell is named <output port>.clk_pass_buf, so the name patterns of later steps
(ClockBufferRow, ClockLeafInsert keep list, RSZ_DONT_TOUCH_RX) still match.

Run after the clock pins are on their layer (FABulous.ClockPinLayer), before placement.
"""

import fnmatch

import click
import odb
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb

from fabulous.fabric_generator.gds_generator.script.odb_protocol import OdbReaderLike


def _destroy(kind, obj):  # noqa: ANN001, ANN202
    """Destroy an odb object (SWIG: static destroy as dbX.destroy or dbX_destroy)."""
    fn = getattr(getattr(odb, kind), "destroy", None) or getattr(odb, f"{kind}_destroy")
    fn(obj)


def _create_inst(block, master, name):  # noqa: ANN001, ANN202
    fn = getattr(odb.dbInst, "create", None) or odb.dbInst_create
    return fn(block, master, name)


CLOCK_PASS_SUFFIX = "clk_pass_buf"


def _single_in_out(inst):  # noqa: ANN001, ANN202
    """Return the (input, output) iterm of a one-input/one-output cell, else None."""
    ins, outs = [], []
    for t in inst.getITerms():
        if t.getNet() is None:
            continue
        if t.isInputSignal():
            ins.append(t)
        elif t.isOutputSignal():
            outs.append(t)
    if len(ins) == 1 and len(outs) == 1:
        return ins[0], outs[0]
    return None


def _feed_through_chain(block, out_port):  # noqa: ANN001, ANN202
    """Trace from out_port back through one-input/one-output cells to an input port."""
    bt = block.findBTerm(out_port)
    if bt is None or bt.getNet() is None:
        raise SystemExit(f"clock_pass_through: no connected port {out_port}")
    net = bt.getNet()
    chain = []
    while not any(b.getIoType() == "INPUT" for b in net.getBTerms()):
        drivers = [t for t in net.getITerms() if t.isOutputSignal()]
        if len(drivers) != 1:
            raise SystemExit(
                f"clock_pass_through: net {net.getName()} from {out_port} has "
                f"{len(drivers)} drivers and no input port"
            )
        inst = drivers[0].getInst()
        pins = _single_in_out(inst)
        if pins is None:
            raise SystemExit(
                f"clock_pass_through: {inst.getName()} ({inst.getMaster().getName()}) "
                f"on the path to {out_port} is not a one-input/one-output cell"
            )
        chain.append(inst)
        net = pins[0].getNet()
    if not chain:
        raise SystemExit(
            f"clock_pass_through: {out_port} is on an input port net, "
            "no feed-through cell"
        )
    return chain


@click.option(
    "--pattern",
    "patterns",
    multiple=True,
    help="Instance name glob of a clock pass buffer to remove.",
)
@click.option(
    "--outputs",
    "output_globs",
    multiple=True,
    help="Output port glob: find its pass buffers by connectivity.",
)
@click.option(
    "--replace-with",
    default=None,
    help="Swap the pass buffers for this cell instead of removing them.",
)
@click.command()
@click_odb
def main(
    reader: OdbReaderLike,
    patterns: tuple[str, ...],
    output_globs: tuple[str, ...],
    replace_with: str,
) -> None:
    """Turn the clock pass buffers into feed-through wires."""
    block = reader.block
    if bool(patterns) == bool(output_globs):
        raise SystemExit("clock_pass_through: give either --pattern or --outputs")
    chains = {}  # output port -> its pass buffers, output end first
    if output_globs:
        outs = [
            bt.getName()
            for bt in block.getBTerms()
            if bt.getIoType() == "OUTPUT"
            and any(fnmatch.fnmatch(bt.getName(), g) for g in output_globs)
        ]
        if not outs:
            raise SystemExit(
                f"clock_pass_through: no output port matches {list(output_globs)}"
            )
        for port in sorted(outs):
            chains[port] = _feed_through_chain(block, port)
        insts = [i for chain in chains.values() for i in chain]
    else:
        insts = [
            i
            for i in block.getInsts()
            if any(fnmatch.fnmatch(i.getName(), p) for p in patterns)
        ]
    if not insts:
        raise SystemExit(f"clock_pass_through: no instance matches {list(patterns)}")
    if replace_with:
        master = reader.db.findMaster(replace_with)
        if master is None:
            raise SystemExit(f"clock_pass_through: no cell {replace_with}")
        new_names = {}
        for port, chain in chains.items():
            if len(chain) != 1:
                raise SystemExit(
                    f"clock_pass_through: {port} has {len(chain)} pass buffers, "
                    "--replace-with needs exactly 1"
                )
            new_names[chain[0].getName()] = f"{port}.{CLOCK_PASS_SUFFIX}"
        for inst in insts:
            # not dbInst.swapMaster: crashes in OpenSTA when no liberty is loaded
            old_name, old = inst.getName(), inst.getMaster().getName()
            name = new_names.get(old_name, old_name)
            nets = {
                it.getMTerm().getName(): it.getNet()
                for it in inst.getITerms()
                if it.getNet() is not None
            }
            missing = sorted(p for p in nets if master.findMTerm(p) is None)
            if missing:
                raise SystemExit(
                    f"clock_pass_through: {replace_with} has no pin {missing} of "
                    f"{old_name} ({old}): their nets would lose their connection"
                )
            _destroy("dbInst", inst)
            new = _create_inst(block, master, name)
            for it in new.getITerms():
                net = nets.get(it.getMTerm().getName())
                if net is not None:
                    it.connect(net)
            info(f"clock_pass_through: {old_name} {old} -> {name} {replace_with}")
        return
    for inst in insts:
        terms = {it.getMTerm().getName(): it for it in inst.getITerms()}
        a, x = terms.get("A"), terms.get("X")
        if a is None or x is None or a.getNet() is None or x.getNet() is None:
            raise SystemExit(
                f"clock_pass_through: {inst.getName()} has no connected A/X pins"
            )
        net_in, net_out = a.getNet(), x.getNet()
        bterms = [bt.getName() for bt in net_out.getBTerms()]
        others = [
            it for it in net_out.getITerms() if it.getInst().getName() != inst.getName()
        ]
        for bt in list(net_out.getBTerms()):
            bt.connect(net_in)
        for it in others:
            it.connect(net_in)
        name, master = inst.getName(), inst.getMaster().getName()
        a.disconnect()
        x.disconnect()
        _destroy("dbInst", inst)
        out_name = net_out.getName()
        if not list(net_out.getITerms()) and not list(net_out.getBTerms()):
            _destroy("dbNet", net_out)
        info(
            f"clock_pass_through: removed {name} ({master}); net {out_name} -> "
            f"{net_in.getName()}: ports {bterms}, {len(others)} other pins; "
            f"{net_in.getName()} now has ports "
            f"{[bt.getName() for bt in net_in.getBTerms()]} and "
            f"{len(list(net_in.getITerms()))} pins"
        )


if __name__ == "__main__":
    main()
