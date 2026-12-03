"""OpenDB script: widen the fabric-level clock trunk with a strap on the same net.

Fishbone clock: the eFPGA-level UserCLK net runs as one long wire (the trunk) beside the
west IO column and taps every row driver. Its resistance sets most of the remaining skew
between rows (fb_fish20: Metal4 0.6 um x 3757 um, 645 ohm; a what-if with R x0.075 gave
all registers ~64 ps instead of ~189 ps). The router cannot draw a wide trunk with
narrow taps to the tile pins (a non-default rule applies to the whole net), so after
detailed routing this script adds one wide rectangle on the trunk layer over the longest
straight run of the net, as a patch (RECT) on the net's own regular wiring (merged
geometry).

The strap keeps the trunk's edge on the side of the tiles and grows towards the die
edge, up to the requested width, staying clear of every other shape on the layer (other
nets' wires and special wires, instance obstructions and pins) by the layer spacing plus
a margin. It fails rather than shrink below half the requested width.

The router connects the clock pin's wire to the trunk with a single via, which then
carries the whole fabric clock and delays every row except the pin's own (20 ohm in
front of the trunk capacitance). Where a wire of the net on the layer below crosses
under the strap, the script adds a row of the same via, one every --via-pitch um.

Run after detailed routing of the stitched fabric (macro-only, no std cells).
"""

import click
import odb
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb

from fabulous.fabric_generator.gds_generator.script.odb_protocol import OdbReaderLike


def _segments(wire, layer_name):  # noqa: ANN001, ANN202
    """Straight vertical segments of a wire on one layer: (x, y0, y1, width)."""
    dec = odb.dbWireDecoder()
    dec.begin(wire)
    segs, prev = [], None
    while True:
        op = dec.next()
        if op == odb.dbWireDecoder.END_DECODE:
            break
        if op in (odb.dbWireDecoder.POINT, odb.dbWireDecoder.POINT_EXT):
            pt = dec.getPoint()
            layer = dec.getLayer()
            if (
                prev is not None
                and layer.getName() == layer_name
                and prev[0] == pt[0]
                and prev[1] != pt[1]
            ):
                segs.append((pt[0], min(prev[1], pt[1]), max(prev[1], pt[1])))
            prev = (pt[0], pt[1])
        elif op in (
            odb.dbWireDecoder.PATH,
            odb.dbWireDecoder.JUNCTION,
            odb.dbWireDecoder.SHORT,
            odb.dbWireDecoder.VWIRE,
        ):
            prev = None
    return segs


def _shapes(wire, layer_name, half):  # noqa: ANN001, ANN202
    """Rectangles of a wire on one layer: segments (default width) and via pads."""
    dec = odb.dbWireDecoder()
    dec.begin(wire)
    rects, prev = [], None
    while True:
        op = dec.next()
        if op == odb.dbWireDecoder.END_DECODE:
            break
        if op in (odb.dbWireDecoder.POINT, odb.dbWireDecoder.POINT_EXT):
            pt = dec.getPoint()
            if prev is not None and dec.getLayer().getName() == layer_name:
                x0, x1 = sorted((prev[0], pt[0]))
                y0, y1 = sorted((prev[1], pt[1]))
                rects.append((x0 - half, y0 - half, x1 + half, y1 + half))
            prev = (pt[0], pt[1])
        elif (
            op in (odb.dbWireDecoder.VIA, odb.dbWireDecoder.TECH_VIA)
            and prev is not None
        ):
            via = dec.getVia() if op == odb.dbWireDecoder.VIA else dec.getTechVia()
            for b in via.getBoxes():
                if b.getTechLayer() and b.getTechLayer().getName() == layer_name:
                    rects.append(
                        (
                            b.xMin() + prev[0],
                            b.yMin() + prev[1],
                            b.xMax() + prev[0],
                            b.yMax() + prev[1],
                        )
                    )
        elif op in (
            odb.dbWireDecoder.PATH,
            odb.dbWireDecoder.JUNCTION,
            odb.dbWireDecoder.SHORT,
            odb.dbWireDecoder.VWIRE,
        ):
            prev = None
    return rects


