from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import re
from threading import RLock
from typing import Callable

import numpy as np
import pandas as pd

from core.exporter import StreamingCsvExporter, StreamingXlsxExporter
from core.grid_indexer import FastGridIndexer
from core.model_section import _geometry_column_depths_at_xy
from core.model_reader import open_model_reader
from core.property_extractor import (
    CancelCallback,
    ExtractionStats,
    INTERVAL_BOUNDARY_COLUMNS,
    LogCallback,
    ProgressCallback,
    _cell_center as _depth_cell_center,
    _is_blank_property_value,
    _numeric_or_blank,
    _relative_depth as _depth_relative_depth,
    transform_property_value,
)
from core.resqml_reader import GridInfo, PropertyInfo


PORT_DEPTH_COLUMN = "TVDSS_PORT"
DEPTH_BOUNDARY_TOLERANCE_M = 1e-3
MIN_PROPERTY_VALID_OVERLAP_FRACTION = 0.5


@dataclass(frozen=True)
class ExtractionModelSpec:
    path: str
    selected_property_uuids: list[str] = field(default_factory=list)
    depth_offset: float = 0.0
    label: str = ""
    grid_uuid: str | None = None


@dataclass
class MultiModelMetadata:
    primary_path: str
    primary_h5_path: str | None
    primary_grid_title: str
    primary_grid_uuid: str
    primary_grid_shape: tuple[int | None, int | None, int | None]
    selected_property_titles: list[str]


@dataclass
class ModelContext:
    spec: ExtractionModelSpec
    label: str
    reader: object
    indexer: FastGridIndexer
    properties: list[PropertyInfo]
    output_names: dict[str, str]
    lock: RLock = field(default_factory=RLock, repr=False)


