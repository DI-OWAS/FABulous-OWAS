"""Tests for the FABulous.FabricTimingModel step helpers and guards."""

import gzip
import json
import re
from decimal import Decimal
from pathlib import Path

import pytest
from fabric_timing.tiles.tile_assembly import Tile
from librelane.common import GenericDict
from librelane.config.variable import Macro
from librelane.state.design_format import DesignFormat
from librelane.state.state import State
from librelane.steps.step import StepError
from pytest_mock import MockerFixture

from fabulous.fabric_generator.gds_generator.flows.fabric_macro_flow import (
    FABulousFabricMacroFlow,
)
from fabulous.fabric_generator.gds_generator.steps.fabric_timing_model import (
    FabricTimingModel,
    endpoint_tile_types,
    routed_signal_nets,
    row_order,
    sta_version,
)
from fabulous.fabric_generator.gds_generator.steps.registered_pins import (
    filter_registered_pins,
)

STA_VERSION = "3.1.0"

DEF_TEXT = """VERSION 5.8 ;
SPECIALNETS 1 ;
- VPWR ( * VPWR ) + ROUTED Metal5 2000 ( 0 0 ) ( 100 0 ) ;
END SPECIALNETS
NETS 3 ;
- abutted ( Tile_X0Y0 E1 ) ( Tile_X1Y0 W1 ) + USE SIGNAL ;
- routed ( PIN UserCLK ) ( Tile_X0Y1 UserCLK )
  + ROUTED Metal2 ( 0 0 ) ( 0 10 ) ;
- fixed ( Tile_X0Y0 S1 ) ( Tile_X0Y1 N1 ) + FIXED Metal3 ( 0 0 ) ( 5 0 )
  NEW Metal3 ( 5 0 ) ( 5 5 ) ;
END NETS
END DESIGN
"""
ROUTED_NETS = 2


def _sta(path: Path, version: str, returncode: int = 0) -> Path:
    """Write a stand-in OpenSTA that prints `version` for `-version`."""
    path.write_text(f"#!/bin/sh\necho {version}\nexit {returncode}\n")
    path.chmod(0o755)
    return path


def _step(mocker: MockerFixture, tmp_path: Path, **config: object) -> FabricTimingModel:
    """Create the step without LibreLane's initializer."""
    step = FabricTimingModel.__new__(FabricTimingModel)
    step.config = {
        "FABRIC_TIMING_STA": _sta(tmp_path / "sta", STA_VERSION),
        "FABRIC_TIMING_STA_VERSION": STA_VERSION,
        "FABRIC_TIMING_VIEWS": {"typ": "nom_typ_1p20V_25C"},
        "FABRIC_TIMING_REGISTER": "dff",
        "FABRIC_TIMING_TOP_SPEF": None,
        "FABRIC_TIMING_TILE_RC": "nom",
        "MACROS": {},
        "FABRIC_TIMING_REGISTERED_PINS": None,
        "FABRIC_TIMING_REGISTERED_PIN_COUNT": None,
        **config,
    }
    step.toolbox = mocker.MagicMock()
    return step


def _state(tmp_path: Path, def_text: str = DEF_TEXT) -> dict:
    """Return a state with a fabric netlist and DEF."""
    (tmp_path / "eFPGA.def").write_text(def_text)
    (tmp_path / "eFPGA.nl.v").write_text("module eFPGA; endmodule\n")
    return {
        DesignFormat.NETLIST: tmp_path / "eFPGA.nl.v",
        DesignFormat.DEF: tmp_path / "eFPGA.def",
    }


def test_routed_signal_nets_counts_wired_nets_only(tmp_path: Path) -> None:
    """Routed and fixed signal nets count, abutted and special nets do not."""
    (tmp_path / "top.def").write_text(DEF_TEXT)
    assert routed_signal_nets(tmp_path / "top.def") == ROUTED_NETS


def test_row_order_sorts_by_row_index() -> None:
    """Per-row clock pins sort by their numeric row, other names first."""
    pins = ["Tile_X0Y10_UserCLK", "Tile_X0Y2_UserCLK", "UserCLK"]
    assert sorted(pins, key=row_order) == [
        "UserCLK",
        "Tile_X0Y2_UserCLK",
        "Tile_X0Y10_UserCLK",
    ]


