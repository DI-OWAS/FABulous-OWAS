"""Tests for GDS generator helper utilities."""

import os
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from librelane.config.config import Config
from librelane.state.state import State
from pytest_mock import MockerFixture

from fabulous.fabric_generator.gds_generator.helper import (
    get_layer_info,
    get_layer_min_spacing,
    get_pitch,
    get_routing_obstructions,
    parse_lef_min_spacing,
    round_die_area,
    round_die_dimension,
    round_up_decimal,
    start_flow,
)


@pytest.fixture
def mock_config(mocker: MockerFixture) -> MagicMock:
    """Create a mock config object."""
    return mocker.MagicMock(spec=Config)


@pytest.fixture
def sample_tracks_file(tmp_path: Path) -> Path:
    """Create a sample FP_TRACKS_INFO file."""
    tracks_file = tmp_path / "tracks.txt"
    tracks_content = """M1 X 0 0.28
M1 Y 0 0.28
M2 X 0.14 0.56
M2 Y 0 0.56
M3 X 0 0.28
M3 Y 0 0.28
"""
    tracks_file.write_text(tracks_content)
    return tracks_file


@pytest.fixture
def sample_tech_lef(tmp_path: Path) -> Path:
    """Create a tech LEF with plain and table spacing rules (M3 has none)."""
    lef = tmp_path / "tech.lef"
    lef.write_text(
        """VERSION 5.8 ;
LAYER M1
  TYPE ROUTING ;
  WIDTH 0.12 ;
  SPACING 0.14 ;
  SPACING 0.5 RANGE 1.0 100 ;
END M1

LAYER V1
  TYPE CUT ;
  SPACING 0.1 ;
END V1

LAYER M2
  TYPE ROUTING ;  # comment
  SPACINGTABLE
  PARALLELRUNLENGTH 0.00 1.00
  WIDTH 0.00        0.20    0.20
  WIDTH 0.39        0.20    0.24 ;
END M2

VIA V12 DEFAULT
  LAYER M1 ;
    RECT -0.1 -0.1 0.1 0.1 ;
END V12
""",
        encoding="utf-8",
        newline="\n",
    )
    return lef


class TestGetLayerInfo:
    """Tests for get_layer_info function."""

    def test_get_layer_info_basic(
        self, sample_tracks_file: Path, mock_config: MagicMock
    ) -> None:
        """Test basic layer info retrieval."""
        mock_config.__getitem__.side_effect = lambda key: (
            str(sample_tracks_file) if key == "FP_TRACKS_INFO" else None
        )

        result = get_layer_info(mock_config)

        assert "M1" in result
        assert "M2" in result
        assert "M3" in result
        assert result["M1"]["X"] == (Decimal(0), Decimal("0.28"))
        assert result["M1"]["Y"] == (Decimal(0), Decimal("0.28"))
        assert result["M2"]["X"] == (Decimal("0.14"), Decimal("0.56"))

    def test_get_layer_info_with_empty_lines(
        self, tmp_path: Path, mock_config: MagicMock
    ) -> None:
        """Test layer info retrieval with empty lines."""
        tracks_file = tmp_path / "tracks_with_empty.txt"
        tracks_content = "M1 X 0 0.28\n\nM1 Y 0 0.28\n\nM2 X 0.14 0.56\n"
        tracks_file.write_text(tracks_content)
        mock_config.__getitem__.side_effect = lambda key: (
            str(tracks_file) if key == "FP_TRACKS_INFO" else None
        )

        result = get_layer_info(mock_config)

        assert len(result) == 2
        assert "M1" in result
        assert "M2" in result

    def test_get_layer_info_preserves_decimal_precision(
        self, sample_tracks_file: Path, mock_config: MagicMock
    ) -> None:
        """Test that Decimal precision is preserved."""
        mock_config.__getitem__.side_effect = lambda key: (
            str(sample_tracks_file) if key == "FP_TRACKS_INFO" else None
        )

        result = get_layer_info(mock_config)

        # Verify that Decimal objects are used
        assert isinstance(result["M2"]["X"][0], Decimal)
        assert isinstance(result["M2"]["X"][1], Decimal)


