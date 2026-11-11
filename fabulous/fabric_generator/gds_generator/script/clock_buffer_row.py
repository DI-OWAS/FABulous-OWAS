"""OpenDB script: move the clock buffers into the cell row under the clock pin track.

Run after global placement. With the clock pins on a top layer (FABulous.ClockPinLayer)
the clock spine runs as a straight line along the pin track; buffers placed further away
need drops on lower layers, which add capacitance to the clock spine. Each matching
instance keeps its x position (snapped to the site grid; shifted to the nearest free
position if fixed cells or an already moved buffer are in the way) and moves to the row
whose y range contains the clock pin centre. The instances are set FIRM, so legalisation
and placement optimisation keep them and legalise the other cells around them.
"""

import fnmatch

import click
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb

from fabulous.fabric_generator.gds_generator.script.odb_protocol import OdbReaderLike


@click.option("--clock-port", "clock_ports", multiple=True, required=True)
@click.option(
    "--pattern",
    "patterns",
    multiple=True,
    required=True,
    help="Instance name glob of a clock buffer to move.",
)
@click.command()
@click_odb
def main(
    reader: OdbReaderLike,
    clock_ports: tuple[str, ...],
    patterns: tuple[str, ...],
) -> None:
    """Move the clock buffers into the cell row under the clock pin track."""
    block = reader.block
    dbu = block.getDbUnitsPerMicron()
    ys = []
    for port in clock_ports:
        bt = block.findBTerm(port)
        if bt is None:
            continue
        for bp in bt.getBPins():
            for b in bp.getBoxes():
                ys.append((b.yMin() + b.yMax()) // 2)
    if not ys:
        raise SystemExit(f"clock_buffer_row: no pin shape for {clock_ports}")
    y_pin = ys[0]
    rows = list(block.getRows())
    row = min(
        rows,
        key=lambda r: (
            0
            if r.getBBox().yMin() <= y_pin < r.getBBox().yMax()
            else min(abs(r.getBBox().yMin() - y_pin), abs(r.getBBox().yMax() - y_pin))
        ),
    )
    rb = row.getBBox()
    site_w = row.getSite().getWidth()
    x0 = rb.xMin()

    obstacles = []
    for inst in block.getInsts():
        if not inst.isFixed():
            continue
        b = inst.getBBox()
        if b.yMin() < rb.yMax() and b.yMax() > rb.yMin():
            obstacles.append((b.xMin(), b.xMax()))
    for blk in block.getBlockages():
        b = blk.getBBox()
        if b.yMin() < rb.yMax() and b.yMax() > rb.yMin():
            obstacles.append((b.xMin(), b.xMax()))

    targets = [
        i
        for i in block.getInsts()
        if any(fnmatch.fnmatch(i.getName(), p) for p in patterns)
    ]
    targets.sort(key=lambda i: i.getLocation()[0])
    for inst in targets:
        w = inst.getMaster().getWidth()
        x_want = x0 + round((inst.getLocation()[0] - x0) / site_w) * site_w
        span = (rb.xMax() - x0) // site_w + 1

        def free(x: int, w: int = w) -> bool:
            if x < x0 or x + w > rb.xMax():
                return False
            return all(x + w <= a or x >= b for a, b in obstacles)

        x_new = None
        for k in range(span):
            for x in (x_want + k * site_w, x_want - k * site_w):
                if free(x):
                    x_new = x
                    break
            if x_new is not None:
                break
        if x_new is None:
            raise SystemExit(
                f"clock_buffer_row: no free position for {inst.getName()} in row "
                f"{row.getName()}"
            )
        old = inst.getLocation()
        inst.setOrient(row.getOrient())
        inst.setLocation(x_new, rb.yMin())
        inst.setPlacementStatus("FIRM")
        obstacles.append((x_new, x_new + w))
        info(
            f"clock_buffer_row: {inst.getName()} ({old[0] / dbu:.2f}, "
            f"{old[1] / dbu:.2f}) -> ({x_new / dbu:.2f}, {rb.yMin() / dbu:.2f}) FIRM"
        )


if __name__ == "__main__":
    main()
