from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import uuid

from core.petrel_lz4 import iter_petrel_file_blocks
from core.petrel_bxml import _read_bxml_number, _read_varint, _tag, model_records
from core.petrel_model_metadata import PetrelProjectNode, read_project_nodes


_CLASS_MARKER = b"\x42\x2a\x42\x2c\x99"
_PARENT_MARKER = b"\x42\x36\xb1"
_UUID_MARKER = b"\x42\x38\xb1"
_KID_INDEX_MARKER = b"\x42\x3a"
_NAME_MARKER = b"\x42\x3c\x99"
_TECHNICAL_HORIZON = re.compile(r"Horizon\s+\d+", flags=re.IGNORECASE)


@dataclass(frozen=True)
class PetrelNamedHorizon:
    uuid: str
    title: str
    grid_uuid: str
    k_index: int


@dataclass(frozen=True)
class _ProjectStub:
    parent_uuid: str
    uuid: str
    kid_index: int
    title: str


def read_petrel_named_horizons(
    project_path: str | Path, nodes: dict[str, PetrelProjectNode] | None = None,
) -> list[PetrelNamedHorizon]:
    path = Path(project_path)
    if nodes is None:
        nodes = read_project_nodes(path)
    folders = {uid: n.parent_uuid for uid, n in nodes.items() if n.class_name == "HorizonFolder"}
    if not folders:
        return []
    indices = _read_model_horizon_indices(path.with_suffix(".ptd") / "Model.ptd")
    result = []
    for uid, node in nodes.items():
        if node.class_name != "HorizonSubject" or not node.visual_name:
            continue
        grid = folders.get(node.parent_uuid)
        if grid and uid in indices and not _TECHNICAL_HORIZON.fullmatch(node.visual_name):
            result.append(PetrelNamedHorizon(uid, node.visual_name, grid, indices[uid]))
    return result


def _read_class_stubs(raw: bytes, class_name: str) -> list[_ProjectStub]:
    groups = _class_groups(raw)
    group_index = next((index for index, item in enumerate(groups) if item[1] == class_name), None)
    if group_index is None:
        return []
    start = groups[group_index][0]
    end = groups[group_index + 1][0] if group_index + 1 < len(groups) else len(raw)
    segment = raw[start:end]
    result: list[_ProjectStub] = []
    offset = 0
    while True:
        parent_offset = segment.find(_PARENT_MARKER, offset)
        if parent_offset < 0:
            break
        offset = parent_offset + 1
        try:
            parent_uuid = _uuid_after(segment, parent_offset + len(_PARENT_MARKER))
            uuid_offset = segment.find(
                _UUID_MARKER,
                parent_offset + len(_PARENT_MARKER) + 16,
                min(len(segment), parent_offset + 256),
            )
            if uuid_offset < 0:
                continue
            item_uuid = _uuid_after(segment, uuid_offset + len(_UUID_MARKER))
            kid_offset = segment.find(
                _KID_INDEX_MARKER,
                uuid_offset + len(_UUID_MARKER) + 16,
                min(len(segment), uuid_offset + 128),
            )
            if kid_offset < 0:
                continue
            kid_index, value_end = _read_bxml_number(
                segment, kid_offset + len(_KID_INDEX_MARKER)
            )
            name_offset = segment.find(
                _NAME_MARKER,
                value_end,
                min(len(segment), value_end + 160),
            )
            if name_offset < 0:
                continue
            size, value_offset = _read_varint(segment, name_offset + len(_NAME_MARKER))
            value_end = value_offset + size
            if not size or value_end > len(segment):
                continue
            title = segment[value_offset:value_end].decode("utf-8").strip()
            if title:
                result.append(_ProjectStub(parent_uuid, item_uuid, int(kid_index), title))
        except (IndexError, UnicodeDecodeError, ValueError):
            continue
    return result


def _class_groups(raw: bytes) -> list[tuple[int, str]]:
    result: list[tuple[int, str]] = []
    offset = 0
    while True:
        marker_offset = raw.find(_CLASS_MARKER, offset)
        if marker_offset < 0:
            return result
        offset = marker_offset + 1
        try:
            size, value_offset = _read_varint(raw, marker_offset + len(_CLASS_MARKER))
            value_end = value_offset + size
            if not size or value_end > len(raw):
                continue
            name = raw[value_offset:value_end].decode("utf-8")
        except (IndexError, UnicodeDecodeError, ValueError):
            continue
        result.append((marker_offset, name))


def _uuid_after(data: bytes, offset: int) -> str:
    if offset + 16 > len(data):
        raise ValueError("Truncated Petrel project UUID")
    return str(uuid.UUID(bytes_le=data[offset : offset + 16]))


def _read_model_horizon_indices(model_path: Path) -> dict[str, int]:
    if not model_path.is_file():
        return {}
    result = {}
    subject = unique = index = None
    for names, record in model_records(iter_petrel_file_blocks(model_path)):
        if subject is None:
            try:
                subject = _tag(names.index("HorizonSubject"))
                unique = _tag(names.index("unique_tag")) + b"\xb1"
                index = _tag(names.index("horizon_index"))
            except ValueError:
                return {}
        if not record.startswith(subject):
            continue
        pos = record.find(unique)
        if pos < 0:
            continue
        start = pos + len(unique)
        offset = record.find(index, start + 16)
        if offset < 0:
            continue
        uid = _uuid_after(record, start)
        value, _ = _read_bxml_number(record, offset + len(index))
        if isinstance(value, int) and value >= 0:
            result[uid] = value
    return result
