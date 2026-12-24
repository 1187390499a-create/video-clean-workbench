"""Bounded audio and picture checks. Results are candidates for human review."""

from array import array
from collections import Counter
import csv
from functools import lru_cache
import io
import math
import re
import shutil
import statistics
import sys

from .container import finding


GRAY_W = 160
GRAY_H = 96
WINDOW_SECONDS = 8
FFT_SIZE = 4096


@lru_cache(maxsize=1)
def fft_parameters():
    bits = FFT_SIZE.bit_length() - 1
    permutation = [int(f"{index:0{bits}b}"[::-1], 2) for index in range(FFT_SIZE)]
    window = [0.5 - 0.5 * math.cos(2 * math.pi * i / (FFT_SIZE - 1)) for i in range(FFT_SIZE)]
    roots = [complex(math.cos(2 * math.pi * i / FFT_SIZE), -math.sin(2 * math.pi * i / FFT_SIZE))
             for i in range(FFT_SIZE // 2)]
    return permutation, window, roots


def spectrum(samples):
    permutation, window, roots = fft_parameters()
    values = [complex(samples[index] * window[index], 0) for index in permutation]
    size = 2
    while size <= FFT_SIZE:
        half = size // 2
        stride = FFT_SIZE // size
        for start in range(0, FFT_SIZE, size):
            for i in range(half):
                left, right = start + i, start + i + half
                delta = values[right] * roots[i * stride]
                values[left], values[right] = values[left] + delta, values[left] - delta
        size *= 2
    return [abs(sample) for sample in values[:FFT_SIZE // 2]]


def find_tones(raw, rate):
    samples = array("h")
    samples.frombytes(raw[:len(raw) // 2 * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    windows = [samples[base:base + FFT_SIZE] for base in range(0, len(samples) - FFT_SIZE + 1, rate // 3)]
    if len(windows) < 4:
        return []
    power = []
    upper = min(FFT_SIZE // 2 - 9, round(22_000 * FFT_SIZE / rate))
    lower = max(10, int(100 * FFT_SIZE / rate))
    for window in windows:
        bins = spectrum(window)
        # Compare each spectral peak with its nearby background and reject very quiet bins.
        candidates = {}
        for i in range(lower, upper):
            if bins[i] <= max(45_000, bins[i - 1], bins[i + 1]):
                continue
            nearby = bins[i - 8:i - 2] + bins[i + 3:i + 9]
            if bins[i] >= 10 * max(1, statistics.median(nearby)):
                candidates[i] = bins[i]
        power.append(candidates)
    counts = Counter(i for peaks in power for i in peaks)
    peaks = []
    for i, count in counts.most_common():
        if count < math.ceil(len(windows) * 0.75):
            break
        if any(abs(i - existing[0]) < 3 for existing in peaks):
            continue
        hz = round(i * rate / FFT_SIZE)
        peaks.append((i, {"hz": hz, "windows": count, "total": len(windows), "ultrasonic": hz >= 20_000}))
        if len(peaks) >= 6:
            break
    return [item for _, item in peaks]


def difference(left, right):
    return sum(abs(a - b) for a, b in zip(left, right)) / len(left)


def find_flash(frames, fps, start):
    distances = [difference(left, right) for left, right in zip(frames, frames[1:])]
    return [
        round(start + index / fps, 3)
        for index in range(1, len(frames) - 1)
        if min(distances[index - 1:index + 1]) >= 27 and difference(frames[index - 1], frames[index + 1]) <= 9
    ][:20]


def logo_candidates(frames):
    if len(frames) < 8:
        return []
    subset = frames[::max(1, len(frames) // 12)][:12]
    if statistics.median(difference(left, right) for left, right in zip(subset, subset[1:])) < 5:
        return []
    hits = []
    width, height = GRAY_W, GRAY_H
    for y in range(4, height - 11, 8):
        for x in range(4, width - 11, 12):
            if 0.28 * width < x < 0.64 * width and 0.25 * height < y < 0.62 * height:
                continue
            stable = edges = 0
            for row in range(y, y + 8):
                for col in range(x, x + 12):
                    pos = row * width + col
                    gradient = [frame[pos + 1] - frame[pos - 1] for frame in subset]
                    strongest = max(abs(item) for item in gradient)
                    if strongest >= 28:
                        edges += 1
                    if strongest >= 38 and (min(gradient) >= 24 or max(gradient) <= -24):
                        stable += 1
            if stable >= 8 and stable >= edges * 0.27:
                hits.append((stable, x, y))
    results = []
    for _, x, y in sorted(hits, reverse=True):
        if any(abs(item[0] * width + 4 - x) < 27 and abs(item[1] * height + 4 - y) < 17 for item in results):
            continue
        results.append([(x - 4) / width, (y - 4) / height, min(28, width - x + 4) / width,
                        min(20, height - y + 4) / height])
        if len(results) >= 6:
            break
    return results


def qr_hits(raw, offset, width, height):
    frames = []
    current = None
    for line in raw.decode("utf-8", "replace").splitlines():
        if stamp := re.search(r"^frame:\s*\d+.*?pts_time:([\d.e+-]+)", line):
            current = {"time": round(float(stamp[1]) + offset, 3), "points": {}}
            frames.append(current)
        elif current and (match := re.fullmatch(r"lavfi\.quirc\.(\d+)\.corner\.(\d+)\.([xy])=(\d+)", line)):
            current["points"].setdefault(match[1], {"x": [], "y": []})[match[3]].append(int(match[4]))
    results = []
    for frame in frames:
        for points in frame["points"].values():
            if len(points["x"]) != 4 or len(points["y"]) != 4:
                continue
            left, top = min(points["x"]), min(points["y"])
            w, h = max(points["x"]) - left, max(points["y"]) - top
            if w < 4 or h < 4:
                continue
            region = [left / width, top / height, min(width - left, w) / width, min(height - top, h) / height]
            if not any(max(abs(a - b) for a, b in zip(region, item["region"])) < 0.04 for item in results):
                results.append({"time": frame["time"], "region": region})
    return results[:12]


def text_regions(tsv, width, height):
    lines = {}
    decoded = tsv.decode("utf-8", "replace")
    for row in csv.DictReader(io.StringIO(decoded), delimiter="\t"):
        try:
            if row["level"] != "5" or float(row["conf"]) < 70 or not (row["text"] or "").strip():
                continue
            key = tuple(row[field] for field in ("block_num", "par_num", "line_num"))
            left, top, w, h = (int(row[field]) for field in ("left", "top", "width", "height"))
            if min(left, top) < 0 or min(w, h) < 4 or left + w > width or top + h > height:
                continue
            lines.setdefault(key, []).append((left, top, left + w, top + h))
        except (ValueError, TypeError, KeyError):
            continue
    results = []
    for boxes in list(lines.values())[:12]:
        left = max(0, min(box[0] for box in boxes) - 3)
        top = max(0, min(box[1] for box in boxes) - 3)
        right = min(width, max(box[2] for box in boxes) + 3)
        bottom = min(height, max(box[3] for box in boxes) + 3)
        results.append([left / width, top / height, (right - left) / width, (bottom - top) / height])
    return results


def analyze(path, video, streams, duration, fps, dimensions, command, error_type, threads):
    starts = [0]
    if duration and duration >= 24:
        starts.extend([round((duration - WINDOW_SECONDS) / 2, 1), round(duration - WINDOW_SECONDS, 1)])
    local_input = ["-threads", threads, "-protocol_whitelist", "file", "-f", "mov", "-i", path]
    ffmpeg = ["-hide_banner", "-nostdin", "-v", "error", "-filter_threads", threads]
    output = {"windows": starts, "window_seconds": WINDOW_SECONDS, "flash": [], "qr": [], "logos": [],
              "text": [], "tones": [], "notes": []}
    ocr = None
    if shutil.which("tesseract"):
        try:
            languages = command("tesseract", "--list-langs", timeout=8).decode("utf-8", "replace").splitlines()
            ocr = "+".join(language for language in ("chi_sim", "eng") if language in languages)
        except error_type:
            pass
    if not ocr:
        output["notes"].append("文字 OCR 需安装 Tesseract 及语言包；固定文字仍可作为结构候选出现。")
    fps = min(60, max(1, fps or 25))
    for start in starts:
        args = [*ffmpeg, "-ss", start, *local_input, "-t", WINDOW_SECONDS, "-map", f"0:{video['index']}"]
        try:
            raw = command("ffmpeg", *args, "-vf", f"scale={GRAY_W}:{GRAY_H},format=gray,fps={fps}",
                          "-threads", 1, "-c:v", "rawvideo", "-f", "rawvideo", "pipe:1", timeout=35)
            span = GRAY_W * GRAY_H
            frames = [raw[i:i + span] for i in range(0, len(raw) - span + 1, span)]
            output["flash"].extend(find_flash(frames, fps, start))
            for region in logo_candidates(frames):
                if not any(max(abs(a - b) for a, b in zip(region, item["region"])) < 0.06 for item in output["logos"]):
                    output["logos"].append({"time": start, "region": region})
        except error_type as error:
            output["notes"].append(f"画面抽样未完成：{error}")
        if len(output["qr"]) < 12 and not any(note.startswith("QR") for note in output["notes"]):
            width, height = dimensions
            scale = min(1, 800 / max(width, height))
            width, height = max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)
            try:
                qr = command("ffmpeg", *args, "-vf",
                             f"fps=5,scale={width}:{height},quirc,metadata=print:file=-",
                             "-f", "null", "-", timeout=35)
                for item in qr_hits(qr, start, width, height):
                    if not any(max(abs(a - b) for a, b in zip(item["region"], old["region"])) < 0.04
                               for old in output["qr"]):
                        output["qr"].append(item)
            except error_type:
                output["notes"].append("QR 解码不可用。需要带 quirc 滤镜的 FFmpeg，或当前抽样解码未完成。")
        if ocr:
            width, height = dimensions
            scale = min(1, 1200 / max(width, height))
            width, height = max(2, round(width * scale)), max(2, round(height * scale))
            try:
                png = command("ffmpeg", *args, "-vf", f"scale={width}:{height},format=gray",
                              "-frames:v", 1, "-threads", 1, "-c:v", "png", "-f", "image2pipe", "pipe:1", timeout=20)
                tsv = command("tesseract", "stdin", "stdout", "-l", ocr, "--psm", 11, "tsv", input_bytes=png, timeout=20)
                for region in text_regions(tsv, width, height):
                    if not any(max(abs(a - b) for a, b in zip(region, item["region"])) < 0.05 for item in output["text"]):
                        output["text"].append({"time": start, "region": region})
            except error_type:
                output["notes"].append("文字 OCR 抽样未完成。")
                ocr = None
    audio_tracks = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(audio_tracks) > 3:
        output["notes"].append("频谱检查仅覆盖前 3 条音轨。")
    for stream in audio_tracks[:3]:
        rate = int(stream.get("sample_rate") or 0)
        if rate < 8_000:
            output["notes"].append(f"音轨 {stream['index']} 采样率不足，跳过频谱检查。")
            continue
        rate = min(48_000, rate)
        for start in starts:
            try:
                raw = command("ffmpeg", *ffmpeg, "-ss", start, *local_input, "-t", WINDOW_SECONDS,
                              "-map", f"0:{stream['index']}", "-af", "pan=mono|c0=c0", "-ar", rate,
                              "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1", timeout=25)
                for item in find_tones(raw, rate):
                    if not any(old["track"] == stream["index"] and abs(old["hz"] - item["hz"]) < 15 for old in output["tones"]):
                        output["tones"].append({"track": stream["index"], "time": start, **item})
            except error_type as error:
                output["notes"].append(f"音轨 {stream['index']} 频谱抽样未完成：{error}")
                break
    output["logos"] = output["logos"][:8]
    output["text"] = output["text"][:12]
    return output


def perceptual_findings(result):
    findings = [finding("perceptual", "画面与音频抽样",
                        f"{len(result['windows'])} 段，每段最多 {result['window_seconds']} 秒。")]
    if result["logos"]:
        findings.append(finding("logo", "疑似固定台标、文字或结构边缘",
                                f"{len(result['logos'])} 个候选；可在预览中逐个核对。", "notice"))
    if result["qr"]:
        findings.append(finding("qr", "检测到可解码的 QR 矩形码",
                                f"{len(result['qr'])} 处；报告只保留时间和区域。", "notice"))
    if result["text"]:
        findings.append(finding("ocr", "OCR 检出烧录文字区域",
                                f"{len(result['text'])} 个候选，可在预览中核对。", "notice"))
    if result["flash"]:
        times = "、".join(f"{time:g}s" for time in result["flash"][:12])
        findings.append(finding("flash", "疑似短暂插帧", times, "notice"))
    for item in result["tones"]:
        label = "疑似超声窄带载波" if item["ultrasonic"] else "疑似持续窄带单音"
        findings.append(finding("tone", label, f"轨道 {item['track']} · {item['hz']:,} Hz · "
                                f"{item['windows']}/{item['total']} 个窗；来源需结合素材判断。", "notice"))
    if result["notes"]:
        findings.append(finding("perceptual-limit", "抽样限制", "\n".join(result["notes"])))
    return findings
