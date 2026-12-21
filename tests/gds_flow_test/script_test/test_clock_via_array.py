"""Tests for the clock via array script (pure geometry and wire rewrite)."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from fabulous.fabric_generator.gds_generator.script import clock_via_array
from fabulous.fabric_generator.gds_generator.script.clock_via_array import (
    LayerRule,
    PathOp,
    PointOp,
    RectOp,
    Rewrite,
    ViaArray,
    ViaOp,
    box_gap,
    box_spacing,
    centre_in_pin,
    column_enclosure,
    cut_boxes,
    grid_centre,
    jog,
    max_cuts,
    min_cuts_for,
    nearest_centre,
    notch_fill,
    overlaps,
    parse_min_cut_rules,
    pin_at,
    pin_columns,
    sweep,
    touches,
    widen,
)

# a via1Array-like rule in DBU: 0.19 um cuts on a 0.48 um pitch
CUT = 190
PITCH = 480
# sg13cmos5l-like width and spacing rules
RULES = {
    "Metal1": LayerRule(160, 180),
    "Metal2": LayerRule(200, 210),
    "Metal4": LayerRule(200, 210),
    "TopMetal1": LayerRule(1640, 1640),
}


@pytest.fixture
def via1() -> ViaArray:
    """Two-cut column of a via generation rule from Metal1 to Metal2."""
    return ViaArray(
        rule_name="via1Array",
        bottom="Metal1",
        cut="Via1",
        top="Metal2",
        cut_w=CUT,
        cut_h=CUT,
        pitch=PITCH,
        enc_bottom=(10, 50),
        enc_top=(5, 50),
        cuts=2,
    )


@pytest.mark.parametrize(
    ("overhangs", "expected"),
    [((50, 10), (10, 50)), ((10, 50), (10, 50)), ((100, 100), (100, 100))],
)
def test_column_enclosure(
    overhangs: tuple[int, int], expected: tuple[int, int]
) -> None:
    """The larger overhang caps the column ends."""
    assert column_enclosure(overhangs) == expected


def test_pad_half(via1: ViaArray) -> None:
    """Pad = cut column plus the layer's enclosure."""
    span = PITCH + CUT
    assert via1.pad_half("Metal1") == (CUT // 2 + 10, span // 2 + 50)
    assert via1.pad_half("Metal2") == (CUT // 2 + 5, span // 2 + 50)
    assert via1.name == "fabulous_via1Array_2x1"


@pytest.mark.parametrize(
    ("p", "expected"),
    [
        ((280, 1000), (280, 1000)),  # inside: unchanged
        ((160, 1000), (255, 1000)),  # on a track at the pin edge: moved in x
        ((280, 100), (280, 385)),  # near the pin end: moved in y
    ],
)
def test_centre_in_pin(p: tuple[int, int], expected: tuple[int, int]) -> None:
    """The pad is moved the least distance that puts it inside the pin."""
    assert centre_in_pin(p, (105, 385), (150, 0, 410, 2550)) == expected


def test_nearest_centre_picks_a_finger() -> None:
    """A via on a bar too narrow for the pad moves to the nearest finger."""
    bar = (4250, 6160, 9610, 6320)
    fingers = [(7310, 5000, 7570, 7550), (8330, 5000, 8590, 7550)]
    assert nearest_centre((7200, 6300), (105, 385), [bar, *fingers]) == (7415, 6300)


def test_nearest_centre_no_fit() -> None:
    """No shape that fits the pad is an error."""
    with pytest.raises(SystemExit, match="fits in no pin shape"):
        nearest_centre((7200, 6300), (105, 385), [(4250, 6160, 9610, 6320)])


def test_centre_in_pin_too_small() -> None:
    """A pad larger than the pin is an error, not a partial fit."""
    with pytest.raises(SystemExit, match="does not fit"):
        centre_in_pin((280, 300), (105, 385), (150, 0, 410, 600))


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ((0, 0), (0, 5), [(0, 5)]),
        ((0, 0), (5, 0), [(5, 0)]),
        ((0, 0), (5, 7), [(5, 0), (5, 7)]),
    ],
)
def test_jog(a: tuple[int, int], b: tuple[int, int], expected: list) -> None:
    """Jogs are Manhattan, x first."""
    assert jog(a, b) == expected


def test_widen_relative_to_end() -> None:
    """The patch is given relative to the segment's end point."""
    assert widen((100, 0), (100, 200), 310) == (-310, -510, 310, 310)


@pytest.mark.parametrize(
    ("p0", "p1", "expected"),
    [
        # across the column: as wide as the column is long
        ((6720, 0), (7200, 0), (6620, -865, 7300, 865)),
        ((7200, 0), (6720, 0), (6620, -865, 7300, 865)),
        # along the column: pad width
        ((7200, 0), (7200, 840), (7100, -865, 7300, 1705)),
    ],
)
def test_sweep(
    p0: tuple[int, int], p1: tuple[int, int], expected: tuple[int, int, int, int]
) -> None:
    """The swept box is the pad moved along the segment, absolute."""
    assert sweep(p0, p1, (100, 865)) == expected


