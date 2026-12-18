"""Tests for bitstream specification generation.

Three layers of coverage:

* Unit tests for :func:`border_rows_have_config_bits`, the border-row check
  behind the ``IncludeBorderRows`` archspec flag.
* Integration tests that run the real generator on a fully generated demo fabric
  and assert the whole specification is internally consistent.
* Bit-offset tests: ``generateBitstreamSpec`` assigns configuration-bit offsets
  while iterating a tile's BEL feature map, switch-matrix sources, and wire
  list. Those offsets must mirror the order in which the fabric HDL wires its
  config bits: ``genTileSwitchMatrix`` walks ``parseMatrix``'s connections in
  insertion order and assigns ``ConfigBits`` positions accordingly, so the spec
  has to follow the same insertion order to stay aligned with the generated
  hardware.
"""

import pickle
import shutil
from pathlib import Path

import pytest
from pytest_mock import MockerFixture

from fabulous.custom_exception import SpecMissMatch
from fabulous.fabric_cad.gen_bitstream_spec import (
    CONFIGMEM_HASH_KEY,
    border_rows_have_config_bits,
    check_configmem_hashes,
    config_mem_csv_path,
    generateBitstreamSpec,
    write_bitstream_spec,
)
from fabulous.fabric_definition.bel import Bel
from fabulous.fabric_definition.define import Direction
from fabulous.fabric_definition.fabric import Fabric
from fabulous.fabric_definition.frame_strobe import FrameStrobeEncoding
from fabulous.fabric_definition.switch_matrix import SwitchMatrix
from fabulous.fabric_definition.tile import Tile
from fabulous.fabric_definition.wire import Wire
from fabulous.fabric_generator.code_generator.code_generator_Verilog import (
    VerilogCodeGenerator,
)
from fabulous.fabric_generator.gen_fabric.gen_top_wrapper import generateTopWrapper
from fabulous.fabulous_repl.fabulous_repl import FABulousREPL
from tests.conftest import (
    VERILOG_SOURCE_PATH,
    make_empty_tile,
    make_fabric_from_grid,
    run_cmd,
)


def _fabric_from_bits(grid: list[list[int | None]]) -> Fabric:
    """Build a real Fabric from a grid of per-tile config-bit counts.

    Parameters
    ----------
    grid : list[list[int | None]]
        Per-tile ``globalConfigBits``; ``None`` marks an empty (NULL) cell.

    Returns
    -------
    Fabric
        A real Fabric whose tiles report the requested config-bit counts.
    """
    tile_grid: list[list[object]] = [
        [
            None if bits is None else make_empty_tile(f"T{y}_{x}", config_bits=bits)
            for x, bits in enumerate(row)
        ]
        for y, row in enumerate(grid)
    ]
    return make_fabric_from_grid(tile_grid)


@pytest.mark.parametrize(
    ("grid", "has_bits"),
    [
        ([[0, 0], [127, 127], [0, 0]], False),  # config only in interior row
        ([[127, 0], [127, 127], [0, 0]], True),  # top row has config
        ([[0, 0], [127, 127], [0, 127]], True),  # bottom row has config
        ([[5, 5], [0, 0], [5, 5]], True),  # both border rows have config
        ([[None, None], [127, 127], [None, None]], False),  # border rows all NULL
        ([[0, None], [127, 127], [None, 42]], True),  # NULL mixed with config
        ([[127, 127]], True),  # single row counts as both borders
        ([[0, 0]], False),  # single zero-config row
        ([[1]], True),  # single tile, single bit
        ([[0], [0], [0]], False),  # tall single-column, no config
    ],
)
def test_border_rows_have_config_bits(
    grid: list[list[int | None]], has_bits: bool
) -> None:
    """Border config bits never enable the border rows; without the flag they fail."""
    fabric = _fabric_from_bits(grid)
    if has_bits:
        with pytest.raises(ValueError, match="IncludeBorderRows is not TRUE"):
            border_rows_have_config_bits(fabric)
    else:
        assert border_rows_have_config_bits(fabric) is False


def test_border_rows_have_config_bits_empty_fabric() -> None:
    """An empty tile grid reports no border config bits."""
    fabric = make_fabric_from_grid([])
    assert border_rows_have_config_bits(fabric) is False


def test_border_rows_have_config_bits_interior_ignored() -> None:
    """Config bits confined to interior rows never flip the flag on."""
    grid = [[0, 0, 0]] + [[127, 127, 127]] * 5 + [[0, 0, 0]]
    fabric = _fabric_from_bits(grid)
    assert border_rows_have_config_bits(fabric) is False


