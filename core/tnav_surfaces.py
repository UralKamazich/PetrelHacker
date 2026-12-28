"""tNavigator grid recipes, rectangular structural meshes and depth maps."""
import ast
from dataclasses import dataclass
import re
import struct

import numpy as np

from .tnavigator import _after, _read, catalog
from .tnav_resources import Resource


@dataclass(frozen=True)
class NamedSurface:
    uuid: str
    title: str
    grid_uuid: str
    k_index: int
    folder_path: tuple[str, ...]


def _map_array(data, key, dtype, count):
    pos = _after(data, key)
    size, stored = struct.unpack_from('<QQ', data, pos)
    # Some versions include a one-byte storage flag after the count.
    padding = size - 8 - count * np.dtype(dtype).itemsize
    if stored != count or padding not in (0, 1) or (padding and data[pos + 16]):
        raise ValueError(f'Unsupported map array: {key}')
    return np.frombuffer(data, dtype, count, pos + 16 + padding)


def decode_map(data):
    ni, nj = struct.unpack_from('<ii', data, _after(data, b'counts') + 16)
    sx, sy = struct.unpack_from('<dd', data, _after(data, b'size') + 8)
    a, b, c, d, x, y = struct.unpack_from('<6d', data, _after(data, b'buffer') + 16)
    order, = struct.unpack_from('<i', data, _after(data, b'numbering_along_nj') + 8)
    if min(ni, nj) < 2 or min(sx, sy) <= 0 or order != 1 or (a,b,c,d) != (1,0,0,1):
        raise ValueError('Unsupported map geometry or sample order')
    values = _map_array(data, b'values', '<f8', ni * nj)
    valid = _map_array(data, b'actuals', 'u1', ni * nj)
    if (valid > 1).any() or not np.isfinite(values[valid == 1]).all():
        raise ValueError('Invalid map values')
    return (ni, nj, x, y, sx, sy), np.where(valid, values, np.nan).astype('<f8')


def _record(data, pos, size_format='<Q'):
    count, = struct.unpack_from('<I', data, pos)
    pos += 4
    fields = {}
    for _ in range(count):
        length, = struct.unpack_from('<I', data, pos)
        pos += 4
        key = data[pos:pos + length]
        pos += length
        size, = struct.unpack_from(size_format, data, pos)
        pos += struct.calcsize(size_format)
        if pos + size > len(data):
            raise ValueError(f'Truncated field {key}')
        fields[key] = (pos, size)
        pos += size
    return fields, pos


def _horizons(data, names_only=False, selected=None):
    fields, _ = _record(data, 12)
    pos, size = fields[b'surfaces']
    end = pos + size
    count, = struct.unpack_from('<Q', data, pos)
    if not count:
        return
    params, _ = fields[b'm_horizon_parameters']
    if struct.unpack_from('<Q', data, params)[0] != count:
        raise ValueError('Horizon metadata count mismatch')
    params += 8
    pos += 8
    for index in range(count):
        meta, params = _record(data, params)
        start, length = meta[b'name']
        name = data[start + 4:start + length].decode()
        if names_only:
            yield name, None
            continue
        # Each surface record is prefixed by a storage flag.
        if data[pos] != 0:
            raise ValueError(f'Unsupported horizon storage: {name}')
        surface, pos = _record(data, pos + 1)
        if selected is not None and index not in selected:
            yield name, None
            continue
        start, length = surface[b'nodes']
        n, = struct.unpack_from('<Q', data, start)
        if not n or length != 8 + 24 * n:
            raise ValueError(f'Invalid nodes: {name}')
        xyz = np.frombuffer(data, '<f8', 3*n, start + 8).reshape(n, 3)
        # Only rectangular meshes with one node per XY can be sorted this way.
        x, i = np.unique(xyz[:, 0], return_inverse=True)
        y, j = np.unique(xyz[:, 1], return_inverse=True)
        if len(x)*len(y) != n or len(np.unique(i*len(y)+j)) != n:
            raise ValueError(f'Irregular or split horizon: {name}')
        # A complete set of nodes alone does not guarantee a connected mesh.
        cell_pos, cell_size = surface[b'cell_to_nodes_mapping']
        cells = (len(x)-1) * (len(y)-1)
        if cell_size != 8 + cells*16 or struct.unpack_from('<Q', data, cell_pos)[0] != cells*4:
            raise ValueError(f'Incomplete cell mapping: {name}')
        corners = np.frombuffer(data, '<i4', cells*4, cell_pos+8).reshape(-1, 4)
        if (corners < 0).any() or (corners >= n).any():
            raise ValueError(f'Invalid cell index: {name}')
        indices = np.sort((i*len(y)+j)[corners], axis=1)
        starts = np.arange(n).reshape(len(x), len(y))[:-1, :-1].ravel()
        if (not np.array_equal(np.sort(indices[:, 0]), starts) or
                not np.all(indices == indices[:, :1] + [0, 1, len(y), len(y)+1])):
            raise ValueError(f'Non-rectangular cells: {name}')
        grid = np.empty((len(x), len(y), 3), dtype='<f8')
        grid[i, j] = xyz
        yield name, grid
    if not names_only and pos != end:
        raise ValueError('Unexpected horizon data')