def _assert_rects_on_one_point_paths(calls: list[tuple]) -> None:
    """Every RECT starts its own path, right after that path's only point.

    The detailed router anchors a RECT at the first point of its path segment, DEF and
    the stream-outs at the point before the RECT: only here are the two the same.
    """
    for i, call in enumerate(calls):
        if call[0] == "addRect":
            assert [c[0] for c in calls[i - 2 : i]] == ["newPath", "addPoint"], i
            assert call[1:3] == (0, 0), call


def _stack_ops() -> list:
    """Router-style stack: M1 pin -> Via1 -> M2 -> M2 patch -> M2 run."""
    return [
        PathOp("Metal1"),
        PointOp(160, 1000, None),
        ViaOp("Via1_XY", "Metal1", "Metal2"),
        PathOp("Metal2"),
        PointOp(160, 1000, None),
        RectOp(),
        PathOp("Metal2"),
        PointOp(160, 1000, None),
        PointOp(160, 3000, None),
    ]


def test_rewrite_stack(via1: ViaArray) -> None:
    """Vias become arrays, the pin via moves into the pin, patches and wires follow."""
    ops = _stack_ops()
    rw = Rewrite({"Via1_XY": via1}, {2: (255, 1000)}, {"Metal2": 105}, RULES)
    calls = rw.run(ops)
    assert calls[:4] == [
        ("newPath", "Metal1", "FIXED"),
        ("addPoint", 255, 1000),  # path starts at the array, inside the pin
        ("addVia", "fabulous_via1Array_2x1"),
        ("addPoint", 160, 1000),  # back to the router's point on Metal2
    ]
    # the Metal2 run is patched to the pad width, the patch-only path is gone
    assert calls[-6:] == [
        ("newPath", "Metal2", "FIXED"),
        ("addPoint", 55, 895),  # the jog back from the array to the router's point
        ("addRect", 0, 0, 305, 210),
        ("newPath", "Metal2", "FIXED"),
        ("addPoint", 55, 895),  # the run up to Via2
        ("addRect", 0, 0, 210, 2210),
    ]
    assert sum(c[0] == "newPath" for c in calls) == 4
    _assert_rects_on_one_point_paths(calls)
    # every path is FIXED for the router
    assert {c[2] for c in calls if c[0] == "newPath"} == {"FIXED"}
    assert rw.count == {
        "vias": 1,
        "vias moved into the pin": 1,
        "patches dropped": 1,
        "segments widened": 2,
    }


def test_rewrite_rejects_foreign_patch(via1: ViaArray) -> None:
    """A patch away from the replaced vias cannot be copied, so it stops the run."""
    ops = [PathOp("Metal2"), PointOp(0, 0, None), RectOp()]
    with pytest.raises(SystemExit, match="not at a replaced via"):
        Rewrite({"Via1_XY": via1}, {}, {}, RULES).run(ops)


def test_rewrite_keeps_point_extensions() -> None:
    """Router extensions are kept as they are."""
    ops = [PathOp("TopMetal1"), PointOp(0, 0, None), PointOp(500, 0, 0)]
    calls = Rewrite({}, {}, {}, RULES).run(ops)
    assert calls[-1] == ("addPointExt", 500, 0, 0)


def test_rewrite_raises_pad_to_min_width() -> None:
    """A TopVia1-like column is narrower than TopMetal1's minimum width: patched."""
    top_via = ViaArray(
        rule_name="viaTop1Array",
        bottom="Metal4",
        cut="TopVia1",
        top="TopMetal1",
        cut_w=420,
        cut_h=420,
        pitch=840,
        enc_bottom=(100, 100),
        enc_top=(420, 420),
        cuts=2,
    )
    ops = [
        PathOp("Metal4"),
        PointOp(0, 0, None),
        ViaOp("TopVia1EWNS", "Metal4", "TopMetal1"),
    ]
    rw = Rewrite({"TopVia1EWNS": top_via}, {2: (0, 0)}, {}, RULES)
    calls = rw.run(ops)
    # Metal4 pad 620 wide is legal, TopMetal1 pad 1260 wide becomes 1640
    assert calls[-4:] == [
        ("addVia", "fabulous_viaTop1Array_2x1"),
        ("newPath", "TopMetal1", "FIXED"),
        ("addPoint", -820, -1050),
        ("addRect", 0, 0, 1640, 2100),
    ]
    _assert_rects_on_one_point_paths(calls)
    assert rw.count["pads raised to min width"] == 1


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        # side by side, 185 apart: the gap is filled over the facing length
        ((6715, 0, 6915, 770), (7100, 0, 7300, 770), (6915, 0, 7100, 770)),
        ((7100, 0, 7300, 770), (6715, 0, 6915, 770), (6915, 0, 7100, 770)),
        # stacked in y
        ((0, 0, 200, 770), (0, 900, 200, 1500), (0, 770, 200, 900)),
        # far enough apart, overlapping, or only diagonal
        ((0, 0, 200, 770), (410, 0, 610, 770), None),
        ((0, 0, 200, 770), (100, 0, 300, 770), None),
        ((0, 0, 200, 770), (300, 800, 500, 1500), None),
    ],
)
def test_notch_fill(
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
    expected: tuple[int, int, int, int] | None,
) -> None:
    """Only a gap below the spacing between facing pads is filled."""
    assert notch_fill(a, b, 210) == expected


