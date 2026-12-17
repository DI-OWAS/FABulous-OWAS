"""Top-level wrapper generation module.

This module provides functionality to generate the top-level wrapper for FPGA fabrics.
The wrapper includes external I/O connections, configuration interfaces, and optional
BRAM instances. It handles proper port vectorization and grouping for clean top-level
interfaces.
"""

import re
from pathlib import Path
from tempfile import TemporaryDirectory

from fabulous.fabric_cad.gen_bitstream_spec import border_rows_have_config_bits
from fabulous.fabric_definition.define import IO
from fabulous.fabric_definition.fabric import Fabric
from fabulous.fabric_definition.yosys_obj import YosysJson
from fabulous.fabric_generator.code_generator.code_generator import CodeGenerator
from fabulous.fabric_generator.code_generator.code_generator_Verilog import (
    VerilogCodeGenerator,
)
from fabulous.fabric_generator.code_generator.code_generator_VHDL import (
    VHDLCodeGenerator,
)
from fabulous.fabric_generator.gen_fabric.gen_fabric import (
    iter_super_tile_anchors,
    user_clk_chain_heads,
    user_clk_head_net,
)

# eFPGA_Config outputs that drive the frame bus inside the top wrapper, mapped to
# the wrapper signal they connect to. Every other eFPGA_Config port is passed
# through to a top-level port of the same name.
CONFIG_FRAME_BUS_PORTS = {
    "ConfigWriteData": "LocalWriteData",
    "ConfigWriteStrobe": "LocalWriteStrobe",
    "FrameAddressRegister": "FrameAddressRegister",
    "LongFrameStrobe": "LongFrameStrobe",
    "RowSelect": "RowSelect",
}

# The stock eFPGA_Config interface, in the order the wrapper has always declared
# it. Ports still present keep this order so positional instances of the
# wrapper stay valid; ports a project adds follow in declaration order.
# shortcut: VHDL fabrics always get this interface, derive it from
# eFPGA_Config.vhdl like the Verilog path once a VHDL project changes it.
LEGACY_CONFIG_PORTS = [
    ("CLK", IO.INPUT, 1),
    ("resetn", IO.INPUT, 1),
    ("SelfWriteStrobe", IO.INPUT, 1),
    ("SelfWriteData", IO.INPUT, 32),
    ("Rx", IO.INPUT, 1),
    ("ComActive", IO.OUTPUT, 1),
    ("ReceiveLED", IO.OUTPUT, 1),
    ("s_clk", IO.INPUT, 1),
    ("s_data", IO.INPUT, 1),
]

# Parameters and signals the wrapper declares itself, which a config port must
# not reuse. Keep in step with the declarations in generateTopWrapper.
WRAPPER_NAMES = {
    "include_eFPGA",
    "NumberOfRows",
    "NumberOfCols",
    "FrameBitsPerRow",
    "MaxFramesPerCol",
    "desync_flag",
    "FrameSelectWidth",
    "RowSelectWidth",
    "FrameRegister",
    "FrameSelect",
    "FrameData",
    "LocalWriteData",
    "LocalWriteStrobe",
    "RAM2FAB_D_I",
    "FAB2RAM_D_O",
    "FAB2RAM_A_O",
    "FAB2RAM_C_O",
}


