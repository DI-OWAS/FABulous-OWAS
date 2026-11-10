"""Placement-aware remapping of a tile's configuration bits to frame slots.

Every configuration latch sits next to the logic its bit controls, so its position is
fixed by the placement, but which (frame, bit) slot holds which configuration bit is
free: FABulous generates the configuration memory and the bitstream specification from
`<tile>_ConfigMem.csv`. Assigning the slots by position turns the frame data nets
(`FrameData[b]`, one per bit row) and the frame enable nets (one per frame) from
tile-wide nets into short, structured ones.

The tool reads a placed DEF of the tile and the current `*_ConfigMem.csv`, finds each
configuration latch through its output net `<prefix>Inst_frame<f>_bit<b>.Q`, and writes
a new csv that keeps every frame's used-bit mask and only permutes the configuration bit
indices between slots. The cost is the rectilinear minimum spanning tree length of the
frame data nets (latches plus the fixed `FrameData` pin) and of the frame enable nets
(latches), minimised by a banded start and pairwise slot swaps.

Usage::

    python -m fabulous.fabric_generator.gen_fabric.configmem_remap \
        --def FLUT51PSDM.def --csv FLUT51PSDM_ConfigMem.csv --out new.csv
"""

import argparse
import csv
import random
import re
from collections import defaultdict
from pathlib import Path

from loguru import logger

Point = tuple[float, float]


def mst_length(points: list[Point]) -> float:
    """Return the rectilinear MST length of `points` (Prim, O(n^2))."""
    n = len(points)
    if n < 2:
        return 0.0
    in_tree = [False] * n
    dist = [float("inf")] * n
    dist[0] = 0.0
    total = 0.0
    for _ in range(n):
        u = min((k for k in range(n) if not in_tree[k]), key=dist.__getitem__)
        in_tree[u] = True
        total += dist[u]
        ux, uy = points[u]
        for v in range(n):
            if not in_tree[v]:
                d = abs(ux - points[v][0]) + abs(uy - points[v][1])
                if d < dist[v]:
                    dist[v] = d
    return total


def read_csv(path: Path) -> tuple[list[dict], dict[tuple[int, int], int]]:
    """Return the csv rows and the map (frame, bit) -> configuration bit index."""
    rows = list(csv.DictReader(path.open()))
    slots: dict[tuple[int, int], int] = {}
    for row in rows:
        mask = row["used_bits_mask"].replace("_", "")
        rng = row["ConfigBits_ranges"].replace(" ", "")
        if "NULL" in rng or mask.count("1") == 0:
            continue
        if ":" in rng:
            left, right = (int(v) for v in rng.split(":"))
            # same order as fabric_generator.parser.parse_configmem
            if right < left:
                order = list(reversed(range(right, left + 1)))
            else:
                order = list(range(left, right + 1))
        elif ";" in rng:
            order = [int(v) for v in rng.split(";")]
        else:
            order = [int(rng)]
        width = len(mask)
        positions = [width - 1 - i for i, c in enumerate(mask) if c == "1"]
        for bit, idx in zip(positions, order, strict=True):
            slots[(int(row["frame_index"]), bit)] = idx
    return rows, slots


def write_csv(path: Path, rows: list[dict], slots: dict[tuple[int, int], int]) -> None:
    """Write `rows` with the ConfigBits_ranges taken from `slots`."""
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()), lineterminator="\n")
        writer.writeheader()
        for row in rows:
            mask = row["used_bits_mask"].replace("_", "")
            if "NULL" not in row["ConfigBits_ranges"] and mask.count("1"):
                width = len(mask)
                frame = int(row["frame_index"])
                order = [
                    slots[(frame, width - 1 - i)]
                    for i, c in enumerate(mask)
                    if c == "1"
                ]
                row = dict(row, ConfigBits_ranges=";".join(str(v) for v in order))
            writer.writerow(row)