class MultiModelPropertyExtractor:
    def __init__(
        self,
        specs: list[ExtractionModelSpec],
        *,
        skip_inactive: bool = True,
        write_diagnostics: bool = True,
        parallel_workers: int = 1,
    ) -> None:
        self.specs = [spec for spec in specs if spec.path.strip()]
        self.skip_inactive = skip_inactive
        self.write_diagnostics = write_diagnostics
        self.parallel_workers = max(1, int(parallel_workers or 1))
        self.contexts: list[ModelContext] = []
        self.metadata: MultiModelMetadata | None = None
        self.well_depth_datums: dict[str, float] = {}

    def open(self, log_callback: LogCallback | None = None) -> None:
        if not self.specs:
            raise ValueError("No model paths configured.")
        if not any(spec.selected_property_uuids for spec in self.specs):
            raise ValueError("Select at least one property in one model.")

        raw_contexts: list[tuple[ExtractionModelSpec, object, FastGridIndexer, list[PropertyInfo]]] = []
        well_depth_datums: dict[str, float] = {}
        selected_titles: list[str] = []
        for model_index, spec in enumerate(self.specs, start=1):
            _log(log_callback, f"Opening model {model_index}: {spec.path}")
            reader = open_model_reader(spec.path)
            grids = reader.list_grids()
            if not grids:
                raise ValueError(f"No grids found in model {model_index}: {spec.path}")
            grid = _select_grid(grids, spec.grid_uuid, model_index)
            reader.select_grid(grid.uuid)
            if getattr(reader, "backend", "") == "rescue":
                _log(
                    log_callback,
                    "Warning: Rescue support decodes compact property streams and uses regular XY indexing; "
                    "TVD cell geometry is decoded from Rescue Z interfaces.",
                )
            _log(log_callback, f"Building XY index for model {model_index}...")
            indexer = FastGridIndexer(reader, grid)
            indexer.build_column_index()
            selected = _selected_properties(reader.list_properties(), spec.selected_property_uuids)
            well_depth_datums.update(_well_depth_datums_from_reader(reader))
            raw_contexts.append((spec, reader, indexer, selected))
            selected_titles.extend(prop.title for prop in selected)

        title_counts: dict[str, int] = {}
        for title in selected_titles:
            title_counts[title] = title_counts.get(title, 0) + 1

        output_names_seen: set[str] = set()
        contexts: list[ModelContext] = []
        for model_index, (spec, reader, indexer, properties) in enumerate(raw_contexts, start=1):
            label = spec.label.strip() or f"M{model_index}"
            output_names: dict[str, str] = {}
            for prop in properties:
                base_name = prop.title if title_counts.get(prop.title, 0) == 1 else f"{label}_{prop.title}"
                output_names[prop.uuid] = _unique_name(base_name, output_names_seen)
            contexts.append(
                ModelContext(
                    spec=spec,
                    label=label,
                    reader=reader,
                    indexer=indexer,
                    properties=properties,
                    output_names=output_names,
                )
            )
        self.contexts = contexts
        self.well_depth_datums = well_depth_datums
        if well_depth_datums:
            _log(log_callback, f"Loaded well depth datums: {len(well_depth_datums)} aliases")

        primary_reader = contexts[0].reader
        primary_grid = primary_reader.list_grids()[0]
        primary_shape = primary_reader.get_grid_shape()
        self.metadata = MultiModelMetadata(
            primary_path=str(primary_reader.epc_path),
            primary_h5_path=str(primary_reader.h5_path) if primary_reader.h5_path else None,
            primary_grid_title=primary_grid.title,
            primary_grid_uuid=primary_grid.uuid,
            primary_grid_shape=(primary_shape[0], primary_shape[1], _max_nk(contexts)),
            selected_property_titles=[name for context in contexts for name in context.output_names.values()],
        )

    def extract_to_csv(
        self,
        sleeves_df: pd.DataFrame,
        output_path: str | Path,
        progress_callback: ProgressCallback | None = None,
        log_callback: LogCallback | None = None,
        cancel_callback: CancelCallback | None = None,
    ) -> ExtractionStats:
        return self._extract(sleeves_df, output_path, StreamingCsvExporter, progress_callback, log_callback, cancel_callback)

    def extract_to_xlsx(
        self,
        sleeves_df: pd.DataFrame,
        output_path: str | Path,
        progress_callback: ProgressCallback | None = None,
        log_callback: LogCallback | None = None,
        cancel_callback: CancelCallback | None = None,
    ) -> ExtractionStats:
        return self._extract(sleeves_df, output_path, StreamingXlsxExporter, progress_callback, log_callback, cancel_callback)

    def output_columns(self) -> list[str]:
        property_columns = [
            column
            for context in self.contexts
            for column in _property_output_columns(context, include_diagnostics=self.write_diagnostics)
        ]
        return [
            "Well",
            "Port",
            "X",
            "Y",
            PORT_DEPTH_COLUMN,
            *INTERVAL_BOUNDARY_COLUMNS,
            "Datum_Z",
            "Depth_KB_PORT",
            "I",
            "J",
            "K",
            "IsActive",
            "TVDSS_top",
            "TVDSS_base",
            "TVDSS_center",
            "TVD_top",
            "TVD_base",
            "TVD_center",
            "Depth_KB_top",
            "Depth_KB_base",
            "Depth_KB_center",
            "Rel_TVD_top",
            "Rel_TVD_base",
            "Rel_TVD_center",
            "CellHeight",
            "CellSizeI",
            "CellSizeJ",
            "CellAreaXY",
        ] + property_columns

    def _extract(
        self,
        sleeves_df: pd.DataFrame,
        output_path: str | Path,
        exporter_cls,
        progress_callback: ProgressCallback | None,
        log_callback: LogCallback | None,
        cancel_callback: CancelCallback | None,
    ) -> ExtractionStats:
        if not self.contexts:
            self.open(log_callback)
        stats = ExtractionStats(sleeves_total=len(sleeves_df), started=datetime.now())
        property_columns = [name for context in self.contexts for name in context.output_names.values()]
        _log(log_callback, f"Selected properties: {', '.join(property_columns)}")
        _log(log_callback, f"Property diagnostics: {'enabled' if self.write_diagnostics else 'disabled'}")
        if self.parallel_workers > 1:
            _log(log_callback, f"Parallel sleeve workers: {self.parallel_workers}")
        for context in self.contexts:
            prepare = getattr(context.reader, "prepare_columns", None)
            if callable(prepare):
                xy = sleeves_df[["X", "Y"]].apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float)
                matches = context.indexer.find_columns(xy)
                columns = {(match.i, match.j) for match in matches if match is not None}
                _log(log_callback, f"Reading {len(columns)} columns: {context.label}")
                prepare(columns, [prop.uuid for prop in context.properties])
        _log(log_callback, f"Writing output: {output_path}")

        with exporter_cls(output_path, self.output_columns()) as exporter:
            sleeve_items = list(enumerate(sleeves_df.itertuples(index=False), start=1))
            if self.parallel_workers <= 1:
                for sleeve_index, sleeve in sleeve_items:
                    if cancel_callback and cancel_callback():
                        stats.warnings.append("Extraction cancelled by user.")
                        break
                    result = self._extract_sleeve(sleeve_index, sleeve, cancel_requested=False)
                    _write_sleeve_result(result, exporter, stats, log_callback)
                    _progress(progress_callback, sleeve_index, stats.sleeves_total)
            else:
                executor = ThreadPoolExecutor(max_workers=self.parallel_workers)
                futures = {
                    executor.submit(self._extract_sleeve, sleeve_index, sleeve, cancel_requested=False): sleeve_index
                    for sleeve_index, sleeve in sleeve_items
                }
                completed_results: dict[int, SleeveExtractionResult] = {}
                next_to_write = 1
                completed_count = 0
                try:
                    for future in as_completed(futures):
                        if cancel_callback and cancel_callback():
                            stats.warnings.append("Extraction cancelled by user.")
                            break
                        result = future.result()
                        completed_count += 1
                        completed_results[result.sleeve_index] = result
                        while next_to_write in completed_results:
                            _write_sleeve_result(completed_results.pop(next_to_write), exporter, stats, log_callback)
                            next_to_write += 1
                        _progress(progress_callback, completed_count, stats.sleeves_total)
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)

        stats.finished = datetime.now()
        return stats

    def model_coverage(self, sleeves_df: pd.DataFrame) -> list[dict]:
        """Count sleeves that fall inside each model's grid footprint.

        Sleeves outside a model get empty values for all of its properties.
        """
        if not self.contexts:
            raise ValueError("Models are not opened.")
        xy = np.column_stack(
            [
                pd.to_numeric(sleeves_df["X"], errors="coerce").to_numpy(dtype=float),
                pd.to_numeric(sleeves_df["Y"], errors="coerce").to_numpy(dtype=float),
            ]
        )
        coverage = []
        for context in self.contexts:
            with context.lock:
                matches = context.indexer.find_columns(xy)
            coverage.append(
                {
                    "label": context.label,
                    "gridTitle": context.indexer.grid.title,
                    "properties": list(context.output_names.values()),
                    "inside": sum(match is not None for match in matches),
                    "total": len(matches),
                }
            )
        return coverage

    def _extract_sleeve(self, sleeve_index: int, sleeve, *, cancel_requested: bool) -> "SleeveExtractionResult":
        well = _row_value(sleeve, "Well")
        port = _row_value(sleeve, "Port")
        legacy_id = _row_value(sleeve, "Sleeve_ID")
        display_id = f"{well}_{port}" if well != "" or port != "" else str(legacy_id)
        x = float(getattr(sleeve, "X"))
        y = float(getattr(sleeve, "Y"))
        port_tvd = _numeric_or_blank(getattr(sleeve, PORT_DEPTH_COLUMN, ""))
        interval_boundaries = {
            column: _numeric_or_blank(getattr(sleeve, column, ""))
            for column in INTERVAL_BOUNDARY_COLUMNS
        }
        datum_z = _datum_for_well(self.well_depth_datums, well)
        model_columns = [_load_model_column(context, x, y) for context in self.contexts]
        if not any(model_columns):
            warning = f"Sleeve {display_id} is outside all model grid footprints."
            return SleeveExtractionResult(
                sleeve_index=sleeve_index,
                display_id=display_id,
                rows=[],
                skipped_inactive_cells=0,
                outside_grid=True,
                warning=warning,
                log_message=f"Sleeve outside all model grids: {display_id}",
            )

        rows = []
        skipped_inactive_cells = 0
        depth_segments = _union_depth_segments(
            [column for column in model_columns if column is not None],
            preserve_interfaces=any(getattr(ctx.reader, "backend", "") == "tnavigator" for ctx in self.contexts),
        )
        for segment_index, (target_top, target_base) in enumerate(depth_segments, start=1):
            geometry_source = _geometry_source_for_segment(model_columns, target_top, target_base)
            active_values = [
                _is_active(column, k, _blank_values(context))
                for context, column in zip(self.contexts, model_columns, strict=False)
                if column is not None
                for k in [_find_depth_k(column, (target_top + target_base) / 2.0)]
                if k is not None
            ]
            is_active = any(active_values)
            row = {
                "Well": well,
                "Port": port,
                "X": x,
                "Y": y,
                PORT_DEPTH_COLUMN: port_tvd,
                **interval_boundaries,
                "Datum_Z": datum_z,
                "Depth_KB_PORT": _depth_kb(port_tvd, datum_z),
                "I": "" if geometry_source is None else geometry_source[0].i + 1,
                "J": "" if geometry_source is None else geometry_source[0].j + 1,
                "K": segment_index,
                "IsActive": is_active,
                "TVDSS_top": target_top,
                "TVDSS_base": target_base,
                "TVDSS_center": _depth_cell_center(target_top, target_base),
                "TVD_top": target_top,
                "TVD_base": target_base,
                "TVD_center": _depth_cell_center(target_top, target_base),
                "Depth_KB_top": _depth_kb(target_top, datum_z),
                "Depth_KB_base": _depth_kb(target_base, datum_z),
                "Depth_KB_center": _depth_kb(_depth_cell_center(target_top, target_base), datum_z),
                "Rel_TVD_top": _depth_relative_depth(target_top, port_tvd),
                "Rel_TVD_base": _depth_relative_depth(target_base, port_tvd),
                "Rel_TVD_center": _depth_relative_depth(_depth_cell_center(target_top, target_base), port_tvd),
                "CellHeight": abs(target_base - target_top),
                "CellSizeI": "" if geometry_source is None else geometry_source[1].get("CellSizeI", ""),
                "CellSizeJ": "" if geometry_source is None else geometry_source[1].get("CellSizeJ", ""),
                "CellAreaXY": "" if geometry_source is None else geometry_source[1].get("CellAreaXY", ""),
            }

            any_property_value = False
            for context, column in zip(self.contexts, model_columns, strict=False):
                secondary_values = _blank_values_for_context(context, include_diagnostics=self.write_diagnostics)
                if column is not None:
                    secondary_values = _property_values_for_interval(
                        context,
                        column,
                        target_top,
                        target_base,
                        skip_inactive=self.skip_inactive,
                        datum_z=datum_z,
                        allow_nearest=False,
                        include_diagnostics=self.write_diagnostics,
                    )
                property_value_names = set(context.output_names.values())
                any_property_value = any_property_value or any(
                    not _is_blank_property_value(secondary_values.get(name, ""))
                    for name in property_value_names
                )
                row.update(secondary_values)

            if self.skip_inactive and not is_active and not any_property_value:
                skipped_inactive_cells += 1
                continue
            rows.append(row)

        return SleeveExtractionResult(
            sleeve_index=sleeve_index,
            display_id=display_id,
            rows=rows,
            skipped_inactive_cells=skipped_inactive_cells,
            outside_grid=False,
            warning="",
            log_message="",
        )


