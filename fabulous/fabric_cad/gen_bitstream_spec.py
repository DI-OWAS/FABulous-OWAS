"""Bitstream specification generation module.

This module provides functionality to generate bitstream specifications from FPGA fabric
definitions. The specification defines how configuration bits map to physical frame
locations and is used during bitstream generation.
"""

import csv
import hashlib
import os
import pickle
import string
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from fabulous.custom_exception import SpecMissMatch
from fabulous.fabric_definition.fabric import Fabric
from fabulous.fabric_definition.supertile import SuperTile
from fabulous.fabric_definition.tile import Tile
from fabulous.fabric_generator.parser.parse_configmem import parseConfigMem
from fabulous.fabulous_settings import get_context

if TYPE_CHECKING:
    from fabulous.fabric_definition.configmem import ConfigMem


# Row selects 1..30; 0 is never addressed and 31 (all ones) means "no row".
MAX_FRAME_ROWS = 30

# spec key: sha256 of each tile ConfigMem csv the spec was built from, by project path
CONFIGMEM_HASH_KEY = "ConfigMemSha256"
SPEC_NAME = "bitStreamSpec"


def config_mem_csv_path(tile: Tile | SuperTile) -> Path:
    """Return the `<tile>_ConfigMem.csv` the bitstream specification reads for `tile`.

    Parameters
    ----------
    tile : Tile | SuperTile
        The tile, or a supertile hardened as one macro.

    Returns
    -------
    Path
        The csv path, which need not exist.
    """
    if "fabric.csv" not in str(tile.tileDir):
        return tile.tileDir.parent / f"{tile.name}_ConfigMem.csv"
    # Backward compat: in the old fabric.csv-embedded layout the
    # tile's real location comes from its switch-matrix file path.
    # a supertile may have no switch matrix of its own
    if tile.switch_matrix is not None and tile.switch_matrix.matrix_file.is_file():
        return tile.switch_matrix.matrix_file.parent / f"{tile.name}_ConfigMem.csv"
    path = get_context().proj_dir / "Tile" / tile.name / f"{tile.name}_ConfigMem.csv"
    logger.warning(
        f"MatrixDir for {tile.name} is not a valid file or directory. "
        f"Assuming default path: {path}"
    )
    return path


def border_rows_have_config_bits(fabric: Fabric) -> bool:
    """Decide whether the top and bottom rows get configuration frames.

    Only the fabric's `IncludeBorderRows` parameter decides; it defaults to
    FALSE and is never switched on by config bits found in the border rows.

    Including them gives every row a frame register addressed by its 1-based
    row index, and the configuration FSM reserves the all-ones row select as
    "no row". Only rows 1 to MAX_FRAME_ROWS are addressable, so a fabric with
    border rows can have at most MAX_FRAME_ROWS rows in total, two fewer
    interior rows than without them.

    Parameters
    ----------
    fabric : Fabric
        The fabric object whose border rows are inspected.

    Returns
    -------
    bool
        True if the border rows get configuration frames.

    Raises
    ------
    ValueError
        If a border tile has configuration bits but `IncludeBorderRows` is not
        TRUE, which would leave those bits unconfigurable, or if the border rows
        are included in a fabric with more than MAX_FRAME_ROWS rows.
    """
    has_bits = bool(fabric.tile) and any(
        tile is not None and tile.globalConfigBits > 0
        for row in (fabric.tile[0], fabric.tile[-1])
        for tile in row
    )
    include_border_rows = bool(fabric.includeBorderRows)
    if has_bits and not include_border_rows:
        raise ValueError(
            "A tile in the top or bottom row has configuration bits, but "
            "IncludeBorderRows is not TRUE, so they could never be written. Set "
            f"IncludeBorderRows to TRUE (limits the fabric to {MAX_FRAME_ROWS} "
            "rows) or remove the config bits from the border tiles."
        )
    if fabric.includeBorderRows and fabric.numberOfRows > MAX_FRAME_ROWS:
        raise ValueError(
            f"The fabric has {fabric.numberOfRows} rows, but with configuration "
            f"frames in the border rows only {MAX_FRAME_ROWS} rows are "
            f"addressable ({MAX_FRAME_ROWS - 2} interior rows plus the top and "
            "bottom row). Remove rows or the border-row configuration bits."
        )
    configured_rows = fabric.numberOfRows - (0 if include_border_rows else 2)
    # Row IDs start at one; all-ones is the idle value seen by Frame_Data_Reg.
    max_configured_rows = (1 << fabric.rowSelectWidth) - 2
    if configured_rows > max_configured_rows:
        raise ValueError(
            f"The fabric requires {configured_rows} configured rows, but the "
            f"{fabric.rowSelectWidth}-bit row selector supports at most "
            f"{max_configured_rows}. Reduce the fabric height or exclude "
            "configuration-free border rows with IncludeBorderRows,FALSE."
        )
    return include_border_rows


