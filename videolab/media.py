from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from fractions import Fraction

from .container import finding, inspect_boxes
from .hidden import apply_edits, hidden_findings, inspect_hidden, InvalidIndex
from .perceptual import analyze, perceptual_findings
from .resources import automatic_workers, ResourceGate


EXTENSIONS = {".mp4", ".mov", ".m4v"}
METHODS = {"delogo", "blur", "fill"}
THREADS = min(2, os.cpu_count() or 1)
DEFAULT_JOBS = automatic_workers()
PROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class MediaError(Exception):
    pass


def local_media(path):
    path = Path(path).expanduser().resolve()
    if path.suffix.lower() not in EXTENSIONS or not path.is_file():
        raise MediaError(f"请选择存在的 MP4、MOV 或 M4V 文件：{path}")
    return path


def input_files(paths):
    found = {}
    for value in paths:
        path = Path(value).expanduser().resolve()
        if path.is_dir():
            entries = sorted(path.iterdir(), key=lambda entry: entry.name.casefold())
            for entry in entries:
                if entry.is_file() and entry.suffix.lower() in EXTENSIONS:
                    found[entry.resolve()] = None
        else:
            found[local_media(path)] = None
    return list(found)


def tool_args(name, *args):
    executable = shutil.which(name)
    if not executable:
        raise MediaError(f"找不到 {name}。请安装 FFmpeg 并将其 bin 目录加入 PATH。")
    return [executable, *map(str, args)]


def command(name, *args, timeout=60, input_bytes=None):
    try:
        input_options = {"stdin": subprocess.DEVNULL} if input_bytes is None else {"input": input_bytes}
        result = subprocess.run(tool_args(name, *args), capture_output=True, **input_options,
                                timeout=timeout, creationflags=PROCESS_FLAGS)
    except subprocess.TimeoutExpired as error:
        raise MediaError(f"{name} 超时（{timeout} 秒）。") from error
    if result.returncode:
        raise MediaError(format_error(name, result.stderr))
    return result.stdout


def format_error(name, output):
    return output.decode("utf-8", errors="replace").strip()[-2400:] or f"{name} 执行失败。"


def probe(path, *options):
    raw = command("ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
                  *options, "-of", "json", path)
    try:
        return json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise MediaError("无法读取影片信息。") from error


def is_cover(stream):
    disposition = stream.get("disposition", {})
    return bool(disposition.get("attached_pic") or disposition.get("timed_thumbnails"))


def is_video(stream):
    return stream.get("codec_type") == "video" and not is_cover(stream)


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def rotation(stream):
    for side in stream.get("side_data_list", []):
        if (angle := number(side.get("rotation"))) is not None:
            return angle
    return number(stream.get("tags", {}).get("rotate")) or 0


def dimensions(stream):
    width, height = stream["width"], stream["height"]
    return (height, width) if abs(rotation(stream)) % 180 == 90 else (width, height)


def is_hdr(stream):
    return (stream.get("color_transfer") in {"smpte2084", "arib-std-b67"}
            or any(re.search(r"DOVI|Dolby Vision|Mastering display|Content light", s.get("side_data_type", ""), re.I)
                   for s in stream.get("side_data_list", [])))


