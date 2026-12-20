"""Helper utilities for GDS generation: die area, pitch, step substitution.

This module exposes utilities used by the GDS generator flows.
"""

import fnmatch
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from librelane.common.misc import Filter, slugify
from librelane.config.config import Config
from librelane.flows.flow import Flow, FlowException
from librelane.flows.sequential import Substitution, SubstitutionsObject
from librelane.logging.logger import info, warn
from librelane.state.state import State
from librelane.steps.step import Step


def get_layer_info(config: Config) -> dict[str, dict[str, tuple[Decimal, Decimal]]]:
    """Read the FP_TRACKS_INFO file and return layer information.

    Returns a dictionary mapping layer names to their cardinal directions and
    corresponding (offset, pitch) tuples.
    """
    with Path(config["FP_TRACKS_INFO"]).open() as f:
        lines = f.readlines()

    layers: dict[str, dict[str, tuple[Decimal, Decimal]]] = {}
    for line in lines:
        if line.strip() == "":
            continue
        layer, cardinal, offset, pitch = line.split()
        layers[layer] = layers.get(layer) or {}
        layers[layer][cardinal] = (Decimal(offset), Decimal(pitch))

    return layers


def get_pitch(config: Config) -> tuple[Decimal, Decimal]:
    """Read the FP_TRACKS_INFO file and return min pitches for X and Y.

    Returns a tuple (x_pitch, y_pitch) where x_pitch is the minimum pitch along X-axis
    (IO_PIN_V_LAYER X direction) and y_pitch is minimum pitch along Y-axis
    (IO_PIN_H_LAYER Y direction). The cardinal field in FP_TRACKS_INFO is expected to be
    'X' or 'Y' (case-insensitive).
    """
    layers = get_layer_info(config)

    x_pitch = layers[config["IO_PIN_V_LAYER"]]["X"][1]
    y_pitch = layers[config["IO_PIN_H_LAYER"]]["Y"][1]

    return x_pitch, y_pitch


def get_offset(config: Config) -> tuple[Decimal, Decimal]:
    """Read the FP_TRACKS_INFO file and return track offsets for X and Y.

    Returns a tuple (x_offset, y_offset) where x_offset is the track offset along X-axis
    (IO_PIN_V_LAYER X direction) and y_offset is the track offset along Y-axis
    (IO_PIN_H_LAYER Y direction). The cardinal field in FP_TRACKS_INFO is expected to be
    'X' or 'Y' (case-insensitive).
    """
    layers = get_layer_info(config)

    x_offset = layers[config["IO_PIN_V_LAYER"]]["X"][0]
    y_offset = layers[config["IO_PIN_H_LAYER"]]["Y"][0]

    return x_offset, y_offset


def round_up_decimal(value: Decimal, pitch: Decimal) -> Decimal:
    """Round up value to the next multiple of pitch."""
    if pitch == 0:
        return value
    quotient = value // pitch

    remainder = value % pitch
    if remainder > 0:
        quotient += 1
    return quotient * pitch


def round_die_dimension(dimension: Decimal, pitch: Decimal, divisions: int) -> Decimal:
    """Round `dimension` up so each of its `divisions` equal parts is pitch-aligned.

    A super tile is split into `divisions` equal parts during IO placement, so
    `dimension / divisions` (not just `dimension`) must be a `pitch` multiple.
    """
    return round_up_decimal(dimension / divisions, pitch) * divisions


def round_die_area(config: Config) -> Config:
    """Round the DIE_AREA to multiples of the minimum pitch.

    This reads the minimum pitch from FP_TRACKS_INFO and updates the config DIE_AREA to
    start at (0,0) with width/height rounded up to the next multiple of that pitch.
    """
    x_pitch, y_pitch = get_pitch(config)

    die_area = config.get("DIE_AREA")
    if die_area is None:
        raise ValueError("DIE_AREA metric not found in state.")
    _, _, width, height = die_area
    width = Decimal(width)
    height = Decimal(height)

    # Round width (X) and height (Y) to the next multiple of the
    # respective minimum pitches using pure Decimal arithmetic

    mWidth = int(config["FABULOUS_TILE_LOGICAL_WIDTH"])
    mHeight = int(config["FABULOUS_TILE_LOGICAL_HEIGHT"])
    width_rounded = round_die_dimension(width, x_pitch, mWidth)
    height_rounded = round_die_dimension(height, y_pitch, mHeight)
    info(
        f"Rounding DIE_AREA from ({width}, {height}) to "
        f"({width_rounded}, {height_rounded}) "
        f"(pitch_x={x_pitch}, pitch_y={y_pitch})"
    )
    return config.copy(DIE_AREA=(0, 0, width_rounded, height_rounded))