def test_rewrite_fills_notch_between_pads(via1: ViaArray) -> None:
    """A via moved next to the via above it: the Metal2 gap between pads is filled."""
    via2 = ViaArray(
        rule_name="via2Array",
        bottom="Metal2",
        cut="Via2",
        top="Metal3",
        cut_w=CUT,
        cut_h=CUT,
        pitch=PITCH,
        enc_bottom=(5, 50),
        enc_top=(5, 50),
        cuts=2,
    )
    rules = RULES | {"Metal3": LayerRule(200, 210)}
    ops = [
        PathOp("Metal1"),
        PointOp(6720, 0, None),
        ViaOp("Via1_XY", "Metal1", "Metal2"),
        PathOp("Metal2"),
        PointOp(6720, 0, None),
        PointOp(7200, 0, None),
        ViaOp("Via2_YX", "Metal2", "Metal3"),
    ]
    rw = Rewrite(
        {"Via1_XY": via1, "Via2_YX": via2}, {2: (6815, 0), 6: (7200, 0)}, {}, rules
    )
    calls = rw.run(ops)
    assert calls[-3:] == [
        ("newPath", "Metal2", "FIXED"),
        ("addPoint", 6915, -385),
        ("addRect", 0, 0, 185, 770),
    ]
    assert rw.count["notches filled"] == 1


def test_rewrite_fills_notch_between_pad_and_wire(via1: ViaArray) -> None:
    """A moved via pad facing the wire up to the next via: that gap is filled too."""
    via2 = ViaArray(
        rule_name="via2Array",
        bottom="Metal2",
        cut="Via2",
        top="Metal3",
        cut_w=CUT,
        cut_h=CUT,
        pitch=PITCH,
        enc_bottom=(5, 50),
        enc_top=(5, 50),
        cuts=2,
    )
    rules = RULES | {"Metal3": LayerRule(200, 210)}
    ops = [
        PathOp("Metal1"),
        PointOp(6720, 0, None),
        ViaOp("Via1_XY", "Metal1", "Metal2"),
        PathOp("Metal2"),
        PointOp(6720, 0, None),
        PointOp(7200, 0, None),
        PointOp(7200, 840, None),
        ViaOp("Via2_YX", "Metal2", "Metal3"),
    ]
    centres = {2: (6815, 0), 7: (7200, 840)}
    rw = Rewrite({"Via1_XY": via1, "Via2_YX": via2}, centres, {}, rules)
    calls = rw.run(ops)
    # Via1 pad (x 6715-6915, y +-385) against the vertical wire (x 7100-7300, from -100)
    assert calls[-3:] == [
        ("newPath", "Metal2", "FIXED"),
        ("addPoint", 6915, -100),
        ("addRect", 0, 0, 185, 485),
    ]
    assert rw.count["notches filled"] == 1


def test_rewrite_sweeps_jog(via1: ViaArray) -> None:
    """A swept Metal2 jog between two columns is column-wide and leaves no notch."""
    via2 = ViaArray(
        rule_name="via2Array",
        bottom="Metal2",
        cut="Via2",
        top="Metal3",
        cut_w=CUT,
        cut_h=CUT,
        pitch=PITCH,
        enc_bottom=(5, 50),
        enc_top=(5, 50),
        cuts=2,
    )
    rules = RULES | {"Metal3": LayerRule(200, 210)}
    ops = [
        PathOp("Metal1"),
        PointOp(6720, 0, None),
        ViaOp("Via1_XY", "Metal1", "Metal2"),
        PathOp("Metal2"),
        PointOp(6720, 0, None),
        PointOp(7200, 0, None),
        ViaOp("Via2_YX", "Metal2", "Metal3"),
    ]
    rw = Rewrite(
        {"Via1_XY": via1, "Via2_YX": via2},
        {2: (6815, 0), 6: (7200, 0)},
        {},
        rules,
        {"Metal2": via1.pad_half("Metal2")},
    )
    calls = rw.run(ops)
    # the router's 480 jog: pad (100 x 385 half) swept from x 6720 to 7200, drawn on
    # its own path (inline after (7200, 0) the router read it at x 6140-6820)
    assert calls[-3:] == [
        ("newPath", "Metal2", "FIXED"),
        ("addPoint", 6620, -385),
        ("addRect", 0, 0, 680, 770),
    ]
    _assert_rects_on_one_point_paths(calls)
    assert rw.count["segments swept"] == 2
    assert "notches filled" not in rw.count


def _via2() -> ViaArray:
    """Two-cut column of a via generation rule from Metal2 to Metal3."""
    return ViaArray(
        rule_name="via2Array",
        bottom="Metal2",
        cut="Via2",
        top="Metal3",
        cut_w=CUT,
        cut_h=CUT,
        pitch=PITCH,
        enc_bottom=(5, 50),
        enc_top=(5, 50),
        cuts=2,
    )


