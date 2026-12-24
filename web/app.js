"use strict";

const get = id => document.getElementById(id);
const meta = name => document.querySelector(`meta[name="${name}"]`).content;
const phone = meta("client-mode") === "phone";
const browserMode = meta("client-mode") === "browser";
const browserPicker = phone || browserMode;
const browserVersion = browserMode && document.currentScript ? new URL(document.currentScript.src).search : "";
let key = meta("workspace-key");
const busyStates = new Set(["queued", "scan", "export", "patch", "verify"]);
const stateLabels = {queued: "等待", scan: "扫描中", ready: "已扫描", export: "导出中", patch: "清理字段", verify: "验证中", done: "已完成", failed: "失败"};
const selectedRegions = new Map();
let workspace = {files: [], output: "", workers: 1};
let selected = null;
let mode = "clean";
let compare = false;
let seconds = 0;
let digest = "";
let loaded = "";
let stageError = "";
let draft = null;
let requestedFrame = 0;
let frameTimer;
let toastTimer;
let stopped = false;
let imageUrl = "";
let imageSize = null;
let pendingPicker = false;
let phoneQrUrl = "";

function rememberKey(value) {
  try {
    if (value) sessionStorage.setItem("videolab-phone-key", value);
    else sessionStorage.removeItem("videolab-phone-key");
  } catch {
    // The pairing still works for the current page if browser storage is off.
  }
}

function initialPhoneKey() {
  const fragment = new URLSearchParams(location.hash.slice(1)).get("key");
  if (fragment && /^[0-9a-f]{48}$/.test(fragment)) {
    rememberKey(fragment);
    history.replaceState(null, "", location.pathname + location.search);
    return fragment;
  }
  try {
    return sessionStorage.getItem("videolab-phone-key") || "";
  } catch {
    return "";
  }
}

