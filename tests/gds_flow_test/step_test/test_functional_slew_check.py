"""Tests for the FABulousFunctionalMaxSlewViolations checker."""

import pytest
from librelane.config.config import Config
from librelane.state.state import State
from librelane.steps.step import DeferredStepError, StepException

from fabulous.fabric_generator.gds_generator.steps.slew_check import (
    FABulousFunctionalMaxSlewViolations,
)


def _step(config: Config, state: State) -> FABulousFunctionalMaxSlewViolations:
    config = config.copy(FUNCTIONAL_MAX_SLEW_VIOLATION_CORNERS=["*"])
    step = FABulousFunctionalMaxSlewViolations(config, state)
    step.config = config
    return step


def test_fails_without_metric(mock_config: Config, mock_state: State) -> None:
    """Without the STA hook metric the checker fails instead of passing silently."""
    with pytest.raises(StepException, match="STA_EXTRA_CORNER_TCL_FILE"):
        _step(mock_config, mock_state).run(mock_state)


@pytest.mark.parametrize(("count", "fails"), [(0, False), (3, True)])
def test_counts_functional_violations(
    mock_config: Config, mock_state: State, count: int, fails: bool
) -> None:
    """A corner with functional violations fails the check, zero passes."""
    metric = "design__functional_max_slew_violation__count__corner:nom_slow_1p08V_125C"
    mock_state.metrics[metric] = count
    step = _step(mock_config, mock_state)
    if fails:
        with pytest.raises(DeferredStepError, match="nom_slow_1p08V_125C"):
            step.run(mock_state)
    else:
        step.run(mock_state)
