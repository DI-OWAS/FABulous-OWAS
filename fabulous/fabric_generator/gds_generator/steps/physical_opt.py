"""Optional physical optimisation steps for FABulous tiles.

None of these steps is part of the default tile flow. A tile enables them through
`FABULOUS_LOOP_SUBSTITUTE_STEPS`, for example::

    FABULOUS_LOOP_SUBSTITUTE_STEPS:
      "+OpenROAD.DetailedPlacement": FABulous.ImprovePlacement
      "-OpenROAD.GlobalRouting": FABulous.ClockNDR
      "+Odb.ApplyDEFTemplate": FABulous.ClockPinLayer
      "+FABulous.DiodesOnPorts": FABulous.ClockNetDiode
      "+Odb.ManualGlobalPlacement": FABulous.ClockBufferRow
      "+FABulous.ClockBufferRow": FABulous.LoadCells
      "+OpenROAD.Floorplan": FABulous.CoreRows
"""

from decimal import Decimal
from importlib import resources
from typing import Literal, Optional

from librelane.config.variable import Variable
from librelane.logging.logger import warn
from librelane.steps.odb import AddRoutingObstructions, OdbpyStep
from librelane.steps.openroad import (
    DetailedPlacement,
    DetailedRouting,
    GlobalRouting,
    OpenROADStep,
    RepairDesignPostGPL,
    ResizerStep,
)
from librelane.steps.step import Step

from fabulous.fabric_generator.gds_generator.steps.timed_detailed_routing import (
    FABulousDetailedRoutingTimed,
)

# ClockFirstRouting and ClockViaArray check these: only drt_routing_layers.tcl keeps
# FIXED nets
_DRT_WRAPPER_VARS = [
    v
    for v in FABulousDetailedRoutingTimed.config_vars
    if v.name == "FABULOUS_DRT_REPAIR_ROUTING_LAYERS"
]


def _script(name: str) -> str:
    return str(resources.files("fabulous.fabric_generator.gds_generator.script") / name)


def _clock_ports(config: dict) -> list[str]:
    ports = config["CLOCK_PORT"] or []
    return [ports] if isinstance(ports, str) else list(ports)


@Step.factory.register()
class FABulousImprovePlacement(DetailedPlacement):
    """Run OpenROAD `improve_placement` (detailed placement optimisation).

    Wirelength-driven cell swaps and moves on an already legal placement.
    """

    id = "FABulous.ImprovePlacement"
    name = "Improve Placement"

    config_vars = DetailedPlacement.config_vars

    def get_script_path(self) -> str:
        """Get the path to the improve_placement script."""
        return _script("improve_placement.tcl")


@Step.factory.register()
class FABulousCoreRows(OdbpyStep):
    """Rebuild the cell rows and the core area from an exact core box after floorplan.

    `initialize_floorplan` snaps the core's lower-left corner to whole rows, so a tile
    whose height is not a whole number of rows cannot split the leftover between its top
    and bottom edge (same rail at both edges). This step recreates the rows from
    `FABULOUS_CORE_AREA` without snapping and updates the core area and the
    `design__core__bbox` metric. Insert after `OpenROAD.Floorplan`. PDN stripe offsets
    are core-relative: adjust `PDN_VOFFSET` when the core's x0 changes.
    """

    id = "FABulous.CoreRows"
    name = "Core Rows"

    config_vars = [
        Variable(
            "FABULOUS_CORE_AREA",
            Optional[list[Decimal]],  # noqa: UP045 librelane issue
            "Core box [x0, y0, x1, y1] in microns. Rows fill it from the lower-left "
            "corner (whole rows and sites only); the corner must be on the "
            "manufacturing grid. Required when the step runs.",
            default=None,
        ),
    ]

    def get_script_path(self) -> str:
        """Get the path to the core rows script."""
        return _script("core_rows.py")

    def get_command(self) -> list[str]:
        """Pass the core box to the script."""
        if self.config["FABULOUS_CORE_AREA"] is None:
            raise ValueError("FABulous.CoreRows needs FABULOUS_CORE_AREA")
        box = " ".join(str(v) for v in self.config["FABULOUS_CORE_AREA"])
        return super().get_command() + ["--core-area", box]