@dataclass
class LoadedColumn:
    i: int
    j: int
    geometry: dict[str, list[float]]
    active: object | None
    property_columns: dict[str, object]
    depth_index: "DepthIndex" = field(init=False)

    def __post_init__(self) -> None:
        self.depth_index = _build_depth_index(self.geometry)


@dataclass(frozen=True)
class DepthIndex:
    lows: np.ndarray
    highs: np.ndarray
    centers: np.ndarray
    order: np.ndarray
    median_height: float


@dataclass(frozen=True)
class SleeveExtractionResult:
    sleeve_index: int
    display_id: str
    rows: list[dict]
    skipped_inactive_cells: int
    outside_grid: bool
    warning: str
    log_message: str


def _write_sleeve_result(
    result: SleeveExtractionResult,
    exporter,
    stats: ExtractionStats,
    log_callback: LogCallback | None,
) -> None:
    if result.outside_grid:
        stats.sleeves_outside_grid += 1
        stats.warnings.append(result.warning)
        _log(log_callback, result.log_message)
        return

    stats.sleeves_inside_grid += 1
    exporter.write_rows(result.rows)
    stats.extracted_rows += len(result.rows)
    stats.skipped_inactive_cells += result.skipped_inactive_cells
    _log(log_callback, f"{result.display_id}: wrote {len(result.rows)} rows")


