"""Tests for fabric and supertile HDL generation (`gen_fabric` package)."""

import re
from collections.abc import Callable
from pathlib import Path

import pytest
from pytest_mock import MockerFixture

from fabulous.custom_exception import InvalidFabricDefinition
from fabulous.fabric_definition.define import (
    IO,
    USER_CLK_PREDECESSOR,
    ConfigBitMode,
    Side,
)
from fabulous.fabric_definition.fabric import Fabric
from fabulous.fabric_definition.port import Port
from fabulous.fabric_definition.supertile import SuperTile
from fabulous.fabric_definition.switch_matrix import SwitchMatrix
from fabulous.fabric_definition.tile import Tile
from fabulous.fabric_generator.code_generator.code_generator import CodeGenerator
from fabulous.fabric_generator.gen_fabric.gen_fabric import (
    generateFabric,
    iter_super_tile_anchors,
    user_clk_chain_heads,
)
from fabulous.fabric_generator.gen_fabric.gen_tile import generateSuperTile
from fabulous.fabric_generator.parser.parse_csv import parse_port_line
from tests.conftest import (
    make_empty_tile,
    make_fabric_from_grid,
    make_muladd_bel,
    sjump_port,
)
from tests.fabric_gen_test.conftest import create_switchmatrix_list


def test_generate_fabric_uses_fabric_name(mocker: MockerFixture) -> None:
    """GenerateFabric should use fabric.name as the module name."""
    fabric = mocker.create_autospec(Fabric)
    fabric.name = "test_fabric"
    fabric.tile = []
    fabric.configBitMode = ConfigBitMode.FLIPFLOP_CHAIN
    fabric.maxFramesPerCol = 20
    fabric.frameBitsPerRow = 32
    fabric.numberOfRows = 0
    fabric.numberOfColumns = 0

    writer = mocker.create_autospec(CodeGenerator)

    generateFabric(writer, fabric)

    writer.addHeader.assert_called_once_with("test_fabric")


def _supertile(tmp_path: Path) -> SuperTile:
    """A minimal DSP-like supertile: DSP_top over master DSP_bot, one mux bit."""
    mat = tmp_path / "supertile_matrix.list"
    create_switchmatrix_list(mat, [("{2}SUPER_A0", "[DSP_bot_A0|DSP_bot_A1]")])

    def mk(name: str, ports: list[Port]) -> Tile:
        """Build a minimal child tile rooted at `tmp_path`."""
        return make_empty_tile(
            name,
            ports,
            tileDir=tmp_path,
            matrixDir=tmp_path / f"{name}_switch_matrix.list",
            pinOrderConfig={},
        )

    top = mk("DSP_top", [sjump_port("top2bot", IO.OUTPUT)])
    bot = mk("DSP_bot", [sjump_port("A", IO.OUTPUT)])
    bel = make_muladd_bel([("SUPER_A0", IO.INPUT)])
    return SuperTile(
        name="DSP",
        tileDir=tmp_path,
        tiles=[top, bot],
        tileMap=[[top], [bot]],
        bels=[bel],
        switch_matrix=SwitchMatrix.from_file(mat, "DSP"),
    )


def test_supertile_configmem_preloaded_from_master_bitstream(
    tmp_path: Path,
    code_generator_factory: Callable[[str, str], CodeGenerator],
) -> None:
    """The supertile ConfigMem must take the master tile's emulation bitstream.

    The supertile's config bits live in free slots of the master tile's frame
    space, so in emulation they are preloaded from the master tile's
    `Emulate_Bitstream` parameter. Without this the supertile mux bits stay 0
    and the emulated DSP misroutes its operands (`make emu_dsp` fails).
    """
    writer = code_generator_factory(".v", "DSP")
    generateSuperTile(writer, _supertile(tmp_path))
    rtl = writer.outFileName.read_text()

    inst = re.search(r"DSP_ConfigMem.*?Inst_DSP_ConfigMem", rtl, re.DOTALL)
    assert inst is not None, "supertile ConfigMem not instantiated"
    block = inst.group(0)
    # Master tile is DSP_bot at local (0, 1) -> Tile_X0Y1.
    assert "`ifdef EMULATION" in block
    assert ".Emulate_Bitstream(Tile_X0Y1_Emulate_Bitstream)" in block


