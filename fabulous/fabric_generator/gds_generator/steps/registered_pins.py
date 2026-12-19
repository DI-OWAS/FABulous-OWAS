"""Restrict registered boundary pins of a `fabric_timing` release to their own flop.

A registered pin (e.g. a hard block port with a bypassable output flop that the
design always registers) has one valid path: the flop in its own tile. The
release still models one timing group per (pin, clock) in the Liberty file and
one minimum clock-to-pin entry per (pin, clock) in the minimum-delay SDC. The
filter keeps, for every registered pin, the clock whose sampled routes all stay
inside the pin's tile and drops every other clock of that pin. All other pins
keep their Liberty text unchanged.
"""

import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# FABulous tile instances and their boundary pins start with `Tile_X<x>Y<y>_`.
TILE_PREFIX = re.compile(r"(Tile_X\d+Y\d+)_")
PIN_START = re.compile(r'^\s*pin \("(?P<name>[^"]+)"\) \{\s*$')
RELATED_PIN = re.compile(r'^\s*related_pin : "(\w+)";\s*$')
SDC_LIST_HEAD = "    foreach {src pin rise_ns fall_ns} {"
SDC_LIST_TAIL = "    } {"
SDC_ENTRY_INDENT = "        "
SDC_ENTRY_FIELDS = 4


@dataclass
class RegisteredPinFilter:
    """Filtered Liberty and SDC text of one view and what was dropped.

    Attributes
    ----------
    lib : str
        Liberty text with only the own-flop timing groups of registered pins.
    sdc : str
        Minimum-delay SDC text with only the own-flop entries of registered pins.
    clocks : dict[str, str]
        Kept clock of every registered pin.
    lib_groups_dropped : int
        Liberty timing groups removed.
    sdc_entries_dropped : int
        SDC entries removed.
    """

    lib: str
    sdc: str
    clocks: dict[str, str]
    lib_groups_dropped: int
    sdc_entries_dropped: int


def tile_prefix(name: str) -> str:
    """Return the `Tile_X<x>Y<y>_` prefix of a pin or flat instance name.

    Parameters
    ----------
    name : str
        Boundary pin or flat instance name.

    Returns
    -------
    str
        The tile prefix including the trailing underscore.

    Raises
    ------
    ValueError
        If the name does not start with a tile prefix.
    """
    match = TILE_PREFIX.match(name)
    if match is None:
        raise ValueError(f"{name}: no Tile_X<x>Y<y>_ prefix")
    return match[0]


def own_flop_clocks(
    routes: list[dict[str, Any]],
    register_clocks: Mapping[str, str],
    pins: re.Pattern[str],
) -> dict[str, str]:
    """Map every registered pin to the clock of its in-tile flop route.

    Parameters
    ----------
    routes : list[dict[str, Any]]
        Sampled routes (`route_paths.json.gz` of the view).
    register_clocks : Mapping[str, str]
        Clock pin of each register (`register_clocks` of `selection.json.gz`).
    pins : re.Pattern[str]
        Registered pins (full match).

    Returns
    -------
    dict[str, str]
        Kept clock by registered pin, sorted by pin.

    Raises
    ------
    ValueError
        If a pin has no or more than one clock with an in-tile route, or a
        route leaving the tile shares the in-tile clock.
    """
    by_pin: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))
    for route in routes:
        if not pins.fullmatch(route["pin"]):
            continue
        tile = tile_prefix(route["pin"])
        inside = route["ff"].startswith(tile) and all(
            step["instance"].startswith(tile) for step in route["steps"]
        )
        by_pin[route["pin"]][register_clocks[route["ff"]]].append(inside)
    kept = {}
    for pin, by_clock in sorted(by_pin.items()):
        own = [clock for clock, flags in by_clock.items() if any(flags)]
        if len(own) != 1:
            raise ValueError(
                f"{pin}: {len(own)} clocks with an in-tile flop route, expected 1"
            )
        if not all(by_clock[own[0]]):
            raise ValueError(
                f"{pin}: a route leaving the tile shares the in-tile flop clock "
                f"{own[0]}"
            )
        kept[pin] = own[0]
    return kept


def _block_end(lines: list[str], start: int) -> int:
    """Return the index of the line closing the brace block opened on `lines[start]`.

    Parameters
    ----------
    lines : list[str]
        Liberty lines.
    start : int
        Index of the line that opens the block.

    Returns
    -------
    int
        Index of the closing line.

    Raises
    ------
    ValueError
        If the block is not closed.
    """
    depth = 0
    for i in range(start, len(lines)):
        depth += lines[i].count("{") - lines[i].count("}")
        if depth == 0:
            return i
    raise ValueError(f"Unclosed block at line {start + 1}")


