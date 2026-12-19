"""ConfigMem remap rounds around the tile macro flow (`FABULOUS_CONFIGMEM_REMAP`).

Each round regenerates `<tile>_ConfigMem.v` from the csv, runs the tile flow up to
global placement and remaps the csv on that placement. The measured order with the
shortest frame wiring is kept for the full flow. Csv, ConfigMem HDL and their sha256
go into `final_views/configmem/`, so the bitstream spec can be checked against the
hardened tile.
"""

import hashlib
import json
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from librelane.config.config import Config
from librelane.flows.flow import Flow, FlowException
from librelane.state.design_format import DesignFormat
from librelane.state.state import State
from loguru import logger

from fabulous.fabric_cad.gen_bitstream_spec import config_mem_csv_path
from fabulous.fabric_definition.supertile import SuperTile
from fabulous.fabric_definition.tile import Tile
from fabulous.fabric_generator.gds_generator.steps.configmem_latches import (
    FABulousConfigMemLatches,
)
from fabulous.fabric_generator.gds_generator.steps.tile_area_opt import (
    OptMode,
    TileAreaOptimisation,
)
from fabulous.fabric_generator.gen_fabric.configmem_remap import (
    LatchPlacement,
    Slot,
    costs,
    parse_latch_dump,
    read_csv,
    remap_rounds,
    write_csv,
)

CONFIGMEM_VIEW = "configmem"
REPORT_NAME = "remap.json"
PROBE_STOP_STEP = "FABulous.TileAreaOptimisation"


def sha256(path: Path) -> str:
    """Return the sha256 hex digest of a file.

    Parameters
    ----------
    path : Path
        The file.

    Returns
    -------
    str
        The digest.
    """
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _dump_latches(flow: Flow, state: State, step_dir: Path) -> dict:
    step = FABulousConfigMemLatches(flow.config, state)
    step.start(toolbox=flow.toolbox, step_dir=str(step_dir))
    return json.loads(step.json_path.read_text())


def run_remap_rounds(
    tile: Tile | SuperTile,
    config: Config,
    make_flow: Callable[[dict], Flow],
    regenerate_configmem: Callable[[], None],
    csv_path: Path,
    tag: str,
) -> tuple[dict, LatchPlacement]:
    """Choose the frame-bit order of a tile by alternating placement and remap.

    Parameters
    ----------
    tile : Tile | SuperTile
        The tile being hardened.
    config : Config
        The configuration of the tile flow.
    make_flow : Callable[[dict], Flow]
        Builds the tile flow with extra config overrides.
    regenerate_configmem : Callable[[], None]
        Writes the ConfigMem HDL from `csv_path`, or the default csv and its HDL when
        `csv_path` does not exist.
    csv_path : Path
        The tile's `<tile>_ConfigMem.csv`. It holds the chosen order on return.
    tag : str
        Run tag prefix of the probe runs.

    Returns
    -------
    tuple[dict, LatchPlacement]
        The remap report (settings, per-round costs, probe runs, chosen round) and the
        placed latches of the chosen round.

    Raises
    ------
    FlowException
        If the tile flow does not use `FABULOUS_OPT_MODE` no_opt, or the tile is a
        supertile or has no configuration bits. Checked before the csv is replaced.
    """
    if config["FABULOUS_OPT_MODE"] != OptMode.NO_OPT:
        raise FlowException(
            "FABULOUS_CONFIGMEM_REMAP needs FABULOUS_OPT_MODE no_opt: the area "
            "search changes the die, and so the placement, in every iteration"
        )
    if not isinstance(tile, Tile) or tile.globalConfigBits <= 0:
        raise FlowException(
            f"FABULOUS_CONFIGMEM_REMAP needs a tile with one ConfigMem and "
            f"configuration bits: {tile.name} is a supertile or has none"
        )
    settings = {
        "max_rounds": config["FABULOUS_CONFIGMEM_REMAP_ROUNDS"],
        "min_gain": float(config["FABULOUS_CONFIGMEM_REMAP_MIN_GAIN"]),
        "patience": config["FABULOUS_CONFIGMEM_REMAP_PATIENCE"],
        "iterations": config["FABULOUS_CONFIGMEM_REMAP_ITERATIONS"],
        "radius": float(config["FABULOUS_CONFIGMEM_REMAP_RADIUS"]),
        "seed": config["FABULOUS_CONFIGMEM_REMAP_SEED"],
    }
    # no braces: the FABulous log format treats them as format fields
    logger.info(
        "ConfigMem remap rounds from the default order: "
        + ", ".join(f"{k} {v}" for k, v in settings.items())
    )
    csv_path.unlink(missing_ok=True)
    regenerate_configmem()
    rows, start = read_csv(csv_path)
    probe_runs: list[str] = []
    placements: list[LatchPlacement] = []

    def place(slots: dict[Slot, int]) -> LatchPlacement:
        write_csv(csv_path, rows, slots)
        regenerate_configmem()
        flow = make_flow({"FABULOUS_PLACEMENT_PROBE": True})
        state = flow.start(
            tag=f"{tag}_cmprobe{len(probe_runs) + 1}", to=PROBE_STOP_STEP
        )
        probe_runs.append(str(flow.run_dir))
        dump = _dump_latches(flow, state, Path(flow.run_dir) / "configmem-latches")
        placements.append(parse_latch_dump(dump, slots))
        return placements[-1]

    result = remap_rounds(
        start,
        place,
        max_rounds=settings["max_rounds"],
        min_gain=settings["min_gain"],
        patience=settings["patience"],
        iterations=settings["iterations"],
        radius=settings["radius"],
        seed=settings["seed"],
    )
    write_csv(csv_path, rows, result.slots)
    regenerate_configmem()
    report = {
        "settings": settings,
        "rounds": result.rounds,
        "probe_runs": probe_runs,
        "chosen_round": result.chosen + 1,
        "converged": result.converged,
    }
    return report, placements[result.chosen]


