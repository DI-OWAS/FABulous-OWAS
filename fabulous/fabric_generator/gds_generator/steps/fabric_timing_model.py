"""Generate a Liberty timing model of the stitched fabric with `fabric_timing`.

The step characterizes the stitched fabric from its own views (fabric netlist,
tile netlists and tile SPEFs) with the sampled programmable flow of
`fabric_timing` and publishes one Liberty file and one minimum-delay SDC per
STA corner. The fabric clocks, the static configuration ports and the clock
outputs forwarded from a clock input are discovered from the netlists.

The stitched top has no extracted parasitics (the stitch flow disables RC
extraction), so its wires are modelled as ideal. That is only exact while the
top has no routed signal nets: a routed top requires `FABRIC_TIMING_TOP_SPEF`.
"""

import gzip
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from fabric_timing.programmable.endpoint_graph import EndpointGraph
from fabric_timing.programmable.liberty_tables import read_pins
from fabric_timing.programmable.mapped_routes import _instances
from fabric_timing.tiles.tile_assembly import Assembly, Tile
from fabric_timing.tiles.verilog_parser import read_module
from librelane.common import Path as ConfigPath
from librelane.config.variable import Macro, Variable
from librelane.logging.logger import info, warn
from librelane.state.design_format import DesignFormat
from librelane.state.state import State
from librelane.steps.step import MetricsUpdate, Step, StepError, ViewsUpdate

from fabulous.fabric_generator.gds_generator.steps.registered_pins import (
    filter_registered_pins,
)

# Flat cell names of the assembled fabric are `<tile instance>__<cell>`.
TILE_SEPARATOR = "__"
REGISTER_PINS = ("D", "Q", "CLK")
# OpenSTA executable the FABulous nix shell provides next to librelane's `sta`.
NIX_STA = "fab-sta"
DEF_WIRING = re.compile(r"\+\s*(ROUTED|FIXED|COVER)\b")
ROW_INDEX = re.compile(r"Y(\d+)_")

DesignFormat(
    "fabric_timing_sdc",
    "sdc",
    "Fabric Timing Model Minimum-Delay SDC",
    multiple=True,
).register()


def routed_signal_nets(def_file: Path) -> int:
    """Count the signal nets with routing in the `NETS` section of a DEF.

    Parameters
    ----------
    def_file : Path
        DEF of the stitched fabric.

    Returns
    -------
    int
        Number of nets with `ROUTED`, `FIXED` or `COVER` wiring. Special nets
        (power) are not counted.
    """
    count = 0
    in_nets = False
    counted = False
    for line in def_file.read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith("NETS "):
            in_nets = True
        elif stripped.startswith("END NETS"):
            break
        elif in_nets:
            if stripped.startswith("- "):
                counted = False
            if not counted and DEF_WIRING.search(stripped):
                counted = True
                count += 1
    return count


