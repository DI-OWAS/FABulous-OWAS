"""Tests for the FABulousClockPinLayer step."""

import pytest
from librelane.config.config import Config
from librelane.state.state import State
from pytest_mock import MockerFixture

from fabulous.fabric_generator.gds_generator.steps.physical_opt import (
    FABulousClockPinLayer,
)


@pytest.mark.parametrize(
    ("pins", "expected_pins", "skip_missing"),
    [
        (None, ["UserCLK", "UserCLKo"], True),
        (["Row0_UserCLK"], ["Row0_UserCLK"], False),
    ],
)
def test_only_default_pins_may_be_missing(
    mock_config: Config,
    mock_state: State,
    mocker: MockerFixture,
    pins: list[str] | None,
    expected_pins: list[str],
    skip_missing: bool,
) -> None:
    """A pin the user lists must exist; the default output pin may be absent."""
    mocker.patch(
        "librelane.steps.odb.OdbpyStep.get_command",
        return_value=["python", "script.py"],
    )
    config = mock_config.copy(
        CLOCK_PORT="UserCLK",
        FABULOUS_CLOCK_PINS=pins,
        FABULOUS_CLOCK_PIN_LAYER="TopMetal1",
        FABULOUS_CLOCK_PIN_CLEARANCE=0,
        FABULOUS_CLOCK_PIN_ROW_PITCH=None,
        FABULOUS_CLOCK_PIN_ALIGN=None,
        ROUTING_OBSTRUCTIONS=[],
    )
    step = FABulousClockPinLayer(config, mock_state)
    step.config = config
    command = step.get_command()
    assert ("--skip-missing" in command) is skip_missing
    listed = [command[i + 1] for i, arg in enumerate(command) if arg == "--pin"]
    assert listed == expected_pins


def test_unset_pin_layer_fails(mock_config: Config, mock_state: State) -> None:
    """The pin layer has no PDK default: a run without it stops."""
    config = mock_config.copy(
        CLOCK_PORT="UserCLK",
        FABULOUS_CLOCK_PINS=None,
        FABULOUS_CLOCK_PIN_LAYER=None,
        FABULOUS_CLOCK_PIN_CLEARANCE=0,
        FABULOUS_CLOCK_PIN_ROW_PITCH=None,
        FABULOUS_CLOCK_PIN_ALIGN=None,
        ROUTING_OBSTRUCTIONS=[],
    )
    step = FABulousClockPinLayer(config, mock_state)
    step.config = config
    with pytest.raises(ValueError, match="FABULOUS_CLOCK_PIN_LAYER is not set"):
        step.get_command()
