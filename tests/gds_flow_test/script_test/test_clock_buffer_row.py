"""Tests for the clock buffer row script helpers (drop power span)."""

from types import SimpleNamespace

from fabulous.fabric_generator.gds_generator.script.clock_buffer_row import (
    _drop_power_cols,
)


def _box(x0: int, y0: int, x1: int, y1: int) -> SimpleNamespace:
    return SimpleNamespace(
        xMin=lambda: x0, yMin=lambda: y0, xMax=lambda: x1, yMax=lambda: y1
    )


def test_drop_crosses_the_wires_up_to_the_strip() -> None:
    """A buffer rows away from its strip: every wire between them counts."""
    power = [(0, 4, 50, 55), (10, 14, 150, 155), (20, 24, 2, 8)]
    assert _drop_power_cols(power, _box(0, 0, 100, 10), 100) == [(0, 4), (20, 24)]
    assert _drop_power_cols(power, _box(0, 0, 100, 10), 5) == [(20, 24)]
