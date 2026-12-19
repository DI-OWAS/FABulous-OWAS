"""Tests for the clock via array script (pure geometry and wire rewrite)."""

import pytest

from fabulous.fabric_generator.gds_generator.script.clock_via_array import (
    LayerRule,
    PathOp,
    PointOp,
    RectOp,
    Rewrite,
    ViaArray,
    ViaOp,
    centre_in_pin,
    column_enclosure,
    jog,
    nearest_centre,
    notch_fill,
    overlaps,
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
    """Router-style stack: M1 pin -> Via1 -> M2 -> M2 patch -> M2 run -> TopVia."""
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
        PathOp("Metal2"),
        PointOp(160, 3000, None),
        ViaOp("Via2_YX", "Metal2", "Metal3"),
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
    assert sum(c[0] == "newPath" for c in calls) == 5
    _assert_rects_on_one_point_paths(calls)
    # a via without an array passes through, every path is FIXED for the router
    assert ("addTechVia", "Via2_YX") in calls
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
