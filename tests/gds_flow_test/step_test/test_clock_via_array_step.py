"""Tests for the FABulousClockViaArray step."""

import pytest
from librelane.config.config import Config
from librelane.state.state import State
from pytest_mock import MockerFixture

from fabulous.fabric_generator.gds_generator.steps.physical_opt import (
    FABulousClockViaArray,
)


@pytest.mark.parametrize(
    ("widen", "sweep", "hull", "expected"),
    [
        ([], [], [], []),
        (["Metal2", "Metal4"], [], [], ["--widen", "Metal2", "--widen", "Metal4"]),
        (["Metal4"], ["Metal2"], [], ["--widen", "Metal4", "--sweep", "Metal2"]),
        (
            ["Metal4"],
            ["Metal2"],
            ["Metal2"],
            ["--widen", "Metal4", "--sweep", "Metal2", "--hull", "Metal2"],
        ),
    ],
)
def test_get_command(
    mock_config: Config,
    mock_state: State,
    mocker: MockerFixture,
    widen: list[str],
    sweep: list[str],
    hull: list[str],
    expected: list[str],
) -> None:
    """Ports, cut count and the layers to widen, sweep or hull reach the script."""
    mocker.patch(
        "librelane.steps.odb.OdbpyStep.get_command",
        return_value=["python", "script.py"],
    )
    config = mock_config.copy(
        FABULOUS_CLOCK_VIA_ARRAY_PORTS=["A_UserCLKo", "B_UserCLKo"],
        FABULOUS_CLOCK_VIA_ARRAY_CUTS=3,
        FABULOUS_CLOCK_VIA_ARRAY_WIDEN=widen,
        FABULOUS_CLOCK_VIA_ARRAY_SWEEP=sweep,
        FABULOUS_CLOCK_VIA_ARRAY_HULL=hull,
        FABULOUS_DRT_REPAIR_ROUTING_LAYERS=True,
        FABULOUS_DRT_TOP_LAYER=None,
    )
    step = FABulousClockViaArray(config, mock_state)
    step.config = config
    command = step.get_command()
    assert command == [
        "python",
        "script.py",
        "--cuts",
        "3",
        "--port",
        "A_UserCLKo",
        "--port",
        "B_UserCLKo",
        *expected,
    ]


def test_get_command_needs_ports(
    mock_config: Config, mock_state: State, mocker: MockerFixture
) -> None:
    """The ports are optional in the flow but required when the step runs."""
    mocker.patch(
        "librelane.steps.odb.OdbpyStep.get_command",
        return_value=["python", "script.py"],
    )
    config = mock_config.copy(
        FABULOUS_CLOCK_VIA_ARRAY_PORTS=None,
        FABULOUS_CLOCK_VIA_ARRAY_CUTS=2,
        FABULOUS_CLOCK_VIA_ARRAY_WIDEN=[],
        FABULOUS_CLOCK_VIA_ARRAY_SWEEP=[],
        FABULOUS_CLOCK_VIA_ARRAY_HULL=[],
        FABULOUS_DRT_REPAIR_ROUTING_LAYERS=True,
        FABULOUS_DRT_TOP_LAYER=None,
    )
    step = FABulousClockViaArray(config, mock_state)
    step.config = config
    with pytest.raises(ValueError, match="FABULOUS_CLOCK_VIA_ARRAY_PORTS"):
        step.get_command()


@pytest.mark.parametrize(
    ("repair", "top", "ok"),
    [(False, None, False), (True, None, True), (False, "TopMetal1", True)],
)
def test_get_command_needs_fixed_aware_routing(
    mock_config: Config,
    mock_state: State,
    mocker: MockerFixture,
    repair: bool,
    top: str | None,
    ok: bool,
) -> None:
    """Without the detailed routing wrapper the arrays would be routed away."""
    mocker.patch(
        "librelane.steps.odb.OdbpyStep.get_command",
        return_value=["python", "script.py"],
    )
    config = mock_config.copy(
        FABULOUS_CLOCK_VIA_ARRAY_PORTS=["A_UserCLKo"],
        FABULOUS_CLOCK_VIA_ARRAY_CUTS=2,
        FABULOUS_CLOCK_VIA_ARRAY_WIDEN=[],
        FABULOUS_CLOCK_VIA_ARRAY_SWEEP=[],
        FABULOUS_CLOCK_VIA_ARRAY_HULL=[],
        FABULOUS_DRT_REPAIR_ROUTING_LAYERS=repair,
        FABULOUS_DRT_TOP_LAYER=top,
    )
    step = FABulousClockViaArray(config, mock_state)
    step.config = config
    if ok:
        assert "--port" in step.get_command()
    else:
        with pytest.raises(ValueError, match="FABULOUS_DRT_REPAIR_ROUTING_LAYERS"):
            step.get_command()