def keys(r, field, width):
    start, size = field
    count = r.number(start)
    if 8 + count * width > size:
        raise ValueError('Truncated history keys')
    raw = r.read(start + 8, count * width)
    ids = struct.unpack(f'<{count}' + ('i' if width == 4 else 'Q'), raw)
    return ids, start + 8 + len(raw), start + size


def links(r, field):
    ids, pos, end = keys(r, field, 8)
    for uid in ids:
        count = r.number(pos)
        pos += 8
        if pos + count*4 > end:
            raise ValueError('Truncated object history')
        for action, in struct.iter_unpack('<i', r.read(pos, count*4)):
            yield action, uid
        pos += count*4
    if pos != end:
        raise ValueError('Unexpected object history length')


def grid_recipe(text):
    """Read only literal names and layer counts. Never run archived code."""
    call = ast.parse(text, mode='eval').body
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != 'grid_3d_create_by_structural_model':
        return None

    def name(node):
        if not isinstance(node, ast.Call):
            raise ValueError('Expected object reference')
        return ast.literal_eval(next(k.value for k in node.keywords if k.arg in ('obj_name', 'name')))

    fields = {k.arg: k.value for k in call.keywords}
    table = fields['horizons_table']
    if not isinstance(table, ast.List):
        raise ValueError('Expected explicit horizon table')
    zones = []
    for item in table.elts:
        if not isinstance(item, ast.Dict):
            raise ValueError('Expected zone definition')
        row = {ast.literal_eval(k): v for k, v in zip(item.keys, item.values)}
        if ast.literal_eval(row['partition_type']) != 'proportional':
            raise ValueError('Unsupported layer partition')
        zones.append(dict(name=ast.literal_eval(row['zone']), layers=ast.literal_eval(row['counts_step']),
                          top=name(row['top_model_horizon']), base=name(row['base_model_horizon'])))
    return dict(group=name(fields['structural_model']), zones=zones)



def _recipe(project, uid):
    archive = project.with_suffix('.snf') / 'State/ProjectHistory/project_history.rec'
    if not archive.exists():
        return None
    with archive.open('rb') as stream:
        r = Resource(stream)
        fields = r.fields()
        actions = {action for action, obj in links(r, fields['objects_actions']) if obj == uid}
        if not actions:
            return None
        ids, pos, end = keys(r, r.nested(fields['param_set_column'])['data'], 4)
        latest = -1
        recipe = None
        for key in ids:
            size = r.number(pos, 4)
            pos += 4
            if pos + size > end:
                raise ValueError('Truncated grid history')
            if key in actions and key > latest and r.read(pos, min(size, 34)).startswith(b'grid_3d_create_by_structural_model'):
                latest = key
                try:
                    recipe = grid_recipe(r.read(pos, size).decode())
                except (KeyError, StopIteration, SyntaxError, ValueError, TypeError, RecursionError):
                    recipe = None
            pos += size
        return recipe


