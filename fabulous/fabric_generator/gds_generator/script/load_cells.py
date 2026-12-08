"""OpenDB script: add load cells after global placement.

A load cell has its input on a net and its output on a net of its own.

Each spec is NET|SINKS|MASTER|COUNT:
  NET     net name in the tile (a port net keeps the port's name)
  SINKS with COUNT "sink": glob "instance/pin" of the sinks that get one load cell each,
  placed
          at the sink; otherwise ignored
  MASTER  load cell master (one signal input, one output)
  COUNT "sink", or a number of cells placed at the net's driver (instance, else the
  port)
The cells are PLACED at those points (detailed placement legalises them) and set
DONT_TOUCH, so the resizer neither removes nor resizes them; their supply pins are
connected here (global_connect skips DONT_TOUCH instances). Every output gets its own
one-pin net: an instance with no connected output counts as a critical disconnected pin
in LibreLane's checks. Use: input capacitance at a node, for example a strobe wire
against crosstalk or a clock row driver whose strip is shorter than the others.
"""

import fnmatch

import click
import odb
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb

from fabulous.fabric_generator.gds_generator.script.odb_protocol import OdbReaderLike


def _pins(master):  # noqa: ANN001, ANN202
    sig = [m for m in master.getMTerms() if m.getSigType() not in ("POWER", "GROUND")]
    ins = [m.getName() for m in sig if m.getIoType() == "INPUT"]
    outs = [m.getName() for m in sig if m.getIoType() == "OUTPUT"]
    if len(ins) != 1 or len(outs) != 1:
        raise SystemExit(
            f"load cell {master.getName()}: needs one input and one output, has {ins} "
            f"{outs}"
        )
    return ins[0], outs[0]


def _point(it):  # noqa: ANN001, ANN202
    b = it.getInst().getBBox()
    return (b.xMin() + b.xMax()) // 2, (b.yMin() + b.yMax()) // 2


@click.option(
    "--spec", "specs", multiple=True, required=True, help="NET|SINKS|MASTER|COUNT"
)
@click.command()
@click_odb
def main(
    reader: OdbReaderLike,
    specs: tuple[str, ...],
) -> None:
    """Add the load cells given by the specs after global placement."""
    block = reader.block
    core = block.getCoreArea()
    # global_connect skips DONT_TOUCH instances: connect the supply pins here
    supply = {}
    for n in block.getNets():
        if n.getSigType() in ("POWER", "GROUND"):
            supply.setdefault(n.getSigType(), n)
    if set(supply) != {"POWER", "GROUND"}:
        raise SystemExit(f"load_cells: supply nets not found ({sorted(supply)})")
    k = 0
    for spec in specs:
        net_name, sinks, master_name, count = spec.split("|")
        net = block.findNet(net_name)
        if net is None:
            raise SystemExit(f"load_cells: net {net_name} not found")
        master = reader.db.findMaster(master_name)
        if master is None:
            raise SystemExit(f"load_cells: master {master_name} not found")
        a, y = _pins(master)
        if count == "sink":
            points = [
                _point(it)
                for it in net.getITerms()
                if fnmatch.fnmatchcase(
                    f"{it.getInst().getName()}/{it.getMTerm().getName()}", sinks
                )
            ]
            if not points:
                raise SystemExit(f"load_cells: no sink {sinks} on net {net_name}")
        else:
            drv = [it for it in net.getITerms() if it.getIoType() == "OUTPUT"]
            if drv:
                p = _point(drv[0])
            else:
                bts = list(net.getBTerms())
                if not bts:
                    raise SystemExit(f"load_cells: net {net_name} has no driver")
                bb = bts[0].getBBox()
                p = ((bb.xMin() + bb.xMax()) // 2, (bb.yMin() + bb.yMax()) // 2)
            points = [p] * int(count)
        for x, yy in points:
            name = f"LOAD_{k}"
            inst = odb.dbInst_create(block, master, name)
            inst.findITerm(a).connect(net)
            out = odb.dbNet_create(block, f"{name}_{y}")
            inst.findITerm(y).connect(out)
            for m in master.getMTerms():
                if m.getSigType() in supply:
                    it = inst.findITerm(m.getName())
                    it.connect(supply[m.getSigType()])
                    it.setSpecial()
            x = min(max(x, core.xMin()), core.xMax() - master.getWidth())
            yy = min(max(yy, core.yMin()), core.yMax() - master.getHeight())
            inst.setLocation(x, yy)
            inst.setPlacementStatus("PLACED")
            inst.setDoNotTouch(True)
            k += 1
        info(
            f"load_cells: {len(points)} x {master_name} on net {net_name}"
            + (f" at the sinks {sinks}" if count == "sink" else " at the driver")
        )


if __name__ == "__main__":
    main()
