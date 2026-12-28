import struct
import sys
from unittest.mock import patch

import numpy as np
import pytest

from core.model_reader import open_model_reader, resolve_model_path
from core.multi_model_extractor import _merge_depth_boundaries
from core.property_extractor import transform_property_value
from core.resqml_reader import PropertyInfo


def test_project_selection(tmp_path):
    project = tmp_path / "model.snp"
    project.touch()
    folder = project.with_suffix(".snf")
    folder.mkdir()
    assert resolve_model_path(folder) == resolve_model_path(tmp_path) == project
    (tmp_path / "other.snp").touch()
    with pytest.raises(ValueError, match="Multiple"):
        resolve_model_path(tmp_path)


def test_native_units_and_exact_interfaces():
    perm = PropertyInfo(0, "PERM", "tnav:property:42")
    assert transform_property_value(perm, 5.0) == 5.0
    assert transform_property_value(PropertyInfo(0, "PERM", "other"), 1e-15) == pytest.approx(1.01325)
    z = 3544.12345678
    assert _merge_depth_boundaries([z, z], preserve_interfaces=True) == [z]


def _u64(n):
    return struct.pack("<Q", n)


def _record(**fields):
    data = struct.pack("<I", len(fields))
    for key, value in fields.items():
        data += struct.pack("<I", len(key)) + key.encode() + _u64(len(value)) + value
    return data


def _resource(path, **fields):
    data = b"\x08\0\0\0$64_bit$" + _record(**fields)
    # Force records across block boundaries.
    blocks = [data[i:i + 53] for i in range(0, len(data), 53)]
    header = bytearray(128)
    header[:4] = bytes.fromhex("56c73bc9")
    header[24:28] = b"none"
    struct.pack_into("<QQQ", header, 28, len(data), 0, len(blocks))
    path.write_bytes(header + b"".join(_u64(len(b)) * 2 + b for b in blocks))


@pytest.mark.skipif(sys.version_info < (3, 14), reason="tNavigator requires zstd")
def test_sparse_shuffled_columns(tmp_path):
    project = tmp_path / "model.snp"
    project.touch()
    project.with_suffix(".snf").mkdir()
    grid, cube = tmp_path / "grid", tmp_path / "cube"
    dims = _record(**{key: struct.pack("<I", size) for key, size in zip(("nx", "ny", "nz"), (2, 1, 2))})
    xyz = np.array([(10 + i, 20 + j, 100 + k)
                    for k in range(3) for j in range(2) for i in range(2)], dtype="<f8")
    _resource(grid, lgr_info=_u64(1) + dims, element_count=_u64(2), n_nodes=_u64(12),
              mesh_to_input_grid=_u64(2) + struct.pack("<qq", 2, 0),
              element_nodes=_u64(16) + struct.pack("<16q", *range(4, 12), *range(8)),
              mesh_nodes=_u64(12) + xyz.tobytes())
    _resource(cube, block_count=_u64(2), block_values=_u64(2) + struct.pack("<dd", 9, 3))
    source = (1, "Grid", grid, [(2, ["Properties", "Group", "PERM"], cube)])
    with patch("core.tnav_reader.grid_sources", return_value=[source]):
        reader = open_model_reader(project)
    prop, = reader.list_properties()
    assert prop.folder_path == ("Group",)
    values = reader.get_property_columns_values(prop.uuid, {(0, 0), (1, 0)})
    np.testing.assert_array_equal(values[0, 0], [3, 9])
    assert np.isnan(values[1, 0]).all()
    assert not reader.get_cell_active_column(1, 0).any()
    np.testing.assert_array_equal(reader.get_cell_geometry_column(0, 0)["points"][:, 0, 2], [100, 101, 102])


def test_surface_interpolation_and_holes():
    from core.tnav_surfaces import _sample

    depth = np.array([[10., 14.], [12., 16.]])
    points = [(1, 2), (2, 4), (0, 0), (3, 0)]
    np.testing.assert_allclose(_sample([0, 2], [0, 4], depth, points), [13, 16, 10, np.nan])
    depth[1, 1] = np.nan
    np.testing.assert_allclose(_sample([0, 2], [0, 4], depth, points), [np.nan, np.nan, 10, np.nan])


def test_archived_grid_requires_consistent_boundaries():
    from core.tnav_surfaces import _boundaries

    recipe = {"zones": [dict(top="A", base="B", layers=4), dict(top="B", base="C", layers=3)]}
    assert _boundaries(recipe, 7) == [(0, "A"), (4, "B"), (7, "C")]
    assert not _boundaries(recipe, 8)
    recipe["zones"][1]["top"] = "D"
    assert not _boundaries(recipe, 7)


def test_horizon_crossings_do_not_bridge_gaps():
    from core.model_section import SectionHorizonPoint, _intersections

    stations = [{"tvd": z} for z in [90, 110, 90, 105, 110, 100, 100]]
    points = [SectionHorizonPoint(i, i * 10, i * 10, 0, 100) for i in [0, 1, 2, 4, 5, 6]]
    hits = list(_intersections(stations, points))
    assert [(h.md, h.tvdss) for h in hits] == [(5, 100), (15, 100), (50, 100)]
