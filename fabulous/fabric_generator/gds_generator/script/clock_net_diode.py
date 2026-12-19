"""OpenDB script: give every clock port net exactly one (unplaced) antenna diode.

Inside a tile the clock input net has no driver (its diffusion is the previous tile's
pass buffer), so the tile-level antenna repair would add several diodes and reroute the
clock. One diode, left for global placement, keeps the check clean at the least clock
capacitance. Run after the port diode step, which removes diodes from the clock port
nets.
"""

import click
import odb
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb

from fabulous.fabric_generator.gds_generator.script.odb_protocol import OdbReaderLike


def _clock_port_nets(block: odb.dbBlock, clock_ports: tuple[str, ...]) -> list:
    """Return the net of every clock port; a missing port or net is an error."""
    nets = []
    for port in clock_ports:
        bt = block.findBTerm(port)
        if bt is None:
            raise SystemExit(f"clock_net_diode: clock port {port} not found")
        if bt.getNet() is None:
            raise SystemExit(f"clock_net_diode: clock port {port} has no net")
        nets.append((port, bt.getNet()))
    return nets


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
    for port, net in _clock_port_nets(block, clock_ports):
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
