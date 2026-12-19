"""Tests for deriving the config ports of the top wrapper from eFPGA_Config."""

import re
import shutil
from pathlib import Path

import pytest

from fabulous.fabric_definition.bel import Bel
from fabulous.fabric_definition.define import IO
from fabulous.fabric_definition.fabric import Fabric
from fabulous.fabric_generator.code_generator.code_generator_Verilog import (
    VerilogCodeGenerator,
)
from fabulous.fabric_generator.code_generator.code_generator_VHDL import (
    VHDLCodeGenerator,
)
from fabulous.fabric_generator.gen_fabric.gen_fabric import (
    generateFabric,
    user_clk_chain_heads,
)
from fabulous.fabric_generator.gen_fabric.gen_top_wrapper import (
    generateTopWrapper,
    read_config_ports,
)
from tests.conftest import (
    VERILOG_SOURCE_PATH,
    VHDL_SOURCE_PATH,
    make_empty_tile,
    make_fabric_from_grid,
)

FRAME_BUS = """
    output wire [31:0] ConfigWriteData,
    output wire ConfigWriteStrobe,
    output wire [FrameBitsPerRow-1:0] FrameAddressRegister,
    output wire LongFrameStrobe,
    output wire [RowSelectWidth-1:0] RowSelect
"""

PARAMS = {
    "RowSelectWidth": 5,
    "NumberOfRows": 30,
    "desync_flag": 20,
    "FrameBitsPerRow": 32,
}


def write_config(tmp_path: Path, ports: str, frame_bus: str = FRAME_BUS) -> Path:
    """Write an eFPGA_Config with the given leading ports and frame bus.

    The directory has a space in its name, so the Yosys script must quote it.
    """
    config = tmp_path / "with space" / "eFPGA_Config.v"
    config.parent.mkdir()
    config.write_text(
        "module eFPGA_Config #(\n"
        "    parameter integer NumberOfRows = 16,\n"
        "    parameter integer RowSelectWidth = 5,\n"
        "    parameter integer FrameBitsPerRow = 32,\n"
        "    parameter integer desync_flag = 20\n"
        ") (\n"
        f"{ports}"
        f"{frame_bus});\n"
        "    sub_module inst (.CLK(CLK));\n"
        "endmodule\n"
    )
    return config


def test_read_config_ports(tmp_path: Path) -> None:
    """Stock ports keep their old order, custom ports follow at instance width.

    The Yosys netlist is not left next to the config file.
    """
    config = write_config(
        tmp_path,
        "    output wire [NumberOfRows-1:0] RowDone,\n"
        "    input wire Rx,\n"
        "    input wire CLK,\n"
        "    input wire SelfWriteStrobe,\n",
    )
    ports = read_config_ports(config, PARAMS)
    assert ports == [
        ("CLK", IO.INPUT, 1),
        ("SelfWriteStrobe", IO.INPUT, 1),
        ("Rx", IO.INPUT, 1),
        ("RowDone", IO.OUTPUT, 30),
    ]
    assert not config.with_suffix(".json").exists()


@pytest.mark.parametrize(
    ("ports", "frame_bus", "error"),
    [
        (
            "    input wire CLK,\n",
            FRAME_BUS.replace(",\n    output wire [RowSelectWidth-1:0] RowSelect", ""),
            "RowSelect",
        ),
        (
            "    input wire CLK,\n",
            FRAME_BUS.replace(
                "output wire LongFrameStrobe", "input wire LongFrameStrobe"
            ),
            "1-bit LongFrameStrobe output",
        ),
        (
            "    input wire CLK,\n",
            FRAME_BUS.replace("[31:0] ConfigWriteData", "[15:0] ConfigWriteData"),
            "32-bit ConfigWriteData output",
        ),
        ("    input wire clk,\n", FRAME_BUS, "1-bit CLK input"),
        ("    input wire [1:0] CLK,\n", FRAME_BUS, "1-bit CLK input"),
        ("    input wire CLK,\n    output wire FrameData,\n", FRAME_BUS, "FrameData"),
        ("    input wire CLK,\n    inout wire Pad,\n", FRAME_BUS, "inout"),
        (
            "    input wire CLK,\n    output wire NumberOfCols,\n",
            FRAME_BUS,
            "wrapper name",
        ),
        (
            "    input wire CLK,\n    output wire \\cfg.ready ,\n",
            FRAME_BUS,
            "identifier",
        ),
        (
            "    input wire CLK,\n    output signed [7:0] Status,\n",
            FRAME_BUS,
            "unsigned",
        ),
        (
            "    input wire CLK,\n    output wire [15:8] Status,\n",
            FRAME_BUS,
            "unsigned",
        ),
    ],
)
def test_read_config_ports_rejects(
    tmp_path: Path, ports: str, frame_bus: str, error: str
) -> None:
    """Config modules the wrapper cannot wire correctly are rejected."""
    with pytest.raises(ValueError, match=error):
        read_config_ports(write_config(tmp_path, ports, frame_bus), PARAMS)