function element(name, content, className) {
  const node = document.createElement(name);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function toast(message) {
  get("toast").textContent = message;
  get("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { get("toast").hidden = true; }, 6500);
}

async function api(route, data, image = false) {
  if (browserMode) {
    const backend = await import("./browser/backend.js" + browserVersion);
    return backend.api(route, data);
  }
  const headers = {"X-Workspace-Key": key};
  const options = {headers};
  if (data !== undefined) {
    headers["Content-Type"] = "application/json";
    Object.assign(options, {method: "POST", body: JSON.stringify(data)});
  }
  const response = await fetch("/api/" + route, options);
  if (!response.ok) {
    const detail = await response.json();
    throw Object.assign(new Error(detail.error || "操作失败。"), {status: response.status});
  }
  return image ? response.blob() : response.json();
}

function current() {
  return workspace.files.find(file => file.id === selected);
}

function reportOf(file) {
  return file?.report?.findings ? file.report : null;
}

function regionsOf() {
  return selectedRegions.get(selected) || [];
}

function editable(file, needsEncode = false) {
  const report = reportOf(file);
  return report?.width && !report.protected.length && !report.incomplete && (!needsEncode || !report.hdr);
}

function reencodes() {
  return mode === "repair" || mode === "slim";
}

function size(bytes) {
  return bytes < 1024 * 1024 ? (bytes / 1024).toFixed(0) + " KB" : (bytes / (1024 * 1024)).toFixed(1) + " MB";
}

function time(value) {
  const whole = Math.floor(value);
  return String(Math.floor(whole / 60)).padStart(2, "0") + ":" +
    String(whole % 60).padStart(2, "0") + "." + Math.floor((value - whole) * 10);
}

function adopt(data) {
  const signature = JSON.stringify(data);
  if (signature === digest) return;
  workspace = data;
  digest = signature;
  if (!current()) {
    select(workspace.files[0]?.id || null);
    return;
  }
  render();
  ensureFrame();
}

function select(id) {
  selected = id;
  seconds = 0;
  compare = false;
  draft = null;
  stageError = "";
  imageSize = null;
  loaded = "";
  requestedFrame++;
  clearTimeout(frameTimer);
  get("frame").removeAttribute("src");
  if (imageUrl) URL.revokeObjectURL(imageUrl);
  imageUrl = "";
  render();
  ensureFrame();
}

function renderQueue() {
  const rows = workspace.files.map(file => {
    const row = element("div", undefined, "file-row" + (file.id === selected ? " active" : ""));
    const item = element("button", undefined, "file-item");
    item.title = file.path || file.name;
    item.setAttribute("aria-pressed", String(file.id === selected));
    item.append(element("span", "▶", "file-icon"));
    const details = element("span", undefined, "file-text");
    const percent = ["export", "verify"].includes(file.state) ? " " + Math.floor(file.progress * 100) + "%" : "";
    details.append(element("strong", file.name), element("small", size(file.size) + " · " + stateLabels[file.state] + percent));
    item.append(details);
    item.addEventListener("click", () => select(file.id));
    const remove = element("button", "×", "quiet remove");
    remove.setAttribute("aria-label", "移除 " + file.name);
    remove.disabled = busyStates.has(file.state);
    remove.addEventListener("click", () => act("remove", {id: file.id}));
    row.append(item, remove);
    return row;
  });
  get("file-list").replaceChildren(...rows);
  get("queue-empty").hidden = Boolean(rows.length);
  get("count").textContent = String(rows.length);
  get("queue-foot").textContent = workspace.preparing ? "首次使用正在加载视频处理引擎…" :
    "同时处理上限 " + workspace.workers + " 个";
}

function renderReport(file, report) {
  const cards = [];
  if (file?.error) cards.push({label: "处理失败", detail: file.error, level: "warning"});
  if (file?.result) {
    cards.push({label: "成品已通过完整解码", detail: size(file.result.size) + " · " + file.result.path, level: "info"});
    const cleanup = file.result.cleanup;
    if (cleanup?.matches) {
      const counts = Object.entries(cleanup.patched).map(([type, count]) => type + " × " + count);
      cards.push({label: "已清理的等长字段", detail: counts.join(" / "), level: "info"});
    }
    if (cleanup?.scan_limits?.length || cleanup?.sei_limited) {
      const details = [...cleanup.scan_limits, ...(cleanup.sei_limited ? ["部分样本超出检查预算。"] : [])];
      cards.push({label: "导出时的 SEI 扫描限制", detail: details.join("\n"), level: "notice"});
    }
  }
  if (report) cards.push(...report.findings);
  const nodes = cards.map(card => {
    const row = element("div", undefined, "finding " + card.level);
    const label = element("div");
    label.append(element("strong", card.label), element("p", card.detail));
    row.append(element("i"), label);
    return row;
  });
  if (!nodes.length) {
    const label = report ? "本次检查未发现需要列出的项目。" :
      file ? "扫描完成后会在这里显示结果。" : "添加视频后自动扫描容器、轨道和元数据。";
    nodes.push(element("p", label, "muted"));
  }
  if (report?.perceptual && editable(file, true)) {
    const suggestions = [...report.perceptual.qr.map(item => ({...item, label: "QR 码"})),
      ...report.perceptual.text.map(item => ({...item, label: "文字候选"})),
      ...report.perceptual.logos.map(item => ({...item, label: "固定图案候选"}))];
    if (suggestions.length) {
      const actions = element("div", undefined, "candidate-list");
      suggestions.forEach((item, index) => {
        const button = element("button", item.label + " " + (index + 1) + " · " + time(item.time));
        button.addEventListener("click", () => {
          const regions = regionsOf();
          if (regions.length >= 16) return toast("每个视频最多选择 16 个区域。");
          if (!regions.some(region => region.every((value, i) => Math.abs(value - item.region[i]) < 0.001))) {
            selectedRegions.set(selected, [...regions, item.region]);
          }
          document.querySelector('input[value="repair"]').checked = true;
          mode = "repair";
          compare = false;
          seconds = item.time;
          get("crf").value = "18";
          render();
          ensureFrame();
          get("stage").scrollIntoView({block: "nearest"});
        });
        actions.append(button);
      });
      nodes.push(actions);
    }
  }
  get("findings").replaceChildren(...nodes);
}

function renderRegions() {
  const records = regionsOf();
  const overlays = [];
  if (mode === "repair" && !compare) {
    for (const [i, data] of [...records, ...(draft ? [draft.rect] : [])].entries()) {
      const [x, y, w, h] = data;
      const node = element("div", undefined, "region");
      Object.assign(node.style, {left: x * 100 + "%", top: y * 100 + "%", width: w * 100 + "%", height: h * 100 + "%"});
      node.append(element("span", String(i + 1)));
      overlays.push(node);
    }
  }
  get("regions").replaceChildren(...overlays);
  get("regions").classList.toggle("edit", mode === "repair" && !compare && Boolean(editable(current(), true)));
  if (draft) return;
  const rows = records.map((data, index) => {
    const line = element("div", undefined, "region-line");
    const report = reportOf(current());
    const dimensions = report ? Math.round(data[2] * report.width) + " × " + Math.round(data[3] * report.height) : "";
    const remove = element("button", "删除", "quiet");
    remove.setAttribute("aria-label", "删除区域 " + (index + 1));
    remove.addEventListener("click", () => setRegions(records.filter((_, i) => i !== index)));
    line.append(element("span", "区域 " + (index + 1) + " · " + dimensions), remove);
    return line;
  });
  get("region-list").replaceChildren(...(rows.length ? rows : [element("p", "在原始预览上拖动鼠标框选。", "muted")]));
  get("clear-regions").disabled = !records.length;
}

function renderStage() {
  get("canvas").hidden = !imageSize;
  get("stage-empty").hidden = Boolean(imageSize);
  const file = current();
  get("stage-text").textContent = stageError || (file?.error && !reportOf(file) ? "扫描失败，详情见报告。" :
    reportOf(file) && !reportOf(file).width ? "此文件无法预览，详情见报告。" :
      file ? "正在读取视频帧…" : "暂无视频");
}

function render() {
  const file = current();
  const report = reportOf(file);
  const eligible = editable(file, reencodes());
  const idle = file && !busyStates.has(file.state);
  const disabled = !idle || !eligible || (mode === "repair" && !regionsOf().length);
  const batch = workspace.files.filter(entry => !busyStates.has(entry.state) && editable(entry, reencodes()));
  renderQueue();
  get("video-name").textContent = file?.name || "画面预览";
  get("video-name").title = file?.name || "";
  get("video-spec").textContent = report?.width ? report.width + " × " + report.height + " · " + report.codec.toUpperCase() :
    file ? stateLabels[file.state] : "选中视频后可查看帧画面";
  get("seek").disabled = !report?.duration;
  get("seek-start").disabled = !report?.duration;
  get("seek").max = Math.max(0, (report?.duration || 0) - 0.1);
  get("seek").value = seconds;
  get("time-now").textContent = time(seconds);
  get("time-end").textContent = time(report?.duration || 0);
  get("compare").disabled = mode !== "repair" || !regionsOf().length || !editable(file, true);
  get("compare").textContent = compare ? "返回原始画面" : "预览处理效果";
  get("compare").setAttribute("aria-pressed", String(compare));
  get("deep").disabled = !idle || !report?.width;
  get("deep-all").disabled = workspace.files.filter(entry => !busyStates.has(entry.state) && reportOf(entry)?.width).length < 2;
  get("save-report").disabled = !report;
  get("repair-fields").hidden = mode !== "repair";
  get("crf-field").hidden = !reencodes();
  get("aux-field").hidden = mode === "patch";
  get("output-path").textContent = browserMode ? "成品保存在当前浏览器中，处理后可下载。" :
    phone ? "成品处理完成后可下载到手机。" : workspace.output;
  get("download-video").hidden = !browserPicker || !file?.result;
  get("export-one").disabled = disabled;
  get("export-all").disabled = mode === "repair" || batch.length < 2;
  get("export-all").textContent = mode === "repair" ? "批量导出" : "批量导出" + (batch.length > 1 ? " · " + batch.length + " 个" : "");
  let note = "";
  if (report?.protected.length || report?.incomplete) note = "此视频仅可扫描，详情见报告。";
  else if (report?.hdr && reencodes()) note = "HDR 视频可使用重封装清理或等长补丁。";
  else if (mode === "repair" && !regionsOf().length) note = "请先框选当前视频的水印区域。";
  else if (file?.result) note = "上次导出已通过验证。";
  get("export-note").textContent = note;
  renderStage();
  renderRegions();
  renderReport(file, report);
}

function fitFrame() {
  if (!imageSize) return;
  const stage = get("stage");
  const scale = Math.min((stage.clientWidth - 24) / imageSize[0], (stage.clientHeight - 24) / imageSize[1]);
  get("canvas").style.width = Math.floor(imageSize[0] * scale) + "px";
  get("canvas").style.height = Math.floor(imageSize[1] * scale) + "px";
}

function ensureFrame() {
  if (!reportOf(current())?.width) return;
  const method = get("method").value;
  const regions = compare ? regionsOf() : [];
  const args = {id: selected, time: seconds, method, regions};
  const signature = JSON.stringify(args);
  if (signature === loaded) return;
  loaded = signature;
  const request = ++requestedFrame;
  clearTimeout(frameTimer);
  frameTimer = setTimeout(() => loadFrame(args, request), 100);
}

async function loadFrame(args, request) {
  let nextUrl;
  try {
    const frame = await api("frame", args, true);
    if (request !== requestedFrame) return;
    nextUrl = URL.createObjectURL(frame);
    const candidate = new Image();
    candidate.src = nextUrl;
    await candidate.decode();
    if (request !== requestedFrame) return;
    imageSize = [candidate.naturalWidth, candidate.naturalHeight];
    get("frame").src = nextUrl;
    if (imageUrl) URL.revokeObjectURL(imageUrl);
    imageUrl = nextUrl;
    stageError = "";
    fitFrame();
    renderStage();
  } catch (error) {
    if (request !== requestedFrame) return;
    stageError = error.message;
    if (compare) {
      compare = false;
      render();
      ensureFrame();
    }
    renderStage();
    toast(error.message);
  } finally {
    if (nextUrl && nextUrl !== imageUrl) URL.revokeObjectURL(nextUrl);
  }
}

function setRegions(regions) {
  selectedRegions.set(selected, regions);
  if (!regions.length) compare = false;
  render();
  ensureFrame();
}

function point(event) {
  const bounds = get("regions").getBoundingClientRect();
  return [Math.min(1, Math.max(0, (event.clientX - bounds.left) / bounds.width)),
    Math.min(1, Math.max(0, (event.clientY - bounds.top) / bounds.height))];
}

get("regions").addEventListener("pointerdown", event => {
  if (event.button !== 0 || mode !== "repair" || compare || !editable(current(), true)) return;
  if (regionsOf().length >= 16) {
    toast("每个视频最多选择 16 个区域。");
    return;
  }
  get("regions").setPointerCapture(event.pointerId);
  const [x, y] = point(event);
  draft = {origin: [x, y], rect: [x, y, 0, 0]};
  event.preventDefault();
});
get("regions").addEventListener("pointermove", event => {
  if (!draft) return;
  const [x, y] = point(event);
  const [left, top] = draft.origin;
  draft.rect = [Math.min(x, left), Math.min(y, top), Math.abs(x - left), Math.abs(y - top)];
  renderRegions();
});
get("regions").addEventListener("pointerup", () => {
  if (!draft) return;
  const rect = draft.rect;
  const report = reportOf(current());
  draft = null;
  if (report && rect[2] * report.width >= 5 && rect[3] * report.height >= 5) {
    setRegions([...regionsOf(), rect]);
  } else {
    renderRegions();
  }
});
get("regions").addEventListener("pointercancel", () => {
  draft = null;
  renderRegions();
});

async function act(route, data) {
  try {
    adopt(await api(route, data));
  } catch (error) {
    toast(error.message);
  }
}

async function picker(kind) {
  if (pendingPicker) return;
  pendingPicker = true;
  for (const id of ["add-files", "add-folder", "change-output"]) get(id).disabled = true;
  try {
    await act("select", {kind});
  } finally {
    pendingPicker = false;
    for (const id of ["add-files", "add-folder", "change-output"]) get(id).disabled = false;
  }
}

function exportFiles(ids) {
  const crf = get("crf").valueAsNumber;
  if (!Number.isInteger(crf) || crf < 0 || crf > 51) {
    toast("CRF 应为 0 至 51 的整数。");
    return;
  }
  act("export", {ids, mode, crf, method: get("method").value,
    regions: mode === "repair" ? regionsOf() : [], drop_aux: get("drop-aux").checked});
}

function uploadVideo(file, status) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", "/api/upload");
    request.responseType = "json";
    request.setRequestHeader("Content-Type", "application/octet-stream");
    request.setRequestHeader("X-Workspace-Key", key);
    request.setRequestHeader("X-Video-Name", encodeURIComponent(file.name));
    request.upload.onprogress = event => {
      status.textContent = "正在上传 " + file.name + (event.lengthComputable ? " · " + Math.floor(event.loaded / event.total * 100) + "%" : "");
    };
    request.onload = () => {
      if (request.status === 200 && request.response) resolve(request.response);
      else reject(new Error(request.response?.error || "上传失败。"));
    };
    request.onerror = () => reject(new Error("上传中断，请检查 Wi-Fi 后重试。"));
    request.send(file);
  });
}