def _net_vias(wire, layer_name):  # noqa: ANN001, ANN202
    """Tech vias of a wire that reach a layer: (via, x, y)."""
    dec = odb.dbWireDecoder()
    dec.begin(wire)
    vias, prev = [], None
    while True:
        op = dec.next()
        if op == odb.dbWireDecoder.END_DECODE:
            break
        if op in (odb.dbWireDecoder.POINT, odb.dbWireDecoder.POINT_EXT):
            prev = tuple(dec.getPoint()[:2])
        elif op == odb.dbWireDecoder.TECH_VIA and prev is not None:
            via = dec.getTechVia()
            if layer_name in (
                via.getTopLayer().getName(),
                via.getBottomLayer().getName(),
            ):
                vias.append((via, *prev))
    return vias


def _crossing_vias(wire, layer, xl, xr, y0, y1, pitch):  # noqa: ANN001, ANN202, PLR0913
    """Via positions of the net's wires under the strap on the layer below."""
    vias = [
        v
        for v in _net_vias(wire, layer.getName())
        if v[0].getTopLayer().getName() == layer.getName()
    ]
    if not vias:
        return None, []
    via = vias[0][0]
    below = via.getBottomLayer().getName()
    px = max(b.xMax() for b in via.getBoxes())
    taken = [(x, y) for _, x, y in vias]
    new = []
    dec = odb.dbWireDecoder()
    dec.begin(wire)
    prev = None
    while True:
        op = dec.next()
        if op == odb.dbWireDecoder.END_DECODE:
            break
        if op in (odb.dbWireDecoder.POINT, odb.dbWireDecoder.POINT_EXT):
            pt = tuple(dec.getPoint()[:2])
            if (
                prev is not None
                and dec.getLayer().getName() == below
                and prev[1] == pt[1]
                and y0 <= pt[1] <= y1
            ):
                a, b = (
                    max(min(prev[0], pt[0]), xl) + px,
                    min(max(prev[0], pt[0]), xr) - px,
                )
                for k in range((b - a) // pitch + 1 if b - a >= 2 * pitch else 0):
                    x = b - k * pitch
                    if all(
                        abs(x - tx) >= pitch or abs(pt[1] - ty) >= pitch
                        for tx, ty in taken
                    ):
                        new.append((x, pt[1]))
                        taken.append((x, pt[1]))
            prev = pt
        elif op in (
            odb.dbWireDecoder.PATH,
            odb.dbWireDecoder.JUNCTION,
            odb.dbWireDecoder.SHORT,
            odb.dbWireDecoder.VWIRE,
        ):
            prev = None
    return via, new


@click.option("--net", "net_name", default="UserCLK", show_default=True)
@click.option("--layer", "layer_name", default="Metal4", show_default=True)
@click.option("--width", type=float, required=True, help="Strap width in um.")
@click.option(
    "--margin",
    type=float,
    default=0.4,
    show_default=True,
    help=(
        "Extra clearance (um) to other shapes on the layer, on top of the layer "
        "spacing."
    ),
)
@click.option(
    "--via-pitch",
    type=float,
    default=0.48,
    show_default=True,
    help=(
        "Pitch (um) of the via row where the net's wires cross under the strap (0: no "
        "row)."
    ),
)
@click.command()
@click_odb
def main(
    reader: OdbReaderLike,
    net_name: str,
    layer_name: str,
    width: float,
    margin: float,
    via_pitch: float,
) -> None:  # noqa: PLR0913
    """Widen the fabric-level clock trunk with a strap on the same net."""
    block = reader.block
    tech = reader.db.getTech()
    dbu = block.getDbUnitsPerMicron()
    layer = tech.findLayer(layer_name)
    net = block.findNet(net_name)
    if net is None or net.getWire() is None:
        raise SystemExit(f"clock_trunk_strap: net {net_name} has no wire")
    segs = _segments(net.getWire(), layer_name)
    if not segs:
        raise SystemExit(
            f"clock_trunk_strap: {net_name} has no vertical {layer_name} segment"
        )
    # the trunk = the x with the longest total vertical run
    by_x = {}
    for x, y0, y1 in segs:
        by_x.setdefault(x, []).append((y0, y1))
    x_c, runs = max(by_x.items(), key=lambda kv: sum(b - a for a, b in kv[1]))
    y0, y1 = min(a for a, _ in runs), max(b for _, b in runs)
    die = block.getDieArea()
    # which side are the tiles on: the trunk grows away from the nearest instance edge
    insts = [i.getBBox() for i in block.getInsts()]
    east = min((b.xMin() for b in insts if b.xMin() >= x_c), default=die.xMax())
    west = max((b.xMax() for b in insts if b.xMax() <= x_c), default=die.xMin())
    grow_west = (x_c - west) > (east - x_c)
    half = layer.getWidth() // 2
    w = round(width * dbu)
    space = layer.getSpacing() + round(margin * dbu)
    if grow_west:
        xr = x_c + half
        xl = xr - w
    else:
        xl = x_c - half
        xr = xl + w
    # obstacles on the layer: other nets' wires and special wires, instance
    # obstructions/pins
    obst = []
    for n in block.getNets():
        if n.getName() == net_name:
            continue
        for sw in n.getSWires():
            for b in sw.getWires():
                if b.getTechLayer() and b.getTechLayer().getName() == layer_name:
                    obst.append((b.xMin(), b.yMin(), b.xMax(), b.yMax()))
        if n.getWire():
            obst.extend(_shapes(n.getWire(), layer_name, half))
    for inst in block.getInsts():
        if inst.getOrient() != "R0":
            # rotated/mirrored instance: its whole box counts (conservative)
            bb = inst.getBBox()
            obst.append((bb.xMin(), bb.yMin(), bb.xMax(), bb.yMax()))
            continue
        ox, oy = inst.getOrigin()
        for ob in inst.getMaster().getObstructions():
            if ob.getTechLayer() and ob.getTechLayer().getName() == layer_name:
                obst.append(
                    (ob.xMin() + ox, ob.yMin() + oy, ob.xMax() + ox, ob.yMax() + oy)
                )
        for it in inst.getITerms():
            if it.getNet() is not None and it.getNet().getName() == net_name:
                continue
            for mpin in it.getMTerm().getMPins():
                for g in mpin.getGeometry():
                    if g.getTechLayer() and g.getTechLayer().getName() == layer_name:
                        obst.append(
                            (g.xMin() + ox, g.yMin() + oy, g.xMax() + ox, g.yMax() + oy)
                        )
    for bt in block.getBTerms():
        if bt.getNet() is not None and bt.getNet().getName() == net_name:
            continue
        for bp in bt.getBPins():
            for b in bp.getBoxes():
                if b.getTechLayer() and b.getTechLayer().getName() == layer_name:
                    obst.append((b.xMin(), b.yMin(), b.xMax(), b.yMax()))
    for a, b, c, d in obst:
        if b < y1 + space and d > y0 - space:  # overlaps the strap's y range
            if grow_west and c <= x_c - half and c + space > xl:
                xl = c + space
            if not grow_west and a >= x_c + half and a - space < xr:
                xr = a - space
    xl = max(xl, die.xMin() + space)
    xr = min(xr, die.xMax() - space)
    got = (xr - xl) / dbu
    if got < width / 2:
        raise SystemExit(
            f"clock_trunk_strap: only {got:.2f} um free for the strap (asked {width})"
        )
    # Regular wiring of the net, as a patch (DEF "NEW layer ( x y ) RECT ( ... )", like
    # the router's own min-area patches): special wiring of a non-special net is not
    # written to the DEF, so the stream-outs never saw it (fb_fish20t first try: strap
    # missing in the GDS).
    tmp = odb.dbNet.create(block, "_fabulous_trunk_strap")
    enc = odb.dbWireEncoder()
    enc.begin(odb.dbWire.create(tmp))
    enc.newPath(layer, "ROUTED")
    enc.addPoint(x_c, y0)
    enc.addRect(xl - x_c, 0, xr - x_c, y1 - y0)
    via, row = None, []
    if via_pitch > 0:
        via, row = _crossing_vias(
            net.getWire(), layer, xl, xr, y0, y1, round(via_pitch * dbu)
        )
    for x, y in row:
        enc.newPath(via.getBottomLayer(), "ROUTED")
        enc.addPoint(x, y)
        enc.addTechVia(via)
    enc.end()
    net.getWire().append(tmp.getWire())
    odb.dbNet.destroy(tmp)
    info(
        f"clock_trunk_strap: {net_name} trunk at x {x_c / dbu:.2f}, y "
        f"{y0 / dbu:.2f}-{y1 / dbu:.2f}: {layer_name} strap x "
        f"{xl / dbu:.2f}-{xr / dbu:.2f} ({got:.2f} um wide, "
        f"{'west' if grow_west else 'east'} of the trunk edge), {len(obst)} obstacles "
        "on the layer checked"
    )
    info(
        f"clock_trunk_strap: {len(row)} extra vias {via.getName() if via else '-'} "
        f"under the strap at {[(x / dbu, y / dbu) for x, y in row]}"
    )


if __name__ == "__main__":
    main()
