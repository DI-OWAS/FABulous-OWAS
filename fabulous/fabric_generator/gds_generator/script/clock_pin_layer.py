"""OpenDB script to move pins (the clock pins) to another routing layer.

The pin keeps its die edge. Its centre goes to the track of the new layer nearest
to the old centre that keeps the layer spacing (plus a clearance) to every
obstruction given on that layer.

--align PIN=REF (after the moves): PIN keeps its layer and edge and goes to the track
nearest to REF's centre, clear of the obstructions and other pins on its layer (e.g. a
row clock input level with its row's strip pin, so the row driver drives it straight).
"""

from typing import Any

import click
import odb
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb


def _track_positions(block: Any, layer: Any, horizontal: bool) -> list[int]:  # noqa: ANN401
    """Return the track centre coordinates of `layer` across the routed axis."""
    for grid in block.getTrackGrids():
        if grid.getTechLayer().getName() != layer.getName():
            continue
        return list(grid.getGridY() if horizontal else grid.getGridX())
    raise click.ClickException(f"No track grid for layer {layer.getName()}")


@click.option("--layer", "layer_name", required=True, type=str)
@click.option("--pin", "pins", multiple=True, type=str)
@click.option(
    "--obstruction",
    "obstructions",
    multiple=True,
    type=str,
    help="x1,y1,x2,y2 in um on the target layer.",
)
@click.option("--clearance", type=float, default=0.0)
@click.option(
    "--row-pitch",
    "row_pitch",
    type=float,
    default=0.0,
    help="Fabric row pitch in um (supertiles): snap every pin in its own row, using "
    "row 0's tracks shifted by the row, so all rows get a single tile's offset.",
)
@click.option(
    "--align",
    "aligns",
    multiple=True,
    type=str,
    help="PIN=REF: move PIN on its own layer to the track nearest REF's centre.",
)
@click.option(
    "--skip-missing",
    is_flag=True,
    help="Skip a --pin the design lacks (default pin list) instead of failing.",
)
@click.command()
@click_odb
def clock_pin_layer(
    reader: Any,  # noqa: ANN401
    layer_name: str,
    pins: tuple[str, ...],
    obstructions: tuple[str, ...],
    clearance: float,
    row_pitch: float,
    aligns: tuple[str, ...],
    skip_missing: bool,
) -> None:
    """Move the given pins to `layer_name`, then align the `aligns` pins."""
    block = reader.block
    tech = reader.db.getTech()
    dbu = block.getDbUnitsPerMicron()
    layer = tech.findLayer(layer_name)
    if layer is None:
        raise click.ClickException(f"Layer {layer_name} not found")
    die = block.getDieArea()
    width = layer.getWidth()
    spacing = layer.getSpacing() + round(clearance * dbu)
    obs = [[round(float(v) * dbu) for v in o.split(",")] for o in obstructions]
    # The flow adds thin keep-out strips just outside the die edges. The one at the
    # pin's own edge always touches the pin; the two edges parallel to the pin's track
    # are checked in clear() instead (track spacing to the die edge).
    inside = [
        o
        for o in obs
        if o[0] < die.xMax()
        and o[2] > die.xMin()
        and o[1] < die.yMax()
        and o[3] > die.yMin()
    ]

    for name in pins:
        bterm = block.findBTerm(name)
        if bterm is None:
            if not skip_missing:
                raise click.ClickException(f"Pin {name} not found")
            info(f"Pin {name} not found, skipping")
            continue
        bpins = list(bterm.getBPins())
        boxes = [b for bp in bpins for b in bp.getBoxes()]
        if not boxes:
            if not skip_missing:
                raise click.ClickException(f"Pin {name} has no shape")
            info(f"Pin {name} has no shape, skipping")
            continue
        # Copy everything needed from the old shape: it is freed with its pin below.
        box = boxes[0]
        cx = (box.xMin() + box.xMax()) // 2
        cy = (box.yMin() + box.yMax()) // 2
        at_low_edge = box.xMin() <= die.xMin() or box.yMin() <= die.yMin()
        on_vertical_edge = box.xMin() <= die.xMin() or box.xMax() >= die.xMax()
        old_layer = box.getTechLayer().getName()
        length = max(box.getDX(), box.getDY(), 2 * width)
        horizontal_layer = layer.getDirection() == "HORIZONTAL"
        if on_vertical_edge != horizontal_layer:
            raise click.ClickException(
                f"{name}: a pin on a {'W/E' if on_vertical_edge else 'N/S'} edge "
                f"needs a {'horizontal' if on_vertical_edge else 'vertical'} layer"
            )
        tracks = _track_positions(block, layer, horizontal_layer)
        half = width // 2

        # Pin extent along the edge-normal axis; the across-track extent follows c.
        if on_vertical_edge:
            n_lo = die.xMin() if at_low_edge else die.xMax() - length
        else:
            n_lo = die.yMin() if at_low_edge else die.yMax() - length
        n_hi = n_lo + length

        a_lo, a_hi = (
            (die.yMin(), die.yMax()) if horizontal_layer else (die.xMin(), die.xMax())
        )

        def clear(
            c: int,
            half: int = half,
            a_lo: int = a_lo,
            a_hi: int = a_hi,
            n_lo: int = n_lo,
            n_hi: int = n_hi,
            horizontal_layer: bool = horizontal_layer,
        ) -> bool:
            t_lo, t_hi = c - half - spacing, c + half + spacing
            # spacing to the keep-out strip along the parallel die edge: a pin on the
            # first track cannot be reached without a spacing violation
            if t_lo < a_lo or t_hi > a_hi:
                return False
            m_lo, m_hi = n_lo - spacing, n_hi + spacing
            for x1, y1, x2, y2 in inside:
                tx1, tx2, nx1, nx2 = (
                    (y1, y2, x1, x2) if horizontal_layer else (x1, x2, y1, y2)
                )
                if t_lo < tx2 and tx1 < t_hi and m_lo < nx2 and nx1 < m_hi:
                    return False
            return True

        old = cy if horizontal_layer else cx
        if row_pitch > 0:
            # the track pitch need not divide the row pitch, so abutted pins of other
            # rows would miss each other: use row 0's tracks shifted by whole rows (pins
            # of upper rows may then sit off this tile's own track grid)
            p = round(row_pitch * dbu)
            o = die.yMin() if horizontal_layer else die.xMin()
            row = (old - o) // p
            tracks = [o + row * p + (t - o) for t in tracks if o <= t < o + p]
        candidates = sorted(tracks, key=lambda t: abs(t - old))
        new = next((t for t in candidates if clear(t)), None)
        if new is None:
            raise click.ClickException(f"{name}: no free track on {layer_name}")

        for bp in bpins:
            odb.dbBPin.destroy(bp)
        bp = odb.dbBPin.create(bterm)
        if on_vertical_edge:
            moved = [n_lo, new - half, n_hi, new + half]
        else:
            moved = [new - half, n_lo, new + half, n_hi]
        odb.dbBox.create(bp, layer, *moved)
        # the next pins keep the layer spacing to this one
        inside.append(moved)
        bp.setPlacementStatus("FIRM")
        info(
            f"{name}: {old_layer} at {old / dbu:.3f} -> "
            f"{layer_name} at {new / dbu:.3f} um"
        )

    for spec in aligns:
        _align_pin(block, spec, round(clearance * dbu))