def test_rewrite_hull_joins_offset_columns(via1: ViaArray) -> None:
    """A Via2 column above the Via1 column gets one Metal2 box over both pads."""
    rules = RULES | {"Metal3": LayerRule(200, 210)}
    ops = [
        PathOp("Metal1"),
        PointOp(6720, 0, None),
        ViaOp("Via1_XY", "Metal1", "Metal2"),
        PathOp("Metal2"),
        PointOp(6720, 0, None),
        PointOp(7200, 0, None),
        PointOp(7200, 840, None),
        ViaOp("Via2_YX", "Metal2", "Metal3"),
    ]
    rw = Rewrite(
        {"Via1_XY": via1, "Via2_YX": _via2()},
        {2: (6815, 0), 7: (7200, 840)},
        {},
        rules,
        {"Metal2": via1.pad_half("Metal2")},
        {"Metal2"},
    )
    calls = rw.run(ops)
    # jog swept from x 6620, Via2 pad up to y 840 + 385
    assert ("addPoint", 6620, -385) in calls
    assert ("addRect", 0, 0, 680, 1610) in calls
    assert rw.count["hulls drawn"] == 1
    # the hull is handed to the foreign-shape check in absolute coordinates
    assert rw.hulls == [("Metal2", (6620, -385, 7300, 1225))]


def test_rewrite_hull_skips_stacked_columns(via1: ViaArray) -> None:
    """Stacked columns: the pad already is the bounding box, nothing is added."""
    rules = RULES | {"Metal3": LayerRule(200, 210)}
    ops = [
        PathOp("Metal1"),
        PointOp(7200, 0, None),
        ViaOp("Via1_XY", "Metal1", "Metal2"),
        ViaOp("Via2_YX", "Metal2", "Metal3"),
    ]
    rw = Rewrite(
        {"Via1_XY": via1, "Via2_YX": _via2()},
        {2: (7200, 0), 3: (7200, 0)},
        {},
        rules,
        None,
        {"Metal2"},
    )
    rw.run(ops)
    assert "hulls drawn" not in rw.count


def test_rewrite_hull_rejects_separate_groups(via1: ViaArray) -> None:
    """Metal2 shapes that do not touch would give a box over foreign space: stop."""
    rules = RULES | {"Metal3": LayerRule(200, 210)}
    ops = [
        PathOp("Metal1"),
        PointOp(0, 0, None),
        ViaOp("Via1_XY", "Metal1", "Metal2"),
        PathOp("Metal1"),
        PointOp(50000, 0, None),
        ViaOp("Via1_XY", "Metal1", "Metal2"),
    ]
    rw = Rewrite(
        {"Via1_XY": via1}, {2: (0, 0), 5: (50000, 0)}, {}, rules, None, {"Metal2"}
    )
    with pytest.raises(SystemExit, match="not one group"):
        rw.run(ops)


@pytest.mark.parametrize(
    ("b", "touch", "overlap"),
    [
        ((50, 50, 150, 150), True, True),  # shared area
        ((100, 0, 200, 100), True, False),  # common edge only
        ((100, 100, 200, 200), True, False),  # common corner only
        ((101, 0, 200, 100), False, False),  # apart
    ],
)
def test_touches_and_overlaps(
    b: tuple[int, int, int, int], touch: bool, overlap: bool
) -> None:
    """Touching joins hull shapes; only shared area is a foreign-shape conflict."""
    a = (0, 0, 100, 100)
    assert touches(a, b) is touch
    assert overlaps(a, b) is overlap


class _Decoder:
    """Replays (opcode, value) pairs like `odb.dbWireDecoder` over a scripted wire."""

    PATH, JUNCTION, SHORT, VWIRE, POINT, POINT_EXT = range(6)
    VIA, TECH_VIA, RECT, ITERM, BTERM, RULE, END_DECODE = range(6, 13)

    def begin(self, wire: list) -> None:
        self.ops = iter(wire)

    def next(self) -> int:
        self.op, self.value = next(self.ops, (self.END_DECODE, None))
        return self.op

    def getLayer(self) -> SimpleNamespace:  # noqa: N802  # OpenDB API name
        return SimpleNamespace(getName=lambda: self.value)

    def getPoint(self) -> tuple[int, int]:  # noqa: N802  # OpenDB API name
        return self.value

    def getRule(self) -> SimpleNamespace:  # noqa: N802  # OpenDB API name
        rule = self.value
        return SimpleNamespace(getNonDefaultRule=lambda: rule)


def _layer(name: str) -> SimpleNamespace:
    return SimpleNamespace(getName=lambda: name, getWidth=lambda: 200)


def _ndr(widths: dict[str, int]) -> SimpleNamespace:
    def layer_rule(tl: SimpleNamespace) -> SimpleNamespace | None:
        width = widths.get(tl.getName())
        return None if width is None else SimpleNamespace(getWidth=lambda: width)

    return SimpleNamespace(getLayerRule=layer_rule)


