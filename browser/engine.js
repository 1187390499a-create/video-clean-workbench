const cleanArgs = ["-hide_banner", "-v", "error", "-nostdin", "-xerror"];
const mov = path => ["-protocol_whitelist", "file", "-f", "mov", "-i", path];
const output = "/out.mp4";
const probeFile = "/probe.json";

export const cover = stream => Boolean(stream.disposition?.attached_pic || stream.disposition?.timed_thumbnails);
export const videoStream = stream => stream.codec_type === "video" && !cover(stream);
export const rotation = stream => stream.side_data_list?.find(entry => Number.isFinite(entry.rotation))?.rotation || 0;
export const displaySize = stream => Math.abs(rotation(stream)) % 180 === 90
  ? [stream.height, stream.width] : [stream.width, stream.height];
const hdrStream = stream => ["smpte2084", "arib-std-b67"].includes(stream.color_transfer) ||
  stream.side_data_list?.some(item => /DOVI|Dolby Vision|Mastering display|Content light/i.test(item.side_data_type));
const trackMaps = tracks => tracks.flatMap(track => ["-map", "0:" + track.index]);

export class BrowserEngine {
  constructor(ffmpeg, python) {
    this.ffmpeg = ffmpeg;
    this.python = python;
    this.logs = [];
    ffmpeg.on("log", ({message}) => {
      this.logs.push(message);
      if (this.logs.length > 45) this.logs.shift();
    });
  }

  async invoke(args, probe = false, timeout = -1) {
    this.logs = [];
    const code = probe ? await this.ffmpeg.ffprobe(args, timeout) : await this.ffmpeg.exec(args, timeout);
    // This ffprobe build leaves the return flag unset after writing valid output.
    if (code !== 0 && !(probe && code === -1)) {
      throw new Error(this.logs.slice(-5).join("\n") || "视频处理失败。");
    }
  }

  async discard(path) {
    await this.ffmpeg.deleteFile(path).catch(() => {});
  }

  async input(file, operation) {
    const path = "/input/clip.mov";
    const mounted = await this.ffmpeg.mount("WORKERFS", {blobs: [{name: "clip.mov", data: file}]}, "/input");
    if (!mounted) await this.ffmpeg.writeFile("/clip.mov", new Uint8Array(await file.arrayBuffer()));
    try {
      return await operation(mounted ? path : "/clip.mov");
    } finally {
      if (mounted) await this.ffmpeg.unmount("/input");
      else await this.discard("/clip.mov");
    }
  }

  async probe(path, extra = ["-show_format", "-show_streams", "-show_chapters"]) {
    try {
      await this.invoke(["-v", "error", "-protocol_whitelist", "file", "-f", "mov",
        ...extra, "-of", "json", "-o", probeFile, path], true);
      const raw = await this.ffmpeg.readFile(probeFile, "utf8");
      return JSON.parse(raw);
    } finally {
      await this.discard(probeFile);
    }
  }

