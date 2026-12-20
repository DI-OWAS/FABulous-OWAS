"""Tests for the load cell script: DONT_TOUCH input loads at sinks or at the driver."""

import pytest

from fabulous.fabric_generator.gds_generator.script import load_cells
from tests.gds_flow_test.script_test.odb_netlist import (
    Block,
    Box,
    Db,
    Master,
    MTerm,
    buffer,
    run,
)

LOAD = buffer("load", a="A", x="Y", width=200, height=200)
BUF = buffer(width=400, height=200)
LATCH = Master("latch", [MTerm("G", "INPUT"), MTerm("Q", "OUTPUT")], 600, 200)
TWO_OUT = Master(
    "two_out", [MTerm("A", "INPUT"), MTerm("Y", "OUTPUT"), MTerm("Z", "OUTPUT")]
)
CORE = Box(1000, 1000, 9000, 9000)


def _tile() -> tuple[Block, Db]:
    """A strobe net with a driver and two latches, plus a net driven by a port."""
    block = Block(Box(0, 0, 10_000, 10_000))
    block.setCoreArea(CORE)
    block.net("VDD", "POWER")
    block.net("VSS", "GROUND")
    block.place("drv", BUF, at=(2000, 2000), A="a", X="strobe")
    block.place("lat_0", LATCH, at=(4000, 4000), G="strobe", Q="q0")
    block.place("lat_1", LATCH, at=(6000, 4000), G="strobe", Q="q1")
    block.place("other", LATCH, at=(8000, 4000), G="strobe", Q="q2")
    block.port("FrameStrobe", "INPUT", "fs", Box(0, 5000, 100, 5100))
    block.place("cfg", LATCH, at=(3000, 5000), G="fs", Q="q3")
    block.place("undriven", LATCH, at=(3000, 6000), G="floating", Q="q4")
    return block, Db([LOAD, BUF, LATCH, TWO_OUT])


def _loads(block: Block) -> list:
    return [i for i in block.getInsts() if i.getMaster() is LOAD]


def test_one_load_at_each_matching_sink() -> None:
    """COUNT `sink`: one cell centred on each sink whose `instance/pin` matches."""
    block, db = _tile()
    run(load_cells, block, db, specs=("strobe|lat_*/G|load|sink",))
    loads = _loads(block)
    assert [i.getLocation() for i in loads] == [(4300, 4100), (6300, 4100)]
    for i, inst in enumerate(loads):
        assert inst.findITerm("A").getNet().getName() == "strobe"
        out = inst.findITerm("Y").getNet()
        assert out.getName() == f"LOAD_{i}_Y"
        assert out.getITerms() == [inst.findITerm("Y")]
        assert inst.findITerm("VDD").getNet().getName() == "VDD"
        assert inst.findITerm("VSS").getNet().getName() == "VSS"
        assert inst.findITerm("VDD").special
        assert inst.status == "PLACED"
        assert inst.dont_touch


def test_count_places_the_cells_at_the_driver() -> None:
    """A number puts that many cells at the driving instance."""
    block, db = _tile()
    run(load_cells, block, db, specs=("strobe||load|3",))
    assert [i.getLocation() for i in _loads(block)] == [(2200, 2100)] * 3


def test_port_driven_net_uses_the_pin_clamped_into_the_core() -> None:
    """Without a driving instance the port pin drives, the cell stays in the core."""
    block, db = _tile()
    run(load_cells, block, db, specs=("fs||load|1",))
    (load,) = _loads(block)
    assert load.getLocation() == (CORE.xMin(), 5050)


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("nonet||load|1", "net nonet not found"),
        ("strobe||nocell|1", "master nocell not found"),
        ("strobe||two_out|1", "load cell two_out: needs one input and one output"),
        ("strobe|nothing/G|load|sink", "no sink nothing/G on net strobe"),
        ("floating||load|1", "net floating has no driver"),
    ],
)
def test_bad_spec_fails(spec: str, message: str) -> None:
    """A spec that names nothing, or a cell that is no buffer, stops the run."""
    block, db = _tile()
    with pytest.raises(SystemExit, match=message):
        run(load_cells, block, db, specs=(spec,))


def test_missing_supply_nets_fail() -> None:
    """The cells are DONT_TOUCH: their supply pins must be connected here."""
    block, db = _tile()
    block.nets = [n for n in block.nets if n.getName() != "VSS"]
    with pytest.raises(SystemExit, match="supply nets not found"):
        run(load_cells, block, db, specs=("strobe||load|1",))
