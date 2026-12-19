"""Tests for the FABulousRCX rules/tech LEF layer count check."""

from pathlib import Path

import pytest
from librelane.steps import openroad as OpenROAD
from librelane.steps.step import StepError
from pytest_mock import MockerFixture

from fabulous.fabric_generator.gds_generator.steps.rcx_rules_check import FABulousRCX

LEF_ROUTING_LAYERS = 5


def _tech_lef(path: Path, routing_layers: int) -> Path:
    """Write a tech LEF with `routing_layers` routing and one cut layer."""
    text = "".join(
        f"LAYER M{i}\n  TYPE ROUTING ;\nEND M{i}\nLAYER V{i}\n  TYPE CUT ;\nEND V{i}\n"
        for i in range(routing_layers)
    )
    path.write_text(text)
    return path


def _rules(path: Path, layer_count: int) -> Path:
    """Write the header of an OpenRCX rules file."""
    path.write_text(
        f"Extraction Rules for OpenRCX\n\nDIAGMODEL ON\n\nLayerCount {layer_count}\n"
    )
    return path


def _step(mocker: MockerFixture, rules: Path, lef: Path) -> FABulousRCX:
    step = FABulousRCX.__new__(FABulousRCX)
    step.config = {"RCX_RULESETS": {"nom_*": rules}, "TECH_LEFS": {"nom_*": lef}}
    step.toolbox = mocker.MagicMock()
    step.toolbox.filter_views.return_value = [lef]
    return step


class TestFABulousRCX:
    """Test suite for the RCX rules check."""

    def test_matching_layer_count_runs_rcx(
        self, mocker: MockerFixture, tmp_path: Path
    ) -> None:
        """Rules for the LEF's routing layer count run `OpenROAD.RCX`."""
        super_run = mocker.patch.object(OpenROAD.RCX, "run", return_value=({}, {}))
        lef = _tech_lef(tmp_path / "tech.lef", LEF_ROUTING_LAYERS)
        step = _step(mocker, _rules(tmp_path / "ok.rules", LEF_ROUTING_LAYERS), lef)

        assert step.run(mocker.MagicMock()) == ({}, {})
        super_run.assert_called_once()

    @pytest.mark.parametrize("layer_count", [LEF_ROUTING_LAYERS - 1, 7])
    def test_other_layer_count_fails(
        self, mocker: MockerFixture, tmp_path: Path, layer_count: int
    ) -> None:
        """Rules for another metal stack stop the step before extraction."""
        super_run = mocker.patch.object(OpenROAD.RCX, "run")
        lef = _tech_lef(tmp_path / "tech.lef", LEF_ROUTING_LAYERS)
        step = _step(mocker, _rules(tmp_path / "other.rules", layer_count), lef)

        with pytest.raises(StepError, match=f"for {layer_count} metal layers"):
            step.run(mocker.MagicMock())
        super_run.assert_not_called()

    def test_missing_rules_file_fails(
        self, mocker: MockerFixture, tmp_path: Path
    ) -> None:
        """A rules path that does not exist stops the step."""
        mocker.patch.object(OpenROAD.RCX, "run")
        lef = _tech_lef(tmp_path / "tech.lef", LEF_ROUTING_LAYERS)
        step = _step(mocker, tmp_path / "missing.rules", lef)

        with pytest.raises(StepError, match="does not exist"):
            step.run(mocker.MagicMock())

    def test_rules_without_layer_count_fails(
        self, mocker: MockerFixture, tmp_path: Path
    ) -> None:
        """A rules file without a `LayerCount` line stops the step."""
        mocker.patch.object(OpenROAD.RCX, "run")
        lef = _tech_lef(tmp_path / "tech.lef", LEF_ROUTING_LAYERS)
        rules = tmp_path / "bad.rules"
        rules.write_text("Extraction Rules for OpenRCX\n")
        step = _step(mocker, rules, lef)

        with pytest.raises(StepError, match="no 'LayerCount' line"):
            step.run(mocker.MagicMock())
