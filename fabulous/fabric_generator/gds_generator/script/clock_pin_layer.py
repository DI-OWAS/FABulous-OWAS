"""OpenDB script to move pins (the clock pins) to another routing layer.

The pin keeps its die edge. Its centre goes to the track of the new layer nearest
to the old centre that keeps the layer spacing (plus a clearance) to every
obstruction given on that layer.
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
@click.option("--obstruction", "obstructions", multiple=True, type=str,
              help="x1,y1,x2,y2 in um on the target layer.")
@click.option("--clearance", type=float, default=0.0)
@click.command()
@click_odb
def clock_pin_layer(
    reader: Any,  # noqa: ANN401
    layer_name: str,
    pins: tuple[str, ...],
    obstructions: tuple[str, ...],
    clearance: float,
) -> None:
    """Move the given pins to `layer_name`."""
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

    for name in pins:
        bterm = block.findBTerm(name)
        if bterm is None:
            info(f"Pin {name} not found, skipping")
            continue
        bpins = list(bterm.getBPins())
        boxes = [b for bp in bpins for b in bp.getBoxes()]
        if not boxes:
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

        def clear(c: int) -> bool:
            lo, hi = c - half - spacing, c + half + spacing
            for x1, y1, x2, y2 in obs:
                a, b = (y1, y2) if horizontal_layer else (x1, x2)
                if lo < b and a < hi:
                    return False
            return True

        old = cy if horizontal_layer else cx
        candidates = sorted(tracks, key=lambda t: abs(t - old))
        new = next((t for t in candidates if clear(t)), None)
        if new is None:
            raise click.ClickException(f"{name}: no free track on {layer_name}")

        for bp in bpins:
            odb.dbBPin.destroy(bp)
        bp = odb.dbBPin.create(bterm)
        if on_vertical_edge:
            x1 = die.xMin() if at_low_edge else die.xMax() - length
            odb.dbBox.create(bp, layer, x1, new - half, x1 + length, new + half)
        else:
            y1 = die.yMin() if at_low_edge else die.yMax() - length
            odb.dbBox.create(bp, layer, new - half, y1, new + half, y1 + length)
        bp.setPlacementStatus("FIRM")
        info(
            f"{name}: {old_layer} at {old / dbu:.3f} -> "
            f"{layer_name} at {new / dbu:.3f} um"
        )


if __name__ == "__main__":
    clock_pin_layer()
