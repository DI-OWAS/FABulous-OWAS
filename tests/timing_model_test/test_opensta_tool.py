"""Tests for the SDC handling of the timing-model OpenStaTool."""

from pathlib import Path

import pytest
from pytest_mock import MockerFixture

from fabulous.fabric_cad.timing_model.tools.sta_tools.opensta import OpenStaTool


@pytest.fixture
def sta_tool(tmp_path: Path) -> OpenStaTool:
    """OpenStaTool with non-empty liberty, netlist, SPEF and SDC files."""
    files = {}
    for name in ("cells.lib", "top.v", "top.spef", "top.sdc"):
        files[name] = tmp_path / name
        files[name].write_text("x")
    tool = OpenStaTool(
        "sta",
        liberty_files=files["cells.lib"],
        top_name="top",
        verilog_netlist=files["top.v"],
        spef_files=files["top.spef"],
    )
    tool.sta_sdc_files = files["top.sdc"]
    return tool


def test_opensta_reads_sdc_after_spef(
    sta_tool: OpenStaTool, tmp_path: Path, mocker: MockerFixture
) -> None:
    """Port loads from the SDC apply to the parasitics, before write_sdf."""
    mocker.patch.object(Path, "home", return_value=tmp_path)

    def fake_call(*_args: object, **_kwargs: object) -> None:
        (tmp_path / ".fabulous" / "tmp" / "sta_top_tmp.sdf").write_text("sdf")

    call = mocker.patch.object(OpenStaTool, "_call_external", side_effect=fake_call)

    sta_tool.sta_analyze()

    script = call.call_args.kwargs["stdin_data"]
    sdc_line = f"read_sdc {tmp_path / 'top.sdc'}"
    assert script.index("read_spef") < script.index(sdc_line)
    assert script.index(sdc_line) < script.index("write_sdf")


def test_opensta_rejects_missing_sdc(sta_tool: OpenStaTool, tmp_path: Path) -> None:
    """OpenSTA itself would only print an error and write the SDF without it."""
    sta_tool.sta_sdc_files = [tmp_path / "missing.sdc"]

    with pytest.raises(FileNotFoundError, match=r"missing\.sdc"):
        sta_tool.sta_analyze()