@Step.factory.register()
class FABulousClockNDR(OpenROADStep):
    """Assign a non-default routing rule (extra spacing) to the clock nets.

    The clock nets are found from `CLOCK_PORT` by following single-input,
    single-output cells (buffers, inverters), so the step works for any tile.
    Global and detailed routing honour the rule stored in the database.
    """

    id = "FABulous.ClockNDR"
    name = "Clock Non-Default Rule"

    config_vars = OpenROADStep.config_vars + [
        Variable(
            "FABULOUS_CLOCK_NDR_SPACING",
            int,
            "Integer spacing multiplier of the clock non-default rule, applied to "
            "all routing layers.",
            default=2,
        ),
        Variable(
            "FABULOUS_CLOCK_NDR_SCOPE",
            Literal["all", "spine", "leaf"],
            "Clock nets that get the rule: all; spine (nets with a tile input pin); "
            "leaf (nets without any tile pin, i.e. the leaf buffer outputs to the "
            "flip-flops).",
            default="all",
        ),
        Variable(
            "FABULOUS_CLOCK_NDR_LAYERS",
            list[str] | None,
            "Routing layers that get the spacing multiplier; the others keep the "
            "default spacing. Default: all routing layers.",
            default=None,
        ),
    ]

    def get_script_path(self) -> str:
        """Get the path to the clock NDR script."""
        return _script("clock_ndr.tcl")

    def prepare_env(self, env: dict, state: object) -> dict:
        """Pass the clock ports, the net scope and the layers to the script."""
        env = super().prepare_env(env, state)
        env["FABULOUS_CLOCK_PORTS"] = " ".join(_clock_ports(self.config))
        env["FABULOUS_CLOCK_NDR_SCOPE"] = self.config["FABULOUS_CLOCK_NDR_SCOPE"]
        env["FABULOUS_CLOCK_NDR_LAYERS"] = " ".join(
            self.config["FABULOUS_CLOCK_NDR_LAYERS"] or []
        )
        return env


@Step.factory.register()
class FABulousClockPinLayer(OdbpyStep):
    """Move the clock pins to another routing layer.

    Each pin keeps its edge. Its centre goes to the routing track of the new layer
    nearest to the old pin centre that is clear of the routing obstructions on that
    layer, so every tile type picks the same position for the same input pin
    position and abutment is preserved.
    """

    id = "FABulous.ClockPinLayer"
    name = "Clock Pin Layer"

    config_vars = AddRoutingObstructions.config_vars + [
        Variable(
            "FABULOUS_CLOCK_PIN_LAYER",
            str | None,
            "Routing layer for the clock pins. Required when the step runs.",
            default=None,
        ),
        Variable(
            "FABULOUS_CLOCK_PINS",
            list[str] | None,
            "Pins to move, each must exist; default: every CLOCK_PORT and "
            "CLOCK_PORT + 'o' that the tile has.",
            default=None,
        ),
        Variable(
            "FABULOUS_CLOCK_PIN_CLEARANCE",
            Decimal,
            "Extra clearance in um between the moved pin and routing obstructions "
            "on the same layer, on top of the layer spacing.",
            default=Decimal(0),
        ),
        Variable(
            "FABULOUS_CLOCK_PIN_ROW_PITCH",
            Decimal | None,
            "Fabric row pitch in um, for supertiles: every pin is snapped in its own "
            "row with row 0's tracks, so abutted pins line up with single-row tiles.",
            default=None,
        ),
        Variable(
            "FABULOUS_CLOCK_PIN_ALIGN",
            list[str] | None,
            "PIN=REF entries, applied after the moves: PIN keeps its layer and edge "
            "and goes to the track nearest REF's centre, clear of obstructions and "
            "other pins (e.g. a row clock input at the height of its strip pin).",
            default=None,
        ),
    ]

    def get_script_path(self) -> str:
        """Get the path to the pin layer script."""
        return _script("clock_pin_layer.py")

    def get_command(self) -> list[str]:
        """Pass pins, layer and the obstructions of that layer to the script."""
        layer = self.config["FABULOUS_CLOCK_PIN_LAYER"]
        if layer is None:
            raise ValueError(f"{self.id}: FABULOUS_CLOCK_PIN_LAYER is not set")
        pins = self.config["FABULOUS_CLOCK_PINS"]
        args = [
            "--layer",
            layer,
            "--clearance",
            str(self.config["FABULOUS_CLOCK_PIN_CLEARANCE"]),
        ]
        if not pins:
            # a tile may lack the default output pin; listed pins must exist
            args.append("--skip-missing")
            pins = []
            for port in _clock_ports(self.config):
                pins += [port, f"{port}o"]
        if self.config["FABULOUS_CLOCK_PIN_ROW_PITCH"]:
            args += ["--row-pitch", str(self.config["FABULOUS_CLOCK_PIN_ROW_PITCH"])]
        for pin in pins:
            args += ["--pin", pin]
        for spec in self.config["FABULOUS_CLOCK_PIN_ALIGN"] or []:
            args += ["--align", spec]
        obstructions = self.config["ROUTING_OBSTRUCTIONS"]
        if not obstructions:
            warn(
                f"{self.id}: no ROUTING_OBSTRUCTIONS, the pin may land on a reserved "
                "track"
            )
        for obs in obstructions or []:
            if obs[0] == layer:
                args += ["--obstruction", ",".join(str(v) for v in obs[1:])]
        return super().get_command() + args