@pytest.mark.parametrize(
    ("grid", "override", "expected"),
    [
        ([[0, 0], [127, 127], [0, 0]], True, True),  # forced on without bits
        ([[0, 0], [127, 127], [0, 0]], False, False),
        ([[5, 0], [127, 127], [0, 0]], True, True),
    ],
)
def test_border_rows_override(
    grid: list[list[int | None]], override: bool, expected: bool
) -> None:
    """An explicit `IncludeBorderRows` replaces the detected value."""
    fabric = _fabric_from_bits(grid)
    fabric.includeBorderRows = override
    assert border_rows_have_config_bits(fabric) is expected


def test_border_rows_override_off_with_bits_raises() -> None:
    """Forcing border rows off while a border tile has config bits fails."""
    fabric = _fabric_from_bits([[5, 0], [127, 127], [0, 0]])
    fabric.includeBorderRows = False
    with pytest.raises(ValueError, match="IncludeBorderRows is not TRUE"):
        border_rows_have_config_bits(fabric)


@pytest.mark.parametrize(
    ("rows", "border_bits", "override", "raises"),
    [
        (30, 5, True, False),  # border rows at the row-select limit
        (31, 5, True, True),  # one row too many
        (31, 0, True, True),  # one row too many, no border bits
        (32, 0, False, False),  # border rows off: 30 interior frame rows
    ],
)
def test_border_rows_row_limit(
    rows: int, border_bits: int, override: bool, raises: bool
) -> None:
    """Border-row frames cap the fabric at 30 addressable rows."""
    grid = [[border_bits]] + [[127]] * (rows - 2) + [[0]]
    fabric = _fabric_from_bits(grid)
    fabric.includeBorderRows = override
    if raises:
        with pytest.raises(ValueError, match="only 30 rows are addressable"):
            border_rows_have_config_bits(fabric)
    else:
        border_rows_have_config_bits(fabric)


@pytest.mark.parametrize(("q", "n"), [(1, 20), (2, 6)])
@pytest.mark.parametrize(
    ("height", "override", "border_bits", "error"),
    [
        (31, True, 1, "only 30 rows are addressable"),
        (32, True, 0, "only 30 rows are addressable"),
        (31, None, 1, "IncludeBorderRows is not TRUE"),
    ],
)
def test_generators_reject_unaddressable_rows(
    tmp_path: Path,
    q: int,
    n: int,
    height: int,
    override: bool | None,
    border_bits: int,
    error: str,
) -> None:
    """Both generators reject idle-row collisions and counter overflow early."""
    fabric = _fabric_from_bits([[border_bits]] + [[0]] * (height - 1))
    fabric.includeBorderRows = override
    fabric.frame_strobe_encoding = FrameStrobeEncoding(q=q, n=n)
    with pytest.raises(ValueError, match=error):
        generateBitstreamSpec(fabric)
    writer = VerilogCodeGenerator()
    writer.outFileName = tmp_path / "eFPGA_top.v"
    with pytest.raises(ValueError, match=error):
        generateTopWrapper(writer, fabric)
    assert not writer.outFileName.exists()


@pytest.mark.parametrize(("q", "n"), [(1, 20), (2, 6)])
@pytest.mark.parametrize(
    ("height", "override", "border_bits", "expected"),
    [
        (30, True, 1, True),
        (30, True, 0, True),
        (32, None, 0, False),
        (32, False, 0, False),
    ],
)
def test_maximum_configured_rows_remain_supported(
    tmp_path: Path,
    q: int,
    n: int,
    height: int,
    override: bool | None,
    border_bits: int,
    expected: bool,
) -> None:
    """The legal 30-row limit is shared by border detection and wrapper sizing."""
    fabric = _fabric_from_bits([[border_bits]] + [[0]] * (height - 1))
    fabric.includeBorderRows = override
    fabric.frame_strobe_encoding = FrameStrobeEncoding(q=q, n=n)
    assert border_rows_have_config_bits(fabric) is expected
    shutil.copy(VERILOG_SOURCE_PATH / "Fabric" / "eFPGA_Config.v", tmp_path)
    writer = VerilogCodeGenerator()
    writer.outFileName = tmp_path / "eFPGA_top.v"
    generateTopWrapper(writer, fabric)
    rtl = writer.outFileName.read_text()
    compact_rtl = "".join(rtl.split())
    assert "parameterNumberOfRows=30," in compact_rtl
    assert compact_rtl.count("Frame_Data_Reg#(") == 30
    if not border_bits:
        spec = generateBitstreamSpec(fabric)
        assert spec["ArchSpecs"]["IncludeBorderRows"] is expected


