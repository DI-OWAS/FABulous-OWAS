"""Tests for the FABulousTargetedRepair step."""

from decimal import Decimal

import pytest
from librelane.config.config import Config
from librelane.state.state import State
from pytest_mock import MockerFixture

from fabulous.fabric_generator.gds_generator.steps.physical_opt import (
    FABulousTargetedRepair,
    FABulousTargetedRepairFanout,
    FABulousTargetedRepairPostGRT,
    FABulousTargetedRepairPrePlace,
)
from fabulous.fabric_generator.gds_generator.steps.tile_area_opt import (
    TileAreaOptimisation,
)

_SETTINGS = {
    "FABULOUS_TARGETED_REPAIR_MAX_FANOUT": 10,
    "FABULOUS_TARGETED_REPAIR_UPSIZE": {"inv_1": "inv_4", "mux2_1": "mux2_2"},
    "FABULOUS_TARGETED_REPAIR_BUFFER": "buf_4/A/X",
    "FABULOUS_TARGETED_REPAIR_SKIP_CELLS": ["latch", "buf_*"],
    "FABULOUS_TARGETED_REPAIR_SLEW_LIMIT": None,
    "FABULOUS_TARGETED_REPAIR_GRT_SLEW_LIMIT": None,
    "FABULOUS_TARGETED_REPAIR_BUFFER_NETS_RX": None,
    "FABULOUS_TARGETED_REPAIR_USE_REPAIR_DESIGN": False,
}
_BUFFER_NETS_RX = r"switch_matrix\.[NS][24]BEG"


def _step(config: Config, state: State) -> FABulousTargetedRepair:
    step = FABulousTargetedRepair(config, state)
    step.config = config
    return step


def test_prepare_env(
    mock_config: Config, mock_state: State, mocker: MockerFixture
) -> None:
    """Fanout limit, upsize pairs, buffer and skipped cells reach the script."""
    mocker.patch("librelane.steps.openroad.OpenROADStep.prepare_env", return_value={})
    step = _step(mock_config.copy(**_SETTINGS), mock_state)
    env = step.prepare_env({}, mock_state)
    assert env == {
        "FABULOUS_TARGETED_REPAIR_MAX_FANOUT": "10",
        "FABULOUS_TARGETED_REPAIR_UPSIZE": "inv_1 inv_4 mux2_1 mux2_2",
        "FABULOUS_TARGETED_REPAIR_BUFFER": "buf_4/A/X",
        "FABULOUS_TARGETED_REPAIR_SKIP_CELLS": "latch buf_*",
        "FABULOUS_TARGETED_REPAIR_USE_REPAIR_DESIGN": "0",
    }


def test_prepare_env_optional_settings(
    mock_config: Config, mock_state: State, mocker: MockerFixture
) -> None:
    """Slew limit and buffer-net regex reach the script only when set."""
    mocker.patch("librelane.steps.openroad.OpenROADStep.prepare_env", return_value={})
    settings = {
        **_SETTINGS,
        "FABULOUS_TARGETED_REPAIR_SLEW_LIMIT": Decimal("0.4"),
        "FABULOUS_TARGETED_REPAIR_BUFFER_NETS_RX": _BUFFER_NETS_RX,
    }
    step = _step(mock_config.copy(**settings), mock_state)
    env = step.prepare_env({}, mock_state)
    assert env["FABULOUS_TARGETED_REPAIR_SLEW_LIMIT"] == "0.4"
    assert env["FABULOUS_TARGETED_REPAIR_BUFFER_NETS_RX"] == _BUFFER_NETS_RX


@pytest.mark.parametrize(
    "missing",
    [
        "FABULOUS_TARGETED_REPAIR_MAX_FANOUT",
        "FABULOUS_TARGETED_REPAIR_UPSIZE",
        "FABULOUS_TARGETED_REPAIR_BUFFER",
    ],
)
def test_prepare_env_needs_settings(
    mock_config: Config, mock_state: State, mocker: MockerFixture, missing: str
) -> None:
    """The settings are optional in the flow but required when the step runs."""
    mocker.patch("librelane.steps.openroad.OpenROADStep.prepare_env", return_value={})
    step = _step(mock_config.copy(**{**_SETTINGS, missing: None}), mock_state)
    with pytest.raises(ValueError, match=missing):
        step.prepare_env({}, mock_state)