@Step.factory.register()
class FABulousClockLeafInsert(OdbpyStep):
    """Insert the clock leaf buffers on the clock port nets.

    The register BELs clock their flip-flops from UserCLK directly; this step groups
    the sinks of each clock port net and drives each group through its own leaf buffer
    (`clk_leaf_buf_<n>`), so the leaves need no instances in the RTL. With
    FABULOUS_CLOCK_LEAF_GROUP_BY position insert it after global placement, with name
    before it. FABulous.ClockBufferRow then moves the leaves under the strip.
    """

    id = "FABulous.ClockLeafInsert"
    name = "Clock Leaf Insert"

    config_vars = [
        Variable(
            "FABULOUS_CLOCK_LEAF_CELL",
            str | None,
            "Standard cell of the leaf buffers (one signal input, one output). "
            "Required when the step runs.",
            default=None,
        ),
        Variable(
            "FABULOUS_CLOCK_LEAF_MAX_FANOUT",
            int,
            "Most sink pins per leaf buffer.",
            default=8,
        ),
        Variable(
            "FABULOUS_CLOCK_LEAF_GROUP_BY",
            Literal["position", "name"],
            "position: insert after global placement, sinks grouped along their "
            "spread, leaves at the group centroid. name: insert before global "
            "placement, sinks grouped in instance name order, leaves placed by the "
            "global placer.",
            default="position",
        ),
        Variable(
            "FABULOUS_CLOCK_LEAF_KEEP_PATTERNS",
            list[str],
            "Instance name globs whose pins stay on the clock port net (the pass "
            "buffer that drives the clock output port).",
            default=["*clk_pass_buf*"],
        ),
    ]

    def get_script_path(self) -> str:
        """Get the path to the clock leaf insert script."""
        return _script("clock_leaf_insert.py")

    def get_command(self) -> list[str]:
        """Pass the clock ports, leaf cell, fanout limit and kept instances."""
        cell = self.config["FABULOUS_CLOCK_LEAF_CELL"]
        if cell is None:
            raise ValueError(f"{self.id}: FABULOUS_CLOCK_LEAF_CELL is not set")
        args = []
        for port in _clock_ports(self.config):
            args += ["--clock-port", port]
        args += ["--cell", cell]
        args += ["--max-fanout", str(self.config["FABULOUS_CLOCK_LEAF_MAX_FANOUT"])]
        args += ["--group-by", self.config["FABULOUS_CLOCK_LEAF_GROUP_BY"]]
        for pattern in self.config["FABULOUS_CLOCK_LEAF_KEEP_PATTERNS"]:
            args += ["--keep", pattern]
        return super().get_command() + args


@Step.factory.register()
class FABulousClockBufferRow(OdbpyStep):
    """Move the clock buffers under the clock pin track after global placement.

    With the clock pins on a top layer the spine runs straight along the pin track; this
    step puts the pass and leaf buffers directly under it (x kept, row of the pin y), so
    the spine needs no drops on lower layers. The buffers are set FIRM: legalisation and
    placement optimisation place the other cells around them. Insert after
    Odb.ManualGlobalPlacement.
    """

    id = "FABulous.ClockBufferRow"
    name = "Clock Buffer Row"

    config_vars = [
        Variable(
            "FABULOUS_CLOCK_BUFFER_PATTERNS",
            list[str],
            "Instance name globs of the clock buffers to move under the clock pin "
            "track.",
            default=["*clk_pass_buf*", "*clk_leaf_buf*"],
        ),
        Variable(
            "FABULOUS_CLOCK_BUFFER_AT_INPUT_PIN",
            bool,
            "Place each buffer next to the tile pin on its input net (row of that "
            "pin, against its edge). For fishbone row drivers: the pin net seen by "
            "the top-level clock tree stays short.",
            default=False,
        ),
        Variable(
            "FABULOUS_CLOCK_BUFFER_ROW_OFFSETS",
            list[int],
            "Row offsets from the strip row, used in turn for the moved buffers: "
            "spreads buffers that switch together over several supply rail pairs "
            "(use even offsets).",
            default=[0],
        ),
        Variable(
            "FABULOUS_CLOCK_BUFFER_DISTINCT_COLUMNS",
            bool,
            "Keep the buffers moved under one strip in distinct x ranges, also across "
            "rows: a buffer stacked under another needs its drop through the other "
            "one's pin column, which the detailed router can leave open.",
            default=False,
        ),
        Variable(
            "FABULOUS_CLOCK_BUFFER_ROW_SEARCH",
            int,
            "Rows nearest to the target y to try when the target row has no free "
            "position for a clock buffer (0: the target row only).",
            default=0,
        ),
        Variable(
            "FABULOUS_CLOCK_BUFFER_POWER_CLEARANCE",
            float | None,
            "If set (µm): the x range of each moved buffer's strip pin, widened by "
            "this, stays the layer spacing away from the power wires on the vertical "
            "layers from RT_MIN_LAYER up to the strip layer. Its drop is fenced to "
            "that column (FABULOUS_CLOCK_STRIP_FENCE: use the same value) and shorts "
            "to a stripe in it.",
            default=None,
        ),
        Variable(
            "FABULOUS_CLOCK_BUFFER_GAP_SITES",
            int,
            "With FABULOUS_CLOCK_BUFFER_AT_INPUT_PIN: free sites "
            "between the moved buffer and the antenna diodes moved beside it. They are "
            "FIRM, so detailed placement cannot shift them apart: use at least twice "
            "DPL_CELL_PADDING.",
            default=4,
        ),
    ]

    def get_script_path(self) -> str:
        """Get the path to the clock buffer row script."""
        return _script("clock_buffer_row.py")

    def get_command(self) -> list[str]:
        """Pass the clock ports and the buffer patterns to the script."""
        args = []
        for port in _clock_ports(self.config):
            args += ["--clock-port", port]
        for pattern in self.config["FABULOUS_CLOCK_BUFFER_PATTERNS"]:
            args += ["--pattern", pattern]
        args += [
            "--row-offsets="
            + ",".join(str(o) for o in self.config["FABULOUS_CLOCK_BUFFER_ROW_OFFSETS"])
        ]
        if self.config["FABULOUS_CLOCK_BUFFER_DISTINCT_COLUMNS"]:
            args += ["--distinct-columns"]
        args += ["--row-search", str(self.config["FABULOUS_CLOCK_BUFFER_ROW_SEARCH"])]
        if self.config["FABULOUS_CLOCK_BUFFER_POWER_CLEARANCE"] is not None:
            clearance = self.config["FABULOUS_CLOCK_BUFFER_POWER_CLEARANCE"]
            args += ["--power-clearance", str(clearance)]
            args += ["--min-layer", self.config["RT_MIN_LAYER"]]
        if self.config["FABULOUS_CLOCK_BUFFER_AT_INPUT_PIN"]:
            gap = str(self.config["FABULOUS_CLOCK_BUFFER_GAP_SITES"])
            args += ["--at-input-pin", "--gap-sites", gap]
        return super().get_command() + args