@pytest.fixture
def generated_fabric(cli: FABulousREPL) -> Fabric:
    """Return the fully generated demo fabric bound to the CLI fixture."""
    run_cmd(cli, "gen_fabric")
    return cli.fabulousAPI.fabric


def _all_tile_locations(fabric: Fabric) -> set[str]:
    """Return every ``XxYy`` location string in the fabric grid."""
    return {f"X{x}Y{y}" for y, row in enumerate(fabric.tile) for x, _ in enumerate(row)}


def test_spec_is_internally_consistent(generated_fabric: Fabric) -> None:
    """The spec for a real fabric is complete and self-consistent."""
    fabric = generated_fabric
    spec = generateBitstreamSpec(fabric)

    arch = spec["ArchSpecs"]
    assert arch["FrameBitsPerRow"] == fabric.frameBitsPerRow
    assert arch["MaxFramesPerCol"] == fabric.maxFramesPerCol
    assert arch["FrameSelectWidth"] == fabric.frameSelectWidth
    assert arch["DesyncBit"] == fabric.desync_flag
    # the flag must mirror the detector on the actual fabric
    assert arch["IncludeBorderRows"] == border_rows_have_config_bits(fabric)
    assert arch["MultiClkDomains"] == fabric.multiClkDomains

    # TileMap covers the whole grid; NULL cells are mapped but carry no specs
    assert set(spec["TileMap"]) == _all_tile_locations(fabric)
    for loc, name in spec["TileMap"].items():
        if name == "NULL":
            assert loc not in spec["TileSpecs"]
        else:
            assert loc in spec["TileSpecs"]
            assert loc in spec["TileSpecs_No_Mask"]
            # masked and unmasked views describe the same features
            assert set(spec["TileSpecs"][loc]) == set(spec["TileSpecs_No_Mask"][loc])

    # FrameMap is keyed by the names of every placed (non-NULL) tile
    grid_names = {t.name for row in fabric.tile for t in row if t is not None}
    assert set(spec["FrameMap"]) == grid_names

    # every config bit resolves to a real frame position (no unassigned -1 leaks)
    max_bit = fabric.frameBitsPerRow * fabric.maxFramesPerCol
    for loc, features in spec["TileSpecs"].items():
        for feature, bits in features.items():
            for bit_index in bits:
                assert 0 <= bit_index < max_bit, (
                    f"{loc}.{feature} maps to invalid frame bit {bit_index}"
                )


def test_border_rows_excluded_for_demo_fabric(generated_fabric: Fabric) -> None:
    """The demo fabric terminates top/bottom rows, so the flag stays off."""
    spec = generateBitstreamSpec(generated_fabric)
    assert spec["ArchSpecs"]["IncludeBorderRows"] is False


def test_multi_clk_domains_defaults_off(generated_fabric: Fabric) -> None:
    """MultiClkDomains defaults to False for a plain fabric."""
    spec = generateBitstreamSpec(generated_fabric)
    assert spec["ArchSpecs"]["MultiClkDomains"] is False


def test_multi_clk_domains_flag_propagates(generated_fabric: Fabric) -> None:
    """Setting the fabric flag propagates into the spec's ArchSpecs."""
    fabric = generated_fabric
    fabric.multiClkDomains = True
    spec = generateBitstreamSpec(fabric)
    assert spec["ArchSpecs"]["MultiClkDomains"] is True


def test_config_tile_in_border_row_sets_flag(generated_fabric: Fabric) -> None:
    """A config-bearing tile in the top row is framed once the flag is set."""
    fabric = generated_fabric
    fabric.includeBorderRows = True
    config_tile = next(
        tile
        for row in fabric.tile
        for tile in row
        if tile is not None and tile.globalConfigBits > 0
    )
    # replace a placed cell in the top border row with the config-bearing tile
    top_row = fabric.tile[0]
    target_x = next(x for x, tile in enumerate(top_row) if tile is not None)
    top_row[target_x] = config_tile

    spec = generateBitstreamSpec(fabric)

    assert spec["ArchSpecs"]["IncludeBorderRows"] is True
    assert f"X{target_x}Y0" in spec["TileSpecs"]


# Fabric.__post_init__ mandates 20 frames x 32 bits. Park all used config bits
# in frame 0 so encodeDict[0:_USED_BITS] resolve to distinct physical positions
# (frame 0 bit i -> 31 - i); that makes a wrong offset assignment observable
# instead of collapsing onto the unused -1 sentinel.
_FRAME_BITS = 32
_MAX_FRAMES = 20
_USED_BITS = 6
_TILE_NAME = "TESTTILE"
_DESTS = ["D0", "D1"]

