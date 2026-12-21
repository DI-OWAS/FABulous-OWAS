"""Fabric generation module for FABulous FPGA architecture.

This module generates the top-level RTL description of an FPGA fabric, handling
tile instantiation, interconnect wiring, and configuration infrastructure. The
generated fabric uses a flat description approach for easier debugging and
verification.

Key features:
- Flat fabric instantiation with direct tile-to-tile connections
- Support for both FlipFlop chain and Frame-based configuration
- External I/O port handling for BEL connections
- Supertile support for hierarchical tile organization
- Configuration data distribution and management
"""

from collections.abc import Generator

from loguru import logger

from fabulous.custom_exception import InvalidFabricDefinition
from fabulous.fabric_definition.define import (
    IO,
    USER_CLK_PREDECESSOR,
    ConfigBitMode,
    Direction,
    grid_at,
)
from fabulous.fabric_definition.fabric import Fabric, resolve_wire_pair
from fabulous.fabric_definition.supertile import SuperTile
from fabulous.fabric_definition.tile import Tile
from fabulous.fabric_generator.code_generator.code_generator import CodeGenerator
from fabulous.fabric_generator.code_generator.code_generator_VHDL import (
    VHDLCodeGenerator,
)

# (side port getter, neighbour dx, dy) for the four fabric edges. Each side's
# local INPUT ports pair with the same-side OUTPUT ports of the neighbour at the
# given offset; dy grows downward (south).
_SIDE_INPUT_CONNECTIONS = (
    (Tile.getNorthPorts, 0, 1),  # north input <- south neighbour
    (Tile.getEastPorts, -1, 0),  # east input  <- west neighbour
    (Tile.getSouthPorts, 0, -1),  # south input <- north neighbour
    (Tile.getWestPorts, 1, 0),  # west input  <- east neighbour
)


def iter_super_tile_anchors(
    fabric: Fabric,
) -> Generator[tuple[int, int, SuperTile], None, None]:
    """Yield `(anchor_x, anchor_y, superTile)` for every supertile placement.

    The anchor is the first non-NULL child tile in row-major order for each
    placement -- the same position at which `generateFabric` instantiates the
    supertile wrapper.

    Parameters
    ----------
    fabric : Fabric
        The fabric whose grid is scanned for supertile placements.

    Yields
    ------
    tuple[int, int, SuperTile]
        The anchor `(x, y)` and the `SuperTile` placed there.
    """
    for base_fx, base_fy, superTile in fabric.iter_super_tile_placements():
        for ly, row in enumerate(superTile.tileMap):
            for lx, tile in enumerate(row):
                if tile is not None:
                    yield base_fx + lx, base_fy + ly, superTile
                    break
            else:
                continue
            break


def user_clk_chain_heads(fabric: Fabric) -> list[tuple[int, int]]:
    """Return the `(x, y)` of every tile that starts a UserCLK chain.

    A chain head has no tile on its clock entry side (`fabric.userCLKSide`), so its
    UserCLK comes from a fabric port rather than a neighbour's UserCLKo.

    Parameters
    ----------
    fabric : Fabric
        The fabric whose grid is scanned.

    Returns
    -------
    list[tuple[int, int]]
        Chain head coordinates in row-major order.
    """
    dx, dy = USER_CLK_PREDECESSOR[fabric.userCLKSide]
    heads = []
    for y, row in enumerate(fabric.tile):
        for x, tile in enumerate(row):
            if tile is not None and grid_at(fabric.tile, x + dx, y + dy) is None:
                heads.append((x, y))
    return heads


def user_clk_out_dropped_tiles(fabric: Fabric) -> frozenset[str]:
    """Return the tile types that get no UserCLKo port and no clock pass buffer.

    With `fabric.user_clk_out_at_exit_edge` False, a tile type qualifies when no
    instance has a tile on its clock exit side, so its UserCLKo drives nothing. A
    type with both kinds of instance keeps the port, so a type never splits into two
    variants. Supertile subtiles count as their own tile types.

    Parameters
    ----------
    fabric : Fabric
        The fabric whose grid is scanned.

    Returns
    -------
    frozenset[str]
        Names of the tile types without UserCLKo; empty when the switch is True or
        UserCLK is disabled.
    """
    if fabric.user_clk_out_at_exit_edge or fabric.disableUserCLK:
        return frozenset()
    dx, dy = USER_CLK_PREDECESSOR[fabric.userCLKSide]
    at_exit_edge: set[str] = set()
    with_successor: set[str] = set()
    for y, row in enumerate(fabric.tile):
        for x, tile in enumerate(row):
            if tile is None:
                continue
            if grid_at(fabric.tile, x - dx, y - dy) is None:
                at_exit_edge.add(tile.name)
            else:
                with_successor.add(tile.name)
    for name in sorted(at_exit_edge & with_successor):
        logger.info(
            f"Tile {name} keeps UserCLKo: some instances feed a successor, others "
            "sit at the clock exit edge"
        )
    return frozenset(at_exit_edge - with_successor)


