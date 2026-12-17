"""Yosys tool wrapper: converts Verilog into Yosys's JSON netlist format.

Used as a singleton through classmethods (`YosysTool.convert_to_json(...)`,
`YosysTool.run(...)`); never instantiated.
"""

from pathlib import Path

from fabulous.fabulous_settings import get_context
from fabulous.tools.tool import Tool


class YosysTool(Tool):
    """Yosys wrapper backed by the Yosys executable.

    Converts Verilog into Yosys's JSON netlist format. Used as a singleton: call
    the classmethods directly, never instantiate.
    """

    @classmethod
    def executable(cls) -> Path | str:
        """Return the Yosys executable from the FABulous context.

        Returns
        -------
        Path | str
            The configured Yosys executable.
        """
        return get_context().yosys_path

    @classmethod
    def convert_to_json(
        cls,
        verilog_input: Path,
        json_output: Path,
        top: str | None = None,
        parameters: dict[str, int] | None = None,
    ) -> None:
        """Convert a Verilog file to Yosys's JSON format.

        Parameters
        ----------
        verilog_input : Path
            The Verilog or SystemVerilog file to read.
        json_output : Path
            Where to write the JSON netlist.
        top : str | None
            The top module to elaborate; Yosys picks one when `None`.
        parameters : dict[str, int] | None
            Parameter values to set on `top` before elaboration, so
            parameter-dependent port widths come out as instantiated.

        Raises
        ------
        ValueError
            If `parameters` is given without `top`.
        """
        if parameters and top is None:
            raise ValueError("Parameters need the top module they apply to.")
        chparams = "".join(
            f"chparam -set {name} {value} {top}; "
            for name, value in (parameters or {}).items()
        )
        hierarchy = "hierarchy -auto-top" if top is None else f"hierarchy -top {top}"
        cls.run(
            args=[
                "-q",
                "-p",
                f'read_verilog -sv "{verilog_input}"; '
                f"{chparams}"
                f"{hierarchy}; "
                "proc -noopt; "
                f'write_json -compat-int "{json_output}"',
            ]
        )
