"""OpenDB script: multi-cut via arrays and wider metal on routed clock nets.

Fishbone clock: the row driver in the west IO tile drives its whole row through one via
stack from the buffer output pin up to the TopMetal1 strip. The router builds that stack
from the PDK's single-cut vias at minimum width, so every cut and the short wires
between them carry the full row current. This script replaces each via of the selected
nets with a block via of the PDK's via generation rule for that cut layer (`--cuts` cuts
in a column, the enclosures of the rule). On the `--widen` layers it patches the nets'
wires (RECT on the net's own regular wiring, so the stream-outs see them) to the width
of the widest array pad on that layer. On the `--sweep` layers each wire segment is
drawn as the array pad swept along it: a jog across a column is as wide as the column
is long, so it carries the current of all cuts. On the `--hull` layers each net's pads
and wires are joined into their bounding box, so a via column that sits above the one
below it does not feed its far cuts through its narrow column alone.

A via on a pin (the buffer output) moves to the nearest spot where the array's pad lies
inside one of the pin's shapes (the router's track point may be off a finger's centre),
with a short wire on the upper layer back to the router's point. The router's min-area
patches at a replaced via are dropped (the pad meets the area rule); the decoder cannot
return patch geometry to Python, so a patch anywhere else stops the script. A pad
narrower than its layer's minimum width is patched to that width, and a gap below the
layer's spacing between a pad and another pad or wire of the net is filled.

`--sweep-inner` sweeps every layer between two arrays that is not widened, so no
minimum-width jog stays in series between two arrays.

With `--pin-columns` the via on a pin is not the pin's only pickup: every other shape
of the pin that fits a column of the via's rule gets one, with as many cuts as the shape
allows, and a strap on the upper layer joins all their pads. The buffer's output pin is
fingers joined by thin bars inside the cell; a column on each finger takes the current
off the bars. A column meets the tech LEF's MINIMUMCUT rules (`--min-cut`) on its pin
shape and on the strap, or is left out: the detailed router does not check them
between FIXED shapes.

Every patch (pad, widened or swept segment, hull, notch, strap) is written as a path of
its own with one point: the detailed router anchors a RECT at the first point of its
path segment, DEF and the stream-outs at the point before it, and only on a one-point
path are the two the same.

The wires are written FIXED, so the detailed router neither rips them up nor repairs
around them: it takes a net's wire type from the first path of its wire (as for the
clock strips, clock_strip.tcl), not from the net. The nets are also tagged like the
clock strips, so drt_routing_layers.tcl keeps their wires through the antenna repairs.

Run after FABulous.ClockFirstRouting, which routes these nets.
"""

from collections import Counter
from dataclasses import dataclass, replace
from typing import NamedTuple

import click
import odb
from librelane.logging.logger import info
from librelane.scripts.odbpy.reader import click_odb

from fabulous.fabric_generator.gds_generator.script.odb_protocol import OdbReaderLike

# read by drt_routing_layers.tcl
FIXED_TAG = "fabulous_clock_strip"
# wire type of every rewritten path (the detailed router reads the first one)
FIXED_WIRE = "FIXED"
# fewer cuts would not be an array
MIN_CUTS = 2
# x and y sign of the unrotated orientations (dbTransform.apply rejects Python Rects)
MIRROR = {"R0": (1, 1), "MX": (1, -1), "MY": (-1, 1), "R180": (-1, -1)}

Point = tuple[int, int]
Box = tuple[int, int, int, int]


class PathOp(NamedTuple):
    """Start of a wire path on a layer."""

    layer: str


class PointOp(NamedTuple):
    """A path point, with its extension when the router set one."""

    x: int
    y: int
    ext: int | None


class ViaOp(NamedTuple):
    """A tech via at the last point."""

    name: str
    bottom: str
    top: str


class RectOp(NamedTuple):
    """A patch at the last point (geometry not readable from Python)."""


class TermOp(NamedTuple):
    """An ITerm or BTerm connection of the path."""

    term: object


WireOp = PathOp | PointOp | ViaOp | RectOp | TermOp


class LayerRule(NamedTuple):
    """Minimum width and minimum spacing of a metal layer (DBU)."""

    width: int
    spacing: int


@dataclass(frozen=True)
class ViaArray:
    """A column of cuts from a via generation rule (all lengths in DBU)."""

    rule_name: str
    bottom: str
    cut: str
    top: str
    cut_w: int
    cut_h: int
    pitch: int
    enc_bottom: tuple[int, int]
    enc_top: tuple[int, int]
    cuts: int

    @property
    def name(self) -> str:
        """Block via name, one per rule and cut count."""
        return f"fabulous_{self.rule_name}_{self.cuts}x1"

    def pad_half(self, layer: str) -> Point:
        """Half width and half height of the array's pad on a layer.

        Parameters
        ----------
        layer : str
            The array's bottom or top layer.

        Returns
        -------
        Point
            Half width and half height in DBU.
        """
        enc_x, enc_y = self.enc_bottom if layer == self.bottom else self.enc_top
        span = (self.cuts - 1) * self.pitch + self.cut_h
        return self.cut_w // 2 + enc_x, span // 2 + enc_y


def column_enclosure(overhangs: tuple[int, int]) -> tuple[int, int]:
    """Enclosure (x, y) of a cut column: the larger overhang caps the column ends.

    Parameters
    ----------
    overhangs : tuple[int, int]
        The rule's two overhangs, either way round.

    Returns
    -------
    tuple[int, int]
        Enclosure across (x) and along (y) the column.
    """
    return min(overhangs), max(overhangs)


def centre_in_pin(p: Point, half: Point, pin: Box) -> Point:
    """Nearest point to `p` where a pad of half size `half` lies inside `pin`.

    Parameters
    ----------
    p : Point
        The router's via point.
    half : Point
        Half width and half height of the pad.
    pin : Box
        The pin shape.

    Returns
    -------
    Point
        The array centre.

    Raises
    ------
    SystemExit
        If the pad is larger than the pin shape.
    """
    hx, hy = half
    x0, y0, x1, y1 = pin
    if x1 - x0 < 2 * hx or y1 - y0 < 2 * hy:
        raise SystemExit(
            f"clock_via_array: pad {2 * hx}x{2 * hy} at {p} does not fit in pin "
            f"shape {pin}"
        )
    return min(max(p[0], x0 + hx), x1 - hx), min(max(p[1], y0 + hy), y1 - hy)


