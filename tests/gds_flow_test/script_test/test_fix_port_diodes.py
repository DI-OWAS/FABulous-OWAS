"""Tests for the port diode script: one diode per port net, fixed next to its pin."""

from types import SimpleNamespace

import pytest

from fabulous.fabric_generator.gds_generator.script import fix_port_diodes
from tests.gds_flow_test.script_test.odb_netlist import (
    Block,
    Box,
    Db,
    Master,
    MTerm,
    Site,
    buffer,
    run,
)

DIE = 10_000
SITE = Site(100, 1000)
N_ROWS = DIE // SITE.height
DIODE = Master("diode", [MTerm("DIODE", "INPUT")], width=200, height=SITE.height)
BUF = buffer(width=300, height=SITE.height)
PIN = 100  # pin box edge length


def _tile() -> tuple[Block, Db]:
    """A tile with full-width rows, a driver and a west output pin in row 4."""
    block = Block(Box(0, 0, DIE, DIE))
    for i in range(N_ROWS):
        block.row(SITE, 0, i * SITE.height, "R0" if i % 2 == 0 else "MX", DIE // 100)
    block.place("drv", BUF, at=(5000, 4000), A="in_w", X="out_w")
    block.port("O_W", "OUTPUT", "out_w", Box(0, 4450, PIN, 4550))
    return block, Db([DIODE, BUF])


def _diodes(block: Block) -> list:
    return [i for i in block.getInsts() if i.getMaster() is DIODE]


def _options(**kw: object) -> dict:
    opts = {
        "diode_cell": "diode",
        "diode_pin": "DIODE",
        "max_rows": 4,
        "create_for": "out",
        "skip_ports": (),
    }
    return opts | kw


def test_output_port_gets_one_fixed_diode_at_its_pin() -> None:
    """The new diode sits in the pin's row at the west edge, FIRM, row orientation."""
    block, db = _tile()
    run(fix_port_diodes, block, db, **_options())
    (diode,) = _diodes(block)
    assert diode.getName() == "PORT_DIODE_O_W"
    assert diode.findITerm("DIODE").getNet().getName() == "out_w"
    assert diode.getLocation() == (0, 4000)
    assert diode.status == "FIRM"
    assert diode.orient == "R0"


def test_fixed_cells_and_blockages_push_the_diode_inward() -> None:
    """A fixed cell at the edge and a blockage next to it are obstacles."""
    block, db = _tile()
    block.place("endcap", BUF, at=(0, 4000), status="FIRM")
    block.blockages.append(SimpleNamespace(getBBox=lambda: Box(300, 4000, 500, 5000)))
    run(fix_port_diodes, block, db, **_options())
    (diode,) = _diodes(block)
    assert diode.getLocation() == (500, 4000)


@pytest.mark.parametrize(
    ("name", "io", "net", "create_for", "skip", "created"),
    [
        ("I_W", "INPUT", "in_w", "out", (), False),
        ("I_W", "INPUT", "in_w", "in", (), True),
        ("I_W", "INPUT", "in_w", "both", (), True),
        ("I_W", "INPUT", "in_w", "in", ("I_W",), False),
        ("I_W", "INPUT", "in_w", "none", (), False),
    ],
)
def test_create_for_selects_port_directions(
    name: str,
    io: str,
    net: str,
    create_for: str,
    skip: tuple[str, ...],
    created: bool,
) -> None:
    """Only ports of the chosen directions get a diode, skipped ports none."""
    block, db = _tile()
    block.port(name, io, net, Box(0, 2450, PIN, 2550))
    run(
        fix_port_diodes,
        block,
        db,
        **_options(create_for=create_for, skip_ports=("O_W", *skip)),
    )
    assert [d.getName() for d in _diodes(block)] == (
        [f"PORT_DIODE_{name}"] if created else []
    )


def test_net_with_a_diode_gets_no_second_one() -> None:
    """An existing diode is moved to the pin instead of adding another."""
    block, db = _tile()
    block.place("old_diode", DIODE, at=(6000, 7000), DIODE="out_w")
    run(fix_port_diodes, block, db, **_options())
    (diode,) = _diodes(block)
    assert diode.getName() == "old_diode"
    assert diode.getLocation() == (0, 4000)


def test_north_pin_gets_the_top_row_under_it() -> None:
    """A pin on the north edge takes the nearest free site in the top row."""
    block, db = _tile()
    block.place("drv_n", BUF, at=(5000, 6000), A="in_n", X="out_n")
    block.port("O_N", "OUTPUT", "out_n", Box(4950, DIE - PIN, 5050, DIE))
    run(fix_port_diodes, block, db, **_options(skip_ports=("O_W",)))
    (diode,) = _diodes(block)
    assert diode.getLocation() == (4900, DIE - SITE.height)
    assert diode.orient == "MX"


def test_no_free_site_within_max_rows_fails() -> None:
    """A diode that finds no site near its pin stops the run."""
    block, db = _tile()
    block.blockages.append(SimpleNamespace(getBBox=lambda: Box(0, 4000, DIE, 5000)))
    with pytest.raises(SystemExit):
        run(fix_port_diodes, block, db, **_options(max_rows=0))


def test_unknown_diode_cell_fails() -> None:
    """The diode cell must be in the loaded libraries."""
    block, db = _tile()
    with pytest.raises(SystemExit, match="diode cell nodiode not found"):
        run(fix_port_diodes, block, db, **_options(diode_cell="nodiode"))