def _boundaries(recipe, nk):
    zones = recipe['zones'] if recipe else []
    edges = []
    k = 0
    for i, zone in enumerate(zones):
        count = zone['layers']
        if not isinstance(count, (int, float)) or not 0 < count <= nk or int(count) != count:
            return []
        if i and zone['top'] != zones[i-1]['base']:
            return []
        edges.append((k, zone['top']))
        k += int(count)
    if not zones or k != nk:
        return []
    edges.append((k, zones[-1]['base']))
    if any(not isinstance(name, str) or not name.strip() for _, name in edges):
        return []
    return edges


def _names(path):
    # The parameters are near the end; avoid decompressing all meshes for the picker.
    with path.open('rb') as stream:
        r = Resource(stream)
        fields = r.fields()
        count = r.number(fields['surfaces'][0])
        if not count:
            return
        start, size = fields['m_horizon_parameters']
        data = r.read(start, size)
        if struct.unpack_from('<Q', data)[0] != count:
            raise ValueError('Horizon metadata count mismatch')
        pos = 8
        for _ in range(count):
            meta, pos = _record(data, pos)
            offset, length = meta[b'name']
            yield data[offset + 4:offset + length].decode()


def _folder(objects, uid):
    path = []
    seen = set()
    while uid in objects and uid not in seen:
        seen.add(uid)
        _, uid, name, _, _ = objects[uid]
        path.append(name)
    return tuple(reversed(path))


def surface_catalog(project, grid):
    objects = {row[0]: row for row in catalog(project)}
    key = int(grid.uuid.split(':')[-1])
    recipe = _recipe(project, key)
    items, sources = [], {}
    for k, name in _boundaries(recipe, grid.nk):
        items.append(NamedSurface(f'{grid.uuid}:k:{k}', name, grid.uuid, k, _folder(objects, key)))
    for uid, parent, name, cls, path in objects.values():
        if not path or not path.is_file():
            continue
        if cls == '{A194373F-C7B3-49C0-BCB2-A21DC856CC3C}':
            for index, title in enumerate(_names(path)):
                token = f'tnav:surface:{uid}:{index}'
                items.append(NamedSurface(token, title, grid.uuid, -1, _folder(objects, uid)))
                sources[token] = path, index
        elif cls == '{42CFA9F4-AA22-42C0-975D-28CD190D202C}':
            # Maps have no reliable unit tag. Only expose known depth products.
            if re.fullmatch(r'Krovl_map_ach\d+|Ach\d+_bot_coll', name, re.I):
                token = f'tnav:map:{uid}'
                items.append(NamedSurface(token, name, grid.uuid, -1, _folder(objects, parent)))
                sources[token] = path, None
    return items, sources


def _sample(x, y, depth, xy):
    """Bilinear interpolation without extrapolation or filling missing corners."""
    x, y = np.asarray(x), np.asarray(y)
    if len(x) < 2 or len(y) < 2:
        raise ValueError('Surface has no cells')
    xx, yy = np.asarray(xy, dtype=float).reshape(-1, 2).T
    i = np.clip(np.searchsorted(x, xx, side='right') - 1, 0, len(x)-2)
    j = np.clip(np.searchsorted(y, yy, side='right') - 1, 0, len(y)-2)
    u = (xx - x[i]) / (x[i+1] - x[i])
    v = (yy - y[j]) / (y[j+1] - y[j])
    result = np.zeros(len(xx))
    for di, a in enumerate((1-u, u)):
        for dj, b in enumerate((1-v, v)):
            weight = a*b
            values = depth[i+di, j+dj]
            result += np.where(weight == 0, 0, values) * weight
    result[(u < 0) | (u > 1) | (v < 0) | (v > 1)] = np.nan
    return result


def sample_surfaces(sources, tokens, xy):
    groups = {}
    for token in tokens:
        path, index = sources[token]
        groups.setdefault(path, {})[index] = token
    result = {}
    for path, indices in groups.items():
        data = _read(path)
        if None in indices:
            (ni, nj, x, y, sx, sy), values = decode_map(data)
            result[indices[None]] = _sample(np.linspace(x, x+sx, ni), np.linspace(y, y+sy, nj),
                                             values.reshape(ni, nj), xy)
        else:
            for index, (_, grid) in enumerate(_horizons(data, selected=indices)):
                if grid is not None:
                    result[indices[index]] = _sample(grid[:, 0, 0], grid[0, :, 1], grid[:, :, 2], xy)
    return result