def _first_box(block: Any, name: str) -> Any:  # noqa: ANN401
    """Return the first pin shape of `name`; fail if the pin or its shape is missing."""
    bterm = block.findBTerm(name)
    if bterm is None:
        raise click.ClickException(f"Pin {name} not found")
    for bp in bterm.getBPins():
        for b in bp.getBoxes():
            return b
    raise click.ClickException(f"Pin {name} has no shape")


def _align_pin(block: Any, spec: str, clearance: int) -> None:  # noqa: ANN401
    """Move PIN of `spec` (PIN=REF) on its layer and edge to the track nearest REF."""
    name, sep, ref = spec.partition("=")
    if not sep or not name or not ref:
        raise click.ClickException(f"--align {spec}: expected PIN=REF")
    dbu = block.getDbUnitsPerMicron()
    die = block.getDieArea()
    box = _first_box(block, name)
    rbox = _first_box(block, ref)
    layer = box.getTechLayer()
    horizontal = layer.getDirection() == "HORIZONTAL"
    on_vertical_edge = box.xMin() <= die.xMin() or box.xMax() >= die.xMax()
    if on_vertical_edge != horizontal:
        raise click.ClickException(
            f"{name}: layer {layer.getName()} does not run off its edge"
        )
    half = layer.getWidth() // 2
    spacing = layer.getSpacing() + clearance
    # pin extent along the edge normal stays as placed
    n_lo, n_hi = (box.xMin(), box.xMax()) if horizontal else (box.yMin(), box.yMax())
    a_lo, a_hi = (die.yMin(), die.yMax()) if horizontal else (die.xMin(), die.xMax())
    old = (
        (box.yMin() + box.yMax()) // 2 if horizontal else (box.xMin() + box.xMax()) // 2
    )
    target = (
        (rbox.yMin() + rbox.yMax()) // 2
        if horizontal
        else (rbox.xMin() + rbox.xMax()) // 2
    )

    # (x1, y1, x2, y2) on the pin's layer inside the die: obstructions, other pins
    blockers = []
    for ob in block.getObstructions():
        b = ob.getBBox()
        if b.getTechLayer().getName() == layer.getName():
            blockers.append((b.xMin(), b.yMin(), b.xMax(), b.yMax()))
    for bt in block.getBTerms():
        if bt.getName() == name:
            continue
        for bp in bt.getBPins():
            for b in bp.getBoxes():
                if b.getTechLayer().getName() == layer.getName():
                    blockers.append((b.xMin(), b.yMin(), b.xMax(), b.yMax()))
    blockers = [
        o
        for o in blockers
        if o[0] < die.xMax()
        and o[2] > die.xMin()
        and o[1] < die.yMax()
        and o[3] > die.yMin()
    ]

    def clear(c: int) -> bool:
        t_lo, t_hi = c - half - spacing, c + half + spacing
        if t_lo < a_lo or t_hi > a_hi:
            return False
        m_lo, m_hi = n_lo - spacing, n_hi + spacing
        for x1, y1, x2, y2 in blockers:
            tx1, tx2, nx1, nx2 = (y1, y2, x1, x2) if horizontal else (x1, x2, y1, y2)
            if t_lo < tx2 and tx1 < t_hi and m_lo < nx2 and nx1 < m_hi:
                return False
        return True

    tracks = sorted(
        _track_positions(block, layer, horizontal), key=lambda t: abs(t - target)
    )
    new = next((t for t in tracks if clear(t)), None)
    if new is None:
        raise click.ClickException(
            f"{name}: no free track on {layer.getName()} near {ref}"
        )
    bterm = block.findBTerm(name)
    for bp in list(bterm.getBPins()):
        odb.dbBPin.destroy(bp)
    bp = odb.dbBPin.create(bterm)
    if horizontal:
        odb.dbBox.create(bp, layer, n_lo, new - half, n_hi, new + half)
    else:
        odb.dbBox.create(bp, layer, new - half, n_lo, new + half, n_hi)
    bp.setPlacementStatus("FIRM")
    info(
        f"{name}: {layer.getName()} at {old / dbu:.3f} -> {new / dbu:.3f} um "
        f"(aligned to {ref} at {target / dbu:.3f})"
    )


if __name__ == "__main__":
    clock_pin_layer()