@pytest.mark.parametrize(
    ("register_clocks", "expected_types", "expected_deviations"),
    [
        (
            {"Tile_X1Y1__ff0": "clk1", "Tile_X1Y2__ff0": "clk2"},
            ["LUT"],
            {},
        ),
        (
            {"Tile_X1Y1__ff0": "clk1", "Tile_X0Y2__ff0": "clk2"},
            ["IO", "LUT"],
            {"clk2": ["IO"]},
        ),
    ],
)
def test_endpoint_tile_types_extends_domains_without_eligible_registers(
    register_clocks: dict[str, str],
    expected_types: list[str],
    expected_deviations: dict[str, list[str]],
) -> None:
    """A clock domain without an eligible register adds its register tile types."""
    tile_types = {"Tile_X1Y1": "LUT", "Tile_X1Y2": "LUT", "Tile_X0Y2": "IO"}
    assert endpoint_tile_types(
        register_clocks, tile_types, ["clk1", "clk2"], ["LUT"]
    ) == (expected_types, expected_deviations)


def test_sta_version_reads_executable(tmp_path: Path) -> None:
    """The reported version is returned stripped."""
    assert sta_version(_sta(tmp_path / "sta", STA_VERSION)) == STA_VERSION


@pytest.mark.parametrize("missing", [True, False])
def test_sta_version_fails_on_missing_or_failing_executable(
    tmp_path: Path, missing: bool
) -> None:
    """A missing or failing executable stops the step."""
    sta = tmp_path / "sta"
    if not missing:
        _sta(sta, STA_VERSION, returncode=1)
    with pytest.raises(StepError, match="does not exist" if missing else "failed"):
        sta_version(sta)


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"FABRIC_TIMING_STA_VERSION": "2.7.0"}, "expected 2.7.0"),
        ({"FABRIC_TIMING_VIEWS": None}, "Set FABRIC_TIMING_VIEWS"),
        ({"FABRIC_TIMING_REGISTER": None}, "Set FABRIC_TIMING_REGISTER to"),
        ({"FABRIC_TIMING_REGISTERED_PINS": "R_.*"}, "together"),
        ({"FABRIC_TIMING_REGISTERED_PIN_COUNT": 1}, "together"),
    ],
)
def test_run_rejects_incomplete_config(
    mocker: MockerFixture, tmp_path: Path, config: dict, message: str
) -> None:
    """Missing settings or another OpenSTA version stop the step before any work."""
    step = _step(mocker, tmp_path, **config)
    with pytest.raises(StepError, match=message):
        step.run(_state(tmp_path))