@Step.factory.register()
class FABulousClockFirstRouting(OpenROADStep):
    """Route the clock-port nets alone, before global and detailed routing of all nets.

    Fishbone clock: a strip net (UserCLK = UserCLKo feed-through, both edge pins on one
    layer and track) is drawn as one straight wire on the pin layer from pin to pin;
    only its drops to the sinks are routed, each as a temporary two-pin net ending on
    the strip track (a routed strip follows the leaf pins off the track and jogs).
    Other clock-port nets are routed as a whole. The normal routing then routes the
    other nets around them; the strips stay FIXED. Insert before
    `OpenROAD.GlobalRouting`.
    """

    id = "FABulous.ClockFirstRouting"
    name = "Clock-First Routing"

    config_vars = DetailedRouting.config_vars + [
        Variable(
            "FABULOUS_CLOCK_FIRST_DROP_MIN_LAYER",
            str | None,
            "Lowest layer of the strip drops in global and detailed routing (e.g. "
            "Metal4). The drops are not clock nets for STA and get the signal range, "
            "so a drop can run long on a low layer and, FIXED, block the pin access "
            "of the cells under it. None: from RT_MIN_LAYER.",
            default=None,
        ),
        Variable(
            "FABULOUS_CLOCK_STRIP_FENCE",
            Decimal | None,
            "Fence for this step: the layers between RT_MIN_LAYER and the clock max "
            "layer are blocked outside columns around the clock pins, or around each "
            "strip drop (sinks and landing box), widened by this margin (um), so the "
            "drops go straight up. 0 or None: no fence.",
            default=Decimal(2),
        ),
        Variable(
            "FABULOUS_CLOCK_STRIP_FIXED",
            bool,
            "Mark the strip nets FIXED in the main detailed routing, so it cannot "
            "rip them up in its repair iterations.",
            default=True,
        ),
        Variable(
            "FABULOUS_CLOCK_FIRST_PORTS",
            list[str] | None,
            "Ports whose nets this step routes; default: CLOCK_PORT. A tile with "
            "its row driver at the input pin lists its clock output ports, so the "
            "driver output net runs on the clock max layer between the fenced "
            "buffer and pin columns.",
            default=None,
        ),
        *_DRT_WRAPPER_VARS,
    ]

    def get_script_path(self) -> str:
        """Get the path to the clock-first routing script."""
        return _script("clock_first_route.tcl")

    def prepare_env(self, env: dict, state: object) -> dict:
        """Pass the clock ports to the script."""
        if (
            self.config["FABULOUS_CLOCK_STRIP_FIXED"]
            and not self.config["FABULOUS_DRT_REPAIR_ROUTING_LAYERS"]
        ):
            raise ValueError(
                f"{self.id}: set FABULOUS_DRT_REPAIR_ROUTING_LAYERS, else the detailed "
                "routing does not keep the strips FIXED and reroutes them"
            )
        env = super().prepare_env(env, state)
        ports = self.config["FABULOUS_CLOCK_FIRST_PORTS"] or _clock_ports(self.config)
        env["FABULOUS_CLOCK_PORTS"] = " ".join(ports)
        return env