def sta_version(sta: Path) -> str:
    """Return the version an OpenSTA executable reports.

    Parameters
    ----------
    sta : Path
        OpenSTA executable.

    Returns
    -------
    str
        The output of `sta -version`, stripped.

    Raises
    ------
    StepError
        If the executable does not exist or fails.
    """
    if not sta.is_file():
        raise StepError(f"OpenSTA executable {sta} does not exist.")
    result = subprocess.run(
        [str(sta), "-version"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise StepError(f"{sta} -version failed: {result.stderr.strip()}")
    return result.stdout.strip()


def row_order(pin: str) -> tuple[int, str]:
    """Sort key that orders per-row clock pins by their row index.

    Parameters
    ----------
    pin : str
        Clock pin name, e.g. `Tile_X0Y3_UserCLK`.

    Returns
    -------
    tuple[int, str]
        Row index (-1 without a `Y<n>_` part) and the name.
    """
    match = ROW_INDEX.search(pin)
    return (int(match[1]) if match else -1, pin)


def endpoint_tile_types(
    register_clocks: Mapping[str, str],
    tile_types: Mapping[str, str],
    clocks: list[str],
    eligible: list[str],
) -> tuple[list[str], dict[str, list[str]]]:
    """Extend the eligible endpoint tile types to clock domains without them.

    A clock domain (e.g. a border row with its own clock pin) whose registers
    all sit in other tile types would have no sampled endpoint. Such a domain
    adds its own register tile types.

    Parameters
    ----------
    register_clocks : Mapping[str, str]
        Clock pin of each register, by flat register name.
    tile_types : Mapping[str, str]
        Tile type of each tile instance.
    clocks : list[str]
        All fabric clock pins.
    eligible : list[str]
        Configured endpoint tile types.

    Returns
    -------
    tuple[list[str], dict[str, list[str]]]
        The sorted eligible tile types and, for each deviating clock, the
        register tile types it added.
    """
    domain_types: dict[str, set[str]] = defaultdict(set)
    for register, clock in register_clocks.items():
        domain_types[clock].add(tile_types[register.split(TILE_SEPARATOR)[0]])
    types = set(eligible)
    deviations = {}
    for clock in clocks:
        if not domain_types[clock] & set(eligible):
            deviations[clock] = sorted(domain_types[clock])
            types |= domain_types[clock]
    return sorted(types), deviations


@Step.factory.register()
class FabricTimingModel(Step):
    """Characterize the stitched fabric and publish its Liberty timing model.

    The step writes a `fabric_timing` project from the fabric views, runs it
    for every view in `FABRIC_TIMING_VIEWS` and publishes, per STA corner,
    `<top>_interface__<corner>.lib` (`lib`) and the matching minimum-delay
    SDC (`fabric_timing_sdc`). The complete release (manifest, reports,
    readback) stays in the step directory.

    With `FABRIC_TIMING_REGISTERED_PINS` set, every matching pin keeps only
    the clock of the flop in its own tile in the published views; the release
    views stay in the step directory as `*.unfiltered.lib` / `*.unfiltered.sdc`.

    Notes
    -----
    Metrics:
        fabric_timing__routed_top_nets : int
            Routed signal nets of the stitched top.
        fabric_timing__clock_domains : int
            Fabric clock pins.
        fabric_timing__endpoint_deviations : int
            Clock domains that added their own register tile types to the
            endpoint selection.
        fabric_timing__registered_pins__corner:<corner> : int
            Registered pins kept on their own flop clock (filter only).
        fabric_timing__registered_lib_groups_dropped__corner:<corner> : int
            Liberty timing groups of registered pins dropped (filter only).
        fabric_timing__registered_sdc_entries_dropped__corner:<corner> : int
            Minimum-delay SDC entries of registered pins dropped (filter only).
    """

    id = "FABulous.FabricTimingModel"
    name = "Fabric Timing Model"
    long_name = "Fabric Timing Model (fabric_timing)"

    inputs = [DesignFormat.NETLIST, DesignFormat.DEF]
    outputs = [DesignFormat.LIB, DesignFormat.factory.get("fabric_timing_sdc")]

    config_vars = [
        Variable(
            "FABRIC_TIMING_STA",
            ConfigPath | None,
            "Absolute path of the OpenSTA executable `fabric_timing` runs. Unset: "
            "`fab-sta` from PATH, which the FABulous nix shell provides. Never "
            "`sta`: LibreLane's STA steps run `sta` from PATH.",
            default=None,
        ),
        Variable(
            "FABRIC_TIMING_STA_VERSION",
            str,
            "Version `FABRIC_TIMING_STA -version` must report.",
            default="3.1.0",
        ),
        Variable(
            "FABRIC_TIMING_VIEWS",
            dict[str, str] | None,
            "Model view name -> fully qualified STA corner whose `CELL_LIBS` "
            "and `FABRIC_TIMING_EXTRA_LIBS` the view uses.",
            default=None,
        ),
        Variable(
            "FABRIC_TIMING_EXTRA_LIBS",
            dict[str, list[ConfigPath]] | None,
            "Additional Liberty files by (wildcard) STA corner, e.g. custom "
            "cells used in the tiles.",
            default=None,
        ),
        Variable(
            "FABRIC_TIMING_MARGINS",
            dict[str, Decimal] | None,
            "Nonnegative timing margin by model view.",
            default=None,
            units="ns",
        ),
        Variable(
            "FABRIC_TIMING_CLOCK_PATTERN",
            str,
            "Regular expression (full match) for the fabric clock ports, e.g. "
            "one pin per fabric row.",
            default="UserCLK",
        ),
        Variable(
            "FABRIC_TIMING_FORWARDED_SUFFIX",
            str | None,
            "Suffix of output ports that forward a fabric clock. Each must "
            "trace to exactly one clock port.",
            default=None,
        ),
        Variable(
            "FABRIC_TIMING_STATIC_PREFIXES",
            list[str],
            "Prefixes of ports that are static in functional operation "
            "(configuration).",
            default=["FrameData", "FrameStrobe"],
        ),
        Variable(
            "FABRIC_TIMING_REGISTER",
            str | None,
            "Register cell that the sampled routes start and end at.",
            default=None,
        ),
        Variable(
            "FABRIC_TIMING_IGNORED_CELLS",
            list[str],
            "Cells that stop the route search (e.g. configuration latches).",
            default=[],
        ),
        Variable(
            "FABRIC_TIMING_REGISTER_TIES",
            dict[str, int],
            "Constant levels of register pins (e.g. an inactive reset).",
            default={},
        ),
        Variable(
            "FABRIC_TIMING_ENDPOINT_TILE_TYPES",
            list[str] | None,
            "Tile types whose registers are eligible route endpoints. A clock "
            "domain without one of them adds its own register tile types.",
            default=None,
        ),
        Variable(
            "FABRIC_TIMING_STRICT_ENDPOINT_TYPES",
            bool,
            "Fail instead of extending the endpoint tile types for a clock "
            "domain without an eligible register.",
            default=False,
        ),
        Variable(
            "FABRIC_TIMING_EXCLUDE_CAPTURE_NETS",
            list[str],
            "Nets (`<tile type>:<net pattern>`) not used as capture inputs.",
            default=[],
        ),
        Variable(
            "FABRIC_TIMING_PATHS_PER_PIN",
            int,
            "Sampled routes per boundary pin.",
            default=2,
        ),
        Variable(
            "FABRIC_TIMING_GRID",
            dict[str, list[Decimal]] | None,
            "Sweep grid (`clock`, `data` slews, `loads`). Unset: the tool's.",
            default=None,
        ),
        Variable(
            "FABRIC_TIMING_MAX_TRANSITION",
            Decimal | None,
            "Maximum transition written to the model.",
            default=None,
            units="ns",
        ),
        Variable(
            "FABRIC_TIMING_CLOCK_TREE",
            bool,
            "Write clock insertion tables (min/max clock tree path).",
            default=True,
        ),
        Variable(
            "FABRIC_TIMING_TILE_RC",
            str,
            "SPEF corner of the tile macros.",
            default="nom",
        ),
        Variable(
            "FABRIC_TIMING_TOP_SPEF",
            ConfigPath | None,
            "SPEF of the stitched top. Required when the top has routed signal nets.",
            default=None,
        ),
        Variable(
            "FABRIC_TIMING_REGISTERED_PINS",
            str | None,
            "Regular expression (full match) for boundary pins whose only path is "
            "the flop in their own `Tile_X<x>Y<y>`: the published model keeps only "
            "that flop's clock for them. Unset: no filter.",
            default=None,
        ),
        Variable(
            "FABRIC_TIMING_REGISTERED_PIN_COUNT",
            int | None,
            "Number of pins `FABRIC_TIMING_REGISTERED_PINS` must match. Required "
            "with the pattern.",
            default=None,
        ),
        Variable(
            "FABRIC_TIMING_JOBS",
            int,
            "Parallel `fabric_timing` sweep workers.",
            default=4,
        ),
    ]

    def tile_views(self) -> dict[str, Tile]:
        """Return the gate netlist and SPEF of every tile macro.

        Returns
        -------
        dict[str, Tile]
            Tile views by tile type (macro name).

        Raises
        ------
        StepError
            If a macro lacks exactly one netlist or one SPEF of the tile RC corner.
        """
        rc = self.config["FABRIC_TIMING_TILE_RC"]
        tiles = {}
        macros: Mapping[str, Macro] = self.config["MACROS"] or {}
        for name, macro in macros.items():
            spefs = macro.spef.get(rc, [])
            if len(macro.nl) != 1 or len(spefs) != 1:
                raise StepError(
                    f"Macro {name} needs one netlist and one '{rc}' SPEF, has "
                    f"{len(macro.nl)} and {len(spefs)}."
                )
            tiles[name] = Tile(Path(macro.nl[0]), Path(spefs[0]))
        if not tiles:
            raise StepError("No tile macros in MACROS.")
        return tiles

    def _libraries(self, corner: str) -> list[Path]:
        """Return the cell libraries of one STA corner, standard cells first.

        Parameters
        ----------
        corner : str
            Fully qualified STA corner.

        Returns
        -------
        list[Path]
            `CELL_LIBS` followed by `FABRIC_TIMING_EXTRA_LIBS` of the corner.

        Raises
        ------
        StepError
            If the corner has no `CELL_LIBS`.
        """
        cells = self.toolbox.filter_views(self.config, self.config["CELL_LIBS"], corner)
        if not cells:
            raise StepError(f"No CELL_LIBS for STA corner {corner}.")
        extra = self.config["FABRIC_TIMING_EXTRA_LIBS"] or {}
        return [
            Path(p)
            for p in [*cells, *self.toolbox.filter_views(self.config, extra, corner)]
        ]

    def _discover(
        self, netlist: Path, tiles: Mapping[str, Tile], libraries: list[Path]
    ) -> dict[str, Any]:
        """Find clocks, static ports, forwarded clocks and endpoint tile types.

        Parameters
        ----------
        netlist : Path
            Netlist of the stitched fabric.
        tiles : Mapping[str, Tile]
            Tile views by tile type.
        libraries : list[Path]
            Cell libraries of one corner (connectivity only).

        Returns
        -------
        dict[str, Any]
            `clocks`, `static`, `forwarded`, `registers`, `per_clock`,
            `endpoint_types` and `deviations`.

        Raises
        ------
        StepError
            If no clock port matches, a forwarded output does not trace to a
            clock, or a deviation occurs with strict endpoint types.
        """
        top = self.config["DESIGN_NAME"]
        module = read_module(netlist, top)
        clock = re.compile(self.config["FABRIC_TIMING_CLOCK_PATTERN"])
        clocks = sorted((p for p in module.ports if clock.fullmatch(p)), key=row_order)
        if not clocks:
            raise StepError(f"No port of {top} matches {clock.pattern}.")
        prefixes = tuple(self.config["FABRIC_TIMING_STATIC_PREFIXES"])
        static = [
            b for p in module.ports if p.startswith(prefixes) for b in module.bits(p)
        ]
        suffix = self.config["FABRIC_TIMING_FORWARDED_SUFFIX"]
        forwarded_pins = sorted(
            p for p in module.ports if suffix and p.endswith(suffix)
        )

        # Connectivity only (no RC): trace forwarded outputs and register clocks.
        with tempfile.TemporaryDirectory(dir=self.step_dir) as work:
            connectivity = {kind: Tile(tile.netlist) for kind, tile in tiles.items()}
            flat, _ = Assembly(top, netlist, None, connectivity).build(Path(work))
            flat_module = read_module(flat, top)
        cells = _instances(flat_module)
        register = self.config["FABRIC_TIMING_REGISTER"]
        registers = {
            inst: nets for inst, (kind, nets) in cells.items() if kind == register
        }
        if not registers:
            raise StepError(f"No {register} instances in the assembled fabric.")
        graph = EndpointGraph(
            cells,
            read_pins(libraries, {kind for kind, _ in cells.values()}),
            registers,
            closed_cells=frozenset(self.config["FABRIC_TIMING_IGNORED_CELLS"]),
            register_pins=REGISTER_PINS,
        )
        special = {*clocks, *static, *forwarded_pins}
        data = {
            bit: "input" if direction == "I" else "output"
            for bit, direction in flat_module.port_bits().items()
            if bit not in special
        }
        found = graph.discover(
            data,
            clocks,
            forwarded=forwarded_pins,
            controls=self.config["FABRIC_TIMING_REGISTER_TIES"],
        )
        forwarded = dict(sorted(found.forwarded_clocks.items()))
        if set(forwarded) != set(forwarded_pins):
            raise StepError(
                "Forwarded outputs not traced to a clock: "
                f"{sorted(set(forwarded_pins) - set(forwarded))}"
            )

        eligible = self.config["FABRIC_TIMING_ENDPOINT_TILE_TYPES"]
        endpoint_types, deviations = None, {}
        if eligible is not None:
            tile_types = {name: inst.kind for name, inst in module.instances.items()}
            endpoint_types, deviations = endpoint_tile_types(
                found.register_clocks, tile_types, clocks, eligible
            )
            for pin, added in deviations.items():
                message = (
                    f"Clock domain {pin} has no register in {eligible}: endpoint "
                    f"tile types add {added}."
                )
                if self.config["FABRIC_TIMING_STRICT_ENDPOINT_TYPES"]:
                    raise StepError(message)
                warn(message)
        per_clock = {c: 0 for c in clocks}
        for pin in found.register_clocks.values():
            per_clock[pin] += 1
        return {
            "clocks": clocks,
            "static": static,
            "forwarded": forwarded,
            "registers": len(registers),
            "per_clock": per_clock,
            "endpoint_types": endpoint_types,
            "deviations": deviations,
        }

    def build_project(
        self,
        netlist: Path,
        tiles: Mapping[str, Tile],
        interface: Mapping[str, Any],
        libraries: Mapping[str, list[Path]],
    ) -> dict[str, Any]:
        """Assemble the `fabric_timing` project.

        Parameters
        ----------
        netlist : Path
            Netlist of the stitched fabric.
        tiles : Mapping[str, Tile]
            Tile views by tile type.
        interface : Mapping[str, Any]
            Result of `_discover`.
        libraries : Mapping[str, list[Path]]
            Cell libraries by model view.

        Returns
        -------
        dict[str, Any]
            The project, JSON serializable, with absolute paths.
        """
        fabric: dict[str, Any] = {
            "top": self.config["DESIGN_NAME"],
            "netlist": str(netlist.resolve()),
            "tiles": {
                kind: {
                    "netlist": str(t.netlist.resolve()),
                    "spef": str(t.spef.resolve()),
                }
                for kind, t in sorted(tiles.items())
            },
            "clocks": interface["clocks"],
            "forwarded": interface["forwarded"],
            "static": interface["static"],
            "power": [self.config["VDD_PIN"], self.config["GND_PIN"]],
        }
        if self.config["FABRIC_TIMING_TOP_SPEF"] is not None:
            fabric["spef"] = str(Path(self.config["FABRIC_TIMING_TOP_SPEF"]).resolve())
        sampling: dict[str, Any] = {
            "register": {
                "name": self.config["FABRIC_TIMING_REGISTER"],
                "ignored_cells": self.config["FABRIC_TIMING_IGNORED_CELLS"],
            },
            "ties": self.config["FABRIC_TIMING_REGISTER_TIES"],
            "paths_per_pin": self.config["FABRIC_TIMING_PATHS_PER_PIN"],
        }
        if interface["endpoint_types"] is not None:
            sampling["endpoints"] = {
                "eligible_tile_types": interface["endpoint_types"],
                "prefer_distinct_tiles": True,
                "exclude_capture_nets": self.config[
                    "FABRIC_TIMING_EXCLUDE_CAPTURE_NETS"
                ],
            }
        margins = self.config["FABRIC_TIMING_MARGINS"] or {}
        project: dict[str, Any] = {
            "fabric": fabric,
            "sampling": sampling,
            "clock_tree": self.config["FABRIC_TIMING_CLOCK_TREE"],
            "corners": {
                view: {
                    "libraries": [str(p.resolve()) for p in libs],
                    "margin_ns": float(margins.get(view, 0)),
                }
                for view, libs in libraries.items()
            },
        }
        grid = self.config["FABRIC_TIMING_GRID"]
        if grid is not None:
            project["grid"] = {
                axis: [float(v) for v in values] for axis, values in grid.items()
            }
        if self.config["FABRIC_TIMING_MAX_TRANSITION"] is not None:
            project["max_transition_ns"] = float(
                self.config["FABRIC_TIMING_MAX_TRANSITION"]
            )
        return project

    def run(
        self,
        state_in: State,
        **kwargs: Any,  # noqa: ANN401
    ) -> tuple[ViewsUpdate, MetricsUpdate]:
        """Discover the interface, run `fabric_timing` and publish the model.

        Parameters
        ----------
        state_in : State
            The input state (fabric netlist and DEF).
        **kwargs : Any
            Passed on to `run_subprocess`.

        Returns
        -------
        tuple[ViewsUpdate, MetricsUpdate]
            Liberty and SDC per STA corner, and the metrics listed in the class
            documentation.

        Raises
        ------
        StepError
            If an input is missing or inconsistent, see the helpers.
        """
        sta = self.config["FABRIC_TIMING_STA"]
        if sta is None:
            sta = shutil.which(NIX_STA)
            if sta is None:
                raise StepError(
                    f"{NIX_STA} is not on PATH: run in the FABulous nix shell "
                    "or set FABRIC_TIMING_STA to the OpenSTA executable."
                )
        version = sta_version(Path(sta))
        if version != self.config["FABRIC_TIMING_STA_VERSION"]:
            raise StepError(
                f"{sta} reports version {version}, expected "
                f"{self.config['FABRIC_TIMING_STA_VERSION']}."
            )
        views = self.config["FABRIC_TIMING_VIEWS"]
        if not views:
            raise StepError("Set FABRIC_TIMING_VIEWS (model view -> STA corner).")
        if self.config["FABRIC_TIMING_REGISTER"] is None:
            raise StepError("Set FABRIC_TIMING_REGISTER to the fabric register cell.")
        registered = self.config["FABRIC_TIMING_REGISTERED_PINS"]
        registered_count = self.config["FABRIC_TIMING_REGISTERED_PIN_COUNT"]
        if (registered is None) != (registered_count is None):
            raise StepError(
                "Set FABRIC_TIMING_REGISTERED_PINS and "
                "FABRIC_TIMING_REGISTERED_PIN_COUNT together."
            )
        registered_pins = None if registered is None else re.compile(registered)

        netlist = Path(state_in[DesignFormat.NETLIST])
        routed = routed_signal_nets(Path(state_in[DesignFormat.DEF]))
        if routed and self.config["FABRIC_TIMING_TOP_SPEF"] is None:
            raise StepError(
                f"The stitched top has {routed} routed signal nets: ideal top "
                "wires would be wrong. Set FABRIC_TIMING_TOP_SPEF."
            )

        tiles = self.tile_views()
        libraries = {view: self._libraries(corner) for view, corner in views.items()}
        interface = self._discover(netlist, tiles, next(iter(libraries.values())))
        info(
            f"{len(interface['clocks'])} clocks, {len(interface['static'])} static "
            f"bits, {len(interface['forwarded'])} forwarded clocks, "
            f"{interface['registers']} registers."
        )
        project_file = Path(self.step_dir) / "fabric_timing_project.json"
        project = self.build_project(netlist, tiles, interface, libraries)
        project_file.write_text(json.dumps(project, indent=1) + "\n")

        release = Path(self.step_dir) / "release"
        cmd: list[str | Path] = [
            sys.executable,
            "-c",
            "import sys; from fabric_timing.cli import main; sys.exit(main())",
            project_file,
            "--sta",
            sta,
            "-j",
            str(self.config["FABRIC_TIMING_JOBS"]),
            "-o",
            release,
        ]
        for view in views:
            cmd += ["-c", view]
        self.run_subprocess(cmd, **kwargs)

        top = self.config["DESIGN_NAME"]
        libs, sdcs = {}, {}
        metrics = {
            "fabric_timing__routed_top_nets": routed,
            "fabric_timing__clock_domains": len(interface["clocks"]),
            "fabric_timing__endpoint_deviations": len(interface["deviations"]),
        }
        for view, corner in views.items():
            stem = Path(self.step_dir) / f"{top}_interface__{corner}"
            for ext, target in (("lib", libs), ("sdc", sdcs)):
                source = release / view / f"{top}_interface.{ext}"
                if not source.is_file():
                    raise StepError(f"fabric_timing wrote no {source}.")
                published = Path(f"{stem}.{ext}")
                if registered_pins is not None:
                    published = Path(f"{stem}.unfiltered.{ext}")
                shutil.copyfile(source, published)
                target[corner] = ConfigPath(published)  # State accepts only this Path
            if registered_pins is not None:
                metrics |= self._filter_registered(
                    release / "reports" / view,
                    stem,
                    corner,
                    registered_pins,
                    registered_count,
                )
                libs[corner] = ConfigPath(Path(f"{stem}.lib"))
                sdcs[corner] = ConfigPath(Path(f"{stem}.sdc"))
        views_update = {
            DesignFormat.LIB: libs,
            DesignFormat.factory.get("fabric_timing_sdc"): sdcs,
        }
        return views_update, metrics

    def _filter_registered(
        self,
        reports: Path,
        stem: Path,
        corner: str,
        pins: re.Pattern[str],
        expected: int,
    ) -> dict[str, int]:
        """Write the registered-pin filtered lib and SDC of one view.

        Parameters
        ----------
        reports : Path
            Release reports of the view (`route_paths.json.gz`,
            `selection.json.gz`).
        stem : Path
            Published file stem; `<stem>.unfiltered.{lib,sdc}` must exist.
        corner : str
            STA corner of the view.
        pins : re.Pattern[str]
            Registered pins (full match).
        expected : int
            Number of registered pins.

        Returns
        -------
        dict[str, int]
            Per-corner filter metrics.

        Raises
        ------
        StepError
            If a report is missing or a filter check fails.
        """
        reports_in = {}
        for name in ("route_paths", "selection"):
            report = reports / f"{name}.json.gz"
            if not report.is_file():
                raise StepError(f"fabric_timing wrote no {report}.")
            with gzip.open(report, "rt") as fp:
                reports_in[name] = json.load(fp)
        try:
            result = filter_registered_pins(
                Path(f"{stem}.unfiltered.lib").read_text(),
                Path(f"{stem}.unfiltered.sdc").read_text(),
                reports_in["route_paths"],
                reports_in["selection"]["register_clocks"],
                pins,
                re.compile(self.config["FABRIC_TIMING_CLOCK_PATTERN"]),
                expected,
            )
        except ValueError as error:
            raise StepError(f"Registered pins of {corner}: {error}") from error
        Path(f"{stem}.lib").write_text(result.lib)
        Path(f"{stem}.sdc").write_text(result.sdc)
        Path(f"{stem}.registered_clocks.json").write_text(
            json.dumps(result.clocks, indent=1) + "\n"
        )
        info(
            f"{corner}: {len(result.clocks)} registered pins kept on their flop "
            f"clock, {result.lib_groups_dropped} lib timing groups and "
            f"{result.sdc_entries_dropped} SDC entries dropped."
        )
        suffix = f"__corner:{corner}"
        return {
            f"fabric_timing__registered_pins{suffix}": len(result.clocks),
            f"fabric_timing__registered_lib_groups_dropped{suffix}": (
                result.lib_groups_dropped
            ),
            f"fabric_timing__registered_sdc_entries_dropped{suffix}": (
                result.sdc_entries_dropped
            ),
        }