def _load_model_column(context: ModelContext, x: float, y: float) -> LoadedColumn | None:
    with context.lock:
        match = context.indexer.find_column(x, y)
        if match is None:
            return None
        geometry = _normalize_geometry_column(
            context.reader.get_cell_geometry_column(match.i, match.j),
            x,
            y,
        )
        if context.spec.depth_offset:
            geometry = _offset_geometry(geometry, context.spec.depth_offset)
        return LoadedColumn(
            i=match.i,
            j=match.j,
            geometry=geometry,
            active=context.reader.get_cell_active_column(match.i, match.j),
            property_columns={
                prop.uuid: context.reader.get_property_column_values(prop.uuid, match.i, match.j)
                for prop in context.properties
            },
        )


def _normalize_geometry_column(geometry: dict, x: float, y: float) -> dict[str, list[float]]:
    if "TVD_top" in geometry and "TVD_base" in geometry:
        return {key: list(values) for key, values in geometry.items() if key != "points"}
    if "points" not in geometry:
        raise ValueError("Model cell geometry contains neither TVD intervals nor corner points.")

    points = np.asarray(geometry["points"], dtype=float)
    if points.ndim != 3 or points.shape[1:] != (4, 3) or points.shape[0] < 2:
        raise ValueError(f"Unsupported model cell geometry shape: {points.shape}")

    depths = _geometry_column_depths_at_xy(geometry, x, y)
    tops = depths["TVD_top"]
    bases = depths["TVD_base"]
    size_i: list[float] = []
    size_j: list[float] = []
    area_xy: list[float] = []
    for top, base in zip(points[:-1], points[1:], strict=False):
        size_i.append(
            float(
                np.nanmean(
                    [
                        np.linalg.norm(top[0, :2] - top[1, :2]),
                        np.linalg.norm(top[2, :2] - top[3, :2]),
                        np.linalg.norm(base[0, :2] - base[1, :2]),
                        np.linalg.norm(base[2, :2] - base[3, :2]),
                    ]
                )
            )
        )
        size_j.append(
            float(
                np.nanmean(
                    [
                        np.linalg.norm(top[0, :2] - top[2, :2]),
                        np.linalg.norm(top[1, :2] - top[3, :2]),
                        np.linalg.norm(base[0, :2] - base[2, :2]),
                        np.linalg.norm(base[1, :2] - base[3, :2]),
                    ]
                )
            )
        )
        polygon = top[[0, 1, 3, 2], :2]
        area_xy.append(
            float(
                0.5
                * abs(
                    np.dot(polygon[:, 0], np.roll(polygon[:, 1], -1))
                    - np.dot(polygon[:, 1], np.roll(polygon[:, 0], -1))
                )
            )
        )

    return {
        "TVD_top": tops,
        "TVD_base": bases,
        "CellHeight": [abs(float(base) - float(top)) for top, base in zip(tops, bases, strict=False)],
        "CellSizeI": size_i,
        "CellSizeJ": size_j,
        "CellAreaXY": area_xy,
    }