def user_clk_head_net(fabric: Fabric, x: int, y: int) -> str:
    """Return the fabric net that drives the UserCLK of chain head `(x, y)`.

    Parameters
    ----------
    fabric : Fabric
        The fabric the chain head belongs to.
    x : int
        Column of the chain head.
    y : int
        Row of the chain head.

    Returns
    -------
    str
        `Tile_X{x}Y{y}_UserCLK` with `fabric.user_clk_port_per_chain`, else the
        shared `UserCLK` port.
    """
    if fabric.user_clk_port_per_chain:
        return f"Tile_X{x}Y{y}_UserCLK"
    return "UserCLK"


def generateFabric(writer: CodeGenerator, fabric: Fabric) -> None:
    """Generate the fabric.

    This function creates a flat description of the FPGA fabric by instantiating all
    tiles and connecting them based on the provided fabric definition. It handles the
    generation of top-level I/O ports, wiring between adjacent tiles, and the
    configuration infrastructure (either Frame-based or FlipFlop chain).
    """
    # we first scan all tiles if those have IOs that have to go to top
    # the order of this scan is later maintained when instantiating the actual tiles
    # header
    fabricName = fabric.name
    writer.addHeader(fabricName)
    writer.addParameterStart(indentLevel=1)
    writer.addParameter(
        "MaxFramesPerCol", "integer", fabric.maxFramesPerCol, indentLevel=2
    )
    writer.addParameter(
        "FrameBitsPerRow", "integer", fabric.frameBitsPerRow, indentLevel=2
    )
    writer.addParameterEnd(indentLevel=1)
    writer.addPortStart(indentLevel=1)
    for y, row in enumerate(fabric.tile):
        for x, tile in enumerate(row):
            if tile is not None:
                for bel in tile.bels:
                    for i in bel.externalInput:
                        writer.addPortScalar(
                            f"Tile_X{x}Y{y}_{i}", IO.INPUT, indentLevel=2
                        )
                        writer.addComment("EXTERNAL", onNewLine=False)
                    for i in bel.externalOutput:
                        writer.addPortScalar(
                            f"Tile_X{x}Y{y}_{i}", IO.OUTPUT, indentLevel=2
                        )
                        writer.addComment("EXTERNAL", onNewLine=False)

    # supertile-level BEL external ports (the BEL lives in the wrapper, not a
    # child tile); declare them at the wrapper's anchor coordinates.
    for ax, ay, superTile in iter_super_tile_anchors(fabric):
        for bel in superTile.bels:
            for i in bel.externalInput:
                writer.addPortScalar(f"Tile_X{ax}Y{ay}_{i}", IO.INPUT, indentLevel=2)
                writer.addComment("EXTERNAL", onNewLine=False)
            for i in bel.externalOutput:
                writer.addPortScalar(f"Tile_X{ax}Y{ay}_{i}", IO.OUTPUT, indentLevel=2)
                writer.addComment("EXTERNAL", onNewLine=False)

    if fabric.configBitMode == ConfigBitMode.FRAME_BASED:
        writer.addPortVector(
            "FrameData",
            IO.INPUT,
            f"(FrameBitsPerRow*{fabric.numberOfRows})-1",
            indentLevel=2,
        )
        writer.addComment("CONFIG_PORT", onNewLine=False)
        writer.addPortVector(
            "FrameStrobe",
            IO.INPUT,
            f"(MaxFramesPerCol*{fabric.numberOfColumns})-1",
            indentLevel=2,
        )
        writer.addComment("CONFIG_PORT", onNewLine=False)

    if not fabric.disableUserCLK:
        if fabric.user_clk_port_per_chain:
            for x, y in user_clk_chain_heads(fabric):
                writer.addPortScalar(
                    user_clk_head_net(fabric, x, y), IO.INPUT, indentLevel=2
                )
        else:
            writer.addPortScalar("UserCLK", IO.INPUT, indentLevel=2)

    writer.addPortEnd()
    writer.addHeaderEnd(fabricName)
    writer.addDesignDescriptionStart(fabricName)
    writer.addNewLine()

    if isinstance(writer, VHDLCodeGenerator):
        # Declare a component per entity the fabric body instantiates: regular
        # tiles by their own name, supertiles by the wrapper name. Subtiles are
        # instantiated inside the wrapper, not the fabric, so they are skipped.
        # Every tile HDL lives at Tile/<name>/<name>.vhdl under the project root
        # (fabric_dir is the fabric.csv, so its parent is that root). This is
        # correct for both per-tile CSVs and the legacy inline fabric.csv, where
        # every tileDir is the fabric.csv itself rather than a per-tile directory.
        tileRoot = fabric.fabric_dir.parent / "Tile"
        for tile in fabric.tileDic.values():
            if tile.partOfSuperTile:
                continue
            writer.addComponentDeclarationForFile(
                str(tileRoot / tile.name / f"{tile.name}.vhdl")
            )
        for superTile in fabric.superTileDic.values():
            writer.addComponentDeclarationForFile(
                str(tileRoot / superTile.name / f"{superTile.name}.vhdl")
            )

    # VHDL signal declarations
    writer.addComment("signal declarations", onNewLine=True, end="\n")

    user_clk_out_dropped = user_clk_out_dropped_tiles(fabric)
    if not fabric.disableUserCLK:
        for y, row in enumerate(fabric.tile):
            for x, tile in enumerate(row):
                if tile is not None and tile.name in user_clk_out_dropped:
                    continue
                writer.addConnectionScalar(f"Tile_X{x}Y{y}_UserCLKo")

    writer.addComment("configuration signal declarations", onNewLine=True, end="\n")

    if fabric.configBitMode == "FlipFlopChain":
        tileCounter = 0
        for row in fabric.tile:
            for t in row:
                if t is not None:
                    tileCounter += 1
        writer.addConnectionVector("conf_data", tileCounter)

    if fabric.configBitMode == ConfigBitMode.FRAME_BASED:
        # FrameData       =>     Tile_Y3_FrameData,
        # FrameStrobe      =>     Tile_X1_FrameStrobe
        # MaxFramesPerCol : integer := 20;
        # FrameBitsPerRow : integer := 32;
        for y in range(fabric.numberOfRows):
            writer.addConnectionVector(f"Row_Y{y}_FrameData", "FrameBitsPerRow -1")

        for x in range(fabric.numberOfColumns):
            writer.addConnectionVector(
                f"Column_X{x}_FrameStrobe", "MaxFramesPerCol - 1"
            )

        for y in range(fabric.numberOfRows):
            for x in range(fabric.numberOfColumns):
                writer.addConnectionVector(
                    f"Tile_X{x}Y{y}_FrameData_O", "FrameBitsPerRow - 1"
                )

        for y in range(fabric.numberOfRows + 1):
            for x in range(fabric.numberOfColumns):
                writer.addConnectionVector(
                    f"Tile_X{x}Y{y}_FrameStrobe_O", "MaxFramesPerCol - 1"
                )

    writer.addComment("tile-to-tile signal declarations", onNewLine=True)
    for y, row in enumerate(fabric.tile):
        for x, tile in enumerate(row):
            if tile is not None:
                seenPorts = set()
                for p in tile.portsInfo:
                    wireLength = (abs(p.x_offset) + abs(p.y_offset)) * p.wire_count - 1
                    # JUMP/SJUMP ports stay inside the tile (SJUMP routes to the
                    # supertile wrapper), so they need no tile-to-tile fabric wire.
                    if p.source_name == "NULL" or p.wire_direction in (
                        Direction.JUMP,
                        Direction.SJUMP,
                    ):
                        continue
                    if p.source_name in seenPorts:
                        continue
                    seenPorts.add(p.source_name)
                    writer.addConnectionVector(
                        f"Tile_X{x}Y{y}_{p.source_name}", wireLength
                    )
    writer.addNewLine()
    # VHDL architecture body
    writer.addLogicStart()

    # top configuration data daisy chaining
    # this is copy and paste from tile code generation
    # (so we can modify this here without side effects)
    if fabric.configBitMode == "FlipFlopChain":
        writer.addComment("configuration data daisy chaining", onNewLine=True)
        writer.addAssignScalar("conf_data'low", "CONFin")
        writer.addComment("conf_data'low=0 and CONFin is from tile entity")
        writer.addAssignScalar("CONFout", "conf_data'high")
        writer.addComment("CONFout is from tile entity")

    if fabric.configBitMode == ConfigBitMode.FRAME_BASED:
        for y in range(len(fabric.tile)):
            writer.addAssignVector(
                f"Row_Y{y}_FrameData",
                "FrameData",
                f"FrameBitsPerRow*({y}+1)-1",
                f"FrameBitsPerRow*{y}",
            )
        for x in range(len(fabric.tile[0])):
            writer.addAssignVector(
                f"Column_X{x}_FrameStrobe",
                "FrameStrobe",
                f"MaxFramesPerCol*({x}+1)-1",
                f"MaxFramesPerCol*{x}",
            )

    instantiatedPosition = []
    # If the border rows are included, they should also get a
    # `Tile_X{i}Y{j}_Emulate_Bitstream` emulation define
    if fabric.includeBorderRows:
        emulatedRows = range(fabric.numberOfRows)
    else:
        emulatedRows = range(1, fabric.numberOfRows - 1)
    # Tile instantiations
    for y, row in enumerate(fabric.tile):
        for x, tile in enumerate(row):
            tileLocationOffset: list[tuple[int, int]] = []
            superTileLoc = []
            superTile = None
            if tile is None:
                continue

            if (x, y) in instantiatedPosition:
                continue

            # instantiate super tile when encountered
            # get all the ports of the tile. If is a super tile, we loop over the
            # tile map and find all the offset of the subtile, and all their related
            # ports.
            if tile.partOfSuperTile:
                for k, v in fabric.superTileDic.items():
                    if tile.name in [i.name for i in v.tiles]:
                        superTile = fabric.superTileDic[k]
                        break

            if superTile:
                ports_around = superTile.get_ports_around_tile()
                cord = [
                    (i.split(",")[0], i.split(",")[1])
                    for i in list(ports_around.keys())
                ]
                for i, j in cord:
                    tileLocationOffset.append((int(i), int(j)))
                    instantiatedPosition.append((x + int(i), y + int(j)))
                    superTileLoc.append((x + int(i), y + int(j)))
            else:
                tileLocationOffset.append((0, 0))

            portsPairs = []
            # use the offset to find all the related tile input, output signal
            # if is a normal tile then the offset is (0, 0)
            for i, j in tileLocationOffset:
                here = fabric.tile[y + j][x + i]
                in_super = here.partOfSuperTile

                local_prefix = f"Tile_X{i}Y{j}_" if in_super else ""

                # input connection from north side of the south tile
                # (NORTH-direction wires entering this tile from south fabric neighbour)
                for get_side_ports, dx, dy in _SIDE_INPUT_CONNECTIONS:
                    neighbor_x, neighbor_y = x + i + dx, y + j + dy
                    if (neighbor_x, neighbor_y) in superTileLoc:
                        continue
                    local_ports = get_side_ports(here, IO.INPUT)
                    if not (
                        0 <= neighbor_y < len(fabric.tile)
                        and 0 <= neighbor_x < len(fabric.tile[0])
                        and fabric.tile[neighbor_y][neighbor_x] is not None
                    ):
                        portsPairs += [
                            (f"{local_prefix}{p.name}", "") for p in local_ports
                        ]
                        continue
                    neighbor = fabric.tile[neighbor_y][neighbor_x]
                    # Match each input to the neighbour output of the same channel by
                    # name, as the routing model does; the tile CSVs may list the
                    # channels in a different order.
                    neighbor_outputs = {
                        p.name for p in get_side_ports(neighbor, IO.OUTPUT)
                    }
                    for p in local_ports:
                        source, _ = resolve_wire_pair(
                            fabric.commonWirePair, p.source_name, p.destination_name
                        )
                        if source not in neighbor_outputs:
                            raise InvalidFabricDefinition(
                                f"Input {p.name} of tile {here.name} at "
                                f"X{x + i}Y{y + j} expects {source} from "
                                f"tile {neighbor.name} at X{neighbor_x}Y{neighbor_y}, "
                                "which has no such output."
                            )
                        portsPairs.append(
                            (
                                f"{local_prefix}{p.name}",
                                f"Tile_X{neighbor_x}Y{neighbor_y}_{source}",
                            )
                        )

            # output signal name is same as the output port name
            if superTile:
                ports_around = superTile.get_ports_around_tile()
                for key, around in ports_around.items():
                    i, j = key.split(",")
                    for ports in around:
                        for port in ports:
                            if port.is_output and port.name != "NULL":
                                portsPairs.append(
                                    (
                                        f"Tile_X{int(i)}Y{int(j)}_{port.name}",
                                        f"Tile_X{x + int(i)}Y{y + int(j)}_{port.name}",
                                    )
                                )
            else:
                for i in tile.getTileOutputNames():
                    portsPairs.append((i, f"Tile_X{x}Y{y}_{i}"))

            writer.addNewLine()
            writer.addComment(
                "tile IO port will get directly connected to top-level tile module",
                onNewLine=True,
                indentLevel=0,
            )
            for i, j in tileLocationOffset:
                for b in fabric.tile[y + j][x + i].bels:
                    for p in b.externalInput:
                        portsPairs.append((p, f"Tile_X{x + i}Y{y + j}_{p}"))

                    for p in b.externalOutput:
                        portsPairs.append((p, f"Tile_X{x + i}Y{y + j}_{p}"))

                    if not fabric.disableUserCLK:
                        for p in b.sharedPort:
                            if "UserCLK" not in p[0]:
                                portsPairs.append(("UserCLK", p[0]))

            # supertile-level BEL external ports: connect the wrapper's external
            # ports to the top-level nets declared at the anchor coordinates.
            if superTile:
                for b in superTile.bels:
                    for p in b.externalInput:
                        portsPairs.append((p, f"Tile_X{x}Y{y}_{p}"))
                    for p in b.externalOutput:
                        portsPairs.append((p, f"Tile_X{x}Y{y}_{p}"))

            if not fabric.disableUserCLK:
                dx, dy = USER_CLK_PREDECESSOR[fabric.userCLKSide]
                if not superTile:
                    # for userCLK: chain from the neighbour on the entry side,
                    # or the global clock when there is none
                    px = x + dx
                    py = y + dy
                    if grid_at(fabric.tile, px, py) is not None:
                        portsPairs.append(("UserCLK", f"Tile_X{px}Y{py}_UserCLKo"))
                    else:
                        portsPairs.append(("UserCLK", user_clk_head_net(fabric, x, y)))

                    # for userCLKo
                    if tile.name not in user_clk_out_dropped:
                        portsPairs.append(("UserCLKo", f"Tile_X{x}Y{y}_UserCLKo"))
                else:
                    for i, j in tileLocationOffset:
                        # prefix for super tile port
                        pre = f"Tile_X{i}Y{j}_"

                        # UserCLK signal
                        px = x + i + dx
                        py = y + j + dy
                        if grid_at(fabric.tile, px, py) is None:
                            portsPairs.append(
                                (
                                    f"{pre}UserCLK",
                                    user_clk_head_net(fabric, x + i, y + j),
                                )
                            )

                        elif (px, py) not in superTileLoc:
                            portsPairs.append(
                                (f"{pre}UserCLK", f"Tile_X{px}Y{py}_UserCLKo")
                            )

                        # UserCLKo signal: only a boundary port when the
                        # consumer is outside the supertile
                        sx = x + i - dx
                        sy = y + j - dy
                        sub_name = fabric.tile[y + j][x + i].name
                        on_boundary = (sx, sy) not in superTileLoc
                        if on_boundary and sub_name not in user_clk_out_dropped:
                            portsPairs.append(
                                (f"{pre}UserCLKo", f"Tile_X{x + i}Y{y + j}_UserCLKo")
                            )

            if fabric.configBitMode == ConfigBitMode.FRAME_BASED:
                for i, j in tileLocationOffset:
                    # prefix for super tile port
                    pre = ""
                    if superTile:
                        pre = f"Tile_X{i}Y{j}_"

                    supertile_x = x + i
                    supertile_y = y + j

                    # Connect the FrameData port to the previous tiles'
                    # (to the west of it) FrameData_O signals.
                    # If the previous tile is NULL, continue the search.
                    # If all previous tiles are NULL, connect to the fabrics
                    # Row_Y{y}_FrameData signals.

                    done = False

                    # Get all x-positions to the west of this tile
                    for search_x in range(supertile_x - 1, -1, -1):
                        # Previous tile is part of the same supertile.
                        # FrameData signals are connected internally.
                        # Stop the search and be done.
                        if (search_x, supertile_y) in superTileLoc:
                            done = True
                            break

                        # Previous tile is NULL, continue search
                        if fabric.tile[supertile_y][search_x] is None:
                            continue

                        # Found a non-NULL tile, connect FrameData
                        portsPairs.append(
                            (
                                f"{pre}FrameData",
                                f"Tile_X{search_x}Y{supertile_y}_FrameData_O",
                            )
                        )

                        done = True
                        break

                    # No non-NULL tile was found, and tile is not part of a supertile.
                    # Connect to the fabrics Row_Y{y}_FrameData signals.
                    if not done:
                        portsPairs.append(
                            (f"{pre}FrameData", f"Row_Y{supertile_y}_FrameData")
                        )

                    # Connecting FrameData_O is easier:
                    # Always connect FrameData_O, except the next tile
                    # (to the east of it)
                    # in the row is part of the supertile
                    # (already connected internally).
                    if (supertile_x + 1, supertile_y) not in superTileLoc:
                        portsPairs.append(
                            (
                                f"{pre}FrameData_O",
                                f"Tile_X{supertile_x}Y{supertile_y}_FrameData_O",
                            )
                        )

                    # Connect the FrameStrobe port to the previous tiles'
                    # (to the south of it) FrameStrobe_O signals.
                    # If the previous tile is NULL, continue the search.
                    # If all previous tiles are NULL, connect to the fabrics
                    # Column_X{x}_FrameStrobe signals.

                    done = False

                    # Get all y-positions to the south of this tile
                    # Note: the FrameStrobe signals come from the bottom of the
                    #       fabric, therefore count upwards
                    for search_y in range(supertile_y + 1, fabric.numberOfRows):
                        # Previous tile is part of the same supertile.
                        # FrameStrobe signals are connected internally.
                        # Stop the search and be done.
                        if (supertile_x, search_y) in superTileLoc:
                            done = True
                            break

                        # Previous tile is NULL, continue search
                        if fabric.tile[search_y][supertile_x] is None:
                            continue

                        # Found a non-NULL tile, connect FrameStrobe
                        portsPairs.append(
                            (
                                f"{pre}FrameStrobe",
                                f"Tile_X{supertile_x}Y{search_y}_FrameStrobe_O",
                            )
                        )

                        done = True
                        break

                    # No non-NULL tile was found, and tile is not part of a supertile.
                    # Connect to the fabrics Column_X{x}_FrameStrobe signals.
                    if not done:
                        portsPairs.append(
                            (
                                f"{pre}FrameStrobe",
                                f"Column_X{supertile_x}_FrameStrobe",
                            )
                        )

                    # Connecting FrameStrobe_O is easier:
                    # Always connect FrameStrobe_O, except the next tile
                    # (to the north of it)
                    # in the column is part of the supertile
                    # (already connected internally).
                    if (supertile_x, supertile_y - 1) not in superTileLoc:
                        portsPairs.append(
                            (
                                f"{pre}FrameStrobe_O",
                                f"Tile_X{supertile_x}Y{supertile_y}_FrameStrobe_O",
                            )
                        )

            name = ""
            emulateParamPairs = []
            if superTile:
                name = superTile.name
                for i, j in tileLocationOffset:
                    if (y + j) in emulatedRows:
                        emulateParamPairs.append(
                            (
                                f"Tile_X{i}Y{j}_Emulate_Bitstream",
                                f"`Tile_X{x + i}Y{y + j}_Emulate_Bitstream",
                            )
                        )
            else:
                name = tile.name
                if y in emulatedRows:
                    emulateParamPairs.append(
                        ("Emulate_Bitstream", f"`Tile_X{x}Y{y}_Emulate_Bitstream")
                    )
            writer.addInstantiation(
                compName=name,
                compInsName=f"Tile_X{x}Y{y}_{name}",
                portsPairs=portsPairs,
                emulateParamPairs=emulateParamPairs,
                add_keep=True,
            )
    writer.addDesignDescriptionEnd()
    writer.writeToFile()
