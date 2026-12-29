from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from bisect import bisect_right
import uuid

from core.petrel_lz4 import PETREL_LZ4_MAGIC, iter_petrel_file_blocks, read_petrel_lz4_bytes
from core.petrel_bxml import Stream, _read_bxml_dictionary, _read_varint, _tag, model_records, unpack


PETREL_MODEL_DATA = "Model.ptd"


@dataclass(frozen=True)
class PetrelProjectNode:
    uuid: str
    parent_uuid: str | None
    visual_name: str | None
    class_name: str | None = None


@dataclass(frozen=True)
class PetrelPropertyPath:
    title: str | None
    grid_uuid: str | None
    folder_path: tuple[str, ...]


def read_petrel_object_names(ptd_path: str | Path, droids: list[str]) -> dict[str, str]:
    model_path = Path(ptd_path) / PETREL_MODEL_DATA
    if not model_path.is_file():
        return {}
    return _model_names(model_path, droids, parent=False)


def read_petrel_parent_names(ptd_path: str | Path, droids: list[str]) -> dict[str, str]:
    model_path = Path(ptd_path) / PETREL_MODEL_DATA
    if not model_path.is_file():
        return {}
    return _model_names(model_path, droids, parent=True)


def _model_names(model_path, droids, *, parent):
    wanted = {uuid.UUID(uid).bytes_le: uid for droid in droids if (uid := _plain_uuid(droid))}
    result = {}
    unique = name = well = None
    for names, record in model_records(iter_petrel_file_blocks(model_path)):
        if unique is None:
            if "unique_tag" not in names or "name" not in names:
                continue
            unique = _tag(names.index("unique_tag")) + b"\xb1"
            name = _tag(names.index("name"))
            if parent:
                if "WellTraceSubject" not in names:
                    return {}
                well = _tag(names.index("WellTraceSubject"))
        if parent and not record.startswith(well):
            continue
        pos = record.find(unique)
        if pos < 0:
            continue
        start = pos + len(unique)
        own = record[start:start+16]
        if not parent and own not in wanted:
            continue
        title = _read_name_after_guid(record, start + 16, name)
        if not title:
            continue
        if parent:
            pos = record.find(b"\xb1", start + 16)
            while pos >= 0:
                guid = record[pos+1:pos+17]
                if guid in wanted and guid != own:
                    result[wanted[guid]] = title
                pos = record.find(b"\xb1", pos + 1)
        else:
            result[wanted[own]] = title
    return result


def read_project_nodes(project_path: str | Path) -> dict[str, PetrelProjectNode]:
    path = Path(project_path)
    if not path.is_file():
        return {}
    source = path.read_bytes()
    lz4_offset = source.find(PETREL_LZ4_MAGIC)
    if lz4_offset < 0:
        return {}
    try:
        raw = read_petrel_lz4_bytes(source[lz4_offset:], max_bytes=64 * 1024 * 1024)
        return extract_petrel_project_nodes(raw)
    except (EOFError, OSError, ValueError):
        return {}


def _guid(stream):
    if stream.peek() in (0x81, 0xA9):
        stream.read(1)
        return None
    stream.expect(b"\xb1")
    return str(uuid.UUID(bytes_le=stream.read(16)))


def _items(stream, field):
    stream.field(field)
    size = dict(stream.attributes()).get("Size")
    if not isinstance(size, int):
        raise ValueError(f"Missing collection size for {field}")
    return range(size)


def extract_petrel_project_nodes(raw: bytes) -> dict[str, PetrelProjectNode]:
    stream = Stream(raw, map_pages=True)
    stream.root("ProjectSerializer", "node")
    stream.field("storage_config")
    for field in ("repository_service", "repository_sarchive_session", "subject_sarchive_session"):
        stream.field(field)
        stream.text()
    stream.expect(b"\x01")
    stream.field("ansi_code_page")
    stream.integer()
    fingerprints = _items(stream, "finger_prints")
    stream.field("Version")
    stream.integer()
    for _ in fingerprints:
        stream.field("finger_print")
        for field in ("id", "current_version", "error_message", "severity"):
            stream.field(field)
            if field != "current_version":
                stream.text()
            else:
                stream.number()
        stream.expect(b"\x01")
    stream.expect(b"\x01")
    stream.field("active_draw_target_tag")
    _guid(stream)
    stream.field("class_infos")
    dict(stream.attributes())
    nodes = {}
    for _ in _items(stream, "map"):
        stream.field("entry")
        stream.field("key")
        class_name = stream.text()
        stream.field("value")
        dict(stream.attributes())
        for _ in _items(stream, "stubs"):
            stream.field("item")
            kind = dict(stream.attributes()).get("Type")
            stream.field("parentTag")
            parent = _guid(stream)
            if kind == "SubjectStub":
                stream.field("uniqueTag")
                uid = _guid(stream)
                stream.field("kidIndex")
                if stream.peek() == 0xB3:
                    stream.read(9)
                else:
                    stream.number()
                stream.field("visualName")
                name = stream.text().strip()
                stream.boolean("hasVisibleIcon")
                for _ in _items(stream, "dataFiles"):
                    stream.field("item")
                    stream.text()
                stream.expect(b"\x01")
                stream.field("updateInfo")
                dict(stream.attributes())
                stream.field("time")
                stream.expect(b"\x97")
                stream.read(8)
                stream.field("username")
                stream.text()
                stream.expect(b"\x01")
                if uid and (uid not in nodes or name):
                    nodes[uid] = PetrelProjectNode(uid, parent, name or None, class_name)
            elif kind not in ("UserDataStub", "StorableStub"):
                raise ValueError(f"Unsupported project stub: {kind}")
            stream.expect(b"\x01")
        stream.expect(b"\x01\x01\x01")
    return nodes