def test_tile_loop_declares_variables() -> None:
    """A tile can substitute the step into the loop and set its variables."""
    names = {v.name for v in TileAreaOptimisation.config_vars}
    assert {v.name for v in FABulousTargetedRepair.config_vars} <= names


def test_post_grt_selects_global_route_parasitics(
    mock_config: Config, mock_state: State, mocker: MockerFixture
) -> None:
    """The post-GRT variant passes the same settings plus the stage flag."""
    mocker.patch("librelane.steps.openroad.OpenROADStep.prepare_env", return_value={})
    step = FABulousTargetedRepairPostGRT(mock_config.copy(**_SETTINGS), mock_state)
    step.config = mock_config.copy(**_SETTINGS)
    env = step.prepare_env({}, mock_state)
    assert env["FABULOUS_TARGETED_REPAIR_AFTER_GRT"] == "1"
    assert env["FABULOUS_TARGETED_REPAIR_MAX_FANOUT"] == "10"


@pytest.mark.parametrize(
    ("grt_limit", "expected"), [(None, "0.35"), (Decimal("0.5"), "0.5")]
)
def test_post_grt_slew_limit(
    mock_config: Config,
    mock_state: State,
    mocker: MockerFixture,
    grt_limit: Decimal | None,
    expected: str,
) -> None:
    """The post-GRT limit replaces the placed limit only when it is set."""
    mocker.patch("librelane.steps.openroad.OpenROADStep.prepare_env", return_value={})
    settings = {
        **_SETTINGS,
        "FABULOUS_TARGETED_REPAIR_SLEW_LIMIT": Decimal("0.35"),
        "FABULOUS_TARGETED_REPAIR_GRT_SLEW_LIMIT": grt_limit,
    }
    step = FABulousTargetedRepairPostGRT(mock_config.copy(**settings), mock_state)
    step.config = mock_config.copy(**settings)
    env = step.prepare_env({}, mock_state)
    assert env["FABULOUS_TARGETED_REPAIR_SLEW_LIMIT"] == expected


def test_tile_loop_declares_post_grt_variables() -> None:
    """The post-GRT variant and its global-routing variables are declared."""
    names = {v.name for v in TileAreaOptimisation.config_vars}
    assert {v.name for v in FABulousTargetedRepairPostGRT.config_vars} <= names


def test_pre_place_selects_unplaced_mode(
    mock_config: Config, mock_state: State, mocker: MockerFixture
) -> None:
    """The pre-placement variant passes the same settings plus its stage flag."""
    mocker.patch("librelane.steps.openroad.OpenROADStep.prepare_env", return_value={})
    step = FABulousTargetedRepairPrePlace(mock_config.copy(**_SETTINGS), mock_state)
    step.config = mock_config.copy(**_SETTINGS)
    env = step.prepare_env({}, mock_state)
    assert env["FABULOUS_TARGETED_REPAIR_BEFORE_PLACEMENT"] == "1"
    assert "FABULOUS_TARGETED_REPAIR_AFTER_GRT" not in env


def test_tile_loop_declares_pre_place_step() -> None:
    """A tile can substitute the pre-placement variant into the loop."""
    assert FABulousTargetedRepairPrePlace in TileAreaOptimisation.OptionalSteps


def test_fanout_selects_fanout_only_mode(
    mock_config: Config, mock_state: State, mocker: MockerFixture
) -> None:
    """The fanout variant passes the same settings plus its mode flag."""
    mocker.patch("librelane.steps.openroad.OpenROADStep.prepare_env", return_value={})
    step = FABulousTargetedRepairFanout(mock_config.copy(**_SETTINGS), mock_state)
    step.config = mock_config.copy(**_SETTINGS)
    env = step.prepare_env({}, mock_state)
    assert env["FABULOUS_TARGETED_REPAIR_FANOUT_ONLY"] == "1"
    assert "FABULOUS_TARGETED_REPAIR_BEFORE_PLACEMENT" not in env


def test_tile_loop_declares_fanout_step() -> None:
    """A tile can substitute the fanout variant into the loop."""
    assert FABulousTargetedRepairFanout in TileAreaOptimisation.OptionalSteps
