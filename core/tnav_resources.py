"""Streaming tNavigator resource access shared with tNav2Petrel."""
import struct
from bisect import bisect_right

from .tnavigator import _unshuffle, catalog

GRID = '{4DE91982-04D1-4A15-B255-9EAF2AB26810}'
CUBE = '{0A8FFDEA-1DD7-4456-BF3A-D8C7A2BFD7D2}'


class Resource:
    """Seek by uncompressed offset. Grid records exceed 4 GiB."""
    def __init__(self, stream):
        from compression import zstd
        self.codec_module = zstd
        self.stream = stream
        header = stream.read(128)
        self.codec = header[24:28]
        if header[:4] != bytes.fromhex('56c73bc9') or self.codec not in (b'zstd', b'none'):
            raise ValueError('Unknown grid container')
        self.size, _, count = struct.unpack_from('<QQQ', header, 28)
        self.starts, self.blocks = [], []
        offset = 0
        for _ in range(count):
            raw, packed = struct.unpack('<QQ', stream.read(16))
            if not 0 < raw <= 64 << 20 or not 0 < packed <= 128 << 20:
                raise ValueError('Invalid grid block size')
            self.starts.append(offset)
            self.blocks.append((stream.tell(), raw, packed))
            stream.seek(packed, 1)
            offset += raw
        if offset != self.size or stream.tell() > stream.seek(0, 2):
            raise ValueError('Incomplete grid container')
        self.cached = None
        if self.read(0, 12) != b'\x08\0\0\0$64_bit$':
            raise ValueError('Unsupported grid format')

    def read(self, pos, size):
        if pos < 0 or size < 0 or pos + size > self.size:
            raise ValueError('Grid read outside resource')
        parts = []
        while size:
            idx = bisect_right(self.starts, pos) - 1
            start, raw, packed = self.blocks[idx]
            if self.cached != idx:
                self.stream.seek(start)
                data = self.stream.read(packed)
                if self.codec == b'zstd':
                    data = _unshuffle(self.codec_module.ZstdDecompressor().decompress(data, max_length=raw + 1))
                if len(data) != raw:
                    raise ValueError('Incomplete grid block')
                self.data, self.cached = data, idx
            local = pos - self.starts[idx]
            length = min(size, raw - local)
            parts.append(self.data[local:local + length])
            pos += length
            size -= length
        return b''.join(parts)

    def number(self, pos, width=8):
        return int.from_bytes(self.read(pos, width), 'little')

    def fields(self, pos=12, end=None):
        end = self.size if end is None else end
        count = self.number(pos, 4)
        pos += 4
        fields = {}
        for _ in range(count):
            length = self.number(pos, 4)
            if not 0 < length <= 256:
                raise ValueError('Invalid grid field name')
            key = self.read(pos + 4, length).decode()
            pos += 4 + length
            size = self.number(pos)
            pos += 8
            if pos + size > end or key in fields:
                raise ValueError(f'Invalid grid field: {key}')
            fields[key] = (pos, size)
            pos += size
        if pos != end:
            raise ValueError('Unexpected grid record length')
        return fields

    def nested(self, field, single=False):
        pos, size = field
        if single and self.number(pos) != 1:
            raise ValueError('Multiple local grids not supported')
        return self.fields(pos + (8 if single else 0), pos + size)


def grid_sources(project, selected=None):
    objects = {row[0]: row for row in catalog(project)}
    grids = {uid: [] for uid, _, _, cls, _ in objects.values()
             if cls == GRID and (selected is None or uid in selected)}
    for uid, parent, name, cls, path in objects.values():
        if cls != CUBE or (selected is not None and uid not in selected):
            continue
        parts, seen = [name], set()
        while parent not in grids:
            if parent not in objects or parent in seen:
                raise ValueError(f'Cannot resolve grid for {uid}')
            seen.add(parent)
            _, parent, label, _, _ = objects[parent]
            parts.append(label)
        grids[parent].append((uid, parts[::-1], path))
    for key in reversed(grids):
        _, _, name, _, source = objects[key]
        yield key, name, source, grids[key]