@Step.factory.register()
class FABulousClockViaArray(OdbpyStep):
    """Replace the vias of routed clock nets with via arrays and widen their wires.

    Fishbone clock: one via stack from the row driver's output pin to the strip carries
    the whole row's clock current. Each via of the nets becomes a block via of the PDK's
    via generation rule for its cut layer, and the nets are made FIXED for the detailed
    routing. Insert after `FABulous.ClockFirstRouting`, which routes these nets. Needs
    FABULOUS_DRT_REPAIR_ROUTING_LAYERS (drt_routing_layers.tcl), otherwise the detailed
    routing reroutes the nets with single cuts.
    """

    id = "FABulous.ClockViaArray"
    name = "Clock Via Arrays"

    config_vars = [
        Variable(
            "FABULOUS_CLOCK_VIA_ARRAY_PORTS",
            list[str] | None,
            "Ports whose nets get the via arrays (required when the step runs); "
            "FABulous.ClockFirstRouting must route them (FABULOUS_CLOCK_FIRST_PORTS).",
            default=None,
        ),
        Variable(
            "FABULOUS_CLOCK_VIA_ARRAY_CUTS",
            int,
            "Cuts per via, in a column.",
            default=2,
        ),
        Variable(
            "FABULOUS_CLOCK_VIA_ARRAY_WIDEN",
            list[str],
            "Layers on which the nets' wires are patched to the widest via array pad "
            "on that layer.",
            default=[],
        ),
        Variable(
            "FABULOUS_CLOCK_VIA_ARRAY_SWEEP",
            list[str],
            "Layers on which each wire segment of the nets is drawn as the largest "
            "via array pad on that layer swept along it (a jog between two cut "
            "columns gets the column's length as width). Not a "
            "FABULOUS_CLOCK_VIA_ARRAY_WIDEN layer.",
            default=[],
        ),
        Variable(
            "FABULOUS_CLOCK_VIA_ARRAY_HULL",
            list[str],
            "Layers on which each net's via pads and wires are joined into their "
            "bounding box: a via column that sits above the one below it (offset "
            "along the column) then feeds all its cuts over the full width, not its "
            "far cuts through the narrow column alone.",
            default=[],
        ),
        *_DRT_WRAPPER_VARS,
    ]

    def get_script_path(self) -> str:
        """Get the path to the via array script."""
        return _script("clock_via_array.py")

    def get_command(self) -> list[str]:
        """Pass ports, cut count and the widen, sweep and hull layers to the script."""
        ports = self.config["FABULOUS_CLOCK_VIA_ARRAY_PORTS"]
        if not ports:
            raise ValueError(f"{self.id}: FABULOUS_CLOCK_VIA_ARRAY_PORTS is not set")
        if not self.config["FABULOUS_DRT_REPAIR_ROUTING_LAYERS"]:
            raise ValueError(
                f"{self.id}: set FABULOUS_DRT_REPAIR_ROUTING_LAYERS, else the detailed "
                "routing does not keep the nets FIXED and replaces the arrays with "
                "single cuts"
            )
        args = ["--cuts", str(self.config["FABULOUS_CLOCK_VIA_ARRAY_CUTS"])]
        for port in ports:
            args += ["--port", port]
        for layer in self.config["FABULOUS_CLOCK_VIA_ARRAY_WIDEN"]:
            args += ["--widen", layer]
        for layer in self.config["FABULOUS_CLOCK_VIA_ARRAY_SWEEP"]:
            args += ["--sweep", layer]
        for layer in self.config["FABULOUS_CLOCK_VIA_ARRAY_HULL"]:
            args += ["--hull", layer]
        return super().get_command() + args


@Step.factory.register()
class FABulousClockStripCheck(OpenROADStep):
    """Check the clock strips after the final routing (fishbone clock).

    Every clock-port net whose two outermost pins share a layer and a centre y must run
    on that layer from pin to pin on one straight line; wiring on that layer off the
    line (a jog or a stub) and lower-layer wiring in series with the strip are reported
    and, with FABULOUS_CLOCK_STRIP_CHECK_FAIL, fail the step. Insert after the detailed
    routing.
    """

    id = "FABulous.ClockStripCheck"
    name = "Clock Strip Check"

    config_vars = OpenROADStep.config_vars + [
        Variable(
            "FABULOUS_CLOCK_STRIP_CHECK_FAIL",
            bool,
            "Fail the step if a strip is not continuous on its layer.",
            default=True,
        ),
        Variable(
            "FABULOUS_CLOCK_STRIP_MAX_GAP",
            Decimal,
            "Longest allowed gap (um) of the strip on its layer; shorter gaps only "
            "warn. Default 0: even a short dip to a lower layer puts two via stacks "
            "in series with the strip.",
            default=Decimal(0),
        ),
    ]

    def get_script_path(self) -> str:
        """Get the path to the strip check script."""
        return _script("clock_strip_final_check.tcl")

    def prepare_env(self, env: dict, state: object) -> dict:
        """Pass the clock ports to the script."""
        env = super().prepare_env(env, state)
        env["FABULOUS_CLOCK_PORTS"] = " ".join(_clock_ports(self.config))
        return env