def get_supply_nets(config: Config) -> tuple[list[str], list[str]]:
    """Return the power and ground nets, defaulting to `VDD_PIN` and `GND_PIN`."""
    return (
        config["VDD_NETS"] or [config["VDD_PIN"]],
        config["GND_NETS"] or [config["GND_PIN"]],
    )


def parse_lef_min_spacing(lef: Path) -> dict[str, Decimal]:
    """Return the minimum spacing of every routing layer in a (tech) LEF file.

    The minimum spacing of a layer is the smallest plain `SPACING` value or the first
    value of the first `WIDTH` row of a `SPACINGTABLE PARALLELRUNLENGTH` (the
    spacing of minimum-width wires with no parallel run). Qualified rules (`RANGE`,
    `ENDOFLINE`, ...) and `LEF58` properties are not considered.

    Parameters
    ----------
    lef : Path
        Path to the LEF file.

    Returns
    -------
    dict[str, Decimal]
        Minimum spacing (um) per routing layer name.
    """
    text = re.sub(r"#[^\n]*", "", lef.read_text())
    result: dict[str, Decimal] = {}
    # a layer definition starts with "LAYER name" alone on its line (inside VIA
    # definitions the statement is "LAYER name ;")
    for m in re.finditer(
        r"^\s*LAYER\s+(\S+)\s*$(.*?)^\s*END\s+\1\b", text, re.MULTILINE | re.DOTALL
    ):
        name, body = m.group(1), m.group(2)
        if not re.search(r"^\s*TYPE\s+ROUTING\s*;", body, re.MULTILINE):
            continue
        values = [
            Decimal(v)
            for v in re.findall(r"^\s*SPACING\s+([\d.]+)\s*;", body, re.MULTILINE)
        ]
        table = re.search(
            r"SPACINGTABLE\s+PARALLELRUNLENGTH(?:\s+[\d.]+)+?\s+WIDTH\s+[\d.]+\s+([\d.]+)",
            body,
        )
        if table:
            values.append(Decimal(table.group(1)))
        if values:
            result[name] = min(values)
    return result


def get_layer_min_spacing(config: Config) -> dict[str, Decimal]:
    """Return the minimum spacing per routing layer from the tech LEF.

    The tech LEF is the `TECH_LEFS` entry matching `DEFAULT_CORNER`, as LibreLane
    selects it for its steps.

    Parameters
    ----------
    config : Config
        The configuration object from librelane.

    Returns
    -------
    dict[str, Decimal]
        Minimum spacing (um) per routing layer; empty without TECH_LEFS.

    Raises
    ------
    FlowException
        If not exactly one tech LEF matches DEFAULT_CORNER.
    """
    tech_lefs = config.get("TECH_LEFS") or {}
    corner = config.get("DEFAULT_CORNER")
    if not tech_lefs or corner is None:
        return {}
    lefs = [tech_lefs[k] for k in Filter(tech_lefs).get_matching_wildcards(corner)]
    if len(lefs) != 1:
        raise FlowException(
            f"Expected exactly one tech LEF for corner {corner}, got {len(lefs)}: "
            "the tile edge obstructions need its layer spacing"
        )
    return parse_lef_min_spacing(Path(lefs[0]))


def parse_lef_min_cuts(lef: Path) -> dict[str, list[tuple[int, Decimal]]]:
    """Return the `MINIMUMCUT` rules of every routing layer in a (tech) LEF file.

    A rule `MINIMUMCUT cuts WIDTH width ...` asks a via onto a wire at least `width`
    wide for at least `cuts` cuts. Its qualifiers (`WITHIN`, `FROMABOVE`,
    `FROMBELOW`, `LENGTH`) narrow where it applies; they are dropped, so the rule is
    applied everywhere, which never asks for fewer cuts.

    Parameters
    ----------
    lef : Path
        Path to the LEF file.

    Returns
    -------
    dict[str, list[tuple[int, Decimal]]]
        (cuts, width in um) per rule, per routing layer that has one.
    """
    text = re.sub(r"#[^\n]*", "", lef.read_text())
    result: dict[str, list[tuple[int, Decimal]]] = {}
    for m in re.finditer(
        r"^\s*LAYER\s+(\S+)\s*$(.*?)^\s*END\s+\1\b", text, re.MULTILINE | re.DOTALL
    ):
        name, body = m.group(1), m.group(2)
        if not re.search(r"^\s*TYPE\s+ROUTING\s*;", body, re.MULTILINE):
            continue
        rules = [
            (int(cuts), Decimal(width))
            for cuts, width in re.findall(
                r"^\s*MINIMUMCUT\s+(\d+)\s+WIDTH\s+([\d.]+)\b", body, re.MULTILINE
            )
        ]
        if rules:
            result[name] = rules
    return result