def make_io_fabric(external_port: str) -> Fabric:
    """Build a 3x3 fabric whose centre tile has a BEL with one EXTERNAL input."""
    tile = make_empty_tile("IO")
    tile.bels = [
        Bel(
            src=Path("IO.v"),
            prefix="",
            module_name="IO",
            internal=[],
            external=[(external_port, IO.INPUT)],
            configPort=[],
            sharedPort=[],
            configBit=0,
            belMap={},
            userCLK=False,
            ports_vectors={},
            carry={},
            localShared={},
        )
    ]
    grid = [[make_empty_tile(f"T{y}_{x}") for x in range(3)] for y in range(3)]
    grid[1][1] = tile
    return make_fabric_from_grid(grid)


def test_generate_top_wrapper_rejects_io_clash(tmp_path: Path) -> None:
    """A config port named like a fabric IO port fails before any HDL is written."""
    shutil.copy(VERILOG_SOURCE_PATH / "Fabric" / "eFPGA_Config.v", tmp_path)
    writer = VerilogCodeGenerator()
    writer.outFileName = tmp_path / "eFPGA_top.v"
    with pytest.raises(ValueError, match="clash with fabric IO ports"):
        generateTopWrapper(writer, make_io_fabric("Rx"))
    assert writer.content == []


@pytest.mark.parametrize("per_chain", [True, False])
@pytest.mark.parametrize(
    ("suffix", "template"), [(".v", VERILOG_SOURCE_PATH), (".vhdl", VHDL_SOURCE_PATH)]
)
def test_top_wrapper_drives_each_user_clk_port(
    tmp_path: Path, per_chain: bool, suffix: str, template: Path
) -> None:
    """The fabric has one UserCLK port per chain head, each driven by the wrapper CLK.

    Without `user_clk_port_per_chain` the shared `UserCLK` port stays.
    """
    fabric_dir = tmp_path / "Fabric"
    shutil.copytree(template / "Fabric", fabric_dir)
    grid = [[make_empty_tile(f"T{y}_{x}") for x in range(3)] for y in range(2)]
    fabric = make_fabric_from_grid(grid)
    fabric.fabric_dir = tmp_path / "fabric.csv"
    fabric.user_clk_port_per_chain = per_chain
    for name in fabric.tileDic:
        # the VHDL fabric declares a component per tile from its entity
        stub = tmp_path / "Tile" / name / f"{name}.vhdl"
        stub.parent.mkdir(parents=True)
        stub.write_text(
            f"entity {name} is\n"
            "    Port (UserCLK : in STD_LOGIC);\n"
            f"end entity {name};\n"
        )
    heads = user_clk_chain_heads(fabric)
    assert len(heads) > 1
    ports = [f"Tile_X{x}Y{y}_UserCLK" for x, y in heads] if per_chain else ["UserCLK"]
    writer_cls = VerilogCodeGenerator if suffix == ".v" else VHDLCodeGenerator

    fabric_writer = writer_cls()
    fabric_writer.outFileName = fabric_dir / f"{fabric.name}{suffix}"
    generateFabric(fabric_writer, fabric)
    top_writer = writer_cls()
    top_writer.outFileName = fabric_dir / f"{fabric.name}_top{suffix}"
    generateTopWrapper(top_writer, fabric)

    fabric_hdl = fabric_writer.outFileName.read_text()
    top_hdl = top_writer.outFileName.read_text()
    if suffix == ".v":
        declared = re.findall(r"^\s*input\s+(\w*UserCLK)\b", fabric_hdl, re.MULTILINE)
        driven = re.findall(r"\.(\w*UserCLK)\s*\(\s*CLK\s*\)", top_hdl)
    else:
        entity = fabric_hdl[: fabric_hdl.index(f"end entity {fabric.name};")]
        declared = re.findall(
            r"^\s*(\w*UserCLK)\s*:\s*in\s+STD_LOGIC", entity, re.MULTILINE
        )
        driven = re.findall(r"^\s*(\w*UserCLK)\s*=>\s*CLK\b", top_hdl, re.MULTILINE)
    assert declared == ports
    assert driven == ports
