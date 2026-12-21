"""Tests for the optional physical steps: config to script arguments and environment."""

from pathlib import Path

import pytest
from librelane.config.config import Config
from librelane.state.state import State
from librelane.steps.step import Step
from pytest_mock import MockerFixture

from fabulous.fabric_generator.gds_generator.steps.physical_opt import (
    FABulousClockLeafInsert,
    FABulousClockNDR,
    FABulousClockPassThrough,
    FABulousCoreRows,
    FABulousImprovePlacement,
    FABulousLoadCells,
    FABulousPortDiodesAtPins,
)
from fabulous.fabric_generator.gds_generator.steps.tile_area_opt import (
    TileAreaOptimisation,
)

BASE_COMMAND = ["python", "script.py"]


@pytest.fixture
def odbpy(mocker: MockerFixture) -> None:
    """The base OdbpyStep command needs a real run: replace it with a stub."""
    mocker.patch(
        "librelane.steps.odb.OdbpyStep.get_command", return_value=list(BASE_COMMAND)
    )


def _args(step_type: type, config: Config, state: State) -> list[str]:
    step = step_type(config, state)
    step.config = config
    command = step.get_command()
    assert command[: len(BASE_COMMAND)] == BASE_COMMAND
    return command[len(BASE_COMMAND) :]


@pytest.mark.parametrize("step_type", TileAreaOptimisation.OptionalSteps)
def test_every_optional_step_is_registered_with_its_script(
    mock_config: Config, mock_state: State, step_type: type
) -> None:
    """The tile loop finds each step by its id, and its script ships with FABulous."""
    assert Step.factory.get(step_type.id) is step_type
    step = step_type(mock_config, mock_state)
    assert Path(step.get_script_path()).is_file()


def test_improve_placement_keeps_the_detailed_placement_variables() -> None:
    """It replaces OpenROAD.DetailedPlacement in the loop: same config variables."""
    assert FABulousImprovePlacement.config_vars == (
        Step.factory.get("OpenROAD.DetailedPlacement").config_vars
    )


@pytest.mark.usefixtures("odbpy")
def test_core_rows_passes_the_core_box(mock_config: Config, mock_state: State) -> None:
    """The box goes to the script as one microns argument."""
    config = mock_config.copy(FABULOUS_CORE_AREA=[1, 1.5, 11, 5])
    assert _args(FABulousCoreRows, config, mock_state) == ["--core-area", "1 1.5 11 5"]


def test_core_rows_needs_a_core_box(mock_config: Config, mock_state: State) -> None:
    """The variable has no default: a run without it stops."""
    config = mock_config.copy(FABULOUS_CORE_AREA=None)
    with pytest.raises(ValueError, match="needs FABULOUS_CORE_AREA"):
        _args(FABulousCoreRows, config, mock_state)


@pytest.mark.parametrize(
    ("ports", "layers", "env_ports", "env_layers"),
    [
        ("UserCLK", None, "UserCLK", ""),
        (
            ["Tile_X0Y0_UserCLK", "Tile_X0Y1_UserCLK"],
            ["Metal2", "Metal3"],
            "Tile_X0Y0_UserCLK Tile_X0Y1_UserCLK",
            "Metal2 Metal3",
        ),
    ],
)
def test_clock_ndr_environment(  # noqa: PLR0913  # fixtures plus one parameter set
    mock_config: Config,
    mock_state: State,
    mocker: MockerFixture,
    ports: str | list[str],
    layers: list[str] | None,
    env_ports: str,
    env_layers: str,
) -> None:
    """Ports, scope and layers reach the Tcl script as space-separated lists."""
    mocker.patch(
        "librelane.steps.openroad.OpenROADStep.prepare_env",
        side_effect=lambda env, _state: env,
    )
    config = mock_config.copy(
        CLOCK_PORT=ports,
        FABULOUS_CLOCK_NDR_SCOPE="leaf",
        FABULOUS_CLOCK_NDR_LAYERS=layers,
    )
    step = FABulousClockNDR(config, mock_state)
    step.config = config
    env = step.prepare_env({}, mock_state)
    assert env["FABULOUS_CLOCK_PORTS"] == env_ports
    assert env["FABULOUS_CLOCK_NDR_SCOPE"] == "leaf"
    assert env["FABULOUS_CLOCK_NDR_LAYERS"] == env_layers