def _property_values_for_k(context: ModelContext, column: LoadedColumn, k: int) -> dict[str, object]:
    values: dict[str, object] = {}
    for prop in context.properties:
        raw_value = column.property_columns[prop.uuid][k]
        raw_value = raw_value.item() if hasattr(raw_value, "item") else raw_value
        values[context.output_names[prop.uuid]] = transform_property_value(prop, raw_value)
    return values


def _property_values_for_interval(
    context: ModelContext,
    column: LoadedColumn,
    target_top: float,
    target_base: float,
    *,
    skip_inactive: bool,
    datum_z: float | str = "",
    allow_nearest: bool = True,
    include_diagnostics: bool = True,
) -> dict[str, object]:
    samples: dict[str, list[tuple[object, float, int]]] = {prop.uuid: [] for prop in context.properties}
    overlaps = _overlapping_cells(column, target_top, target_base)
    total_overlap_weight = sum(float(weight) for _k, weight in overlaps)
    for k, weight in overlaps:
        values = _property_values_for_k(context, column, k)
        if skip_inactive and not _is_active(column, k, values):
            continue
        for prop in context.properties:
            output_name = context.output_names[prop.uuid]
            value = values.get(output_name, "")
            if not _is_blank_property_value(value):
                samples[prop.uuid].append((value, weight, k))

    if not any(samples.values()):
        if overlaps or not allow_nearest:
            return _blank_values_for_context(context, include_diagnostics=include_diagnostics)
        nearest_k = _find_depth_k(column, (min(target_top, target_base) + max(target_top, target_base)) / 2.0)
        if nearest_k is None:
            return _blank_values_for_context(context, include_diagnostics=include_diagnostics)
        values = _property_values_for_k(context, column, nearest_k)
        if skip_inactive and not _is_active(column, nearest_k, values):
            return _blank_values_for_context(context, include_diagnostics=include_diagnostics)
        if include_diagnostics:
            values.update(_property_diagnostics_for_k(context, column, nearest_k, values, datum_z))
        return values

    result: dict[str, object] = {}
    for prop in context.properties:
        output_name = context.output_names[prop.uuid]
        prop_samples = samples[prop.uuid]
        valid_weight = sum(float(weight) for _value, weight, _k in prop_samples)
        if total_overlap_weight > 0.0 and valid_weight < total_overlap_weight * MIN_PROPERTY_VALID_OVERLAP_FRACTION:
            result[output_name] = ""
            if include_diagnostics:
                result.update(_blank_property_diagnostics_for_name(output_name))
            continue
        result[output_name] = _aggregate_property_samples(
            prop,
            [(value, weight) for value, weight, _k in prop_samples],
        )
        if include_diagnostics:
            result.update(_property_diagnostics_for_samples(context, column, prop, prop_samples, datum_z))
    return result


def _aggregate_property_samples(prop: PropertyInfo, samples: list[tuple[object, float]]) -> object:
    if not samples:
        return ""
    if _is_discrete_property(prop):
        return _dominant_value(samples)
    numeric_values: list[tuple[float, float]] = []
    for value, weight in samples:
        numeric = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
        if not pd.isna(numeric):
            numeric_values.append((float(numeric), float(weight)))
    if numeric_values:
        total_weight = sum(weight for _value, weight in numeric_values)
        if total_weight > 0.0:
            return sum(value * weight for value, weight in numeric_values) / total_weight
    return _dominant_value(samples)


def _dominant_value(samples: list[tuple[object, float]]) -> object:
    weights: dict[object, float] = {}
    first_seen: dict[object, int] = {}
    for index, (value, weight) in enumerate(samples):
        weights[value] = weights.get(value, 0.0) + float(weight)
        first_seen.setdefault(value, index)
    return max(weights, key=lambda value: (weights[value], -first_seen[value]))