def get_layer_min_cuts(config: Config) -> dict[str, list[tuple[int, Decimal]]]:
    """Return the `MINIMUMCUT` rules per routing layer from the tech LEF.

    The tech LEF is the `TECH_LEFS` entry matching `DEFAULT_CORNER`, as for
    `get_layer_min_spacing`.

    Parameters
    ----------
    config : Config
        The configuration object from librelane.

    Returns
    -------
    dict[str, list[tuple[int, Decimal]]]
        (cuts, width in um) per rule, per layer; empty without TECH_LEFS.

    Raises
    ------
    FlowException
        If not exactly one tech LEF matches DEFAULT_CORNER.
    """
    tech_lefs = config.get("TECH_LEFS") or {}
    corner = config.get("DEFAULT_CORNER")
    if not tech_lefs or corner is None:
        return {}
    lefs = [tech_lefs[k] for k in Filter(tech_lefs).get_matching_wildcards(corner)]
    if len(lefs) != 1:
        raise FlowException(
            f"Expected exactly one tech LEF for corner {corner}, got {len(lefs)}: "
            "the clock via array needs its MINIMUMCUT rules"
        )
    return parse_lef_min_cuts(Path(lefs[0]))


def get_edge_obstruction_offsets(
    config: Config, layer_names: list[str]
) -> dict[str, Decimal]:
    """Return how far the tile edge obstructions move outward, per routing layer.

    Tiles abut, so a wire near a tile edge only has to keep half the layer's minimum
    spacing to the edge: the neighbour tile keeps the other half. The obstruction
    along each edge therefore starts half the minimum spacing (from the tech LEF)
    outside the die.

    Parameters
    ----------
    config : Config
        The configuration object from librelane.
    layer_names : list[str]
        The routing layers that get edge obstructions.

    Returns
    -------
    dict[str, Decimal]
        Offset (um) per layer.
    """
    spacing = get_layer_min_spacing(config)
    missing = [n for n in layer_names if n not in spacing]
    if missing:
        warn(
            f"No minimum spacing in the tech LEF for {missing}: their tile edge "
            "obstructions start at the edge (full spacing to the edge)."
        )
    return {n: spacing.get(n, Decimal(0)) / 2 for n in layer_names}


# PDN values that place the band obstructions over the parent's horizontal stripes
PDN_BAND_KEYS = (
    "PDN_HORIZONTAL_LAYER",
    "PDN_HWIDTH",
    "PDN_HSPACING",
    "PDN_HOFFSET",
    "PDN_HPITCH",
)


