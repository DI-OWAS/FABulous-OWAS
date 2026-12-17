"""Placement-aware remapping of a tile's configuration bits to frame slots.

Every configuration latch sits next to the logic its bit controls, so its position is
fixed by the placement, but which (frame, bit) slot holds which configuration bit is
free: FABulous generates the configuration memory and the bitstream specification from
`<tile>_ConfigMem.csv`. Assigning the slots by position turns the frame data nets
(`FrameData[b]`, one per bit row) and the frame enable nets (one per frame) from
tile-wide nets into short, structured ones.

The remap keeps every frame's used-bit mask and only permutes the configuration bit
indices between slots. The cost is the rectilinear minimum spanning tree length of the
frame data nets (latches plus the fixed `FrameData` pin) and of the frame enable nets
(latches), minimised by a banded start and pairwise slot swaps.

The latch positions come from a placed tile: `FABulous.ConfigMemLatches` dumps them from
the ODB as JSON and `parse_latch_dump` checks the dump against the csv the netlist was
built from. A remapped netlist places differently, so `remap_rounds` alternates
placement and remap until the gain is small.

Usage::

    python -m fabulous.fabric_generator.gen_fabric.configmem_remap \
        --latches latches.json --csv FLUT51PSDM_ConfigMem.csv --out new.csv
"""

import argparse
import csv
import json
import random
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

Point = tuple[float, float]
Slot = tuple[int, int]

DATA_PORT = "FrameData"

# defaults of the tile flow Variables FABULOUS_CONFIGMEM_REMAP_* and of the CLI
REMAP_ITERATIONS = 1_000_000
REMAP_RADIUS_UM = 60
REMAP_SEED = 1


@dataclass(frozen=True)
class LatchPlacement:
    """Placed configuration latches of one tile.

    Attributes
    ----------
    position : dict[int, Point]
        Position (um) of the latch holding each configuration bit.
    anchors : dict[int, list[Point]]
        Pin positions (um) of the `FrameData[bit]` port per bit row.
    """

    position: dict[int, Point]
    anchors: dict[int, list[Point]]


@dataclass
class RemapResult:
    """Outcome of `remap_rounds`.

    Attributes
    ----------
    slots : dict[Slot, int]
        The chosen slot assignment: the measured one with the shortest frame MST.
    chosen : int
        Index of the round that placed `slots`.
    rounds : list[dict[str, float | None]]
        Per round, in um: frame data and enable MST measured on the round's own
        placement, the remap's prediction on that placement (None in the last
        round) and the measured gain over the previous round (None in round 1).
    converged : bool
        True when `patience` consecutive rounds measured a gain below the minimum
        gain, False when the round cap ended the rounds first.
    """

    slots: dict[Slot, int]
    chosen: int = 0
    rounds: list[dict[str, float | None]] = field(default_factory=list)
    converged: bool = False


def mst_length(points: list[Point]) -> float:
    """Return the rectilinear MST length of `points` (Prim, O(n^2)).

    Parameters
    ----------
    points : list[Point]
        The points to connect.

    Returns
    -------
    float
        The MST length in the unit of the points.
    """
    # hand-rolled: 5.7x faster than networkx on a 34-point frame (remap inner loop)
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


def read_csv(path: Path) -> tuple[list[dict], dict[Slot, int]]:
    """Return the csv rows and the map (frame, bit) -> configuration bit index.

    Parameters
    ----------
    path : Path
        A `<tile>_ConfigMem.csv`.

    Returns
    -------
    tuple[list[dict], dict[Slot, int]]
        The rows as read and the slot assignment.
    """
    with path.open() as f:
        rows = list(csv.DictReader(f))
    slots: dict[Slot, int] = {}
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


def write_csv(path: Path, rows: list[dict], slots: dict[Slot, int]) -> None:
    """Write `rows` with the ConfigBits_ranges taken from `slots`.

    Parameters
    ----------
    path : Path
        Output csv.
    rows : list[dict]
        Rows from `read_csv`: frame index and used-bit mask are kept.
    slots : dict[Slot, int]
        The slot assignment to write.
    """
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


def check_permutation(old: dict[Slot, int], new: dict[Slot, int]) -> None:
    """Raise unless `new` uses the same slots and holds every bit of `old` once.

    Parameters
    ----------
    old : dict[Slot, int]
        The assignment before the remap.
    new : dict[Slot, int]
        The assignment after the remap.

    Raises
    ------
    ValueError
        If the slot sets or the bit multisets differ.
    """
    if set(old) != set(new):
        raise ValueError("remap changed the used slots")
    if sorted(old.values()) != sorted(new.values()):
        raise ValueError("remap is not a permutation of the configuration bits")