class TestGetPitch:
    """Tests for get_pitch function."""

    def test_get_pitch_basic(
        self, sample_tracks_file: Path, mock_config: MagicMock
    ) -> None:
        """Test basic pitch retrieval."""
        mock_config.__getitem__.side_effect = lambda key: {
            "FP_TRACKS_INFO": str(sample_tracks_file),
            "IO_PIN_V_LAYER": "M1",
            "IO_PIN_H_LAYER": "M2",
        }.get(key)

        x_pitch, y_pitch = get_pitch(mock_config)

        assert x_pitch == Decimal("0.28")
        assert y_pitch == Decimal("0.56")

    def test_get_pitch_returns_tuple_of_decimals(
        self, sample_tracks_file: Path, mock_config: MagicMock
    ) -> None:
        """Test that get_pitch returns Decimal objects."""
        mock_config.__getitem__.side_effect = lambda key: {
            "FP_TRACKS_INFO": str(sample_tracks_file),
            "IO_PIN_V_LAYER": "M1",
            "IO_PIN_H_LAYER": "M3",
        }.get(key)

        x_pitch, y_pitch = get_pitch(mock_config)

        assert isinstance(x_pitch, Decimal)
        assert isinstance(y_pitch, Decimal)


class TestRoundUpDecimal:
    """Tests for round_up_decimal function."""

    def test_round_up_decimal_no_remainder(self) -> None:
        """Test rounding when value is already multiple of pitch."""
        value = Decimal(10)
        pitch = Decimal(5)
        result = round_up_decimal(value, pitch)
        assert result == Decimal(10)

    def test_round_up_decimal_with_remainder(self) -> None:
        """Test rounding when value has remainder."""
        value = Decimal("10.5")
        pitch = Decimal(5)
        result = round_up_decimal(value, pitch)
        assert result == Decimal(15)

    def test_round_up_decimal_small_value(self) -> None:
        """Test rounding with value smaller than pitch."""
        value = Decimal(1)
        pitch = Decimal(5)
        result = round_up_decimal(value, pitch)
        assert result == Decimal(5)

    def test_round_up_decimal_zero_pitch(self) -> None:
        """Test rounding with zero pitch returns original value."""
        value = Decimal("10.5")
        pitch = Decimal(0)
        result = round_up_decimal(value, pitch)
        assert result == Decimal("10.5")

    def test_round_up_decimal_fractional_pitch(self) -> None:
        """Test rounding with fractional pitch."""
        value = Decimal("1.5")
        pitch = Decimal("0.28")
        result = round_up_decimal(value, pitch)
        assert result == Decimal("1.68")

    def test_round_up_decimal_negative_value(self) -> None:
        """Test rounding with negative value."""
        value = Decimal("-5.5")
        pitch = Decimal(5)
        result = round_up_decimal(value, pitch)
        assert result == Decimal(-5)


class TestRoundDieDimension:
    """Tests for round_die_dimension function.

    A super tile is split into ``divisions`` equal physical parts during IO
    placement. Rounding the whole dimension to the pitch is not enough: each
    division boundary must land on the grid, so ``dimension / divisions`` itself
    must be a multiple of the pitch.
    """

    def test_each_division_lands_on_grid(self) -> None:
        # 10.2 across 2 divisions on a 0.5 grid: rounding the total (-> 10.5)
        # leaves 10.5/2 = 5.25 off-grid. Per-division rounding must give 11.0.
        result = round_die_dimension(Decimal("10.2"), Decimal("0.5"), 2)
        assert result == Decimal("11.0")
        assert (result / 2) % Decimal("0.5") == 0

    def test_single_division_matches_round_up(self) -> None:
        # divisions == 1 (a regular tile) is identical to round_up_decimal.
        assert round_die_dimension(Decimal("10.2"), Decimal("0.5"), 1) == Decimal(
            "10.5"
        )

    def test_already_aligned_is_unchanged(self) -> None:
        assert round_die_dimension(Decimal("11.0"), Decimal("0.5"), 2) == Decimal(
            "11.0"
        )