def read_def(path: Path) -> tuple[dict, dict, dict]:
    """Return instance positions, pin positions and net connections of a DEF."""
    text = path.read_text()
    dbu = int(re.search(r"UNITS DISTANCE MICRONS (\d+)", text).group(1))
    comp = text[text.index("\nCOMPONENTS") : text.index("END COMPONENTS")]
    inst_pos = {
        m.group(1): (int(m.group(2)) / dbu, int(m.group(3)) / dbu)
        for m in re.finditer(
            r"^\s*-\s+(\S+)\s+\S+.*?(?:PLACED|FIXED|FIRM)\s+\(\s*(-?\d+)\s+(-?\d+)",
            comp,
            re.MULTILINE,
        )
    }
    pins = text[text.index("\nPINS") : text.index("END PINS")]
    pin_pos = {
        m.group(1): (int(m.group(2)) / dbu, int(m.group(3)) / dbu)
        for m in re.finditer(
            r"-\s+(\S+)\s+\+\s+NET.*?(?:PLACED|FIXED|FIRM)\s+\(\s*(-?\d+)\s+(-?\d+)",
            pins,
            re.DOTALL,
        )
    }
    nets = text[text.index("\nNETS") : text.index("END NETS")]
    conns = {}
    for m in re.finditer(r"^\s*-\s+(\S+)(.*?);", nets, re.DOTALL | re.MULTILINE):
        body = m.group(2).split("+ ROUTED")[0]
        conns[m.group(1)] = re.findall(r"\(\s*(\S+)\s+(\S+)\s*\)", body)
    return inst_pos, pin_pos, conns


