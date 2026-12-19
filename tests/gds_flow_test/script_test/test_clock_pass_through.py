"""Tests for the clock pass-through script's output port selection."""

from types import SimpleNamespace

import pytest

from fabulous.fabric_generator.gds_generator.script.clock_pass_through import (
    _matching_outputs,
)


def _block(ports: dict[str, str]) -> SimpleNamespace:
    bterms = [
        SimpleNamespace(getName=lambda n=name: n, getIoType=lambda d=io: d)
        for name, io in ports.items()
    ]
    return SimpleNamespace(getBTerms=lambda: bterms)


BLOCK = _block(
    {
        "Tile_X0Y1_UserCLKo": "OUTPUT",
        "Tile_X0Y0_UserCLKo": "OUTPUT",
        "Tile_X0Y0_UserCLK": "INPUT",
    }
)


def test_matching_outputs_sorted() -> None:
    """Only output ports match, sorted."""
    assert _matching_outputs(BLOCK, ("*UserCLK*",)) == [
        "Tile_X0Y0_UserCLKo",
        "Tile_X0Y1_UserCLKo",
    ]


@pytest.mark.parametrize(
    "globs",
    [("*NoSuchPort",), ("Tile_X0Y0_UserCLKo", "Tile_X0Y2_UserCLKo"), ("*UserCLK",)],
)
def test_matching_outputs_glob_without_port_fails(globs: tuple[str, ...]) -> None:
    """A glob that matches no output port fails, even next to one that matches."""
    with pytest.raises(SystemExit, match="no output port matches"):
        _matching_outputs(BLOCK, globs)