def read_config_ports(
    config_file: Path, params: dict[str, int]
) -> list[tuple[str, IO, int]]:
    """Read the top-level ports of the project's `eFPGA_Config` module.

    The module is elaborated with the parameters the wrapper instantiates it
    with, so parameter-dependent port widths match the instance. The frame-bus
    outputs in `CONFIG_FRAME_BUS_PORTS` are checked for and left out, as they
    stay inside the top wrapper.

    Parameters
    ----------
    config_file : Path
        The Verilog file that defines `eFPGA_Config`.
    params : dict[str, int]
        Parameter values the wrapper passes to the `eFPGA_Config` instance;
        `FrameBitsPerRow` and `RowSelectWidth` also set the frame-bus widths.

    Returns
    -------
    list[tuple[str, IO, int]]
        Name, direction and width of every port to expose: the stock ports in
        `LEGACY_CONFIG_PORTS` order, then the others in declaration order.

    Raises
    ------
    ValueError
        If a frame-bus output or the 1-bit `CLK` input is missing or has the
        wrong direction or width, or a port is inout, signed, not a plain
        `[N-1:0]` vector, an escaped identifier or named like a wrapper
        parameter or signal.
    """
    # The netlist is only inspected, keep it out of the project directory.
    with TemporaryDirectory() as tmp:
        modules = YosysJson(
            config_file,
            top="eFPGA_Config",
            parameters=params,
            json_file=Path(tmp) / "eFPGA_Config.json",
        ).modules
    ports = modules["eFPGA_Config"].ports
    # Width each frame-bus output must have to match the wrapper signal it drives.
    frame_bus_widths = {
        "ConfigWriteData": 32,
        "ConfigWriteStrobe": 1,
        "FrameAddressRegister": params["FrameBitsPerRow"],
        "LongFrameStrobe": 1,
        "RowSelect": params["RowSelectWidth"],
    }
    for name, width in frame_bus_widths.items():
        port = ports.get(name)
        if port is None or port.direction != "output" or len(port.bits) != width:
            raise ValueError(
                f"eFPGA_Config in {config_file} needs a {width}-bit {name} output."
            )
    clk = ports.get("CLK")
    if clk is None or clk.direction != "input" or len(clk.bits) != 1:
        raise ValueError(f"eFPGA_Config in {config_file} needs a 1-bit CLK input.")
    result = []
    for name, port in ports.items():
        if name in CONFIG_FRAME_BUS_PORTS:
            continue
        if name in WRAPPER_NAMES:
            raise ValueError(
                f"eFPGA_Config port {name} clashes with a top wrapper name."
            )
        # The wrapper re-declares each port as a plain unsigned [N-1:0] vector.
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", name):
            raise ValueError(f"eFPGA_Config port {name} needs a simple identifier.")
        if port.direction == "inout":
            raise ValueError(f"eFPGA_Config port {name} is inout, not supported.")
        if port.signed or port.offset or port.upto:
            raise ValueError(
                f"eFPGA_Config port {name} must be an unsigned [N-1:0] vector."
            )
        result.append((name, IO[port.direction.upper()], len(port.bits)))
    legacy_order = [name for name, _io, _width in LEGACY_CONFIG_PORTS]
    result.sort(
        key=lambda p: legacy_order.index(p[0]) if p[0] in legacy_order else 1000
    )
    return result


