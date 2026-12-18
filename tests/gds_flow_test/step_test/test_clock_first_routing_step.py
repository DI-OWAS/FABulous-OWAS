"""Tests for the FABulousClockFirstRouting step."""

import pytest
from librelane.config.config import Config
from librelane.state.state import State
from pytest_mock import MockerFixture

from fabulous.fabric_generator.gds_generator.steps.physical_opt import (
    FABulousClockFirstRouting,
)


@pytest.mark.parametrize(
    ("fixed", "repair", "ok"),
    [(True, False, False), (True, True, True), (False, False, True)],
)
def test_fixed_strip_needs_fixed_aware_routing(
    mock_config: Config,
    mock_state: State,
    mocker: MockerFixture,
    fixed: bool,
    repair: bool,
    ok: bool,
) -> None:
    """Without the detailed routing wrapper a FIXED strip would be rerouted."""
    mocker.patch(
        "librelane.steps.openroad.OpenROADStep.prepare_env",
        side_effect=lambda env, _state: env,
    )
    config = mock_config.copy(
        CLOCK_PORT="UserCLK",
        FABULOUS_CLOCK_FIRST_PORTS=None,
        FABULOUS_CLOCK_STRIP_FIXED=fixed,
        FABULOUS_DRT_REPAIR_ROUTING_LAYERS=repair,
    )
    step = FABulousClockFirstRouting(config, mock_state)
    step.config = config
    if ok:
        assert step.prepare_env({}, mock_state)["FABULOUS_CLOCK_PORTS"] == "UserCLK"
    else:
        with pytest.raises(ValueError, match="FABULOUS_DRT_REPAIR_ROUTING_LAYERS"):
            step.prepare_env({}, mock_state)