def compare_final_placement(
    probe: LatchPlacement, final: LatchPlacement, csv_path: Path
) -> dict:
    """Compare the chosen probe placement with the full run's global placement.

    The tile flow is expected to place the same netlist the same way, so the frame
    MST of the shipped csv on the full run equals the chosen probe round.

    Parameters
    ----------
    probe : LatchPlacement
        Placed latches of the chosen probe round.
    final : LatchPlacement
        Placed latches of the full run.
    csv_path : Path
        The shipped csv.

    Returns
    -------
    dict
        Whether the latch positions are identical, the number of moved latches and
        the frame MST of the shipped csv on the full run's placement.
    """
    slots = read_csv(csv_path)[1]
    moved = sum(1 for k, p in probe.position.items() if final.position[k] != p)
    data, enable = costs(slots, final)
    if moved:
        logger.warning(
            f"The full run placed {moved} configuration latches differently from the "
            "chosen probe round: the shipped frame-bit order was measured on "
            "another placement"
        )
    return {
        "identical": moved == 0,
        "moved_latches": moved,
        "data": data,
        "enable": enable,
    }


def placed_latches_of_run(flow: Flow, csv_path: Path) -> LatchPlacement:
    """Return the latches after global placement in a finished tile flow run.

    Parameters
    ----------
    flow : Flow
        The finished tile flow.
    csv_path : Path
        The csv the run's netlist was built from.

    Returns
    -------
    LatchPlacement
        The placed latches.

    Raises
    ------
    FlowException
        If the run has not exactly one `TileAreaOptimisation` step, or that step
        recorded no global placement state with an ODB.
    """
    steps = [s for s in flow.step_objects or [] if isinstance(s, TileAreaOptimisation)]
    if len(steps) != 1:
        raise FlowException(
            f"expected one TileAreaOptimisation step in the run, found {len(steps)}"
        )
    state = steps[0].gpl_state
    if state is None or state.get(DesignFormat.ODB) is None:
        raise FlowException("the run recorded no ODB after global placement")
    dump = _dump_latches(flow, state, Path(flow.run_dir) / "configmem-latches")
    return parse_latch_dump(dump, read_csv(csv_path)[1])


def resumes_run(
    frm: str | None, run_tag: str | None, last_run: bool, runs_dir: Path
) -> bool:
    """Return whether a tile build continues an earlier run instead of a new one.

    Parameters
    ----------
    frm : str | None
        Step to start from.
    run_tag : str | None
        Run directory name under `runs_dir`.
    last_run : bool
        Whether the newest run is selected.
    runs_dir : Path
        The tile flow's `runs` directory.

    Returns
    -------
    bool
        True for `frm`, `last_run` or a `run_tag` that names an existing run, whose
        earlier steps were built from the files as they were then.
    """
    return (
        frm is not None
        or last_run
        or (run_tag is not None and (runs_dir / run_tag).exists())
    )


# per run: the ConfigMem files the run started from, checked when it is resumed
RUN_RECORD_NAME = "fabulous_configmem.json"


def new_run_tag() -> str:
    """Return a run tag in LibreLane's default format."""
    return datetime.now().astimezone().strftime("RUN_%Y-%m-%d_%H-%M-%S")


def resumed_run_dir(run_tag: str | None, last_run: bool, runs_dir: Path) -> Path | None:
    """Return the run a tile build resumes or forks, None for a new run.

    Parameters
    ----------
    run_tag : str | None
        Run directory name under `runs_dir`.
    last_run : bool
        Whether the newest run is selected (by modification time, as LibreLane).
    runs_dir : Path
        The tile flow's `runs` directory.

    Returns
    -------
    Path | None
        The run directory, or None when no existing run is selected.
    """
    if run_tag is not None:
        run = runs_dir / run_tag
        return run if run.is_dir() else None
    if not last_run or not runs_dir.is_dir():
        return None
    runs = [run for run in runs_dir.iterdir() if run.is_dir()]
    return max(runs, key=lambda run: run.stat().st_mtime) if runs else None


