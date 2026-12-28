"""Read-only tNavigator m254 project reader (Python 3.14+)."""
from __future__ import annotations

import csv
import struct
from pathlib import Path
from uuid import UUID

import numpy as np


def _unshuffle(data):
    # Full 8 KiB pages store eight separate byte planes. Tail is verbatim.
    end = len(data) // 8192 * 8192
    pages = np.frombuffer(data, 'u1', count=end).reshape(-1, 8, 1024)
    return pages.transpose(0, 2, 1).tobytes() + data[end:]


def _read(path):
    from compression import zstd

    with path.open('rb') as stream:
        header = stream.read(128)
        if header[:4] != bytes.fromhex('56c73bc9') or header[24:28] not in (b'zstd', b'none'):
            raise ValueError(f'Unsupported tNavigator container: {path}')
        size, _, count = struct.unpack_from('<QQQ', header, 28)
        if size > 512 * 1024**2:
            raise ValueError(f'Table too large: {path}')
        out = bytearray()
        for _ in range(count):
            raw, packed = struct.unpack('<QQ', stream.read(16))
            if raw > size - len(out) or packed > path.stat().st_size - stream.tell():
                raise ValueError(f'Invalid block size: {path}')
            block = stream.read(packed)
            if header[24:28] == b'zstd':
                block = zstd.ZstdDecompressor().decompress(block, max_length=raw + 1)
                block = _unshuffle(block)
            if len(block) != raw:
                raise ValueError(f'Incomplete block: {path}')
            out.extend(block)
        if len(out) != size:
            raise ValueError(f'Incomplete table: {path}')
        return bytes(out)


def _after(data, name):
    key = struct.pack('<I', len(name)) + name
    return data.index(key) + len(key)


def _column(data, name, wide=False):
    pos = _after(data, name) + (28 if wide else 20)
    n, = struct.unpack_from('<Q' if wide else '<I', data, pos)
    pos += 8 if wide else 4
    keys = struct.unpack_from(f'<{n}i', data, pos)
    return keys, pos + n * 4


def _strings(data, keys, pos):
    result = {}
    for key in keys:
        length, = struct.unpack_from('<I', data, pos)
        pos += 4
        result[key] = data[pos:pos + length]
        pos += length
    return result


def _mapping(data, name, fmt):
    pos = _after(data, name) + 8
    n, = struct.unpack_from('<Q', data, pos)
    keys = struct.unpack_from(f'<{n}Q', data, pos + 8)
    start = pos + 8 + n * 8
    rows = struct.iter_unpack(fmt, data[start:start + n * struct.calcsize(fmt)])
    return dict(zip(keys, (v for v, in rows), strict=True))


def catalog(project):
    root = Path(project)
    if root.suffix.lower() == '.snp':
        root = root.with_suffix('.snf')
    objects = _read(root / 'State/Objects/data_objects.rec')
    structure = _read(root / 'State/Resources/structure.res')
    links = _mapping(structure, b'links', '<18xQ')
    guids = _mapping(structure, b'guids', '<4x36s')
    classes = _strings(objects, *_column(objects, b'object_class_column'))
    props = _strings(objects, *_column(objects, b'object_properties_column'))

    names = _strings(objects, *_column(objects, b'object_name_column'))
    def ids(name):
        keys, pos = _column(objects, name)
        return dict(zip(keys, struct.unpack_from(f'<{len(keys)}Q', objects, pos)))

    unique = ids(b'object_unique_id_column')
    parents = ids(b'object_parent_unique_id_column')
    for key, cls in classes.items():
        path = None
        if b'param_id' in props[key]:
            param, = struct.unpack_from('<Q', props[key], _after(props[key], b'param_id') + 4)
            if links.get(param) in guids:
                guid = UUID(guids[links[param]].decode('ascii'))
                path = root / 'Resources' / (str(guid).upper() + '.res')
        yield unique[key], parents.get(key), names[key].decode(), cls.decode(), path


def well_resources(project):
    rows = list(catalog(project))

    def resolve(class_id):
        path, = [r[-1] for r in rows if r[3] == class_id.decode()]
        if path is None:
            raise ValueError(f'Missing resource: {class_id}')
        return path

    return (resolve(b'{D6C606E0-15CD-4F34-A9CF-D20E358324F8}'),
            resolve(b'{A8514BD2-B8EC-4024-9033-B1FF7F145E6E}'))