def _stub_entity(path: Path, name: str) -> None:
    """Write a minimal VHDL entity so `addComponentDeclarationForFile` can read it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"entity {name} is\nend entity {name};\n")


def _vhdl_supertile(tmp_path: Path) -> SuperTile:
    """A DSP-like supertile plus the on-disk VHDL stubs the VHDL wrapper reads.

    The VHDL wrapper copies a component declaration out of each instantiated
    entity's file, so unlike the Verilog fixture those files must exist with a
    parseable entity (switch matrix, ConfigMem, BEL, and each sub-tile).
    """
    mat = tmp_path / "supertile_matrix.list"
    create_switchmatrix_list(mat, [("{2}SUPER_A0", "[DSP_bot_A0|DSP_bot_A1]")])

    def mk(name: str, ports: list[Port]) -> Tile:
        """Build a minimal child tile rooted at `tmp_path`."""
        return make_empty_tile(
            name,
            ports,
            tileDir=tmp_path,
            matrixDir=tmp_path / f"{name}_switch_matrix.list",
            pinOrderConfig={},
        )

    top = mk("DSP_top", [sjump_port("top2bot", IO.OUTPUT)])
    bot = mk("DSP_bot", [sjump_port("A", IO.OUTPUT)])
    bel = make_muladd_bel([("SUPER_A0", IO.INPUT)])
    bel.src = tmp_path / "MULADD.vhdl"

    _stub_entity(bel.src, "MULADD")
    _stub_entity(tmp_path / "DSP_switch_matrix.vhdl", "DSP_switch_matrix")
    _stub_entity(tmp_path / "DSP_ConfigMem.vhdl", "DSP_ConfigMem")
    _stub_entity(tmp_path / "DSP_top" / "DSP_top.vhdl", "DSP_top")
    _stub_entity(tmp_path / "DSP_bot" / "DSP_bot.vhdl", "DSP_bot")

    return SuperTile(
        name="DSP",
        tileDir=tmp_path,
        tiles=[top, bot],
        tileMap=[[top], [bot]],
        bels=[bel],
        switch_matrix=SwitchMatrix.from_file(mat, "DSP"),
    )


def test_supertile_vhdl_declares_all_instantiated_components(
    tmp_path: Path,
    code_generator_factory: Callable[[str, str], CodeGenerator],
) -> None:
    """The VHDL supertile wrapper must declare every entity it instantiates.

    A missing `component` is legal Verilog but rejected by VHDL analysers, which
    is exactly what broke VHDL supertile projects: the wrapper instantiated its
    own switch matrix, ConfigMem and BEL with no matching declaration, so NVC /
    GHDL left the DSP tiles unbound (all-X output).
    """
    writer = code_generator_factory(".vhd", "DSP")
    generateSuperTile(writer, _vhdl_supertile(tmp_path))
    rtl = writer.outFileName.read_text()

    for entity in (
        "DSP_switch_matrix",
        "DSP_ConfigMem",
        "MULADD",
        "DSP_top",
        "DSP_bot",
    ):
        assert f"component {entity}" in rtl, f"{entity} component not declared"


def test_iter_supertile_anchors_yields_top_left_anchor(tmp_path: Path) -> None:
    """Each supertile placement yields one anchor at its top-left child tile.

    `generateFabric` names a supertile's top-level EXTERNAL ports at this
    anchor (matching the wrapper instance `Tile_X{x}Y{y}_DSP`), so the helper
    must return the top-left child (DSP_top), not the master (DSP_bot below it).
    """
    supertile = _supertile(tmp_path)
    top, bot = supertile.tiles
    top.partOfSuperTile = True
    bot.partOfSuperTile = True
    fabric = Fabric(
        fabric_dir=tmp_path,
        tile=[[top], [bot]],
        numberOfRows=2,
        numberOfColumns=1,
        superTileDic={"DSP": supertile},
    )

    anchors = list(iter_super_tile_anchors(fabric))

    # One placement; anchor is the top-left child at (0, 0), i.e. DSP_top.
    assert anchors == [(0, 0, supertile)]


@pytest.mark.parametrize("side", sorted(USER_CLK_PREDECESSOR))
def test_user_clk_chains_from_side(
    side: Side,
    mk_tile: Callable[[str], Tile],
    code_generator_factory: Callable[[str, str], CodeGenerator],
) -> None:
    """`Fabric.userCLKSide` selects the neighbour that feeds each tile's UserCLK.

    On a 3x3 grid the centre tile chains from its `side` neighbour and the
    tile on the far edge in that direction takes the global clock.
    """
    tile = mk_tile("T")
    fabric = Fabric(
        fabric_dir=tile.tileDir,
        tile=[[tile] * 3 for _ in range(3)],
        numberOfRows=3,
        numberOfColumns=3,
        userCLKSide=side,
    )
    writer = code_generator_factory(".v", "eFPGA")
    generateFabric(writer, fabric)
    rtl = writer.outFileName.read_text()

    dx, dy = USER_CLK_PREDECESSOR[side]
    centre = rtl[rtl.index("Tile_X1Y1_T") :]
    assert f".UserCLK(Tile_X{1 + dx}Y{1 + dy}_UserCLKo)" in centre
    # The tile at the entry edge has no predecessor -> global UserCLK.
    ex = 1 + dx
    ey = 1 + dy
    edge = rtl[rtl.index(f"Tile_X{ex}Y{ey}_T") :]
    assert ".UserCLK(UserCLK)" in edge[: edge.index(".UserCLKo(")]


@pytest.mark.parametrize(
    ("include_border_rows", "emulated_rows"), [(True, [0, 1, 2]), (False, [1])]
)
def test_emulate_bitstream_border_rows_follow_include_border_rows(
    include_border_rows: bool,
    emulated_rows: list[int],
    mk_tile: Callable[[str], Tile],
    code_generator_factory: Callable[[str, str], CodeGenerator],
) -> None:
    """Border-row tiles take the emulation bitstream iff border rows get frames.

    bit_gen writes the `Tile_X*Y*_Emulate_Bitstream` defines for the top and
    bottom rows only with IncludeBorderRows; without the parameter those tiles
    would run with an all-zero config in EMULATION builds.
    """
    tile = mk_tile("T")
    fabric = Fabric(
        fabric_dir=tile.tileDir,
        tile=[[tile] for _ in range(3)],
        numberOfRows=3,
        numberOfColumns=1,
        includeBorderRows=include_border_rows,
    )
    writer = code_generator_factory(".v", "eFPGA")
    generateFabric(writer, fabric)
    rtl = writer.outFileName.read_text()

    present = [y for y in range(3) if f"`Tile_X0Y{y}_Emulate_Bitstream" in rtl]
    assert present == emulated_rows


@pytest.mark.parametrize(
    ("include_border_rows", "emulated_rows"), [(True, [0, 1, 2, 3]), (False, [1, 2])]
)
def test_emulate_bitstream_supertile_in_border_rows(
    include_border_rows: bool,
    emulated_rows: list[int],
    tmp_path: Path,
    code_generator_factory: Callable[[str, str], CodeGenerator],
) -> None:
    """Supertile sub-tiles in a border row follow IncludeBorderRows.

    Two stacked DSP supertiles each span a border row and an interior row, so
    the decision must be made per sub-tile row (anchor row plus offset), and
    each sub-tile parameter `Tile_X0Y{j}_Emulate_Bitstream` must take the
    define of its absolute fabric row.
    """
    supertile = _supertile(tmp_path)
    top, bot = supertile.tiles
    top.partOfSuperTile = True
    bot.partOfSuperTile = True
    fabric = Fabric(
        fabric_dir=tmp_path,
        tile=[[top], [bot], [top], [bot]],
        numberOfRows=4,
        numberOfColumns=1,
        superTileDic={"DSP": supertile},
        includeBorderRows=include_border_rows,
    )
    writer = code_generator_factory(".v", "eFPGA")
    generateFabric(writer, fabric)
    rtl = writer.outFileName.read_text()

    present = [
        y
        for y in range(4)
        if f".Tile_X0Y{y % 2}_Emulate_Bitstream(`Tile_X0Y{y}_Emulate_Bitstream)" in rtl
    ]
    assert present == emulated_rows


@pytest.mark.parametrize("side", sorted(USER_CLK_PREDECESSOR))
def test_user_clk_port_per_chain(
    side: Side,
    mk_tile: Callable[[str], Tile],
    code_generator_factory: Callable[[str, str], CodeGenerator],
) -> None:
    """With `user_clk_port_per_chain` every chain head gets its own fabric port.

    On a 3x3 grid the three tiles on the entry edge are the chain heads; each is
    fed by `Tile_X{x}Y{y}_UserCLK` and the shared `UserCLK` port is gone. The
    chaining between tiles is unchanged.
    """
    tile = mk_tile("T")
    fabric = Fabric(
        fabric_dir=tile.tileDir,
        tile=[[tile] * 3 for _ in range(3)],
        numberOfRows=3,
        numberOfColumns=3,
        userCLKSide=side,
        user_clk_port_per_chain=True,
    )
    writer = code_generator_factory(".v", "eFPGA")
    generateFabric(writer, fabric)
    rtl = writer.outFileName.read_text()

    dx, dy = USER_CLK_PREDECESSOR[side]
    heads = user_clk_chain_heads(fabric)
    assert len(heads) == 3
    assert all(not (0 <= x + dx < 3 and 0 <= y + dy < 3) for x, y in heads)
    for x, y in heads:
        assert re.search(rf"input\s+Tile_X{x}Y{y}_UserCLK\b", rtl)
        inst = rtl[rtl.index(f"Tile_X{x}Y{y}_T") :]
        assert f".UserCLK(Tile_X{x}Y{y}_UserCLK)" in inst[: inst.index(".UserCLKo(")]
    assert not re.search(r"input\s+UserCLK\b", rtl)
    assert ".UserCLK(UserCLK)" not in rtl
    centre = rtl[rtl.index("Tile_X1Y1_T") :]
    assert f".UserCLK(Tile_X{1 + dx}Y{1 + dy}_UserCLKo)" in centre


def test_user_clk_port_per_chain_supertile(
    tmp_path: Path,
    code_generator_factory: Callable[[str, str], CodeGenerator],
) -> None:
    """Chain heads inside a supertile get their own port, named by fabric position.

    The DSP supertile spans rows 0 and 1 of the only column; with a west entry
    side both child tiles are chain heads.
    """
    supertile = _supertile(tmp_path)
    top, bot = supertile.tiles
    top.partOfSuperTile = True
    bot.partOfSuperTile = True
    fabric = Fabric(
        fabric_dir=tmp_path,
        tile=[[top], [bot]],
        numberOfRows=2,
        numberOfColumns=1,
        superTileDic={"DSP": supertile},
        userCLKSide=Side.WEST,
        user_clk_port_per_chain=True,
    )
    writer = code_generator_factory(".v", "eFPGA")
    generateFabric(writer, fabric)
    rtl = writer.outFileName.read_text()

    assert user_clk_chain_heads(fabric) == [(0, 0), (0, 1)]
    assert ".Tile_X0Y0_UserCLK(Tile_X0Y0_UserCLK)" in rtl
    assert ".Tile_X0Y1_UserCLK(Tile_X0Y1_UserCLK)" in rtl
    assert ".Tile_X0Y0_UserCLK(UserCLK)" not in rtl


def _tile_from_rows(name: str, rows: list[str]) -> Tile:
    """Build a tile whose ports come from tile CSV port rows."""
    return make_empty_tile(
        name, [port for row in rows for port in parse_port_line(row)[0]]
    )


_TERM_ROWS = [
    "SOUTH,S1BEG,0,1,NULL,4",
    "NORTH,NULL,0,-1,N1END,4",
    "NORTH,NULL,0,-1,Ci,1",
]


@pytest.mark.parametrize(
    "rows",
    [
        ["NORTH,N1BEG,0,-1,N1END,4", "SOUTH,S1BEG,0,1,S1END,4", "NORTH,Co,0,-1,Ci,1"],
        ["NORTH,Co,0,-1,Ci,1", "SOUTH,S1BEG,0,1,S1END,4", "NORTH,N1BEG,0,-1,N1END,4"],
    ],
)
def test_neighbour_inputs_wired_by_channel_regardless_of_csv_row_order(
    rows: list[str],
    code_generator_factory: Callable[[str, str], CodeGenerator],
) -> None:
    """Each input is driven by the neighbour output of the same channel."""
    fabric = make_fabric_from_grid(
        [[_tile_from_rows("N_term", _TERM_ROWS)], [_tile_from_rows("Body", rows)]]
    )
    writer = code_generator_factory(".v", "eFPGA")
    generateFabric(writer, fabric)
    rtl = writer.outFileName.read_text()

    term = rtl[rtl.index("Tile_X0Y0_N_term") : rtl.index("Tile_X0Y1_Body (")]
    assert ".N1END(Tile_X0Y1_N1BEG)" in term
    assert ".Ci(Tile_X0Y1_Co)" in term
    body = rtl[rtl.index("Tile_X0Y1_Body (") :]
    assert ".S1END(Tile_X0Y0_S1BEG)" in body


def test_neighbour_input_without_matching_output_raises(
    code_generator_factory: Callable[[str, str], CodeGenerator],
) -> None:
    """An input whose channel the neighbour does not drive is an error."""
    body_rows = ["NORTH,N1BEG,0,-1,N1END,4", "SOUTH,S1BEG,0,1,S1END,4"]
    fabric = make_fabric_from_grid(
        [[_tile_from_rows("N_term", _TERM_ROWS)], [_tile_from_rows("Body", body_rows)]]
    )
    writer = code_generator_factory(".v", "eFPGA")

    with pytest.raises(InvalidFabricDefinition, match="Ci"):
        generateFabric(writer, fabric)
