#!/usr/bin/env python3
"""Mercy Control Room — a live window into Mercy, outside her.

It never changes her. It only:
  * passes what you type to the running chat daemon (same socket as _mercy_say.py),
  * streams her live tracer file (MERCY_TRACE) to the page as it is written.

Everything the page shows comes from those two places, nothing is made up.

Run (with her chat daemon already started with MERCY_TRACE set):
  MERCY_TRACE=/path/trace.jsonl python control_room/server.py
Then open http://127.0.0.1:8770
"""
from __future__ import annotations

import json
import os
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNTIME = Path(os.environ.get("MERCY_RUNTIME_DIR", os.path.expanduser("~/.local/state/mercy-chat")))
SOCK = RUNTIME / "chat.sock"
PIDFILE = RUNTIME / "chat.pid"
TRACE = os.environ.get("MERCY_TRACE") or ""
if TRACE == "1":  # tracer's own default location
    TRACE = str(RUNTIME / "trace.jsonl")
HOST = os.environ.get("MERCY_ROOM_HOST", "127.0.0.1")
PORT = int(os.environ.get("MERCY_ROOM_PORT", "8770"))

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


def daemon_request(payload: dict, timeout: float = 120.0) -> dict:
    if not SOCK.exists():
        return {"ok": False, "error": f"Mercy's chat daemon is not running (no {SOCK})"}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(SOCK))
        s.sendall((json.dumps(payload) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.decode() or "{}")
    except Exception as exc:  # report it as-is; the page shows it in red
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        s.close()


def daemon_alive() -> dict:
    pid = None
    try:
        pid = int(PIDFILE.read_text().strip())
        os.kill(pid, 0)
        alive = True
    except Exception:
        alive = False
    return {"alive": alive and SOCK.exists(), "pid": pid, "socket": str(SOCK)}


def last_boot_offset(path: str) -> int:
    """Byte offset of the most recent 'boot' line, so the page starts at her current run."""
    offset = 0
    pos = 0
    with open(path, "rb") as fh:
        for line in fh:
            if line.startswith(b'{"kind": "boot"'):
                offset = pos
            pos += len(line)
    return offset


class Handler(BaseHTTPRequestHandler):
    server_version = "MercyControlRoom/1"

    def log_message(self, fmt, *args):  # keep the terminal readable
        if "/events" not in (args[0] if args else ""):
            super().log_message(fmt, *args)

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in STATIC:
            name, ctype = STATIC[path]
            body = (HERE / name).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/status":
            info = daemon_alive()
            info["trace"] = TRACE or None
            info["trace_exists"] = bool(TRACE) and os.path.exists(TRACE)
            return self._json(info)
        if path == "/poll":
            return self._json(daemon_request({"type": "poll", "user_id": "matthew"}, timeout=10))
        if path == "/events":
            return self._events()
        self.send_error(404)

    def do_POST(self):
        if self.path != "/say":
            return self.send_error(404)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self._json({"ok": False, "error": "bad request"}, 400)
        text = (data.get("text") or "").strip()
        if not text:
            return self._json({"ok": False, "error": "nothing to say"}, 400)
        return self._json(daemon_request({"text": text, "user_id": "matthew"}))

    def _events(self):
        """Server-sent events: every line her tracer writes, as it is written."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        def send(obj):
            self.wfile.write(b"data: " + json.dumps(obj).encode() + b"\n\n")
            self.wfile.flush()

        if not TRACE:
            send({"kind": "room_error", "error": "MERCY_TRACE is not set, so there is no live trace to show."})
            return
        try:
            while not os.path.exists(TRACE):
                send({"kind": "room_wait", "note": f"waiting for {TRACE}"})
                time.sleep(2)
            fh = open(TRACE, "rb")
            fh.seek(last_boot_offset(TRACE))
            send({"kind": "room_hello", "trace": TRACE})
            pending = b""
            idle = 0.0
            while True:
                chunk = fh.readline()
                if chunk:
                    pending += chunk
                    if pending.endswith(b"\n"):
                        try:
                            send(json.loads(pending))
                        except json.JSONDecodeError:
                            pass
                        pending = b""
                    idle = 0.0
                    continue
                time.sleep(0.1)
                idle += 0.1
                if idle >= 15:  # keep the connection open
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    idle = 0.0
                # her tracer file was replaced (new run): start over at the top
                try:
                    if os.stat(TRACE).st_size < fh.tell():
                        fh.close()
                        fh = open(TRACE, "rb")
                except FileNotFoundError:
                    pass
        except (BrokenPipeError, ConnectionResetError):
            return


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print(f"Mercy Control Room: http://{HOST}:{PORT}")
    print(f"  chat daemon socket: {SOCK}")
    print(f"  live trace: {TRACE or '(MERCY_TRACE not set)'}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
