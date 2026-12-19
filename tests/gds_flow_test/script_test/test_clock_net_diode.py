"""Tests for the clock net diode script: every clock port must exist and have a net."""

from types import SimpleNamespace

import pytest

from fabulous.fabric_generator.gds_generator.script.clock_net_diode import (
    _clock_port_nets,
)


def _block(ports: dict[str, object]) -> SimpleNamespace:
    """A block whose ports map a name to its net (None: port without a net)."""
    return SimpleNamespace(
        findBTerm=lambda name: (
            SimpleNamespace(getNet=lambda: ports[name]) if name in ports else None
        )
    )


def test_returns_the_net_of_every_clock_port() -> None:
    """Each listed clock port gives its own net, in the order listed."""
    block = _block({"Tile_X0Y0_UserCLK": "n0", "Tile_X0Y1_UserCLK": "n1"})
    nets = _clock_port_nets(block, ("Tile_X0Y0_UserCLK", "Tile_X0Y1_UserCLK"))
    assert nets == [("Tile_X0Y0_UserCLK", "n0"), ("Tile_X0Y1_UserCLK", "n1")]


def test_missing_clock_port_raises() -> None:
    """A supertile listing the plain `UserCLK` fails instead of adding no diode."""
    block = _block({"Tile_X0Y0_UserCLK": "n0"})
    with pytest.raises(SystemExit, match="clock port UserCLK not found"):
        _clock_port_nets(block, ("UserCLK",))


def test_clock_port_without_net_raises() -> None:
    """A clock port with no net cannot get a diode."""
    block = _block({"UserCLK": None})
    with pytest.raises(SystemExit, match="clock port UserCLK has no net"):
        _clock_port_nets(block, ("UserCLK",))
