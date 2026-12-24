"""Read-only inspection of ISO Base Media File Format boxes."""

from dataclasses import dataclass
from pathlib import Path
import re
import struct


@dataclass(frozen=True)
class Box:
    kind: bytes
    offset: int
    payload: int
    end: int


CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"moof", b"traf", b"tref",
              b"udta", b"meta", b"mfra", b"edts", b"stsd", b"dref", b"encv", b"enca", b"sinf", b"schi"}
ENCRYPTION = {b"pssh", b"sinf", b"tenc", b"senc", b"encv", b"enca"}
C2PA_UUID = bytes.fromhex("d8fec3d61b0e483c92975828877ec481")
PADDING = {b"free", b"skip", b"wide"}
BOX_LIMIT = 50_000


def finding(code, label, detail, level="info"):
    return {"code": code, "label": label, "detail": detail, "level": level}


def inspect_boxes(path: Path):
    size = path.stat().st_size
    boxes = []
    nodes = []
    findings = []
    protected = set()
    chapter_tracks = set()
    padding = []
    count = 0
    incomplete = False
    trailing = 0

    with path.open("rb") as file:
        def walk(start, end, depth=0, parents=()):
            nonlocal count, incomplete, trailing
            pos = start
            while pos < end:
                if count >= BOX_LIMIT:
                    incomplete = True
                    return
                file.seek(pos)
                header = file.read(min(8, end - pos))
                if len(header) < 8:
                    if depth == 0:
                        trailing = end - pos
                    else:
                        incomplete = True
                    return
                length, kind = struct.unpack(">I4s", header)
                width = 8
                if length == 1:
                    ext = file.read(min(8, end - pos - width))
                    if len(ext) < 8:
                        incomplete = True
                        return
                    length = int.from_bytes(ext, "big")
                    width += 8
                elif length == 0:
                    length = end - pos
                if length < width or pos + length > end:
                    if depth == 0 and boxes and not re.fullmatch(rb"[A-Za-z0-9 ]{4}", kind):
                        trailing = end - pos
                    else:
                        incomplete = True
                    return
                box = Box(kind, pos, pos + width, pos + length)
                parent = parents[-1].kind if parents else None
                nodes.append((box, parents))
                count += 1
                if depth == 0:
                    boxes.append(box)
                if kind in ENCRYPTION:
                    protected.add("加密轨道或 DRM 标记")
                if kind == b"uuid":
                    file.seek(box.payload)
                    if box.end - box.payload >= 16 and file.read(16) == C2PA_UUID:
                        protected.add("C2PA 内容凭证")
                if kind == b"jumb":
                    protected.add("JUMBF 凭证容器")
                if kind == b"chap" and parent == b"tref":
                    file.seek(box.payload)
                    length = box.end - box.payload
                    if length % 4 or length > 4096:
                        incomplete = True
                    else:
                        chapter_tracks.update(value for (value,) in struct.iter_unpack(">I", file.read(length)))
                if kind in PADDING and len(padding) < 100:
                    file.seek(box.payload)
                    if any(file.read(min(4096, box.end - box.payload))):
                        padding.append(box)
                is_metadata_item = parent == b"ilst"
                is_visual_entry = parent == b"stsd" and kind in {b"avc1", b"avc3", b"hvc1", b"hev1", b"dvh1", b"dvhe"}
                if kind in CONTAINERS or kind == b"ilst" or is_metadata_item or is_visual_entry:
                    if depth >= 16:
                        incomplete = True
                        return
                    # Full-box headers precede the child boxes in meta and stsd.
                    offset = {b"meta": 4, b"stsd": 8, b"dref": 8, b"encv": 78, b"enca": 28}.get(kind, 0)
                    if is_visual_entry:
                        offset = 78
                    if kind == b"meta":
                        file.seek(box.payload + 4)
                        if file.read(4) in {b"hdlr", b"keys", b"ilst"}:
                            offset = 0  # Legacy QuickTime meta box.
                    if box.payload + offset <= box.end:
                        walk(box.payload + offset, box.end, depth + 1, (*parents, box))
                pos = box.end

        walk(0, size)

    for label in sorted(protected):
        findings.append(finding("protected", label, "此文件可供扫描，导出已停用。", "warning"))
    if incomplete:
        findings.append(finding("structure", "容器结构检查未完成", "存在异常盒长度或超出解析范围。", "warning"))
    if trailing:
        findings.append(finding("trailing", "文件末尾有附加数据", f"{trailing:,} 字节", "notice"))
    if padding:
        findings.append(finding("padding", "填充盒含非零数据",
                                f"前缀抽查发现 {len(padding)} 个；仍需进一步确认其用途。", "notice"))
    if any(box.kind == b"moof" for box in boxes):
        findings.append(finding("fragmented", "分片 MP4", "数据分布于 moof / mdat 盒。"))
    if sum(box.kind == b"moov" for box in boxes) != 1:
        findings.append(finding("moov", "影片索引数量异常", "通常应有且仅有一个 moov 盒。", "warning"))
        incomplete = True
    return {
        "boxes": [{"type": box.kind.decode("latin1"), "offset": box.offset, "size": box.end - box.offset}
                  for box in boxes[:200]],
        "protected": sorted(protected),
        "nodes": nodes,
        "trailing": trailing,
        "chapter_tracks": sorted(chapter_tracks),
        "incomplete": incomplete,
        "findings": findings,
    }
