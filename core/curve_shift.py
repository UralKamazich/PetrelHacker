"""Depth shift of channels of one sleeve in an extracted cell table.

A sleeve is a stack of depth segments (the union of the cell boundaries of all models).
Shifting a channel by dz moves its boundaries by dz, so they no longer match the
segments. The sleeve is therefore re-segmented: the shifted boundaries are added to the
segment boundaries, and every new segment takes
- unshifted channels from the original segment at its centre z,
- a channel shifted by dz from the original segment at z - dz (as on the Curves page,
  where a channel is drawn at depth + shift).
Every channel stays piecewise constant exactly as in its model; nothing is interpolated.
Depth columns are recalculated for the new segments. Data shifted beyond the sleeve's
depth range is dropped; the uncovered end of a shifted channel becomes empty.
"""

from __future__ import annotations

import math
import re

import numpy as np
import pandas as pd

BOUNDARY_TOLERANCE_M = 1e-3
# Columns recalculated from the segment depths.
DEPTH_COLUMNS = {
    "TVD_top", "TVD_base", "TVD_center",
    "TVDSS_top", "TVDSS_base", "TVDSS_center",
    "Depth_KB_top", "Depth_KB_base", "Depth_KB_center",
    "Rel_TVD_top", "Rel_TVD_base", "Rel_TVD_center",
    "CellHeight", "K",
}
# Per-property diagnostic columns written by the extractor next to a property.
DIAGNOSTIC_SUFFIXES = ("_Model", "_I", "_J", "_K", "_TVD_center", "_Depth_KB")
DIAGNOSTIC_DEPTH_SUFFIXES = ("_TVD_center", "_Depth_KB")
# Two channels are on the same model grid when their change depths coincide this much.
SAME_GRID_JACCARD = 0.8
SAME_GRID_MIN_CHANGES = 5


def channel_columns(columns: list[str], shifted: str) -> list[str]:
    """The channel and its diagnostic columns (they move together)."""
    return [shifted] + [f"{shifted}{suffix}" for suffix in DIAGNOSTIC_SUFFIXES if f"{shifted}{suffix}" in columns]


def same_grid_channels(rows: pd.DataFrame, channel: str, candidates: list[str]) -> list[str]:
    """Channels of the same model as `channel`: their values change at the same depths."""
    ordered = _ordered(rows)
    reference = _change_depths(ordered, channel)
    if len(reference) < SAME_GRID_MIN_CHANGES:
        return []
    result = []
    for candidate in candidates:
        if candidate == channel:
            continue
        changes = _change_depths(ordered, candidate)
        if len(changes) < SAME_GRID_MIN_CHANGES:
            continue
        jaccard = len(reference & changes) / len(reference | changes)
        if jaccard >= SAME_GRID_JACCARD:
            result.append(candidate)
    return result


def shift_sleeve(rows: pd.DataFrame, shifts: dict[str, float]) -> pd.DataFrame:
    """Re-segment one sleeve with columns shifted by the given depths (m, + = deeper)."""
    shifts = {column: float(dz) for column, dz in shifts.items() if column in rows.columns and abs(float(dz)) > 0.0}
    ordered = _ordered(rows)
    if not shifts or ordered.empty:
        return ordered.copy()
    tops = _numeric(ordered["TVD_top"]).to_numpy(dtype=float)
    bases = _numeric(ordered["TVD_base"]).to_numpy(dtype=float)
    low, high = float(np.nanmin(tops)), float(np.nanmax(bases))

    boundaries = list(tops) + list(bases)
    for dz in set(shifts.values()):
        boundaries.extend(value + dz for value in list(tops) + list(bases))
    edges = _merge_boundaries([value for value in boundaries if low - 1e-9 <= value <= high + 1e-9])

    segments = []
    for top, base in zip(edges, edges[1:], strict=False):
        if base - top <= BOUNDARY_TOLERANCE_M / 2:
            continue
        center = (top + base) / 2.0
        source = _segment_at(tops, bases, center)
        if source is None:  # a gap in the original sleeve (e.g. skipped inactive cells)
            continue
        segments.append((top, base, source))

    by_shift: dict[float, list[str]] = {}
    for column, dz in shifts.items():
        by_shift.setdefault(dz, []).append(column)

    result_rows = []
    for index, (top, base, source) in enumerate(segments, start=1):
        row = ordered.iloc[source].to_dict()
        center = (top + base) / 2.0
        for dz, columns in by_shift.items():
            shifted_source = _segment_at(tops, bases, center - dz)
            for column in columns:
                if shifted_source is None:
                    row[column] = np.nan
                    continue
                value = ordered.iloc[shifted_source][column]
                if column.endswith(DIAGNOSTIC_DEPTH_SUFFIXES):
                    number = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
                    value = float(number) + dz if not pd.isna(number) else value
                row[column] = value
        _set_depths(row, top, base, index)
        result_rows.append(row)
    return pd.DataFrame(result_rows, columns=list(ordered.columns))


