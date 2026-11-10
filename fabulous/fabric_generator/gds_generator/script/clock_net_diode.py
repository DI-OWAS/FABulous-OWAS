"""OpenDB script: give every clock port net exactly one (unplaced) antenna diode.

Inside a tile the clock input net has no driver: its only diffusion is the previous
tile's pass buffer, which the tile-level antenna check cannot see. A spine on a thick
top metal then exceeds the no-diode ratio and the antenna repair inserts several diodes
and re-routes the clock. One diode, placed by global placement next to the clock
buffers, keeps the tile-level check clean with the least clock capacitance.
Run after the port diode step, which removes diodes from the clock port nets.
"""

import click
import odb
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb

from fabulous.fabric_generator.gds_generator.script.odb_protocol import OdbReaderLike


@click.option("--diode-cell", required=True)
@click.option("--diode-pin", default="A")
@click.option("--clock-port", "clock_ports", multiple=True, required=True)
@click.command()
@click_odb
def main(
    reader: OdbReaderLike,
    diode_cell: str,
    diode_pin: str,
    clock_ports: tuple[str, ...],
) -> None:
    """Give every clock port net exactly one (unplaced) antenna diode."""
    block = reader.block
    master = reader.db.findMaster(diode_cell)
    if master is None:
        raise SystemExit(f"diode cell {diode_cell} not found")
    for port in clock_ports:
        bt = block.findBTerm(port)
        if bt is None or bt.getNet() is None:
            info(f"clock_net_diode: clock port {port} not found, skipped")
            continue
        net = bt.getNet()
        have = [
            it
            for it in net.getITerms()
            if it.getInst().getMaster().getName() == diode_cell
        ]
        if have:
            info(f"clock_net_diode: {port} already has {len(have)} diode(s)")
            continue
        name = "CLOCK_DIODE_" + "".join(c if c.isalnum() else "_" for c in port)
        inst = odb.dbInst_create(block, master, name)
        inst.findITerm(diode_pin).connect(net)
        info(f"clock_net_diode: added {name} on net {net.getName()}")


if __name__ == "__main__":
    main()