def get_routing_obstructions(
    config: Config,
) -> list[tuple[str, Decimal, Decimal, Decimal, Decimal]]:
    """Get the routing obstructions from the config.

    Returns a list of tuples (layer, x1, y1, x2, y2) representing the obstructions in
    the routing area.

    Parameters
    ----------
    config : Config
        The configuration object from liberlane.

    Returns
    -------
    list[tuple[str, Decimal, Decimal, Decimal, Decimal]]
        A list of obstruction tuples.

    Raises
    ------
    ValueError
        If the entry is not a valid obstruction, or if FABULOUS_PDN_BAND_OBSTRUCTIONS
        is on and a PDN_H* value is missing or the layer has no tracks.
    """
    obstructions = config.get("ROUTING_OBSTRUCTIONS") or []
    _, _, width, height = config["DIE_AREA"]
    layers = get_layer_info(config)
    parsed_obstructions = defaultdict(list)
    provided_layers = set()
    for obs in obstructions:
        if len(obs) != 5:
            raise ValueError(
                f"Invalid obstruction {obs}. Each obstruction must be a tuple of "
                "the metal layer followed by 4 decimals"
            )
        met, *box = obs
        parsed_obstructions[met].append(box)
        provided_layers.add(met)

    zero = Decimal(0)
    # thin obstructions just outside all edges (see get_edge_obstruction_offsets)
    edge_offset = get_edge_obstruction_offsets(config, list(layers))
    for layer_name, layer_data in layers.items():
        x_pitch = layer_data["X"][1]
        y_pitch = layer_data["Y"][1]
        eo = edge_offset[layer_name]

        # horizontal obstructions
        parsed_obstructions[layer_name].append((zero, -y_pitch / 2 - eo, width, -eo))
        parsed_obstructions[layer_name].append(
            (zero, height + eo, width, height + eo + y_pitch / 2)
        )

        # vertical obstructions
        parsed_obstructions[layer_name].append((-x_pitch / 2 - eo, zero, -eo, height))
        parsed_obstructions[layer_name].append(
            (width + eo, zero, width + eo + x_pitch / 2, height)
        )

    band_layer = config.get("PDN_HORIZONTAL_LAYER")
    if (
        config.get("FABULOUS_PDN_BAND_OBSTRUCTIONS")
        and band_layer not in provided_layers
    ):
        missing = [key for key in PDN_BAND_KEYS if config.get(key) is None]
        if missing:
            raise ValueError(
                f"FABULOUS_PDN_BAND_OBSTRUCTIONS needs {', '.join(missing)}"
            )
        if band_layer not in layers:
            raise ValueError(
                f"PDN_HORIZONTAL_LAYER {band_layer} is not a layer in FP_TRACKS_INFO"
            )
        obstruction_width = 2 * config["PDN_HWIDTH"] + config["PDN_HSPACING"]
        # the parent's stripes (pitch on the manufacturing grid) drift against these
        # bands
        margin = Decimal(config.get("FABULOUS_PDN_BAND_MARGIN") or 0)
        stripe_start = config["PDN_HOFFSET"]
        while stripe_start < height:
            parsed_obstructions[band_layer].append(
                (
                    0,
                    stripe_start - margin,
                    width,
                    stripe_start + obstruction_width + margin,
                )
            )
            stripe_start += config["PDN_HPITCH"]

    result = []
    for layer, boxes in parsed_obstructions.items():
        for box in boxes:
            result.append((layer, *box))

    return result


# LibreLane steps these flows replace under a new ID: lower-case old ID -> new ID
RENAMED_STEP_IDS = {"openroad.rcx": "FABulous.RCX"}


def merge_layered_substitutions(
    config_sources: list[Any],
) -> SubstitutionsObject | None:
    """Merge `meta.substituting_steps` across layered config sources.

    `Config.load()` overwrites `Config.meta` wholesale for each source in its
    configs list rather than merging, so a later source with no `meta:` key
    (e.g. a tile-specific or custom override dict) silently drops an earlier
    source's `substituting_steps`. This walks the same sources ourselves, in
    the same order, and concatenates each source's own substitutions so a
    later source's entries still apply after an earlier source's.
    """
    merged: list[tuple[str, Substitution]] = []
    for source in config_sources:
        if source is None:
            continue
        if isinstance(source, Path | str):
            if not Path(source).exists():
                # A missing base/override config file is tolerated elsewhere
                # in these flows (Config.load treats it as contributing
                # nothing), so mirror that here instead of letting
                # Config.get_meta's open() raise on a path that legitimately
                # may not exist.
                continue
            # Config.get_meta only special-cases `str`, not other PathLikes.
            source = str(source)
        meta = Config.get_meta(source)
        if not meta.substituting_steps:
            continue
        items = (
            meta.substituting_steps.items()
            if isinstance(meta.substituting_steps, dict)
            else meta.substituting_steps
        )
        for step_id, _ in items:
            # LibreLane matches step IDs case-insensitively
            old_id = step_id.lstrip("+-").lower()
            if old_id in RENAMED_STEP_IDS:
                raise FlowException(
                    f"meta.substituting_steps names '{step_id}', but this flow runs "
                    f"'{RENAMED_STEP_IDS[old_id]}' in its place: use that ID"
                )
        merged.extend(items)
    return merged or None


