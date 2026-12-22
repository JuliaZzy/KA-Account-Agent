#!/usr/bin/env python3
"""用本机无头 Chrome 把 HTML 文件截成 PNG，不需要额外 Python 依赖。

页面里如果有 `.page`（简历那种 A4 画布），只截这块白纸，去掉屏幕上的灰底和阴影。
否则截整页内容。

示例：
  python3 scripts/html_to_image.py docs/cv/cv-General.html
  python3 scripts/html_to_image.py docs/cv/cv-General.html -o ~/Desktop/cv.png
  python3 scripts/html_to_image.py page.html --scale 2
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")

# 量出要截的区域。有 .page 时去掉预览用的外边距和阴影，只留纸面。
_MEASURE_JS = r"""
(() => {
  const page = document.querySelector(".page");
  if (page) {
    const style = document.createElement("style");
    style.textContent = "html,body{background:#fff!important;margin:0!important;}"
      + ".page{margin:0!important;box-shadow:none!important;}";
    document.head.appendChild(style);
    const rect = page.getBoundingClientRect();
    return JSON.stringify({
      x: rect.x, y: rect.y,
      w: Math.ceil(rect.width), h: Math.ceil(page.scrollHeight),
    });
  }
  const root = document.documentElement;
  const body = document.body;
  const w = Math.max(root.scrollWidth, body ? body.scrollWidth : 0);
  const h = Math.max(root.scrollHeight, body ? body.scrollHeight : 0);
  return JSON.stringify({x: 0, y: 0, w: Math.ceil(w), h: Math.ceil(h)});
})()
"""


def _resolve_path(raw: str) -> Path:
    return Path(raw).expanduser().resolve()


def _chrome_path(explicit: str | None) -> Path | None:
    if explicit:
        path = _resolve_path(explicit)
        return path if path.is_file() else None
    if DEFAULT_CHROME.is_file():
        return DEFAULT_CHROME
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _png_size(data: bytes) -> tuple[int, int]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Chrome 返回的不是 PNG")
    return struct.unpack(">II", data[16:24])


class _WebSocket:
    """只够跟 Chrome DevTools 收发文本帧，避免再装 websocket 库。"""

    def __init__(self, url: str) -> None:
        parsed = urlparse(url)
        if parsed.scheme != "ws" or not parsed.hostname or not parsed.port:
            raise ValueError(f"无法连接 {url}")
        self._sock = socket.create_connection((parsed.hostname, parsed.port), timeout=30)
        self._buf = bytearray()
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self._sock.sendall(request.encode())
        response = self._read_headers()
        if b" 101 " not in response.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"WebSocket 握手失败: {response[:200]!r}")
        digest = hashlib.sha1(f"{key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11".encode()).digest()
        if base64.b64encode(digest) not in response:
            raise ConnectionError("WebSocket 握手校验失败")

    def _read_exact(self, size: int) -> bytes:
        while len(self._buf) < size:
            chunk = self._sock.recv(max(4096, size - len(self._buf)))
            if not chunk:
                raise ConnectionError("Chrome 调试连接已断开")
            self._buf.extend(chunk)
        data = bytes(self._buf[:size])
        del self._buf[:size]
        return data

    def _read_headers(self) -> bytes:
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("Chrome 调试连接已断开")
            self._buf.extend(chunk)
        header, _, rest = bytes(self._buf).partition(b"\r\n\r\n")
        self._buf = bytearray(rest)
        return header

    def send_text(self, text: str) -> None:
        payload = text.encode()
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack(">H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack(">Q", length))
        header.extend(mask)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self._sock.sendall(header + masked)

    def recv_text(self) -> str:
        parts: list[bytes] = []
        while True:
            first, second = self._read_exact(2)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length)
            if mask:
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
            if opcode == 0x8:
                raise ConnectionError("Chrome 关闭了调试连接")
            if opcode == 0x9:
                self._sock.sendall(bytes([0x8A, len(payload)]) + payload)
                continue
            if opcode in (0x1, 0x0):
                parts.append(payload)
                if first & 0x80:
                    return b"".join(parts).decode()
                continue
            if first & 0x80:
                return b"".join(parts).decode()

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


class _Cdp:
    def __init__(self, ws_url: str) -> None:
        self._ws = _WebSocket(ws_url)
        self._next_id = 0
        self.events: list[dict] = []

    def call(
        self,
        method: str,
        params: dict | None = None,
        session_id: str | None = None,
        timeout: float = 30,
    ) -> dict:
        self._next_id += 1
        message_id = self._next_id
        message: dict = {"id": message_id, "method": method, "params": params or {}}
        if session_id:
            message["sessionId"] = session_id
        self._ws._sock.settimeout(timeout)
        self._ws.send_text(json.dumps(message))
        deadline = time.time() + timeout
        while time.time() < deadline:
            incoming = json.loads(self._ws.recv_text())
            if incoming.get("id") != message_id:
                self.events.append(incoming)
                continue
            if "error" in incoming:
                raise RuntimeError(f"{method} 失败: {incoming['error']}")
            return incoming.get("result") or {}
        raise TimeoutError(method)

    def wait_event(self, method: str, timeout: float) -> None:
        deadline = time.time() + timeout
        self._ws._sock.settimeout(None)
        while time.time() < deadline:
            if any(event.get("method") == method for event in self.events):
                return
            # 上一帧可能已经把下一条消息读进缓冲，这时 select 会空等。
            if not self._ws._buf:
                remaining = deadline - time.time()
                ready, _, _ = select.select([self._ws._sock], [], [], remaining)
                if not ready:
                    break
            incoming = json.loads(self._ws.recv_text())
            if "id" not in incoming:
                self.events.append(incoming)
        raise TimeoutError(method)

    def close(self) -> None:
        self._ws.close()


def _debugger_url(port: int, proc: subprocess.Popen[bytes], log_path: Path) -> str:
    deadline = time.time() + 15
    url = f"http://127.0.0.1:{port}/json/version"
    while time.time() < deadline:
        if proc.poll() is not None:
            detail = log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
            raise RuntimeError(f"Chrome 启动失败\n{detail}")
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                payload = json.loads(response.read().decode())
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            time.sleep(0.2)
            continue
        ws_url = payload.get("webSocketDebuggerUrl")
        if ws_url:
            return ws_url
        time.sleep(0.2)
    raise RuntimeError("Chrome 调试端口没有起来")


def _capture(chrome: Path, html_path: Path, scale: int) -> bytes:
    port = _free_port()
    profile = Path(tempfile.mkdtemp(prefix="html-to-image-"))
    log_path = profile / "chrome.log"
    log_file = log_path.open("w", encoding="utf-8", buffering=1)
    proc = subprocess.Popen(
        [
            str(chrome),
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={profile}",
            f"--remote-debugging-port={port}",
            "about:blank",
        ],
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    cdp: _Cdp | None = None
    try:
        cdp = _Cdp(_debugger_url(port, proc, log_path))
        target = cdp.call("Target.createTarget", {"url": "about:blank"})
        attached = cdp.call(
            "Target.attachToTarget",
            {"targetId": target["targetId"], "flatten": True},
        )
        session = attached["sessionId"]
        cdp.call("Page.enable", session_id=session)
        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": 900, "deviceScaleFactor": scale, "mobile": False},
            session_id=session,
        )
        cdp.call("Page.navigate", {"url": html_path.as_uri()}, session_id=session)
        cdp.wait_event("Page.loadEventFired", timeout=20)
        time.sleep(0.3)
        measured = cdp.call(
            "Runtime.evaluate",
            {"expression": _MEASURE_JS, "returnByValue": True},
            session_id=session,
        )
        box = json.loads(measured["result"]["value"])
        if box["w"] < 1 or box["h"] < 1:
            raise RuntimeError(f"页面尺寸异常: {box}")
        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": max(1, int(box["w"] + box["x"])),
                "height": max(1, int(box["h"] + box["y"])),
                "deviceScaleFactor": scale,
                "mobile": False,
            },
            session_id=session,
        )
        time.sleep(0.2)
        shot = cdp.call(
            "Page.captureScreenshot",
            {
                "format": "png",
                "captureBeyondViewport": True,
                "fromSurface": True,
                "clip": {
                    "x": box["x"],
                    "y": box["y"],
                    "width": box["w"],
                    "height": box["h"],
                    "scale": 1,
                },
            },
            session_id=session,
            timeout=60,
        )
        return base64.b64decode(shot["data"])
    finally:
        if cdp is not None:
            cdp.close()
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        log_file.close()
        shutil.rmtree(profile, ignore_errors=True)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="把一个 HTML 文件截成 PNG。")
    parser.add_argument("html", metavar="HTML", help="输入的 .html 文件路径")
    parser.add_argument("-o", "--output", metavar="PNG", help="输出 PNG 路径，默认和 HTML 同名同目录")
    parser.add_argument("--scale", type=int, default=2, help="清晰度倍数，默认 2")
    parser.add_argument("--chrome", help="Chrome 可执行文件路径，默认用本机 Google Chrome")
    args = parser.parse_args(argv)
    if not 1 <= args.scale <= 3:
        parser.error("--scale 只能是 1、2 或 3")
    args.html = _resolve_path(args.html)
    args.output = _resolve_path(args.output) if args.output else args.html.with_suffix(".png")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    html_path: Path = args.html
    output: Path = args.output
    if not html_path.is_file():
        print(f"找不到文件: {html_path}", file=sys.stderr)
        return 1
    chrome = _chrome_path(args.chrome)
    if chrome is None:
        print("找不到 Chrome。装好 Google Chrome，或用 --chrome 指向可执行文件。", file=sys.stderr)
        return 1
    output.parent.mkdir(parents=True, exist_ok=True)
    png = _capture(chrome, html_path, args.scale)
    output.write_bytes(png)
    width, height = _png_size(png)
    print(f"Wrote {output} ({width}x{height}, {len(png)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