def parse_latch_dump(dump: dict, slots: dict[Slot, int]) -> LatchPlacement:
    """Check a `FABulous.ConfigMemLatches` dump against the csv slots.

    Parameters
    ----------
    dump : dict
        JSON from the latch dump: `latches` (frame, bit, prefix, x, y, data_port,
        input_ports) and `ports` (port name -> list of pin positions).
    slots : dict[Slot, int]
        The csv slot assignment the placed netlist was built from.

    Returns
    -------
    LatchPlacement
        Latch position per configuration bit and the FrameData anchors.

    Raises
    ------
    ValueError
        On more than one ConfigMem instance, a slot without a latch, a latch without a
        slot, two latches in one slot, a latch whose data input does not come from
        `FrameData[bit]`, or a FrameData port without a pin.
    """
    latches = dump["latches"]
    prefixes = sorted({latch["prefix"] for latch in latches})
    if len(prefixes) > 1:
        raise ValueError(
            f"latches of {len(prefixes)} ConfigMem instances {prefixes}: "
            "only tiles with one ConfigMem (no supertiles) are supported"
        )
    by_slot: dict[Slot, Point] = {}
    wrong_data: list[str] = []
    for latch in latches:
        slot = (latch["frame"], latch["bit"])
        if slot in by_slot:
            raise ValueError(f"two latches drive frame {slot[0]} bit {slot[1]}")
        by_slot[slot] = (latch["x"], latch["y"])
        if latch["data_port"] != f"{DATA_PORT}[{slot[1]}]":
            wrong_data.append(
                f"frame {slot[0]} bit {slot[1]}: inputs from {latch['input_ports']}"
            )
    if wrong_data:
        raise ValueError(
            f"{len(wrong_data)} latches with their data input not from FrameData[bit], "
            f"e.g. {wrong_data[:3]}"
        )
    missing = sorted(set(slots) - set(by_slot))
    extra = sorted(set(by_slot) - set(slots))
    if missing or extra:
        raise ValueError(
            f"csv and placed latches disagree: {len(missing)} slots without a latch "
            f"(e.g. {missing[:3]}), {len(extra)} latches without a slot "
            f"(e.g. {extra[:3]})"
        )
    anchors: dict[int, list[Point]] = {}
    for bit in sorted({b for _, b in slots}):
        pins = dump["ports"].get(f"{DATA_PORT}[{bit}]")
        if not pins:
            raise ValueError(f"no pin position for {DATA_PORT}[{bit}]")
        anchors[bit] = [(float(x), float(y)) for x, y in pins]
    # csv order: ties in the banded start of `remap` resolve the same on every dump
    return LatchPlacement(
        position={slots[s]: by_slot[s] for s in slots}, anchors=anchors
    )


def _groups(assign: dict[Slot, int]) -> tuple[dict, dict]:
    rows_m: dict[int, list[int]] = defaultdict(list)
    frames_m: dict[int, list[int]] = defaultdict(list)
    for (f, b), k in assign.items():
        rows_m[b].append(k)
        frames_m[f].append(k)
    return rows_m, frames_m


def costs(slots: dict[Slot, int], placement: LatchPlacement) -> tuple[float, float]:
    """Return the frame data and frame enable MST lengths of `slots` on `placement`.

    Parameters
    ----------
    slots : dict[Slot, int]
        A slot assignment.
    placement : LatchPlacement
        The placed latches.

    Returns
    -------
    tuple[float, float]
        Frame data MST and frame enable MST in um.
    """
    pos = placement.position
    rows_m, frames_m = _groups(slots)
    data = sum(
        mst_length(placement.anchors[b] + [pos[k] for k in v])
        for b, v in rows_m.items()
    )
    enable = sum(mst_length([pos[k] for k in v]) for v in frames_m.values())
    return data, enable


def remap(
    slots: dict[Slot, int],
    placement: LatchPlacement,
    iterations: int,
    radius: float,
    seed: int,
) -> dict[Slot, int]:
    """Return a slot assignment with shorter frame nets on `placement`.

    Parameters
    ----------
    slots : dict[Slot, int]
        The current assignment (the one the placed netlist was built from).
    placement : LatchPlacement
        The placed latches.
    iterations : int
        Number of random pairwise swaps tried.
    radius : float
        Maximum distance (um) between the latches of a tried swap.
    seed : int
        Random seed of the swaps.

    Returns
    -------
    dict[Slot, int]
        The new assignment, a permutation of `slots` on the same slots.
    """
    pos = placement.position

    def cost_row(members: list[int], b: int) -> float:
        return mst_length(placement.anchors[b] + [pos[k] for k in members])

    def cost_frame(members: list[int]) -> float:
        return mst_length([pos[k] for k in members])

    # banded start: rows ordered like their FrameData pins, filled by latch y;
    # inside a row, frames by latch x
    bit_rows = sorted({b for _, b in slots})
    row_size = {b: sum(1 for s in slots if s[1] == b) for b in bit_rows}
    rows_by_pin = sorted(bit_rows, key=lambda b: placement.anchors[b][0][1])
    bits_by_y = sorted(pos, key=lambda k: pos[k][1])
    start: dict[Slot, int] = {}
    i = 0
    for b in rows_by_pin:
        band = bits_by_y[i : i + row_size[b]]
        i += row_size[b]
        row_frames = sorted(f for f, bb in slots if bb == b)
        for f, k in zip(row_frames, sorted(band, key=lambda k: pos[k][0]), strict=True):
            start[(f, b)] = k

    assign = dict(min((slots, start), key=lambda a: sum(costs(a, placement))))
    rows_m, frames_m = _groups(assign)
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
        p1, p2 = pos[k1], pos[k2]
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
    check_permutation(slots, assign)
    return assign


