"""RC extraction that refuses an OpenRCX rules file made for another metal stack.

OpenRCX maps the rules file's layers to the routing layers by index and does not
compare their number. A PDK that ships the rules of a sibling process with more
metal layers (e.g. IHP sg13cmos5l, whose default is the 7-layer sg13g2 file) is
therefore extracted with the wrong tables for its top layers and no warning.
"""

from pathlib import Path
from typing import Any

from librelane.state.state import State
from librelane.steps import openroad as OpenROAD
from librelane.steps.step import MetricsUpdate, Step, StepError, ViewsUpdate


def rules_layer_count(rules: Path) -> int:
    """Return the `LayerCount` of an OpenRCX rules file.

    Parameters
    ----------
    rules : Path
        OpenRCX extraction rules file.

    Returns
    -------
    int
        Number of metal layers the rules were generated for.

    Raises
    ------
    StepError
        If the file does not exist or has no `LayerCount` line.
    """
    if not rules.is_file():
        raise StepError(f"RCX rules file {rules} does not exist.")
    for line in rules.read_text().splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == "LayerCount":
            return int(fields[1])
    raise StepError(f"RCX rules file {rules} has no 'LayerCount' line.")


def lef_routing_layer_count(tech_lef: Path) -> int:
    """Return the number of `TYPE ROUTING` layers in a tech LEF.

    Parameters
    ----------
    tech_lef : Path
        Technology LEF file.

    Returns
    -------
    int
        Number of routing layers.
    """
    count = 0
    for line in tech_lef.read_text().splitlines():
        if line.split() == ["TYPE", "ROUTING", ";"]:
            count += 1
    return count


@Step.factory.register()
class FABulousRCX(OpenROAD.RCX):
    """`OpenROAD.RCX` that first checks each corner's rules against the tech LEF."""

    id = "FABulous.RCX"
    name = "Parasitics (RC) Extraction (rules checked)"

    def run(
        self,
        state_in: State,
        **kwargs: Any,  # noqa: ANN401
    ) -> tuple[ViewsUpdate, MetricsUpdate]:
        """Check the rules of every corner, then run `OpenROAD.RCX`.

        Parameters
        ----------
        state_in : State
            The input state.
        **kwargs : Any
            Passed on to `OpenROAD.RCX.run`.

        Returns
        -------
        tuple[ViewsUpdate, MetricsUpdate]
            The result of `OpenROAD.RCX.run`.

        Raises
        ------
        StepError
            If a rules file is missing or its layer count differs from the
            routing layer count of the tech LEF used for its corner.
        """
        for corner, rules in self.config["RCX_RULESETS"].items():
            tech_lefs = self.toolbox.filter_views(
                self.config, self.config["TECH_LEFS"], corner
            )
            # OpenROAD.RCX skips (with a warning) a corner without a tech LEF.
            if not tech_lefs:
                continue
            rules_layers = rules_layer_count(Path(rules))
            lef_layers = lef_routing_layer_count(Path(tech_lefs[0]))
            if rules_layers != lef_layers:
                raise StepError(
                    f"RCX rules {rules} (corner {corner}) are for {rules_layers} "
                    f"metal layers, but the tech LEF {tech_lefs[0]} has "
                    f"{lef_layers} routing layers. Set RCX_RULESETS to the rules "
                    "of this metal stack."
                )
        return super().run(state_in, **kwargs)
