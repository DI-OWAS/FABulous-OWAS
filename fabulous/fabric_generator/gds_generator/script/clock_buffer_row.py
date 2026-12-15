"""OpenDB script: move the clock buffers into the cell row under the clock pin track.

Run after global placement. With the clock pins on a top layer (FABulous.ClockPinLayer)
the clock spine runs as a straight line along the pin track; buffers placed further away
need drops on lower layers, which add capacitance to the clock spine. Each matching
instance keeps its x position (snapped to the site grid; shifted to the nearest free
position if fixed cells or an already moved buffer are in the way) and moves to the row
whose y range contains the clock pin centre (in supertiles with one clock port per row:
the pin of the clock port net the buffer's input is on). The instances are set FIRM, so
legalisation and placement optimisation keep them and legalise the other cells around
them.

--at-sink-centroid: the x position comes from the centroid of the pins the instance
drives (its flip-flops after global placement) instead of its own global placement x,
which the strip pins at the tile edges can pull away (fb_fish19 FLUT: leaf0 at x 244,
its flip-flops centred at x 165). Instances without driven pins (diodes) keep their x.
Sinks are not moved.

--row-offsets: spread the buffers over several rows (offsets from the strip row, used in
turn in x order), so buffers that switch together do not share one pair of supply rails.
Use even offsets: neighbouring rows share a rail. Diodes stay in the strip row.

--distinct-columns: no two instances moved under one strip share an x range, also in
different rows: a buffer stacked under another in the same column needs its drop through
the other one's pin column, and the detailed router left such drops open (NPU_SLICE with
backend-inserted leaves, whose groups all have their sink centroid in one column).

--at-output-pin: each instance goes next to the tile pin that its output net drives
instead (row of that pin's centre, against the pin's die edge). Used for the fishbone
row drivers in the west IO supertiles (one buffer per row, each at its own UserCLKo
pin).

--row-search N: if the target row has no free position, try the N rows nearest to
the target y (N_term_IO_W: its pin row is full of port antenna diodes).
"""

import fnmatch

import click
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb

from fabulous.fabric_generator.gds_generator.script.odb_protocol import OdbReaderLike

OUT_PINS = {"X", "Y", "Z", "Q"}


def _pin_centre(bterm):  # noqa: ANN001, ANN202
    for bp in bterm.getBPins():
        for b in bp.getBoxes():
            return (b.xMin() + b.xMax()) // 2, (b.yMin() + b.yMax()) // 2
    return None


def _row_at(rows, y):  # noqa: ANN001, ANN202
    return min(
        rows,
        key=lambda r: (
            0
            if r.getBBox().yMin() <= y < r.getBBox().yMax()
            else min(abs(r.getBBox().yMin() - y), abs(r.getBBox().yMax() - y))
        ),
    )