@pytest.fixture
def decoder(monkeypatch: pytest.MonkeyPatch) -> type[_Decoder]:
    monkeypatch.setattr(clock_via_array, "odb", SimpleNamespace(dbWireDecoder=_Decoder))
    return _Decoder


# an area 300 above a Metal2 wire along y = 0: clear of a 200 wide wire, hit by 800
AREA = (400, 300, 600, 500)


def _meets(wire: list) -> bool:
    meets = clock_via_array._wire_meets  # noqa: SLF001
    return meets(wire, _layer("Metal2"), AREA, 100, 0)


def test_wire_meets_default_width(decoder: type[_Decoder]) -> None:
    """A minimum-width segment ends 100 from its centre line."""
    wire = [
        (decoder.PATH, "Metal2"),
        (decoder.POINT, (0, 0)),
        (decoder.POINT, (1000, 0)),
    ]
    assert not _meets(wire)


def test_wire_meets_non_default_rule(decoder: type[_Decoder]) -> None:
    """A segment under a non-default rule is as wide as the rule on its layer."""
    wire = [
        (decoder.PATH, "Metal2"),
        (decoder.RULE, _ndr({"Metal2": 800})),
        (decoder.POINT, (0, 0)),
        (decoder.POINT, (1000, 0)),
    ]
    assert _meets(wire)


def test_wire_meets_rule_ends_with_its_path(decoder: type[_Decoder]) -> None:
    """The next path without a rule is drawn at the default width again."""
    wire = [
        (decoder.PATH, "Metal2"),
        (decoder.RULE, _ndr({"Metal2": 800})),
        (decoder.POINT, (0, -5000)),
        (decoder.POINT, (1000, -5000)),
        (decoder.PATH, "Metal2"),
        (decoder.POINT, (0, 0)),
        (decoder.POINT, (1000, 0)),
    ]
    assert not _meets(wire)


def test_wire_meets_junction_takes_its_layer(decoder: type[_Decoder]) -> None:
    """A JUNCTION branch on the layer counts, even after a path on another layer."""
    wire = [
        (decoder.PATH, "Metal3"),
        (decoder.POINT, (0, 400)),
        (decoder.POINT, (0, 2000)),
        (decoder.JUNCTION, "Metal2"),
        (decoder.POINT, (0, 400)),
        (decoder.POINT, (1000, 400)),
    ]
    assert _meets(wire)


@pytest.mark.parametrize("start", ["JUNCTION", "SHORT", "VWIRE"])
def test_wire_meets_no_segment_across_sub_paths(
    decoder: type[_Decoder], start: str
) -> None:
    """A new sub-path never joins its first point to the last one of the previous."""
    wire = [
        (decoder.PATH, "Metal2"),
        (decoder.POINT, (0, -1000)),
        (decoder.POINT, (300, -1000)),
        (getattr(decoder, start), "Metal2"),
        (decoder.POINT, (2000, 2000)),
        (decoder.POINT, (3000, 2000)),
    ]
    assert not _meets(wire)


def _empty_block(nets: list | None = None) -> SimpleNamespace:
    tl = SimpleNamespace(getWidth=lambda: 200, getArea=lambda: 0.1)
    return SimpleNamespace(
        getTech=lambda: SimpleNamespace(findLayer=lambda _name: tl),
        getDbUnitsPerMicron=lambda: 1000,
        getInsts=list,
        getObstructions=list,
        getBTerms=list,
        getNets=lambda: nets or [],
    )


def _box(layer: str | None, box: tuple[int, int, int, int]) -> SimpleNamespace:
    return SimpleNamespace(
        getTechLayer=lambda: None if layer is None else _layer(layer),
        xMin=lambda: box[0],
        yMin=lambda: box[1],
        xMax=lambda: box[2],
        yMax=lambda: box[3],
    )


def _special_via(at: tuple[int, int], boxes: list) -> SimpleNamespace:
    """A via SBox: no layer of its own (as in OpenDB), its via's boxes have one."""
    via = SimpleNamespace(getBoxes=lambda: boxes)
    sbox = _box(None, (at[0] - 500, at[1] - 500, at[0] + 500, at[1] + 500))
    sbox.isVia = lambda: True
    sbox.getViaXY = lambda: list(at)
    sbox.getTechVia = lambda: via
    sbox.getBlockVia = lambda: None
    return sbox


def _power_net(sboxes: list) -> SimpleNamespace:
    swire = SimpleNamespace(getWires=lambda: sboxes)
    return SimpleNamespace(
        getName=lambda: "VPWR", getSWires=lambda: [swire], getWire=lambda: None
    )


@pytest.mark.parametrize(
    ("boxes", "hit"),
    [
        ([_box("Metal1", (-100, -100, 100, 100))], False),  # pad below the layer
        (
            [
                _box("Metal1", (-100, -100, 100, 100)),
                _box("Metal2", (-150, -120, 150, 120)),
            ],
            True,
        ),
    ],
)
def test_foreign_shapes_sees_special_vias(boxes: list, hit: bool) -> None:
    """A power via counts by its pads on the layer, placed at the via's point."""
    net = SimpleNamespace(getName=lambda: "clk_a")
    # the Metal2 pad at (500, 250) reaches y 130..370, into AREA from y 300
    block = _empty_block([_power_net([_special_via((500, 250), boxes)])])
    foreign_shapes = clock_via_array._foreign_shapes  # noqa: SLF001
    hits = foreign_shapes(block, net, "Metal2", AREA, [])
    assert hits == (["special wire of VPWR"] if hit else [])


