from __future__ import annotations

import struct

import numpy as np
import pytest

from core import petrel_property_reader as properties
from core.petrel_bxml import Stream, _tag, model_records
from core.petrel_grid_reader import PetrelGridLayout, PetrelGridReader
from core.petrel_trajectory_reader import decode_petrel_well_shape


def _frame(kind, payload):
    assert 0 < len(payload) < 128
    return bytes([kind, len(payload)]) + payload


def _dictionary(names):
    return b"".join(_frame(0xA1, name.encode()) for name in names)


def _property(pages, mask=None):
    names = "data ns Type FloatProperty cell_size int temp has_def_grid def_grid user_data Size".split()
    more = "node_size has_node_defs has_cell_defs cell_defs bool_count bitmask values no_elements pages page float".split()

    def tag(name):
        return _tag((names + more).index(name))

    def size(n):
        return b"\x06" + tag("Size")[1:] + bytes([0x88, n])

    def dimensions(name, *shape):
        return tag(name) + b"\x03" + tag("int") + b"\x01\x8d\x03" + struct.pack("<3I", *shape) + b"\x01"

    header = (
        tag("data") + b"\x0a" + tag("ns")[1:] + b"\x06" + tag("Type")[1:] + b"\xaa"
        + tag("FloatProperty")[1:] + dimensions("cell_size", 2, 1, 3) + tag("temp") + b"\x81"
        + tag("has_def_grid") + (b"\x85" if mask is None else b"\x87")
    )
    body = b""
    if mask is not None:
        body += (
            tag("def_grid") + tag("user_data") + size(0) + b"\x01" + dimensions("node_size", 3, 2, 4)
            + tag("has_node_defs") + b"\x85" + tag("has_cell_defs") + b"\x87" + tag("cell_defs")
            + tag("bool_count") + b"\x89\x06" + tag("bitmask") + b"\x9e\x01" + bytes([mask]) + b"\x01" * 3
        )
    body += tag("values") + tag("no_elements") + bytes([0x89, sum(map(len, pages))])
    body += tag("pages") + size(len(pages))
    for page in pages:
        body += tag("page") + b"\x03" + tag("float") + b"\x01\x91" + bytes([len(page)])
        body += np.asarray(page, dtype="<f4").tobytes() + b"\x01"
    body += b"\x01" * 3
    # Deliberately split tokens, array lengths and values across physical frames.
    return (b"BXML\x01" + _dictionary(names) + _frame(0xA0, header) + _dictionary(more)
            + b"".join(_frame(0xA0, body[i:i + 3]) for i in range(0, len(body), 3)))


def _reader(monkeypatch, data):
    class Blob:
        uncompressed_size = len(data)

        def read_range(self, start, size):
            return data[start:start + size]

    monkeypatch.setattr(properties, "PetrelLz4Blob", lambda *args: Blob())
    return properties.PetrelPropertyReader("Data.ptd", 17, "FloatProperty")


def test_variable_pages_and_frame_markers_inside_values(monkeypatch):
    unusual = struct.unpack("<f", b"\xa0\xa1\x42\x40")[0]
    reader = _reader(monkeypatch, _property([[1], [2, unusual, 4], [5, 6]]))
    assert reader.layout.starts == (0, 1, 4)
    columns = reader.get_columns_values({(1, 0), (0, 0)})
    np.testing.assert_equal(columns[0, 0], [1, unusual, 5])
    np.testing.assert_equal(columns[1, 0], [2, 4, 6])
    assert reader.get_value(0, 0, 1) == unusual


def test_sparse_mask_preserves_missing_cells_and_zero(monkeypatch):
    reader = _reader(monkeypatch, _property([[0, 9], [8]], 0b100101))
    np.testing.assert_equal(reader.get_column_values(0, 0), [0, 9, np.nan])
    np.testing.assert_equal(reader.get_column_values(1, 0), [np.nan, np.nan, 8])
    assert reader.get_value(1, 0, 0) == ""
    assert reader.get_value(0, 0, 0) == 0


@pytest.mark.parametrize("mask", [0b000011, 0b10000011])
def test_bad_mask_population_or_padding_rejected(monkeypatch, mask):
    with pytest.raises(ValueError, match="data_pk=17.*mask"):
        _reader(monkeypatch, _property([[1, 2, 3]], mask))


def test_bad_frames_and_dictionary_references():
    with pytest.raises(ValueError, match="frame length"):
        Stream(b"BXML\x01\xa0\x0a\x01")
    with pytest.raises(ValueError, match="dictionary reference"):
        Stream(b"BXML\x01\xa0\x02\x42\x02").next_field()
    with pytest.raises(ValueError, match="end of BXML"):
        properties._index_property(_property([[1, 2, 3, 4, 5, 6]])[:-5], "FloatProperty")


def test_model_records_span_lz4_blocks_and_ignore_embedded_markers():
    data = b"BXML\x01\xa1\x03tag\xa0\x02\x42\x00\xa0\x03\xa2\xa0\xa1\xa2\xa0\x01\x01\xa2"
    assert [payload for _, payload in model_records(bytes([v]) for v in data)] == [
        b"\x42\x00\xa2\xa0\xa1", b"\x01"
    ]
    with pytest.raises(ValueError, match="Truncated"):
        list(model_records([data[:-1]]))


def test_trajectory_count_is_not_an_arbitrary_integer_attribute():
    raw = b"BXML\x01" + _dictionary(["records", "double"])
    raw += _frame(0xA0, b"\x42\x00\x06\x02\x88\x02" + bytes(20))
    with pytest.raises(ValueError, match="point count"):
        decode_petrel_well_shape(raw)


def test_cell_corners_choose_their_own_split_pillar_sequence():
    grid = PetrelGridReader.__new__(PetrelGridReader)
    grid.layout = PetrelGridLayout(1, 1, 1, 1)
    grid._pillar_xy = np.zeros((4, 2))
    grid._split = dict.fromkeys(range(4))
    grid._read_pillar_z = lambda i, quadrant: np.array([10 * i + quadrant, 100 + quadrant])
    points = grid.get_cell_geometry_column(0, 0)["points"]
    np.testing.assert_equal(points[0, :, 2], [2, 11, 23, 30])