get("phone-files").addEventListener("change", async event => {
  const input = event.target;
  const files = Array.from(input.files);
  if (!files.length) return;
  const status = get("upload-status");
  get("add-files").disabled = true;
  status.hidden = false;
  let uploaded = 0;
  try {
    for (const file of files) {
      status.textContent = (browserMode ? "正在读取 " : "正在上传 ") + file.name;
      try {
        adopt(await (browserMode ? api("add", {file}) : uploadVideo(file, status)));
        uploaded++;
      } catch (error) {
        toast(file.name + " · " + error.message);
      }
    }
  } finally {
    input.value = "";
    get("add-files").disabled = false;
    status.textContent = (browserMode ? "已添加 " : "已上传 ") + uploaded + " / " + files.length + " 个视频";
  }
});

get("download-video").addEventListener("click", async () => {
  const file = current();
  if (!file?.result) return;
  try {
    const result = await api("download", {id: file.id});
    const link = element("a");
    link.href = result.url;
    link.download = file.result.path;
    document.body.append(link);
    link.click();
    link.remove();
  } catch (error) {
    toast(error.message);
  }
});

get("phone-connect").addEventListener("click", async () => {
  const dialog = get("phone-dialog");
  const image = get("phone-qr");
  try {
    const phoneLink = await api("phone", {});
    get("phone-link").value = phoneLink.url;
    dialog.showModal();
    if (phoneQrUrl) return;
    const blob = await api("phone-qr", {}, true);
    phoneQrUrl = URL.createObjectURL(blob);
    image.src = phoneQrUrl;
    image.hidden = false;
  } catch (error) {
    get("phone-note").textContent = error.message;
    if (!dialog.open) toast(error.message);
  }
});