def test_foreign_shapes_sees_shapes_drawn_on_other_nets() -> None:
    """Pads and hulls written earlier in the run count; the net's own do not."""
    net = SimpleNamespace(getName=lambda: "clk_a")
    drawn = [
        ("clk_b", "Metal2", (500, 400, 900, 800)),
        ("clk_b", "Metal3", (0, 0, 1000, 1000)),
        ("clk_a", "Metal2", (0, 0, 1000, 1000)),
    ]
    foreign_shapes = clock_via_array._foreign_shapes  # noqa: SLF001
    hits = foreign_shapes(_empty_block(), net, "Metal2", AREA, drawn)
    assert hits == ["Metal2 shape drawn on clk_b"]


def _spacing_layer(table: bool = True, two_widths: bool = False) -> SimpleNamespace:
    """sg13cmos5l Metal2: 0.21 um, 0.24 um from width 0.39 um and run 1 um (DBU)."""

    def v55(width: int, prl: int) -> int:
        return 240 if width > 390 and prl > 1000 else 210

    return SimpleNamespace(
        getName=lambda: "Metal2",
        getSpacing=lambda: 210,
        hasTwoWidthsSpacingRules=lambda: two_widths,
        hasV55SpacingRules=lambda: table,
        findV55Spacing=v55,
    )


@pytest.mark.parametrize(
    ("box", "spacing"),
    [
        ((0, 0, 7340, 2390), 240),  # buf_16 strap: wide and long
        ((0, 0, 2390, 7340), 240),  # same strap, upright
        ((0, 0, 800, 600), 210),  # wide but shorter than a 1 um run
        ((0, 0, 5000, 500), 240),  # width is the short side, run the long one
        ((0, 0, 7340, 200), 210),  # long but minimum width
    ],
)
def test_box_spacing_reads_the_spacing_table(
    box: tuple[int, int, int, int], spacing: int
) -> None:
    """A box needs the table's spacing for its width at its full length."""
    assert box_spacing(_spacing_layer(), box) == spacing


def test_box_spacing_without_table() -> None:
    """A layer without a spacing table falls back to its minimum spacing."""
    assert box_spacing(_spacing_layer(table=False), (0, 0, 7340, 2390)) == 210


def test_box_spacing_rejects_two_widths_table() -> None:
    """A TWOWIDTHS table is not read, so the check refuses to guess."""
    with pytest.raises(SystemExit, match="TWOWIDTHS"):
        box_spacing(_spacing_layer(two_widths=True), (0, 0, 7340, 2390))


# sg13cmos5l_buf_16 output pin X in DBU (LEF, cell frame): 6 full-height fingers,
# 2 short finger pairs, the bars joining them
BUF16_X = [
    (7910, 2200, 8170, 3160),
    (5870, 1050, 8170, 1220),
    (7910, 610, 8170, 1220),
    (2810, 2200, 8170, 2360),
    (6890, 2200, 7150, 3160),
    (6890, 610, 7150, 1220),
    (5870, 610, 6130, 3160),
    (4850, 610, 5110, 3160),
    (3830, 610, 4090, 3160),
    (2810, 610, 3070, 3160),
    (1790, 1520, 3070, 1850),
    (1790, 610, 2050, 3160),
    (770, 2200, 2050, 2360),
    (770, 610, 1030, 3160),
]
# Via1 cut spacing and manufacturing grid of sg13cmos5l (DBU)
CUT_SPACE = 220
GRID = 5


@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        ((770, 610, 1030, 3160), 5),  # full finger, 2.55 um
        ((6890, 2200, 7150, 3160), 2),  # short upper finger
        ((6890, 610, 7150, 1220), 1),  # short lower finger
        ((1790, 1520, 3070, 1850), 1),  # 0.33 um bar
        ((2810, 2200, 8170, 2360), 0),  # 0.16 um bar
        ((0, 0, 150, 3000), 0),  # narrower than a cut with its enclosure
    ],
)
def test_max_cuts(via1: ViaArray, shape: tuple, expected: int) -> None:
    """Cuts that fit a shape with the bottom enclosure, along the column."""
    assert max_cuts(via1, shape) == expected


def test_cut_boxes_centred(via1: ViaArray) -> None:
    """An even column straddles its centre on the cut pitch."""
    assert cut_boxes(via1, (1000, 1000)) == [
        (905, 665, 1095, 855),
        (905, 1145, 1095, 1335),
    ]