def _is_discrete_property(prop: PropertyInfo) -> bool:
    text = " ".join(
        str(value or "").lower()
        for value in (prop.property_type, prop.property_kind, prop.uom, prop.title)
    )
    return "discrete" in text or "categorical" in text or "lith" in text or "facies" in text


def _select_grid(grids: list[GridInfo], grid_uuid: str | None, model_index: int) -> GridInfo:
    if grid_uuid:
        normalized = grid_uuid.lower()
        for grid in grids:
            if grid.uuid.lower() == normalized:
                return grid
        raise ValueError(f"Selected grid was not found in model {model_index}: {grid_uuid}")
    if len(grids) > 1:
        titles = ", ".join(grid.title or grid.uuid for grid in grids[:5])
        raise ValueError(f"Model {model_index} has multiple grids. Select one internal model: {titles}")
    return grids[0]


def _blank_values(context: ModelContext) -> dict[str, str]:
    return {name: "" for name in context.output_names.values()}


def _blank_values_for_context(context: ModelContext, *, include_diagnostics: bool) -> dict[str, str]:
    return _blank_values_with_diagnostics(context) if include_diagnostics else _blank_values(context)


def _blank_values_with_diagnostics(context: ModelContext) -> dict[str, str]:
    values = _blank_values(context)
    values.update(_blank_property_diagnostics(context))
    return values


def _blank_property_diagnostics(context: ModelContext) -> dict[str, str]:
    blanks: dict[str, str] = {}
    for output_name in context.output_names.values():
        blanks.update(_blank_property_diagnostics_for_name(output_name))
    return blanks


def _blank_property_diagnostics_for_name(output_name: str) -> dict[str, str]:
    return {
        f"{output_name}_Model": "",
        f"{output_name}_I": "",
        f"{output_name}_J": "",
        f"{output_name}_K": "",
        f"{output_name}_TVD_center": "",
        f"{output_name}_Depth_KB": "",
    }


def _property_output_columns(context: ModelContext, *, include_diagnostics: bool) -> list[str]:
    columns: list[str] = []
    for output_name in context.output_names.values():
        columns.append(output_name)
        if include_diagnostics:
            columns.extend(
                [
                    f"{output_name}_Model",
                    f"{output_name}_I",
                    f"{output_name}_J",
                    f"{output_name}_K",
                    f"{output_name}_TVD_center",
                    f"{output_name}_Depth_KB",
                ]
            )
    return columns


def _property_diagnostics_for_samples(
    context: ModelContext,
    column: LoadedColumn,
    prop: PropertyInfo,
    samples: list[tuple[object, float, int]],
    datum_z: float | str = "",
) -> dict[str, object]:
    output_name = context.output_names[prop.uuid]
    if not samples:
        return _blank_property_diagnostics_for_name(output_name)
    _index, (_value, _weight, k) = max(
        enumerate(samples),
        key=lambda indexed_sample: (float(indexed_sample[1][1]), -indexed_sample[0]),
    )
    return _property_diagnostics_for_property(context, column, output_name, k, _value, datum_z)


def _property_diagnostics_for_k(
    context: ModelContext,
    column: LoadedColumn,
    k: int,
    values: dict[str, object],
    datum_z: float | str = "",
) -> dict[str, object]:
    diagnostics: dict[str, object] = {}
    for prop in context.properties:
        output_name = context.output_names[prop.uuid]
        diagnostics.update(
            _property_diagnostics_for_property(context, column, output_name, k, values.get(output_name, ""), datum_z)
        )
    return diagnostics


def _property_diagnostics_for_property(
    context: ModelContext,
    column: LoadedColumn,
    output_name: str,
    k: int,
    value: object,
    datum_z: float | str = "",
) -> dict[str, object]:
    if _is_blank_property_value(value):
        return _blank_property_diagnostics_for_name(output_name)
    return {
        f"{output_name}_Model": context.label,
        f"{output_name}_I": column.i + 1,
        f"{output_name}_J": column.j + 1,
        f"{output_name}_K": k + 1,
        f"{output_name}_TVD_center": _cell_center(column.geometry, k),
        f"{output_name}_Depth_KB": _depth_kb(_cell_center(column.geometry, k), datum_z),
    }


def _is_active(column: LoadedColumn, k: int, values: dict[str, object]) -> bool:
    if column.active is None:
        return any(not _is_blank_property_value(value) for value in values.values())
    return bool(column.active[k])


def _find_depth_k(column_or_geometry: LoadedColumn | dict[str, list[float]], target_center: float) -> int | None:
    if isinstance(column_or_geometry, LoadedColumn):
        return _find_depth_k_indexed(column_or_geometry.depth_index, target_center)
    return _find_depth_k_indexed(_build_depth_index(column_or_geometry), target_center)


