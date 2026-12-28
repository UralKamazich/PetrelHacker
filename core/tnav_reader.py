"""Direct column access to tNavigator geological projects."""
from dataclasses import asdict
from math import prod
from pathlib import Path

import numpy as np

from .resqml_reader import GridInfo, PropertyInfo, WellTrajectoryInfo, WellTrajectoryPoint
from .tnav_resources import Resource, grid_sources
from .tnavigator import trajectories


def _offset(resource, field, count, width):
    pos, size = field
    prefix = size - count * width * 8
    expected = count if width == 3 else count * width
    if (prefix not in (8, 9) or resource.number(pos) != expected
            or (prefix == 9 and resource.number(pos + 8, 1))):
        raise ValueError("Unsupported tNavigator array encoding")
    return pos + prefix


def _take(resource, field, count, width, dtype, rows):
    start = _offset(resource, field, count, width)
    rows = np.asarray(rows, dtype=np.int64)
    if np.any((rows < 0) | (rows >= count)):
        raise ValueError("Invalid tNavigator mesh index")
    result = np.empty((rows.size, width), dtype=dtype)
    if not rows.size:
        return result
    # Group requests by compressed block, including records spanning two blocks.
    stride = width * 8
    order = np.argsort(rows)
    blocks = np.searchsorted(resource.starts, start + rows[order] * stride, side="right")
    for group in np.split(order, np.flatnonzero(np.diff(blocks)) + 1):
        first, last = int(rows[group[0]]), int(rows[group[-1]])
        raw = resource.read(start + first * stride, (last - first + 1) * stride)
        result[group] = np.frombuffer(raw, dtype).reshape(-1, width)[rows[group] - first]
    return result