@pytest.mark.usefixtures("odbpy")
def test_clock_leaf_insert_arguments(mock_config: Config, mock_state: State) -> None:
    """Every clock port and keep pattern becomes its own option."""
    config = mock_config.copy(
        CLOCK_PORT=["Tile_X0Y0_UserCLK", "Tile_X0Y1_UserCLK"],
        FABULOUS_CLOCK_LEAF_CELL="sg13g2_buf_4",
        FABULOUS_CLOCK_LEAF_MAX_FANOUT=8,
        FABULOUS_CLOCK_LEAF_GROUP_BY="name",
        FABULOUS_CLOCK_LEAF_KEEP_PATTERNS=["*clk_pass_buf*", "*fwd*"],
    )
    assert _args(FABulousClockLeafInsert, config, mock_state) == [
        "--clock-port",
        "Tile_X0Y0_UserCLK",
        "--clock-port",
        "Tile_X0Y1_UserCLK",
        "--cell",
        "sg13g2_buf_4",
        "--max-fanout",
        "8",
        "--group-by",
        "name",
        "--keep",
        "*clk_pass_buf*",
        "--keep",
        "*fwd*",
    ]


def test_clock_leaf_insert_needs_a_cell(mock_config: Config, mock_state: State) -> None:
    """The leaf cell has no PDK default: a run without it stops."""
    config = mock_config.copy(CLOCK_PORT="UserCLK", FABULOUS_CLOCK_LEAF_CELL=None)
    with pytest.raises(ValueError, match="FABULOUS_CLOCK_LEAF_CELL is not set"):
        _args(FABulousClockLeafInsert, config, mock_state)


@pytest.mark.usefixtures("odbpy")
@pytest.mark.parametrize(
    ("outputs", "cell", "expected"),
    [
        (None, None, ["--pattern", "*clk_pass_buf*"]),
        (
            ["UserCLKo", "Tile_*_UserCLKo"],
            None,
            ["--outputs", "UserCLKo", "--outputs", "Tile_*_UserCLKo"],
        ),
        (
            None,
            "sg13g2_buf_1",
            ["--pattern", "*clk_pass_buf*", "--replace-with", "sg13g2_buf_1"],
        ),
    ],
)
def test_clock_pass_through_arguments(
    mock_config: Config,
    mock_state: State,
    outputs: list[str] | None,
    cell: str | None,
    expected: list[str],
) -> None:
    """Output globs replace the name patterns, the replacement cell is optional."""
    config = mock_config.copy(
        FABULOUS_CLOCK_PASS_PATTERNS=["*clk_pass_buf*"],
        FABULOUS_CLOCK_PASS_OUTPUTS=outputs,
        FABULOUS_CLOCK_PASS_CELL=cell,
    )
    assert _args(FABulousClockPassThrough, config, mock_state) == expected


@pytest.mark.usefixtures("odbpy")
def test_port_diodes_skip_the_clock_ports(
    mock_config: Config, mock_state: State
) -> None:
    """The diode cell/pin pair is split, every clock port is skipped."""
    config = mock_config.copy(
        DIODE_CELL="sg13g2_antennanp/A",
        CLOCK_PORT=["Tile_X0Y0_UserCLK", "Tile_X0Y1_UserCLK"],
        FABULOUS_FIX_DIODE_MAX_ROWS=2,
        FABULOUS_PORT_DIODE_PORTS="both",
    )
    assert _args(FABulousPortDiodesAtPins, config, mock_state) == [
        "--diode-cell",
        "sg13g2_antennanp",
        "--diode-pin",
        "A",
        "--max-rows",
        "2",
        "--create-for",
        "both",
        "--skip-port",
        "Tile_X0Y0_UserCLK",
        "--skip-port",
        "Tile_X0Y1_UserCLK",
    ]


@pytest.mark.usefixtures("odbpy")
def test_load_cells_pass_one_spec_each(mock_config: Config, mock_state: State) -> None:
    """Each load cell spec becomes its own option, unparsed."""
    specs = ["FrameStrobe[0]|*/G|sg13g2_buf_1|sink", "UserCLKo||sg13g2_buf_1|2"]
    config = mock_config.copy(FABULOUS_LOAD_CELLS=specs)
    assert _args(FABulousLoadCells, config, mock_state) == [
        "--spec",
        specs[0],
        "--spec",
        specs[1],
    ]