def test_pin_columns_on_buf16_fingers(via1: ViaArray) -> None:
    """Every finger but the one with the router's column gets one, as tall as fits."""
    main = (3960, 1680)
    cols = pin_columns(via1, main, BUF16_X, CUT_SPACE, GRID)
    centres = {c for _, c in cols}
    full = {(x, 1885) for x in (900, 1920, 2940, 4980, 6000)}
    assert full <= centres
    assert (3960, 1885) not in centres
    assert all(col.cuts == 5 for col, c in cols if c in full)
    # short fingers and the 0.33 um bar get what fits, thin bars nothing
    assert {(c, col.cuts) for col, c in cols if c not in full} == {
        ((7020, 2680), 2),
        ((8040, 2680), 2),
        ((7020, 915), 1),
        ((8040, 915), 1),
        ((2430, 1685), 1),
    }
    cuts = cut_boxes(via1, main) + [b for col, c in cols for b in cut_boxes(col, c)]
    for i, a in enumerate(cuts):
        assert all(box_gap(a, b) >= CUT_SPACE for b in cuts[i + 1 :])


def test_rewrite_pin_columns_strap_top_down(via1: ViaArray) -> None:
    """A wire that comes down onto the pin gets the same strap on the upper layer."""
    ops = [
        PathOp("Metal2"),
        PointOp(3960, 3000, None),
        PointOp(3960, 1680, None),
        ViaOp("Via1_XY", "Metal1", "Metal2"),
    ]
    extra = [
        (replace(via1, cuts=5), (900, 1885)),
        (replace(via1, cuts=5), (6000, 1885)),
    ]
    rw = Rewrite({"Via1_XY": via1}, {3: (3960, 1680)}, {}, RULES, columns={3: extra})
    rw.run(ops)
    assert rw.straps == [("Metal2", (800, 780, 6100, 2990))]


def test_rewrite_pin_columns_strap(via1: ViaArray) -> None:
    """Extra columns are paths of their own; a strap joins all upper pads."""
    ops = [
        PathOp("Metal1"),
        PointOp(3960, 1680, None),
        ViaOp("Via1_XY", "Metal1", "Metal2"),
        PathOp("Metal2"),
        PointOp(3960, 1680, None),
        PointOp(3960, 3000, None),
    ]
    extra = [
        (replace(via1, cuts=5), (900, 1885)),
        (replace(via1, cuts=5), (6000, 1885)),
    ]
    rw = Rewrite({"Via1_XY": via1}, {2: (3960, 1680)}, {}, RULES, columns={2: extra})
    calls = rw.run(ops)
    assert ("addVia", "fabulous_via1Array_5x1") in calls
    i = calls.index(("addPoint", 900, 1885))
    assert calls[i - 1 : i + 2] == [
        ("newPath", "Metal1", "FIXED"),
        ("addPoint", 900, 1885),
        ("addVia", "fabulous_via1Array_5x1"),
    ]
    # Metal2 pads: column x half 100, 5 cuts y half 1105 (main 2 cuts: 385)
    assert rw.straps == [("Metal2", (800, 780, 6100, 2990))]
    assert rw.count["pin columns"] == 2
    assert rw.count["pin column cuts"] == 10
    _assert_rects_on_one_point_paths(calls)


DRIVER = [(0, 0, 260, 3000), (1000, 0, 1260, 3000)]
SINK = [(5000, 0, 5260, 600)]


@pytest.mark.parametrize(
    ("p", "expected"),
    [((100, 1500), DRIVER), ((5100, 300), SINK), ((3000, 1500), [])],
)
def test_pin_at_takes_only_the_landed_pin(p: tuple[int, int], expected: list) -> None:
    """Columns go on the pin under the via, never on other pins of the net."""
    assert pin_at([DRIVER, SINK], p) == expected


def test_pin_at_rejects_two_pins() -> None:
    """A via over shapes of two pins has no pin of its own."""
    with pytest.raises(SystemExit, match="lands on 2 pins"):
        pin_at([DRIVER, [(0, 0, 500, 500)]], (100, 100))


def test_covered_pins_rejects_rotated_cells() -> None:
    """A rotated cell under a strap stops the script instead of a KeyError."""
    inst = SimpleNamespace(
        getName=lambda: "u1",
        getOrient=lambda: "R90",
        getBBox=lambda: _box("Metal1", (0, 0, 1000, 1000)),
    )
    block = SimpleNamespace(getInsts=lambda: [inst])
    net = SimpleNamespace(getName=lambda: "clk")
    covered_pins = clock_via_array._covered_pins  # noqa: SLF001
    with pytest.raises(SystemExit, match="u1 is rotated"):
        covered_pins(block, net, "Metal1", (0, 0, 500, 500))


@pytest.mark.parametrize(
    ("shape", "half", "expected"),
    [
        ((770, 610, 1030, 3160), (105, 1105), (900, 1880)),  # buf_16 finger
        ((1000, 1000, 1190, 2600), (95, 145), None),  # centre x 1095 off grid
        ((1000, 1000, 1200, 2600), (95, 145), (1100, 1800)),  # snap down fits
        ((1000, 1000, 1195, 1295), (95, 145), (1100, 1150)),  # y snaps up
    ],
)
def test_grid_centre_keeps_the_pad_inside(
    shape: tuple[int, int, int, int],
    half: tuple[int, int],
    expected: tuple[int, int] | None,
) -> None:
    """A column centre on the grid never pushes its bottom pad out of the pin."""
    c = grid_centre(shape, half, 10)
    assert c == expected
    if c is not None:
        pad = (c[0] - half[0], c[1] - half[1], c[0] + half[0], c[1] + half[1])
        assert shape[0] <= pad[0]
        assert pad[2] <= shape[2]
        assert shape[1] <= pad[1]
        assert pad[3] <= shape[3]