def legacy_project_nodes(raw: bytes) -> dict[str, PetrelProjectNode]:
    names, stream = unpack(raw)
    try:
        unique_marker = _tag(names.index("uniqueTag")) + b"\xb1"
        parent_marker = _tag(names.index("parentTag"))
        visual_marker = _tag(names.index("visualName"))
    except ValueError:
        return {}

    nodes: dict[str, PetrelProjectNode] = {}
    offset = 0
    previous_end = 0
    while True:
        unique_offset = stream.find(unique_marker, offset)
        if unique_offset < 0:
            break
        uuid_offset = unique_offset + len(unique_marker)
        if uuid_offset + 16 > len(stream):
            break
        object_uuid = str(uuid.UUID(bytes_le=stream[uuid_offset : uuid_offset + 16])).lower()
        parent_uuid = _stub_parent_uuid(stream, parent_marker, previous_end, unique_offset)
        next_unique = stream.find(unique_marker, uuid_offset + 16)
        value_end = min(len(stream), next_unique if next_unique >= 0 else uuid_offset + 1024)
        visual_name = _stub_visual_name(stream, visual_marker, uuid_offset + 16, value_end)
        current = nodes.get(object_uuid)
        if current is None or visual_name:
            nodes[object_uuid] = PetrelProjectNode(object_uuid, parent_uuid, visual_name)
        previous_end = uuid_offset + 16
        offset = uuid_offset + 16
    return nodes


def resolve_petrel_property_paths(
    nodes: dict[str, PetrelProjectNode],
    property_droids: list[str],
    grid_droids: list[str],
) -> dict[str, PetrelPropertyPath]:
    grid_ids = {_plain_uuid(value) for value in grid_droids}
    grid_ids.discard(None)
    result: dict[str, PetrelPropertyPath] = {}
    for droid in property_droids:
        property_uuid = _plain_uuid(droid)
        if property_uuid is None or property_uuid not in nodes:
            continue
        leaf = nodes[property_uuid]
        folders: list[str] = []
        grid_uuid: str | None = None
        current_uuid = leaf.parent_uuid
        visited = {property_uuid}
        while current_uuid and current_uuid not in visited:
            visited.add(current_uuid)
            if current_uuid in grid_ids:
                grid_uuid = current_uuid
                break
            current = nodes.get(current_uuid)
            if current is None:
                break
            if current.visual_name and current.visual_name != "Properties":
                folders.append(current.visual_name)
            current_uuid = current.parent_uuid
        result[property_uuid] = PetrelPropertyPath(
            title=leaf.visual_name,
            grid_uuid=grid_uuid,
            folder_path=tuple(reversed(folders)),
        )
    return result


def _stub_parent_uuid(data: bytes, marker: bytes, start: int, end: int) -> str | None:
    offset = data.rfind(marker, max(start, end - 256), end)
    value_offset = offset + len(marker) if offset >= 0 else -1
    if value_offset < 0 or value_offset + 17 > len(data) or data[value_offset] != 0xB1:
        return None
    return str(uuid.UUID(bytes_le=data[value_offset + 1 : value_offset + 17])).lower()


def _stub_visual_name(data: bytes, marker: bytes, start: int, end: int) -> str | None:
    offset = data.find(marker, start, end)
    value_offset = offset + len(marker) if offset >= 0 else -1
    if value_offset < 0 or value_offset >= len(data) or data[value_offset] != 0x99:
        return None
    try:
        size, text_offset = _read_varint(data, value_offset + 1)
    except (IndexError, ValueError):
        return None
    text_end = text_offset + size
    if not size or text_end > len(data):
        return None
    try:
        return data[text_offset:text_end].decode("utf-8").strip() or None
    except UnicodeDecodeError:
        return None


