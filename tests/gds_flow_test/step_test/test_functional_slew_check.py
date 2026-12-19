"""Tests for the FABulousFunctionalMax{Slew,Cap,Fanout}Violations checkers."""

import pytest
from librelane.config.config import Config
from librelane.state.state import State
from librelane.steps.step import DeferredStepError, StepException

from fabulous.fabric_generator.gds_generator.steps.slew_check import (
    FABulousFunctionalMaxCapViolations,
    FABulousFunctionalMaxFanoutViolations,
    FABulousFunctionalMaxSlewViolations,
)

CHECKERS = [
    FABulousFunctionalMaxSlewViolations,
    FABulousFunctionalMaxCapViolations,
    FABulousFunctionalMaxFanoutViolations,
]


def _step(
    checker: type, config: Config, state: State
) -> FABulousFunctionalMaxSlewViolations:
    config = config.copy(**{checker.get_corner_variable().name: ["*"]})
    step = checker(config, state)
    step.config = config
    return step


@pytest.mark.parametrize("checker", CHECKERS)
def test_fails_without_metric(
    checker: type, mock_config: Config, mock_state: State
) -> None:
    """Without the STA hook metric the checker fails instead of passing silently."""
    with pytest.raises(StepException, match="STA_EXTRA_CORNER_TCL_FILE"):
        _step(checker, mock_config, mock_state).run(mock_state)


@pytest.mark.parametrize("checker", CHECKERS)
@pytest.mark.parametrize(("count", "fails"), [(0, False), (3, True)])
def test_counts_functional_violations(
    checker: type, mock_config: Config, mock_state: State, count: int, fails: bool
) -> None:
    """A corner with functional violations fails the check, zero passes."""
    mock_state.metrics[f"{checker.metric_name}__corner:nom_slow_1p08V_125C"] = count
    step = _step(checker, mock_config, mock_state)
    if fails:
        with pytest.raises(DeferredStepError, match="nom_slow_1p08V_125C"):
            step.run(mock_state)
    else:
        step.run(mock_state)