def remap(
    def_path: Path,
    csv_path: Path,
    out_path: Path,
    iterations: int = 1000000,
    radius: float = 60.0,
    seed: int = 1,
) -> dict:
    """Write a placement-aware `*_ConfigMem.csv`; return before/after costs in um."""
    rows, slots = read_csv(csv_path)
    inst_pos, pin_pos, conns = read_def(def_path)

    # latch of each slot, from the latch output net name
    latch_of: dict[tuple[int, int], str] = {}
    data_net_of: dict[tuple[int, int], str] = {}
    enable_net_of: dict[tuple[int, int], str] = {}
    pin_of_inst: dict[str, dict[str, str]] = defaultdict(dict)
    for net, cs in conns.items():
        for inst, pin in cs:
            pin_of_inst[inst][pin] = net
    for net, cs in conns.items():
        m = re.search(r"Inst_frame(\d+)_bit(\d+)\.Q$", net)
        if not m:
            continue
        slot = (int(m.group(1)), int(m.group(2)))
        drivers = [i for i, p in cs if i != "PIN" and p in ("Q", "QN")]
        if not drivers:
            continue
        latch = drivers[0]
        latch_of[slot] = latch
        # data and enable pins: the two remaining signal inputs of the latch
        for pin, n in pin_of_inst[latch].items():
            if pin == "D":
                data_net_of[slot] = n
            elif pin in ("GATE", "G", "EN", "E", "GATE_N"):
                enable_net_of[slot] = n
    missing = set(slots) - set(latch_of)
    if missing:
        raise SystemExit(
            f"{len(missing)} slots without a latch in the DEF, e.g. "
            f"{sorted(missing)[:3]}"
        )

    pos_of_bit = {slots[s]: inst_pos[latch_of[s]] for s in slots}
    bit_rows = sorted({b for _, b in slots})

    # fixed anchor per data row: the FrameData pin (driver side) of that row
    anchor: dict[int, list[Point]] = {}
    for b in bit_rows:
        any_slot = next(s for s in slots if s[1] == b)
        net = data_net_of.get(any_slot)
        anchor[b] = [
            pin_pos[p] for i, p in conns.get(net, []) if i == "PIN" and p in pin_pos
        ]

    def cost_row(members: list[int], b: int) -> float:
        return mst_length(anchor[b] + [pos_of_bit[k] for k in members])

    def cost_frame(members: list[int]) -> float:
        return mst_length([pos_of_bit[k] for k in members])

    def total(assign: dict[tuple[int, int], int]) -> tuple[float, float]:
        rows_m, frames_m = defaultdict(list), defaultdict(list)
        for (f, b), k in assign.items():
            rows_m[b].append(k)
            frames_m[f].append(k)
        return (
            sum(cost_row(v, b) for b, v in rows_m.items()),
            sum(cost_frame(v) for v in frames_m.values()),
        )

    before = total(slots)

    # banded start: rows ordered like their FrameData pins, filled by latch y;
    # inside a row, frames by latch x
    row_size = {b: sum(1 for s in slots if s[1] == b) for b in bit_rows}
    rows_by_pin = sorted(bit_rows, key=lambda b: anchor[b][0][1] if anchor[b] else b)
    bits_by_y = sorted(pos_of_bit, key=lambda k: pos_of_bit[k][1])
    start: dict[tuple[int, int], int] = {}
    i = 0
    for b in rows_by_pin:
        band = bits_by_y[i : i + row_size[b]]
        i += row_size[b]
        row_frames = sorted(f for f, bb in slots if bb == b)
        for f, k in zip(
            row_frames, sorted(band, key=lambda k: pos_of_bit[k][0]), strict=True
        ):
            start[(f, b)] = k

    best_assign = min((slots, start), key=lambda a: sum(total(a)))
    assign = dict(best_assign)
    rows_m, frames_m = defaultdict(list), defaultdict(list)
    for (f, b), k in assign.items():
        rows_m[b].append(k)
        frames_m[f].append(k)
    row_cost = {b: cost_row(v, b) for b, v in rows_m.items()}
    frame_cost = {f: cost_frame(v) for f, v in frames_m.items()}
    slot_list = list(assign)
    rng = random.Random(seed)
    for _ in range(iterations):
        s1 = rng.choice(slot_list)
        s2 = rng.choice(slot_list)
        if s1[0] == s2[0] or s1[1] == s2[1]:
            continue
        k1, k2 = assign[s1], assign[s2]
        p1, p2 = pos_of_bit[k1], pos_of_bit[k2]
        if abs(p1[0] - p2[0]) + abs(p1[1] - p2[1]) > radius:
            continue
        (f1, b1), (f2, b2) = s1, s2
        new_r1 = [k2 if k == k1 else k for k in rows_m[b1]]
        new_r2 = [k1 if k == k2 else k for k in rows_m[b2]]
        new_f1 = [k2 if k == k1 else k for k in frames_m[f1]]
        new_f2 = [k1 if k == k2 else k for k in frames_m[f2]]
        c = (
            cost_row(new_r1, b1),
            cost_row(new_r2, b2),
            cost_frame(new_f1),
            cost_frame(new_f2),
        )
        if sum(c) < row_cost[b1] + row_cost[b2] + frame_cost[f1] + frame_cost[f2]:
            assign[s1], assign[s2] = k2, k1
            rows_m[b1], rows_m[b2], frames_m[f1], frames_m[f2] = (
                new_r1,
                new_r2,
                new_f1,
                new_f2,
            )
            row_cost[b1], row_cost[b2], frame_cost[f1], frame_cost[f2] = c

    after = total(assign)
    write_csv(out_path, rows, assign)
    return {
        "before_data": before[0],
        "before_enable": before[1],
        "after_data": after[0],
        "after_enable": after[1],
    }


def main() -> None:
    """Command line entry point."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--def", dest="def_path", type=Path, required=True)
    ap.add_argument("--csv", dest="csv_path", type=Path, required=True)
    ap.add_argument("--out", dest="out_path", type=Path, required=True)
    ap.add_argument("--iterations", type=int, default=1000000)
    ap.add_argument(
        "--radius", type=float, default=60.0, help="max swap distance in um"
    )
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    r = remap(a.def_path, a.csv_path, a.out_path, a.iterations, a.radius, a.seed)
    logger.info(
        f"frame data MST {r['before_data'] / 1000:.1f} -> {r['after_data'] / 1000:.1f} "
        f"mm, frame enable MST {r['before_enable'] / 1000:.1f} -> "
        f"{r['after_enable'] / 1000:.1f} mm"
    )


if __name__ == "__main__":
    main()