@click.option("--clock-port", "clock_ports", multiple=True, required=True)
@click.option(
    "--pattern",
    "patterns",
    multiple=True,
    required=True,
    help="Instance name glob of a clock buffer to move.",
)
@click.option(
    "--at-output-pin",
    is_flag=True,
    default=False,
    help="Place each buffer next to the pin its output net drives.",
)
@click.option(
    "--at-sink-centroid",
    is_flag=True,
    default=False,
    help="x from the centroid of the driven pins instead of the instance's own x.",
)
@click.option(
    "--row-offsets",
    default="0",
    help=(
        "Comma-separated row offsets from the strip row, used in turn for the buffers."
    ),
)
@click.option(
    "--distinct-columns",
    is_flag=True,
    default=False,
    help="Keep the instances moved under one strip in distinct x ranges.",
)
@click.option(
    "--row-search",
    type=int,
    default=0,
    help="Rows nearest to the target y to try when the target row is full.",
)
@click.option(
    "--gap-sites",
    type=int,
    default=4,
    help=(
        "Free sites between a moved buffer and its moved diodes (FIRM cells: DPL "
        "cannot shift them to make room for DPL_CELL_PADDING; use 2 x padding)."
    ),
)
@click.command()
@click_odb
def main(
    reader: OdbReaderLike,
    clock_ports: tuple[str, ...],
    patterns: tuple[str, ...],
    at_output_pin: bool,
    at_sink_centroid: bool,
    row_offsets: str,
    distinct_columns: bool,
    row_search: int,
    gap_sites: int,
) -> None:  # noqa: C901
    """Move the clock buffers into the cell row under the clock pin track."""
    block = reader.block
    dbu = block.getDbUnitsPerMicron()
    rows = list(block.getRows())
    die = block.getDieArea()

    y_pin = None
    y_by_net = {}  # clock port net -> its pin y (supertiles: one strip per row)
    if not at_output_pin:
        ys = []
        for port in clock_ports:
            bt = block.findBTerm(port)
            if bt is None:
                continue
            c = _pin_centre(bt)
            if c:
                ys.append(c[1])
                if bt.getNet() is not None:
                    y_by_net.setdefault(bt.getNet().getName(), (c[1], port))
        if not ys:
            raise SystemExit(f"clock_buffer_row: no pin shape for {clock_ports}")
        y_pin = ys[0]

    def _strip_y(inst):  # noqa: ANN001, ANN202
        """Pin y of the clock port net on the buffer input (else first clock port)."""
        for it in inst.getITerms():
            net = it.getNet()
            if it.isInputSignal() and net is not None and net.getName() in y_by_net:
                return y_by_net[net.getName()]
        return y_pin, clock_ports[0]

    fixed = []
    for inst in block.getInsts():
        if inst.isFixed():
            b = inst.getBBox()
            fixed.append((b.xMin(), b.xMax(), b.yMin(), b.yMax()))
    for blk in block.getBlockages():
        b = blk.getBBox()
        fixed.append((b.xMin(), b.xMax(), b.yMin(), b.yMax()))
    moved = []

    targets = [
        i
        for i in block.getInsts()
        if any(fnmatch.fnmatch(i.getName(), p) for p in patterns)
    ]
    if not targets:
        raise SystemExit(f"clock_buffer_row: no instance matches {list(patterns)}")
    if at_output_pin:
        plan = []
        for inst in targets:
            outs = [
                it
                for it in inst.getITerms()
                if it.getMTerm().getName() in OUT_PINS and it.getNet()
            ]
            if not outs:  # e.g. an antenna diode named after the buffer pin
                info(f"clock_buffer_row: {inst.getName()} has no output, skipped")
                continue
            pins = [bt for it in outs for bt in it.getNet().getBTerms()]
            centres = [c for c in (_pin_centre(bt) for bt in pins) if c]
            if not centres:
                raise SystemExit(
                    f"clock_buffer_row: {inst.getName()} drives no tile pin"
                )
            plan.append((inst, centres[0], pins[0].getName()))
    else:

        def _x_ref(inst):  # noqa: ANN001, ANN202
            if at_sink_centroid:
                xs = []
                for it in inst.getITerms():
                    if it.getMTerm().getName() in OUT_PINS and it.getNet():
                        for s_it in it.getNet().getITerms():
                            if s_it.getInst() != inst:
                                b = s_it.getInst().getBBox()
                                xs.append((b.xMin() + b.xMax()) // 2)
                if xs:
                    return sum(xs) // len(xs) - inst.getMaster().getWidth() // 2
            return inst.getLocation()[0]

        targets.sort(key=_x_ref)
        plan = [(inst, None, _x_ref(inst)) for inst in targets]

    offsets = [int(o) for o in row_offsets.split(",")]
    n_on_strip = {}  # strip -> buffers placed so far
    columns = {}  # strip -> x ranges of the instances moved under it
    for inst, pin_c, pin_name in plan:
        strip = None
        x_sink = None if pin_c else pin_name
        if not pin_c:
            pin_name = None
        if not pin_c:
            y_strip, strip = _strip_y(inst)
            if any(it.getMTerm().getName() in OUT_PINS for it in inst.getITerms()):
                n = n_on_strip.get(strip, 0)
                n_on_strip[strip] = n + 1
                y_strip += offsets[n % len(offsets)] * rows[0].getBBox().dy()
        y_target = pin_c[1] if pin_c else y_strip
        first = _row_at(rows, y_target)

        def _dist(r: object, y_target: int = y_target) -> int:
            return abs((r.getBBox().yMin() + r.getBBox().yMax()) // 2 - y_target)

        others = sorted((r for r in rows if r != first), key=_dist)
        x_new = None
        for row in [first, *others[:row_search]]:
            rb = row.getBBox()
            site_w = row.getSite().getWidth()
            x0 = rb.xMin()
            w = inst.getMaster().getWidth()
            if pin_c:
                # against the pin's die edge: east-edge pin -> right-aligned, west-edge
                # pin -> left-aligned
                east = pin_c[0] >= (die.xMin() + die.xMax()) // 2
                x_ref = rb.xMax() - w if east else x0
            else:
                x_ref = x_sink
            x_want = x0 + round((x_ref - x0) / site_w) * site_w
            span = (rb.xMax() - x0) // site_w + 1
            obstacles = [
                (a, b)
                for a, b, y0, y1 in fixed + moved
                if y0 < rb.yMax() and y1 > rb.yMin()
            ]
            if distinct_columns and strip is not None:
                obstacles += columns.get(strip, [])

            def free(x, obstacles=obstacles, w=w, x0=x0, rb=rb):  # noqa: ANN001, ANN202
                if x < x0 or x + w > rb.xMax():
                    return False
                return all(x + w <= a or x >= b for a, b in obstacles)

            for k in range(span):
                for x in (x_want + k * site_w, x_want - k * site_w):
                    if free(x):
                        x_new = x
                        break
                if x_new is not None:
                    break
            if x_new is not None:
                break
        if x_new is None:
            raise SystemExit(
                f"clock_buffer_row: no free position for {inst.getName()} in row "
                f"{first.getName()} or the {row_search} rows nearest to it"
            )
        old = inst.getLocation()
        inst.setOrient(row.getOrient())
        inst.setLocation(x_new, rb.yMin())
        inst.setPlacementStatus("FIRM")
        moved.append((x_new, x_new + w, rb.yMin(), rb.yMax()))
        if strip is not None:
            columns.setdefault(strip, []).append((x_new, x_new + w))
        to = f" at pin {pin_name}" if pin_name else f" under {strip}"
        info(
            f"clock_buffer_row: {inst.getName()} ({old[0] / dbu:.2f}, "
            f"{old[1] / dbu:.2f}) -> ({x_new / dbu:.2f}, {rb.yMin() / dbu:.2f}){to} "
            "FIRM"
        )
        if pin_c:
            # Antenna diodes on the buffer's nets were placed next to its old position;
            # left there, the moved output net detours to them (fb_fish8: up to 268 um).
            # Put them beside the buffer.
            for it in inst.getITerms():
                net = it.getNet()
                if net is None or net.getSigType() in ("POWER", "GROUND"):
                    continue
                for dit in net.getITerms():
                    d = dit.getInst()
                    if "antenna" not in d.getMaster().getName() or d.isFixed():
                        continue
                    dw = d.getMaster().getWidth()
                    g = gap_sites * site_w
                    obst = [
                        (a, b)
                        for a, b, y0, y1 in fixed
                        if y0 < rb.yMax() and y1 > rb.yMin()
                    ]
                    obst += [
                        (a - g, b + g)
                        for a, b, y0, y1 in moved
                        if y0 < rb.yMax() and y1 > rb.yMin()
                    ]
                    x_d = None
                    for k in range(span):
                        for x in (
                            x_new - g - dw - k * site_w,
                            x_new + w + g + k * site_w,
                        ):
                            if (
                                x0 <= x
                                and x + dw <= rb.xMax()
                                and all(x + dw <= a or x >= b for a, b in obst)
                            ):
                                x_d = x
                                break
                        if x_d is not None:
                            break
                    if x_d is None:
                        continue
                    dold = d.getLocation()
                    d.setOrient(row.getOrient())
                    d.setLocation(x_d, rb.yMin())
                    d.setPlacementStatus("FIRM")
                    moved.append((x_d, x_d + dw, rb.yMin(), rb.yMax()))
                    info(
                        f"clock_buffer_row: diode {d.getName()} ({dold[0] / dbu:.2f}, "
                        f"{dold[1] / dbu:.2f}) -> ({x_d / dbu:.2f}, "
                        f"{rb.yMin() / dbu:.2f}) FIRM"
                    )


if __name__ == "__main__":
    main()