def remap_rounds(
    start: dict[Slot, int],
    place: Callable[[dict[Slot, int]], LatchPlacement],
    max_rounds: int,
    min_gain: float,
    iterations: int,
    radius: float,
    seed: int,
    patience: int = 1,
) -> RemapResult:
    """Alternate placement and remap until the measured frame MST stops shrinking.

    Each round places the current assignment, measures it on its own placement and
    remaps it on that placement for the next round. The gain compares two measured
    rounds: a remap's prediction on the old placement is not reached once the
    netlist is placed again. The result is the measured assignment with the
    shortest frame MST, never an unmeasured remap.

    Parameters
    ----------
    start : dict[Slot, int]
        The assignment of the first placement.
    place : Callable[[dict[Slot, int]], LatchPlacement]
        Builds the netlist of an assignment and returns its placed latches.
    max_rounds : int
        Safety cap on the number of placements. Reaching it before `min_gain` stops
        the rounds logs a warning.
    min_gain : float
        A round's gain is low when its measured frame data plus enable MST is shorter
        than the previous round's by less than this fraction.
    iterations : int
        Swaps tried per remap, see `remap`.
    radius : float
        Swap radius in um, see `remap`.
    seed : int
        Swap seed, see `remap`.
    patience : int
        Stop after this many consecutive rounds with a low gain. The default 1 stops
        at the first one.

    Returns
    -------
    RemapResult
        The chosen assignment and the per-round costs.

    Raises
    ------
    ValueError
        If `max_rounds` or `patience` is below 1.
    """
    if max_rounds < 1:
        raise ValueError(f"max_rounds must be at least 1, got {max_rounds}")
    if patience < 1:
        raise ValueError(f"patience must be at least 1, got {patience}")
    result = RemapResult(slots=start)
    current = start
    best = None
    previous = None
    low_gain_rounds = 0
    for n in range(max_rounds):
        placement = place(current)
        data, enable = costs(current, placement)
        total = data + enable
        gain = None if previous is None else 1 - total / previous
        if best is None or total < best:
            best = total
            result.slots = current
            result.chosen = n
        if gain is not None and gain < min_gain:
            low_gain_rounds += 1
        else:
            low_gain_rounds = 0
        result.converged = low_gain_rounds >= patience
        last = result.converged or n == max_rounds - 1
        new = None if last else remap(current, placement, iterations, radius, seed)
        new_data, new_enable = (None, None) if new is None else costs(new, placement)
        result.rounds.append(
            {
                "data": data,
                "enable": enable,
                "remap_data": new_data,
                "remap_enable": new_enable,
                "gain": gain,
            }
        )
        message = (
            f"ConfigMem remap round {n + 1}: measured frame data MST "
            f"{data / 1000:.2f} mm, frame enable MST {enable / 1000:.2f} mm"
        )
        if gain is not None:
            message += f", gain over round {n} {gain:.1%}"
        if new is not None:
            message += (
                f", remap predicts {new_data / 1000:.2f} / {new_enable / 1000:.2f} mm"
            )
        logger.info(message)
        if last:
            break
        current = new
        previous = total
    if not result.converged:
        last_gain = "none measured" if gain is None else f"{gain:.1%}"
        logger.warning(
            f"ConfigMem remap rounds hit the cap of {max_rounds} placements before "
            f"converging: last gain {last_gain}, minimum gain {min_gain:.1%}"
        )
    return result


def main() -> None:
    """Remap one csv on one latch dump (no re-placement)."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--latches", type=Path, required=True, help="latch dump JSON")
    ap.add_argument("--csv", dest="csv_path", type=Path, required=True)
    ap.add_argument("--out", dest="out_path", type=Path, required=True)
    ap.add_argument("--iterations", type=int, default=REMAP_ITERATIONS)
    ap.add_argument(
        "--radius", type=float, default=REMAP_RADIUS_UM, help="max swap distance, um"
    )
    ap.add_argument("--seed", type=int, default=REMAP_SEED)
    a = ap.parse_args()
    rows, slots = read_csv(a.csv_path)
    placement = parse_latch_dump(json.loads(a.latches.read_text()), slots)
    new = remap(slots, placement, a.iterations, a.radius, a.seed)
    write_csv(a.out_path, rows, new)
    before, after = costs(slots, placement), costs(new, placement)
    logger.info(
        f"frame data MST {before[0] / 1000:.1f} -> {after[0] / 1000:.1f} mm, "
        f"frame enable MST {before[1] / 1000:.1f} -> {after[1] / 1000:.1f} mm"
    )


if __name__ == "__main__":
    main()