def inspect(path, deep=False):
    path = local_media(path)
    container = inspect_boxes(path)
    try:
        content = probe(path, "-show_format", "-show_streams", "-show_chapters")
    except MediaError as error:
        if not (container["incomplete"] or container["protected"]):
            raise
        return {
            "name": path.name, "path": str(path), "size": path.stat().st_size,
            "duration": None, "metadata": {}, "streams": [], "chapters": [],
            "video_index": None, "codec": None, "width": None, "height": None, "hdr": False,
            "protected": container["protected"], "incomplete": True, "boxes": container["boxes"],
            "chapter_tracks": container["chapter_tracks"], "sample": None,
            "findings": [*container["findings"], finding("probe", "无法解析媒体轨道", str(error), "warning")],
        }
    streams = content.get("streams", [])
    video = next((stream for stream in streams if is_video(stream)), None)
    if video is None or not video.get("width") or not video.get("height"):
        raise MediaError("文件内找不到可用的视频轨。")
    metadata = content["format"].get("tags", {})
    findings = list(container["findings"])
    hidden, _ = inspect_hidden(path, container, deep=deep)
    findings.extend(hidden_findings(hidden))
    all_tags = [metadata, *(stream.get("tags", {}) for stream in streams)]
    keys = sorted({
        key for tags in all_tags for key, value in tags.items()
        if re.search(r"(^|[._-])(vid|video_?id|aweme_?id|note_?id)([._-]|$)|location|gps", key, re.I)
        or re.search(r'\b(?:vid|video_?id|aweme_?id|note_?id)["\']?\s*[:=]', str(value), re.I)
    })
    if keys:
        findings.append(finding("tags", "可能包含平台标记或定位数据", "、".join(keys), "notice"))
    encoders = sorted({value.strip() for tags in all_tags for key, value in tags.items()
                       if key.lower() == "encoder" and value.strip()})
    if encoders:
        findings.append(finding("encoder", "编码器标签", "、".join(encoders)))
    ancillary = Counter("封面 / 缩略图" if is_cover(s) else
                        {"tmcd": "Timecode", "hint": "Hint"}.get(s.get("codec_tag_string"), s.get("codec_type", "未知"))
                        for s in streams if not is_video(s) and s.get("codec_type") != "audio")
    if ancillary:
        findings.append(finding("tracks", "附加轨道", " / ".join(f"{name} × {count}" for name, count in ancillary.items())))
    if content.get("chapters"):
        findings.append(finding("chapters", "章节", str(len(content["chapters"]))))
    if is_hdr(video):
        findings.append(finding("hdr", "HDR / Dolby Vision", "可尝试直接重封装。画面重编码已停用。"))
    display = dimensions(video)
    duration = number(content["format"].get("duration"))
    moov = [box for box in container["boxes"] if box["type"] == "moov"]
    for box in moov:
        findings.append(finding("moov-layout", "moov 影片索引", f"{box['size']:,} 字节 · 偏移 0x{box['offset']:x}"))
    if display != (video["width"], video["height"]):
        findings.append(finding("rotation", "旋转信息", f"{rotation(video):g}°"))
    sample = None
    perceptual = None
    if deep and not container["protected"] and not container["incomplete"]:
        try:
            sample = inspect_frames(path, video)
        except MediaError as error:
            findings.append(finding("sample-error", "帧抽检未完成", str(error), "warning"))
        if sample:
            if sample["private_sei_frames"]:
                findings.append(finding("sei", "抽样检出未注册 SEI 用户数据",
                                        f"{sample['private_sei_frames']} / {sample['frames']} 帧；可能是编码器信息。", "notice"))
            try:
                track_id = int(video.get("id", "0"), 0)
            except (ValueError, TypeError):
                track_id = 0
            declared = {size for item in hidden["declared_sizes"] if item["id"] == track_id for size in item["sizes"]}
            if not declared:
                declared = {(video["width"], video["height"])}
            frame_sizes = [item for item in sample["dimensions"] if item not in declared]
            if frame_sizes:
                findings.append(finding("frame-size", "抽样帧尺寸与容器声明不同",
                                        "、".join(f"{width} × {height}" for width, height in frame_sizes), "warning"))
            findings.append(finding("samples", "视频帧抽检", f"文件开头 8 秒内检查了 {sample['frames']} 帧。"))
        try:
            fps = float(Fraction(video.get("avg_frame_rate") or "0"))
        except (ZeroDivisionError, ValueError):
            fps = 0
        perceptual = analyze(path, video, streams, duration, fps, display, command, MediaError, THREADS)
        findings.extend(perceptual_findings(perceptual))
    return {
        "name": path.name, "path": str(path), "size": path.stat().st_size, "modified": path.stat().st_mtime_ns,
        "duration": duration, "metadata": metadata, "streams": streams, "chapters": content.get("chapters", []),
        "video_index": video["index"], "codec": video.get("codec_name", "unknown"),
        "width": display[0], "height": display[1], "hdr": is_hdr(video),
        "protected": container["protected"], "incomplete": container["incomplete"],
        "boxes": container["boxes"], "chapter_tracks": container["chapter_tracks"],
        "sample": sample, "hidden": hidden, "perceptual": perceptual, "findings": findings,
    }


