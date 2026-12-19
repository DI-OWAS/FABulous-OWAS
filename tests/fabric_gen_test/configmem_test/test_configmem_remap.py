"""Tests for the placement-aware ConfigMem remap and its build records."""

import hashlib
import json
import os
import random
from collections.abc import Callable
from pathlib import Path

import pytest
from librelane.flows.flow import FlowException
from pytest_mock import MockerFixture

from fabulous.fabric_definition.supertile import SuperTile
from fabulous.fabric_definition.tile import Tile
from fabulous.fabric_generator.gds_generator.configmem_rounds import (
    RUN_RECORD_NAME,
    check_configmem_records,
    check_configmem_view,
    check_run_record,
    compare_final_placement,
    configmem_files_of_build,
    macro_configmem_files,
    placed_latches_of_run,
    restored_on_failure,
    resumed_run_dir,
    resumes_run,
    run_remap_rounds,
    run_selection_with_record,
    write_configmem_view,
    write_run_record,
)
from fabulous.fabric_generator.gds_generator.steps.tile_area_opt import (
    OptMode,
    TileAreaOptimisation,
)
from fabulous.fabric_generator.gen_fabric.configmem_remap import (
    LatchPlacement,
    RemapResult,
    Slot,
    check_permutation,
    costs,
    parse_latch_dump,
    read_csv,
    remap,
    remap_rounds,
    write_csv,
)
from fabulous.fabric_generator.gen_fabric.gen_configmem import generateConfigMemInit

FRAME_BITS = 8
FRAMES = 6
CONFIG_BITS = 40
SWAPS = 20000
RADIUS = 1000.0


@pytest.fixture
def default_csv(tmp_path: Path) -> Path:
    """A FABulous default ConfigMem csv."""
    path = tmp_path / "T_ConfigMem.csv"
    generateConfigMemInit(path, CONFIG_BITS, FRAME_BITS, FRAMES)
    return path


def _dump(slots: dict[Slot, int], seed: int = 3) -> dict:
    """A placed tile: latches scattered at random, FrameData pins on the west edge."""
    rng = random.Random(seed)
    latches = [
        {
            "prefix": "Inst_T_ConfigMem.",
            "frame": f,
            "bit": b,
            "instance": f"_{f}_{b}_",
            "x": rng.uniform(0, 100),
            "y": rng.uniform(0, 100),
            "data_port": f"FrameData[{b}]",
            "input_ports": [f"FrameData[{b}]", f"FrameStrobe[{f}]"],
        }
        for f, b in slots
    ]
    ports = {f"FrameData[{b}]": [[0.0, 10.0 * b]] for b in range(FRAME_BITS)}
    return {"latches": latches, "ports": ports}


def test_remap_is_a_shorter_permutation(default_csv: Path, tmp_path: Path) -> None:
    """The remap keeps the slots and bits, shortens the frame nets, and round-trips."""
    rows, slots = read_csv(default_csv)
    placement = parse_latch_dump(_dump(slots), slots)
    new = remap(slots, placement, SWAPS, RADIUS, seed=1)
    check_permutation(slots, new)
    assert sum(costs(new, placement)) < sum(costs(slots, placement))
    out = tmp_path / "remapped.csv"
    write_csv(out, rows, new)
    assert read_csv(out)[1] == new


def test_check_permutation_rejects_lost_bit() -> None:
    """A duplicated configuration bit is not a permutation."""
    with pytest.raises(ValueError, match="permutation"):
        check_permutation({(0, 0): 1, (0, 1): 2}, {(0, 0): 1, (0, 1): 1})


def test_check_permutation_rejects_moved_slot() -> None:
    """A remap must keep the used slots of the csv."""
    with pytest.raises(ValueError, match="changed the used slots"):
        check_permutation({(0, 0): 1, (0, 1): 2}, {(0, 0): 1, (0, 2): 2})


def _break_two_prefixes(dump: dict) -> None:
    dump["latches"][0]["prefix"] = "Inst_U_ConfigMem."


def _break_missing_latch(dump: dict) -> None:
    dump["latches"].pop()


def _break_extra_latch(dump: dict) -> None:
    dump["latches"].append(dict(dump["latches"][0], frame=FRAMES + 1))


def _break_duplicate_slot(dump: dict) -> None:
    dump["latches"].append(dict(dump["latches"][0]))