class TestRoundDieArea:
    """Tests for round_die_area function."""

    def test_round_die_area_basic(
        self, sample_tracks_file: Path, mock_config: MagicMock
    ) -> None:
        """Test basic die area rounding."""
        mock_config.__getitem__.side_effect = lambda key: {
            "FP_TRACKS_INFO": str(sample_tracks_file),
            "IO_PIN_V_LAYER": "M1",
            "IO_PIN_H_LAYER": "M2",
            "DIE_AREA": (0, 0, 100, 200),
            "FABULOUS_TILE_LOGICAL_WIDTH": "10",
            "FABULOUS_TILE_LOGICAL_HEIGHT": "10",
        }.get(key)
        mock_config.get.side_effect = lambda key: {
            "DIE_AREA": (0, 0, 100, 200),
        }.get(key)
        mock_config.copy.side_effect = lambda **kwargs: {
            **mock_config.__dict__,
            **kwargs,
        }

        result = round_die_area(mock_config)

        # Result should have DIE_AREA with rounded dimensions
        assert result["DIE_AREA"][0] == 0
        assert result["DIE_AREA"][1] == 0
        assert result["DIE_AREA"][2] > 100
        assert result["DIE_AREA"][3] > 200

    def test_round_die_area_missing_die_area(
        self, sample_tracks_file: Path, mock_config: MagicMock
    ) -> None:
        """Test that ValueError is raised when DIE_AREA is missing."""
        mock_config.__getitem__.side_effect = lambda key: {
            "FP_TRACKS_INFO": str(sample_tracks_file),
            "IO_PIN_V_LAYER": "M1",
            "IO_PIN_H_LAYER": "M2",
        }.get(key)
        mock_config.get.return_value = None

        with pytest.raises(ValueError, match="DIE_AREA metric not found in state"):
            round_die_area(mock_config)

    def test_round_die_area_preserves_origin(
        self, sample_tracks_file: Path, mock_config: MagicMock
    ) -> None:
        """Test that rounded die area starts at (0, 0)."""
        mock_config.__getitem__.side_effect = lambda key: {
            "FP_TRACKS_INFO": str(sample_tracks_file),
            "IO_PIN_V_LAYER": "M1",
            "IO_PIN_H_LAYER": "M2",
            "DIE_AREA": (0, 0, 100, 100),
            "FABULOUS_TILE_LOGICAL_WIDTH": "1",
            "FABULOUS_TILE_LOGICAL_HEIGHT": "1",
        }.get(key)
        mock_config.get.side_effect = lambda key: {
            "DIE_AREA": (0, 0, 100, 100),
        }.get(key)
        mock_config.copy.side_effect = lambda **kwargs: {
            **mock_config.__dict__,
            **kwargs,
        }

        result = round_die_area(mock_config)

        assert result["DIE_AREA"][0] == 0
        assert result["DIE_AREA"][1] == 0


def _obs_config(
    mock_config: MagicMock, tracks: Path, get_values: dict[str, Any]
) -> MagicMock:
    """Mock config for get_routing_obstructions: die 100 x 100, given `get` values."""
    mock_config.get.side_effect = lambda key, default=None: get_values.get(key, default)
    mock_config.__getitem__.side_effect = lambda key: {
        "DIE_AREA": (0, 0, 100, 100),
        "IO_PIN_V_LAYER": "M1",
        "IO_PIN_H_LAYER": "M2",
        "FP_TRACKS_INFO": str(tracks),
    }.get(key)
    return mock_config


