"""Read-only step that dumps the placed configuration latches of a tile."""

from importlib import resources
from pathlib import Path

from librelane.steps.odb import OdbpyStep
from librelane.steps.step import Step


@Step.factory.register()
class FABulousConfigMemLatches(OdbpyStep):
    """Write the configuration latches and FrameData pins of the ODB to a JSON file.

    Input of the ConfigMem remap (`configmem_remap.parse_latch_dump`). The design is
    not changed.
    """

    id = "FABulous.ConfigMemLatches"
    name = "ConfigMem Latch Dump"

    outputs = []

    JSON_NAME = "configmem_latches.json"

    def get_script_path(self) -> str:
        """Get the path to the latch dump script."""
        return str(
            resources.files("fabulous.fabric_generator.gds_generator.script")
            / "configmem_latches.py"
        )

    def get_command(self) -> list[str]:
        """Pass the JSON output path to the script."""
        return super().get_command() + ["--json-out", str(self.json_path)]

    @property
    def json_path(self) -> Path:
        """The JSON file this step writes."""
        return Path(self.step_dir) / self.JSON_NAME
