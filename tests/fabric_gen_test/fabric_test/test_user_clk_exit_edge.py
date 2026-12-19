"""Tests for `UserCLKoAtExitEdge`: no UserCLKo on tile types that feed no tile."""

import re
from collections.abc import Callable
from pathlib import Path

import pytest

from fabulous.custom_exception import InvalidSupertileDefinition
from fabulous.fabric_definition.define import Side
from fabulous.fabric_definition.fabric import Fabric
from fabulous.fabric_definition.tile import Tile
from fabulous.fabric_generator.code_generator.code_generator import CodeGenerator
from fabulous.fabric_generator.gen_fabric.gen_fabric import (
    generateFabric,
    user_clk_out_dropped_tiles,
)
from fabulous.fabric_generator.gen_fabric.gen_tile import (
    generateSuperTile,
    generateTile,
)
from fabulous.fabric_generator.parser.parse_csv import parseTilesCSV
from fabulous.fabulous_settings import init_context
from tests.fabric_gen_test.fabric_test.test_gen_fabric import _supertile


def _fabric(grid: list[list[Tile]], side: Side, at_exit_edge: bool) -> Fabric:
    return Fabric(
        fabric_dir=Path("fabric.csv"),
        tile=grid,
        numberOfRows=len(grid),
        numberOfColumns=len(grid[0]),
        userCLKSide=side,
        user_clk_out_at_exit_edge=at_exit_edge,
    )


def _fabric_rtl(
    fabric: Fabric, factory: Callable[[str, str], CodeGenerator], name: str
) -> str:
    writer = factory(".v", name)
    generateFabric(writer, fabric)
    return writer.outFileName.read_text()


def test_dropped_tiles_are_exit_edge_only(mk_tile: Callable[[str], Tile]) -> None:
    """Only a type with every instance at the exit edge drops UserCLKo.

    West entry: the clock runs east, so column 2 is the exit edge. `M` sits in
    column 1 and column 2 (mixed) and keeps its port; `N` is one row's last tile.
    """
    a, e, m, n = (mk_tile(name) for name in ("A", "E", "M", "N"))
    grid = [[a, m, e], [a, a, m], [a, n, None]]

    assert user_clk_out_dropped_tiles(_fabric(grid, Side.WEST, False)) == {"E", "N"}
    assert user_clk_out_dropped_tiles(_fabric(grid, Side.WEST, True)) == set()


def test_default_keeps_every_user_clk_out(
    mk_tile: Callable[[str], Tile],
    code_generator_factory: Callable[[str, str], CodeGenerator],
) -> None:
    """The default (TRUE) generates the same fabric as before the switch."""
    a, e = mk_tile("A"), mk_tile("E")
    grid = [[a, e]]
    default = Fabric(
        fabric_dir=Path("fabric.csv"),
        tile=grid,
        numberOfRows=1,
        numberOfColumns=2,
        userCLKSide=Side.WEST,
    )

    assert default.user_clk_out_at_exit_edge is True
    assert _fabric_rtl(default, code_generator_factory, "a") == _fabric_rtl(
        _fabric(grid, Side.WEST, True), code_generator_factory, "b"
    )


def test_fabric_without_exit_edge_user_clk_out(
    mk_tile: Callable[[str], Tile],
    code_generator_factory: Callable[[str, str], CodeGenerator],
) -> None:
    """The exit-edge tile gets no UserCLKo wire or pin; the chain is unchanged."""
    a, e = mk_tile("A"), mk_tile("E")
    rtl = _fabric_rtl(
        _fabric([[a, e]], Side.WEST, False), code_generator_factory, "eFPGA"
    )

    assert "Tile_X1Y0_UserCLKo" not in rtl
    assert re.search(r"wire\s+Tile_X0Y0_UserCLKo\s*;", rtl)
    exit_tile = rtl[rtl.index("Tile_X1Y0_E") :]
    assert ".UserCLK(Tile_X0Y0_UserCLKo)" in exit_tile
    assert ".UserCLKo(" not in exit_tile