class TNavigatorReader:
    backend = "tnavigator"
    h5_path = None

    def __init__(self, path):
        self.epc_path = Path(path)
        self._grids = {}
        self._props = {}
        self._files = {}
        self._selected = None
        self._tracks = None

    def open(self):
        if not self.epc_path.is_file() or not self.epc_path.with_suffix(".snf").is_dir():
            raise FileNotFoundError("tNavigator requires a .snp file and its adjacent .snf folder")
        try:
            import compression.zstd
        except ImportError as exc:
            raise RuntimeError("Reading tNavigator projects requires Python 3.14+ with zstd") from exc
        for key, title, path, props in grid_sources(self.epc_path):
            if path is None:
                raise ValueError(f"Missing tNavigator grid: {title}")
            with path.open("rb") as stream:
                r = Resource(stream)
                fields = r.fields()
                if "subgrids_containter" in fields:
                    container = r.nested(fields["subgrids_containter"])
                    fields = r.nested(container["subgrids"], single=True)
                info = r.nested(fields["lgr_info"], single=True)
                dims = tuple(r.number(info[k][0], 4) for k in ("nx", "ny", "nz"))
                cells = r.number(fields["element_count"][0])
                nodes = r.number(fields["n_nodes"][0])
                if not 0 < cells <= prod(dims) or not nodes:
                    raise ValueError(f"Invalid mesh dimensions: {title}")
            uid = f"tnav:grid:{key}"
            grid = GridInfo(len(self._grids), title, uid, *dims, grid_type="IjkGridRepresentation")
            self._grids[uid] = grid
            self._files[uid] = path, fields, cells, nodes
            for index, (pid, parts, source) in enumerate(props):
                prop_id = f"tnav:property:{pid}"
                self._props[prop_id] = PropertyInfo(
                    index, parts[-1], prop_id, "cells", property_type="ContinuousProperty",
                    supporting_grid_uuid=uid, shape=dims[::-1], dtype="float64",
                    folder_path=tuple(parts[1:-1]))
                self._files[prop_id] = source
        if len(self._grids) == 1:
            self.select_grid(next(iter(self._grids)))

    def list_grids(self):
        return [self._selected] if self._selected else list(self._grids.values())

    def list_properties(self):
        return [p for p in self._props.values()
                if not self._selected or p.supporting_grid_uuid == self._selected.uuid]

    def grid_to_dict(self, grid):
        names = [p.title for p in self._props.values() if p.supporting_grid_uuid == grid.uuid]
        return dict(asdict(grid), propertyCount=len(names), propertyNames=names)

    def select_grid(self, uuid):
        grid = self._grids[uuid]
        if grid != self._selected:
            self._selected = grid
            self._path, self._fields, self._cells, self._nodes = self._files[uuid]
            self._geometry = {}
            self._values = {}
            self._origin = None
            self._surfaces = None

    def get_grid_shape(self):
        grid = self._selected
        if not grid:
            raise ValueError("Select a tNavigator grid first")
        return grid.ni, grid.nj, grid.nk

    def _corners(self, r, rows):
        ids = _take(r, self._fields["element_nodes"], self._cells, 8, "<i8", rows)
        return _take(r, self._fields["mesh_nodes"], self._nodes, 3, "<f8", ids.ravel()).reshape(-1, 8, 3)

    def _check_xy(self, xyz, logical):
        nx, ny, _ = self.get_grid_shape()
        ij = np.column_stack((logical % nx, logical // nx % ny))
        offsets = (np.arange(8)[:, None] >> np.arange(2)) & 1
        expected = self._origin + self._step * (ij[:, None, :] + offsets)
        if not np.allclose(xyz[:, :, :2], expected, atol=0.01, rtol=0):
            raise ValueError("Only axis-aligned regular tNavigator grids are supported")

    def get_column_centers_xy(self):
        nx, ny, _ = self.get_grid_shape()
        if self._origin is None:
            with self._path.open("rb") as stream:
                r = Resource(stream)
                rows = np.unique(np.linspace(0, self._cells - 1, 5, dtype=np.int64))
                logical = _take(r, self._fields["mesh_to_input_grid"], self._cells, 1, "<i8", rows).ravel()
                xyz = self._corners(r, rows)
            first = xyz[0]
            self._step = np.array([first[1, 0] - first[0, 0], first[2, 1] - first[0, 1]])
            if not np.all(np.isfinite(self._step)) or not self._step.all():
                raise ValueError("Invalid tNavigator grid spacing")
            self._origin = first[0, :2] - self._step * [logical[0] % nx, logical[0] // nx % ny]
            self._check_xy(xyz, logical)
            low, high = sorted([self._origin[0], self._origin[0] + nx * self._step[0]])
            self.column_bounds = (low, high, *sorted([self._origin[1], self._origin[1] + ny * self._step[1]]))
        return self._origin + self._step * (np.indices((ny, nx))[::-1].transpose(1, 2, 0) + 0.5)

    def _rows(self, r, columns):
        nx, ny, nz = self.get_grid_shape()
        plane = nx * ny
        wanted = np.full(plane, -1, dtype=np.int32)
        for index, (i, j) in enumerate(columns):
            if not (0 <= i < nx and 0 <= j < ny):
                raise IndexError((i, j))
            wanted[i + nx * j] = index
        rows = np.full((len(columns), nz), -1, dtype=np.int64)
        start = _offset(r, self._fields["mesh_to_input_grid"], self._cells, 1)
        batch = 1 << 20
        for pos in range(0, self._cells, batch):
            raw = r.read(start + 8 * pos, min(batch, self._cells - pos) * 8)
            logical = np.frombuffer(raw, "<i8")
            if logical.min() < 0 or logical.max() >= plane * nz:
                raise ValueError("Invalid logical tNavigator cell")
            ids = wanted[logical % plane]
            found = np.flatnonzero(ids >= 0)
            rows[ids[found], logical[found] // plane] = pos + found
        return rows

    def prepare_columns(self, columns, properties=()):
        nx, ny, nz = self.get_grid_shape()
        missing = sorted(set(columns) - self._geometry.keys())
        if missing:
            if self._origin is None:
                self.get_column_centers_xy()
            with self._path.open("rb") as stream:
                r = Resource(stream)
                rows = self._rows(r, missing)
                active = rows >= 0
                xyz = self._corners(r, rows[active])
            c, k = np.nonzero(active)
            logical = np.array([i + nx * j for i, j in missing])[c] + nx * ny * k
            self._check_xy(xyz, logical)
            points = np.full((len(missing), nz + 1, 4, 3), np.nan)
            # Preserve the XY footprint even for interfaces without a depth.
            offsets = (np.arange(4)[:, None] >> np.arange(2)) & 1
            points[..., :2] = self._origin + self._step * (np.asarray(missing)[:, None, None, :] + offsets)
            points[c, k] = xyz[:, :4]
            adjacent = (k + 1 < nz) & active[c, np.minimum(k + 1, nz - 1)]
            if not np.allclose(points[c[adjacent], k[adjacent] + 1], xyz[adjacent, 4:], atol=1e-5, rtol=0):
                raise ValueError("Disconnected tNavigator layers are not supported")
            points[c, k + 1] = xyz[:, 4:]
            self._geometry.update(zip(missing, zip(rows, points)))
        for uid in properties:
            if self._props[uid].supporting_grid_uuid != self._selected.uuid:
                raise ValueError("Property belongs to another tNavigator grid")
            cache = self._values.setdefault(uid, {})
            needed = sorted(set(columns) - cache.keys())
            if not needed:
                continue
            rows = np.stack([self._geometry[col][0] for col in needed])
            values = np.full(rows.shape, np.nan)
            if self._files[uid] is None:
                raise ValueError(f"Missing tNavigator property: {uid}")
            with self._files[uid].open("rb") as stream:
                r = Resource(stream)
                fields = r.fields()
                pos, width = fields["block_count"]
                if width not in (4, 8) or r.number(pos, width) != self._cells:
                    raise ValueError("Property cell count mismatch")
                arrays = [fields[key] for key in ("block_values", "compressed_values")
                          if key in fields and fields[key][1] > 9]
                if len(arrays) != 1:
                    raise ValueError("Unsupported tNavigator property storage")
                values[rows >= 0] = _take(r, arrays[0], self._cells, 1, "<f8", rows[rows >= 0]).ravel()
            cache.update(zip(needed, values))

    def get_cell_geometry_column(self, i, j):
        self.prepare_columns([(i, j)])
        return {"points": self._geometry[i, j][1]}

    def get_cell_active_column(self, i, j):
        self.prepare_columns([(i, j)])
        return self._geometry[i, j][0] >= 0

    def get_property_columns_values(self, uuid, columns):
        self.prepare_columns(columns, [uuid])
        return {key: self._values[uuid][key] for key in columns}

    def get_property_column_values(self, uuid, i, j):
        return self.get_property_columns_values(uuid, [(i, j)])[i, j]

    def list_named_horizons(self):
        from .tnav_surfaces import surface_catalog

        if not self._selected:
            raise ValueError("Select a tNavigator grid first")
        if self._surfaces is None:
            self._surfaces, self._surface_sources = surface_catalog(self.epc_path, self._selected)
        return self._surfaces

    def sample_independent_surfaces(self, tokens, xy):
        from .tnav_surfaces import sample_surfaces

        self.list_named_horizons()
        return sample_surfaces(self._surface_sources, tokens, xy)

    def list_md_datums(self):
        return []

    def list_well_trajectories(self):
        if self._tracks is None:
            tracks = {}
            for name, _, _, version, _, active, base, points in trajectories(self.epc_path):
                if active:
                    uid = f"tnav:trajectory:{version}"
                    info = WellTrajectoryInfo(len(tracks), name, uid, name, point_count=len(points))
                    tracks[uid] = info, base, points
            self._tracks = tracks
        return [item[0] for item in self._tracks.values()]

    def get_well_trajectory_points(self, trajectory_uuid):
        self.list_well_trajectories()
        info, base, points = self._tracks[trajectory_uuid]
        xyz = points[:, :3] + base
        delta = np.diff(xyz, axis=0, prepend=xyz[:1])
        distance = np.linalg.norm(delta, axis=1).cumsum()
        horizontal = np.linalg.norm(delta[:, :2], axis=1).cumsum()
        return [WellTrajectoryPoint(info.uuid, info.title, info.well_name, i, float(x), float(y),
                                    z=float(-z), tvd=float(z), md=float(points[i, 3]),
                                    distance_along=float(distance[i]), horizontal_distance=float(horizontal[i]))
                for i, (x, y, z) in enumerate(xyz)]
