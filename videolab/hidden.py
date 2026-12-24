"""Inspect ordinary MP4 metadata and construct narrowly scoped byte edits."""

from array import array
import base64
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
import io
import json
import re
import struct
import zipfile
import zlib

from .container import PADDING, finding


PLATFORM_ID = re.compile(
    rb"""(?i)(?<![\w-])(?:vid|video_?id|aweme_?id|note_?id)["']?\s*[:=]\s*["']?([a-z0-9_-]{3,128})(?![\w-])"""
)
ID_KEYS = {b"vid", b"video_id", b"videoid", b"aweme_id", b"awemeid", b"note_id", b"noteid"}
ENCODERS = {
    bytes.fromhex("dc45e9bde6d948b7962cd820d923eeef"): b"x264 -",
    bytes.fromhex("2ca2de09b51747dbbb55a4fe7fc2fc4e"): b"x265 ",
}
XIAOHONGSHU_HEVC = b"Xiaohongshu HEVC"
XHS_TEXT_KEYS = ID_KEYS | {b"platform", b"encoder", b"codec", b"version", b"app", b"app_version"}
XHS_PLAIN = re.compile(rb"(?i)(?:xiaohongshu(?:[ _-]+hevc)?|xhs(?:[ _-]+hevc)?)(?:[ /v._-]+[0-9]+(?:[._-][0-9]+)*)?")
XHS_ENCODER = re.compile(
    rb"Encoder\. Copyright \(c\) [0-9]{4}\. All rights reserved\. Version [0-9]+(?:\.[0-9]+)*\."
    rb" preset[0-9]+ keyint[0-9]+ rc=(?:CRF|ABR|CBR|CQP) [0-9]+(?:\.[0-9]+)?"
)
TABLE_LIMIT = 2_000_000
SCAN_LIMIT = 24 * 1024 * 1024
REGION_LIMIT = 4 * 1024 * 1024
MEDIA_READ_LIMIT = 4 * 1024**3
PATCH_LIMIT = 30_000
SIGNATURES = re.compile(rb"PK\x03\x04|%PDF-[12]\.[0-9]|\x89PNG\r\n\x1a\n|\xff\xd8\xff|-----BEGIN [A-Z ]*PRIVATE KEY-----")


@dataclass(frozen=True)
class Edit:
    offset: int
    before: bytes
    category: str
    after: bytes | None = None

    @property
    def replacement(self):
        return b" " * len(self.before) if self.after is None else self.after


class InvalidIndex(ValueError):
    pass


def read_box(file, box, limit):
    size = box.end - box.payload
    if size < 0 or size > limit:
        raise InvalidIndex("表长度超出分析范围。")
    file.seek(box.payload)
    data = file.read(size)
    if len(data) != size:
        raise InvalidIndex("表数据不完整。")
    return data


def u32(data, offset=0):
    return struct.unpack_from(">I", data, offset)[0]


def counted(file, box, width, header=8):
    data = read_box(file, box, TABLE_LIMIT * max(width, 4) + header)
    if len(data) < header or data[0] != 0:
        raise InvalidIndex("样本表格式无效。")
    count = u32(data, header - 4)
    if count > TABLE_LIMIT or len(data) != header + width * count:
        raise InvalidIndex("样本表条目数与长度不符。")
    return memoryview(data)[header:]


