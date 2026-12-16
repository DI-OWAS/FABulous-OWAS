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

--at-input-pin: the same, next to the tile pin on the instance's input net instead (row
driver at its row UserCLK input pin: the pin net stays short, the buffer drives the wire
across the tile).

--row-search N: if the target row has no free position, try the N rows nearest to
the target y (N_term_IO_W: its pin row is full of port antenna diodes).

--power-clearance UM --min-layer LAYER: the x range of the instance's strip pin, widened
by UM, stays the layer spacing away from the power and ground wires on the vertical
routing layers from LAYER up to below the strip layer. The drop to the pin is fenced to
that column and shorted to a power stripe in it (NPU_SLICE: leaf pin beside a Metal4
VPWR stripe).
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


def _pin_layer(bterm):  # noqa: ANN001, ANN202
    for bp in bterm.getBPins():
        for b in bp.getBoxes():
            return b.getTechLayer()
    return None


def _power_wires(block, min_layer, strip_layer):  # noqa: ANN001, ANN202
    """Return (x0, x1, y0, y1) of the power/ground wires on the drop layers.

    The drop layers are the vertical routing layers from MIN_LAYER up to below the
    strip layer. Each wire is widened by its layer spacing.
    """
    tech = block.getTech()
    lo = tech.findLayer(min_layer)
    if lo is None:
        raise SystemExit(f"clock_buffer_row: layer {min_layer} not found")
    layers = {
        layer.getName(): layer.getSpacing()
        for layer in tech.getLayers()
        if layer.getType() == "ROUTING"
        and layer.getDirection() == "VERTICAL"
        and lo.getRoutingLevel()
        <= layer.getRoutingLevel()
        < strip_layer.getRoutingLevel()
    }
    wires = []
    for net in block.getNets():
        if net.getSigType() not in ("POWER", "GROUND"):
            continue
        for sw in net.getSWires():
            for w in sw.getWires():
                if w.isVia() or w.getTechLayer().getName() not in layers:
                    continue
                sp = layers[w.getTechLayer().getName()]
                wires.append((w.xMin() - sp, w.xMax() + sp, w.yMin(), w.yMax()))
    return wires


def _strip_pin_x(inst, strip_nets, orient):  # noqa: ANN001, ANN202
    """Return the x range of the pin on a strip net, relative to the origin, or None."""
    w = inst.getMaster().getWidth()
    for it in inst.getITerms():
        if it.getNet() is None or it.getNet().getName() not in strip_nets:
            continue
        b = it.getMTerm().getBBox()
        if orient in ("R0", "MX"):
            return b.xMin(), b.xMax()
        if orient in ("MY", "R180"):
            return w - b.xMax(), w - b.xMin()
        raise SystemExit(f"clock_buffer_row: row orientation {orient} not supported")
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
    "--at-input-pin",
    is_flag=True,
    default=False,
    help="Place each buffer next to the pin on its input net.",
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
    "--power-clearance",
    type=float,
    default=None,
    help="Keep the strip pin column, widened by this (um), off power wires.",
)
@click.option(
    "--min-layer",
    default=None,
    help="Lowest routing layer of the drops (with --power-clearance).",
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
    at_input_pin: bool,
    at_sink_centroid: bool,
    row_offsets: str,
    distinct_columns: bool,
    row_search: int,
    power_clearance: float,
    min_layer: str,
    gap_sites: int,
) -> None:  # noqa: C901
    """Move the clock buffers into the cell row under the clock pin track."""
    block = reader.block
    dbu = block.getDbUnitsPerMicron()
    rows = list(block.getRows())
    die = block.getDieArea()

    if at_output_pin and at_input_pin:
        raise SystemExit(
            "clock_buffer_row: --at-output-pin and --at-input-pin exclude each other"
        )
    at_pin = at_output_pin or at_input_pin
    y_pin = None
    y_by_net = {}  # clock port net -> its pin y (supertiles: one strip per row)
    if not at_pin:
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

    power = []
    if power_clearance is not None:
        if at_pin or min_layer is None:
            raise SystemExit(
                "clock_buffer_row: --power-clearance needs --min-layer, "
                "not --at-output-pin or --at-input-pin"
            )
        strip_layer = _pin_layer(block.findBTerm(y_by_net[next(iter(y_by_net))][1]))
        power = _power_wires(block, min_layer, strip_layer)
        clearance = round(power_clearance * dbu)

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
    if at_pin:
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
            terms = outs
            if at_input_pin:
                terms = [
                    it for it in inst.getITerms() if it.isInputSignal() and it.getNet()
                ]
            pins = [bt for it in terms for bt in it.getNet().getBTerms()]
            centres = [c for c in (_pin_centre(bt) for bt in pins) if c]
            if not centres:
                side = "input" if at_input_pin else "output"
                raise SystemExit(
                    f"clock_buffer_row: {inst.getName()} has no tile pin "
                    f"on its {side} net"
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
            pin_x = _strip_pin_x(inst, y_by_net, row.getOrient()) if power else None
            power_cols = []
            if pin_x is not None:
                # wires crossed by the drop between the row and the strip
                ya, yb = min(rb.yMin(), y_strip), max(rb.yMax(), y_strip)
                power_cols = [(a, b) for a, b, y0, y1 in power if y0 < yb and y1 > ya]

            def free(
                x: int,
                obstacles: list[tuple[int, int]] = obstacles,
                w: int = w,
                x0: int = x0,
                rb: object = rb,
                pin_x: tuple[int, int] | None = pin_x,
                power_cols: list[tuple[int, int]] = power_cols,
            ) -> bool:
                if x < x0 or x + w > rb.xMax():
                    return False
                if pin_x is not None and not all(
                    x + pin_x[1] + clearance <= a or x + pin_x[0] - clearance >= b
                    for a, b in power_cols
                ):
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