def extract_petrel_object_names(raw: bytes, droids: list[str]) -> dict[str, str]:
    names, _body_offset = _read_bxml_dictionary(raw)
    try:
        name_tag = _tag(names.index("name"))
    except ValueError:
        return {}

    wanted: dict[bytes, str] = {}
    for droid in droids:
        normalized = _plain_uuid(droid)
        if normalized is not None:
            wanted[uuid.UUID(normalized).bytes_le] = normalized

    # One pass over GUID markers (0xB1 + 16 bytes) instead of a full scan per
    # droid; later occurrences win, as before.
    result: dict[str, str] = {}
    marker_offset = raw.find(b"\xb1")
    while marker_offset >= 0:
        guid_offset = marker_offset + 1
        normalized = wanted.get(raw[guid_offset : guid_offset + 16])
        if normalized is not None:
            name = _read_name_after_guid(raw, guid_offset + 16, name_tag)
            if name:
                result[normalized] = name
        marker_offset = raw.find(b"\xb1", guid_offset)
    return result


def extract_petrel_parent_names(raw: bytes, droids: list[str]) -> dict[str, str]:
    names, _body_offset = _read_bxml_dictionary(raw)
    try:
        unique_tag = _tag(names.index("unique_tag")) + b"\xb1"
        name_tag = _tag(names.index("name")) + b"\x99"
    except ValueError:
        return {}
    segments = _object_segments(raw)
    segment_starts = [start for start, _end in segments]
    result: dict[str, str] = {}
    for droid in droids:
        normalized = _plain_uuid(droid)
        if normalized is None:
            continue
        guid = uuid.UUID(normalized).bytes_le
        occurrence = 0
        while True:
            guid_offset = raw.find(guid, occurrence)
            if guid_offset < 0:
                break
            occurrence = guid_offset + 1
            segment_index = bisect_right(segment_starts, guid_offset) - 1
            if segment_index < 0:
                continue
            start, end = segments[segment_index]
            if not (start <= guid_offset < end):
                continue
            segment = raw[start:end]
            own_uuid = _segment_uuid(segment, unique_tag)
            if own_uuid == normalized:
                continue
            name = _segment_name(segment, name_tag)
            if name:
                result[normalized] = name
                break
    return result


def _read_name_after_guid(raw: bytes, offset: int, name_tag: bytes) -> str | None:
    marker = name_tag + b"\x99"
    marker_offset = raw.find(marker, offset, min(len(raw), offset + 512))
    if marker_offset < 0:
        return None
    try:
        size, value_offset = _read_varint(raw, marker_offset + len(marker))
    except (IndexError, ValueError):
        return None
    if not size or size > 4096 or value_offset + size > len(raw):
        return None
    try:
        value = raw[value_offset : value_offset + size].decode("utf-8")
    except UnicodeDecodeError:
        return None
    return value.strip() or None


def _object_segments(raw: bytes) -> list[tuple[int, int]]:
    segments: list[tuple[int, int]] = []
    offset = 0
    while True:
        marker_offset = raw.find(b"\xa2\xa0", offset)
        if marker_offset < 0:
            return segments
        offset = marker_offset + 2
        try:
            size, start = _read_varint(raw, offset)
        except (IndexError, ValueError):
            continue
        end = start + size
        if size and end <= len(raw):
            segments.append((start, end))


def _segment_uuid(segment: bytes, unique_tag: bytes) -> str | None:
    offset = segment.find(unique_tag)
    if offset < 0 or offset + len(unique_tag) + 16 > len(segment):
        return None
    try:
        return str(uuid.UUID(bytes_le=segment[offset + len(unique_tag) : offset + len(unique_tag) + 16]))
    except ValueError:
        return None


def _segment_name(segment: bytes, name_tag: bytes) -> str | None:
    offset = segment.find(name_tag)
    if offset < 0:
        return None
    try:
        size, value_offset = _read_varint(segment, offset + len(name_tag))
    except (IndexError, ValueError):
        return None
    if not size or size > 4096 or value_offset + size > len(segment):
        return None
    try:
        return segment[value_offset : value_offset + size].decode("utf-8").strip() or None
    except UnicodeDecodeError:
        return None


def _plain_uuid(value: str) -> str | None:
    candidate = str(value).rsplit("/", 1)[-1]
    try:
        return str(uuid.UUID(candidate))
    except ValueError:
        return None