get("copy-phone").addEventListener("click", async () => {
  const input = get("phone-link");
  try {
    await navigator.clipboard.writeText(input.value);
    get("phone-note").textContent = "已复制连接链接。";
  } catch {
    input.focus();
    input.select();
    get("phone-note").textContent = "已选中连接链接，可以手动复制。";
  }
});

function showPairing(message) {
  get("join").hidden = false;
  get("workspace").hidden = true;
  get("connection-label").textContent = "等待连接";
  get("join-error").textContent = message || "";
}

get("join-form").addEventListener("submit", event => {
  event.preventDefault();
  const value = get("join-value").value.trim();
  const match = value.match(/(?:^|#key=)([0-9a-f]{48})$/);
  if (!match) {
    get("join-error").textContent = "请粘贴电脑网页提供的完整连接链接。";
    return;
  }
  key = match[1];
  rememberKey(key);
  get("join-value").value = "";
  poll();
});

get("add-files").addEventListener("click", () => {
  if (browserPicker) get("phone-files").click();
  else picker("files");
});
get("add-folder").addEventListener("click", () => picker("folder"));
get("change-output").addEventListener("click", () => picker("output"));
get("open-output").addEventListener("click", () => act("open", {id: current()?.result ? selected : null}));
get("clear-regions").addEventListener("click", () => setRegions([]));
get("compare").addEventListener("click", () => {
  compare = !compare;
  render();
  ensureFrame();
});
get("seek").addEventListener("input", event => {
  seconds = Number(event.target.value);
  get("time-now").textContent = time(seconds);
  ensureFrame();
});
get("seek-start").addEventListener("click", () => {
  seconds = 0;
  render();
  ensureFrame();
});
get("method").addEventListener("change", ensureFrame);
get("deep").addEventListener("click", () => act("scan", {ids: [selected]}));
get("deep-all").addEventListener("click", () => act("scan", {ids: workspace.files
  .filter(file => !busyStates.has(file.state) && reportOf(file)?.width).map(file => file.id)}));
get("export-one").addEventListener("click", () => exportFiles([selected]));
get("export-all").addEventListener("click", () => exportFiles(workspace.files
  .filter(file => !busyStates.has(file.state) && editable(file, reencodes())).map(file => file.id)));
get("save-report").addEventListener("click", async () => {
  const file = current();
  if (!file) return;
  try {
    const report = await api("report", {id: file.id});
    const link = element("a");
    link.href = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], {type: "application/json"}));
    link.download = file.name + ".scan.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  } catch (error) {
    toast(error.message);
  }
});
get("exit").addEventListener("click", async () => {
  try {
    await api("exit", {});
    stopped = true;
    toast("视频清理台已关闭，可以关闭此标签页。");
    document.querySelectorAll("button, input, select").forEach(control => { control.disabled = true; });
  } catch (error) {
    toast(error.message);
  }
});
document.querySelectorAll('input[name="mode"]').forEach(control => control.addEventListener("change", () => {
  mode = control.value;
  compare = false;
  get("crf").value = mode === "slim" ? "24" : "18";
  render();
  ensureFrame();
}));
new ResizeObserver(fitFrame).observe(get("stage"));