def _substitute_one(
    steps: list[type[Step]],
    id: str,  # noqa: A002
    with_step: Substitution,
) -> None:
    mode = "replace"
    if id.startswith("+"):
        id = id[1:]  # noqa: A001
        mode = "append"
        if with_step is None:
            raise FlowException("Cannot prepend or append None.")
    elif id.startswith("-"):
        id = id[1:]  # noqa: A001
        mode = "prepend"
        if with_step is None:
            raise FlowException("Cannot prepend or append None.")

    step_indices = [
        i
        for i, step in enumerate(steps)
        if step.id != NotImplemented and fnmatch.fnmatch(step.id.lower(), id.lower())
    ]
    if not step_indices:
        if with_step is None:
            raise FlowException(
                f"Could not remove '{id}': no steps with ID '{id}' found in loop body"
            )
        raise FlowException(
            f"Could not {mode} '{id}' with '{with_step}': no steps with ID "
            f"'{id}' found in loop body."
        )

    if with_step is None:
        for index in reversed(step_indices):
            del steps[index]
        return

    resolved_step = with_step
    if isinstance(resolved_step, str):
        found = Step.factory.get(resolved_step)
        if found is None:
            raise FlowException(
                f"Could not {mode} '{id}' with '{resolved_step}': no replacement "
                f"step with ID '{resolved_step}' found."
            )
        resolved_step = found

    for i in step_indices:
        if mode == "replace":
            steps[i] = resolved_step
        elif mode == "append":
            steps.insert(i + 1, resolved_step)
        elif mode == "prepend":
            steps.insert(i, resolved_step)


def apply_step_substitutions(
    steps: list[type[Step]],
    substitutions: SubstitutionsObject,
) -> list[type[Step]]:
    """Apply LibreLane-style step substitutions to a nested step list.

    LibreLane's `SequentialFlow.Substitute`/`meta.substituting_steps` only walks
    a flow's top-level `Steps` list, so it cannot see steps nested inside a
    `WhileStep` (a FABulous-authored composite, not a LibreLane built-in). This
    reproduces the same matching/replace semantics for that nested list, so
    `gds_config.yaml` can target loop-internal steps with identical syntax.

    Parameters
    ----------
    steps : list[type[Step]]
        The loop body to substitute into. Not mutated; a copy is returned.
    substitutions : SubstitutionsObject
        A dict or list of (id, step) tuples, using the same syntax as
        LibreLane's `meta.substituting_steps`: a bare id replaces, `+id`
        appends after, `-id` prepends before, and a `None` value removes.

    Returns
    -------
    list[type[Step]]
        The resulting step list.
    """
    result = list(steps)
    items = substitutions.items() if isinstance(substitutions, dict) else substitutions
    for id, with_step in items:  # noqa: A001
        _substitute_one(result, id, with_step)
    return result


def start_flow(
    flow: Flow,
    *,
    frm: str | None = None,
    run_tag: str | None = None,
    last_run: bool = False,
    fork_tag: str | None = None,
) -> State:
    """Start `flow`, forking the selected run when starting from a step.

    With `frm` and one of `run_tag` or `last_run`, the run they select is forked:
    `frm` gets the `state_in.json` it had there and runs in a new run directory,
    leaving the source run untouched. Every other combination goes to
    `Flow.start` unchanged, which rejects `run_tag` together with `last_run`.

    Parameters
    ----------
    flow : Flow
        The flow to start.
    frm : str | None
        LibreLane step ID to start from.
    run_tag : str | None
        Run directory under `runs/` to fork, or to create or resume without `frm`.
    last_run : bool
        Select the newest run under `runs/`.
    fork_tag : str | None
        Run directory of the fork; default: LibreLane's time stamp.

    Returns
    -------
    State
        The final state of the flow.
    """
    if frm is None or bool(run_tag) == last_run:
        return flow.start(tag=run_tag, last_run=last_run, frm=frm)

    runs_dir = Path(flow.design_dir) / "runs"
    if run_tag is None:
        source = max(runs_dir.iterdir(), key=lambda run: run.stat().st_mtime)
    else:
        source = runs_dir / run_tag
    # A run resumed in place can hold the same step twice; the latest one wins.
    step_dir = max(
        source.glob(f"[0-9]*-{slugify(frm)}"),
        key=lambda step: int(step.name.split("-", maxsplit=1)[0]),
    )
    state = State.loads((step_dir / "state_in.json").read_text())
    info(f"Forking '{source.name}' at '{frm}' into a new run.")
    return flow.start(with_initial_state=state, frm=frm, tag=fork_tag)