def test_pin_columns_skip_a_shape_the_grid_pushes_the_pad_out_of() -> None:
    """With a pad half off the grid, a shape only as wide as the pad gets no column."""
    via = ViaArray(
        rule_name="via1Array",
        bottom="Metal1",
        cut="Via1",
        top="Metal2",
        cut_w=190,
        cut_h=190,
        pitch=480,
        enc_bottom=(0, 50),
        enc_top=(5, 50),
        cuts=2,
    )
    shape = (1000, 1000, 1190, 2600)
    assert pin_columns(via, (5000, 5000), [shape], 220, 10) == []


def test_parse_min_cut_rules() -> None:
    """LAYER:CUTS:WIDTH_UM per rule, widths in DBU."""
    assert parse_min_cut_rules(
        ("Metal2:2:1.4", "Metal2:4:5", "Metal1:2:1.4"), 1000
    ) == {
        "Metal2": [(2, 1400), (4, 5000)],
        "Metal1": [(2, 1400)],
    }


@pytest.mark.parametrize("spec", ["Metal2:2", "Metal2:two:1.4", ":2:1.4", "M2:0:1.4"])
def test_parse_min_cut_rules_rejects(spec: str) -> None:
    """A malformed rule stops the script instead of being ignored."""
    with pytest.raises(SystemExit, match="LAYER:CUTS:WIDTH_UM"):
        parse_min_cut_rules((spec,), 1000)


@pytest.mark.parametrize(
    ("box", "expected"),
    [
        ((0, 0, 7340, 2295), 2),  # buf_16 strap: 2.295 um wide
        ((0, 0, 7340, 1400), 2),  # exactly the rule width
        ((0, 0, 7340, 1395), 1),  # narrower
        ((0, 0, 6000, 6000), 4),  # the wider rule wins
    ],
)
def test_min_cuts_for(box: tuple[int, int, int, int], expected: int) -> None:
    """The most cuts any rule asks for at the box's width, 1 without a rule."""
    assert min_cuts_for([(2, 1400), (4, 5000)], box) == expected
    assert min_cuts_for([], box) == 1


def _strap_columns(via1: ViaArray) -> tuple[list, list]:
    ops = [
        PathOp("Metal1"),
        PointOp(3960, 1680, None),
        ViaOp("Via1_XY", "Metal1", "Metal2"),
        PathOp("Metal2"),
        PointOp(3960, 1680, None),
        PointOp(3960, 3000, None),
    ]
    extra = [
        (replace(via1, cuts=5), (900, 1885)),
        (replace(via1, cuts=5), (6000, 1885)),
        (replace(via1, cuts=1), (7020, 915)),
    ]
    return ops, extra


def test_rewrite_drops_columns_below_the_minimum_cut(via1: ViaArray) -> None:
    """Under a strap wider than the rule, a 1-cut column is left out."""
    ops, extra = _strap_columns(via1)
    rw = Rewrite(
        {"Via1_XY": via1},
        {2: (3960, 1680)},
        {},
        RULES,
        columns={2: extra},
        min_cuts={"Metal2": [(2, 1400)]},
    )
    rw.run(ops)
    assert rw.count["pin columns"] == 2
    assert rw.count["pin columns below the minimum cut"] == 1
    assert rw.straps == [("Metal2", (800, 780, 6100, 2990))]


def test_rewrite_keeps_columns_without_a_rule(via1: ViaArray) -> None:
    """Without MINIMUMCUT rules every column stays."""
    ops, extra = _strap_columns(via1)
    rw = Rewrite({"Via1_XY": via1}, {2: (3960, 1680)}, {}, RULES, columns={2: extra})
    rw.run(ops)
    assert rw.count["pin columns"] == 3


def test_rewrite_rejects_a_main_array_below_the_minimum_cut(via1: ViaArray) -> None:
    """The router's own array onto the strap must meet the rule too."""
    ops, extra = _strap_columns(via1)
    rw = Rewrite(
        {"Via1_XY": via1},
        {2: (3960, 1680)},
        {},
        RULES,
        columns={2: extra},
        min_cuts={"Metal2": [(3, 1400)]},
    )
    with pytest.raises(SystemExit, match="needs 3"):
        rw.run(ops)


def test_pin_columns_meet_the_bottom_rule(via1: ViaArray) -> None:
    """A pin shape wider than the bottom rule gets no column with too few cuts."""
    main = (3960, 1680)
    cols = pin_columns(via1, main, BUF16_X, CUT_SPACE, GRID, [(2, 200)])
    assert cols
    assert all(col.cuts >= 2 for col, _ in cols)
    assert (7020, 915) not in {c for _, c in cols}