def _find_depth_k_indexed(index: DepthIndex, target_center: float) -> int | None:
    if index.lows.size == 0:
        return None
    target = float(target_center)
    pos = int(np.searchsorted(index.lows, target, side="right")) - 1
    candidates = []
    for candidate_pos in (pos - 1, pos, pos + 1):
        if 0 <= candidate_pos < index.lows.size:
            k = int(index.order[candidate_pos])
            low = float(index.lows[candidate_pos])
            high = float(index.highs[candidate_pos])
            center = float(index.centers[candidate_pos])
            distance = abs(center - target)
            if low <= target <= high:
                candidates.append((distance, k))
    if candidates:
        return min(candidates)[1]

    nearest_positions = [candidate_pos for candidate_pos in (pos, pos + 1) if 0 <= candidate_pos < index.lows.size]
    if not nearest_positions:
        return None
    nearest = min(
        (abs(float(index.centers[candidate_pos]) - target), int(index.order[candidate_pos]))
        for candidate_pos in nearest_positions
    )
    return nearest[1] if nearest[0] <= index.median_height / 2.0 else None


def _overlapping_cells(column_or_geometry: LoadedColumn | dict[str, list[float]], target_top: float, target_base: float) -> list[tuple[int, float]]:
    index = column_or_geometry.depth_index if isinstance(column_or_geometry, LoadedColumn) else _build_depth_index(column_or_geometry)
    target_low = min(float(target_top), float(target_base))
    target_high = max(float(target_top), float(target_base))
    if target_high <= target_low or index.lows.size == 0:
        return []

    start = int(np.searchsorted(index.highs, target_low, side="right"))
    end = int(np.searchsorted(index.lows, target_high, side="left"))
    overlaps: list[tuple[int, float]] = []
    for candidate_pos in range(start, max(start, end)):
        low = float(index.lows[candidate_pos])
        high = float(index.highs[candidate_pos])
        overlap = max(0.0, min(target_high, high) - max(target_low, low))
        if overlap > 0.0:
            overlaps.append((int(index.order[candidate_pos]), overlap))
    return overlaps


def _build_depth_index(geometry: dict[str, list[float]]) -> DepthIndex:
    intervals: list[tuple[float, float, int]] = []
    for k, (top, base) in enumerate(zip(geometry["TVD_top"], geometry["TVD_base"], strict=False)):
        try:
            top_value = float(top)
            base_value = float(base)
        except (TypeError, ValueError):
            continue
        if pd.isna(top_value) or pd.isna(base_value):
            continue
        intervals.append((min(top_value, base_value), max(top_value, base_value), k))
    if not intervals:
        empty = np.asarray([], dtype=float)
        return DepthIndex(lows=empty, highs=empty, centers=empty, order=np.asarray([], dtype=int), median_height=0.0)

    intervals.sort(key=lambda item: item[0])
    lows = np.asarray([item[0] for item in intervals], dtype=float)
    highs = np.asarray([item[1] for item in intervals], dtype=float)
    centers = (lows + highs) / 2.0
    order = np.asarray([item[2] for item in intervals], dtype=int)
    heights = np.abs(highs - lows)
    median_height = float(np.median(heights)) if heights.size else 0.0
    return DepthIndex(lows=lows, highs=highs, centers=centers, order=order, median_height=median_height)


def _union_depth_segments(
    columns: list[LoadedColumn], *, preserve_interfaces: bool = False
) -> list[tuple[float, float]]:
    boundaries: list[float] = []
    for column in columns:
        boundaries.extend(float(value) for value in column.geometry["TVD_top"])
        boundaries.extend(float(value) for value in column.geometry["TVD_base"])
    unique_boundaries = _merge_depth_boundaries(boundaries, preserve_interfaces=preserve_interfaces)
    return [
        (float(top), float(base))
        for top, base in zip(unique_boundaries, unique_boundaries[1:], strict=False)
        if base > top
    ]


def _merge_depth_boundaries(boundaries: list[float], *, preserve_interfaces: bool = False) -> list[float]:
    finite = sorted(value for value in boundaries if pd.notna(value))
    if not finite:
        return []
    clusters: list[list[float]] = [[float(finite[0])]]
    for value in finite[1:]:
        value = float(value)
        if value - clusters[-1][-1] <= DEPTH_BOUNDARY_TOLERANCE_M:
            clusters[-1].append(value)
        else:
            clusters.append([value])
    # Rounding an exact interface creates a spurious overlap with its neighbour.
    return [
        cluster[0] if preserve_interfaces and cluster[0] == cluster[-1] else round(sum(cluster) / len(cluster), 6)
        for cluster in clusters
    ]