class TestParseLefMinSpacing:
    """Tests for the tech LEF minimum spacing parser."""

    def test_routing_layers_only(self, sample_tech_lef: Path) -> None:
        """Plain SPACING, first SPACINGTABLE value; cut layers, VIAs skipped."""
        assert parse_lef_min_spacing(sample_tech_lef) == {
            "M1": Decimal("0.14"),
            "M2": Decimal("0.20"),
        }

    @pytest.mark.parametrize(
        ("corner", "expected"),
        [
            pytest.param("nom_tt_025C_1v80", {"M1": Decimal("0.14")}, id="match"),
            pytest.param("max_ss_100C_1v60", {}, id="no_match"),
        ],
    )
    def test_tech_lef_by_default_corner(
        self,
        sample_tech_lef: Path,
        mock_config: MagicMock,
        corner: str,
        expected: dict[str, Decimal],
    ) -> None:
        """The tech LEF is the TECH_LEFS entry matching DEFAULT_CORNER."""
        values = {"TECH_LEFS": {"nom_*": sample_tech_lef}, "DEFAULT_CORNER": corner}
        mock_config.get.side_effect = lambda key, default=None: values.get(key, default)
        result = get_layer_min_spacing(mock_config)
        assert {k: v for k, v in result.items() if k == "M1"} == expected


class TestGetRoutingObstructions:
    """Tests for get_routing_obstructions function."""

    @pytest.mark.parametrize(
        ("custom_obs", "expected_count", "expected_contains"),
        [
            pytest.param(
                None,
                12,
                [
                    ("M1", Decimal(0), Decimal("-0.14"), Decimal(100), Decimal(0)),
                    ("M2", Decimal("-0.28"), Decimal(0), Decimal(0), Decimal(100)),
                ],
                id="no_custom",
            ),
            pytest.param(
                [("M3", 10, 10, 20, 20)],
                13,
                [("M3", 10, 10, 20, 20)],
                id="custom_other_layer",
            ),
            pytest.param(
                [("M1", 5, 5, 15, 15)],
                13,
                [
                    ("M1", 5, 5, 15, 15),
                    ("M1", Decimal(0), Decimal("-0.14"), Decimal(100), Decimal(0)),
                ],
                id="custom_same_layer",
            ),
        ],
    )
    def test_get_routing_obstructions_logic(
        self,
        sample_tracks_file: Path,
        mock_config: MagicMock,
        custom_obs: list[tuple[str, Any, Any, Any, Any]] | None,
        expected_count: int,
        expected_contains: list[tuple[str, Any, Any, Any, Any]],
    ) -> None:
        """Without a tech LEF the edge obstructions start at the edges."""
        _obs_config(
            mock_config, sample_tracks_file, {"ROUTING_OBSTRUCTIONS": custom_obs}
        )

        result = get_routing_obstructions(mock_config)

        assert len(result) == expected_count
        for item in expected_contains:
            assert item in result

    @pytest.mark.parametrize(
        ("overrides", "expected_contains"),
        [
            pytest.param(
                {},
                [
                    # half of 0.14 (M1) / 0.20 (M2) outside all four edges
                    ("M1", Decimal(0), Decimal("-0.21"), 100, Decimal("-0.07")),
                    ("M1", Decimal(0), Decimal("100.07"), 100, Decimal("100.21")),
                    ("M1", Decimal("-0.21"), Decimal(0), Decimal("-0.07"), 100),
                    ("M1", Decimal("100.07"), Decimal(0), Decimal("100.21"), 100),
                    ("M2", Decimal("-0.38"), Decimal(0), Decimal("-0.10"), 100),
                    ("M2", Decimal(0), Decimal("100.10"), 100, Decimal("100.38")),
                    # no spacing in the LEF: at the edge
                    ("M3", Decimal(0), Decimal("-0.14"), 100, Decimal(0)),
                ],
                id="half_spacing_default",
            ),
            pytest.param(
                {
                    "FABULOUS_EDGE_OBS_OFFSET": {"M1": 0, "M3": "0.05"},
                    "FABULOUS_SIDE_EDGE_OBS_OFFSET": {"M2": "0.3"},
                },
                [
                    ("M1", Decimal(0), Decimal("-0.14"), 100, Decimal(0)),
                    ("M1", Decimal("-0.14"), Decimal(0), Decimal(0), 100),
                    ("M2", Decimal("-0.58"), Decimal(0), Decimal("-0.3"), 100),
                    ("M2", Decimal(0), Decimal("-0.38"), 100, Decimal("-0.10")),
                    ("M3", Decimal(0), Decimal("-0.19"), 100, Decimal("-0.05")),
                ],
                id="overrides",
            ),
        ],
    )
    def test_edge_offsets_from_tech_lef(
        self,
        sample_tracks_file: Path,
        sample_tech_lef: Path,
        mock_config: MagicMock,
        overrides: dict[str, Any],
        expected_contains: list[tuple[str, Any, Any, Any, Any]],
    ) -> None:
        """Edge obstructions move out by half the tech LEF min spacing, or overrides."""
        _obs_config(
            mock_config,
            sample_tracks_file,
            {
                "TECH_LEFS": {"nom_*": sample_tech_lef},
                "DEFAULT_CORNER": "nom_tt_025C_1v80",
                **overrides,
            },
        )

        result = get_routing_obstructions(mock_config)

        assert len(result) == 12
        for item in expected_contains:
            assert item in result

    def test_get_routing_obstructions_invalid_format(
        self, sample_tracks_file: Path, mock_config: MagicMock
    ) -> None:
        """Test error handling for invalid obstruction format."""
        _obs_config(
            mock_config, sample_tracks_file, {"ROUTING_OBSTRUCTIONS": [("M1", 10, 10)]}
        )

        with pytest.raises(ValueError, match="Invalid obstruction"):
            get_routing_obstructions(mock_config)