def _lut4ab(project: Path) -> Tile:
    init_context(project)
    (tile,) = parseTilesCSV(project / "Tile" / "LUT4AB" / "LUT4AB.csv")[0]
    return tile


def test_tile_without_user_clk_out(
    project: Path, code_generator_factory: Callable[[str, str], CodeGenerator]
) -> None:
    """`user_clk_out=False` drops the UserCLKo port and the pass buffer only."""
    tile = _lut4ab(project)
    keep = code_generator_factory(".v", "keep")
    generateTile(keep, tile)
    drop = code_generator_factory(".v", "drop")
    generateTile(drop, tile, user_clk_out=False)
    kept, dropped = keep.outFileName.read_text(), drop.outFileName.read_text()

    assert "UserCLKo" in kept
    assert "clk_buf" in kept
    assert "UserCLKo" not in dropped
    assert "clk_buf" not in dropped
    # every UserCLK use stays except the pass buffer input
    clk_uses = re.compile(r"\bUserCLK\b")
    assert len(clk_uses.findall(kept)) - 1 == len(clk_uses.findall(dropped))


@pytest.mark.parametrize(
    ("side", "dropped", "ports"),
    [
        # west entry: both subtiles end their row
        (Side.WEST, {"DSP_top", "DSP_bot"}, []),
        # south entry: DSP_bot feeds DSP_top inside the wrapper, DSP_top ends it
        (Side.SOUTH, {"DSP_top"}, []),
        (Side.SOUTH, set(), ["Tile_X0Y0_UserCLKo"]),
    ],
)
def test_supertile_without_user_clk_out(
    tmp_path: Path,
    code_generator_factory: Callable[[str, str], CodeGenerator],
    side: Side,
    dropped: set[str],
    ports: list[str],
) -> None:
    """The wrapper exposes UserCLKo only for kept subtiles at its exit side."""
    writer = code_generator_factory(".v", "DSP")
    generateSuperTile(
        writer,
        _supertile(tmp_path),
        user_clk_side=side,
        user_clk_out_dropped=frozenset(dropped),
    )
    rtl = writer.outFileName.read_text()

    assert re.findall(r"output\s+(\w+UserCLKo)\b", rtl) == ports
    for name in dropped:
        inst = re.search(rf"\bTile_X\d+Y\d+_{name}\s*\((.*?)\);", rtl, re.DOTALL)
        assert inst is not None
        assert ".UserCLKo(" not in inst[1]
    if side == Side.SOUTH:
        # the internal chain from DSP_bot to DSP_top stays
        assert ".UserCLK(Tile_X0Y1_UserCLKo)" in rtl


def test_supertile_dropped_subtile_with_successor_raises(
    tmp_path: Path, code_generator_factory: Callable[[str, str], CodeGenerator]
) -> None:
    """A subtile that clocks the next subtile cannot lose its UserCLKo."""
    writer = code_generator_factory(".v", "DSP")
    with pytest.raises(InvalidSupertileDefinition, match="DSP_bot"):
        generateSuperTile(
            writer,
            _supertile(tmp_path),
            user_clk_side=Side.SOUTH,
            user_clk_out_dropped=frozenset({"DSP_bot"}),
        )


def test_fabric_supertile_without_exit_edge_user_clk_out(
    tmp_path: Path, code_generator_factory: Callable[[str, str], CodeGenerator]
) -> None:
    """A supertile in the last column connects no UserCLKo at fabric level."""
    supertile = _supertile(tmp_path)
    top, bot = supertile.tiles
    top.partOfSuperTile = True
    bot.partOfSuperTile = True
    fabric = _fabric([[top], [bot]], Side.WEST, False)
    fabric.superTileDic = {"DSP": supertile}

    assert user_clk_out_dropped_tiles(fabric) == {"DSP_top", "DSP_bot"}
    rtl = _fabric_rtl(fabric, code_generator_factory, "eFPGA")
    assert "UserCLKo" not in rtl
