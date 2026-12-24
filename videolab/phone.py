"""File transfer and pairing for the optional LAN listener."""

import ipaddress
from pathlib import Path, PureWindowsPath
import re
import shutil
import socket
import subprocess
import tempfile
from urllib.parse import unquote

from .media import EXTENSIONS, PROCESS_FLAGS, MediaError, tool_args


PRIVATE_LANS = tuple(ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
MAX_UPLOAD = 8 * 1024**3
TRANSFER_CHUNK = 1024**2


def private_ipv4(value):
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return any(address in network for network in PRIVATE_LANS)


def lan_address(explicit=None):
    if explicit:
        if not private_ipv4(explicit):
            raise MediaError("手机模式需要本机的私有 IPv4 地址。")
        return explicit
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            # UDP connect selects an interface without sending application data.
            sock.connect(("1.1.1.1", 443))
            address = sock.getsockname()[0]
            if private_ipv4(address):
                return address
        except OSError:
            pass
    for _, _, _, _, (address, _) in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
        if private_ipv4(address):
            return address
    raise MediaError("未找到局域网 IPv4 地址。请先让电脑连接 Wi-Fi。")


def upload_name(encoded):
    name = unquote(encoded, errors="strict")
    if (not 1 <= len(name) <= 180 or name != name.strip(" .") or
            re.search(r'[\\/:*?"<>|\x00-\x1f\x7f]', name) or PureWindowsPath(name).is_reserved() or
            Path(name).suffix.lower() not in EXTENSIONS):
        raise MediaError("请选择名称有效的 MP4、MOV 或 M4V 视频。")
    return name


def receive_upload(folder, name, length, reader):
    if not 0 < length <= MAX_UPLOAD:
        raise MediaError("请选择大小在 8 GB 以内的视频。")
    if shutil.disk_usage(folder).free < length + 64 * TRANSFER_CHUNK:
        raise MediaError("电脑磁盘的剩余空间不足。")
    slot = Path(tempfile.mkdtemp(prefix="upload-", dir=folder))
    target = slot / name
    try:
        with target.open("xb") as file:
            remaining = length
            while remaining:
                block = reader.read(min(TRANSFER_CHUNK, remaining))
                if not block:
                    raise MediaError("上传中断，请重新选择视频。")
                file.write(block)
                remaining -= len(block)
        return target
    except (OSError, MediaError):
        target.unlink(missing_ok=True)
        slot.rmdir()
        raise


def pairing_qr(url, folder):
    with tempfile.TemporaryDirectory(prefix="pair-", dir=folder) as temp:
        (Path(temp) / "link.txt").write_text(url, encoding="ascii")
        args = tool_args("ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-f", "lavfi",
                         "-i", "qrencodesrc=textfile=link.txt:q=250:Q=292", "-frames:v", 1,
                         "-threads", 1, "-c:v", "png", "-f", "image2pipe", "pipe:1")
        try:
            process = subprocess.run(args, cwd=temp, capture_output=True, timeout=8, creationflags=PROCESS_FLAGS)
        except subprocess.TimeoutExpired as error:
            raise MediaError("连接二维码生成超时，可以使用连接地址。") from error
        if process.returncode or not process.stdout.startswith(b"\x89PNG"):
            raise MediaError("当前 FFmpeg 无法生成连接二维码，可以使用连接地址。")
        return process.stdout


def byte_range(header, length):
    if not header:
        return 0, length - 1, False
    match = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", header)
    if not match or not any(match.groups()):
        raise ValueError("无效的下载范围。")
    left, right = match.groups()
    if left:
        start, end = int(left), min(length - 1, int(right)) if right else length - 1
    else:
        start, end = max(0, length - int(right)), length - 1
    if start > end:
        raise ValueError("无效的下载范围。")
    return start, end, True
