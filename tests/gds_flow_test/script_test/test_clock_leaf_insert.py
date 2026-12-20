"""Tests for the clock leaf insert script: clock sinks grouped behind leaf buffers."""

import pytest

from fabulous.fabric_generator.gds_generator.script import clock_leaf_insert
from tests.gds_flow_test.script_test.odb_netlist import (
    Block,
    Box,
    Db,
    Master,
    MTerm,
    buffer,
    run,
)

LEAF = buffer("leaf", x="Y")
BUF = buffer()
DFF = Master("dff", [MTerm("CLK", "INPUT"), MTerm("Q", "OUTPUT")])
ANTENNA = Master("antenna", [MTerm("A", "INPUT")], kind="CORE_ANTENNACELL")
AND2 = Master("and2", [MTerm("A", "INPUT"), MTerm("B", "INPUT"), MTerm("X", "OUTPUT")])


def _tile() -> Block:
    """A clock port with a pass buffer and an antenna diode, which keep their pins."""
    block = Block(Box(0, 0, 10_000, 10_000))
    block.port("UserCLK", "INPUT", "UserCLK", Box(0, 0, 100, 100))
    block.place("Inst.clk_pass_buf", BUF, at=(100, 100), A="UserCLK", X="UserCLKo")
    block.place("diode", ANTENNA, at=(200, 100), A="UserCLK")
    return block


def _run(block: Block, **kw: object) -> None:
    opts = {
        "clock_ports": ("UserCLK",),
        "cell": "leaf",
        "max_fanout": 4,
        "group_by": "name",
        "keep_patterns": ("*clk_pass_buf*",),
    }
    run(clock_leaf_insert, block, Db([LEAF, AND2]), **(opts | kw))


def _driven_by(block: Block, leaf: str) -> list[str]:
    net = block.findInst(leaf).findITerm("Y").getNet()
    return [t.getInst().getName() for t in net.getITerms() if t.isInputSignal()]


def _clock_pins(block: Block) -> list[str]:
    return sorted(t.getInst().getName() for t in block.findNet("UserCLK").getITerms())


def test_name_order_splits_the_sinks_evenly() -> None:
    """10 sinks at fanout 4: three unplaced leaves with 4, 3 and 3 sinks."""
    block = _tile()
    for k in (3, 0, 9, 5, 1, 7, 2, 8, 4, 6):
        block.place(f"ff_{k}", DFF, CLK="UserCLK")
    _run(block)
    assert [_driven_by(block, f"clk_leaf_buf_{n}") for n in range(3)] == [
        ["ff_0", "ff_1", "ff_2", "ff_3"],
        ["ff_4", "ff_5", "ff_6"],
        ["ff_7", "ff_8", "ff_9"],
    ]
    assert all(not block.findInst(f"clk_leaf_buf_{n}").isPlaced() for n in range(3))
    assert _clock_pins(block) == [
        "Inst.clk_pass_buf",
        "clk_leaf_buf_0",
        "clk_leaf_buf_1",
        "clk_leaf_buf_2",
        "diode",
    ]


def test_position_groups_a_column_along_y() -> None:
    """A column of sinks is split along y, each leaf at its group's centroid."""
    block = _tile()
    # x falls slightly as y rises: x order would pair the top and the bottom sinks
    for k, y in enumerate((3000, 0, 2000, 1000)):
        block.place(f"ff_{k}", DFF, at=(900 - y // 10, y), CLK="UserCLK")
    _run(block, max_fanout=2, group_by="position")
    assert _driven_by(block, "clk_leaf_buf_0") == ["ff_1", "ff_3"]
    assert _driven_by(block, "clk_leaf_buf_1") == ["ff_2", "ff_0"]
    leaf = block.findInst("clk_leaf_buf_0")
    assert leaf.getLocation() == (850, 500)
    assert leaf.status == "PLACED"


def test_forwarded_clock_buffer_becomes_its_own_leaf() -> None:
    """A buffer that drives only an output port is replaced by a leaf in its place."""
    block = _tile()
    block.place("fwd", BUF, at=(700, 300), A="UserCLK", X="FAB_CLK")
    block.port("FAB_CLK", "OUTPUT", "FAB_CLK", Box(9900, 0, 10_000, 100))
    block.place("ff_0", DFF, at=(500, 500), CLK="UserCLK")
    _run(block, group_by="position")
    assert block.findInst("fwd") is None
    fwd = block.findInst("clk_leaf_buf_0")
    assert fwd.getLocation() == (700, 300)
    assert fwd.findITerm("Y").getNet().getName() == "FAB_CLK"
    assert _driven_by(block, "clk_leaf_buf_1") == ["ff_0"]


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"max_fanout": 0}, "--max-fanout must be at least 1"),
        ({"cell": "nocell"}, "cell nocell not found"),
        ({"cell": "and2"}, "and2 needs one signal input and one output"),
        ({"clock_ports": ("NoCLK",)}, "no clock port NoCLK"),
        ({"group_by": "position"}, "ff_0 is not placed"),
    ],
)
def test_bad_options_fail(kw: dict, message: str) -> None:
    """Bad options, unknown cells or ports and unplaced sinks stop the run."""
    block = _tile()
    block.place("ff_0", DFF, CLK="UserCLK")
    with pytest.raises(SystemExit, match=message):
        _run(block, **kw)


def test_existing_leaves_fail() -> None:
    """A second run, or leaves from the RTL, would double the clock tree."""
    block = _tile()
    block.place("ff_0", DFF, CLK="UserCLK")
    block.place("clk_leaf_buf_0", LEAF)
    with pytest.raises(SystemExit, match="leaf buffers already present"):
        _run(block)


def test_net_without_sinks_fails() -> None:
    """Nothing to buffer is an error, not a silent no-op."""
    with pytest.raises(SystemExit, match="no leaf buffer inserted"):
        _run(_tile())