def _ordered(rows: pd.DataFrame) -> pd.DataFrame:
    return rows.assign(_order=_numeric(rows["TVD_top"])).sort_values("_order", kind="stable").drop(columns="_order").reset_index(drop=True)


def _change_depths(ordered: pd.DataFrame, column: str) -> set[float]:
    if column not in ordered.columns:
        return set()
    values = _numeric(ordered[column]).to_numpy(dtype=float)
    tops = _numeric(ordered["TVD_top"]).to_numpy(dtype=float)
    missing = np.isnan(values)
    changed = np.zeros(len(values), dtype=bool)
    changed[1:] = (missing[1:] != missing[:-1]) | (
        ~missing[1:] & ~missing[:-1] & (np.abs(np.diff(np.nan_to_num(values))) > 1e-9)
    )
    return {round(float(value), 3) for value in tops[changed]}


def _segment_at(tops: np.ndarray, bases: np.ndarray, depth: float) -> int | None:
    position = int(np.searchsorted(tops, depth, side="right")) - 1
    for candidate in (position, position - 1):
        if 0 <= candidate < len(tops) and tops[candidate] <= depth < bases[candidate]:
            return candidate
    return None


def _merge_boundaries(values: list[float]) -> list[float]:
    merged: list[float] = []
    for value in sorted(float(value) for value in values if math.isfinite(float(value))):
        if merged and value - merged[-1] <= BOUNDARY_TOLERANCE_M:
            continue
        merged.append(value)
    return merged


def _set_depths(row: dict, top: float, base: float, index: int) -> None:
    center = (top + base) / 2.0
    for prefix in ("TVD", "TVDSS"):
        for name, value in (("top", top), ("base", base), ("center", center)):
            if f"{prefix}_{name}" in row:
                row[f"{prefix}_{name}"] = value
    if "CellHeight" in row:
        row["CellHeight"] = base - top
    if "K" in row:
        row["K"] = index
    port = _to_float(row.get("TVDSS_PORT"))
    datum = _to_float(row.get("Datum_Z"))
    for name, value in (("top", top), ("base", base), ("center", center)):
        if f"Rel_TVD_{name}" in row:
            row[f"Rel_TVD_{name}"] = value - port if port is not None else ""
        if f"Depth_KB_{name}" in row:
            row[f"Depth_KB_{name}"] = value + datum if datum is not None else ""


def _to_float(value: object) -> float | None:
    number = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
    return None if pd.isna(number) else float(number)


def _numeric(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce")


def is_channel_column(column: str, all_columns: list[str], base_columns: set[str]) -> bool:
    """A property column (not geometry, identity, interval bounds or a diagnostic of another column)."""
    if column in base_columns or column in DEPTH_COLUMNS:
        return False
    if column.startswith("TVDSS_") or re.match(r"^(Well|Port|X|Y|I|J|IsActive|Datum_Z|Depth_KB_PORT)$", column):
        return False
    return not any(column.endswith(suffix) and column[: -len(suffix)] in all_columns for suffix in DIAGNOSTIC_SUFFIXES)