def nearest_centre(p: Point, half: Point, shapes: list[Box]) -> Point:
    """Array centre nearest to `p` with the pad inside one of the pin `shapes`.

    Parameters
    ----------
    p : Point
        The router's via point.
    half : Point
        Half width and half height of the pad.
    shapes : list[Box]
        The pin's shapes on the pad's layer.

    Returns
    -------
    Point
        The array centre.

    Raises
    ------
    SystemExit
        If the pad fits in none of the shapes.
    """
    hx, hy = half
    fits = [
        centre_in_pin(p, half, s)
        for s in shapes
        if s[2] - s[0] >= 2 * hx and s[3] - s[1] >= 2 * hy
    ]
    if not fits:
        raise SystemExit(
            f"clock_via_array: pad {2 * hx}x{2 * hy} at {p} fits in no pin shape "
            f"{shapes}"
        )
    return min(fits, key=lambda c: abs(c[0] - p[0]) + abs(c[1] - p[1]))


def jog(a: Point, b: Point) -> list[Point]:
    """Manhattan points from `a` to `b` (`a` excluded): x first, then y.

    Parameters
    ----------
    a : Point
        Start.
    b : Point
        End.

    Returns
    -------
    list[Point]
        One point for a straight step, two for an L.
    """
    if a[0] != b[0] and a[1] != b[1]:
        return [(b[0], a[1]), b]
    return [b]


def cut_boxes(a: ViaArray, centre: Point) -> list[Box]:
    """Return the cuts of an array column centred at `centre`.

    Parameters
    ----------
    a : ViaArray
        The array.
    centre : Point
        Column centre.

    Returns
    -------
    list[Box]
        One box per cut, bottom up.
    """
    cx, cy = centre
    hw, hh = a.cut_w // 2, a.cut_h // 2
    first = cy - (a.cuts - 1) * a.pitch // 2
    return [
        (cx - hw, first + k * a.pitch - hh, cx + hw, first + k * a.pitch + hh)
        for k in range(a.cuts)
    ]


def max_cuts(a: ViaArray, shape: Box) -> int:
    """Most cuts of `a`'s rule whose column pad fits inside `shape` (0 if none).

    Parameters
    ----------
    a : ViaArray
        The array (its cut count is ignored).
    shape : Box
        A pin shape on the array's bottom layer.

    Returns
    -------
    int
        The cut count.
    """
    enc_x, enc_y = a.enc_bottom
    if shape[2] - shape[0] < a.cut_w + 2 * enc_x:
        return 0
    room = shape[3] - shape[1] - a.cut_h - 2 * enc_y
    return room // a.pitch + 1 if room >= 0 else 0


def box_gap(a: Box, b: Box) -> float:
    """Euclidean distance between two boxes (0 when they touch or overlap).

    Parameters
    ----------
    a : Box
        First box.
    b : Box
        Second box.

    Returns
    -------
    float
        The distance in DBU.
    """
    dx = max(a[0] - b[2], b[0] - a[2], 0)
    dy = max(a[1] - b[3], b[1] - a[3], 0)
    return (dx * dx + dy * dy) ** 0.5


def parse_min_cut_rules(
    specs: tuple[str, ...], dbu: int
) -> dict[str, list[tuple[int, int]]]:
    """Layer -> (cuts, width in DBU) of each `--min-cut LAYER:CUTS:WIDTH_UM`.

    Parameters
    ----------
    specs : tuple[str, ...]
        The option values.
    dbu : int
        Database units per micron.

    Returns
    -------
    dict[str, list[tuple[int, int]]]
        The rules per layer.

    Raises
    ------
    SystemExit
        On a value that is not LAYER:CUTS:WIDTH_UM.
    """
    rules: dict[str, list[tuple[int, int]]] = {}
    for spec in specs:
        parts = spec.split(":")
        try:
            layer, cuts, width = parts[0], int(parts[1]), float(parts[2])
        except (IndexError, ValueError):
            raise SystemExit(
                f"clock_via_array: --min-cut {spec}, expected LAYER:CUTS:WIDTH_UM"
            ) from None
        if len(parts) != 3 or not layer or cuts < 1:
            raise SystemExit(
                f"clock_via_array: --min-cut {spec}, expected LAYER:CUTS:WIDTH_UM"
            )
        rules.setdefault(layer, []).append((cuts, round(width * dbu)))
    return rules


def min_cuts_for(rules: list[tuple[int, int]], box: Box) -> int:
    """Cuts a via needs onto `box` by its layer's MINIMUMCUT rules (1 without).

    A rule (cuts, width) applies when the box is at least `width` wide, as the
    detailed router reads it.

    Parameters
    ----------
    rules : list[tuple[int, int]]
        (cuts, width in DBU) per MINIMUMCUT rule of the layer.
    box : Box
        The metal the via lands on.

    Returns
    -------
    int
        The cut count.
    """
    width = min(box[2] - box[0], box[3] - box[1])
    return max((cuts for cuts, w in rules if width >= w), default=1)


