"""OpenDB script: move the port diodes next to their pins and fix them (FIRM).

A port diode only protects against charge collected by the neighbouring tile's metal
if it connects to the pin before any higher layer does; global placement otherwise pulls
it towards the net centroid. Each diode (DIODE_CELL instance on a net with a BTerm) goes
to the free row site nearest to its pin at the die edge. Only fixed instances, blockages
and already moved diodes count as obstacles: movable cells are re-placed afterwards.
"""

import click
import odb
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb

from fabulous.fabric_generator.gds_generator.script.odb_protocol import OdbReaderLike


@click.option("--diode-cell", required=True)
@click.option("--diode-pin", default="A")
@click.option("--max-rows", type=int, default=4)
@click.option(
    "--create-for",
    type=click.Choice(["none", "out", "in", "both"]),
    default="none",
    help=(
        "First add exactly one diode to every port net of these directions that has "
        "none."
    ),
)
@click.option(
    "--skip-port",
    "skip_ports",
    multiple=True,
    help="Ports to leave without a new diode.",
)
@click.command()
@click_odb
def main(
    reader: OdbReaderLike,
    diode_cell: str,
    diode_pin: str,
    max_rows: int,
    create_for: str,
    skip_ports: tuple[str, ...],
) -> None:  # noqa: C901, PLR0912, PLR0913, PLR0915
    """Move the port diodes next to their pins and fix them (FIRM)."""
    block = reader.block
    if create_for != "none":
        master = reader.db.findMaster(diode_cell)
        if master is None:
            raise SystemExit(f"diode cell {diode_cell} not found")
        dirs = {"out": {"OUTPUT"}, "in": {"INPUT"}, "both": {"INPUT", "OUTPUT"}}[
            create_for
        ]
        created = 0
        for bt in block.getBTerms():
            net = bt.getNet()
            if net is None or bt.getIoType() not in dirs or bt.getName() in skip_ports:
                continue
            if net.getSigType() != "SIGNAL":
                continue
            if any(
                it.getInst().getMaster().getName() == diode_cell
                for it in net.getITerms()
            ):
                continue
            name = "PORT_DIODE_" + "".join(
                c if c.isalnum() else "_" for c in bt.getName()
            )
            inst = odb.dbInst_create(block, master, name)
            inst.findITerm(diode_pin).connect(net)
            created += 1
        info(f"fix_port_diodes: created {created} port diodes ({create_for})")
    die = block.getDieArea()
    rows = sorted(block.getRows(), key=lambda r: r.getBBox().yMin())
    site_w = rows[0].getSite().getWidth()
    # occupancy per row: list of (x0, x1)
    occ = {i: [] for i in range(len(rows))}

    def row_of(y: int) -> int | None:
        for i, r in enumerate(rows):
            if r.getBBox().yMin() == y:
                return i
        return None

    for inst in block.getInsts():
        if inst.isFixed():
            bb = inst.getBBox()
            for i, r in enumerate(rows):
                rb = r.getBBox()
                if bb.yMin() < rb.yMax() and bb.yMax() > rb.yMin():
                    occ[i].append((bb.xMin(), bb.xMax()))
    for b in block.getBlockages():
        bb = b.getBBox()
        for i, r in enumerate(rows):
            rb = r.getBBox()
            if bb.yMin() < rb.yMax() and bb.yMax() > rb.yMin():
                occ[i].append((bb.xMin(), bb.xMax()))

    def free(i: int, x0: int, x1: int) -> bool:
        rb = rows[i].getBBox()
        if x0 < rb.xMin() or x1 > rb.xMax():
            return False
        return all(x1 <= a or x0 >= b for a, b in occ[i])

    def snap(i: int, x: int) -> int:
        rb = rows[i].getBBox()
        return rb.xMin() + round((x - rb.xMin()) / site_w) * site_w

    diodes = []
    for inst in block.getInsts():
        if inst.getMaster().getName() != diode_cell:
            continue
        net = None
        for it in inst.getITerms():
            if it.getNet() is not None and it.getNet().getSigType() == "SIGNAL":
                net = it.getNet()
        if net is None or len(net.getBTerms()) == 0:
            continue
        bt = net.getBTerms()[0]
        bb = bt.getBBox()
        diodes.append(
            (
                inst,
                bt.getName(),
                (bb.xMin() + bb.xMax()) // 2,
                (bb.yMin() + bb.yMax()) // 2,
            )
        )

    moved, failed, dist = 0, [], 0
    for inst, pname, px, py in diodes:
        w = inst.getMaster().getWidth()
        d = {
            "W": px - die.xMin(),
            "E": die.xMax() - px,
            "S": py - die.yMin(),
            "N": die.yMax() - py,
        }
        edge = min(d, key=d.get)
        cand = []
        if edge in ("W", "E"):
            # row containing the pin, then neighbours; scan inward from the edge
            base = min(
                range(len(rows)),
                key=lambda i: abs(
                    (rows[i].getBBox().yMin() + rows[i].getBBox().yMax()) // 2 - py
                ),
            )
            for k in range(max_rows + 1):
                for i in sorted({base - k, base + k}):
                    if not 0 <= i < len(rows):
                        continue
                    rb = rows[i].getBBox()
                    xs = (
                        range(rb.xMin(), rb.xMax() - w + 1, site_w)
                        if edge == "W"
                        else range(rb.xMax() - w, rb.xMin() - 1, -site_w)
                    )
                    for x in xs:
                        if free(i, x, x + w):
                            cand.append(
                                (
                                    abs(x + w // 2 - px)
                                    + abs((rb.yMin() + rb.yMax()) // 2 - py),
                                    i,
                                    x,
                                )
                            )
                            break
                if cand:
                    break
        else:
            order = range(len(rows)) if edge == "S" else range(len(rows) - 1, -1, -1)
            for k, i in enumerate(order):
                if k > max_rows:
                    break
                rb = rows[i].getBBox()
                x0 = snap(i, px - w // 2)
                for s in range((rb.xMax() - rb.xMin()) // site_w):
                    hit = None
                    for x in (x0 - s * site_w, x0 + s * site_w):
                        if free(i, x, x + w):
                            hit = x
                            break
                    if hit is not None:
                        cand.append(
                            (
                                abs(hit + w // 2 - px)
                                + abs((rb.yMin() + rb.yMax()) // 2 - py),
                                i,
                                hit,
                            )
                        )
                        break
                if cand:
                    break
        if not cand:
            failed.append(pname)
            continue
        c, i, x = min(cand)
        inst.setOrient(rows[i].getOrient())
        inst.setLocation(x, rows[i].getBBox().yMin())
        inst.setPlacementStatus("FIRM")
        occ[i].append((x, x + w))
        moved += 1
        dist += c
    dbu = block.getDbUnitsPerMicron()
    info(
        f"fix_port_diodes: port diodes {len(diodes)}, moved+fixed {moved}, failed "
        f"{len(failed)} {failed[:10]}, avg pin-to-diode distance "
        f"{dist / max(moved, 1) / dbu:.2f} um"
    )
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
