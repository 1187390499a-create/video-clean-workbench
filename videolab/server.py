from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic
from urllib.parse import quote
import webbrowser

from .media import DEFAULT_JOBS, PROCESS_FLAGS, MediaError, export, input_files, inspect, preview
from .phone import TRANSFER_CHUNK, byte_range, lan_address, pairing_qr, private_ipv4, receive_upload, upload_name
from .resources import ResourceGate


ROOT = Path(__file__).resolve().parent.parent
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
BUSY = {"queued", "scan", "export", "patch", "verify"}
PUBLIC_REPORT = {"codec", "width", "height", "duration", "hdr", "protected", "incomplete", "findings", "sample", "perceptual"}


class Workspace:
    def __init__(self, pool, uploads=None):
        self.pool = pool
        self.lock = Lock()
        self.picker_lock = Lock()
        self.gate = ResourceGate()
        self.files = {}
        self.output = ROOT / "output"
        self.uploads = uploads
        self.upload_slots = BoundedSemaphore(2)
        self.active_uploads = 0
        self.closing = False
        self.downloads = {}

    def add(self, paths):
        for path in input_files(paths):
            with self.lock:
                if any(item["path"] == str(path) for item in self.files.values()):
                    continue
                key = secrets.token_hex(12)
                self.files[key] = {"id": key, "path": str(path), "name": path.name, "size": path.stat().st_size,
                                   "state": "queued", "progress": 0, "report": None, "result": None, "error": ""}
            self.pool.submit(self.run, self.scan, key, False)

    def run(self, action, key, *args):
        with self.gate.slot():
            action(key, *args)

    def update(self, key, **values):
        with self.lock:
            self.files[key].update(values)

    def scan(self, key, deep):
        item = self.item(key)
        try:
            self.update(key, state="scan", progress=0, error="")
            report = inspect(item["path"], deep)
            self.update(key, state="ready", report=report, progress=1)
        except (MediaError, OSError, ValueError) as error:
            self.update(key, state="failed", error=str(error))

    def item(self, key):
        with self.lock:
            if key not in self.files:
                raise MediaError("没有找到该视频。")
            return self.files[key].copy()

    def snapshot(self, phone=False):
        with self.lock:
            entries = []
            for item in self.files.values():
                report = item["report"] or {}
                entry = {**item, "report": {key: report[key] for key in PUBLIC_REPORT if key in report}}
                if phone:
                    entry.pop("path")
                    entry["result"] = self.public_result(item["result"])
                entries.append(entry)
            return {"files": entries, "output": "" if phone else str(self.output), "workers": DEFAULT_JOBS}

    @staticmethod
    def public_result(result):
        return {**result, "path": Path(result["path"]).name} if result else None

    def upload(self, encoded_name, length, reader):
        name = upload_name(encoded_name)
        if self.uploads is None or not self.upload_slots.acquire(blocking=False):
            raise MediaError("上传通道繁忙，请稍后再试。")
        try:
            with self.lock:
                if self.closing:
                    raise MediaError("电脑端正在关闭。")
                self.active_uploads += 1
            try:
                target = receive_upload(self.uploads, name, length, reader)
                self.add([target])
            finally:
                with self.lock:
                    self.active_uploads -= 1
        finally:
            self.upload_slots.release()

    def download(self, key, client):
        item = self.item(key)
        if not item["result"]:
            raise MediaError("请先导出这个视频。")
        now = monotonic()
        token = secrets.token_urlsafe(24)
        with self.lock:
            self.downloads = {key: entry for key, entry in self.downloads.items() if entry[2] > now}
            if len(self.downloads) >= 100:
                raise MediaError("下载链接过多，请稍后再试。")
            self.downloads[token] = (Path(item["result"]["path"]), client, now + 600)
        return "/download/" + token

    def download_path(self, token, client):
        with self.lock:
            entry = self.downloads.get(token)
        return entry[0] if entry and entry[1] == client and monotonic() < entry[2] else None

    def launch(self, keys, action, *args):
        # Validate the entire selection before queueing any work.
        if not isinstance(keys, list) or not keys or any(not isinstance(key, str) for key in keys):
            raise MediaError("请先选择视频。")
        keys = list(dict.fromkeys(keys))
        with self.lock:
            entries = [self.files.get(key) for key in keys]
            if any(item is None or item["state"] in BUSY for item in entries):
                raise MediaError("选择中包含正在处理或已移除的视频。")
            for item in entries:
                item.update(state="queued", progress=0, error="")
        for key in keys:
            self.pool.submit(self.run, action, key, *args)

    def process(self, key, options, output):
        item = self.item(key)
        path = Path(item["path"])
        try:
            self.update(key, state="scan", progress=0, error="", result=None)
            report = inspect(path)
            result = export(path, report, output, **options,
                            progress=lambda state, value: self.update(key, state=state, progress=value))
            previous = item["report"] or {}
            same_file = previous.get("modified") == report.get("modified") and previous.get("size") == report["size"]
            self.update(key, report=previous if same_file and previous.get("perceptual") else report,
                        state="done", result=result, progress=1)
        except (MediaError, OSError, ValueError) as error:
            self.update(key, state="failed", error=str(error))

    def select(self, kind):
        if kind not in {"files", "folder", "output"}:
            raise MediaError("无效的选择方式。")
        if not self.picker_lock.acquire(blocking=False):
            raise MediaError("文件选择窗口已经打开。")
        try:
            process = subprocess.run([sys.executable, str(ROOT / "videolab" / "picker.py"), kind],
                                     capture_output=True, stdin=subprocess.DEVNULL, creationflags=PROCESS_FLAGS)
            if process.returncode:
                raise MediaError("无法打开系统文件选择窗口。")
            paths = json.loads(process.stdout)
            if kind == "output" and paths:
                with self.lock:
                    self.output = Path(paths[0])
            elif paths:
                self.add(paths)
        finally:
            self.picker_lock.release()


