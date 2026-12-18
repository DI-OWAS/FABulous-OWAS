"""Max-slew check of the functional nets of a FABulous tile."""

from importlib import resources

from librelane.state.state import State
from librelane.steps.checker import TimingViolations
from librelane.steps.step import MetricsUpdate, Step, StepException, ViewsUpdate

FUNCTIONAL_SLEW_SCRIPT = str(
    resources.files("fabulous.fabric_generator.gds_generator.script")
    / "functional_slew.tcl"
)


@Step.factory.register()
class FABulousFunctionalMaxSlewViolations(TimingViolations):
    """Fail on max-slew violations of the functional nets of a tile.

    LibreLane's `Checker.MaxSlewViolations` counts every pin, so in a FABulous tile it
    fails on the configuration nets (frame strobes, latch outputs), which are static in
    operation. This checker reads the count without them, which
    `script/functional_slew.tcl` writes per corner when `OpenROAD.STAPostPNR` runs it
    as `STA_EXTRA_CORNER_TCL_FILE`.
    """

    id = "FABulous.FunctionalMaxSlewViolations"
    name = "Functional Max Slew Violations Checker"
    long_name = "Maximum Slew Violations Checker (Functional Nets)"
    violation_type = "functional max slew"

    metric_name = "design__functional_max_slew_violation__count"
    corner_override = ["*"]

    def run(self, state_in: State, **kwargs: dict) -> tuple[ViewsUpdate, MetricsUpdate]:
        """Check the count, and fail if no STA step wrote it.

        Parameters
        ----------
        state_in : State
            State with the per-corner metrics of `OpenROAD.STAPostPNR`.
        **kwargs : dict
            Passed on to the LibreLane checker.

        Returns
        -------
        tuple[ViewsUpdate, MetricsUpdate]
            Empty updates, as for every LibreLane checker.

        Raises
        ------
        StepException
            If no corner metric exists, i.e. the STA hook did not run.
        """
        if not any(key.startswith(self.metric_name) for key in state_in.metrics):
            raise StepException(
                f"{self.id}: no {self.metric_name} metric; set "
                f"STA_EXTRA_CORNER_TCL_FILE to {FUNCTIONAL_SLEW_SCRIPT} and run "
                "OpenROAD.STAPostPNR before this step"
            )
        return super().run(state_in, **kwargs)