def _numbers(data, field, fmt='<i'):
    keys, pos = _column(data, field, True)
    row = struct.Struct(fmt)
    values = row.iter_unpack(data[pos:pos + len(keys) * row.size])
    return {k: v[0] if len(v) == 1 else v for k, v in zip(keys, values, strict=True)}


def trajectories(project):
    wells, tracks = map(_read, well_resources(project))
    names = _strings(wells, *_column(wells, b'name_field', True))
    bores = _numbers(wells, b'well_field')
    versions = _strings(tracks, *_column(tracks, b'name_field', True))
    current = _numbers(tracks, b'wellbore_ver_field')
    owners = _numbers(tracks, b'wellbore_id_field')
    bases = _numbers(tracks, b'table_base_point_field', '<3d')
    for bore, version in current.items():
        if owners.get(version) != bore:
            raise ValueError(f'Invalid active trajectory for bore {bore}')
    keys, pos = _column(tracks, b'table_trajectory_field', True)
    if not set(current.values()).issubset(keys):
        raise ValueError('Missing active trajectory')
    for key in keys:
        fields, = struct.unpack_from('<I', tracks, pos)
        pos += 4
        points = None
        for _ in range(fields):
            length, = struct.unpack_from('<I', tracks, pos)
            pos += 4
            name = tracks[pos:pos + length]
            pos += length
            size, = struct.unpack_from('<Q', tracks, pos)
            pos += 8
            if name == b'wp_data':
                n, = struct.unpack_from('<Q', tracks, pos)
                if size != 8 + n * 32:
                    raise ValueError(f'Invalid point count: {key}')
                points = np.frombuffer(tracks, '<f8', 4 * n, pos + 8).reshape(n, 4)
            pos += size
        bore = owners[key]
        active = current.get(bore) == key
        if points is None or not len(points) or not np.isfinite(points).all():
            raise ValueError(f'Invalid trajectory: {key}')
        well = bores[bore]
        yield (names[well].decode(), well, bore, key, versions[key].decode(), active,
               bases[key], points)


def export(project, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    records = list(trajectories(project))
    with (directory / 'catalog.csv').open('x', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f, delimiter=';')
        writer.writerow(['ID', 'Parent', 'Name', 'Class', 'Resource', 'SourceStatus'])
        for uid, parent, name, cls, path in catalog(project):
            status = 'unresolved' if path is None else 'present' if path.is_file() else 'missing'
            writer.writerow([uid, parent, name, cls, path.name if path else '', status])
    raw = _read(well_resources(project)[1])
    shifts = _numbers(raw, b'table_kb_shift_field', '<d')
    with (directory / 'angles.csv').open('x', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f, delimiter=';')
        writer.writerow(['VersionID', 'Index', 'InclinationRad', 'AzimuthRad'])
        pos = _column(raw, b'table_trajectory_field', True)[1]
        for record in records:
            values = []
            for name in (b'azimuths', b'angles'):
                token = struct.pack('<I', len(name)) + name
                pos = raw.index(token, pos) + len(token)
                size, n = struct.unpack_from('<QQ', raw, pos)
                if size != 8 + n * 8 or n not in (0, len(record[-1])):
                    raise ValueError(f'Unexpected angle count: {record[3]}')
                values.append(np.frombuffer(raw, '<f8', n, pos + 16))
                pos += 8 + size
            for j, (az, inc) in enumerate(zip(*values, strict=True)):
                writer.writerow([record[3], j, inc, az])
    columns = ['Well', 'WellID', 'BoreID', 'VersionID', 'Version', 'Active']
    with (directory / 'wells.csv').open('x', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f, delimiter=';')
        writer.writerow(columns + ['BaseX', 'BaseY', 'BaseZ', 'Points', 'FirstMD', 'LastMD', 'KBShiftRaw'])
        for *info, base, points in records:
            writer.writerow(info + list(base) + [len(points), points[0, 3], points[-1, 3], shifts.get(info[3])])
    with (directory / 'tracks.csv').open('x', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f, delimiter=';')
        writer.writerow(columns + ['MD', 'X', 'Y', 'TVDSS', 'dX', 'dY', 'dZ'])
        for *info, (x, y, z), points in records:
            for dx, dy, dz, md in points:
                writer.writerow(info + [md, x + dx, y + dy, z + dz, dx, dy, dz])


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', type=Path)
    parser.add_argument('directory', type=Path)
    export(**vars(parser.parse_args()))
