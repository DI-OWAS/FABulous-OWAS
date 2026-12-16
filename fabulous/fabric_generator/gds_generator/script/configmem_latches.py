"""OpenDB script: dump the configuration latches of a placed tile as JSON.

A latch is the driver of a net named `<prefix>Inst_frame<f>_bit<b>.Q` (the ConfigMem
output of frame f, bit b). Its data input is traced back through one-input/one-output
cells to the input port feeding it, so the caller can check it is `FrameData[b]`. The
dump also holds the pin positions of the `FrameData` ports.

Output JSON: `latches` (prefix, frame, bit, instance, x, y in um at the cell centre,
data_port = the single FrameData port among the traced inputs or null, input_ports = the
port each input traces to, null when untraced) and `ports` (FrameData port -> list of
pin centres in um).
"""

import json
import re
from pathlib import Path

import click
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb

LATCH_Q = re.compile(r"^(?P<prefix>.*?)Inst_frame(?P<frame>\d+)_bit(?P<bit>\d+)\.Q$")
DATA_PORT_PREFIX = "FrameData["
# Buffer chains between a port and a latch input are short. A longer one is a mistrace.
MAX_TRACE_CELLS = 16


def _source_port(net):  # noqa: ANN001, ANN202
    """Return the input port driving `net` through single-input cells, else None."""
    for _ in range(MAX_TRACE_CELLS + 1):
        for bterm in net.getBTerms():
            if bterm.getIoType() == "INPUT":
                return bterm.getName()
        drivers = [t for t in net.getITerms() if t.isOutputSignal()]
        if len(drivers) != 1:
            return None
        inputs = [
            t
            for t in drivers[0].getInst().getITerms()
            if t.isInputSignal() and t.getNet() is not None
        ]
        if len(inputs) != 1:
            return None
        net = inputs[0].getNet()
    return None


def _centre(box, dbu):  # noqa: ANN001, ANN202
    return [(box.xMin() + box.xMax()) / 2 / dbu, (box.yMin() + box.yMax()) / 2 / dbu]


@click.command()
@click.option("--json-out", required=True, type=click.Path(), help="Output JSON file.")
@click_odb
def main(reader, json_out: str) -> None:  # noqa: ANN001
    """Write the latch dump of the tile in the ODB to `json_out`."""
    block = reader.block
    dbu = block.getDbUnitsPerMicron()
    latches = []
    for net in block.getNets():
        match = LATCH_Q.match(net.getName().replace("\\", ""))
        if not match:
            continue
        drivers = [t for t in net.getITerms() if t.isOutputSignal()]
        if len(drivers) != 1:
            raise click.ClickException(
                f"latch output net {net.getName()} has {len(drivers)} drivers"
            )
        inst = drivers[0].getInst()
        ports = [
            _source_port(t.getNet())
            for t in inst.getITerms()
            if t.isInputSignal() and t.getNet() is not None
        ]
        data = [p for p in ports if p is not None and p.startswith(DATA_PORT_PREFIX)]
        x, y = _centre(inst.getBBox(), dbu)
        latches.append(
            {
                "prefix": match["prefix"],
                "frame": int(match["frame"]),
                "bit": int(match["bit"]),
                "instance": inst.getName(),
                "x": x,
                "y": y,
                "data_port": data[0] if len(data) == 1 else None,
                "input_ports": ports,
            }
        )
    pins = {}
    for bterm in block.getBTerms():
        if bterm.getName().startswith(DATA_PORT_PREFIX):
            pins[bterm.getName()] = [
                _centre(box, dbu)
                for bpin in bterm.getBPins()
                for box in bpin.getBoxes()
            ]
    Path(json_out).write_text(
        json.dumps({"latches": latches, "ports": pins}, indent=1),
        encoding="utf-8",
        newline="\n",
    )
    info(f"{len(latches)} configuration latches, {len(pins)} FrameData ports")


if __name__ == "__main__":
    main()
