"""Tests for the FABulousClockViaArray step."""

from decimal import Decimal

import pytest
from librelane.config.config import Config
from librelane.state.state import State
from pytest_mock import MockerFixture

from fabulous.fabric_generator.gds_generator.steps.physical_opt import (
    FABulousClockViaArray,
)


@pytest.mark.parametrize(
    ("widen", "sweep", "hull", "flags", "expected"),
    [
        ([], [], [], (False, False), []),
        (
            ["Metal2", "Metal4"],
            [],
            [],
            (False, False),
            ["--widen", "Metal2", "--widen", "Metal4"],
        ),
        (
            ["Metal4"],
            ["Metal2"],
            [],
            (False, False),
            ["--widen", "Metal4", "--sweep", "Metal2"],
        ),
        (
            ["Metal4"],
            ["Metal2"],
            ["Metal2"],
            (False, False),
            ["--widen", "Metal4", "--sweep", "Metal2", "--hull", "Metal2"],
        ),
        (
            ["Metal4"],
            [],
            [],
            (True, True),
            ["--widen", "Metal4", "--sweep-inner", "--pin-columns"],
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
    flags: tuple[bool, bool],
    expected: list[str],
) -> None:
    """Ports, cut count, the widen, sweep and hull layers and the flags reach it."""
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
        FABULOUS_CLOCK_VIA_ARRAY_SWEEP_INNER=flags[0],
        FABULOUS_CLOCK_VIA_ARRAY_PIN_COLUMNS=flags[1],
        FABULOUS_DRT_REPAIR_ROUTING_LAYERS=True,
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
        FABULOUS_CLOCK_VIA_ARRAY_SWEEP_INNER=False,
        FABULOUS_CLOCK_VIA_ARRAY_PIN_COLUMNS=False,
        FABULOUS_DRT_REPAIR_ROUTING_LAYERS=True,
    )
    step = FABulousClockViaArray(config, mock_state)
    step.config = config
    with pytest.raises(ValueError, match="FABULOUS_CLOCK_VIA_ARRAY_PORTS"):
        step.get_command()


@pytest.mark.parametrize(("repair", "ok"), [(False, False), (True, True)])
def test_get_command_needs_fixed_aware_routing(
    mock_config: Config,
    mock_state: State,
    mocker: MockerFixture,
    repair: bool,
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
        FABULOUS_CLOCK_VIA_ARRAY_SWEEP_INNER=False,
        FABULOUS_CLOCK_VIA_ARRAY_PIN_COLUMNS=False,
        FABULOUS_DRT_REPAIR_ROUTING_LAYERS=repair,
    )
    step = FABulousClockViaArray(config, mock_state)
    step.config = config
    if ok:
        assert "--port" in step.get_command()
    else:
        with pytest.raises(ValueError, match="FABULOUS_DRT_REPAIR_ROUTING_LAYERS"):
            step.get_command()


def test_get_command_passes_min_cut_rules(
    mock_config: Config, mock_state: State, mocker: MockerFixture
) -> None:
    """With pin columns the tech LEF's MINIMUMCUT rules reach the script."""
    mocker.patch(
        "librelane.steps.odb.OdbpyStep.get_command",
        return_value=["python", "script.py"],
    )
    mocker.patch(
        "fabulous.fabric_generator.gds_generator.steps.physical_opt.get_layer_min_cuts",
        return_value={"Metal2": [(2, Decimal("1.4"))]},
    )
    config = mock_config.copy(
        FABULOUS_CLOCK_VIA_ARRAY_PORTS=["A_UserCLKo"],
        FABULOUS_CLOCK_VIA_ARRAY_CUTS=4,
        FABULOUS_CLOCK_VIA_ARRAY_WIDEN=[],
        FABULOUS_CLOCK_VIA_ARRAY_SWEEP=[],
        FABULOUS_CLOCK_VIA_ARRAY_HULL=[],
        FABULOUS_CLOCK_VIA_ARRAY_SWEEP_INNER=False,
        FABULOUS_CLOCK_VIA_ARRAY_PIN_COLUMNS=True,
        FABULOUS_DRT_REPAIR_ROUTING_LAYERS=True,
    )
    step = FABulousClockViaArray(config, mock_state)
    step.config = config
    assert step.get_command()[-3:] == ["--pin-columns", "--min-cut", "Metal2:2:1.4"]
