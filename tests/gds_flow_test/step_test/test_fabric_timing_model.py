"""Tests for the FABulous.FabricTimingModel step helpers and guards."""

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
        ({"FABRIC_TIMING_REGISTER": None}, "Set FABRIC_TIMING_REGISTER"),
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
