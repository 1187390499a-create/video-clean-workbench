import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import createCore from "../node_modules/@ffmpeg/core/dist/esm/ffmpeg-core.js";
import {loadPyodide} from "pyodide";
import {BrowserEngine} from "../browser/engine.js";

process.on("uncaughtException", error => {
  console.error(String(error.message || error).slice(-1800));
  process.exitCode = 1;
});

const fixturePath = process.argv[2];
if (!fixturePath) throw new Error("Pass an MP4 fixture containing a plaintext VID or recognized Xiaohongshu encoder SEI.");

globalThis.self = {location: {href: "http://localhost/worker.js"}};
const core = await createCore({wasmBinary: await readFile("node_modules/@ffmpeg/core/dist/esm/ffmpeg-core.wasm")});
const events = {log: new Set(), progress: new Set()};
core.setLogger(event => events.log.forEach(handle => handle(event)));
core.setProgress(event => events.progress.forEach(handle => handle(event)));
function invoke(name, arguments_) {
  try {
    core[name](...arguments_);
    return core.ret;
  } finally {
    core.reset();
  }
}
const ffmpeg = {
  exec: args => invoke("exec", args),
  ffprobe: args => invoke("ffprobe", args),
  on: (type, handle) => events[type].add(handle),
  off: (type, handle) => events[type].delete(handle),
  mount: () => false,
  writeFile: (path, bytes) => core.FS.writeFile(path, bytes),
  readFile: (path, encoding) => core.FS.readFile(path, {encoding}),
  deleteFile: async path => core.FS.unlink(path)
};
const py = await loadPyodide();
py.FS.mkdir("/videolab");
py.FS.mkdir("/input");
for (const name of ["container.py", "hidden.py", "perceptual.py"]) {
  py.FS.writeFile("/videolab/" + name, await readFile("videolab/" + name));
}
const worker = await readFile("browser/python-worker.js", "utf8");
const init = /pyodide\.runPython\(`([\s\S]*?)`\);/.exec(worker);
assert.ok(init);
py.runPython(init[1]);

async function python(action, message) {
  if (action === "qr") return [];
  if (action === "video" || action === "audio") {
    py.globals.set("raw", message.raw);
    py.globals.set("fps", message.fps);
    py.globals.set("rate", message.rate);
    return JSON.parse(py.runPython(action === "video" ? "video_signals(raw, fps)" :
      "json.dumps(find_tones(bytes(raw.to_py()), rate))"));
  }
  const input = "/input/clip.mp4";
  const patched = "/patched.mp4";
  py.FS.writeFile(input, new Uint8Array(await message.file.arrayBuffer()));
  try {
    py.globals.set("deep", Boolean(message.deep));
    const result = JSON.parse(py.runPython(action === "scan" ?
      "scan_media('/input/clip.mp4', deep)" : "clean_media('/input/clip.mp4', '/patched.mp4')"));
    if (action === "scrub" && result.matches) result.bytes = py.FS.readFile(patched);
    return result;
  } finally {
    py.FS.unlink(input);
    if (py.FS.analyzePath(patched).exists) py.FS.unlink(patched);
  }
}

const media = new File([await readFile(fixturePath)], "fixture.mp4");
const engine = new BrowserEngine(ffmpeg, python);
const scan = await engine.scan(media, true);
const xhs = "5869616f686f6e677368752048455643";
assert.ok(scan.width && (scan.hidden.matching_ranges["SEI VID"] || scan.hidden.matching_ranges["小红书 SEI 标记"]));
assert.ok(scan.perceptual && !scan.findings.some(item => item.code === "limits"));
const frame = await engine.frame(media, scan, {time: 0.2, method: "blur", regions: [[0.1, 0.1, 0.15, 0.1]]});
assert.equal(frame.type, "image/jpeg");
assert.ok(frame.size > 100);
for (const mode of ["patch", "clean", "repair"]) {
  const result = await engine.export(media, scan,
    {mode, crf: 21, drop_aux: true, method: "delogo", regions: [[0.8, 0.02, 0.1, 0.1]]}, () => {});
  assert.ok(result.verified && result.blob.size);
  const cleaned = await engine.scan(result.blob, false);
  assert.equal(cleaned.hidden.matching_ranges.VID || 0, 0);
  if (scan.hidden.sei_uuids[xhs]) {
    const after = await engine.scan(result.blob, true);
    assert.equal(after.hidden.sei_uuids[xhs] || 0, 0);
  }
  if (mode === "patch") assert.equal(result.size, media.size);
}
console.log("Browser WebAssembly engines passed deep scan, preview, and all three export tiers.");