def macro_configmem_files(tile: Tile | SuperTile, hdl_suffix: str) -> list[Path]:
    """Return the ConfigMem csv and HDL files a tile macro is built from.

    A supertile macro holds one ConfigMem per sub-tile, plus its own when it has
    configuration bits. The bitstream spec reads each of their csvs.

    Parameters
    ----------
    tile : Tile | SuperTile
        The tile, or a supertile hardened as one macro.
    hdl_suffix : str
        The project's HDL file suffix, e.g. `.v`.

    Returns
    -------
    list[Path]
        Csv and HDL of each ConfigMem, empty for a macro without configuration bits.
    """
    members = [tile] if isinstance(tile, Tile) else [*tile.tiles, tile]
    files = []
    for member in members:
        csv_path = config_mem_csv_path(member)
        hdl_path = csv_path.with_suffix(hdl_suffix)
        if configmem_files_of_build(csv_path, hdl_path):
            files += [csv_path, hdl_path]
    return files


def write_run_record(run_dir: Path, files: list[Path]) -> None:
    """Record the ConfigMem files a run starts from in its run directory.

    Parameters
    ----------
    run_dir : Path
        The run directory, created if missing (LibreLane then starts a new run in
        it, as the record is no step directory).
    files : list[Path]
        The ConfigMem csv and HDL files of the tile macro.
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    record = {"sha256": {p.name: sha256(p) for p in files}}
    (run_dir / RUN_RECORD_NAME).write_text(
        json.dumps(record, indent=1), encoding="utf-8", newline="\n"
    )


def check_run_record(run_dir: Path, files: list[Path]) -> list[Path]:
    """Check that the ConfigMem files are still the ones a resumed run started from.

    Parameters
    ----------
    run_dir : Path
        The run to resume or fork.
    files : list[Path]
        The tile macro's current ConfigMem csv and HDL files.

    Returns
    -------
    list[Path]
        The files the run records no hash for (all of them when the run has no
        record, started by an older FABulous).

    Raises
    ------
    FlowException
        If a file differs from the one the run started from.
    """
    record = run_dir / RUN_RECORD_NAME
    if not record.exists():
        return list(files)
    recorded = json.loads(record.read_text(encoding="utf-8"))["sha256"]
    for path in files:
        if path.name in recorded and recorded[path.name] != sha256(path):
            raise FlowException(
                f"{path} changed since run {run_dir.name} started: its earlier steps "
                "were built from the old file. Restore it or start a new run"
            )
    return [path for path in files if path.name not in recorded]


def run_selection_with_record(
    frm: str | None,
    run_tag: str | None,
    last_run: bool,
    runs_dir: Path,
    files: list[Path],
) -> tuple[str | None, bool, str | None]:
    """Check a resumed run's ConfigMem record, or record the files of a new run.

    Parameters
    ----------
    frm : str | None
        Step to start from.
    run_tag : str | None
        Run directory name under `runs_dir`.
    last_run : bool
        Whether the newest run is selected.
    runs_dir : Path
        The tile flow's `runs` directory.
    files : list[Path]
        The tile macro's ConfigMem csv and HDL files.

    Returns
    -------
    tuple[str | None, bool, str | None]
        `run_tag`, `last_run` and `fork_tag` for `start_flow`: the checked run by
        name, so the newly recorded fork directory is not taken for the newest run.
    """
    source = resumed_run_dir(run_tag, last_run, runs_dir)
    if source is not None:
        if unchecked := check_run_record(source, files):
            logger.warning(
                f"Run {source.name} records no hash of "
                f"{', '.join(p.name for p in unchecked)} (started by an older "
                "FABulous): not checked against it"
            )
        if frm is None:
            return source.name, False, None
        fork_tag = new_run_tag()
        write_run_record(runs_dir / fork_tag, files)
        return source.name, False, fork_tag
    if frm is not None or last_run:
        # no run to select: start_flow and LibreLane handle (or reject) these as before
        return run_tag, last_run, None
    tag = run_tag or new_run_tag()
    write_run_record(runs_dir / tag, files)
    return tag, False, None


@contextmanager
def restored_on_failure(*paths: Path) -> Iterator[None]:
    """Put the files back as they were, or remove them again, if the block raises.

    Parameters
    ----------
    *paths : Path
        The files to keep, e.g. a tile's ConfigMem csv and HDL.

    Yields
    ------
    None
        Control to the block.

    Raises
    ------
    BaseException
        What the block raises, once the files are restored.
    """
    saved = {path: path.read_bytes() if path.exists() else None for path in paths}
    try:
        yield
    except BaseException:
        for path, data in saved.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)
        logger.warning(f"Restored {', '.join(p.name for p in paths)} after a failure")
        raise


def write_configmem_view(
    final_views: Path, files: list[Path], report: dict | None
) -> None:
    """Copy the csv and ConfigMem HDL files a tile was built from into its views.

    Parameters
    ----------
    final_views : Path
        The tile's `final_views` directory.
    files : list[Path]
        The ConfigMem csv and HDL files of the build.
    report : dict | None
        The remap report, None when the order was not remapped in this build.
    """
    view = final_views / CONFIGMEM_VIEW
    view.mkdir(parents=True, exist_ok=True)
    for path in files:
        shutil.copyfile(path, view / path.name)
    record = {
        "sha256": {path.name: sha256(path) for path in files},
        "remap": report,
        "written": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    (view / REPORT_NAME).write_text(
        json.dumps(record, indent=1), encoding="utf-8", newline="\n"
    )
    logger.info(f"ConfigMem view written to {view}")


def configmem_files_of_build(csv_path: Path, hdl_path: Path) -> bool:
    """Return whether a tile build has ConfigMem files to record.

    Parameters
    ----------
    csv_path : Path
        The tile's `<tile>_ConfigMem.csv`.
    hdl_path : Path
        The tile's ConfigMem HDL.

    Returns
    -------
    bool
        True when both exist, False when neither does (a tile without configuration
        bits).

    Raises
    ------
    FileNotFoundError
        If only one of them exists.
    """
    if csv_path.exists() and hdl_path.exists():
        return True
    if not csv_path.exists() and not hdl_path.exists():
        return False
    missing = hdl_path if csv_path.exists() else csv_path
    raise FileNotFoundError(
        f"{missing} is missing while its ConfigMem counterpart exists: regenerate the "
        "tile (gen_tile) before hardening it"
    )


def check_configmem_view(
    tile_name: str, final_views: Path, files: list[Path]
) -> list[Path]:
    """Check that a tile macro was built from the tile's current ConfigMem files.

    Parameters
    ----------
    tile_name : str
        The tile, for the error message.
    final_views : Path
        The tile macro's `final_views` directory.
    files : list[Path]
        The tile macro's current ConfigMem csv files (the ones the bitstream spec
        reads) and HDL files.

    Returns
    -------
    list[Path]
        The files the macro's record has no hash for (all of them when the macro has
        no ConfigMem view, built before it existed).

    Raises
    ------
    FlowException
        If the macro was built from a different csv or HDL.
    """
    record_path = final_views / CONFIGMEM_VIEW / REPORT_NAME
    if not record_path.exists():
        return list(files)
    recorded = json.loads(record_path.read_text(encoding="utf-8"))["sha256"]
    for path in files:
        current = sha256(path)
        if path.name in recorded and recorded[path.name] != current:
            raise FlowException(
                f"Tile {tile_name}: {path} (sha256 {current}) differs from the "
                f"{path.name} its macro was built from (sha256 "
                f"{recorded.get(path.name)}, {record_path}): regenerate the bitstream "
                f"spec and RTL from the macro's {CONFIGMEM_VIEW}/ files, or rebuild "
                "the tile"
            )
    return [path for path in files if path.name not in recorded]


def check_configmem_records(
    macros: dict[str, tuple[Path, list[Path]]],
    remap_enabled: Callable[[str], bool],
) -> list[str]:
    """Check the tile macros' ConfigMem records against the bitstream spec's files.

    Parameters
    ----------
    macros : dict[str, tuple[Path, list[Path]]]
        Per tile with configuration bits: its macro's `final_views`, and the csv
        files the bitstream spec reads with their ConfigMem HDL.
    remap_enabled : Callable[[str], bool]
        Whether a tile's build config switches FABULOUS_CONFIGMEM_REMAP on. Asked only
        for tiles whose macro record lacks a file.

    Returns
    -------
    list[str]
        Tiles built without the remap whose macro record lacks a file (built before
        the record, or the record of each supertile sub-tile, existed): those files
        are not checked.

    Raises
    ------
    FlowException
        If a record differs from the spec's files, or a tile built with the remap has
        no record.
    """
    unrecorded = []
    for name, (final_views, files) in macros.items():
        if not check_configmem_view(name, final_views, files):
            continue
        if remap_enabled(name):
            record = final_views / CONFIGMEM_VIEW / REPORT_NAME
            raise FlowException(
                f"Tile {name} is built with FABULOUS_CONFIGMEM_REMAP, but its macro "
                f"has no ConfigMem record {record}: the frame-bit order is a build "
                "output, copy the tile's whole final_views or rebuild the tile"
            )
        unrecorded.append(name)
    return unrecorded