def generateTopWrapper(writer: CodeGenerator, fabric: Fabric) -> None:
    """Generate the top wrapper of the fabric.

    This includes features that are not located inside the fabric such as BRAM.
    """

    def split_port(p: str) -> tuple[tuple[int, int], tuple[int, ...], str]:
        """Parse and split a port name into components for sorting and grouping.

        Extracts tile coordinates, port indices, and base name from a port string.
        This enables proper vectorization and ordering of external ports in the
        top-level wrapper.

        Parameters
        ----------
        p : str
            Port name in format "Tile_X{x}Y{y}_{port_name}{indices}"

        Returns
        -------
        tuple[tuple[int, int], tuple[int, ...], str]
            A tuple containing:
            - (y, x): Tile coordinates (y is negated for reverse sorting)
            - indices: Tuple of numeric indices extracted from port name
            - basename: Base port name without coordinates and indices

        Raises
        ------
        ValueError
            If the port name does not match the expected format.

        Examples
        --------
        >>> split_port("Tile_X9Y6_RAM2FAB_D1_I0")
        ((-6, 9), (1, 0), "RAM2FAB_D_I")
        """
        if m := re.match(r"Tile_X(\d+)Y(\d+)_(.*)", p):
            x = int(m.group(1))
            y = int(m.group(2))
            port = m.group(3)
        else:
            raise ValueError(f"Invalid port format: {p}")

        basename = ""
        numbuf = ""
        indices = []
        got_split = False
        for ch in port:
            if ch.isnumeric() and got_split:
                numbuf += ch
            else:
                if ch == "_":
                    # this way we treat the 2 in RAM2FAB as part of the name,
                    # rather than an index
                    got_split = True
                if numbuf != "":
                    indices.append(int(numbuf))
                basename += ch

        if numbuf != "":
            indices.append(int(numbuf))

        # some backwards compat
        basename = basename.removesuffix("_bit")
        # top level IO has A and B parts combined and reverse order
        if len(basename) == 7 and basename[1:] in ("_I_top", "_O_top", "_T_top"):
            assert basename[0] in "ABCDEFGH"
            indices.append(-(ord(basename[0]) - ord("A")))
            basename = basename[2:]

        # Y is in reverse order
        return ((-y, x), tuple(indices), basename)

    # determine external ports so we can group them
    externalPorts = []
    portGroups = dict()
    for y, row in enumerate(fabric.tile):
        for x, tile in enumerate(row):
            if tile is not None:
                for bel in tile.bels:
                    for i in bel.externalInput:
                        externalPorts.append((IO.INPUT, f"Tile_X{x}Y{y}_{i}"))
                    for i in bel.externalOutput:
                        externalPorts.append((IO.OUTPUT, f"Tile_X{x}Y{y}_{i}"))
    # supertile-level BEL external ports, named at the wrapper anchor so they
    # match the eFPGA module's top-level ports.
    for ax, ay, superTile in iter_super_tile_anchors(fabric):
        for bel in superTile.bels:
            for i in bel.externalInput:
                externalPorts.append((IO.INPUT, f"Tile_X{ax}Y{ay}_{i}"))
            for i in bel.externalOutput:
                externalPorts.append((IO.OUTPUT, f"Tile_X{ax}Y{ay}_{i}"))
    for iodir, name in externalPorts:
        _yx, _indices, port = split_port(name)
        if port not in portGroups:
            portGroups[port] = (iodir, [])
        portGroups[port][1].append(name)
    # sort port groups according to vectorisation order
    for _name, g in portGroups.items():
        g[1].sort(key=lambda x: split_port(x))

    # header
    # Must match IncludeBorderRows in the bitstream spec, which bit_gen reads to
    # decide whether the top/bottom rows get frame data.
    includeBorderRows = border_rows_have_config_bits(fabric)
    interiorRows = fabric.numberOfRows - 2
    numberOfRows = fabric.numberOfRows if includeBorderRows else interiorRows
    numberOfColumns = fabric.numberOfColumns
    # Resolve the config ports before anything is written, so a rejected config
    # module leaves the writer empty.
    if isinstance(writer, VHDLCodeGenerator):
        configPorts = LEGACY_CONFIG_PORTS
    else:
        configPorts = read_config_ports(
            Path(writer.outFileName).parent / "eFPGA_Config.v",
            {
                "RowSelectWidth": fabric.rowSelectWidth,
                "NumberOfRows": numberOfRows,
                "desync_flag": fabric.desync_flag,
                "FrameBitsPerRow": fabric.frameBitsPerRow,
            },
        )
    clashes = sorted({name for name, _io, _width in configPorts} & portGroups.keys())
    if clashes:
        raise ValueError(f"eFPGA_Config ports {clashes} clash with fabric IO ports.")
    writer.addHeader(f"{fabric.name}_top")
    writer.addParameterStart(indentLevel=1)
    writer.addParameter("include_eFPGA", "integer", 1, indentLevel=2)
    writer.addParameter("NumberOfRows", "integer", numberOfRows, indentLevel=2)
    writer.addParameter(
        "NumberOfCols", "integer", fabric.numberOfColumns, indentLevel=2
    )
    writer.addParameter(
        "FrameBitsPerRow", "integer", fabric.frameBitsPerRow, indentLevel=2
    )
    writer.addParameter(
        "MaxFramesPerCol", "integer", fabric.maxFramesPerCol, indentLevel=2
    )
    writer.addParameter("desync_flag", "integer", fabric.desync_flag, indentLevel=2)
    writer.addParameter(
        "FrameSelectWidth", "integer", fabric.frameSelectWidth, indentLevel=2
    )
    writer.addParameter(
        "RowSelectWidth", "integer", fabric.rowSelectWidth, indentLevel=2
    )
    writer.addParameterEnd(indentLevel=1)
    writer.addPortStart(indentLevel=1)

    writer.addComment("External IO port", onNewLine=True, indentLevel=2)
    for name, group in sorted(portGroups.items(), key=lambda x: x[0]):
        if fabric.numberOfBRAMs > 0 and ("RAM2FAB" in name or "FAB2RAM" in name):
            continue
        writer.addPortVector(name, group[0], len(group[1]) - 1, indentLevel=2)
    writer.addComment("Config related ports", onNewLine=True, indentLevel=2)
    for name, io, width in configPorts:
        if width == 1:
            writer.addPortScalar(name, io, indentLevel=2)
        else:
            writer.addPortVector(name, io, width - 1, indentLevel=2)
    writer.addPortEnd()
    writer.addHeaderEnd(f"{fabric.name}_top")
    writer.addDesignDescriptionStart(f"{fabric.name}_top")

    # all the wires/connection with in the design; a new signal declared here
    # must also go into WRAPPER_NAMES
    if "RAM2FAB_D_I" in portGroups and fabric.numberOfBRAMs > 0:
        writer.addComment("BlockRAM ports", onNewLine=True)
        writer.addNewLine()
        writer.addConnectionVector("RAM2FAB_D_I", f"{interiorRows * 4 * 4}-1")
        writer.addConnectionVector("FAB2RAM_D_O", f"{interiorRows * 4 * 4}-1")
        writer.addConnectionVector("FAB2RAM_A_O", f"{interiorRows * 4 * 2}-1")
        writer.addConnectionVector("FAB2RAM_C_O", f"{interiorRows * 4}-1")

    writer.addNewLine()
    writer.addComment("Signal declarations", onNewLine=True)
    writer.addConnectionVector("FrameRegister", "(NumberOfRows*FrameBitsPerRow)-1")
    writer.addConnectionVector("FrameSelect", "(MaxFramesPerCol*NumberOfCols)-1")
    if includeBorderRows:
        writer.addConnectionVector("FrameData", "(FrameBitsPerRow*NumberOfRows)-1")
    else:
        writer.addConnectionVector("FrameData", "(FrameBitsPerRow*(NumberOfRows+2))-1")
    writer.addConnectionVector("FrameAddressRegister", "FrameBitsPerRow-1")
    writer.addConnectionScalar("LongFrameStrobe")
    writer.addConnectionVector("LocalWriteData", 31)
    writer.addConnectionScalar("LocalWriteStrobe")
    writer.addConnectionVector("RowSelect", "RowSelectWidth-1")

    if isinstance(writer, VHDLCodeGenerator):
        basePath = Path(writer.outFileName).parent
        if not (basePath / "Frame_Data_Reg.vhdl").exists():
            raise FileExistsError(
                "Frame_Data_Reg.vhdl not found in the 'Fabric' directory."
            )
        if not (basePath / "Frame_Select.vhdl").exists():
            raise FileExistsError(
                "Frame_Select.vhdl not found in the 'Fabric' directory."
            )
        if not (basePath / "eFPGA_Config.vhdl").exists():
            raise FileExistsError("Config.vhdl not found in the 'Fabric' directory.")
        if not (basePath / f"{fabric.name}.vhdl").exists():
            raise FileExistsError(
                f"{fabric.name}.vhdl not found in the 'Fabric' directory, "
                f"need to generate the {fabric.name} first."
            )
        if not (basePath / "BlockRAM_1KB.vhdl").exists():
            raise FileExistsError(
                "BlockRAM_1KB.vhdl not found in the 'Fabric' directory."
            )
        writer.addComponentDeclarationForFile(f"{basePath}/Frame_Data_Reg.vhdl")
        writer.addComponentDeclarationForFile(f"{basePath}/Frame_Select.vhdl")
        writer.addComponentDeclarationForFile(f"{basePath}/eFPGA_Config.vhdl")
        writer.addComponentDeclarationForFile(f"{basePath}/{fabric.name}.vhdl")
        writer.addComponentDeclarationForFile(f"{basePath}/BlockRAM_1KB.vhdl")

    writer.addLogicStart()

    if isinstance(writer, VerilogCodeGenerator):
        writer.addPreprocIfNotDef("EMULATION")

    # the config module
    writer.addNewLine()
    writer.addInstantiation(
        compName="eFPGA_Config",
        compInsName="eFPGA_Config_inst",
        portsPairs=[(name, name) for name, _io, _width in configPorts]
        + list(CONFIG_FRAME_BUS_PORTS.items()),
        paramPairs=[
            ("RowSelectWidth", "RowSelectWidth"),
            ("NumberOfRows", "NumberOfRows"),
            ("desync_flag", "desync_flag"),
            ("FrameBitsPerRow", "FrameBitsPerRow"),
        ],
    )
    writer.addNewLine()

    # the frame data reg module
    for row in range(numberOfRows):
        writer.addInstantiation(
            compName="Frame_Data_Reg",
            compInsName=f"inst_Frame_Data_Reg_{row}",
            portsPairs=[
                ("FrameData_I", "LocalWriteData"),
                (
                    "FrameData_O",
                    f"FrameRegister[{row}*FrameBitsPerRow+FrameBitsPerRow-1:{row}*FrameBitsPerRow]",
                ),
                ("RowSelect", "RowSelect"),
                ("CLK", "CLK"),
            ],
            paramPairs=[
                ("FrameBitsPerRow", "FrameBitsPerRow"),
                ("RowSelectWidth", "RowSelectWidth"),
                ("Row", str(row + 1)),
            ],
        )
    writer.addNewLine()

    # the frame select module
    for col in range(numberOfColumns):
        writer.addInstantiation(
            compName="Frame_Select",
            compInsName=f"inst_Frame_Select_{col}",
            portsPairs=[
                ("FrameStrobe_I", "FrameAddressRegister[MaxFramesPerCol-1:0]"),
                (
                    "FrameStrobe_O",
                    f"FrameSelect[{col}*MaxFramesPerCol+MaxFramesPerCol-1:{col}*MaxFramesPerCol]",
                ),
                (
                    "FrameSelect",
                    "FrameAddressRegister[FrameBitsPerRow-1:FrameBitsPerRow-FrameSelectWidth]",
                ),
                ("FrameStrobe", "LongFrameStrobe"),
            ],
            paramPairs=[
                ("MaxFramesPerCol", "MaxFramesPerCol"),
                ("FrameSelectWidth", "FrameSelectWidth"),
                ("Col", str(col)),
            ],
        )
    writer.addNewLine()

    if isinstance(writer, VerilogCodeGenerator):
        writer.addPreprocEndif()

    # the fabric module
    portList = []
    signal = []

    # external ports (IO, config access, BRAM, etc)
    for name, group in sorted(portGroups.items(), key=lambda x: x[0]):
        for i, sig in enumerate(group[1]):
            portList.append(sig)
            signal.append(f"{name}[{i}]")

    if fabric.user_clk_port_per_chain:
        for x, y in user_clk_chain_heads(fabric):
            portList.append(user_clk_head_net(fabric, x, y))
            signal.append("CLK")
    else:
        portList.append("UserCLK")
        signal.append("CLK")

    portList.append("FrameData")
    signal.append("FrameData")

    portList.append("FrameStrobe")
    signal.append("FrameSelect")

    assert len(portList) == len(signal)
    writer.addInstantiation(
        compName=fabric.name,
        compInsName=f"{fabric.name}_inst",
        portsPairs=list(zip(portList, signal, strict=False)),
    )

    writer.addNewLine()

    # the BRAM module
    if "RAM2FAB_D_I" in portGroups and fabric.numberOfBRAMs > 0:
        data_cap = int((interiorRows * 4 * 4) / (fabric.numberOfBRAMs - 1))
        addr_cap = int((interiorRows * 4 * 2) / (fabric.numberOfBRAMs - 1))
        config_cap = int((interiorRows * 4) / (fabric.numberOfBRAMs - 1))
        for i in range(fabric.numberOfBRAMs - 1):
            portsPairs = [
                ("clk", "CLK"),
                ("rd_addr", f"FAB2RAM_A_O[{addr_cap * i + 8 - 1}:{addr_cap * i}]"),
                ("rd_data", f"RAM2FAB_D_I[{data_cap * i + 32 - 1}:{data_cap * i}]"),
                (
                    "wr_addr",
                    f"FAB2RAM_A_O[{addr_cap * i + 16 - 1}:{addr_cap * i + 8}]",
                ),
                ("wr_data", f"FAB2RAM_D_O[{data_cap * i + 32 - 1}:{data_cap * i}]"),
                ("C0", f"FAB2RAM_C_O[{config_cap * i}]"),
                ("C1", f"FAB2RAM_C_O[{config_cap * i + 1}]"),
                ("C2", f"FAB2RAM_C_O[{config_cap * i + 2}]"),
                ("C3", f"FAB2RAM_C_O[{config_cap * i + 3}]"),
                ("C4", f"FAB2RAM_C_O[{config_cap * i + 4}]"),
                ("C5", f"FAB2RAM_C_O[{config_cap * i + 5}]"),
            ]
            writer.addInstantiation(
                compName="BlockRAM_1KB",
                compInsName=f"Inst_BlockRAM_{i}",
                portsPairs=portsPairs,
            )
    if includeBorderRows:
        writer.addAssignScalar("FrameData", "FrameRegister")
    elif isinstance(writer, VHDLCodeGenerator):
        writer.addAssignScalar(
            "FrameData", ['X"12345678"', "FrameRegister", 'X"12345678"']
        )
    else:
        writer.addAssignScalar(
            "FrameData", ["32'h12345678", "FrameRegister", "32'h12345678"]
        )
    writer.addDesignDescriptionEnd()
    writer.writeToFile()
