"""Tests for the clock pass-through script: pass buffers become a feed-through net."""

from types import SimpleNamespace

import pytest

from fabulous.fabric_generator.gds_generator.script import clock_pass_through
from fabulous.fabric_generator.gds_generator.script.clock_pass_through import (
    _matching_outputs,
)
from tests.gds_flow_test.script_test.odb_netlist import (
    Block,
    Box,
    Db,
    Master,
    MTerm,
    buffer,
    run,
)

BUF = buffer()
SMALL = buffer("small")
SMALL_Y = buffer("small_y", x="Y")
AND2 = Master("and2", [MTerm("A", "INPUT"), MTerm("B", "INPUT"), MTerm("X", "OUTPUT")])
DFF = Master("dff", [MTerm("CLK", "INPUT"), MTerm("Q", "OUTPUT")])


def _tile(*chain: str) -> Block:
    """UserCLK -> chain of cells -> UserCLKo, one flip-flop on each side."""
    block = Block(Box(0, 0, 10_000, 10_000))
    block.port("UserCLK", "INPUT", "UserCLK", Box(0, 0, 100, 100))
    net = "UserCLK"
    for k, name in enumerate(chain):
        out = "UserCLKo" if k == len(chain) - 1 else f"n{k}"
        block.place(name, BUF, at=(1000 * k, 0), A=net, X=out)
        net = out
    block.port("UserCLKo", "OUTPUT", "UserCLKo", Box(9900, 0, 10_000, 100))
    block.place("ff_in", DFF, at=(500, 500), CLK="UserCLK")
    block.place("ff_out", DFF, at=(9000, 500), CLK="UserCLKo")
    return block


def _run(block: Block, **kw: object) -> None:
    opts = {"patterns": (), "output_globs": (), "replace_with": None}
    run(clock_pass_through, block, Db([BUF, SMALL, SMALL_Y]), **(opts | kw))


def _ports_and_pins(block: Block, net: str) -> tuple[list[str], list[str]]:
    n = block.findNet(net)
    return (
        sorted(b.getName() for b in n.getBTerms()),
        sorted(
            f"{t.getInst().getName()}/{t.getMTerm().getName()}" for t in n.getITerms()
        ),
    )


def test_pattern_removes_the_pass_buffer() -> None:
    """UserCLK and UserCLKo become one net: the port and the other pins move over."""
    block = _tile("Inst.clk_pass_buf")
    _run(block, patterns=("*clk_pass_buf*",))
    assert block.findInst("Inst.clk_pass_buf") is None
    assert block.findNet("UserCLKo") is None
    assert _ports_and_pins(block, "UserCLK") == (
        ["UserCLK", "UserCLKo"],
        ["ff_in/CLK", "ff_out/CLK"],
    )


def test_outputs_trace_an_anonymous_chain() -> None:
    """--outputs follows one-input/one-output cells back to the input port net."""
    block = _tile("_10_", "_11_")
    _run(block, output_globs=("UserCLK*",))
    assert block.findInst("_10_") is None
    assert block.findInst("_11_") is None
    assert _ports_and_pins(block, "UserCLK")[0] == ["UserCLK", "UserCLKo"]


def test_replace_with_swaps_the_cell_under_the_port_name() -> None:
    """The swapped cell keeps every net and is named after its output port."""
    block = _tile("_10_")
    _run(block, output_globs=("UserCLKo",), replace_with="small")
    assert block.findInst("_10_") is None
    new = block.findInst("UserCLKo.clk_pass_buf")
    assert new.getMaster() is SMALL
    assert new.findITerm("A").getNet().getName() == "UserCLK"
    assert new.findITerm("X").getNet().getName() == "UserCLKo"


@pytest.mark.parametrize(
    ("chain", "kw", "message"),
    [
        (("p",), {}, "give either --pattern or --outputs"),
        (("p",), {"patterns": ("p",), "output_globs": ("U*",)}, "either --pattern"),
        (("p",), {"patterns": ("nomatch*",)}, "no instance matches"),
        (("p",), {"output_globs": ("FrameData*",)}, "no output port matches"),
        (("p",), {"patterns": ("p",), "replace_with": "nocell"}, "no cell nocell"),
        (
            ("p",),
            {"patterns": ("p",), "replace_with": "small_y"},
            r"small_y has no pin \['X'\] of p",
        ),
        (
            ("p", "q"),
            {"output_globs": ("UserCLKo",), "replace_with": "small"},
            "UserCLKo has 2 pass buffers",
        ),
    ],
)
def test_bad_selection_fails(chain: tuple[str, ...], kw: dict, message: str) -> None:
    """Ambiguous or empty selections and lossy swaps stop the run."""
    block = _tile(*chain)
    with pytest.raises(SystemExit, match=message):
        _run(block, **kw)


def test_chain_through_a_gate_fails() -> None:
    """A cell with two inputs on the path is no feed-through."""
    block = _tile("p")
    block.place("gate", AND2, at=(5000, 0), A="UserCLK", B="en", X="g")
    block.findInst("p").findITerm("A").connect(block.net("g"))
    with pytest.raises(SystemExit, match="gate .and2. on the path to UserCLKo"):
        _run(block, output_globs=("UserCLKo",))


def _block(ports: dict[str, str]) -> SimpleNamespace:
    bterms = [
        SimpleNamespace(getName=lambda n=name: n, getIoType=lambda d=io: d)
        for name, io in ports.items()
    ]
    return SimpleNamespace(getBTerms=lambda: bterms)


BLOCK = _block(
    {
        "Tile_X0Y1_UserCLKo": "OUTPUT",
        "Tile_X0Y0_UserCLKo": "OUTPUT",
        "Tile_X0Y0_UserCLK": "INPUT",
    }
)


def test_matching_outputs_sorted() -> None:
    """Only output ports match, sorted."""
    assert _matching_outputs(BLOCK, ("*UserCLK*",)) == [
        "Tile_X0Y0_UserCLKo",
        "Tile_X0Y1_UserCLKo",
    ]


@pytest.mark.parametrize(
    "globs",
    [("*NoSuchPort",), ("Tile_X0Y0_UserCLKo", "Tile_X0Y2_UserCLKo"), ("*UserCLK",)],
)
def test_matching_outputs_glob_without_port_fails(globs: tuple[str, ...]) -> None:
    """A glob that matches no output port fails, even next to one that matches."""
    with pytest.raises(SystemExit, match="no output port matches"):
        _matching_outputs(BLOCK, globs)