def _geometry_source_for_segment(
    columns: list[LoadedColumn | None],
    target_top: float,
    target_base: float,
) -> tuple[LoadedColumn, dict[str, float | str]] | None:
    center = (min(target_top, target_base) + max(target_top, target_base)) / 2.0
    for column in columns:
        if column is None:
            continue
        k = _find_depth_k(column, center)
        if k is None:
            continue
        return (
            column,
            {
                "CellSizeI": _geometry_value(column.geometry, "CellSizeI", k),
                "CellSizeJ": _geometry_value(column.geometry, "CellSizeJ", k),
                "CellAreaXY": _geometry_value(column.geometry, "CellAreaXY", k),
            },
        )
    return None


def _geometry_value(geometry: dict[str, list[float]], key: str, k: int) -> float | str:
    values = geometry.get(key, [])
    return values[k] if k < len(values) else ""


def _median_cell_height(geometry: dict[str, list[float]]) -> float:
    values = pd.to_numeric(pd.Series(geometry.get("CellHeight", [])), errors="coerce").dropna()
    if len(values):
        return float(values.median())
    return 0.0


def _cell_center(geometry: dict[str, list[float]], k: int) -> float:
    top = float(geometry["TVD_top"][k])
    base = float(geometry["TVD_base"][k])
    return (min(top, base) + max(top, base)) / 2.0


def _cell_interval(geometry: dict[str, list[float]], k: int) -> tuple[float, float]:
    return float(geometry["TVD_top"][k]), float(geometry["TVD_base"][k])


def _offset_geometry(geometry: dict[str, list[float]], offset: float) -> dict[str, list[float]]:
    shifted = {key: list(values) for key, values in geometry.items()}
    shifted["TVD_top"] = [float(value) + offset for value in shifted["TVD_top"]]
    shifted["TVD_base"] = [float(value) + offset for value in shifted["TVD_base"]]
    return shifted


def _selected_properties(properties: list[PropertyInfo], selected_uuids: list[str]) -> list[PropertyInfo]:
    selected = {uuid.lower() for uuid in selected_uuids}
    return [prop for prop in properties if prop.uuid.lower() in selected]


def _well_depth_datums_from_reader(reader: object) -> dict[str, float]:
    list_md_datums = getattr(reader, "list_md_datums", None)
    if not callable(list_md_datums):
        return {}
    datums: dict[str, float] = {}
    try:
        md_datums = list_md_datums()
    except Exception:
        return {}
    for datum in md_datums:
        z = getattr(datum, "z", None)
        if z is None:
            continue
        try:
            value = float(z)
        except (TypeError, ValueError):
            continue
        for candidate in _well_key_candidates(getattr(datum, "well_name", "")):
            datums.setdefault(candidate, value)
    return datums


def _datum_for_well(datums: dict[str, float], well: object) -> float | str:
    for candidate in _well_key_candidates(str(well)):
        if candidate in datums:
            return datums[candidate]
    return ""


def _well_key_candidates(value: object) -> list[str]:
    text = _normalize_well_text(str(value))
    tokens = re.findall(r"[0-9A-Z]+", text)
    candidates: list[str] = []
    for token in tokens:
        _append_unique(candidates, token)
        match = re.search(r"\d+[A-Z]+\d+", token)
        if match:
            _append_unique(candidates, match.group(0))
    return candidates


def _normalize_well_text(value: str) -> str:
    translation = str.maketrans(
        {
            "А": "A",
            "В": "B",
            "Е": "E",
            "К": "K",
            "М": "M",
            "Н": "H",
            "О": "O",
            "Р": "P",
            "С": "C",
            "Т": "T",
            "У": "Y",
            "Х": "X",
            "а": "A",
            "в": "B",
            "е": "E",
            "к": "K",
            "м": "M",
            "н": "H",
            "о": "O",
            "р": "P",
            "с": "C",
            "т": "T",
            "у": "Y",
            "х": "X",
        }
    )
    return value.translate(translation).upper()


def _append_unique(values: list[str], value: str) -> None:
    if value and value not in values:
        values.append(value)


def _depth_kb(depth: object, datum_z: object) -> float | str:
    if _is_blank_property_value(depth) or _is_blank_property_value(datum_z):
        return ""
    try:
        return float(depth) + float(datum_z)
    except (TypeError, ValueError):
        return ""


def _max_nk(contexts: list[ModelContext]) -> int | None:
    values = [context.reader.get_grid_shape()[2] for context in contexts]
    nk_values = [int(value) for value in values if value is not None]
    return max(nk_values) if nk_values else None


def _unique_name(base_name: str, seen: set[str]) -> str:
    candidate = base_name
    suffix = 2
    while candidate in seen:
        candidate = f"{base_name}_{suffix}"
        suffix += 1
    seen.add(candidate)
    return candidate


def _row_value(row, field: str):
    return getattr(row, field, "")


def _log(callback: Callable[[str], None] | None, message: str) -> None:
    if callback:
        callback(message)


def _progress(callback: Callable[[int, int], None] | None, current: int, total: int) -> None:
    if callback:
        callback(current, total)