async function poll() {
  if (stopped) return;
  if (phone && !key) {
    showPairing();
    return;
  }
  try {
    const data = await api("state");
    if (!stopped) {
      if (phone) {
        get("join").hidden = true;
        get("workspace").hidden = false;
        get("connection-label").textContent = "已连接电脑";
      }
      adopt(data);
    }
  } catch (error) {
    if (phone && error.status === 403) {
      key = "";
      rememberKey("");
      showPairing("连接链接已失效。请在电脑端重新扫码。");
      return;
    }
    if (!stopped) toast("本机服务连接中断。 " + error.message);
  }
  if (!stopped) setTimeout(poll, 900);
}
if (browserMode) {
  document.querySelectorAll("[data-desktop]").forEach(control => { control.hidden = true; });
  get("connection-label").textContent = "浏览器内处理";
  get("queue-empty").textContent = "添加 MP4、MOV 或 M4V。单个文件最多 128 MB。";
  get("download-video").textContent = "下载成品";
  get("upload-status").setAttribute("aria-label", "添加文件状态");
} else if (phone) {
  document.querySelectorAll("[data-desktop]").forEach(control => { control.hidden = true; });
  get("add-files").textContent = "＋ 从手机选视频";
  showPairing();
  key = initialPhoneKey();
} else {
  get("phone-connect").hidden = meta("phone-available") !== "yes";
}
poll();
