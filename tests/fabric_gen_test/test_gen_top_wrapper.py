"""Tests for deriving the config ports of the top wrapper from eFPGA_Config."""

import shutil
from pathlib import Path

import pytest

from fabulous.fabric_definition.bel import Bel
from fabulous.fabric_definition.define import IO
from fabulous.fabric_definition.fabric import Fabric
from fabulous.fabric_generator.code_generator.code_generator_Verilog import (
    VerilogCodeGenerator,
)
from fabulous.fabric_generator.gen_fabric.gen_top_wrapper import (
    generateTopWrapper,
    read_config_ports,
)
from tests.conftest import VERILOG_SOURCE_PATH, make_empty_tile, make_fabric_from_grid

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