def inspect_frames(path, video):
    frames = probe(path, "-read_intervals", "%+8", "-select_streams", video["index"],
                   "-show_frames", "-show_entries", "frame=width,height:frame_side_data=side_data_type").get("frames", [])
    return {
        "frames": len(frames),
        "private_sei_frames": sum(any("unregistered" in data.get("side_data_type", "").lower()
                                      for data in frame.get("side_data_list", [])) for frame in frames),
        "dimensions": sorted({(frame.get("width", 0), frame.get("height", 0)) for frame in frames}),
    }


def require_editable(report, reencode=False):
    if report["protected"]:
        raise MediaError("检测到凭证或加密标记，此文件仅支持只读扫描。")
    if report["incomplete"]:
        raise MediaError("容器结构检查未通过，导出已停用。")
    if reencode:
        video = next(stream for stream in report["streams"] if stream["index"] == report["video_index"])
        if report["hdr"]:
            raise MediaError("HDR / Dolby Vision 文件仅支持直接重封装。")
        if abs(rotation(video)) % 90:
            raise MediaError("当前画面处理支持 90° 的整数倍旋转。")
        if video.get("pix_fmt") not in {"yuv420p", "yuvj420p", "yuv420p10le", "yuv422p", "yuv422p10le",
                                        "yuv444p", "yuv444p10le", "yuvj422p", "yuvj444p", "nv12", "rgb24", "bgr24"}:
            raise MediaError("该像素格式仅支持直接重封装。")


def pixel_regions(values, width, height):
    if not isinstance(values, list) or len(values) > 16:
        raise MediaError("最多可设置 16 个区域。")
    regions = []
    for coords in values:
        if not isinstance(coords, (list, tuple)) or len(coords) != 4:
            raise MediaError("区域应包含 x、y、宽、高四个数值。")
        x, y, w, h = map(number, coords)
        if None in (x, y, w, h) or min(x, y) < 0 or min(w, h) <= 0 or x + w > 1.00001 or y + h > 1.00001:
            raise MediaError("区域必须位于影片画面之内。")
        left, top = math.floor(x * width), math.floor(y * height)
        right, bottom = min(width, round((x + w) * width)), min(height, round((y + h) * height))
        if right - left < 4 or bottom - top < 4:
            raise MediaError("区域宽高至少需要 4 像素。")
        regions.append((left, top, right - left, bottom - top))
    return regions


