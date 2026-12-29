"""Petrel BXML transport and primitive types. All offsets are uncompressed."""
from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import Protocol


class Blob(Protocol):
    uncompressed_size: int

    def read_range(self, offset: int, size: int) -> bytes: ...


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 64, 7):
        if offset >= len(data):
            raise ValueError("Truncated BXML variable integer")
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128 and value < 1 << 64:
            return value, offset
    raise ValueError("Invalid BXML variable integer")


def _tag(index: int) -> bytes:
    if index < 0:
        raise ValueError("Negative BXML name index")
    value = index * 2
    result = bytearray(b"\x42")
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def _read_bxml_dictionary(data: bytes) -> tuple[list[str], int]:
    """Compatibility for header-only and older callers expecting the length offset."""
    if not data.startswith(b"BXML\x01"):
        raise ValueError("Unsupported Petrel BXML header")
    names = []
    pos = 5
    while data[pos:pos+1] == b"\xa1":
        size, start = _read_varint(data, pos + 1)
        pos = start + size
        if not size or pos > len(data):
            raise ValueError("Truncated Petrel BXML dictionary")
        names.append(data[start:pos].decode())
    if data[pos:pos+1] != b"\xa0":
        raise ValueError("Invalid Petrel BXML name table")
    return names, pos + 1


_NUMBERS = {
    0x88: "<B", 0x89: "<b", 0x8A: "<H", 0x8B: "<h",
    0x8C: "<I", 0x8D: "<i", 0x8F: "<q", 0x91: "<f", 0x93: "<d",
}


def _read_bxml_number(data: bytes, offset: int) -> tuple[float | int, int]:
    if offset >= len(data):
        raise ValueError("Truncated BXML number")
    token = data[offset]
    if 0x80 <= token <= 0x87:
        return (token - 0x80) // 2, offset + 1
    fmt = _NUMBERS.get(token)
    if not fmt:
        raise ValueError(f"Unsupported BXML numeric token: {token:#x}")
    end = offset + 1 + struct.calcsize(fmt)
    if end > len(data):
        raise ValueError("Truncated BXML number")
    return struct.unpack_from(fmt, data, offset + 1)[0], end


@dataclass(frozen=True)
class Frame:
    offset: int
    size: int
    names: tuple[str, ...]


def frames(source: Blob | bytes):
    """Walk only declared boundaries. Payloads may themselves contain A0/A1."""
    limit = len(source) if isinstance(source, bytes) else source.uncompressed_size
    read = (lambda start, size: source[start:start+size]) if isinstance(source, bytes) else source.read_range
    if limit < 5 or read(0, 5) != b"BXML\x01":
        raise ValueError("Unsupported Petrel BXML header")
    pos = 5
    additions = []
    while pos < limit:
        header = read(pos, min(11, limit - pos))
        kind = header[0]
        if kind not in (0xA0, 0xA1):
            raise ValueError(f"Unexpected BXML frame {kind:#x} at {pos}")
        size, width = _read_varint(header, 1)
        start = pos + width
        if start + size > limit or not size:
            raise ValueError(f"Invalid BXML frame length {size} at {pos}")
        if kind == 0xA1:
            if size > 65536:
                raise ValueError(f"Oversized BXML name at {pos}")
            additions.append(read(start, size).decode())
        else:
            yield Frame(start, size, tuple(additions))
            additions.clear()
        pos = start + size
    if additions:
        raise ValueError("BXML dictionary without a following payload")


def model_records(blocks):
    """Model.ptd: A2 terminates an object, A0 continues it, A1 extends the dictionary."""
    data = b""
    pos = 0
    header = True
    names = []
    record = bytearray()
    for block in blocks:
        data = data[pos:] + block
        pos = 0
        if header:
            if len(data) < 5:
                continue
            if not data.startswith(b"BXML\x01"):
                raise ValueError("Invalid Petrel model header")
            header = False
            pos = 5
        while pos < len(data):
            kind = data[pos]
            if kind == 0xA2:
                if not record:
                    raise ValueError("Empty Petrel model record")
                yield names, bytes(record)
                record.clear()
                pos += 1
                continue
            if kind not in (0xA0, 0xA1):
                raise ValueError(f"Unknown Petrel model frame {kind:#x}")
            if len(data) - pos < 11 and all(b >= 128 for b in data[pos+1:]):
                break
            size, start = _read_varint(data, pos + 1)
            if not 0 < size <= (65536 if kind == 0xA1 else 64 * 1024 * 1024):
                raise ValueError(f"Invalid Petrel model frame size {size}")
            end = start + size
            if end > len(data):
                break
            if kind == 0xA1:
                names.append(data[start:end].decode())
            else:
                if len(record) + size > 64 * 1024 * 1024:
                    raise ValueError("Petrel model object exceeds 64 MiB")
                record.extend(data[start:end])
            pos = end
    if header or pos != len(data) or record:
        raise ValueError("Truncated Petrel model record")


def unpack(data: bytes) -> tuple[list[str], bytes]:
    """Small objects only. Strip framing before decoding numbers split across pages."""
    names, chunks = [], []
    for frame in frames(data):
        names.extend(frame.names)
        chunks.append(data[frame.offset:frame.offset + frame.size])
    return names, b"".join(chunks)