def test_run_without_sta_needs_nix_sta_on_path(
    mocker: MockerFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without FABRIC_TIMING_STA the step stops unless `fab-sta` is on PATH."""
    monkeypatch.setenv("PATH", str(tmp_path))
    step = _step(mocker, tmp_path, FABRIC_TIMING_STA=None)
    with pytest.raises(StepError, match="fab-sta is not on PATH"):
        step.run(_state(tmp_path))


def test_run_without_sta_uses_nix_sta(
    mocker: MockerFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without FABRIC_TIMING_STA the step checks the version of `fab-sta` on PATH."""
    _sta(tmp_path / "fab-sta", "2.7.0")
    monkeypatch.setenv("PATH", str(tmp_path))
    step = _step(mocker, tmp_path, FABRIC_TIMING_STA=None)
    message = re.escape(f"{tmp_path / 'fab-sta'} reports version 2.7.0")
    with pytest.raises(StepError, match=message):
        step.run(_state(tmp_path))


def test_run_rejects_routed_top_without_top_spef(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    """A routed stitched top without a top SPEF would be modelled with ideal wires."""
    step = _step(mocker, tmp_path)
    tiles = mocker.patch.object(FabricTimingModel, "tile_views")
    with pytest.raises(StepError, match=f"{ROUTED_NETS} routed signal nets"):
        step.run(_state(tmp_path))
    tiles.assert_not_called()


@pytest.mark.parametrize(("netlists", "spefs"), [(0, 1), (1, 0), (2, 1), (1, 2)])
def test_tiles_need_one_netlist_and_one_spef(
    mocker: MockerFixture, tmp_path: Path, netlists: int, spefs: int
) -> None:
    """Each tile macro needs exactly one netlist and one SPEF of the tile RC corner."""
    macro = Macro(
        gds=[tmp_path / "t.gds"],
        lef=[tmp_path / "t.lef"],
        nl=[tmp_path / f"t{i}.nl.v" for i in range(netlists)],
        spef={"nom": [tmp_path / f"t{i}.spef" for i in range(spefs)]},
    )
    step = _step(mocker, tmp_path, MACROS={"LUT": macro})
    with pytest.raises(StepError, match="needs one netlist and one 'nom' SPEF"):
        step.tile_views()


def test_tiles_map_macro_views(mocker: MockerFixture, tmp_path: Path) -> None:
    """A tile macro maps to its netlist and SPEF."""
    macro = Macro(
        gds=[tmp_path / "t.gds"],
        lef=[tmp_path / "t.lef"],
        nl=[tmp_path / "t.nl.v"],
        spef={"nom": [tmp_path / "t.spef"]},
    )
    tile = _step(mocker, tmp_path, MACROS={"LUT": macro}).tile_views()["LUT"]
    assert (tile.netlist, tile.spef) == (tmp_path / "t.nl.v", tmp_path / "t.spef")


def test_fabric_flow_runs_the_step_only_when_enabled() -> None:
    """The stitch flow contains the step, gated by `RUN_FABRIC_TIMING_MODEL` (off)."""
    assert FabricTimingModel in FABulousFabricMacroFlow.Steps
    gate = FABulousFabricMacroFlow.gating_config_vars[FabricTimingModel.id]
    assert gate == ["RUN_FABRIC_TIMING_MODEL"]
    run_var = next(
        v
        for v in FABulousFabricMacroFlow.config_vars
        if v.name == "RUN_FABRIC_TIMING_MODEL"
    )
    assert run_var.default is False


def test_build_project_with_explicit_tiles(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    """Explicit tile views carry no discovery options; numbers become plain floats."""
    step = _step(
        mocker,
        tmp_path,
        DESIGN_NAME="eFPGA",
        VDD_PIN="VPWR",
        GND_PIN="VGND",
        FABRIC_TIMING_IGNORED_CELLS=["latch"],
        FABRIC_TIMING_REGISTER_TIES={"RESET_B": 1},
        FABRIC_TIMING_PATHS_PER_PIN=2,
        FABRIC_TIMING_EXCLUDE_CAPTURE_NETS=[],
        FABRIC_TIMING_MARGINS={"typ": Decimal("0.025")},
        FABRIC_TIMING_CLOCK_TREE=True,
        FABRIC_TIMING_GRID={"clock": [Decimal(0), Decimal("0.5")]},
        FABRIC_TIMING_MAX_TRANSITION=Decimal("0.8"),
    )
    interface = {
        "clocks": ["UserCLK"],
        "forwarded": {},
        "static": ["FrameData[0]"],
        "endpoint_types": ["LUT"],
    }
    tiles = {"LUT": Tile(tmp_path / "LUT.nl.v", tmp_path / "LUT.nom.spef")}
    project = step.build_project(
        tmp_path / "eFPGA.nl.v", tiles, interface, {"typ": [tmp_path / "cells.lib"]}
    )

    fabric = project["fabric"]
    assert not {"tile_dir", "tile_rc", "require_tile_spef", "spef"} & set(fabric)
    assert fabric["tiles"] == {
        "LUT": {
            "netlist": str(tmp_path / "LUT.nl.v"),
            "spef": str(tmp_path / "LUT.nom.spef"),
        }
    }
    assert fabric["power"] == ["VPWR", "VGND"]
    assert project["sampling"]["endpoints"]["eligible_tile_types"] == ["LUT"]
    assert project["corners"]["typ"]["margin_ns"] == pytest.approx(0.025)
    assert project["grid"] == {"clock": [0.0, 0.5]}
    assert project["max_transition_ns"] == pytest.approx(0.8)
    json.dumps(project)


def test_extra_libs_accept_resolved_dir_paths(tmp_path: Path) -> None:
    """Each `dir::` entry resolves to a list, so a corner holds a list of lists."""
    libs = [tmp_path / "a.lib", tmp_path / "b.lib"]
    for lib in libs:
        lib.touch()
    variable = next(
        v for v in FabricTimingModel.config_vars if v.name == "FABRIC_TIMING_EXTRA_LIBS"
    )
    config = GenericDict(
        {"FABRIC_TIMING_EXTRA_LIBS": {"nom_typ": [[str(lib)] for lib in libs]}}
    )

    _, value = variable.compile(config, warning_list_ref=[])

    assert value == {"nom_typ": [str(lib) for lib in libs]}


def test_run_publishes_views_a_state_accepts(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    """The per-corner lib and SDC views pass LibreLane's state validation."""
    views = {"typ": "nom_typ_1p20V_25C", "fast": "nom_fast_1p32V_m40C"}
    step = _step(
        mocker,
        tmp_path,
        FABRIC_TIMING_VIEWS=views,
        FABRIC_TIMING_JOBS=1,
        DESIGN_NAME="eFPGA",
    )
    step.step_dir = str(tmp_path)
    mocker.patch.object(FabricTimingModel, "tile_views", return_value={})
    mocker.patch.object(FabricTimingModel, "_libraries", return_value=[])
    mocker.patch.object(
        FabricTimingModel,
        "_discover",
        return_value={
            "clocks": ["UserCLK"],
            "static": [],
            "forwarded": {},
            "registers": 1,
            "deviations": [],
        },
    )
    mocker.patch.object(FabricTimingModel, "build_project", return_value={})

    def release(cmd: list, **_kwargs: object) -> None:
        out = Path(cmd[cmd.index("-o") + 1])
        for view in views:
            (out / view).mkdir(parents=True)
            for ext in ("lib", "sdc"):
                (out / view / f"eFPGA_interface.{ext}").write_text(ext)

    step.run_subprocess = release
    views_update, _ = step.run(State(_state(tmp_path, "NETS 0 ;\nEND NETS\n")))

    State(views_update).validate()
    assert set(views_update[DesignFormat.LIB]) == set(views.values())


CLK0 = "Tile_X0Y0_UserCLK"
CLK1 = "Tile_X0Y1_UserCLK"
CLOCK_PATTERN = r"Tile_X0Y\d+_UserCLK"
REGISTERED = r"Tile_X\d+Y\d+_R_\w+"
REGISTERED_PIN = "Tile_X1Y0_R_O0"
OTHER_PIN = "Tile_X1Y0_D0"


def _timing(clock: str, delay: str) -> str:
    """Return one Liberty timing group related to `clock`."""
    return f"""            timing () {{
                related_pin : "{clock}";
                timing_type : rising_edge;
                cell_rise (interface_delay) {{
                    values ("{delay}");
                }}
            }}
"""


def _lib(pins: dict[str, list[str]]) -> str:
    """Return a Liberty cell with a timing group per listed clock of each pin."""
    text = "library (eFPGA_interface) {\n    cell (eFPGA) {\n"
    for pin, clocks in pins.items():
        text += f'        pin ("{pin}") {{\n            direction : output;\n'
        for clock in clocks:
            text += _timing(clock, f"{pin}-{clock}")
        text += "        }\n"
    return text + "    }\n}\n"


SDC_HEAD = """# minimum clock-to-pin delays
apply {{inst} {
    foreach {src pin rise_ns fall_ns} {
"""
SDC_TAIL = """
    } {
        set_assigned_delay -cell -min -from $src -to $pin $rise_ns
    }
}} $FABRIC_INSTANCE
"""
RELEASE_LIB = _lib({REGISTERED_PIN: [CLK0, CLK1], OTHER_PIN: [CLK0, CLK1]})
RELEASE_SDC = (
    SDC_HEAD
    + f"        {CLK0} {REGISTERED_PIN} 1.0 1.1    {CLK1} {REGISTERED_PIN} 2.0 2.1\n"
    + f"        {CLK0} {OTHER_PIN} 3.0 3.1    {CLK1} {OTHER_PIN} 4.0 4.1"
    + SDC_TAIL
)
FILTERED_LIB = _lib({REGISTERED_PIN: [CLK0], OTHER_PIN: [CLK0, CLK1]})
FILTERED_SDC = (
    SDC_HEAD
    + f"        {CLK0} {REGISTERED_PIN} 1.0 1.1\n"
    + f"        {CLK0} {OTHER_PIN} 3.0 3.1\n"
    + f"        {CLK1} {OTHER_PIN} 4.0 4.1"
    + SDC_TAIL
)
REGISTER_CLOCKS = {
    "Tile_X1Y0_R__ff0": CLK0,
    "Tile_X1Y0_R__ff1": CLK1,
    "Tile_X1Y0_R__ff2": CLK0,
    "Tile_X2Y1_L__ff0": CLK1,
    "Tile_X2Y1_L__ff1": CLK0,
}


def _route(pin: str, ff: str, *instances: str) -> dict:
    """Return a sampled route from `pin` through `instances` to register `ff`."""
    return {"pin": pin, "ff": ff, "steps": [{"instance": i} for i in instances]}


OWN_ROUTE = _route(REGISTERED_PIN, "Tile_X1Y0_R__ff0", "Tile_X1Y0_R___1_")
ROUTES = [
    OWN_ROUTE,
    _route(REGISTERED_PIN, "Tile_X2Y1_L__ff0", "Tile_X1Y0_R___2_", "Tile_X2Y1_L___3_"),
    _route(OTHER_PIN, "Tile_X1Y0_R__ff1", "Tile_X1Y0_R___4_"),
]


def _filter(routes: list[dict], expected: int = 1) -> object:
    """Run the registered-pin filter on the synthetic release."""
    return filter_registered_pins(
        RELEASE_LIB,
        RELEASE_SDC,
        routes,
        REGISTER_CLOCKS,
        re.compile(REGISTERED),
        re.compile(CLOCK_PATTERN),
        expected,
    )


def test_registered_pin_keeps_only_its_own_flop_clock() -> None:
    """A registered pin keeps the in-tile flop clock; other pins keep every clock."""
    result = _filter(ROUTES)
    assert result.clocks == {REGISTERED_PIN: CLK0}
    assert (result.lib, result.sdc) == (FILTERED_LIB, FILTERED_SDC)
    assert (result.lib_groups_dropped, result.sdc_entries_dropped) == (1, 1)


def test_registered_pin_filter_leaves_other_pins_byte_identical() -> None:
    """The Liberty text of unmatched pins is copied unchanged."""
    other = RELEASE_LIB[RELEASE_LIB.index(f'pin ("{OTHER_PIN}")') :]
    assert _filter(ROUTES).lib.endswith(other)


@pytest.mark.parametrize(
    ("routes", "expected", "message"),
    [
        (ROUTES[1:], 1, "0 clocks with an in-tile flop route"),
        (
            [*ROUTES, _route(REGISTERED_PIN, "Tile_X1Y0_R__ff1", "Tile_X1Y0_R___5_")],
            1,
            "2 clocks with an in-tile flop route",
        ),
        (
            [*ROUTES, _route(REGISTERED_PIN, "Tile_X2Y1_L__ff1", "Tile_X2Y1_L___6_")],
            1,
            f"leaving the tile shares the in-tile flop clock {CLK0}",
        ),
        (
            [
                *ROUTES,
                _route(REGISTERED_PIN, "Tile_X1Y0_R__ff2", "Tile_X1Y00_R___7_"),
            ],
            1,
            f"leaving the tile shares the in-tile flop clock {CLK0}",
        ),
        (ROUTES, 2, "1 registered pins with routes, expected 2"),
    ],
)
def test_registered_pin_filter_rejects_ambiguous_flops(
    routes: list[dict], expected: int, message: str
) -> None:
    """No, two or a shared in-tile flop clock, or a count mismatch stop the filter."""
    with pytest.raises(ValueError, match=message):
        _filter(routes, expected)


def _release_step(
    mocker: MockerFixture, tmp_path: Path, **config: object
) -> FabricTimingModel:
    """Return a step whose `fabric_timing` run writes the synthetic release."""
    step = _step(
        mocker,
        tmp_path,
        FABRIC_TIMING_JOBS=1,
        FABRIC_TIMING_CLOCK_PATTERN=CLOCK_PATTERN,
        DESIGN_NAME="eFPGA",
        **config,
    )
    step.step_dir = str(tmp_path)
    mocker.patch.object(FabricTimingModel, "tile_views", return_value={})
    mocker.patch.object(FabricTimingModel, "_libraries", return_value=[])
    mocker.patch.object(
        FabricTimingModel,
        "_discover",
        return_value={
            "clocks": [CLK0, CLK1],
            "static": [],
            "forwarded": {},
            "registers": len(REGISTER_CLOCKS),
            "deviations": [],
        },
    )
    mocker.patch.object(FabricTimingModel, "build_project", return_value={})

    def release(cmd: list, **_kwargs: object) -> None:
        out = Path(cmd[cmd.index("-o") + 1])
        (out / "typ").mkdir(parents=True)
        (out / "typ" / "eFPGA_interface.lib").write_text(RELEASE_LIB)
        (out / "typ" / "eFPGA_interface.sdc").write_text(RELEASE_SDC)
        reports = out / "reports" / "typ"
        reports.mkdir(parents=True)
        with gzip.open(reports / "route_paths.json.gz", "wt") as fp:
            json.dump(ROUTES, fp)
        with gzip.open(reports / "selection.json.gz", "wt") as fp:
            json.dump({"register_clocks": REGISTER_CLOCKS}, fp)

    step.run_subprocess = release
    return step


def test_run_without_registered_pins_publishes_the_release(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    """Without the option the published views are the release views."""
    step = _release_step(mocker, tmp_path)
    views_update, metrics = step.run(State(_state(tmp_path, "NETS 0 ;\nEND NETS\n")))

    corner = "nom_typ_1p20V_25C"
    lib = Path(views_update[DesignFormat.LIB][corner])
    sdc = Path(views_update[DesignFormat.factory.get("fabric_timing_sdc")][corner])
    assert (lib.read_text(), sdc.read_text()) == (RELEASE_LIB, RELEASE_SDC)
    assert not list(tmp_path.glob("*.unfiltered.*"))
    assert not [m for m in metrics if "registered" in m]


def test_run_with_registered_pins_publishes_the_filtered_model(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    """The option publishes the filtered views and keeps the release views."""
    step = _release_step(
        mocker,
        tmp_path,
        FABRIC_TIMING_REGISTERED_PINS=REGISTERED,
        FABRIC_TIMING_REGISTERED_PIN_COUNT=1,
    )
    views_update, metrics = step.run(State(_state(tmp_path, "NETS 0 ;\nEND NETS\n")))

    State(views_update).validate()
    corner = "nom_typ_1p20V_25C"
    lib = Path(views_update[DesignFormat.LIB][corner])
    sdc = Path(views_update[DesignFormat.factory.get("fabric_timing_sdc")][corner])
    assert (lib.name, sdc.name) == (
        f"eFPGA_interface__{corner}.lib",
        f"eFPGA_interface__{corner}.sdc",
    )
    assert (lib.read_text(), sdc.read_text()) == (FILTERED_LIB, FILTERED_SDC)
    stem = tmp_path / f"eFPGA_interface__{corner}"
    assert Path(f"{stem}.unfiltered.lib").read_text() == RELEASE_LIB
    assert Path(f"{stem}.unfiltered.sdc").read_text() == RELEASE_SDC
    assert json.loads(Path(f"{stem}.registered_clocks.json").read_text()) == {
        REGISTERED_PIN: CLK0
    }
    assert metrics[f"fabric_timing__registered_pins__corner:{corner}"] == 1
    assert (
        metrics[f"fabric_timing__registered_lib_groups_dropped__corner:{corner}"] == 1
    )
    assert (
        metrics[f"fabric_timing__registered_sdc_entries_dropped__corner:{corner}"] == 1
    )


def test_run_stops_on_a_registered_pin_count_mismatch(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    """A filter check failure stops the step and names the corner."""
    step = _release_step(
        mocker,
        tmp_path,
        FABRIC_TIMING_REGISTERED_PINS=REGISTERED,
        FABRIC_TIMING_REGISTERED_PIN_COUNT=2,
    )
    with pytest.raises(StepError, match="nom_typ_1p20V_25C: 1 registered pins"):
        step.run(State(_state(tmp_path, "NETS 0 ;\nEND NETS\n")))