def video_filters(method, regions, width, height):
    if method not in METHODS:
        raise MediaError("请选择有效的画面处理方式。")
    if method == "delogo":
        filters = ",".join(f"delogo=x={x + 4}:y={y + 4}:w={w}:h={h}" for x, y, w, h in regions)
        return f"pad={width + 8}:{height + 8}:4:4,{filters},crop={width}:{height}:4:4:exact=1"
    if method == "fill":
        return ",".join(f"drawbox=x={x}:y={y}:w={w}:h={h}:color=black:t=fill" for x, y, w, h in regions)
    graph = []
    for i, (x, y, w, h) in enumerate(regions):
        radius = max(1, min(18, w // 5, h // 5))
        previous = f"[over{i - 1}]" if i else ""
        output = f"[over{i}]" if i + 1 < len(regions) else ""
        graph.extend([f"{previous}split[base{i}][patch{i}]",
                      f"[patch{i}]crop={w}:{h}:{x}:{y}:exact=1,gblur=sigma={radius}[blur{i}]",
                      f"[base{i}][blur{i}]overlay=x={x}:y={y}:format=auto{output}"])
    return ";".join(graph)


def preview(path, report, seconds=0, method=None, regions=None):
    if report["video_index"] is None:
        raise MediaError("此文件没有可预览的视频轨。")
    seconds = number(seconds)
    if seconds is None or seconds < 0:
        raise MediaError("预览时间无效。")
    filters = "scale=960:960:force_original_aspect_ratio=decrease:force_divisible_by=2:reset_sar=1"
    if regions:
        require_editable(report, reencode=True)
        width, height = report["width"], report["height"]
        filters = f"{video_filters(method, pixel_regions(regions, width, height), width, height)},{filters}"
    if report["duration"]:
        seconds = min(seconds, max(0, report["duration"] - 0.1))
    image = command("ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-filter_threads", THREADS,
                    "-ss", f"{seconds:.4f}", "-threads", THREADS, "-protocol_whitelist", "file",
                    "-f", "mov", "-i", path, "-map", f"0:{report['video_index']}",
                    "-frames:v", 1, "-vf", filters, "-threads", 1, "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", 3,
                    "pipe:1", timeout=25)
    if not image:
        raise MediaError("这个时间点没有可预览的帧。")
    return image


def progress_command(args, duration, progress):
    with tempfile.TemporaryFile() as logs:
        call = tool_args("ffmpeg", "-hide_banner", "-v", "error", "-xerror", "-nostdin",
                         "-progress", "pipe:1", "-nostats", *args)
        with subprocess.Popen(call, stdout=subprocess.PIPE, stderr=logs, stdin=subprocess.DEVNULL,
                              creationflags=PROCESS_FLAGS) as process:
            try:
                for line in process.stdout:
                    if duration and line.startswith(b"out_time_us="):
                        timestamp = number(line.split(b"=", 1)[1])
                        if timestamp is not None:
                            progress(min(0.99, max(0, timestamp / 1_000_000 / duration)))
                status = process.wait()
            finally:
                if process.poll() is None:
                    process.kill()
        if status:
            logs.seek(0, os.SEEK_END)
            logs.seek(max(0, logs.tell() - 8192))
            raise MediaError(format_error("ffmpeg", logs.read()))


def chapter_stream(stream, chapter_tracks):
    try:
        return int(stream.get("id", ""), 0) in chapter_tracks and stream.get("codec_type") == "data"
    except (ValueError, TypeError):
        return False


def verify(expected, output, report, reencode, progress):
    result = probe(output, "-show_format", "-show_streams", "-show_chapters")
    container = inspect_boxes(output)
    if container["incomplete"]:
        raise MediaError("输出验证失败：容器结构异常。")
    actual = [stream for stream in result.get("streams", []) if not chapter_stream(stream, container["chapter_tracks"])]
    if len(expected) != len(actual):
        raise MediaError("输出验证失败：轨道数量发生变化。")
    for before, after in zip(expected, actual):
        edited = reencode and before["index"] == report["video_index"]
        fields = ["codec_type", "sample_rate", "channels"]
        if not edited:
            fields.extend(["codec_name", "width", "height", "pix_fmt", "color_transfer", "color_primaries", "color_space"])
        if any(before.get(key) != after.get(key) for key in fields):
            raise MediaError(f"输出验证失败：轨道 {before['index']} 属性发生变化。")
        if edited:
            width, height = report["width"], report["height"]
            if dimensions(after) != (width + width % 2, height + height % 2):
                raise MediaError("输出验证失败：画面尺寸与预期不符。")
        if not edited and (is_cover(before) != is_cover(after) or rotation(before) != rotation(after)):
            raise MediaError("输出验证失败：封面类型或旋转信息发生变化。")
        before_duration, after_duration = number(before.get("duration")), number(after.get("duration"))
        if before_duration is not None and after_duration is not None and abs(before_duration - after_duration) > 0.25:
            raise MediaError(f"输出验证失败：轨道 {before['index']} 时长变化超过 250 毫秒。")
    maps = [item for s in actual if is_video(s) or s.get("codec_type") == "audio"
            for item in ("-map", f"0:{s['index']}")]
    progress_command(["-threads", THREADS, "-protocol_whitelist", "file", "-f", "mov", "-i", output,
                      *maps, "-threads", THREADS, "-f", "null", "-"], report["duration"], progress)
    return result


def scrub(path):
    container = inspect_boxes(path)
    if container["protected"] or container["incomplete"]:
        raise MediaError("输出结构或凭证检查未通过。")
    before, edits = inspect_hidden(path, container, deep=True)
    try:
        apply_edits(path, edits)
    except InvalidIndex as error:
        raise MediaError(str(error)) from error
    return {"patched": dict(Counter(edit.category for edit in edits)),
            "private_sei_seen": before["private_sei"], "scan_limits": before["notes"],
            "matches": len(edits), "sei_limited": before["sei_limited"]}


def decoded_hash(path, streams):
    maps = [item for stream in streams if is_video(stream) or stream.get("codec_type") == "audio"
            for item in ("-map", f"0:{stream['index']}")]
    return command("ffmpeg", "-hide_banner", "-v", "error", "-xerror", "-nostdin",
                   "-threads", THREADS, "-protocol_whitelist", "file", "-f", "mov", "-i", path,
                   *maps, "-threads", THREADS, "-f", "streamhash", "-hash", "sha256", "pipe:1", timeout=1800)


def publish(temp, destination, name, suffix):
    for serial in range(1, 10_000):
        index = f" ({serial})" if serial > 1 else ""
        target = destination / f"{name}{index}{suffix}"
        try:
            if os.name == "nt":
                temp.rename(target)  # On Windows, rename fails if the target exists.
            else:
                os.link(temp, target)
            return target
        except FileExistsError:
            continue
    raise MediaError("同名输出文件过多，请选择新的输出目录。")


def export(path, report, destination, *, mode="clean", method="delogo", regions=None,
           drop_aux=True, crf=18, progress=lambda _state, _value: None):
    if mode not in {"patch", "clean", "repair", "slim"}:
        raise MediaError("无效的导出模式。")
    if type(crf) is not int or not 0 <= crf <= 51:
        raise MediaError("CRF 应为 0 至 51 的整数。")
    reencode = mode in {"repair", "slim"}
    require_editable(report, reencode)
    width, height = report["width"], report["height"]
    if mode == "repair" and not regions:
        raise MediaError("请先在预览上框选需要处理的区域。")
    source_streams = [stream for stream in report["streams"] if not chapter_stream(stream, report["chapter_tracks"])]
    expected = [s for s in source_streams if not drop_aux or is_video(s) or s.get("codec_type") == "audio"]
    maps = [arg for s in expected for arg in ("-map", f"0:{s['index']}")]
    destination = Path(destination).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    if mode == "patch":
        return export_patch(path, report, destination, progress)
    suffix = ".mov" if path.suffix.lower() == ".mov" else ".mp4"
    args = ["-filter_threads", THREADS, "-threads", THREADS, "-protocol_whitelist", "file", "-f", "mov",
            "-i", path, *maps, "-c", "copy", "-map_metadata", "-1", "-map_metadata:s", "-1",
            "-map_chapters", "-1" if drop_aux else "0", "-movflags", "+faststart", "-write_tmcd", "0"]
    for i, stream in enumerate(expected):
        language = stream.get("tags", {}).get("language")
        if language and re.fullmatch(r"[a-z]{3}", language):
            args += [f"-metadata:s:{i}", f"language={language}"]
        disposition = "+".join(key for key, enabled in stream.get("disposition", {}).items() if enabled)
        args += [f"-disposition:{i}", disposition or "0"]
    if not drop_aux:
        for i, chapter in enumerate(report["chapters"]):
            title = chapter.get("tags", {}).get("title")
            if title is not None:
                args += [f"-metadata:c:{i}", f"title={title}"]
    if reencode:
        vid_number, video = next((i, s) for i, s in enumerate(s for s in expected if s["codec_type"] == "video")
                                 if s["index"] == report["video_index"])
        filters = []
        if mode == "repair":
            filters.append(video_filters(method, pixel_regions(regions, width, height), width, height))
        if width % 2 or height % 2:
            filters.append(f"pad={width + width % 2}:{height + height % 2}:0:0")
        if filters:
            args += [f"-filter:v:{vid_number}", ",".join(filters)]
        pix_fmt = video["pix_fmt"] if video["pix_fmt"].startswith("yuv") else "yuv420p"
        args += [f"-c:v:{vid_number}", "libx264", f"-crf:v:{vid_number}", str(crf), f"-preset:v:{vid_number}", "medium",
                 f"-pix_fmt:v:{vid_number}", pix_fmt, f"-threads:v:{vid_number}", str(THREADS),
                 f"-fps_mode:v:{vid_number}", "passthrough"]
    label = {"clean": "cleaned", "repair": "repaired", "slim": "slim"}[mode]
    with tempfile.TemporaryDirectory(prefix=".videolab-", dir=destination) as work:
        temp = Path(work) / f"export{suffix}"
        progress("export", 0)
        progress_command([*args, temp], report["duration"], lambda value: progress("export", value))
        progress("patch", 0)
        cleanup = scrub(temp)
        progress("verify", 0)
        details = verify(expected, temp, report, reencode, lambda value: progress("verify", value))
        chapters = details.get("chapters", [])
        expected_chapters = [] if drop_aux else report["chapters"]
        if len(chapters) != len(expected_chapters):
            raise MediaError("输出验证失败：章节数量发生变化。")
        for before, after in zip(expected_chapters, chapters):
            if before.get("tags", {}).get("title") != after.get("tags", {}).get("title"):
                raise MediaError("输出验证失败：章节标题发生变化。")
            for field in ("start_time", "end_time"):
                if abs(float(before[field]) - float(after[field])) > 0.05:
                    raise MediaError("输出验证失败：章节时间发生变化。")
        if mode == "slim" and temp.stat().st_size >= report["size"]:
            raise MediaError("此画质设置下成品未变小。可提高 CRF 再试。")
        target = publish(temp, destination, f"{path.stem}.{label}", suffix)
    return {"path": str(target), "size": target.stat().st_size, "mode": mode,
            "verified": True, "dropped_streams": len(source_streams) - len(expected), "cleanup": cleanup}


def export_patch(path, report, destination, progress):
    with tempfile.TemporaryDirectory(prefix=".videolab-", dir=destination) as work:
        temp = Path(work) / path.name
        progress("patch", 0)
        shutil.copyfile(path, temp)
        cleanup = scrub(temp)
        if not cleanup["matches"]:
            raise MediaError("没有找到适合做等长补丁的明文平台 ID 或编码器字段。")
        if temp.stat().st_size != report["size"]:
            raise MediaError("等长补丁校验失败：输出长度变化。")
        progress("verify", 0)
        new = probe(temp, "-show_streams", "-show_chapters")
        old_streams = report["streams"]
        new_streams = new.get("streams", [])
        fields = ("id", "codec_type", "codec_name", "width", "height", "sample_rate", "channels", "duration")
        before = [tuple(stream.get(field) for field in fields) for stream in old_streams]
        after = [tuple(stream.get(field) for field in fields) for stream in new_streams]
        if before != after or len(report["chapters"]) != len(new.get("chapters", [])):
            raise MediaError("等长补丁校验失败：轨道或章节发生变化。")
        if decoded_hash(path, old_streams) != decoded_hash(temp, new_streams):
            raise MediaError("等长补丁校验失败：解码后的音视频内容发生变化。")
        target = publish(temp, destination, f"{path.stem}.patched", path.suffix.lower())
    return {"path": str(target), "size": target.stat().st_size, "mode": "patch",
            "verified": True, "dropped_streams": 0, "cleanup": cleanup}


def map_batch(paths, workers, action):
    if not paths:
        return []
    gate = ResourceGate()

    def run(path):
        with gate.slot():
            return action(path)

    with ThreadPoolExecutor(max_workers=min(workers, len(paths))) as pool:
        return list(pool.map(run, paths))