def _break_data_port(dump: dict) -> None:
    dump["latches"][0]["data_port"] = None
    dump["latches"][0]["input_ports"] = ["FrameData[7]", "FrameData[6]"]


def _break_missing_pin(dump: dict) -> None:
    dump["ports"].pop("FrameData[0]")


@pytest.mark.parametrize(
    ("breaker", "message"),
    [
        (_break_two_prefixes, "ConfigMem instances"),
        (_break_missing_latch, "slots without a latch"),
        (_break_extra_latch, "latches without a slot"),
        (_break_duplicate_slot, "two latches"),
        (_break_data_port, "data input"),
        (_break_missing_pin, "no pin position"),
    ],
)
def test_parse_latch_dump_stops_loudly(
    default_csv: Path, breaker: Callable[[dict], None], message: str
) -> None:
    """Every disagreement between the placed latches and the csv is an error."""
    _, slots = read_csv(default_csv)
    dump = _dump(slots)
    breaker(dump)
    with pytest.raises(ValueError, match=message):
        parse_latch_dump(dump, slots)


def test_rounds_measure_each_remap_on_its_own_placement(
    default_csv: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """With a placement that does not move, a round measures the previous prediction."""
    _, slots = read_csv(default_csv)
    placement = parse_latch_dump(_dump(slots), slots)
    placed: list[dict[Slot, int]] = []

    def place(assign: dict[Slot, int]) -> LatchPlacement:
        placed.append(assign)
        return placement

    result = remap_rounds(slots, place, 5, 0.02, SWAPS, RADIUS, seed=1)
    rounds = result.rounds
    assert 2 <= len(rounds) < 5
    assert rounds[0]["gain"] is None
    for before, after in zip(rounds, rounds[1:], strict=False):
        assert after["data"] == pytest.approx(before["remap_data"])
        assert after["enable"] == pytest.approx(before["remap_enable"])
    assert rounds[-1]["gain"] < 0.02
    assert rounds[-1]["remap_data"] is None
    assert result.converged
    assert "hit the cap" not in caplog.text
    totals = [r["data"] + r["enable"] for r in rounds]
    assert result.chosen == totals.index(min(totals))
    assert result.slots == placed[result.chosen] != slots


def test_rounds_keep_the_better_measured_order(default_csv: Path) -> None:
    """A round that measures worse stops the rounds and its order is not shipped."""
    _, slots = read_csv(default_csv)
    tight = parse_latch_dump(_dump(slots), slots)
    spread = LatchPlacement(
        {k: (3 * x, 3 * y) for k, (x, y) in tight.position.items()}, tight.anchors
    )
    placements = iter([tight, spread])
    result = remap_rounds(
        slots, lambda _: next(placements), 5, 0.02, SWAPS, RADIUS, seed=1
    )
    assert len(result.rounds) == 2
    assert result.rounds[1]["gain"] < 0
    assert result.chosen == 0
    assert result.slots == slots


@pytest.mark.parametrize("patience", [1, 2, 3])
def test_rounds_stop_after_patience_low_gain_rounds(
    default_csv: Path, patience: int
) -> None:
    """The rounds stop after `patience` consecutive low gains and keep the best."""
    _, slots = read_csv(default_csv)
    placement = parse_latch_dump(_dump(slots), slots)
    result = remap_rounds(
        slots, lambda _: placement, 12, 0.02, SWAPS, RADIUS, seed=1, patience=patience
    )
    low = [r["gain"] is not None and r["gain"] < 0.02 for r in result.rounds]
    assert result.converged
    assert low[-patience:] == [True] * patience
    assert not all(low[-patience - 1 : -patience])
    totals = [r["data"] + r["enable"] for r in result.rounds]
    assert result.chosen == totals.index(min(totals))


def test_rounds_refuse_patience_below_one(default_csv: Path) -> None:
    """A patience below 1 is an error."""
    _, slots = read_csv(default_csv)
    placement = parse_latch_dump(_dump(slots), slots)
    with pytest.raises(ValueError, match="patience"):
        remap_rounds(slots, lambda _: placement, 3, 0.02, 100, RADIUS, 1, patience=0)


def test_rounds_stop_at_the_limit(
    default_csv: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Without a gain threshold the rounds stop at `max_rounds` with a warning."""
    _, slots = read_csv(default_csv)
    placement = parse_latch_dump(_dump(slots), slots)
    result = remap_rounds(slots, lambda _: placement, 3, -1.0, 100, RADIUS, seed=1)
    assert len(result.rounds) == 3
    assert result.rounds[-1]["remap_data"] is None
    assert not result.converged
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "hit the cap of 3 placements before converging" in warnings[0].message
    assert f"last gain {result.rounds[-1]['gain']:.1%}" in warnings[0].message
    with pytest.raises(ValueError, match="max_rounds"):
        remap_rounds(slots, lambda _: placement, 0, 0.0, 100, RADIUS, seed=1)


def test_configmem_view_records_and_checks(default_csv: Path, tmp_path: Path) -> None:
    """The view holds the build's files, and a changed csv fails the check."""
    hdl = default_csv.with_suffix(".v")
    hdl.write_text("module T_ConfigMem; endmodule\n", encoding="utf-8", newline="\n")
    views = tmp_path / "final_views"
    files = [default_csv, hdl]
    assert check_configmem_view("T", views, files) == files
    write_configmem_view(views, files, {"chosen_round": 1})
    record = json.loads((views / "configmem" / "remap.json").read_text())
    assert record["remap"] == {"chosen_round": 1}
    assert (views / "configmem" / default_csv.name).read_bytes() == (
        default_csv.read_bytes()
    )
    assert check_configmem_view("T", views, files) == []
    rows, slots = read_csv(default_csv)
    first, second = sorted(slots)[:2]
    write_csv(default_csv, rows, {**slots, first: slots[second], second: slots[first]})
    with pytest.raises(FlowException, match="Tile T: .* differs"):
        check_configmem_view("T", views, files)


@pytest.fixture
def recorded_tile(default_csv: Path, tmp_path: Path) -> tuple[Path, list[Path]]:
    """A tile macro whose ConfigMem record matches the tile's csv and HDL."""
    hdl = default_csv.with_suffix(".v")
    hdl.write_text("module T_ConfigMem; endmodule\n", encoding="utf-8", newline="\n")
    views = tmp_path / "final_views"
    write_configmem_view(views, [default_csv, hdl], {"chosen_round": 1})
    return views, [default_csv, hdl]


def test_configmem_records_pass_when_the_record_matches(
    mocker: MockerFixture, recorded_tile: tuple[Path, list[Path]]
) -> None:
    """A matching record passes without looking up the tile's build config."""
    remap_enabled = mocker.Mock()
    assert check_configmem_records({"T": recorded_tile}, remap_enabled) == []
    remap_enabled.assert_not_called()


def test_configmem_records_name_the_tile_and_both_hashes(
    recorded_tile: tuple[Path, list[Path]],
) -> None:
    """A csv changed after the build fails the stitch with the tile and both hashes."""
    views, (csv_path, _) = recorded_tile
    recorded = json.loads((views / "configmem" / "remap.json").read_text())["sha256"]
    rows, slots = read_csv(csv_path)
    first, second = sorted(slots)[:2]
    write_csv(csv_path, rows, {**slots, first: slots[second], second: slots[first]})
    with pytest.raises(FlowException) as error:
        check_configmem_records({"T": recorded_tile}, lambda _: True)
    message = str(error.value)
    assert message.startswith("Tile T: ")
    assert recorded[csv_path.name] in message
    assert hashlib.sha256(csv_path.read_bytes()).hexdigest() in message


@pytest.mark.parametrize("remap", [True, False])
def test_configmem_records_missing(
    mocker: MockerFixture, recorded_tile: tuple[Path, list[Path]], remap: bool
) -> None:
    """No record: an error for a tile built with the remap, a listed tile otherwise."""
    views, _ = recorded_tile
    (views / "configmem" / "remap.json").unlink()
    remap_enabled = mocker.Mock(return_value=remap)
    if remap:
        with pytest.raises(FlowException, match="Tile T is built with .* no ConfigMem"):
            check_configmem_records({"T": recorded_tile}, remap_enabled)
    else:
        assert check_configmem_records({"T": recorded_tile}, remap_enabled) == ["T"]
    remap_enabled.assert_called_once_with("T")


def test_compare_final_placement_reports_moved_latches(default_csv: Path) -> None:
    """A full run that places latches elsewhere than the chosen probe is reported."""
    _, slots = read_csv(default_csv)
    probe = parse_latch_dump(_dump(slots), slots)
    first = next(iter(probe.position))
    moved = LatchPlacement({**probe.position, first: (-1.0, -1.0)}, probe.anchors)
    same = compare_final_placement(probe, probe, default_csv)
    assert same["identical"]
    assert same["moved_latches"] == 0
    result = compare_final_placement(probe, moved, default_csv)
    assert not result["identical"]
    assert result["moved_latches"] == 1


def test_configmem_files_of_build(default_csv: Path) -> None:
    """Both files are recorded, neither means no config bits, one alone is an error."""
    hdl = default_csv.with_suffix(".v")
    assert not configmem_files_of_build(default_csv.with_suffix(".x"), hdl)
    hdl.write_text("module T_ConfigMem; endmodule\n", encoding="utf-8", newline="\n")
    assert configmem_files_of_build(default_csv, hdl)
    with pytest.raises(FileNotFoundError, match="missing"):
        configmem_files_of_build(default_csv.with_suffix(".x"), hdl)
    hdl.unlink()
    with pytest.raises(FileNotFoundError, match="missing"):
        configmem_files_of_build(default_csv, hdl)


def _configmem_pair(directory: Path, name: str) -> list[Path]:
    csv_path = directory / f"{name}_ConfigMem.csv"
    generateConfigMemInit(csv_path, CONFIG_BITS, FRAME_BITS, FRAMES)
    hdl = csv_path.with_suffix(".v")
    hdl.write_text(f"module {name}_ConfigMem; endmodule\n", encoding="utf-8")
    return [csv_path, hdl]


@pytest.fixture
def supertile(mocker: MockerFixture, tmp_path: Path) -> SuperTile:
    """A supertile `ST` of sub-tiles `ST_0` and `ST_1`, each in its own directory."""
    tiles = []
    for name in ("ST_0", "ST_1"):
        (tmp_path / "ST" / name).mkdir(parents=True)
        sub_tile = mocker.Mock(
            spec=Tile, tileDir=tmp_path / "ST" / name / f"{name}.csv"
        )
        sub_tile.name = name
        tiles.append(sub_tile)
    tile = mocker.Mock(spec=SuperTile, tileDir=tmp_path / "ST" / "ST.csv", tiles=tiles)
    tile.name = "ST"
    return tile


def test_macro_configmem_files_of_a_supertile(supertile: SuperTile) -> None:
    """Every sub-tile ConfigMem counts, the supertile's own one when it exists."""
    st_dir = supertile.tileDir.parent
    sub_files = [
        *_configmem_pair(st_dir / "ST_0", "ST_0"),
        *_configmem_pair(st_dir / "ST_1", "ST_1"),
    ]
    assert macro_configmem_files(supertile, ".v") == sub_files
    own_files = _configmem_pair(st_dir, "ST")
    assert macro_configmem_files(supertile, ".v") == [*sub_files, *own_files]
    own_files[1].unlink()
    with pytest.raises(FileNotFoundError, match="missing"):
        macro_configmem_files(supertile, ".v")


def test_configmem_records_check_each_supertile_configmem(
    supertile: SuperTile, tmp_path: Path
) -> None:
    """A changed sub-tile csv fails; a record without the sub-tiles leaves them out."""
    st_dir = supertile.tileDir.parent
    _configmem_pair(st_dir / "ST_0", "ST_0")
    _configmem_pair(st_dir / "ST_1", "ST_1")
    own_files = _configmem_pair(st_dir, "ST")
    files = macro_configmem_files(supertile, ".v")
    views = tmp_path / "final_views"
    write_configmem_view(views, files, None)
    assert check_configmem_records({"ST": (views, files)}, lambda _: False) == []
    sub_csv = st_dir / "ST_1" / "ST_1_ConfigMem.csv"
    sub_csv.write_text(sub_csv.read_text() + "\n", encoding="utf-8")
    with pytest.raises(FlowException, match="Tile ST: .*ST_1_ConfigMem.csv"):
        check_configmem_records({"ST": (views, files)}, lambda _: False)
    write_configmem_view(views, own_files, None)
    assert check_configmem_records({"ST": (views, files)}, lambda _: False) == ["ST"]


@pytest.mark.parametrize(
    ("kind", "bits", "mode", "message"),
    [
        (Tile, CONFIG_BITS, OptMode.BALANCE, "no_opt"),
        (Tile, 0, OptMode.NO_OPT, "configuration bits"),
        (SuperTile, CONFIG_BITS, OptMode.NO_OPT, "supertile"),
    ],
)
def test_remap_rounds_refuse_before_touching_the_csv(
    mocker: MockerFixture,
    default_csv: Path,
    kind: type,
    bits: int,
    mode: OptMode,
    message: str,
) -> None:
    """Wrong mode or tile kind stops the rounds and keeps the tracked csv."""
    before = default_csv.read_bytes()
    tile = mocker.Mock(spec=kind, globalConfigBits=bits)
    tile.name = "T"
    make_flow = mocker.Mock()
    regenerate = mocker.Mock()
    with pytest.raises(FlowException, match=message):
        run_remap_rounds(
            tile, {"FABULOUS_OPT_MODE": mode}, make_flow, regenerate, default_csv, "t"
        )
    assert default_csv.read_bytes() == before
    make_flow.assert_not_called()
    regenerate.assert_not_called()


@pytest.mark.parametrize("converged", [True, False])
def test_remap_report_records_convergence(
    mocker: MockerFixture, default_csv: Path, tmp_path: Path, converged: bool
) -> None:
    """The remap record says whether the rounds converged or hit the round cap."""
    _, slots = read_csv(default_csv)
    tile = mocker.Mock(spec=Tile, globalConfigBits=CONFIG_BITS)
    tile.name = "T"
    make_flow = mocker.Mock(return_value=mocker.Mock(run_dir=str(tmp_path)))
    mocker.patch(
        "fabulous.fabric_generator.gds_generator.configmem_rounds._dump_latches",
        return_value=_dump(slots),
    )

    def rounds(start: dict[Slot, int], place: Callable, **_: object) -> RemapResult:
        place(start)
        return RemapResult(slots=start, converged=converged)

    mocker.patch(
        "fabulous.fabric_generator.gds_generator.configmem_rounds.remap_rounds",
        side_effect=rounds,
    )
    config = {
        "FABULOUS_OPT_MODE": OptMode.NO_OPT,
        "FABULOUS_CONFIGMEM_REMAP_ROUNDS": 12,
        "FABULOUS_CONFIGMEM_REMAP_MIN_GAIN": 0.02,
        "FABULOUS_CONFIGMEM_REMAP_PATIENCE": 1,
        "FABULOUS_CONFIGMEM_REMAP_ITERATIONS": SWAPS,
        "FABULOUS_CONFIGMEM_REMAP_RADIUS": RADIUS,
        "FABULOUS_CONFIGMEM_REMAP_SEED": 1,
    }

    def regenerate() -> None:
        if not default_csv.exists():
            generateConfigMemInit(default_csv, CONFIG_BITS, FRAME_BITS, FRAMES)

    report, _ = run_remap_rounds(tile, config, make_flow, regenerate, default_csv, "t")
    assert report["converged"] is converged


def test_placed_latches_of_run_needs_the_gpl_state(
    mocker: MockerFixture, default_csv: Path
) -> None:
    """Without one TileAreaOptimisation step holding a placed ODB there is no dump."""
    flow = mocker.Mock(step_objects=[])
    with pytest.raises(FlowException, match="one TileAreaOptimisation"):
        placed_latches_of_run(flow, default_csv)
    flow.step_objects = [mocker.Mock(spec=TileAreaOptimisation, gpl_state=None)]
    with pytest.raises(FlowException, match="no ODB"):
        placed_latches_of_run(flow, default_csv)


@pytest.mark.parametrize(
    ("frm", "run_tag", "last_run", "expected"),
    [
        (None, None, False, False),
        (None, "new", False, False),
        (None, "old", False, True),
        ("OpenROAD.GlobalRouting", None, False, True),
        (None, None, True, True),
    ],
)
def test_resumes_run(
    tmp_path: Path,
    frm: str | None,
    run_tag: str | None,
    last_run: bool,
    expected: bool,
) -> None:
    """An existing run tag resumes that run, so its earlier steps keep their csv."""
    (tmp_path / "old").mkdir()
    assert resumes_run(frm, run_tag, last_run, tmp_path) is expected


def test_restored_on_failure(default_csv: Path) -> None:
    """A failing block leaves the files as before: changed back, new ones removed."""
    before = default_csv.read_bytes()
    hdl = default_csv.with_suffix(".v")

    def change_and_fail() -> None:
        with restored_on_failure(default_csv, hdl):
            default_csv.write_text("changed\n", encoding="utf-8")
            hdl.write_text("module T; endmodule\n", encoding="utf-8")
            raise RuntimeError

    with pytest.raises(RuntimeError):
        change_and_fail()
    assert default_csv.read_bytes() == before
    assert not hdl.exists()
    with restored_on_failure(default_csv):
        default_csv.write_text("kept\n", encoding="utf-8")
    assert default_csv.read_text(encoding="utf-8") == "kept\n"


@pytest.fixture
def configmem_files(default_csv: Path) -> list[Path]:
    """A tile's ConfigMem csv and HDL."""
    hdl = default_csv.with_suffix(".v")
    hdl.write_text("module T_ConfigMem; endmodule\n", encoding="utf-8")
    return [default_csv, hdl]


def test_run_record_catches_a_changed_file(
    tmp_path: Path, configmem_files: list[Path]
) -> None:
    """A run resumed after its csv changed fails; one without a record is unchecked."""
    csv_path = configmem_files[0]
    run = tmp_path / "runs" / "RUN_A"
    assert check_run_record(run, configmem_files) == configmem_files
    write_run_record(run, configmem_files)
    assert check_run_record(run, configmem_files) == []
    csv_path.write_text(csv_path.read_text() + "\n", encoding="utf-8")
    with pytest.raises(FlowException, match="changed since run RUN_A started"):
        check_run_record(run, configmem_files)


def test_resumed_run_dir(tmp_path: Path) -> None:
    """The selected existing run, by tag or newest; None for a new run."""
    runs = tmp_path / "runs"
    assert resumed_run_dir(None, True, runs) is None
    (runs / "RUN_A").mkdir(parents=True)
    (runs / "RUN_B").mkdir()
    os.utime(runs / "RUN_A", (0, 0))
    assert resumed_run_dir("RUN_A", False, runs) == runs / "RUN_A"
    assert resumed_run_dir("RUN_C", False, runs) is None
    assert resumed_run_dir(None, True, runs) == runs / "RUN_B"
    assert resumed_run_dir(None, False, runs) is None


@pytest.mark.parametrize(
    ("frm", "run_tag", "last_run", "expected", "recorded"),
    [
        pytest.param(None, "NEW", False, ("NEW", False, None), ["NEW"], id="new"),
        pytest.param(None, "RUN_A", False, ("RUN_A", False, None), [], id="resume"),
        pytest.param(None, None, True, ("RUN_A", False, None), [], id="last-run"),
        pytest.param(
            "S", "RUN_A", False, ("RUN_A", False, "FORK"), ["FORK"], id="fork"
        ),
        pytest.param("S", None, False, (None, False, None), [], id="step-no-run"),
    ],
)
def test_run_selection_with_record(
    mocker: MockerFixture,
    tmp_path: Path,
    configmem_files: list[Path],
    frm: str | None,
    run_tag: str | None,
    last_run: bool,
    expected: tuple[str | None, bool, str | None],
    recorded: list[str],
) -> None:
    """New runs and forks get a record, resumed runs are checked and named."""
    mocker.patch(
        "fabulous.fabric_generator.gds_generator.configmem_rounds.new_run_tag",
        return_value="FORK",
    )
    runs = tmp_path / "runs"
    write_run_record(runs / "RUN_A", configmem_files)
    before = {p.name for p in runs.iterdir()}
    assert (
        run_selection_with_record(frm, run_tag, last_run, runs, configmem_files)
        == expected
    )
    new = {p.name for p in runs.iterdir()} - before
    assert new == set(recorded)
    assert all((runs / name / RUN_RECORD_NAME).is_file() for name in new)


def test_run_selection_refuses_a_changed_csv(
    tmp_path: Path, configmem_files: list[Path]
) -> None:
    """Resuming or forking a run whose csv changed stops before the flow starts."""
    csv_path = configmem_files[0]
    runs = tmp_path / "runs"
    write_run_record(runs / "RUN_A", configmem_files)
    csv_path.write_text(csv_path.read_text() + "\n", encoding="utf-8")
    with pytest.raises(FlowException, match="changed since run RUN_A"):
        run_selection_with_record(None, None, True, runs, configmem_files)
