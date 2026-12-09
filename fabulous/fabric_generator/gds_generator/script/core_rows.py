"""OpenDB script: rebuild the cell rows and the core area from an exact core box.

`initialize_floorplan` snaps the core's lower-left corner to whole rows (IFP-0028), so a
core edge between two row positions (e.g. 1.68 um = 4 tracks of 0.42) cannot be set with
CORE_AREA or the margin variables. This script destroys the floorplan rows and creates
them again from the given box: as many full rows as fit from the box's lower edge, as
many sites as fit from its left edge, orientations alternating from R0 like the
floorplan. The core area is set to the rows' bounding box and written as the
design__core__bbox metric (OpenROAD metrics JSON), which later steps (tile PDN stripe
offsets) read.
"""

import click
import odb
import utl
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb

from fabulous.fabric_generator.gds_generator.script.odb_protocol import OdbReaderLike


@click.option(
    "--core-area",
    required=True,
    help="Core box 'x0 y0 x1 y1' in microns; rows fill it from the lower-left corner.",
)
@click.command()
@click_odb
def main(
    reader: OdbReaderLike,
    core_area: str,
) -> None:
    """Rebuild the cell rows and the core area from an exact core box."""
    block = reader.block
    dbu = block.getDbUnitsPerMicron()
    grid = reader.db.getTech().getManufacturingGrid() or 1
    x0, y0, x1, y1 = (round(float(v) * dbu) for v in core_area.split())
    for v in (x0, y0, x1, y1):
        if v % grid:
            raise SystemExit(f"core_rows: {v / dbu} um is off the manufacturing grid")
    die = block.getDieArea()
    if x0 < die.xMin() or y0 < die.yMin() or x1 > die.xMax() or y1 > die.yMax():
        raise SystemExit("core_rows: core box outside the die")

    old = list(block.getRows())
    if not old:
        raise SystemExit(
            "core_rows: no rows to take the site from (run after the floorplan)"
        )
    site = old[0].getSite()
    sw, sh = site.getWidth(), site.getHeight()
    for row in old:
        odb.dbRow.destroy(row)

    n_rows = (y1 - y0) // sh
    n_sites = (x1 - x0) // sw
    if n_rows < 1 or n_sites < 1:
        raise SystemExit("core_rows: core box smaller than one site")
    for i in range(n_rows):
        orient = "R0" if i % 2 == 0 else "MX"
        odb.dbRow.create(
            block, f"ROW_{i}", site, x0, y0 + i * sh, orient, "HORIZONTAL", n_sites, sw
        )
    core = odb.Rect(x0, y0, x0 + n_sites * sw, y0 + n_rows * sh)
    block.setCoreArea(core)
    um = [
        f"{v / dbu:.3f}" for v in (core.xMin(), core.yMin(), core.xMax(), core.yMax())
    ]
    info(
        f"core_rows: {len(old)} rows replaced by {n_rows} rows x {n_sites} sites, core "
        f"{' '.join(um)}"
    )
    # through the -metrics JSON like floorplan.tcl: a %OL_METRIC stdout line cannot
    # carry a value with spaces
    utl.metric("design__core__bbox", " ".join(um))


if __name__ == "__main__":
    main()
