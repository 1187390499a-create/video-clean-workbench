/* global loadPyodide */
"use strict";

const pyodideRoot = "https://cdn.jsdelivr.net/pyodide/v0.27.7/full/";
let loading;

async function initialize() {
  importScripts(pyodideRoot + "pyodide.js", "../vendor/jsQR.js");
  const pyodide = await loadPyodide({indexURL: pyodideRoot});
  pyodide.FS.mkdir("/videolab");
  pyodide.FS.mkdir("/input");
  for (const name of ["container.py", "hidden.py", "perceptual.py"]) {
    const sourceUrl = new URL("../python/" + name, self.location.href);
    sourceUrl.search = self.location.search;
    const response = await fetch(sourceUrl);
    if (!response.ok) throw new Error("扫描模块加载失败。");
    pyodide.FS.writeFile("/videolab/" + name, await response.text());
  }
  pyodide.runPython(`
import json, shutil, sys
sys.path.insert(0, "/")
from pathlib import Path
from videolab.container import inspect_boxes
from videolab.hidden import inspect_hidden, hidden_findings, apply_edits
from videolab.perceptual import find_flash, logo_candidates, find_tones

def scan_media(path, deep):
    path = Path(path)
    container = inspect_boxes(path)
    hidden, _ = inspect_hidden(path, container, deep)
    return json.dumps({
        "boxes": container["boxes"], "protected": container["protected"],
        "incomplete": container["incomplete"], "chapter_tracks": container["chapter_tracks"],
        "findings": container["findings"] + hidden_findings(hidden), "hidden": hidden
    })

def clean_media(path, out):
    path = Path(path)
    container = inspect_boxes(path)
    if container["protected"] or container["incomplete"]:
        raise ValueError("文件包含保护标记或容器结构异常。")
    hidden, edits = inspect_hidden(path, container, True)
    if edits:
        shutil.copyfile(path, out)
        apply_edits(Path(out), edits)
    return json.dumps({
        "matches": len(edits), "patched": hidden["matching_ranges"],
        "scan_limits": hidden["notes"], "sei_limited": hidden["sei_limited"]
    })

def video_signals(raw, fps):
    pixels = bytes(raw.to_py())
    size = 160 * 96
    frames = [pixels[i:i + size] for i in range(0, len(pixels) - size + 1, size)]
    return json.dumps({"flash": find_flash(frames, fps, 0),
                       "logos": [{"time": 0, "region": item} for item in logo_candidates(frames)]})
`);
  return pyodide;
}

function analyzeQr(raw, pixels, fps) {
  const [width, height] = pixels;
  const size = width * height;
  const images = [];
  for (let offset = 0; offset + size <= raw.length; offset += size * Math.max(1, Math.round(fps))) {
    const rgba = new Uint8ClampedArray(size * 4);
    for (let index = 0; index < size; index++) {
      const val = raw[offset + index];
      rgba.set([val, val, val, 255], index * 4);
    }
    const result = self.jsQR(rgba, width, height);
    if (!result) continue;
    const points = [result.location.topLeftCorner, result.location.topRightCorner,
      result.location.bottomLeftCorner, result.location.bottomRightCorner];
    const left = Math.max(0, Math.min(...points.map(point => point.x)));
    const top = Math.max(0, Math.min(...points.map(point => point.y)));
    const right = Math.min(width, Math.max(...points.map(point => point.x)));
    const bottom = Math.min(height, Math.max(...points.map(point => point.y)));
    if (right <= left || bottom <= top) continue;
    const region = [left / width, top / height, (right - left) / width, (bottom - top) / height];
    if (!images.some(item => region.every((value, index) => Math.abs(value - item.region[index]) < 0.05))) {
      images.push({time: offset / size / fps, region});
    }
  }
  return images;
}

self.onmessage = async ({data: message}) => {
  try {
    loading ||= initialize().catch(error => {
      loading = null;
      throw error;
    });
    const pyodide = await loading;
    let value;
    if (message.action === "video") {
      pyodide.globals.set("raw", message.raw);
      pyodide.globals.set("fps", message.fps);
      value = JSON.parse(pyodide.runPython("video_signals(raw, fps)"));
      pyodide.globals.delete("raw");
    } else if (message.action === "audio") {
      pyodide.globals.set("raw", message.raw);
      pyodide.globals.set("rate", message.rate);
      value = JSON.parse(pyodide.runPython("json.dumps(find_tones(bytes(raw.to_py()), rate))"));
      pyodide.globals.delete("raw");
    } else if (message.action === "qr") {
      value = analyzeQr(message.raw, message.dimensions, message.fps);
    } else {
      const output = "/patched.mp4";
      pyodide.FS.mount(pyodide.FS.filesystems.WORKERFS, {
        blobs: [{name: "clip.mp4", data: message.file}]
      }, "/input");
      try {
        pyodide.globals.set("deep", message.deep);
        value = JSON.parse(pyodide.runPython(message.action === "scan"
          ? "scan_media('/input/clip.mp4', deep)"
          : "clean_media('/input/clip.mp4', '/patched.mp4')"));
        if (message.action === "scrub" && value.matches) value.bytes = pyodide.FS.readFile(output);
      } finally {
        pyodide.FS.unmount("/input");
        if (pyodide.FS.analyzePath(output).exists) pyodide.FS.unlink(output);
      }
    }
    self.postMessage({id: message.id, value}, value.bytes ? [value.bytes.buffer] : []);
  } catch (error) {
    self.postMessage({id: message.id, error: String(error.message || error).split("\n").filter(Boolean).at(-1)});
  }
};