@Step.factory.register()
class FABulousClockPassThrough(OdbpyStep):
    """Remove the clock pass buffer so UserCLK and UserCLKo are one feed-through net.

    Fishbone clock: one driver per row feeds a strip that runs unbuffered through the
    row; the leaf buffers of each tile tap it. Physical only (the RTL clk_buf stays; its
    simulation model is a wire). Insert after `FABulous.ClockPinLayer`, before
    placement.
    """

    id = "FABulous.ClockPassThrough"
    name = "Clock Pass-Through"

    config_vars = [
        Variable(
            "FABULOUS_CLOCK_PASS_PATTERNS",
            list[str],
            "Instance name globs of the clock pass buffers to remove.",
            default=["*clk_pass_buf*"],
        ),
        Variable(
            "FABULOUS_CLOCK_PASS_OUTPUTS",
            list[str] | None,
            "Output port globs of the clock feed-throughs: find their pass buffers by "
            "connectivity instead of FABULOUS_CLOCK_PASS_PATTERNS (netlists without "
            "PDK clock cells, where synthesis buffers the feed-through with anonymous "
            "cells).",
        ),
        Variable(
            "FABULOUS_CLOCK_PASS_CELL",
            str | None,
            "Swap the pass buffers for this cell instead of removing them (UserCLKo "
            "pin without load, far from the strip).",
        ),
    ]

    def get_script_path(self) -> str:
        """Get the path to the pass-through script."""
        return _script("clock_pass_through.py")

    def get_command(self) -> list[str]:
        """Pass the pass-buffer selection and the replacement cell to the script."""
        args = []
        outputs = self.config["FABULOUS_CLOCK_PASS_OUTPUTS"]
        if outputs is not None:
            for glob in outputs:
                args += ["--outputs", glob]
        else:
            for pattern in self.config["FABULOUS_CLOCK_PASS_PATTERNS"]:
                args += ["--pattern", pattern]
        if self.config["FABULOUS_CLOCK_PASS_CELL"]:
            args += ["--replace-with", self.config["FABULOUS_CLOCK_PASS_CELL"]]
        return super().get_command() + args


@Step.factory.register()
class FABulousPortDiodesAtPins(OdbpyStep):
    """Give every output port net exactly one diode, placed and fixed at the pin.

    Replacement for `FABulous.DiodesOnPorts`, which puts one diode per instance pin of
    a port net. In abutted tiles the neighbour's metal can only join a net through the
    pin, so one diode at the pin protects the boundary net however many tiles are
    stitched; the tile's own antenna repair covers the gates inside. The clock ports
    (CLOCK_PORT) get none.
    """

    id = "FABulous.PortDiodesAtPins"
    name = "Port Diodes at Pins"

    config_vars = [
        Variable(
            "FABULOUS_FIX_DIODE_MAX_ROWS",
            int,
            "Rows searched away from the pin row (W/E pins) or the edge row (N/S "
            "pins).",
            default=4,
        ),
        Variable(
            "FABULOUS_PORT_DIODE_PORTS",
            str,
            "Port directions that get a diode: out, in or both.",
            default="out",
        ),
    ]

    def get_script_path(self) -> str:
        """Get the path to the diode script."""
        return _script("fix_port_diodes.py")

    def get_command(self) -> list[str]:
        """Pass the diode cell, directions and the clock ports to the script."""
        cell, pin = self.config["DIODE_CELL"].split("/")
        args = [
            "--diode-cell",
            cell,
            "--diode-pin",
            pin,
            "--max-rows",
            str(self.config["FABULOUS_FIX_DIODE_MAX_ROWS"]),
            "--create-for",
            self.config["FABULOUS_PORT_DIODE_PORTS"],
        ]
        for port in _clock_ports(self.config):
            args += ["--skip-port", port]
        return super().get_command() + args


@Step.factory.register()
class FABulousLoadCells(OdbpyStep):
    """Add load cells after global placement.

    A load cell has its input on a net and its output on a net of its own, unconnected.
    It adds input capacitance at a node, e.g. on a strobe wire against crosstalk (one
    cell at each latch) or at a clock row driver whose strip is shorter than the others.
    The cells are DONT_TOUCH. Insert after `Odb.ManualGlobalPlacement` (or a step that
    follows it), before detailed placement.
    """

    id = "FABulous.LoadCells"
    name = "Load Cells"

    config_vars = [
        Variable(
            "FABULOUS_LOAD_CELLS",
            list[str],
            "Load cells as NET|SINKS|MASTER|COUNT: COUNT 'sink' puts one cell at "
            "every sink matching the glob SINKS ('instance/pin'), a number puts that "
            "many at the net's driver.",
            default=[],
        ),
    ]

    def get_script_path(self) -> str:
        """Get the path to the load cell script."""
        return _script("load_cells.py")

    def get_command(self) -> list[str]:
        """Pass the load cell specs to the script."""
        args = []
        for spec in self.config["FABULOUS_LOAD_CELLS"]:
            args += ["--spec", spec]
        return super().get_command() + args


@Step.factory.register()
class FABulousClockNetDiode(OdbpyStep):
    """Give every clock port net exactly one antenna diode (placed by global placement).

    The tile-level antenna check sees no driver on the clock input net (the driver is
    the neighbouring tile's pass buffer), so a long spine on a top metal layer violates
    and the antenna repair inserts several diodes and re-routes the clock. Insert after
    the port diode step, which removes diodes from the clock port nets.
    """

    id = "FABulous.ClockNetDiode"
    name = "Clock Net Diode"

    def get_script_path(self) -> str:
        """Get the path to the clock diode script."""
        return _script("clock_net_diode.py")

    def get_command(self) -> list[str]:
        """Pass the diode cell and the clock ports to the script."""
        cell, pin = self.config["DIODE_CELL"].split("/")
        args = ["--diode-cell", cell, "--diode-pin", pin]
        for port in _clock_ports(self.config):
            args += ["--clock-port", port]
        return super().get_command() + args