def sample_sizes(file, table):
    if b"stsz" in table:
        box = table[b"stsz"]
        data = read_box(file, box, TABLE_LIMIT * 4 + 12)
        if len(data) < 12 or data[0] != 0:
            raise InvalidIndex("stsz 格式无效。")
        size, count = struct.unpack_from(">II", data, 4)
        if count > TABLE_LIMIT or len(data) != 12 + (0 if size else count * 4):
            raise InvalidIndex("stsz 条目数与长度不符。")
        return array("I", [size]) * count if size else array("I", (n for (n,) in struct.iter_unpack(">I", data[12:])))
    box = table.get(b"stz2")
    if not box:
        raise InvalidIndex("缺少样本大小表。")
    data = read_box(file, box, TABLE_LIMIT * 2 + 12)
    if len(data) < 12 or data[0] != 0:
        raise InvalidIndex("stz2 格式无效。")
    bits, count = data[7], u32(data, 8)
    if bits not in (4, 8, 16) or count > TABLE_LIMIT or len(data) != 12 + (bits * count + 7) // 8:
        raise InvalidIndex("stz2 条目数与长度不符。")
    raw = data[12:]
    if bits == 4:
        return array("I", (raw[i // 2] >> 4 if i % 2 == 0 else raw[i // 2] & 15 for i in range(count)))
    if bits == 8:
        return array("I", map(int, raw))
    return array("I", (n for (n,) in struct.iter_unpack(">H", raw)))


def ordered_chunks(file, table, sizes):
    offset = table.get(b"stco") or table.get(b"co64")
    if offset is None or b"stsc" not in table:
        raise InvalidIndex("缺少样本块索引。")
    width, fmt = (4, ">I") if offset.kind == b"stco" else (8, ">Q")
    offsets = counted(file, offset, width)
    entries = list(struct.iter_unpack(">III", counted(file, table[b"stsc"], 12)))
    chunks = len(offsets) // width
    if not chunks and not sizes and not entries:
        return
    if not entries or entries[0][0] != 1 or entries[-1][0] > chunks:
        raise InvalidIndex("样本块编号不连续。")
    if any(not samples or not desc for _, samples, desc in entries):
        raise InvalidIndex("块引用了空样本组或无效描述。")
    if any(left[0] >= right[0] for left, right in zip(entries, entries[1:])):
        raise InvalidIndex("样本块编号顺序异常。")
    entry = sample = 0
    for index, (start,) in enumerate(struct.iter_unpack(fmt, offsets), 1):
        if entry + 1 < len(entries) and entries[entry + 1][0] == index:
            entry += 1
        _, count, description = entries[entry]
        end = sample + count
        if end > len(sizes):
            raise InvalidIndex("样本块引用超出样本大小表。")
        yield start, sample, end, description
        sample = end
    if sample != len(sizes):
        raise InvalidIndex("样本块未覆盖所有样本。")


def track_tables(file, container):
    tracks = {box.offset: {} for box, _ in container["nodes"] if box.kind == b"trak"}
    for box, parents in container["nodes"]:
        track = next((parent for parent in reversed(parents) if parent.kind == b"trak"), None)
        if track is None:
            continue
        table = tracks[track.offset]
        if parents[-1].kind in {b"stbl", b"edts"} and box.kind in {
            b"stsz", b"stz2", b"stsc", b"stco", b"co64", b"stsd", b"stts", b"elst"
        }:
            if box.kind in table:
                raise InvalidIndex("同一轨道出现重复的索引盒。")
            table[box.kind] = box
        if box.kind == b"tkhd" and parents[-1].kind == b"trak":
            file.seek(box.payload)
            data = file.read(min(24, box.end - box.payload))
            if data and len(data) >= (24 if data[0] == 1 else 16):
                table[b"track_id"] = u32(data, 20 if data[0] == 1 else 12)
        if parents[-1].kind == b"stsd" and box.kind in {b"avc1", b"avc3", b"hvc1", b"hev1", b"dvh1", b"dvhe"}:
            file.seek(box.payload + 24)
            if box.end - box.payload >= 28:
                table.setdefault(b"declared_sizes", []).append(struct.unpack(">HH", file.read(4)))
        if parents[-1].kind == b"dref":
            file.seek(box.payload)
            flags = file.read(min(box.end - box.payload, 4))
            if box.kind != b"url " or len(flags) != 4 or flags[-1] & 1 == 0:
                raise InvalidIndex("存在外部或特殊媒体引用。")
        if box.kind in {b"avcC", b"hvcC"} and len(parents) >= 2 and parents[-2].kind == b"stsd":
            table.setdefault(b"codec_boxes", []).append(box)
    return tracks.values()


def codec_config(file, table):
    entries = table.get(b"codec_boxes", [])
    if len(entries) != 1 or b"stsd" not in table:
        return None
    file.seek(table[b"stsd"].payload + 4)
    if int.from_bytes(file.read(4), "big") != 1:
        return None
    box = entries[0]
    prefix = 5 if box.kind == b"avcC" else 22
    file.seek(box.payload)
    data = file.read(min(prefix, box.end - box.payload))
    if len(data) != prefix or data[0] != 1:
        return None
    return box.kind == b"hvcC", (data[-1] & 3) + 1


def rbsp(data):
    body = bytearray()
    positions = []
    zeros = 0
    for i, value in enumerate(data):
        if zeros == 2 and value == 3 and i + 1 < len(data) and data[i + 1] <= 3:
            zeros = 0
            continue
        body.append(value)
        positions.append(i)
        zeros = min(2, zeros + 1) if value == 0 else 0
    return bytes(body), positions


def sei_messages(data):
    offset = 0
    while offset < len(data):
        if offset == len(data) - 1 and data[offset] == 128:
            return
        fields = []
        for _ in range(2):
            value = 0
            while offset < len(data) and data[offset] == 255:
                offset += 1
                value += 255
            if offset >= len(data):
                return
            fields.append(value + data[offset])
            offset += 1
        payload_type, size = fields
        end = offset + size
        if end >= len(data):
            return
        yield payload_type, offset, end
        offset = end


def private_messages(sample, hevc, length_size):
    pos = 0
    header = 2 if hevc else 1
    while pos + length_size <= len(sample):
        size = int.from_bytes(sample[pos:pos + length_size], "big")
        start = pos + length_size
        end = start + size
        if size < header or end > len(sample):
            return
        kind = (sample[start] >> 1) & 63 if hevc else sample[start] & 31
        if kind in ({39, 40} if hevc else {6}) and size <= REGION_LIMIT:
            body_start = start + header
            yield body_start, sample[body_start:end]
        pos = end


def hevc_config_messages(file, table):
    box = table[b"codec_boxes"][0]
    data = read_box(file, box, REGION_LIMIT)
    if len(data) < 23:
        return
    pos = 23
    for _ in range(data[22]):
        if pos + 3 > len(data):
            return
        kind = data[pos] & 63
        count = int.from_bytes(data[pos + 1:pos + 3], "big")
        pos += 3
        for _ in range(count):
            if pos + 2 > len(data):
                return
            size = int.from_bytes(data[pos:pos + 2], "big")
            start = pos + 2
            pos = start + size
            if size < 2 or pos > len(data):
                return
            if kind in {39, 40}:
                yield box.payload + start + 2, data[start + 2:pos]


def record_sei(data, position, output, uuids, edits):
    body, offsets = rbsp(data)
    for message, left, right in sei_messages(body):
        if message != 5 or right - left < 16:
            continue
        uuid = body[left:left + 16]
        uuids[uuid.hex()] += 1
        payload = body[left + 16:right]
        output["private_sei"] += 1
        # Only edit recognizable plaintext identifiers and known encoder text.
        plaintext = payload.rstrip(b"\0")
        is_text = all(32 <= byte <= 126 or byte in (9, 10, 13) for byte in plaintext)
        if uuid == XIAOHONGSHU_HEVC and is_text and xhs_metadata(plaintext):
            payload_size = right - left
            type_index = left - (payload_size // 255 + 2)
            raw_start, raw_end = offsets[type_index], offsets[right - 1] + 1
            if raw_end - raw_start == right - type_index:
                # Keep the length field and replace only this ordinary message
                # with the standard SEI filler type and filler bytes.
                filler = b"\x03" + body[type_index + 1:left] + b"\xff" * payload_size
                edits.append(Edit(position + raw_start, data[raw_start:raw_end], "小红书 SEI 标记", filler))
                continue
        changes = tag_edits(plaintext, left + 16) if is_text else []
        prefix = ENCODERS.get(uuid)
        if prefix and plaintext.startswith(prefix) and is_text:
            changes = [Edit(left + 16, plaintext, "SEI encoder")]
        for edit in changes:
            end = edit.offset + len(edit.before) - 1
            if offsets[end] - offsets[edit.offset] + 1 == len(edit.before):
                category = "SEI VID" if edit.category == "VID" else edit.category
                edits.append(Edit(position + offsets[edit.offset], edit.before, category))


def xhs_metadata(data):
    data = data.strip()
    if not data or XHS_PLAIN.fullmatch(data) or XHS_ENCODER.fullmatch(data):
        return True
    if (match := PLATFORM_ID.fullmatch(data)) and match.end(1) == len(data):
        return True
    try:
        mapping = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        return False
    return isinstance(mapping, dict) and bool(mapping) and all(
        key.isascii() and key.lower().encode("ascii") in XHS_TEXT_KEYS and
        isinstance(value, (str, int)) and re.fullmatch(r"[a-zA-Z0-9 _./-]{1,160}", str(value))
        for key, value in mapping.items()
    )


def tag_edits(data, base, key=b""):
    key = key.lower().strip()
    if key in ID_KEYS and re.fullmatch(rb"[\w-]{3,128}", data.strip()):
        value = data.strip()
        return [Edit(base + data.find(value), value, "VID")]
    if key in {b"encoder", b"\xa9too"} and data.strip() and b"\x00" not in data:
        return [Edit(base, data, "encoder")]
    return [Edit(base + match.start(1), match.group(1), "VID") for match in PLATFORM_ID.finditer(data)]


def metadata_edits(file, container):
    edits = []
    freeform = {}
    keys = {}
    for box, parents in container["nodes"]:
        if box.kind in {b"name", b"keys"} and parents and box.end - box.payload <= REGION_LIMIT:
            data = read_box(file, box, REGION_LIMIT)
            if box.kind == b"name" and parents[-1].kind == b"----":
                freeform[parents[-1].offset] = data[4:]
            if box.kind == b"keys" and parents[-1].kind == b"meta" and len(data) >= 8:
                cursor = 8
                for index in range(1, min(5000, u32(data, 4)) + 1):
                    if cursor + 8 > len(data):
                        break
                    size = u32(data, cursor)
                    if size < 8 or cursor + size > len(data):
                        break
                    keys[(parents[-1].offset, index)] = data[cursor + 8:cursor + size]
                    cursor += size
    for box, parents in container["nodes"]:
        if box.kind != b"data" or len(parents) < 3 or parents[-2].kind != b"ilst":
            continue
        if not 8 <= box.end - box.payload <= REGION_LIMIT:
            continue
        data = read_box(file, box, REGION_LIMIT)
        if u32(data) != 1:
            continue
        item = parents[-1]
        key = freeform.get(item.offset, keys.get((parents[-3].offset, int.from_bytes(item.kind, "big")), item.kind))
        edits.extend(tag_edits(data[8:], box.payload + 8, key))
    return edits


def timeline_findings(file, table, output):
    box = table.get(b"elst")
    if box:
        data = read_box(file, box, TABLE_LIMIT * 20 + 8)
        if len(data) < 8 or data[0] not in {0, 1}:
            raise InvalidIndex("edit list 头部无效。")
        fmt = ">Qqhh" if data[0] == 1 else ">Iihh"
        if len(data) != 8 + u32(data, 4) * struct.calcsize(fmt):
            raise InvalidIndex("edit list 长度与条目数不符。")
        output["edit_lists"] += 1
        output["edit_entries"] += u32(data, 4)
        output["unusual_edits"] += sum(time < -1 or rate not in (0, 1) or fraction != 0
                                       for _, time, rate, fraction in struct.iter_unpack(fmt, data[8:]))
    box = table.get(b"stts")
    if box:
        output["zero_duration_samples"] += sum(count for count, delta in struct.iter_unpack(">II", counted(file, box, 8)) if not delta)


def indexed_ranges(file, container, output, edits):
    mdats = [(box.payload, box.end) for box, owners in container["nodes"] if box.kind == b"mdat" and not owners]
    if not mdats or any(box.kind == b"moof" for box, parents in container["nodes"] if not parents):
        raise InvalidIndex("分片布局或缺少 mdat，完整样本覆盖检查已跳过。")
    starts = [left for left, _ in mdats]
    used = []
    consumed = 0
    uuids = Counter()
    tracks = track_tables(file, container)
    if not tracks:
        raise InvalidIndex("没有找到轨道样本表。")
    for table in tracks:
        if table.get(b"declared_sizes"):
            output["declared_sizes"].append({"id": table.get(b"track_id"), "sizes": table[b"declared_sizes"]})
        sizes = sample_sizes(file, table)
        codec = codec_config(file, table)
        if codec and codec[0]:
            for position, data in hevc_config_messages(file, table):
                record_sei(data, position, output, uuids, edits)
        timeline_findings(file, table, output)
        for start, first, last, description in ordered_chunks(file, table, sizes):
            lengths = sizes[first:last]
            end = start + sum(lengths)
            mdat = bisect_right(starts, start) - 1
            if mdat < 0 or end > mdats[mdat][1]:
                raise InvalidIndex("轨道样本引用落在 mdat 之外。")
            if end > start:
                used.append((start, end))
            if len(used) > TABLE_LIMIT:
                raise InvalidIndex("合计样本块数量超出分析范围。")
            if not codec or description != 1:
                continue
            position = start
            for length in lengths:
                if length and length <= 16 * 1024**2 and consumed + length <= MEDIA_READ_LIMIT:
                    file.seek(position)
                    sample = file.read(length)
                    consumed += length
                    for base, data in private_messages(sample, *codec):
                        record_sei(data, position + base, output, uuids, edits)
                elif length:
                    output["sei_limited"] = True
                position += length
    output["sei_uuids"] = dict(uuids.most_common(30))
    gaps = []
    ordered = iter(sorted(used))
    start, end = next(ordered, (None, None))
    overlaps = False
    for left, right in mdats:
        cursor = left
        while start is not None and start < right:
            if start > cursor:
                gaps.append((cursor, start, "mdat"))
            if start < cursor:
                overlaps = True
            cursor = max(cursor, end)
            start, end = next(ordered, (None, None))
        if cursor < right:
            gaps.append((cursor, right, "mdat"))
    if overlaps:
        edits.clear()
        output["notes"].append("样本块互有重叠，跳过 SEI 写入。")
    return gaps


def valid_png(data):
    offset = 8
    first = True
    while offset + 12 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + 12 + length
        if end > len(data) or (first and (kind != b"IHDR" or length != 13)):
            return False
        if zlib.crc32(data[offset + 4:end - 4]) != u32(data, end - 4):
            return False
        if kind == b"IEND":
            return length == 0 and b"IDAT" in data[:offset]
        first = False
        offset = end
    return False


def identified_file(data):
    if data.startswith(b"PK\x03\x04"):
        end = data.find(b"PK\x05\x06", 4)
        if end < 0 or end + 22 > len(data):
            return None
        end += 22 + int.from_bytes(data[end + 20:end + 22], "little")
        try:
            with zipfile.ZipFile(io.BytesIO(data[:end])) as archive:
                if archive.infolist() and all(data[entry.header_offset:entry.header_offset + 4] == b"PK\x03\x04"
                                               for entry in archive.infolist()):
                    return "ZIP"
        except (zipfile.BadZipFile, ValueError, NotImplementedError):
            return None
    if data.startswith(b"%PDF-"):
        end = re.search(rb"startxref[\r\n \t]+(\d{1,10})\s+%%EOF", data)
        if end:
            pos = int(end.group(1))
            if pos < end.start() and re.match(rb"xref\b|\d+\s+\d+\s+obj", data[pos:pos + 80]):
                return "PDF"
    if data.startswith(b"\x89PNG") and valid_png(data):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        pos = 2
        dimensions = False
        while pos + 4 <= len(data) and data[pos] == 255:
            marker = data[pos + 1]
            length = int.from_bytes(data[pos + 2:pos + 4], "big")
            if length < 2 or pos + 2 + length > len(data):
                break
            if marker in {0xc0, 0xc1, 0xc2} and length >= 8:
                dimensions = any(data[pos + 5:pos + 9])
            if marker == 0xda:
                if dimensions and data.find(b"\xff\xd9", pos + 2 + length) >= 0:
                    return "JPEG"
                break
            pos += length + 2
    if data.startswith(b"-----BEGIN "):
        pem = re.match(rb"-----BEGIN ([A-Z ]*PRIVATE KEY)-----\r?\n([A-Za-z0-9+/=\r\n]{32,65536})-----END \1-----", data)
        if pem:
            try:
                decoded = base64.b64decode(b"".join(pem[2].splitlines()), validate=True)
                if decoded.startswith(b"openssh-key-v1\0") or (len(decoded) > 8 and decoded[0] == 0x30 and
                        ((decoded[1] < 128 and decoded[1] + 2 == len(decoded)) or
                         (1 <= decoded[1] - 128 <= 4 and
                          int.from_bytes(decoded[2:2 + decoded[1] - 128], "big") + 2 + decoded[1] - 128 == len(decoded)))):
                    return "PEM 私钥结构"
            except (ValueError, IndexError):
                return None
    return None


def inspect_hidden(path, container, deep=False):
    result = {"private_sei": 0, "sei_uuids": {}, "sei_limited": False, "edit_lists": 0, "edit_entries": 0,
              "unusual_edits": 0, "declared_sizes": [],
              "zero_duration_samples": 0, "gaps": 0, "gap_bytes": 0, "nonzero_regions": [],
              "regions_sampled": False, "embedded": [], "notes": []}
    with path.open("rb") as file:
        edits = metadata_edits(file, container)
        gap_edits = []
        regions = [(box.payload, box.end, box.kind.decode("ascii")) for box, _ in container["nodes"] if box.kind in PADDING]
        if container["trailing"]:
            size = path.stat().st_size
            regions.append((size - container["trailing"], size, "tail"))
        if deep and not container["incomplete"] and not container["protected"]:
            try:
                gaps = indexed_ranges(file, container, result, gap_edits)
                result["gaps"] = len(gaps)
                result["gap_bytes"] = sum(end - start for start, end, _ in gaps)
                regions.extend(gaps)
                edits.extend(gap_edits)
            except (InvalidIndex, struct.error) as error:
                result["notes"].append(str(error))
        elif deep:
            result["notes"].append("带有凭证、加密标记或异常结构，样本索引与 SEI 检查已跳过。")
        inspected = 0
        for start, end, kind in regions:
            if not deep and kind == "mdat":
                continue
            limit = min(end - start, REGION_LIMIT, SCAN_LIMIT - inspected)
            if limit < end - start:
                result["regions_sampled"] = True
            if not limit:
                if inspected >= SCAN_LIMIT:
                    break
                continue
            file.seek(start)
            data = file.read(limit)
            inspected += len(data)
            if not any(data):
                continue
            if len(result["nonzero_regions"]) < 100:
                result["nonzero_regions"].append({"kind": kind, "offset": start, "bytes": end - start})
            edits.extend(tag_edits(data, start))
            if deep and len(result["embedded"]) < 30:
                for match in list(SIGNATURES.finditer(data))[:50]:
                    if signature := identified_file(data[match.start():]):
                        result["embedded"].append({"type": signature, "offset": start + match.start(), "location": kind})
                        if len(result["embedded"]) == 30:
                            break
    edits = sorted(set(edits), key=lambda edit: edit.offset)
    if len(edits) > PATCH_LIMIT:
        result["notes"].append("匹配过多，等长补丁已跳过。")
        edits = []
    result["matching_ranges"] = dict(Counter(edit.category for edit in edits))
    result["match_offsets"] = [{"offset": edit.offset, "bytes": len(edit.before), "category": edit.category} for edit in edits[:100]]
    return result, edits


def hidden_findings(result):
    findings = []
    if result["matching_ranges"]:
        detail = " / ".join(f"{name} × {count}" for name, count in result["matching_ranges"].items())
        findings.append(finding("hidden-text", "可定位的平台 ID 或编码器字段", detail, "notice"))
    if result["private_sei"]:
        uuids = "、".join(f"{uuid} × {count}" for uuid, count in result["sei_uuids"].items())
        findings.append(finding("private-sei", "H.264 / H.265 未注册 SEI", uuids or "检测到私有消息。", "notice"))
    xhs_total = result["sei_uuids"].get(XIAOHONGSHU_HEVC.hex(), 0)
    if xhs_total:
        removable = result["matching_ranges"].get("小红书 SEI 标记", 0)
        findings.append(finding("xhs-sei", "小红书 HEVC 标记",
                                f"检测到 {xhs_total} 条，其中 {removable} 条是可清理的普通标记。", "notice"))
    if result["gaps"]:
        findings.append(finding("mdat-gaps", "样本索引未引用的 mdat 区间",
                                f"{result['gaps']} 个，共 {result['gap_bytes']:,} 字节。", "notice"))
    for entry in result["embedded"]:
        findings.append(finding("embedded", f"检出嵌入 {entry['type']}",
                                f"{entry['location']} 内文件偏移 0x{entry['offset']:x}，结构已复核。", "notice"))
    if result["zero_duration_samples"]:
        findings.append(finding("zero-duration", "样本时长为零", f"{result['zero_duration_samples']} 项。", "warning"))
    if result["edit_lists"]:
        findings.append(finding("edit-list", "包含 edit list",
                                f"{result['edit_lists']} 个表，共 {result['edit_entries']} 项。可用于正常的轨道对齐。"))
    if result["unusual_edits"]:
        findings.append(finding("unusual-edits", "edit list 包含少见的时间或速率",
                                f"{result['unusual_edits']} 项，需结合播放验证。", "notice"))
    notes = list(result["notes"])
    if result["regions_sampled"]:
        notes.append("夹带区间使用字节预算抽查。")
    if result["sei_limited"]:
        notes.append("部分视频样本超出 SEI 检查预算。")
    if notes:
        findings.append(finding("scan-limits", "部分检查受格式或扫描预算限制", "\n".join(notes)))
    return findings


def apply_edits(path, edits):
    previous = 0
    with path.open("r+b") as file:
        for edit in edits:
            if edit.offset < previous or len(edit.replacement) != len(edit.before):
                raise InvalidIndex("补丁有重叠或长度变化。")
            file.seek(edit.offset)
            if file.read(len(edit.before)) != edit.before:
                raise InvalidIndex("写入前的字节与扫描结果不一致。")
            file.seek(edit.offset)
            file.write(edit.replacement)
            previous = edit.offset + len(edit.before)
