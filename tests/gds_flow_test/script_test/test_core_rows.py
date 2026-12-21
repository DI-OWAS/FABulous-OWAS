"""Tests for the core rows script: rows rebuilt from an exact core box."""

import pytest
from pytest_mock import MockerFixture

from fabulous.fabric_generator.gds_generator.script import core_rows
from tests.gds_flow_test.script_test.odb_netlist import Block, Box, Db, Site, run

SITE = Site(200, 1000)
GRID = 5


def _floorplan() -> tuple[Block, Db]:
    """A die with the rows the floorplan made (snapped to whole rows)."""
    block = Block(Box(0, 0, 20_000, 20_000))
    for i in range(3):
        block.row(SITE, 0, i * SITE.height, "R0" if i % 2 == 0 else "MX", 100)
    return block, Db([], grid=GRID)


def test_rows_fill_the_core_box_from_its_corner(mocker: MockerFixture) -> None:
    """Whole rows and sites from the lower-left corner, R0/MX alternating."""
    metric = mocker.patch.object(core_rows, "utl").metric
    block, db = _floorplan()
    run(core_rows, block, db, core_area="1.0 1.5 11.1 5.0")
    rows = block.getRows()
    assert [(r.x, r.y, r.n_sites, r.getOrient()) for r in rows] == [
        (1000, 1500, 50, "R0"),
        (1000, 2500, 50, "MX"),
        (1000, 3500, 50, "R0"),
    ]
    core = block.getCoreArea()
    assert (core.xMin(), core.yMin(), core.xMax(), core.yMax()) == (
        1000,
        1500,
        11_000,
        4500,
    )
    metric.assert_called_once_with("design__core__bbox", "1.000 1.500 11.000 4.500")


@pytest.mark.parametrize(
    ("core_area", "message"),
    [
        ("1.002 1.5 11.0 5.0", "off the manufacturing grid"),
        ("1.0 1.5 21.0 5.0", "core box outside the die"),
        ("1.0 1.5 1.1 5.0", "smaller than one site"),
    ],
)
def test_bad_core_box_fails(
    mocker: MockerFixture, core_area: str, message: str
) -> None:
    """Off-grid corners, boxes outside the die or below one site stop the run."""
    mocker.patch.object(core_rows, "utl")
    block, db = _floorplan()
    with pytest.raises(SystemExit, match=message):
        run(core_rows, block, db, core_area=core_area)


def test_no_rows_before_the_floorplan_fails(mocker: MockerFixture) -> None:
    """The site comes from the existing rows."""
    mocker.patch.object(core_rows, "utl")
    block, db = _floorplan()
    block.rows.clear()
    with pytest.raises(SystemExit, match="no rows to take the site from"):
        run(core_rows, block, db, core_area="1.0 1.5 11.0 5.0")