# DESIGN_REPAIR_* settings the targeted repair script reads, as LibreLane declares them
_TARGETED_REPAIR_DESIGN_VARS = [
    v
    for v in RepairDesignPostGPL.config_vars
    if v.name
    in {
        "DESIGN_REPAIR_BUFFER_INPUT_PORTS",
        "DESIGN_REPAIR_BUFFER_OUTPUT_PORTS",
        "DESIGN_REPAIR_REMOVE_BUFFERS",
        "DESIGN_REPAIR_TIE_FANOUT",
        "DESIGN_REPAIR_TIE_SEPARATION",
        "DESIGN_REPAIR_MAX_SLEW_PCT",
        "DESIGN_REPAIR_MAX_CAP_PCT",
    }
]


@Step.factory.register()
class FABulousTargetedRepair(ResizerStep):
    """Repair slew and fanout of selected nets after global placement.

    An alternative to `OpenROAD.RepairDesignPostGPL` for tiles where `repair_design`
    changes too much: it cannot be limited to selected nets and buffers every net
    above the liberty `default_max_fanout`. This step selects the nets whose driver
    slew exceeds `FABULOUS_TARGETED_REPAIR_SLEW_LIMIT` (by default
    `MAX_TRANSITION_CONSTRAINT` less `DESIGN_REPAIR_MAX_SLEW_PCT`), or whose fanout
    exceeds `FABULOUS_TARGETED_REPAIR_MAX_FANOUT`. It never touches
    `RSZ_DONT_TOUCH_RX` matches, nets without a driving cell pin and drivers in
    `FABULOUS_TARGETED_REPAIR_SKIP_CELLS`. Each selected driver is swapped by
    `FABULOUS_TARGETED_REPAIR_UPSIZE`, or else gets one
    `FABULOUS_TARGETED_REPAIR_BUFFER` after it; nets matching
    `FABULOUS_TARGETED_REPAIR_BUFFER_NETS_RX` always get the buffer. Placement is
    legalised afterwards.
    """

    id = "FABulous.TargetedRepair"
    name = "Targeted Repair (Post-Global Placement)"

    config_vars = (
        ResizerStep.config_vars
        + _TARGETED_REPAIR_DESIGN_VARS
        + [
            Variable(
                "FABULOUS_TARGETED_REPAIR_MAX_FANOUT",
                Optional[int],  # noqa: UP045 librelane issue
                "Nets with more sinks (cell inputs and output ports) are repaired. "
                "Required when the step runs.",
                default=None,
            ),
            Variable(
                "FABULOUS_TARGETED_REPAIR_UPSIZE",
                Optional[dict[str, str]],  # noqa: UP045 librelane issue
                "Driver cell to its stronger, pin-compatible replacement. Drivers "
                "without an entry get a buffer instead. Required when the step runs.",
                default=None,
            ),
            Variable(
                "FABULOUS_TARGETED_REPAIR_BUFFER",
                Optional[str],  # noqa: UP045 librelane issue
                "Buffer inserted after drivers without an upsize entry, as "
                "`cell/input_pin/output_pin`. Required when the step runs.",
                default=None,
            ),
            Variable(
                "FABULOUS_TARGETED_REPAIR_SKIP_CELLS",
                list[str],
                "Glob patterns of driver cells that are never repaired (for example "
                "configuration latches or cells that are already strong).",
                default=[],
            ),
            Variable(
                "FABULOUS_TARGETED_REPAIR_SLEW_LIMIT",
                Optional[Decimal],  # noqa: UP045 librelane issue
                "Driver slew above which a net is repaired. Unset: "
                "`MAX_TRANSITION_CONSTRAINT` less `DESIGN_REPAIR_MAX_SLEW_PCT`. Set it "
                "lower where the placement or global-route estimate falls short of the "
                "routed slew.",
                default=None,
                units="ns",
            ),
            Variable(
                "FABULOUS_TARGETED_REPAIR_USE_REPAIR_DESIGN",
                bool,
                "Repair with OpenROAD `repair_design` instead of the upsize table and "
                "the single buffer: it also splits high-fanout nets. Every net the "
                "filters let through can be repaired, all others are dont-touch, and "
                "the slew target is `FABULOUS_TARGETED_REPAIR_SLEW_LIMIT`.",
                default=False,
            ),
            Variable(
                "FABULOUS_TARGETED_REPAIR_BUFFER_NETS_RX",
                Optional[str],  # noqa: UP045 librelane issue
                "Regular expression of net names that are repaired with a buffer, "
                "never by upsizing: long wires a stronger driver cell cannot fix.",
                default=None,
            ),
        ]
    )

    def get_script_path(self) -> str:
        """Get the path to the targeted repair script."""
        return _script("targeted_repair.tcl")

    def prepare_env(self, env: dict, state: object) -> dict:
        """Pass the fanout limit, upsize table, buffer and skipped cells on."""
        env = super().prepare_env(env, state)
        for name in (
            "FABULOUS_TARGETED_REPAIR_MAX_FANOUT",
            "FABULOUS_TARGETED_REPAIR_UPSIZE",
            "FABULOUS_TARGETED_REPAIR_BUFFER",
        ):
            if self.config[name] is None:
                raise ValueError(f"{self.id}: {name} is not set")
        env["FABULOUS_TARGETED_REPAIR_MAX_FANOUT"] = str(
            self.config["FABULOUS_TARGETED_REPAIR_MAX_FANOUT"]
        )
        env["FABULOUS_TARGETED_REPAIR_UPSIZE"] = " ".join(
            f"{cell} {stronger}"
            for cell, stronger in self.config["FABULOUS_TARGETED_REPAIR_UPSIZE"].items()
        )
        env["FABULOUS_TARGETED_REPAIR_BUFFER"] = self.config[
            "FABULOUS_TARGETED_REPAIR_BUFFER"
        ]
        env["FABULOUS_TARGETED_REPAIR_SKIP_CELLS"] = " ".join(
            self.config["FABULOUS_TARGETED_REPAIR_SKIP_CELLS"]
        )
        env["FABULOUS_TARGETED_REPAIR_USE_REPAIR_DESIGN"] = (
            "1" if self.config["FABULOUS_TARGETED_REPAIR_USE_REPAIR_DESIGN"] else "0"
        )
        for name in (
            "FABULOUS_TARGETED_REPAIR_SLEW_LIMIT",
            "FABULOUS_TARGETED_REPAIR_BUFFER_NETS_RX",
        ):
            if self.config[name] is not None:
                env[name] = str(self.config[name])
        return env