class Stream:
    """Forward cursor. Large typed arrays are indexed as slices, not copied."""

    def __init__(self, source: Blob | bytes, *, map_pages=False):
        self.source = source
        self.pages = [] if map_pages else None
        self._logical_end = 0
        self._buffer = b""
        self._frames = iter(frames(source))
        self._pos = self._end = 0
        self.names = []
        self._advance()

    def _advance(self):
        if self._pos == self._end:
            frame = next(self._frames, None)
            if frame is None:
                raise ValueError(f"Unexpected end of BXML at {self._pos}")
            self.names.extend(frame.names)
            self._pos = frame.offset
            self._end = frame.offset + frame.size
            if self.pages is not None:
                self.pages.append((self._logical_end, frame.offset, frame.size))
                # Most pillar records fit within one small page.
                if frame.size <= 65536:
                    self._buffer = self._raw(frame.offset, frame.size)
                else:
                    self._buffer = b""
            self._logical_end += frame.size

    @property
    def position(self):
        return self._logical_end - (self._end - self._pos)

    def _raw(self, pos, size):
        if isinstance(self.source, bytes):
            return self.source[pos:pos+size]
        return self.source.read_range(pos, size)

    def spans(self, count):
        parts = []
        while count > 0:
            self._advance()
            size = min(count, self._end - self._pos)
            parts.append((self._pos, size))
            self._pos += size
            count -= size
        return tuple(parts)

    def read(self, count):
        if self._buffer and self._pos + count <= self._end:
            start = len(self._buffer) - (self._end - self._pos)
            self._pos += count
            return self._buffer[start:start+count]
        return b"".join(self._raw(p, n) for p, n in self.spans(count))

    def peek(self):
        self._advance()
        if self._buffer:
            return self._buffer[self._pos - self._end]
        return self._raw(self._pos, 1)[0]

    def expect(self, token: bytes):
        pos = self._pos
        actual = self.read(len(token))
        if actual != token:
            raise ValueError(f"BXML at {pos}: expected {token.hex()}, got {actual.hex()}")

    def varint(self):
        if self._buffer and self._pos < self._end:
            first = self._buffer[self._pos - self._end]
            if first < 128:
                self._pos += 1
                return first
        data = bytearray()
        for _ in range(10):
            data.extend(self.read(1))
            if data[-1] < 128:
                return _read_varint(data, 0)[0]
        raise ValueError("Invalid BXML variable integer")

    def name(self):
        index = self.varint()
        if index % 2 or index // 2 >= len(self.names):
            raise ValueError(f"Invalid BXML dictionary reference {index} at {self._pos}")
        return self.names[index // 2]

    def next_field(self):
        self.expect(b"\x42")
        return self.name()

    def field(self, expected: str):
        actual = self.next_field()
        if actual != expected:
            raise ValueError(f"BXML at {self._pos}: expected {expected}, got {actual}")

    def number(self):
        token = self.read(1)
        fmt = _NUMBERS.get(token[0])
        return _read_bxml_number(token + self.read(struct.calcsize(fmt) if fmt else 0), 0)[0]

    def integer(self):
        value = self.number()
        if not isinstance(value, int) or value < 0:
            raise ValueError(f"Expected nonnegative BXML integer, got {value}")
        return value

    def boolean(self, name):
        self.field(name)
        value = self.read(1)
        if value not in (b"\x85", b"\x87"):
            raise ValueError(f"Invalid BXML boolean {name}")
        return value == b"\x87"

    def array_length(self, element: str, token: bytes) -> int:
        self.expect(b"\x03")
        self.field(element)
        self.expect(b"\x01" + token)
        return self.varint()

    def attributes(self):
        while self.peek() == 0x06:
            self.read(1)
            key = self.name()
            if key == "Type":
                self.expect(b"\xaa")
                yield key, self.name()
            elif self.peek() == 0xA4:
                self.read(1)
                values = []
                while self.peek() != 0xA6:
                    values.append(self.number())
                self.read(1)
                yield key, values
            else:
                yield key, self.integer()

    def text(self):
        token = self.read(1)[0]
        if token == 0xA9:
            return ""
        if token not in (0x99, 0x9B, 0x9D):
            raise ValueError(f"Unknown text token {token:#x} at {self.position}")
        size = int.from_bytes(self.read({0x99: 1, 0x9B: 2, 0x9D: 4}[token]), "little")
        return self.read(size).decode()

    def root(self, expected: str, element="data"):
        self.field(element)
        self.expect(b"\x0a")
        self.name()  # namespace
        attrs = dict(self.attributes())
        if attrs.get("Type") != expected:
            raise ValueError(f"Expected {expected}, got {attrs.get('Type')}")

    def dimensions(self, field, count):
        self.field(field)
        self.expect(b"\x03")
        self.field("int")
        self.expect(b"\x01\x8d")
        if self.varint() != count:
            raise ValueError(f"Wrong number of dimensions in {field}")
        values = struct.unpack(f"<{count}I", self.read(4 * count))
        self.expect(b"\x01")
        if not all(values):
            raise ValueError(f"Zero dimension in {field}")
        return values

    def binary_size(self):
        token = self.read(1)[0]
        width = {0x9E: 1, 0xA0: 2, 0xA2: 4}.get(token)
        if not width:
            raise ValueError(f"Unknown BXML binary length token {token:#x}")
        return int.from_bytes(self.read(width), "little")

    def finish(self):
        if self._pos != self._end or next(self._frames, None) is not None:
            raise ValueError(f"Unexpected trailing BXML at {self._pos}")