# Three BEL features consuming four config bits (F_B is a two-bit feature) plus
# two switch-matrix sources consuming one control bit each => 6 global config
# bits, matching matrixConfigBits (2) + bel.configBit (4).
_FEATURE_MAP = {
    "F_A": {0: {0: "1"}},
    "F_B": {0: {0: "0", 1: "1"}},
    "F_C": {0: {0: "1"}},
}
_SOURCES = ["S0", "S1"]


def _write_configmem(path: Path) -> None:
    """Write a 20-frame ConfigMem CSV with all used bits in frame 0.

    Parameters
    ----------
    path : Path
        Destination CSV path.
    """
    header = (
        "frame_name,frame_index,bits_used_in_frame,used_bits_mask,ConfigBits_ranges"
    )
    mask = "1" * _USED_BITS + "0" * (_FRAME_BITS - _USED_BITS)
    rows = [header, f"frame0,0,{_USED_BITS},{mask},0:{_USED_BITS - 1}"]
    for index in range(1, _MAX_FRAMES):
        rows.append(f"frame{index},{index},0,{'0' * _FRAME_BITS},NULL")
    path.write_text("\n".join(rows) + "\n")


def _write_matrix(path: Path, sources: list[str]) -> None:
    """Write a switch-matrix CSV wiring every source to every destination.

    Parameters
    ----------
    path : Path
        Destination CSV path.
    sources : list[str]
        Source rows, written in the given order so the test can vary it.
    """
    lines = [f"{_TILE_NAME}," + ",".join(_DESTS)]
    for source in sources:
        lines.append(f"{source}," + ",".join(["1"] * len(_DESTS)))
    path.write_text("\n".join(lines) + "\n")


def _natural_wires() -> list[Wire]:
    """Return the wire list used by the tests.

    Returns
    -------
    list[Wire]
        Two immutable wires in their declared insertion order.
    """
    return [
        Wire(Direction.JUMP, "W_A", 0, 0, "W_B", "", ""),
        Wire(Direction.JUMP, "W_C", 0, 0, "W_D", "", ""),
    ]


def _build_fabric(
    root: Path,
    name: str,
    feature_map: dict[str, dict],
    sources: list[str],
    wires: list[Wire],
) -> Fabric:
    """Build a single-tile fabric backed by on-disk ConfigMem and matrix CSVs.

    Parameters
    ----------
    root : Path
        Temporary root directory; each fabric gets its own ``name`` subtree so
        their CSV files do not clobber one another.
    name : str
        Subdirectory name isolating this fabric's CSV files.
    feature_map : dict[str, dict]
        BEL feature map populating the single BEL.
    sources : list[str]
        Switch-matrix source rows, in the desired insertion order.
    wires : list[Wire]
        Immutable wire connections, in the desired insertion order.

    Returns
    -------
    Fabric
        A 1x1 fabric whose only tile carries the supplied feature map, switch
        matrix, and wire list.
    """
    tile_dir = root / name / _TILE_NAME
    tile_dir.mkdir(parents=True, exist_ok=True)

    _write_configmem(tile_dir / f"{_TILE_NAME}_ConfigMem.csv")
    matrix_path = tile_dir / f"{_TILE_NAME}_switch_matrix.csv"
    _write_matrix(matrix_path, sources)

    bel = Bel(
        src=tile_dir / "LUTA.v",
        prefix="",
        module_name="LUTA",
        internal=[],
        external=[],
        configPort=[],
        sharedPort=[],
        configBit=4,
        belMap=feature_map,
        userCLK=False,
        ports_vectors={},
        carry={},
        localShared={},
    )

    tile = Tile(
        name=_TILE_NAME,
        ports=[],
        bels=[bel],
        tileDir=tile_dir / f"{_TILE_NAME}.csv",
        switch_matrix=SwitchMatrix.from_file(matrix_path, _TILE_NAME),
        gen_ios=[],
        userCLK=False,
    )
    tile.wireList = wires

    fabric = Fabric(fabric_dir=root)
    fabric.tile = [[tile]]
    fabric.numberOfRows = 1
    fabric.numberOfColumns = 1
    # The only tile is also the border row, so its config bits need the flag.
    fabric.includeBorderRows = True
    return fabric


