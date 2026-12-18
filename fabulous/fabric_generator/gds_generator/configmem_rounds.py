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
    final_views: Path, csv_path: Path, hdl_path: Path, report: dict | None
) -> None:
    """Copy the csv and ConfigMem HDL a tile was built from into its final views.

    Parameters
    ----------
    final_views : Path
        The tile's `final_views` directory.
    csv_path : Path
        The `<tile>_ConfigMem.csv` of the build.
    hdl_path : Path
        The `<tile>_ConfigMem` HDL of the build.
    report : dict | None
        The remap report, None when the order was not remapped in this build.
    """
    view = final_views / CONFIGMEM_VIEW
    view.mkdir(parents=True, exist_ok=True)
    for path in (csv_path, hdl_path):
        shutil.copyfile(path, view / path.name)
    record = {
        "sha256": {csv_path.name: sha256(csv_path), hdl_path.name: sha256(hdl_path)},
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
    tile_name: str, final_views: Path, csv_path: Path, hdl_path: Path
) -> bool:
    """Check that a tile macro was built from the tile's current ConfigMem files.

    Parameters
    ----------
    tile_name : str
        The tile, for the error message.
    final_views : Path
        The tile macro's `final_views` directory.
    csv_path : Path
        The tile's current `<tile>_ConfigMem.csv` (the one the bitstream spec reads).
    hdl_path : Path
        The tile's current ConfigMem HDL.

    Returns
    -------
    bool
        False when the macro has no ConfigMem view (built before it existed).

    Raises
    ------
    FlowException
        If the macro was built from a different csv or HDL.
    """
    record_path = final_views / CONFIGMEM_VIEW / REPORT_NAME
    if not record_path.exists():
        return False
    recorded = json.loads(record_path.read_text(encoding="utf-8"))["sha256"]
    for path in (csv_path, hdl_path):
        current = sha256(path)
        if recorded.get(path.name) != current:
            raise FlowException(
                f"Tile {tile_name}: {path} (sha256 {current}) differs from the "
                f"{path.name} its macro was built from (sha256 "
                f"{recorded.get(path.name)}, {record_path}): regenerate the bitstream "
                f"spec and RTL from the macro's {CONFIGMEM_VIEW}/ files, or rebuild "
                "the tile"
            )
    return True


def check_configmem_records(
    macros: dict[str, tuple[Path, Path, Path]],
    remap_enabled: Callable[[str], bool],
) -> list[str]:
    """Check the tile macros' ConfigMem records against the bitstream spec's files.

    Parameters
    ----------
    macros : dict[str, tuple[Path, Path, Path]]
        Per tile with configuration bits: its macro's `final_views`, and the csv and
        ConfigMem HDL the bitstream spec reads.
    remap_enabled : Callable[[str], bool]
        Whether a tile's build config switches FABULOUS_CONFIGMEM_REMAP on. Asked only
        for tiles whose macro has no record.

    Returns
    -------
    list[str]
        Tiles built without the remap whose macro has no record (built before the
        record existed): their frame-bit order is not checked.

    Raises
    ------
    FlowException
        If a record differs from the spec's files, or a tile built with the remap has
        no record.
    """
    unrecorded = []
    for name, (final_views, csv_path, hdl_path) in macros.items():
        if check_configmem_view(name, final_views, csv_path, hdl_path):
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