class Handler(BaseHTTPRequestHandler):
    @property
    def phone(self):
        return getattr(self.server, "phone", False)

    def setup(self):
        super().setup()
        if self.phone:
            self.connection.settimeout(120)

    def log_message(self, format, *args):
        pass

    def send(self, body, mime="application/json; charset=utf-8", status=200):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
                         "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def respond(self, data, status=200):
        self.send(json.dumps(data, ensure_ascii=False).encode("utf-8"), status=status)

    def allowed(self, api):
        if self.headers.get("Host") != self.server.host:
            return False
        if self.phone and not private_ipv4(self.client_address[0]):
            return False
        origin = self.headers.get("Origin")
        if origin and origin != self.server.origin:
            return False
        return not api or secrets.compare_digest(self.headers.get("X-Workspace-Key", "").encode(), self.server.token)

    def do_GET(self):
        if not self.allowed(self.path.startswith("/api/")):
            self.respond({"error": "请求没有访问权限。"}, 403)
        elif self.path in STATIC:
            filename, mime = STATIC[self.path]
            raw = (ROOT / "web" / filename).read_bytes()
            if self.path == "/":
                raw = raw.replace(b"__WORKSPACE_KEY__", b"" if self.phone else self.server.token)
                raw = raw.replace(b"__CLIENT_MODE__", b"phone" if self.phone else b"desktop")
                raw = raw.replace(b"__PHONE_AVAILABLE__", b"yes" if getattr(self.server, "phone_url", "") else b"no")
            self.send(raw, mime)
        elif self.path == "/api/state":
            self.respond(self.server.workspace.snapshot(self.phone))
        elif self.phone and self.path.startswith("/download/"):
            self.send_download()
        else:
            self.respond({"error": "页面不存在。"}, 404)

    def do_HEAD(self):
        if self.phone and self.path.startswith("/download/") and self.allowed(False):
            self.send_download(head=True)
        else:
            self.send_error(404)

    def send_download(self, head=False):
        path = self.server.workspace.download_path(self.path.removeprefix("/download/"), self.client_address[0])
        if path is None:
            self.send_error(404, "Download link expired")
            return
        try:
            file = path.open("rb")
        except OSError:
            self.send_error(404, "Export is unavailable")
            return
        with file:
            length = os.fstat(file.fileno()).st_size
            try:
                start, end, partial = byte_range(self.headers.get("Range"), length)
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{length}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(path.name, safe=""))
            remaining = end - start + 1
            self.send_header("Content-Length", str(remaining))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{length}")
            self.end_headers()
            if not head:
                try:
                    file.seek(start)
                    while remaining and (block := file.read(min(remaining, TRANSFER_CHUNK))):
                        self.wfile.write(block)
                        remaining -= len(block)
                except (ConnectionError, TimeoutError):
                    pass

    def do_POST(self):
        if not self.allowed(True):
            self.respond({"error": "请求没有访问权限。"}, 403)
            return
        try:
            count = int(self.headers.get("Content-Length", "0"))
            if self.path == "/api/upload" and self.phone:
                if self.headers.get("Content-Type") != "application/octet-stream":
                    raise MediaError("上传格式无效。")
                self.server.workspace.upload(self.headers.get("X-Video-Name", ""), count, self.rfile)
                self.respond(self.server.workspace.snapshot(True))
                return
            if count < 0 or count > 65_536:
                raise MediaError("请求超过大小限制。")
            data = json.loads(self.rfile.read(count)) if count else {}
            if not isinstance(data, dict):
                raise MediaError("请求格式错误。")
            self.action(data)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (MediaError, OSError, ValueError, TypeError) as error:
            self.respond({"error": str(error)}, 400)

    def action(self, data):
        workspace = self.server.workspace
        key = data.get("id")
        if self.phone and self.path in {"/api/select", "/api/open", "/api/exit", "/api/phone", "/api/phone-qr"}:
            self.respond({"error": "请在电脑端执行此操作。"}, 403)
            return
        if self.path == "/api/select":
            workspace.select(data.get("kind"))
        elif self.path in {"/api/phone", "/api/phone-qr"}:
            url = getattr(self.server, "phone_url", "")
            if not url:
                raise MediaError("请使用手机连接模式启动。")
            if self.path == "/api/phone":
                self.respond({"url": url})
            else:
                self.send(pairing_qr(url, workspace.uploads), "image/png")
            return
        elif self.path == "/api/download" and self.phone:
            self.respond({"url": workspace.download(key, self.client_address[0])})
            return
        elif self.path == "/api/scan":
            workspace.launch(data.get("ids"), workspace.scan, True)
        elif self.path == "/api/export":
            options = {"mode": data.get("mode"), "method": data.get("method", "delogo"),
                       "crf": data.get("crf", 18), "regions": data.get("regions", []),
                       "drop_aux": data.get("drop_aux") is True}
            if options["mode"] == "repair" and len(data.get("ids", [])) != 1:
                raise MediaError("请分别为每个视频设置画面区域。")
            workspace.launch(data.get("ids"), workspace.process, options, workspace.output)
        elif self.path == "/api/frame":
            item = workspace.item(key)
            if not item["report"]:
                raise MediaError("请等待扫描完成。")
            self.send(preview(item["path"], item["report"], data.get("time", 0),
                              data.get("method"), data.get("regions")), "image/jpeg")
            return
        elif self.path == "/api/report":
            item = workspace.item(key)
            scan, result = item["report"], item["result"]
            if self.phone:
                scan = {field: value for field, value in (scan or {}).items() if field != "path"}
                result = workspace.public_result(result)
            self.respond({"scan": scan, "export": result})
            return
        elif self.path == "/api/open":
            item = workspace.item(key) if key is not None else None
            folder = Path(item["result"]["path"]).parent if item and item["result"] else workspace.output
            if not folder.is_dir():
                raise MediaError("完成一次导出后就可以打开结果文件夹。")
            os.startfile(folder)
        elif self.path == "/api/remove":
            with workspace.lock:
                if key in workspace.files and workspace.files[key]["state"] not in BUSY:
                    del workspace.files[key]
        elif self.path == "/api/exit":
            with workspace.lock:
                if workspace.active_uploads or any(item["state"] in BUSY for item in workspace.files.values()):
                    raise MediaError("请等待队列处理完成。")
                workspace.closing = True
            self.respond({"ok": True})
            Thread(target=self.server.shutdown, daemon=True).start()
            return
        else:
            self.respond({"error": "接口不存在。"}, 404)
            return
        self.respond(workspace.snapshot(self.phone))


def listener(stack, address, port, token, workspace, phone=False):
    server = stack.enter_context(ThreadingHTTPServer((address, port), Handler))
    server.host = f"{address}:{server.server_port}"
    server.origin = f"http://{server.host}"
    server.token = token
    server.workspace = workspace
    server.phone = phone
    return server


def serve(paths=(), browser=True, port=0, lan=False, address=None):
    with ExitStack() as stack:
        uploads = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="videolab-phone-"))) if lan else None
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=DEFAULT_JOBS))
        workspace = Workspace(pool, uploads)
        token = secrets.token_hex(24).encode()
        server = listener(stack, "127.0.0.1", port, token, workspace)
        if lan:
            remote = listener(stack, lan_address(address), server.server_port, token, workspace, phone=True)
            server.phone_url = remote.origin + "/#key=" + token.decode("ascii")
            thread = Thread(target=remote.serve_forever, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(remote.shutdown)
            print(f"手机与电脑连同一 Wi-Fi，在电脑网页点「手机连接」扫码。手机地址 {remote.origin}", flush=True)
        workspace.add(paths)
        print(f"视频清理台已启动　{server.origin}", flush=True)
        if browser:
            webbrowser.open(server.origin)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