  async scan(file, deep, onStage) {
    onStage?.("scan", 0);
    const container = await this.python("scan", {file, deep});
    let details;
    try {
      details = await this.input(file, path => this.probe(path));
    } catch (error) {
      if (!container.protected.length && !container.incomplete) throw error;
      return {...container, name: file.name, size: file.size, width: null, height: null};
    }
    const streams = details.streams || [];
    const track = streams.find(videoStream);
    if (!track?.width || !track.height) throw new Error("未找到可用的视频轨。");
    const [width, height] = displaySize(track);
    const tags = details.format?.tags || {};
    const chapters = details.chapters || [];
    const report = {
      ...container, name: file.name, size: file.size, metadata: tags, streams, chapters,
      duration: Number(details.format?.duration) || 0, video_index: track.index,
      width, height, hdr: Boolean(hdrStream(track)), codec: track.codec_name || "unknown"
    };
    const platform = [tags, ...streams.map(stream => stream.tags || {})].flatMap(values =>
      Object.entries(values).filter(([key, value]) => /vid|aweme.?id|note.?id|location|gps/i.test(key) ||
        /(?:vid|video_id|aweme_id|note_id)["']?\s*[:=]/i.test(value)).map(([key]) => key));
    if (platform.length) report.findings.push(finding("tags", "可能包含平台标记或定位数据", [...new Set(platform)].join("、"), "notice"));
    const moov = report.boxes.find(item => item.type === "moov");
    if (moov) report.findings.push(finding("moov", "moov 影片索引", moov.size.toLocaleString() + " 字节"));
    const extra = streams.filter(item => !videoStream(item) && item.codec_type !== "audio");
    if (extra.length) report.findings.push(finding("tracks", "附加轨道", extra.map(item =>
      cover(item) ? "封面 / 缩略图" : (item.codec_tag_string || item.codec_type)).join("、")));
    if (chapters.length) report.findings.push(finding("chapters", "章节", String(chapters.length)));
    if (report.hdr) report.findings.push(finding("hdr", "HDR / Dolby Vision", "可使用重封装或等长补丁。"));
    if (deep && !report.protected.length && !report.incomplete) {
      await this.input(file, path => this.deepScan(path, report));
    }
    return report;
  }

  async decodeSample(path, args, temp) {
    try {
      await this.invoke([...cleanArgs, ...mov(path), "-t", "8", ...args, temp]);
      return await this.ffmpeg.readFile(temp);
    } finally {
      await this.discard(temp);
    }
  }

  async deepScan(path, report) {
    const result = {logos: [], qr: [], text: [], flash: [], tones: []};
    const notes = [];
    try {
      const frames = await this.probe(path, ["-read_intervals", "%+8", "-select_streams", String(report.video_index),
        "-show_frames", "-show_entries", "frame=width,height"]);
      const track = report.streams.find(stream => stream.index === report.video_index);
      const declared = report.hidden.declared_sizes.find(entry => entry.id === Number(track.id))?.sizes ||
        [[track.width, track.height]];
      const mismatch = frames.frames?.find(frame =>
        !declared.some(([w, h]) => frame.width === w && frame.height === h));
      if (mismatch) report.findings.push(finding("frame-size", "画面与容器声明的尺寸不同",
        mismatch.width + " × " + mismatch.height, "warning"));
      const rate = track.avg_frame_rate?.split("/").map(Number);
      const fps = Math.min(30, Math.max(1, rate?.[0] / rate?.[1] || 25));
      const raw = await this.decodeSample(path, ["-map", "0:" + track.index, "-vf",
        "scale=160:96,format=gray,fps=" + fps, "-c:v", "rawvideo", "-f", "rawvideo"], "/regions.raw");
      Object.assign(result, await this.python("video", {raw, fps}, [raw.buffer]));
      const factor = Math.min(1, 480 / Math.max(report.width, report.height));
      const dimensions = [report.width, report.height].map(value => Math.max(2, Math.round(value * factor)));
      const qr = await this.decodeSample(path, ["-map", "0:" + track.index, "-vf",
        "fps=1,scale=" + dimensions.join(":") + ",format=gray", "-c:v", "rawvideo", "-f", "rawvideo"], "/qr.raw");
      result.qr = await this.python("qr", {raw: qr, dimensions, fps: 1}, [qr.buffer]);
    } catch (error) {
      notes.push("画面抽检未完成：" + error.message);
    }
    for (const stream of report.streams.filter(item => item.codec_type === "audio").slice(0, 3)) {
      const rate = Math.min(48000, Number(stream.sample_rate));
      if (!rate || rate < 8000) continue;
      try {
        const raw = await this.decodeSample(path, ["-map", "0:" + stream.index, "-af", "pan=mono|c0=c0",
          "-ar", String(rate), "-c:a", "pcm_s16le", "-f", "s16le"], "/spectrum.raw");
        const tones = await this.python("audio", {raw, rate}, [raw.buffer]);
        result.tones.push(...tones.map(tone => ({...tone, track: stream.index})));
      } catch (error) {
        notes.push("音轨抽检未完成：" + error.message);
      }
    }
    report.perceptual = result;
    report.findings.push(finding("sample", "浏览器画面与频谱抽检", "检查开头最多 8 秒、最多 3 条音轨。"));
    if (result.logos.length) report.findings.push(finding("logo", "疑似固定图案或文字边缘", result.logos.length + " 个候选", "notice"));
    if (result.qr.length) report.findings.push(finding("qr", "检测到 QR 矩形码", result.qr.length + " 个候选", "notice"));
    if (result.flash.length) report.findings.push(finding("flash", "疑似短暂插帧", result.flash.join("、") + " 秒", "notice"));
    for (const tone of result.tones) {
      report.findings.push(finding("tone", tone.ultrasonic ? "疑似超声窄带载波" : "疑似持续窄带单音",
        "轨道 " + tone.track + " · " + tone.hz + " Hz", "notice"));
    }
    if (notes.length) report.findings.push(finding("limits", "部分检查未完成", notes.join("\n")));
  }

  async frame(file, report, data) {
    if (!Number.isInteger(report?.video_index)) throw new Error("该文件没有可预览的画面。");
    const useEffect = data.regions?.length > 0;
    if (useEffect) editable(report, true);
    const filters = useEffect ? [filterRegions(data.method, data.regions, report.width, report.height)] : [];
    filters.push("scale=800:800:force_original_aspect_ratio=decrease:force_divisible_by=2");
    const time = Math.min(Math.max(0, Number(data.time) || 0), Math.max(0, report.duration - 0.1));
    try {
      return await this.input(file, async path => {
        await this.invoke([...cleanArgs, "-ss", String(time), ...mov(path), "-map", "0:" + report.video_index,
          "-frames:v", "1", "-vf", filters.join(","), "-q:v", "3", "/frame.jpg"]);
        return new Blob([await this.ffmpeg.readFile("/frame.jpg")], {type: "image/jpeg"});
      });
    } finally {
      await this.discard("/frame.jpg");
    }
  }

  async hash(path, streams) {
    const audioVideo = streams.filter(item => videoStream(item) || item.codec_type === "audio");
    try {
      await this.invoke([...cleanArgs, ...mov(path), ...trackMaps(audioVideo), "-f", "streamhash", "-hash", "sha256", "/hash.txt"]);
      return await this.ffmpeg.readFile("/hash.txt", "utf8");
    } finally {
      await this.discard("/hash.txt");
    }
  }

  async verify(path, expected, report, edited, keepChapters, equalHash) {
    const after = await this.probe(path);
    const outputStreams = (after.streams || []).filter(stream => !chapterStream(stream,
      (after.chapters || []).length && keepChapters ? "auto" : []));
    if (outputStreams.length !== expected.length) throw new Error("输出验证失败：轨道数量变化。");
    for (const [index, before] of expected.entries()) {
      const stream = outputStreams[index];
      const editedTrack = edited && before.index === report.video_index;
      const fields = editedTrack ? ["codec_type"] :
        ["codec_type", "codec_name", "width", "height", "sample_rate", "channels", "pix_fmt", "color_transfer"];
      if (fields.some(key => before[key] !== stream[key])) throw new Error("输出验证失败：轨道属性变化。");
      if (editedTrack) {
        const size = displaySize(stream);
        if (size[0] !== report.width + report.width % 2 || size[1] !== report.height + report.height % 2) {
          throw new Error("输出验证失败：画面尺寸变化。");
        }
      }
      if (!editedTrack && rotation(before) !== rotation(stream)) throw new Error("输出验证失败：旋转信息变化。");
      if (before.duration && stream.duration && Math.abs(Number(before.duration) - Number(stream.duration)) > 0.25) {
        throw new Error("输出验证失败：轨道时长变化。");
      }
    }
    if ((after.chapters || []).length !== (keepChapters ? report.chapters.length : 0)) {
      throw new Error("输出验证失败：章节数量变化。");
    }
    if (equalHash !== undefined) {
      if (await this.hash(path, outputStreams) !== equalHash) throw new Error("等长补丁未通过音视频内容校验。");
    } else {
      await this.invoke([...cleanArgs, ...mov(path), ...trackMaps(outputStreams.filter(item =>
        videoStream(item) || item.codec_type === "audio")), "-f", "null", "-"]);
    }
  }

  async export(file, report, options, progress) {
    const {mode, crf} = options;
    const edited = ["repair", "slim"].includes(mode);
    editable(report, edited);
    if (edited && (!Number.isInteger(crf) || crf < 0 || crf > 51)) throw new Error("CRF 应为 0 至 51 的整数。");
    const allStreams = report.streams.filter(stream => !chapterStream(stream, report.chapter_tracks));
    const keepExtra = mode === "patch" || !options.drop_aux;
    const tracks = keepExtra ? allStreams : allStreams.filter(item => videoStream(item) || item.codec_type === "audio");
    const suffix = file.name.toLowerCase().endsWith(".mov") ? ".mov" : ".mp4";
    try {
      let cleanup;
      let sourceHash;
      if (mode === "patch") {
        progress("patch", 0);
        cleanup = await this.python("scrub", {file});
        if (!cleanup.matches) throw new Error("没有找到适合做等长补丁的明文平台 ID 或编码器字段。");
        if (cleanup.bytes.byteLength !== file.size) throw new Error("等长补丁的文件长度校验失败。");
        sourceHash = await this.input(file, path => this.hash(path, tracks));
        await this.ffmpeg.writeFile(output, cleanup.bytes);
        delete cleanup.bytes;
      } else {
        progress("export", 0);
        const sourceTrack = report.streams.find(stream => stream.index === report.video_index);
        const args = [...trackMaps(tracks), "-c", "copy", "-map_metadata", "-1", "-map_metadata:s", "-1",
          "-map_chapters", keepExtra ? "0" : "-1", "-write_tmcd", "0", "-movflags", "+faststart"];
        tracks.forEach((stream, i) => {
          const language = stream.tags?.language;
          if (language && /^[a-z]{3}$/.test(language)) args.push("-metadata:s:" + i, "language=" + language);
        });
        if (keepExtra) report.chapters.forEach((chapter, i) => {
          if (chapter.tags?.title) args.push("-metadata:c:" + i, "title=" + chapter.tags.title);
        });
        if (edited) {
          const index = tracks.filter(stream => stream.codec_type === "video").indexOf(sourceTrack);
          const filters = mode === "repair" ? [filterRegions(options.method, options.regions, report.width, report.height)] : [];
          if (report.width % 2 || report.height % 2) filters.push("pad=ceil(iw/2)*2:ceil(ih/2)*2");
          if (filters.length) args.push("-filter:v:" + index, filters.join(","));
          args.push("-c:v:" + index, "libx264", "-preset:v:" + index, "veryfast", "-crf:v:" + index, String(crf),
            "-pix_fmt:v:" + index, sourceTrack.pix_fmt?.startsWith("yuv") ? sourceTrack.pix_fmt : "yuv420p",
            "-fps_mode:v:" + index, "passthrough");
        }
        const pulse = ({progress: value}) => progress("export", Math.max(0, Math.min(0.99, value || 0)));
        this.ffmpeg.on("progress", pulse);
        try {
          await this.input(file, path => this.invoke([...cleanArgs, ...mov(path), ...args,
            "-f", suffix === ".mov" ? "mov" : "mp4", output]));
        } finally {
          this.ffmpeg.off("progress", pulse);
        }
        progress("patch", 0);
        const raw = await this.ffmpeg.readFile(output);
        cleanup = await this.python("scrub", {file: new Blob([raw])});
        if (cleanup.bytes) {
          await this.ffmpeg.writeFile(output, cleanup.bytes);
          delete cleanup.bytes;
        }
      }
      progress("verify", 0);
      await this.verify(output, tracks, report, edited, keepExtra, sourceHash);
      const bytes = await this.ffmpeg.readFile(output);
      if (mode === "slim" && bytes.byteLength >= file.size) throw new Error("成品未变小，可提高 CRF 后重试。");
      const labels = {patch: "patched", clean: "cleaned", repair: "repaired", slim: "slim"};
      const path = file.name.replace(/\.[^.]+$/, "") + "." + labels[mode] + suffix;
      return {path, size: bytes.byteLength, mode, verified: true, cleanup,
        dropped_streams: allStreams.length - tracks.length, blob: new Blob([bytes], {type: "application/octet-stream"})};
    } finally {
      await this.discard(output);
    }
  }
}

function chapterStream(stream, ids) {
  return stream.codec_type === "data" &&
    (ids === "auto" ? stream.codec_tag_string === "text" : ids.includes(Number(stream.id)));
}

function finding(code, label, detail, level = "info") {
  return {code, label, detail, level};
}

function editable(report, reencode) {
  if (!report?.width || report.incomplete || report.protected.length) {
    throw new Error("检测到保护标记或容器结构异常，该文件仅供扫描。");
  }
  if (reencode && report.hdr) throw new Error("HDR / Dolby Vision 仅支持流复制或等长补丁。");
}

export function filterRegions(method, regions, width, height) {
  if (!["delogo", "blur", "fill"].includes(method) || !Array.isArray(regions) || !regions.length || regions.length > 16) {
    throw new Error("请先框选需要处理的区域。");
  }
  const coords = regions.map(([x, y, w, h]) => {
    if (![x, y, w, h].every(Number.isFinite) || Math.min(x, y) < 0 || x + w > 1.00001 || y + h > 1.00001) {
      throw new Error("区域必须位于画面内。");
    }
    const left = Math.floor(x * width);
    const top = Math.floor(y * height);
    const rw = Math.min(width, Math.round((x + w) * width)) - left;
    const rh = Math.min(height, Math.round((y + h) * height)) - top;
    if (rw < 4 || rh < 4) throw new Error("区域宽高至少需要 4 像素。");
    return [left, top, rw, rh];
  });
  if (method === "fill") {
    return coords.map(([x, y, w, h]) => `drawbox=x=${x}:y=${y}:w=${w}:h=${h}:color=black:t=fill`).join(",");
  }
  if (method === "delogo") {
    const chain = coords.map(([x, y, w, h]) => `delogo=x=${x + 4}:y=${y + 4}:w=${w}:h=${h}`).join(",");
    return `pad=${width + 8}:${height + 8}:4:4,${chain},crop=${width}:${height}:4:4:exact=1`;
  }
  return coords.map(([x, y, w, h], index) => {
    const previous = index ? `[over${index - 1}]` : "";
    const next = index === coords.length - 1 ? "" : `[over${index}]`;
    const radius = Math.max(1, Math.min(18, Math.floor(w / 5), Math.floor(h / 5)));
    return `${previous}split[b${index}][p${index}];[p${index}]crop=${w}:${h}:${x}:${y}:exact=1,gblur=sigma=${radius}[f${index}];` +
      `[b${index}][f${index}]overlay=x=${x}:y=${y}:format=auto${next}`;
  }).join(";");
}