def _write_step(run_dir: Path, step_dir_name: str, mark: int) -> None:
    (run_dir / step_dir_name).mkdir(parents=True)
    (run_dir / step_dir_name / "state_in.json").write_text(
        State(metrics={"mark": mark}).dumps()
    )


class TestStartFlow:
    """`start_flow` forks the selected run only when `frm` is given."""

    @pytest.fixture
    def runs(self, tmp_path: Path) -> Path:
        """Two runs; `RUN_B` is newer and `RUN_A` resumed `OpenROAD.Floorplan`."""
        _write_step(tmp_path / "runs" / "RUN_A", "03-openroad-floorplan", 1)
        _write_step(tmp_path / "runs" / "RUN_A", "12-openroad-floorplan", 2)
        _write_step(tmp_path / "runs" / "RUN_A", "05-openroad-floorplan-1", 3)
        _write_step(tmp_path / "runs" / "RUN_B", "03-openroad-floorplan", 4)
        os.utime(tmp_path / "runs" / "RUN_A", (0, 0))
        return tmp_path

    @pytest.mark.parametrize(
        ("frm", "run_tag", "last_run"),
        [
            (None, None, False),
            (None, "RUN_A", False),
            (None, None, True),
            ("OpenROAD.Floorplan", None, False),
            ("OpenROAD.Floorplan", "RUN_A", True),
        ],
    )
    def test_passes_through_without_fork(
        self,
        mocker: MockerFixture,
        frm: str | None,
        run_tag: str | None,
        last_run: bool,
    ) -> None:
        flow = mocker.MagicMock()
        start_flow(flow, frm=frm, run_tag=run_tag, last_run=last_run)
        flow.start.assert_called_once_with(tag=run_tag, last_run=last_run, frm=frm)

    @pytest.mark.parametrize(
        ("run_tag", "last_run", "mark"),
        [
            pytest.param("RUN_A", False, 2, id="run-tag-latest-ordinal"),
            pytest.param(None, True, 4, id="last-run-newest"),
        ],
    )
    def test_forks_from_step_input_state(
        self,
        mocker: MockerFixture,
        runs: Path,
        run_tag: str | None,
        last_run: bool,
        mark: int,
    ) -> None:
        flow = mocker.MagicMock(design_dir=str(runs))
        start_flow(flow, frm="OpenROAD.Floorplan", run_tag=run_tag, last_run=last_run)
        flow.start.assert_called_once()
        kwargs = flow.start.call_args.kwargs
        assert kwargs.keys() == {"with_initial_state", "frm"}
        assert kwargs["with_initial_state"].metrics["mark"] == mark