def grid_centre(shape: Box, half: Point, grid: int) -> Point | None:
    """Grid point at the centre of `shape` whose pad of `half` stays inside the shape.

    The centre snaps down onto the grid, and moves up to the first grid point that
    keeps the pad inside if snapping down pushed it out.

    Parameters
    ----------
    shape : Box
        A pin shape.
    half : Point
        Half width and half height of the pad.
    grid : int
        Manufacturing grid.

    Returns
    -------
    Point | None
        The centre, or None if no grid point keeps the pad inside.
    """
    centre = []
    for lo, hi, h in ((shape[0], shape[2], half[0]), (shape[1], shape[3], half[1])):
        first = -(-(lo + h) // grid) * grid
        last = (hi - h) // grid * grid
        if first > last:
            return None
        centre.append(min(max((lo + hi) // 2 // grid * grid, first), last))
    return centre[0], centre[1]


def pin_columns(
    a: ViaArray,
    centre: Point,
    shapes: list[Box],
    cut_space: int,
    grid: int,
    bottom_rules: list[tuple[int, int]] | None = None,
) -> list[tuple[ViaArray, Point]]:
    """Extra columns of `a`'s rule on the pin shapes the column at `centre` misses.

    One column per shape, centred in it with as many cuts as fit; a column whose cuts
    come closer than `cut_space` to a column already placed is left out (larger
    shapes first, so the overlapping bars of a finger pin lose to the fingers).

    Parameters
    ----------
    a : ViaArray
        The array that replaced the router's via on the pin.
    centre : Point
        Its centre.
    shapes : list[Box]
        The pin's shapes on the array's bottom layer.
    cut_space : int
        Minimum spacing of the cut layer.
    grid : int
        Manufacturing grid: column centres snap down onto it.
    bottom_rules : list[tuple[int, int]] | None
        MINIMUMCUT rules (cuts, width in DBU) of the bottom layer: a shape that
        needs more cuts than fit gets no column.

    Returns
    -------
    list[tuple[ViaArray, Point]]
        The extra columns.
    """
    placed = cut_boxes(a, centre)
    columns = []
    by_size = sorted(set(shapes), key=lambda b: (-(b[2] - b[0]) * (b[3] - b[1]), b))
    for shape in by_size:
        # the most cuts whose pad still fits the shape once on the grid
        need = min_cuts_for(bottom_rules or [], shape)
        for n in range(max_cuts(a, shape), need - 1, -1):
            col = replace(a, cuts=n)
            c = grid_centre(shape, col.pad_half(a.bottom), grid)
            if c is not None:
                break
        else:
            continue
        cuts = cut_boxes(col, c)
        if any(box_gap(cut, p) < cut_space for cut in cuts for p in placed):
            continue
        placed += cuts
        columns.append((col, c))
    return columns


def widen(p0: Point, p1: Point, half: int) -> Box:
    """Patch around the segment `p0`-`p1`, `half` on every side, relative to `p1`.

    Parameters
    ----------
    p0 : Point
        Segment start.
    p1 : Point
        Segment end, the encoder's current point.
    half : int
        Half the wire width.

    Returns
    -------
    Box
        Deltas for `dbWireEncoder.addRect`.
    """
    x0, x1 = sorted((p0[0], p1[0]))
    y0, y1 = sorted((p0[1], p1[1]))
    return (x0 - half - p1[0], y0 - half - p1[1], x1 + half - p1[0], y1 + half - p1[1])


def sweep(p0: Point, p1: Point, half: Point) -> Box:
    """Area a pad of half size `half` covers moving from `p0` to `p1`.

    Parameters
    ----------
    p0 : Point
        Segment start.
    p1 : Point
        Segment end.
    half : Point
        Half width and half height of the pad.

    Returns
    -------
    Box
        The swept box, absolute.
    """
    hx, hy = half
    return (
        min(p0[0], p1[0]) - hx,
        min(p0[1], p1[1]) - hy,
        max(p0[0], p1[0]) + hx,
        max(p0[1], p1[1]) + hy,
    )


def notch_fill(a: Box, b: Box, spacing: int) -> Box | None:
    """Fill between two pads that face each other closer than `spacing`.

    Parameters
    ----------
    a : Box
        One pad.
    b : Box
        The other pad on the same layer.
    spacing : int
        The layer's minimum spacing.

    Returns
    -------
    Box | None
        The gap between the facing edges, or None if the pads overlap, do not face
        each other or are far enough apart.
    """
    gap_x = max(a[0], b[0]) - min(a[2], b[2])
    gap_y = max(a[1], b[1]) - min(a[3], b[3])
    if 0 < gap_x < spacing and gap_y < 0:
        return min(a[2], b[2]), max(a[1], b[1]), max(a[0], b[0]), min(a[3], b[3])
    if 0 < gap_y < spacing and gap_x < 0:
        return max(a[0], b[0]), min(a[3], b[3]), min(a[2], b[2]), max(a[1], b[1])
    return None


def contains(outer: Box, inner: Box) -> bool:
    """Return whether `inner` lies inside `outer`.

    Parameters
    ----------
    outer : Box
        The covering box.
    inner : Box
        The covered box.

    Returns
    -------
    bool
        True if every edge of `inner` is inside or on `outer`.
    """
    return (
        outer[0] <= inner[0]
        and outer[1] <= inner[1]
        and inner[2] <= outer[2]
        and inner[3] <= outer[3]
    )


def touches(a: Box, b: Box) -> bool:
    """Return whether two boxes overlap or share an edge.

    Parameters
    ----------
    a : Box
        One box.
    b : Box
        The other box.

    Returns
    -------
    bool
        True if the boxes have at least a common edge segment or corner.
    """
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def overlaps(a: Box, b: Box) -> bool:
    """Return whether two boxes share interior area (a common edge does not count).

    Parameters
    ----------
    a : Box
        One box.
    b : Box
        The other box.

    Returns
    -------
    bool
        True if the interiors intersect.
    """
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def via_point(ops: list[WireOp], i: int) -> Point:
    """Return the point a via at `ops[i]` sits on: the last point before it.

    Parameters
    ----------
    ops : list[WireOp]
        Decoded wire.
    i : int
        Index of the via.

    Returns
    -------
    Point
        The via position.

    Raises
    ------
    SystemExit
        If no point precedes the via.
    """
    for op in reversed(ops[:i]):
        if isinstance(op, PointOp):
            return op.x, op.y
    raise SystemExit("clock_via_array: via without a point before it")


class Rewrite:
    """Encoder calls that redraw a decoded wire with via arrays and wide segments.

    Parameters
    ----------
    arrays : dict[str, ViaArray]
        Tech via name -> its array.
    centres : dict[int, Point]
        Op index of a replaced via -> the array centre.
    wide_half : dict[str, int]
        Layer -> half width of the patches on it.
    rules : dict[str, LayerRule]
        Layer -> its width and spacing rule, for every layer an array lands on.
    sweep_half : dict[str, Point] | None
        Layer -> half size of the pad swept along its segments (no layer if None).
    hull_layers : set[str] | None
        Layers on which the net's pads and wires are joined into their bounding box.
    columns : dict[int, list[tuple[ViaArray, Point]]] | None
        Op index of a replaced via on a pin -> extra columns on the pin's other
        shapes, joined with it by a strap on the via's upper layer.
    min_cuts : dict[str, list[tuple[int, int]]] | None
        Layer -> its MINIMUMCUT rules (cuts, width in DBU): a column with fewer
        cuts than the strap's width needs is left out.
    """

    def __init__(
        self,
        arrays: dict[str, ViaArray],
        centres: dict[int, Point],
        wide_half: dict[str, int],
        rules: dict[str, LayerRule],
        sweep_half: dict[str, Point] | None = None,
        hull_layers: set[str] | None = None,
        columns: dict[int, list[tuple[ViaArray, Point]]] | None = None,
        min_cuts: dict[str, list[tuple[int, int]]] | None = None,
    ) -> None:
        self.arrays = arrays
        self.centres = centres
        self.wide_half = wide_half
        self.rules = rules
        self.sweep_half = sweep_half or {}
        self.hull_layers = hull_layers or set()
        self.columns = columns or {}
        self.min_cuts = min_cuts or {}
        self.column_calls: list[tuple] = []
        self.straps: list[tuple[str, Box]] = []
        self.pads: list[tuple[str, Box]] = []
        self.wires: list[tuple[str, Box]] = []
        self.hulls: list[tuple[str, Box]] = []
        self.fills: list[tuple[str, Box]] = []
        self.patches: list[tuple[str, Box]] = []
        self.calls: list[tuple] = []
        self.count: Counter[str] = Counter()
        self.layer: str | None = None
        self.last: Point | None = None

    def run(self, ops: list[WireOp]) -> list[tuple]:
        """Translate the ops; paths left with a single point are dropped.

        Parameters
        ----------
        ops : list[WireOp]
            Decoded wire.

        Returns
        -------
        list[tuple]
            Encoder calls: (method, *args), layers and vias by name, every path FIXED.

        Raises
        ------
        SystemExit
            On a patch away from the replaced vias, or on a hull layer whose shapes
            do not touch each other.
        """
        spots = set()
        for i, op in enumerate(ops):
            if isinstance(op, ViaOp) and op.name in self.arrays:
                x, y = via_point(ops, i)
                spots |= {(x, y, op.bottom), (x, y, op.top)}
        for i, op in enumerate(ops):
            if isinstance(op, PathOp):
                self.calls.append(("newPath", op.layer, FIXED_WIRE))
                self.layer, self.last = op.layer, None
            elif isinstance(op, PointOp) and op.ext is not None:
                self.calls.append(("addPointExt", op.x, op.y, op.ext))
                self.last = (op.x, op.y)
            elif isinstance(op, PointOp):
                self._point((op.x, op.y))
            elif isinstance(op, ViaOp):
                self._via(i, op)
            elif isinstance(op, RectOp):
                if self.last is None or (*self.last, self.layer) not in spots:
                    raise SystemExit(
                        f"clock_via_array: patch on {self.layer} at {self.last} is "
                        "not at a replaced via (patch geometry cannot be read)"
                    )
                self.count["patches dropped"] += 1
            else:
                self.calls.append(("term", op.term))
        self.calls += self.column_calls
        for layer, box in self.patches:
            self._rect(layer, box)
        for layer in sorted(self.hull_layers):
            self._hull(layer)
        self._fill_notches()
        return self._drop_single_points()

    def _hull(self, layer: str) -> None:
        # a via column above the one below it feeds its far cuts through the narrow
        # column alone; the bounding box gives every cut the full width
        shapes = [box for lay, box in self.pads + self.wires if lay == layer]
        if not shapes:
            return
        group = [shapes[0]]
        rest = shapes[1:]
        while True:
            joined = [b for b in rest if any(touches(b, g) for g in group)]
            if not joined:
                break
            group += joined
            rest = [b for b in rest if b not in joined]
        if rest:
            raise SystemExit(
                f"clock_via_array: {layer} shapes of the net are not one group, "
                f"no hull over {rest[0]}"
            )
        hull = (
            min(b[0] for b in shapes),
            min(b[1] for b in shapes),
            max(b[2] for b in shapes),
            max(b[3] for b in shapes),
        )
        if any(contains(box, hull) for box in shapes):
            return
        self._rect(layer, hull)
        self.wires.append((layer, hull))
        self.hulls.append((layer, hull))
        self.count["hulls drawn"] += 1

    def _rect(self, layer: str, box: Box) -> None:
        # a one-point path: the router and the stream-outs anchor the RECT alike
        x0, y0, x1, y1 = box
        self.calls += [
            ("newPath", layer, FIXED_WIRE),
            ("addPoint", x0, y0),
            ("addRect", 0, 0, x1 - x0, y1 - y0),
        ]

    def _point(self, p: Point) -> None:
        self.calls.append(("addPoint", *p))
        if self.last is not None and p != self.last and self.layer in self.sweep_half:
            box = sweep(self.last, p, self.sweep_half[self.layer])
            self.patches.append((self.layer, box))
            self.count["segments swept"] += 1
            self.wires.append((self.layer, box))
        elif self.last is not None and p != self.last:
            half = self.wide_half.get(self.layer, self.rules[self.layer].width // 2)
            dx0, dy0, dx1, dy1 = widen(self.last, p, half)
            box = (p[0] + dx0, p[1] + dy0, p[0] + dx1, p[1] + dy1)
            if self.layer in self.wide_half:
                self.patches.append((self.layer, box))
                self.count["segments widened"] += 1
            self.wires.append((self.layer, box))
        self.last = p

    def _via(self, i: int, op: ViaOp) -> None:
        other = op.top if self.layer == op.bottom else op.bottom
        here, centre = self.last, self.centres[i]
        if here is None:
            raise SystemExit(
                f"clock_via_array: via {op.name} without a point before it"
            )
        if centre != here:
            self.count["vias moved into the pin"] += 1
            if self.calls[-2][0] == "newPath":
                # the path only leads to the via: start it at the array instead
                self.calls[-1] = ("addPoint", *centre)
                self.last = centre
            else:
                for q in jog(here, centre):
                    self._point(q)
        a = self.arrays[op.name]
        self._pad(a, self.layer, centre)
        self.calls.append(("addVia", a.name))
        self.layer = other
        self._pad(a, other, centre)
        self.count["vias"] += 1
        if i in self.columns:
            self._columns(a, self.columns[i])
        if centre != here:
            for q in jog(centre, here):
                self._point(q)

    def _columns(self, a: ViaArray, cols: list[tuple[ViaArray, Point]]) -> None:
        # each column is a path of its own (a via at one point); the strap joins the
        # upper pads, the pin's own metal the lower ones, whichever way the wire runs
        top = a.top
        tops = [pad for lay, pad in self.pads if lay == top][-1:]
        wide = _bbox(tops + [self._pad_box(col, top, c) for col, c in cols])
        need = min_cuts_for(self.min_cuts.get(top, []), wide)
        if a.cuts < need:
            raise SystemExit(
                f"clock_via_array: {a.name} has {a.cuts} cuts, the {top} strap "
                f"needs {need} (MINIMUMCUT)"
            )
        kept = [(col, c) for col, c in cols if col.cuts >= need]
        self.count["pin columns below the minimum cut"] += len(cols) - len(kept)
        for col, c in kept:
            self.column_calls += [
                ("newPath", a.bottom, FIXED_WIRE),
                ("addPoint", *c),
                ("addVia", col.name),
            ]
            self._pad(col, a.bottom, c)
            self._pad(col, top, c)
            tops.append(self.pads[-1][1])
            self.count["pin columns"] += 1
            self.count["pin column cuts"] += col.cuts
        strap = _bbox(tops)
        self.patches.append((top, strap))
        self.wires.append((top, strap))
        self.straps.append((top, strap))

    def _pad_box(self, a: ViaArray, layer: str, centre: Point) -> Box:
        hx, hy = a.pad_half(layer)
        half_min = -(-self.rules[layer].width // 2)
        nx, ny = max(hx, half_min), max(hy, half_min)
        cx, cy = centre
        return (cx - nx, cy - ny, cx + nx, cy + ny)

    def _pad(self, a: ViaArray, layer: str, centre: Point) -> None:
        hx, hy = a.pad_half(layer)
        pad = self._pad_box(a, layer, centre)
        cx, cy = centre
        if (pad[2] - cx, pad[3] - cy) != (hx, hy):
            self.patches.append((layer, pad))
            self.count["pads raised to min width"] += 1
        self.pads.append((layer, pad))

    def _fill_notches(self) -> None:
        # pad against pad, and pad against the net's wires (the router's wires alone
        # are already legal); a gap another shape of the net covers is no notch
        shapes = self.pads + self.wires
        for i, (layer, a) in enumerate(self.pads):
            for other, b in self.pads[i + 1 :] + self.wires:
                gap = (
                    notch_fill(a, b, self.rules[layer].spacing)
                    if other == layer
                    else None
                )
                if gap is None or any(
                    lay == layer and contains(box, gap) for lay, box in shapes
                ):
                    continue
                self._rect(layer, gap)
                self.fills.append((layer, gap))
                self.count["notches filled"] += 1

    def _drop_single_points(self) -> list[tuple]:
        # a path left with one point (it only carried a dropped patch) draws nothing
        paths: list[list[tuple]] = []
        for call in self.calls:
            if call[0] == "newPath" or not paths:
                paths.append([])
            paths[-1].append(call)
        kept = []
        for path in paths:
            if [c[0] for c in path] != ["newPath", "addPoint"]:
                kept += path
        return kept


def _decode(wire) -> list[WireOp]:  # noqa: ANN001
    dec = odb.dbWireDecoder()
    dec.begin(wire)
    ops: list[WireOp] = []
    while True:
        op = dec.next()
        if op == odb.dbWireDecoder.END_DECODE:
            return ops
        if op == odb.dbWireDecoder.PATH:
            ops.append(PathOp(dec.getLayer().getName()))
        elif op == odb.dbWireDecoder.POINT:
            x, y = dec.getPoint()
            ops.append(PointOp(x, y, None))
        elif op == odb.dbWireDecoder.POINT_EXT:
            x, y, ext = dec.getPoint_ext()
            ops.append(PointOp(x, y, ext))
        elif op == odb.dbWireDecoder.TECH_VIA:
            v = dec.getTechVia()
            bottom, top = v.getBottomLayer().getName(), v.getTopLayer().getName()
            ops.append(ViaOp(v.getName(), bottom, top))
        elif op == odb.dbWireDecoder.RECT:
            ops.append(RectOp())
        elif op == odb.dbWireDecoder.ITERM:
            ops.append(TermOp(dec.getITerm()))
        elif op == odb.dbWireDecoder.BTERM:
            ops.append(TermOp(dec.getBTerm()))
        else:
            raise SystemExit(f"clock_via_array: wire opcode {op} not supported")


def _arrays(tech, cuts: int) -> dict[str, ViaArray]:  # noqa: ANN001
    by_cut = {}
    for rule in tech.getViaGenerateRules():
        cut, metals = None, []
        for i in range(rule.getViaLayerRuleCount()):
            lr = rule.getViaLayerRule(i)
            if lr.getLayer().getType() == "CUT":
                cut = lr
            else:
                metals.append(lr)
        if cut is None or len(metals) != 2:
            continue
        bottom, top = sorted(metals, key=lambda lr: lr.getLayer().getRoutingLevel())
        rect = cut.getRect()
        # the generate rule's SPACING is the cut pitch
        _, pitch_y = cut.getSpacing()
        by_cut[cut.getLayer().getName()] = ViaArray(
            rule_name=rule.getName(),
            bottom=bottom.getLayer().getName(),
            cut=cut.getLayer().getName(),
            top=top.getLayer().getName(),
            cut_w=rect.dx(),
            cut_h=rect.dy(),
            pitch=pitch_y,
            enc_bottom=column_enclosure(tuple(bottom.getEnclosure())),
            enc_top=column_enclosure(tuple(top.getEnclosure())),
            cuts=cuts,
        )
    return by_cut


def _block_via(block, tech, a: ViaArray):  # noqa: ANN001, ANN202
    via = block.findVia(a.name)
    if via is not None:
        return via
    p = odb.dbViaParams()
    p.setBottomLayer(tech.findLayer(a.bottom))
    p.setCutLayer(tech.findLayer(a.cut))
    p.setTopLayer(tech.findLayer(a.top))
    p.setXCutSize(a.cut_w)
    p.setYCutSize(a.cut_h)
    # the params want the gap between cuts, not the pitch
    p.setXCutSpacing(a.pitch - a.cut_w)
    p.setYCutSpacing(a.pitch - a.cut_h)
    p.setXBottomEnclosure(a.enc_bottom[0])
    p.setYBottomEnclosure(a.enc_bottom[1])
    p.setXTopEnclosure(a.enc_top[0])
    p.setYTopEnclosure(a.enc_top[1])
    p.setNumCutRows(a.cuts)
    p.setNumCutCols(1)
    via = odb.dbVia.create(block, a.name)
    via.setViaGenerateRule(tech.findViaGenerateRule(a.rule_name))
    via.setViaParams(p)
    return via


def _pin_shapes(net, layer: str) -> list[list[Box]]:  # noqa: ANN001
    # one list per pin (ITerm) of the net
    pins = []
    for it in net.getITerms():
        inst = it.getInst()
        if inst.getOrient() not in MIRROR:
            raise SystemExit(
                f"clock_via_array: {inst.getName()} is rotated ({inst.getOrient()})"
            )
        sx, sy = MIRROR[inst.getOrient()]
        ox, oy = inst.getOrigin()
        shapes = []
        for mpin in it.getMTerm().getMPins():
            for g in mpin.getGeometry():
                if g.getTechLayer() and g.getTechLayer().getName() == layer:
                    xs = sorted((ox + sx * g.xMin(), ox + sx * g.xMax()))
                    ys = sorted((oy + sy * g.yMin(), oy + sy * g.yMax()))
                    shapes.append((xs[0], ys[0], xs[1], ys[1]))
        pins.append(shapes)
    return pins


def pin_at(pins: list[list[Box]], p: Point) -> list[Box]:
    """Shapes of the one pin that has a shape under `p` (empty if none has).

    Parameters
    ----------
    pins : list[list[Box]]
        Each pin's shapes on the via's bottom layer.
    p : Point
        The router's via point.

    Returns
    -------
    list[Box]
        That pin's shapes.

    Raises
    ------
    SystemExit
        If shapes of two pins lie under `p`.
    """
    hit = [
        shapes
        for shapes in pins
        if any(s[0] <= p[0] <= s[2] and s[1] <= p[1] <= s[3] for s in shapes)
    ]
    if len(hit) > 1:
        raise SystemExit(f"clock_via_array: the via at {p} lands on {len(hit)} pins")
    return hit[0] if hit else []


def _inst_box(inst, g) -> Box:  # noqa: ANN001
    sx, sy = MIRROR[inst.getOrient()]
    ox, oy = inst.getOrigin()
    xs = sorted((ox + sx * g.xMin(), ox + sx * g.xMax()))
    ys = sorted((oy + sy * g.yMin(), oy + sy * g.yMax()))
    return (xs[0], ys[0], xs[1], ys[1])


def box_spacing(tl: odb.dbTechLayer, box: Box) -> int:
    """Spacing `box` needs to the shapes of other nets on its layer `tl`.

    The spacing table's entry for the box's width at its full length as parallel run:
    a neighbour no wider than the box needs no more. Without a table it is the
    layer's minimum spacing.

    Parameters
    ----------
    tl : odb.dbTechLayer
        The box's layer.
    box : Box
        The rectangle.

    Returns
    -------
    int
        The spacing in DBU.

    Raises
    ------
    SystemExit
        If the layer has a TWOWIDTHS spacing table, which this check does not read.
    """
    if tl.hasTwoWidthsSpacingRules():
        raise SystemExit(
            f"clock_via_array: {tl.getName()} has a TWOWIDTHS spacing table, "
            "which the spacing check does not read"
        )
    if not tl.hasV55SpacingRules():
        return tl.getSpacing()
    w, h = box[2] - box[0], box[3] - box[1]
    return tl.findV55Spacing(min(w, h), max(w, h))


def _box(b) -> Box:  # noqa: ANN001
    return (b.xMin(), b.yMin(), b.xMax(), b.yMax())


def _bbox(boxes: list[Box]) -> Box:
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _shifted(b: Box, dx: int, dy: int) -> Box:
    return (b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy)


def _wire_meets(wire, tl, area: Box, half: int, patch: int) -> bool:  # noqa: ANN001
    # segments and vias are exact, a segment as wide as its path's non-default rule
    # on the layer; a patch cannot be read from Python (the decoder's getRect wants
    # C++ output arguments), so a patch counts when its anchor point is within the
    # longest patch the layer's minimum area allows
    layer = tl.getName()
    dec = odb.dbWireDecoder()
    dec.begin(wire)
    cur, last, ndr = None, None, None
    grown = (area[0] - patch, area[1] - patch, area[2] + patch, area[3] + patch)
    path_starts = (
        odb.dbWireDecoder.PATH,
        odb.dbWireDecoder.JUNCTION,
        odb.dbWireDecoder.SHORT,
        odb.dbWireDecoder.VWIRE,
    )
    while True:
        op = dec.next()
        if op == odb.dbWireDecoder.END_DECODE:
            return False
        if op in path_starts:
            # every sub-path sets its layer; a JUNCTION path repeats its junction point
            cur, last, ndr = dec.getLayer().getName(), None, None
        elif op == odb.dbWireDecoder.RULE:
            ndr = dec.getRule().getNonDefaultRule()
        elif op in (odb.dbWireDecoder.POINT, odb.dbWireDecoder.POINT_EXT):
            rule = ndr.getLayerRule(tl) if ndr is not None else None
            seg_half = rule.getWidth() // 2 if rule is not None else half
            if op == odb.dbWireDecoder.POINT:
                p, ext = tuple(dec.getPoint()), seg_half
            else:
                x, y, e = dec.getPoint_ext()
                p, ext = (x, y), max(seg_half, e)
            if cur == layer and last is not None and p != last:
                seg = (
                    min(p[0], last[0]) - ext,
                    min(p[1], last[1]) - ext,
                    max(p[0], last[0]) + ext,
                    max(p[1], last[1]) + ext,
                )
                if overlaps(seg, area):
                    return True
            last = p
        elif op in (odb.dbWireDecoder.TECH_VIA, odb.dbWireDecoder.VIA):
            v = dec.getTechVia() if op == odb.dbWireDecoder.TECH_VIA else dec.getVia()
            for b in v.getBoxes():
                if b.getTechLayer() and b.getTechLayer().getName() == layer:
                    x0, y0, x1, y1 = _box(b)
                    vb = (last[0] + x0, last[1] + y0, last[0] + x1, last[1] + y1)
                    if overlaps(vb, area):
                        return True
            bottom = v.getBottomLayer().getName()
            cur = v.getTopLayer().getName() if cur == bottom else bottom
        elif (
            op == odb.dbWireDecoder.RECT
            and cur == layer
            and contains(grown, (*last, *last))
        ):
            return True


def _foreign_shapes(
    block,  # noqa: ANN001
    net,  # noqa: ANN001
    layer: str,
    area: Box,
    drawn: list[tuple[str, str, Box]],
) -> list[str]:
    """Shapes on `layer` of other nets, cells and blockages that overlap `area`.

    `drawn` holds (net, layer, box) of the shapes this run already wrote: their
    patches are larger than the minimum-area patch the wire check assumes.
    """
    hits = []
    own = net.getName()
    tl = block.getTech().findLayer(layer)
    dbu = block.getDbUnitsPerMicron()
    half = tl.getWidth() // 2
    patch = max(tl.getWidth(), int(tl.getArea() * dbu * dbu) // tl.getWidth())
    for inst in block.getInsts():
        if not overlaps(_box(inst.getBBox()), area):
            continue
        if inst.getOrient() not in MIRROR:
            raise SystemExit(
                f"clock_via_array: {inst.getName()} is rotated ({inst.getOrient()})"
            )
        for it in inst.getITerms():
            if it.getNet() is not None and it.getNet().getName() == own:
                continue
            for mpin in it.getMTerm().getMPins():
                for g in mpin.getGeometry():
                    tg = g.getTechLayer()
                    if (
                        tg
                        and tg.getName() == layer
                        and overlaps(_inst_box(inst, g), area)
                    ):
                        hits.append(f"pin {inst.getName()}/{it.getMTerm().getName()}")
        for g in inst.getMaster().getObstructions():
            tg = g.getTechLayer()
            if tg and tg.getName() == layer and overlaps(_inst_box(inst, g), area):
                hits.append(f"obstruction of {inst.getName()}")
    for obs in block.getObstructions():
        b = obs.getBBox()
        tg = b.getTechLayer()
        if tg and tg.getName() == layer and overlaps(_box(b), area):
            hits.append("block obstruction")
    for bt in block.getBTerms():
        if bt.getNet() is not None and bt.getNet().getName() == own:
            continue
        for bp in bt.getBPins():
            for b in bp.getBoxes():
                tg = b.getTechLayer()
                if tg and tg.getName() == layer and overlaps(_box(b), area):
                    hits.append(f"pin {bt.getName()}")
    for other in block.getNets():
        if other.getName() == own:
            continue
        for sw in other.getSWires():
            for sb in sw.getWires():
                if sb.isVia():
                    # a via SBox has no layer itself, the boxes of its via do
                    vx, vy = sb.getViaXY()
                    v = sb.getTechVia() or sb.getBlockVia()
                    shapes = [
                        (b.getTechLayer(), _shifted(_box(b), vx, vy))
                        for b in v.getBoxes()
                    ]
                else:
                    shapes = [(sb.getTechLayer(), _box(sb))]
                for tg, box in shapes:
                    if tg and tg.getName() == layer and overlaps(box, area):
                        hits.append(f"special wire of {other.getName()}")
        w = other.getWire()
        if w is not None and _wire_meets(w, tl, area, half, patch):
            hits.append(f"wire of {other.getName()}")
    for name, lay, box in drawn:
        if name != own and lay == layer and overlaps(box, area):
            hits.append(f"{layer} shape drawn on {name}")
    return hits


def _covered_pins(block, net, layer: str, area: Box) -> list[str]:  # noqa: ANN001
    """Signal pins of other nets on `layer` under `area`: a strap there blocks them."""
    hits = []
    for inst in block.getInsts():
        if not overlaps(_box(inst.getBBox()), area):
            continue
        if inst.getOrient() not in MIRROR:
            raise SystemExit(
                f"clock_via_array: {inst.getName()} is rotated ({inst.getOrient()})"
            )
        for it in inst.getITerms():
            own = it.getNet() is not None and it.getNet().getName() == net.getName()
            if own or it.getSigType() in ("POWER", "GROUND"):
                continue
            for mpin in it.getMTerm().getMPins():
                for g in mpin.getGeometry():
                    tg = g.getTechLayer()
                    if (
                        tg
                        and tg.getName() == layer
                        and overlaps(_inst_box(inst, g), area)
                    ):
                        hits.append(f"{inst.getName()}/{it.getMTerm().getName()}")
    return hits


def pin_columns_of(  # noqa: ANN001
    a: ViaArray,
    centre: Point,
    shapes: list[Box],
    tech,  # noqa: ANN001
    bottom_rules: list[tuple[int, int]],
) -> list:
    """`pin_columns` with the cut spacing and grid of the technology."""
    cut_space = tech.findLayer(a.cut).getSpacing()
    if cut_space <= 0:
        raise SystemExit(f"clock_via_array: no spacing rule on cut layer {a.cut}")
    grid = tech.getManufacturingGrid() if tech.hasManufacturingGrid() else 1
    return pin_columns(a, centre, shapes, cut_space, grid, bottom_rules)


def _encode(net, tech, calls: list[tuple], vias: dict) -> None:  # noqa: ANN001
    odb.dbWire.destroy(net.getWire())
    enc = odb.dbWireEncoder()
    enc.begin(odb.dbWire.create(net))
    for method, *args in calls:
        if method == "newPath":
            enc.newPath(tech.findLayer(args[0]), args[1])
        elif method in ("addPoint", "addPointExt"):
            enc.addPoint(*args)
        elif method == "addRect":
            enc.addRect(*args)
        elif method == "addVia":
            enc.addVia(vias[args[0]])
        elif isinstance(args[0], odb.dbITerm):
            enc.addITerm(args[0])
        else:
            enc.addBTerm(args[0])
    enc.end()


@click.option(
    "--port",
    "ports",
    multiple=True,
    required=True,
    help="Port whose net gets the via arrays.",
)
@click.option("--cuts", type=int, required=True, help="Cuts per via, in a column.")
@click.option(
    "--widen",
    "wide_layers",
    multiple=True,
    help="Layer whose wires of the nets are patched to the widest array pad on it.",
)
@click.option(
    "--sweep",
    "sweep_layers",
    multiple=True,
    help="Layer whose wire segments of the nets are drawn as the largest array pad on "
    "it swept along them.",
)
@click.option(
    "--hull",
    "hull_layers",
    multiple=True,
    help="Layer on which each net's pads and wires are joined into their bounding box.",
)
@click.option(
    "--sweep-inner",
    is_flag=True,
    help="Sweep every layer between two via arrays (the stack's inner layers) that "
    "is not a --widen layer, besides the --sweep layers.",
)
@click.option(
    "--pin-columns",
    "with_pin_columns",
    is_flag=True,
    help="Also put a via column on every other shape of a pin the nets' vias land "
    "on, joined by a strap on the upper layer.",
)
@click.option(
    "--min-cut",
    "min_cut_rules",
    multiple=True,
    help="MINIMUMCUT rule of the tech LEF as LAYER:CUTS:WIDTH_UM: pin columns onto "
    "metal at least that wide get at least that many cuts, or none.",
)
@click.command()
@click_odb
def main(
    reader: OdbReaderLike,
    ports: tuple[str, ...],
    cuts: int,
    wide_layers: tuple[str, ...],
    sweep_layers: tuple[str, ...],
    hull_layers: tuple[str, ...],
    sweep_inner: bool,
    with_pin_columns: bool,
    min_cut_rules: tuple[str, ...],
) -> None:
    """Replace the vias of routed clock nets with multi-cut arrays."""
    block = reader.block
    tech = reader.db.getTech()
    if cuts < MIN_CUTS:
        raise SystemExit(f"clock_via_array: --cuts {cuts}, at least {MIN_CUTS}")
    by_cut = _arrays(tech, cuts)
    wide_half = {}
    for layer in wide_layers:
        pads = [
            a.pad_half(layer)[0] for a in by_cut.values() if layer in (a.bottom, a.top)
        ]
        if not pads:
            raise SystemExit(f"clock_via_array: no via array lands on --widen {layer}")
        wide_half[layer] = max(pads)
    sweep_half = {}
    if sweep_inner:
        inner = {a.top for a in by_cut.values()} & {a.bottom for a in by_cut.values()}
        sweep_layers = tuple(sorted(set(sweep_layers) | (inner - set(wide_layers))))
    for layer in sweep_layers:
        if layer in wide_half:
            raise SystemExit(f"clock_via_array: {layer} is both --widen and --sweep")
        halves = [
            a.pad_half(layer) for a in by_cut.values() if layer in (a.bottom, a.top)
        ]
        if not halves:
            raise SystemExit(f"clock_via_array: no via array lands on --sweep {layer}")
        sweep_half[layer] = (max(h[0] for h in halves), max(h[1] for h in halves))
    for layer in hull_layers:
        if not any(layer in (a.bottom, a.top) for a in by_cut.values()):
            raise SystemExit(f"clock_via_array: no via array lands on --hull {layer}")
    rules = {}
    for a in by_cut.values():
        for layer in (a.bottom, a.top):
            tl = tech.findLayer(layer)
            rules[layer] = LayerRule(tl.getWidth(), tl.getSpacing())
    min_cuts = parse_min_cut_rules(min_cut_rules, block.getDbUnitsPerMicron())
    drawn: list[tuple[str, str, Box]] = []
    for port in ports:
        bterm = block.findBTerm(port)
        if bterm is None or bterm.getNet() is None:
            raise SystemExit(f"clock_via_array: port {port} not found")
        net = bterm.getNet()
        if net.getWire() is None:
            raise SystemExit(f"clock_via_array: {net.getName()} is not routed")
        ops = _decode(net.getWire())
        arrays, centres, columns = {}, {}, {}
        for i, op in enumerate(ops):
            if not isinstance(op, ViaOp):
                continue
            cut = next(
                b.getTechLayer().getName()
                for b in tech.findVia(op.name).getBoxes()
                if b.getTechLayer().getType() == "CUT"
            )
            if cut not in by_cut:
                raise SystemExit(
                    f"clock_via_array: no via generation rule for cut layer {cut}"
                )
            a = by_cut[cut]
            arrays[op.name] = a
            p = via_point(ops, i)
            shapes = pin_at(_pin_shapes(net, a.bottom), p)
            on_pin = bool(shapes)
            centres[i] = (
                nearest_centre(p, a.pad_half(a.bottom), shapes) if on_pin else p
            )
            if with_pin_columns and len(shapes) > 1:
                # a pin of one shape (a sink's input) has no other shape to pick up
                columns[i] = pin_columns_of(
                    a, centres[i], shapes, tech, min_cuts.get(a.bottom, [])
                )
                if not columns[i]:
                    raise SystemExit(
                        f"clock_via_array: {net.getName()}: no other shape of the pin "
                        f"at {p} fits a {a.cut} column"
                    )
        if with_pin_columns and not columns:
            raise SystemExit(
                f"clock_via_array: {net.getName()}: --pin-columns, but no via lands "
                "on a pin of more than one shape"
            )
        rw = Rewrite(
            arrays,
            centres,
            wide_half,
            rules,
            sweep_half,
            set(hull_layers),
            columns,
            min_cuts,
        )
        calls = rw.run(ops)
        for layer, hull in rw.hulls:
            sp = box_spacing(tech.findLayer(layer), hull)
            area = (hull[0] - sp, hull[1] - sp, hull[2] + sp, hull[3] + sp)
            hits = _foreign_shapes(block, net, layer, area, drawn)
            if hits:
                raise SystemExit(
                    f"clock_via_array: {net.getName()}: {layer} hull {hull} is closer "
                    f"than the spacing to {sorted(set(hits))}"
                )
        for layer, strap in rw.straps:
            sp = box_spacing(tech.findLayer(layer), strap)
            area = (strap[0] - sp, strap[1] - sp, strap[2] + sp, strap[3] + sp)
            hits = _foreign_shapes(block, net, layer, area, drawn)
            if hits:
                raise SystemExit(
                    f"clock_via_array: {net.getName()}: {layer} strap {strap} is "
                    f"closer than the spacing to {sorted(set(hits))}"
                )
            below = next(a.bottom for a in by_cut.values() if a.top == layer)
            covered = _covered_pins(block, net, below, area)
            if covered:
                raise SystemExit(
                    f"clock_via_array: {net.getName()}: {layer} strap {strap} covers "
                    f"the {below} pins {sorted(set(covered))}"
                )
        used = [*arrays.values()] + [c for cols in columns.values() for c, _ in cols]
        vias = {a.name: _block_via(block, tech, a) for a in used}
        _encode(net, tech, calls, vias)
        drawn += [
            (net.getName(), lay, box) for lay, box in rw.pads + rw.wires + rw.fills
        ]
        prop = odb.dbBoolProperty.find(net, FIXED_TAG)
        if prop is None:
            odb.dbBoolProperty.create(net, FIXED_TAG, True)
        else:
            prop.setValue(True)
        info(
            f"clock_via_array: {net.getName()}: "
            + ", ".join(f"{k} {v}" for k, v in sorted(rw.count.items()))
            + f"; arrays {sorted(vias)}; wire FIXED"
        )


if __name__ == "__main__":
    main()
