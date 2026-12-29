from __future__ import annotations

from pathlib import Path
import struct

import numpy as np

from core.petrel_lz4 import read_petrel_lz4
from core.petrel_bxml import Stream, _read_bxml_number, _read_varint


def read_petrel_well_shape(data_path: str | Path, data_pk: int) -> tuple[np.ndarray, np.ndarray]:
    raw = read_petrel_lz4(data_path, data_pk, max_bytes=64 * 1024 * 1024)
    return decode_petrel_well_shape(raw)


def _trajectory_header(raw: bytes) -> tuple[Stream, str, float, int]:
    stream = Stream(raw, map_pages=True)
    first_md = 0.0
    if "XYZTrajectoryProviderData" in stream.names:
        kind = "XYZTrajectoryProviderData"
        stream.root(kind)
        stream.field("settings")
        dict(stream.attributes())
        stream.field("calculation_algorithm")
        stream.number()
        stream.field("first_md")
        first_md = float(stream.number())
        stream.boolean("is_first_md_calculated")
        stream.expect(b"\x01")
    else:
        kind = "DummyWellTraceSubjectShape"
        if "data" in stream.names:
            stream.root(kind)
            stream.field("user_data")
            if dict(stream.attributes()).get("Size") != 0:
                raise ValueError("Unsupported trajectory user data")
            stream.expect(b"\x01")
            stream.field("full_trajectory_polygon")
    stream.field("records")
    count = dict(stream.attributes()).get("Size")
    if not isinstance(count, int) or count > len(raw) // 10:
        raise ValueError(f"Invalid Petrel trajectory point count: {count}")
    return stream, kind, first_md, count


def decode_petrel_well_shape(raw: bytes) -> tuple[np.ndarray, np.ndarray]:
    stream, kind, _, count = _trajectory_header(raw)
    if kind != "DummyWellTraceSubjectShape" or count < 2:
        raise ValueError(f"Invalid Petrel well shape: {kind}, {count} points")
    md = np.empty(count)
    points = np.empty((count, 3))
    for index in range(count):
        stream.field("item")
        stream.field("md")
        md[index] = stream.number()
        stream.field("vertex")
        if stream.array_length("double", b"\x93") != 3:
            raise ValueError(f"Invalid XYZ vertex at point {index}")
        points[index] = struct.unpack("<3d", stream.read(24))
        stream.expect(b"\x01")
        for field in ("inclination", "azimuth", "dx_tn", "dy_tn", "dls"):
            stream.field(field)
            stream.number()
        stream.expect(b"\x01")
    return md, points


def read_petrel_trajectory(data_path: str | Path, data_pk: int) -> tuple[float, np.ndarray]:
    raw = read_petrel_lz4(data_path, data_pk, max_bytes=64 * 1024 * 1024)
    stream, kind, first_md, count = _trajectory_header(raw)
    if kind != "XYZTrajectoryProviderData" or count < 2:
        raise ValueError(f"Invalid Petrel XYZ trajectory: {kind}, {count} points")
    points = np.empty((count, 3))
    for index in range(count):
        stream.field("item")
        for axis, field in enumerate(("x", "y", "z")):
            stream.field(field)
            points[index, axis] = stream.number()
        stream.expect(b"\x01")
    return first_md, points


def read_petrel_trajectory_point_count(data_path: str | Path, data_pk: int) -> int | None:
    try:
        raw = read_petrel_lz4(data_path, data_pk, max_bytes=64 * 1024 * 1024)
        return _trajectory_header(raw)[3]
    except (EOFError, IndexError, OSError, ValueError):
        return None


def _consume_marker(data: bytes, offset: int, marker: bytes) -> int:
    for expected in marker:
        if offset >= len(data):
            raise EOFError("Petrel trajectory ended inside a record marker")
        if data[offset] != expected and data[offset] == 0xA0:
            _segment_size, offset = _read_varint(data, offset + 1)
        if offset >= len(data) or data[offset] != expected:
            raise ValueError(f"Invalid Petrel trajectory record marker at offset {offset}")
        offset += 1
    return offset
