"""OpenDB script: turn the clock pass buffer into a feed-through wire.

For the "fishbone" fabric clock: one driver per row (in the west IO tile) feeds a
TopMetal1 strip that runs unbuffered through all tiles of the row. In every other tile
the clock pass buffer (clk_buf -> clk_pass_buf, UserCLK -> UserCLKo) is removed and all
connections of its output net (the UserCLKo port and anything else on it) move to its
input net, so UserCLK and UserCLKo become one net. The leaf buffers stay on that net and
tap the strip. Physical only: the RTL keeps clk_buf, whose simulation model is a wire.

--replace-with CELL: keep the pass buffer but swap it for this (small) cell. For tiles
whose UserCLKo pin drives nothing and sits far from the strip (NPU_SLICE: 170 um): a
feed-through would hang that wire on the strip.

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


@click.option(
    "--pattern",
    "patterns",
    multiple=True,
    required=True,
    help="Instance name glob of a clock pass buffer to remove.",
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
    replace_with: str,
) -> None:
    """Turn the clock pass buffers into feed-through wires."""
    block = reader.block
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
        for inst in insts:
            # not dbInst.swapMaster: crashes in OpenSTA when no liberty is loaded
            name, old = inst.getName(), inst.getMaster().getName()
            nets = {
                it.getMTerm().getName(): it.getNet()
                for it in inst.getITerms()
                if it.getNet() is not None
            }
            _destroy("dbInst", inst)
            new = _create_inst(block, master, name)
            for it in new.getITerms():
                net = nets.get(it.getMTerm().getName())
                if net is not None:
                    it.connect(net)
            info(f"clock_pass_through: {name} {old} -> {replace_with}")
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