def filter_lib(
    text: str,
    kept: Mapping[str, str],
    pins: re.Pattern[str],
    clocks: re.Pattern[str],
) -> tuple[str, int, int]:
    """Drop the timing groups of registered pins related to another clock.

    Parameters
    ----------
    text : str
        Liberty text of one view.
    kept : Mapping[str, str]
        Kept clock by registered pin.
    pins : re.Pattern[str]
        Registered pins (full match).
    clocks : re.Pattern[str]
        Fabric clock pins (full match).

    Returns
    -------
    tuple[str, int, int]
        Filtered text, registered pins found and timing groups dropped.

    Raises
    ------
    ValueError
        If a registered pin has no sampled route, a timing group is not related
        to exactly one fabric clock, or no group of the kept clock remains.
    """
    lines = text.split("\n")
    out: list[str] = []
    found = dropped = 0
    i = 0
    while i < len(lines):
        match = PIN_START.match(lines[i])
        if not (match and pins.fullmatch(match["name"])):
            out.append(lines[i])
            i += 1
            continue
        name = match["name"]
        if name not in kept:
            raise ValueError(f"{name}: in the lib but without sampled routes")
        end = _block_end(lines, i)
        j = i
        groups = 0
        while j <= end:
            if lines[j].strip() == "timing () {":
                group_end = _block_end(lines, j)
                related = [
                    r[1] for r in map(RELATED_PIN.match, lines[j:group_end]) if r
                ]
                if len(related) != 1 or not clocks.fullmatch(related[0]):
                    raise ValueError(
                        f"{name}: timing group related to {related}, expected one "
                        "fabric clock"
                    )
                if related[0] == kept[name]:
                    out.extend(lines[j : group_end + 1])
                    groups += 1
                else:
                    dropped += 1
                j = group_end + 1
                continue
            out.append(lines[j])
            j += 1
        if groups == 0:
            raise ValueError(f"{name}: no timing group on its flop clock {kept[name]}")
        found += 1
        i = end + 1
    return "\n".join(out), found, dropped


def filter_sdc(
    text: str, kept: Mapping[str, str], pins: re.Pattern[str]
) -> tuple[str, int]:
    """Drop the minimum clock-to-pin entries of registered pins from another clock.

    The kept entries are written one per line.

    Parameters
    ----------
    text : str
        Minimum-delay SDC text of one view.
    kept : Mapping[str, str]
        Kept clock by registered pin.
    pins : re.Pattern[str]
        Registered pins (full match).

    Returns
    -------
    tuple[str, int]
        Filtered text and entries dropped.

    Raises
    ------
    ValueError
        If the entry list is malformed or names a registered pin without
        sampled routes.
    """
    head = text.index(SDC_LIST_HEAD + "\n") + len(SDC_LIST_HEAD) + 1
    tail = text.index("\n" + SDC_LIST_TAIL + "\n", head)
    tokens = text[head:tail].split()
    if len(tokens) % SDC_ENTRY_FIELDS:
        raise ValueError(f"SDC entry list is not a multiple of {SDC_ENTRY_FIELDS}")
    entries = []
    dropped = 0
    for k in range(0, len(tokens), SDC_ENTRY_FIELDS):
        src, pin = tokens[k], tokens[k + 1]
        if pins.fullmatch(pin):
            if pin not in kept:
                raise ValueError(f"{pin}: in the SDC but without sampled routes")
            if src != kept[pin]:
                dropped += 1
                continue
        entries.append(SDC_ENTRY_INDENT + " ".join(tokens[k : k + SDC_ENTRY_FIELDS]))
    return text[:head] + "\n".join(entries) + text[tail:], dropped


def filter_registered_pins(
    lib: str,
    sdc: str,
    routes: list[dict[str, Any]],
    register_clocks: Mapping[str, str],
    pins: re.Pattern[str],
    clocks: re.Pattern[str],
    expected: int,
) -> RegisteredPinFilter:
    """Keep only the own-flop clock of every registered pin in one view.

    Parameters
    ----------
    lib : str
        Liberty text of the view.
    sdc : str
        Minimum-delay SDC text of the view.
    routes : list[dict[str, Any]]
        Sampled routes of the view.
    register_clocks : Mapping[str, str]
        Clock pin of each register.
    pins : re.Pattern[str]
        Registered pins (full match).
    clocks : re.Pattern[str]
        Fabric clock pins (full match).
    expected : int
        Number of registered pins the routes and the Liberty file must have.

    Returns
    -------
    RegisteredPinFilter
        Filtered texts, kept clocks and dropped counts.

    Raises
    ------
    ValueError
        If the number of registered pins differs from `expected`, or a check of
        the helpers fails.
    """
    kept = own_flop_clocks(routes, register_clocks, pins)
    if len(kept) != expected:
        raise ValueError(
            f"{len(kept)} registered pins with routes, expected {expected}"
        )
    lib_out, found, lib_dropped = filter_lib(lib, kept, pins, clocks)
    if found != expected:
        raise ValueError(f"{found} registered pins in the lib, expected {expected}")
    sdc_out, sdc_dropped = filter_sdc(sdc, kept, pins)
    return RegisteredPinFilter(lib_out, sdc_out, kept, lib_dropped, sdc_dropped)