@Step.factory.register()
class FABulousTargetedRepairPostGRT(FABulousTargetedRepair):
    """Repair slew of selected nets after global routing.

    Same repair as `FABulous.TargetedRepair`, but nets are selected by slew only and
    the driver slews come from global-route parasitics, so nets that only become long
    once routed are selected too. The fanout rule already ran after placement. Global
    routing is rerun before the estimate and after legalisation, as
    `OpenROAD.RepairDesignPostGRT` does.
    """

    id = "FABulous.TargetedRepairPostGRT"
    name = "Targeted Repair (Post-Global Routing)"

    config_vars = (
        FABulousTargetedRepair.config_vars
        + [
            v
            for v in GlobalRouting.config_vars
            if v.name not in {w.name for w in FABulousTargetedRepair.config_vars}
        ]
        + [
            Variable(
                "FABULOUS_TARGETED_REPAIR_GRT_SLEW_LIMIT",
                Optional[Decimal],  # noqa: UP045 librelane issue
                "Driver slew above which a net is repaired after global routing. "
                "Unset: `FABULOUS_TARGETED_REPAIR_SLEW_LIMIT`. The global-route "
                "estimate is closer to the routed slew than the placement estimate, "
                "so it can be set higher.",
                default=None,
                units="ns",
            ),
        ]
    )

    def prepare_env(self, env: dict, state: object) -> dict:
        """Select the global-route parasitics and slew limit in the shared script."""
        env = super().prepare_env(env, state)
        env["FABULOUS_TARGETED_REPAIR_AFTER_GRT"] = "1"
        if self.config["FABULOUS_TARGETED_REPAIR_GRT_SLEW_LIMIT"] is not None:
            env["FABULOUS_TARGETED_REPAIR_SLEW_LIMIT"] = str(
                self.config["FABULOUS_TARGETED_REPAIR_GRT_SLEW_LIMIT"]
            )
        return env


@Step.factory.register()
class FABulousTargetedRepairPrePlace(FABulousTargetedRepair):
    """Repair fanout of the filtered nets before global placement.

    Same filters as `FABulous.TargetedRepair`, always repaired through repair_design
    (whatever FABULOUS_TARGETED_REPAIR_USE_REPAIR_DESIGN says), on the unplaced netlist:
    without wires only the fanout and pin-load limits act, and the global placer places
    the load-splitting buffers with the rest of the design instead of legalisation
    squeezing them in next to their drivers. Slew repair stays with the placed and
    routed variants, which may use the upsize table.
    """

    id = "FABulous.TargetedRepairPrePlace"
    name = "Targeted Repair (Pre-Placement)"

    def prepare_env(self, env: dict, state: object) -> dict:
        """Select the unplaced mode in the shared script."""
        env = super().prepare_env(env, state)
        env["FABULOUS_TARGETED_REPAIR_BEFORE_PLACEMENT"] = "1"
        return env


@Step.factory.register()
class FABulousTargetedRepairFanout(FABulousTargetedRepair):
    """Repair fanout of the filtered nets after global placement, nothing else.

    Same filters as `FABulous.TargetedRepair`, always repaired through repair_design,
    but only nets over `FABULOUS_TARGETED_REPAIR_MAX_FANOUT` may change. On the placed
    netlist repair_design groups the loads by location, so the buffer trees stay short
    (before placement it cannot). Slew repair follows in a placed or routed variant.
    """

    id = "FABulous.TargetedRepairFanout"
    name = "Targeted Repair (Fanout, Post-Global Placement)"

    def prepare_env(self, env: dict, state: object) -> dict:
        """Select the fanout-only mode in the shared script."""
        env = super().prepare_env(env, state)
        env["FABULOUS_TARGETED_REPAIR_FANOUT_ONLY"] = "1"
        return env