def test_bitstream_spec_is_deterministic(tmp_path: Path) -> None:
    """Identical fabric content yields an identical spec across runs."""
    first = _build_fabric(
        tmp_path,
        "first",
        feature_map=_FEATURE_MAP,
        sources=_SOURCES,
        wires=_natural_wires(),
    )
    second = _build_fabric(
        tmp_path,
        "second",
        feature_map=_FEATURE_MAP,
        sources=_SOURCES,
        wires=_natural_wires(),
    )

    spec_first = generateBitstreamSpec(first)
    spec_second = generateBitstreamSpec(second)

    # both fabrics sit in one project: their csvs differ only in the recorded path
    hashes_first = spec_first.pop(CONFIGMEM_HASH_KEY)
    hashes_second = spec_second.pop(CONFIGMEM_HASH_KEY)
    assert sorted(hashes_first.values()) == sorted(hashes_second.values())
    assert spec_first == spec_second
    # Guard against a vacuous pass: the tile spec must actually be populated.
    assert spec_first["TileSpecs"]["X0Y0"]


def test_bitstream_spec_assigns_bit_offsets_in_insertion_order(
    tmp_path: Path,
) -> None:
    """Each feature/pip maps to the config bit implied by its insertion order.

    Frame 0 maps config bits 0..5 to physical positions 31..26. The three BEL
    features consume offsets 0..3 and the two switch-matrix sources consume
    offsets 4..5, in the order the parsers populate them, so the encoding below
    is fully determined.
    """
    fabric = _build_fabric(
        tmp_path,
        "golden",
        feature_map=_FEATURE_MAP,
        sources=_SOURCES,
        wires=_natural_wires(),
    )

    tile_spec = generateBitstreamSpec(fabric)["TileSpecs"]["X0Y0"]

    assert tile_spec["A.F_A"] == {31: "1"}
    # F_B is a two-bit feature; only the highest bit survives the per-bit
    # overwrite, landing on offset 2 -> physical position 29.
    assert tile_spec["A.F_B"] == {29: "1"}
    assert tile_spec["A.F_C"] == {28: "1"}
    assert tile_spec["D0.S0"] == {27: "0"}
    assert tile_spec["D1.S0"] == {27: "1"}
    assert tile_spec["D0.S1"] == {26: "0"}
    assert tile_spec["D1.S1"] == {26: "1"}
    # Immutable wires emit empty bit maps.
    assert tile_spec["W_A.W_B"] == {}
    assert tile_spec["W_C.W_D"] == {}


def test_config_mem_csv_path_of_supertile_without_matrix(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    """A legacy-layout supertile without a switch matrix gets the default path."""
    mocker.patch(
        "fabulous.fabric_cad.gen_bitstream_spec.get_context",
        return_value=mocker.Mock(proj_dir=tmp_path),
    )
    tile = mocker.Mock(tileDir=tmp_path / "fabric.csv", switch_matrix=None)
    tile.name = "DSP"
    assert config_mem_csv_path(tile) == tmp_path / "Tile" / "DSP" / "DSP_ConfigMem.csv"


def test_spec_records_the_configmem_csv_hashes(
    cli: FABulousREPL, generated_fabric: Fabric
) -> None:
    """The spec names each csv by project path, and a changed or lost csv is caught."""
    spec = generateBitstreamSpec(generated_fabric)
    recorded = spec[CONFIGMEM_HASH_KEY]
    assert recorded
    assert all(not Path(p).is_absolute() for p in recorded)
    check_configmem_hashes(spec, cli.projectDir)
    first = cli.projectDir / next(iter(recorded))
    first.write_text(first.read_text() + "\n")
    with pytest.raises(SpecMissMatch, match="changed after"):
        check_configmem_hashes(spec, cli.projectDir)
    first.unlink()
    with pytest.raises(SpecMissMatch, match="is gone"):
        check_configmem_hashes(spec, cli.projectDir)


def test_spec_without_hashes_is_not_checked(tmp_path: Path) -> None:
    """A spec from an older FABulous only warns."""
    check_configmem_hashes({"TileMap": {}}, tmp_path)


def test_write_bitstream_spec(tmp_path: Path) -> None:
    """bit_gen's pickle and the csv view are written."""
    spec = {CONFIGMEM_HASH_KEY: {}, "TileSpecs": {"X0Y0": {"A": 1}}}
    write_bitstream_spec(spec, tmp_path)
    assert pickle.loads((tmp_path / "bitStreamSpec.bin").read_bytes()) == spec
    assert (tmp_path / "bitStreamSpec.csv").read_text().splitlines() == ["X0Y0", "A,1"]