def generateBitstreamSpec(fabric: Fabric) -> dict[str, dict]:
    """Generate the fabric's bitstream specification.

    This is needed to tell where each FASM configuration is mapped to the physical
    bitstream
    The result file will be further parsed by `bit_gen.py`.

    Parameters
    ----------
    fabric : Fabric
        The fabric object for generating the bitstream specification

    Returns
    -------
    dict[str, dict]
        The bits stream specification of the fabric.
    """
    specData = {
        CONFIGMEM_HASH_KEY: {},
        "TileMap": {},
        "TileSpecs": {},
        "TileSpecs_No_Mask": {},
        "FrameMap": {},
        "FrameMapEncode": {},
        "ArchSpecs": {
            "MaxFramesPerCol": fabric.maxFramesPerCol,
            "FrameBitsPerRow": fabric.frameBitsPerRow,
            "FrameSelectWidth": fabric.frameSelectWidth,
            "DesyncBit": fabric.desync_flag,
            "SyncHeaderHex": fabric.syncHeaderHex,
            "IncludeBorderRows": border_rows_have_config_bits(fabric),
            "MultiClkDomains": fabric.multiClkDomains,
            "FABulousVersion": version("FABulous-FPGA"),
        },
    }

    # Old specifications retain their exact shape. Encoded specifications carry
    # the actual address masks so the writer never reconstructs an RTL mapping.
    if fabric.frame_strobe_encoding.q != 1:
        specData["ArchSpecs"]["FrameStrobeEncoding"] = {
            "kind": "q_of_n",
            **fabric.frame_strobe_encoding.model_dump(),
        }
        specData["ArchSpecs"]["FrameStrobeMasks"] = list(
            fabric.frame_strobe_encoding.masks(fabric.maxFramesPerCol)
        )
    logical_frames = fabric.logical_frames_per_col

    tileMap = {}
    for y, row in enumerate(fabric.tile):
        for x, tile in enumerate(row):
            if tile is not None:
                tileMap[f"X{x}Y{y}"] = tile.name
            else:
                tileMap[f"X{x}Y{y}"] = "NULL"

    specData["TileMap"] = tileMap
    configMemList: list[ConfigMem] = []
    for y, row in enumerate(fabric.tile):
        for x, tile in enumerate(row):
            if tile is None:
                continue
            configMemPath = config_mem_csv_path(tile)
            logger.info(f"ConfigMemPath: {configMemPath}")

            if configMemPath.exists() and configMemPath.is_file():
                specData[CONFIGMEM_HASH_KEY][_project_path(configMemPath)] = _sha256(
                    configMemPath
                )
                configMemList = parseConfigMem(
                    configMemPath,
                    logical_frames,
                    fabric.frameBitsPerRow,
                    tile.globalConfigBits,
                )
            elif tile.globalConfigBits > 0:
                logger.critical(
                    f"No ConfigMem csv file found for {tile.name} which "
                    "have config bits"
                )
                configMemList = []
            else:
                logger.info(f"No config memory for {tile.name}.")
                configMemList = []

            encodeDict = [-1] * (logical_frames * fabric.frameBitsPerRow)
            maskDic = {}
            for cfm in configMemList:
                maskDic[cfm.frameIndex] = cfm.usedBitMask
                # matching the value in the configBitRanges with the reversedBitMask
                # bit 0 in bit mask is the first value in the configBitRanges
                for i, char in enumerate(cfm.usedBitMask):
                    if char == "1":
                        encodeDict[cfm.configBitRanges.pop(0)] = (
                            fabric.frameBitsPerRow - 1 - i
                        ) + fabric.frameBitsPerRow * cfm.frameIndex

            # filling the maskDic with the unused frames
            for i in range(logical_frames - len(configMemList)):
                maskDic[len(configMemList) + i] = "0" * fabric.frameBitsPerRow

            specData["FrameMap"][tile.name] = maskDic
            if tile.globalConfigBits == 0:
                logger.info(f"No config memory for X{x}Y{y}_{tile.name}.")
                specData["FrameMap"][tile.name] = {}
                specData["FrameMapEncode"][tile.name] = {}

            curBitOffset = 0
            curTileMap = {}
            curTileMapNoMask = {}

            for i, bel in enumerate(tile.bels):
                for featureKey, keyDict in bel.belFeatureMap.items():
                    for entry in (k for k in keyDict if isinstance(k, int)):
                        for v in keyDict[entry]:
                            curTileMap[f"{string.ascii_uppercase[i]}.{featureKey}"] = {
                                encodeDict[curBitOffset + v]: keyDict[entry][v]
                            }
                            curTileMapNoMask[
                                f"{string.ascii_uppercase[i]}.{featureKey}"
                            ] = {encodeDict[curBitOffset + v]: keyDict[entry][v]}
                        curBitOffset += len(keyDict[entry])

            result = tile.switch_matrix.connections
            for source, sinkList in result.items():
                controlWidth = 0
                for i, sink in enumerate(reversed(sinkList)):
                    controlWidth = (len(sinkList) - 1).bit_length()
                    controlValue = f"{len(sinkList) - 1 - i:0{controlWidth}b}"
                    pip = f"{sink}.{source}"
                    if len(sinkList) < 2:
                        curTileMap[pip] = {}
                        curTileMapNoMask[pip] = {}
                        continue

                    for c, curChar in enumerate(controlValue[::-1]):
                        if pip not in curTileMap:
                            curTileMap[pip] = {}
                            curTileMapNoMask[pip] = {}

                        curTileMap[pip][encodeDict[curBitOffset + c]] = curChar
                        curTileMapNoMask[pip][encodeDict[curBitOffset + c]] = curChar

                curBitOffset += controlWidth

            # And now we add empty config bit mappings for immutable connections
            # (i.e. wires), as nextpnr sees these the same as normal pips
            for wire in tile.wireList:
                curTileMap[f"{wire.source}.{wire.destination}"] = {}
                curTileMapNoMask[f"{wire.source}.{wire.destination}"] = {}

            specData["TileSpecs"][f"X{x}Y{y}"] = curTileMap
            specData["TileSpecs_No_Mask"][f"X{x}Y{y}"] = curTileMapNoMask

    # Supertile bitstream features. A supertile's config bits physically live in
    # its master tile's frame column (the master tile's own ConfigMem leaves those
    # bits free). Within the supertile config space the bit order is
    # [switch-matrix bits][BEL bits], matching genSuperTile()'s ST_ConfigBits
    # slicing. The BEL and switch-matrix features are added to the master tile's
    # TileSpecs entry alongside the master tile's own features.
    st_bel_count: dict[tuple[int, int], int] = {}
    for super_tile in fabric.superTileDic.values():
        if not super_tile.bels and super_tile.supertile_matrix_dir is None:
            continue

        st_config_bits = super_tile.total_config_bits

        st_encode_dict = [-1] * (logical_frames * fabric.frameBitsPerRow)
        st_mask_dic: dict[int, str] = {}
        if st_config_bits > 0:
            st_csv = super_tile.tileDir.parent / f"{super_tile.name}_ConfigMem.csv"
            specData[CONFIGMEM_HASH_KEY][_project_path(st_csv)] = _sha256(st_csv)
            st_config_mem_list = parseConfigMem(
                st_csv,
                logical_frames,
                fabric.frameBitsPerRow,
                st_config_bits,
            )
            for cfm in st_config_mem_list:
                st_mask_dic[cfm.frameIndex] = cfm.usedBitMask
                for i, char in enumerate(cfm.usedBitMask):
                    if char == "1":
                        st_encode_dict[cfm.configBitRanges.pop(0)] = (
                            fabric.frameBitsPerRow - 1 - i
                        ) + fabric.frameBitsPerRow * cfm.frameIndex

        sm_connections: dict[str, list[str]] = {}
        if super_tile.switch_matrix is not None:
            sm_connections = super_tile.switch_matrix.connections

        tx_local, ty_local = super_tile.get_master_tile_coords()

        for base_fx, base_fy, _ in fabric.iter_super_tile_placements(super_tile):
            ftx = base_fx + tx_local
            fty = base_fy + ty_local
            master_tile = fabric.tile[fty][ftx]

            frame_map = specData["FrameMap"].setdefault(master_tile.name, {})
            for frame_idx, mask in st_mask_dic.items():
                existing = frame_map.get(frame_idx, "0" * fabric.frameBitsPerRow)
                frame_map[frame_idx] = "".join(
                    "1" if a == "1" or b == "1" else "0"
                    for a, b in zip(existing, mask, strict=True)
                )

            curTileMap = specData["TileSpecs"].setdefault(f"X{ftx}Y{fty}", {})
            curTileMapNoMask = specData["TileSpecs_No_Mask"].setdefault(
                f"X{ftx}Y{fty}", {}
            )

            curBitOffset = 0
            for source, sinkList in sm_connections.items():
                controlWidth = (len(sinkList) - 1).bit_length()
                if st_config_bits == 0:
                    # No config bits — all connections are passthrough.
                    for sink in sinkList:
                        for t in (curTileMap, curTileMapNoMask):
                            t[f"{sink}.{source}"] = {}
                    continue
                for i, sink in enumerate(reversed(sinkList)):
                    pip = f"{sink}.{source}"
                    if len(sinkList) < 2:
                        for t in (curTileMap, curTileMapNoMask):
                            t[pip] = {}
                        continue
                    controlValue = f"{len(sinkList) - 1 - i:0{controlWidth}b}"
                    for c, curChar in enumerate(controlValue[::-1]):
                        for t in (curTileMap, curTileMapNoMask):
                            t.setdefault(pip, {})
                            t[pip][st_encode_dict[curBitOffset + c]] = curChar
                curBitOffset += controlWidth

            bel_coord = (ftx, fty)
            bel_offset = len(master_tile.bels) + st_bel_count.get(bel_coord, 0)
            for i, bel in enumerate(super_tile.bels):
                letter = string.ascii_uppercase[bel_offset + i]
                for featureKey, keyDict in bel.belFeatureMap.items():
                    for entry in keyDict:
                        if not isinstance(entry, int):
                            continue
                        for v in keyDict[entry]:
                            for t in (curTileMap, curTileMapNoMask):
                                t[f"{letter}.{featureKey}"] = {
                                    st_encode_dict[curBitOffset + v]: keyDict[entry][v]
                                }
                        curBitOffset += len(keyDict[entry])
            st_bel_count[bel_coord] = bel_offset + len(super_tile.bels)

    return specData


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _project_path(path: Path) -> str:
    """Return `path` relative to the project, so the spec holds no absolute paths."""
    # no symlink resolution: a tile dir may link outside the project
    return Path(
        os.path.relpath(path.absolute(), Path(get_context().proj_dir).absolute())
    ).as_posix()


