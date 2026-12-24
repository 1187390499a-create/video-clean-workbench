import {FFmpeg} from "../vendor/ffmpeg/index.js";
const version = new URL(import.meta.url).search;
const {BrowserEngine} = await import("./engine.js" + version);

const coreUrl = "https://cdn.jsdelivr.net/npm/@ffmpeg/core@0.12.10/dist/esm/";
const busy = new Set(["queued", "scan", "export", "patch", "verify"]);
const queue = new Map();
const MAX_SIZE = 128 * 1024 * 1024;
let loading;
let tail = Promise.resolve();
let preparing = true;
let python;

function makePythonClient() {
  const workerUrl = new URL("./python-worker.js", import.meta.url);
  workerUrl.search = version;
  const worker = new Worker(workerUrl);
  let index = 0;
  const pending = new Map();
  worker.onmessage = ({data: {id, value, error}}) => {
    const request = pending.get(id);
    pending.delete(id);
    if (!request) return;
    if (error) request.reject(new Error(error));
    else request.resolve(value);
  };
  worker.onerror = () => {
    for (const request of pending.values()) request.reject(new Error("浏览器扫描引擎加载失败。"));
    pending.clear();
  };
  return (action, args, transfers = []) => new Promise((resolve, reject) => {
    const id = ++index;
    pending.set(id, {resolve, reject});
    worker.postMessage({id, action, ...args}, transfers);
  });
}

async function engine() {
  if (!loading) {
    const ffmpeg = new FFmpeg();
    loading = ffmpeg.load({
      coreURL: coreUrl + "ffmpeg-core.js",
      wasmURL: coreUrl + "ffmpeg-core.wasm"
    }).then(() => {
      preparing = false;
      python ||= makePythonClient();
      return new BrowserEngine(ffmpeg, python);
    }).catch(error => {
      ffmpeg.terminate();
      loading = undefined;
      throw new Error("视频处理引擎加载失败，请检查网络并重试。 " + error.message);
    });
  }
  return loading;
}

function serialized(action) {
  const work = tail.then(action);
  tail = work.catch(() => {});
  return work;
}

function enqueue(entry, action) {
  entry.state = "queued";
  entry.progress = 0;
  entry.error = "";
  serialized(async () => {
    try {
      entry.state = "scan";
      const runtime = await engine();
      await action(runtime);
      entry.state = entry.result ? "done" : "ready";
      entry.progress = 1;
    } catch (error) {
      entry.state = "failed";
      entry.error = error.message || "视频处理失败。";
    }
  });
}

function reportView(report) {
  if (!report) return {};
  const {codec, width, height, duration, hdr, protected: guarded, incomplete, findings, perceptual} = report;
  return {codec, width, height, duration, hdr, protected: guarded, incomplete, findings, perceptual};
}

function displayResult(result) {
  if (!result) return null;
  const {blob, url, ...fields} = result;
  return fields;
}

function snapshot() {
  return {
    files: Array.from(queue.values(), entry => ({
      id: entry.id, name: entry.file.name, size: entry.file.size, state: entry.state, progress: entry.progress,
      report: reportView(entry.report), error: entry.error, result: displayResult(entry.result)
    })),
    workers: 1,
    preparing: preparing && queue.size > 0 && Boolean(loading)
  };
}

function getEntry(id) {
  const entry = queue.get(id);
  if (!entry) throw new Error("没有找到该视频。");
  return entry;
}

function selected(ids) {
  if (!ids?.length) throw new Error("请先选择视频。");
  const entries = [...new Set(ids)].map(getEntry);
  if (entries.some(entry => busy.has(entry.state))) throw new Error("视频正在处理，请稍候。");
  return entries;
}

export function api(route, data) {
  if (route === "state") return snapshot();
  if (route === "add") {
    const file = data.file;
    if (!/\.(mp4|mov|m4v)$/i.test(file.name)) throw new Error("请选择 MP4、MOV 或 M4V 视频。");
    if (file.size > MAX_SIZE) throw new Error("网页版单个文件上限为 128 MB。");
    if (!file.size) throw new Error("所选文件为空。");
    const entry = {id: crypto.randomUUID(), file, report: null, result: null};
    queue.set(entry.id, entry);
    enqueue(entry, async runtime => { entry.report = await runtime.scan(file, false); });
  } else if (route === "scan") {
    for (const entry of selected(data.ids)) {
      enqueue(entry, async runtime => { entry.report = await runtime.scan(entry.file, true); });
    }
  } else if (route === "export") {
    const entries = selected(data.ids);
    if (data.mode === "repair" && entries.length !== 1) throw new Error("请分别为每个视频框选区域。");
    for (const entry of entries) {
      if (entry.result?.url) URL.revokeObjectURL(entry.result.url);
      entry.result = null;
      enqueue(entry, async runtime => {
        entry.report ||= await runtime.scan(entry.file, false);
        entry.result = await runtime.export(entry.file, entry.report, data, (state, amount) => {
          entry.state = state;
          entry.progress = amount;
        });
      });
    }
  } else if (route === "frame") {
    const entry = getEntry(data.id);
    if (!entry.report?.width) throw new Error("请等待扫描完成。");
    return serialized(async () => {
      const runtime = await engine();
      let timer;
      try {
        return await Promise.race([
          runtime.frame(entry.file, entry.report, data),
          new Promise((_, reject) => {
            timer = setTimeout(() => {
              reject(new Error("画面预览超时，可继续扫描或重封装。"));
              runtime.ffmpeg.terminate();
              loading = undefined;
            }, 12000);
          })
        ]);
      } finally {
        clearTimeout(timer);
      }
    });
  } else if (route === "download") {
    const {result} = getEntry(data.id);
    if (!result) throw new Error("请先导出这个视频。");
    result.url ||= URL.createObjectURL(result.blob);
    return {url: result.url};
  } else if (route === "report") {
    const entry = getEntry(data.id);
    return {scan: entry.report, export: displayResult(entry.result)};
  } else if (route === "remove") {
    const entry = getEntry(data.id);
    if (busy.has(entry.state)) throw new Error("请等待当前任务结束。");
    if (entry.result?.url) URL.revokeObjectURL(entry.result.url);
    queue.delete(data.id);
  }
  return snapshot();
}