def write_bitstream_spec(spec: dict, meta_dir: Path) -> None:
    """Write the spec as `bitStreamSpec.bin` (read by bit_gen) and `bitStreamSpec.csv`.

    Parameters
    ----------
    spec : dict
        The specification from `generateBitstreamSpec`.
    meta_dir : Path
        The project's `.FABulous` directory.
    """
    bin_path = meta_dir / f"{SPEC_NAME}.bin"
    logger.info(f"output file: {bin_path}")
    with bin_path.open("wb") as out_file:
        pickle.dump(spec, out_file)

    csv_path = meta_dir / f"{SPEC_NAME}.csv"
    logger.info(f"output file: {csv_path}")
    with csv_path.open("w", encoding="utf-8", newline="\n") as f:
        w = csv.writer(f)
        for key1 in spec["TileSpecs"]:
            w.writerow([key1])
            for key2, val in spec["TileSpecs"][key1].items():
                w.writerow([key2, val])


def check_configmem_hashes(spec: dict, proj_dir: Path) -> None:
    """Check that the tile ConfigMem csvs are still the ones the spec was built from.

    Parameters
    ----------
    spec : dict
        The loaded bitstream specification.
    proj_dir : Path
        The project directory its csv paths are relative to.

    Raises
    ------
    SpecMissMatch
        If a csv changed or is gone since the spec was generated.
    """
    recorded = spec.get(CONFIGMEM_HASH_KEY)
    if recorded is None:
        logger.warning(
            "The bitstream spec records no ConfigMem csv hashes (generated by an older "
            "FABulous): run gen_bitStream_spec to check it against the csvs"
        )
        return
    for rel_path, sha in recorded.items():
        path = proj_dir / rel_path
        if not path.is_file():
            raise SpecMissMatch(
                f"{path}, which the bitstream spec was built from, is gone"
            )
        if _sha256(path) != sha:
            raise SpecMissMatch(
                f"{path} changed after the bitstream spec was generated: run "
                "gen_bitStream_spec (gen_macro stitch does it) before the bitstream"
            )
