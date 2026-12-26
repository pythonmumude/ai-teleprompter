#!/usr/bin/env python3
"""HTTP 服务：网页、稿件、状态。

路由：
    GET  /                        提词页
    GET  /api/state               当前状态快照（排查用）
    GET  /api/config              前端需要的配置子集
    POST /api/script              设置稿件（body 是纯文本）
    POST /api/session/reset       回到某句开头（?clause=N）
    POST /api/session/end         收工，flush 最后一块音频
"""
from __future__ import annotations

import json
import mimetypes
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import protocol as P

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web")

_ALLOWED_EXT = {".html", ".js", ".css", ".png", ".jpg", ".jpeg", ".webp",
                ".svg", ".json", ".ico", ".woff2", ".mjs", ".map"}

MAX_BODY = 8 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "aiteleprompter"

    def log_message(self, *args) -> None:  # noqa: D102
        pass

    def do_GET(self) -> None:  # noqa: N802
        try:
            self._route_get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self) -> None:  # noqa: N802
        try:
            self._route_post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def _route_get(self) -> None:
        path, query = self._split()
        sess = self.server.sess  # type: ignore[attr-defined]

        if path == "/api/state":
            return self._json(200, sess.snap.as_dict())
        if path == "/api/config":
            return self._json(200, self._public_config(sess))
        if path in ("/", "/index.html"):
            return self._file(os.path.join(WEB_DIR, "index.html"))
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        return self._file(os.path.join(WEB_DIR, path.lstrip("/")))

    def _route_post(self) -> None:
        path, query = self._split()
        sess = self.server.sess  # type: ignore[attr-defined]
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            return self._json(413, {"error": f"body 过大 {n}"})
        body = self.rfile.read(n) if n else b""

        if path == "/api/script":
            text = body.decode("utf-8", errors="replace")
            if sess.script_locked:
                return self._json(409, {"error": "稿件由文件锁定，不接受网页覆盖"})
            info = sess.set_script(text)
            sess.broadcast(P.script_ack(info["text"], info["chars"], info["clauses"]))
            return self._json(200, {"ok": True, "chars": info["chars"],
                                    "clauses": len(info["clauses"]),
                                    "clauseList": info["clauses"]})

        if path == "/api/session/reset":
            clause = int(query.get("clause", ["0"])[0])
            msg = sess.reset_position(clause)
            if msg is None:
                return self._json(409, {"error": "还没有稿件"})
            sess.broadcast(msg)
            return self._json(200, {"ok": True, "clause": clause})

        if path == "/api/session/end":
            sess.end_utterance()
            return self._json(200, {"ok": True})

        return self._json(404, {"error": "not found"})

    # ---------------- 工具 ----------------

    def _split(self) -> tuple[str, dict]:
        from urllib.parse import parse_qs, urlparse
        u = urlparse(self.path)
        return u.path, parse_qs(u.query)

    def _public_config(self, sess) -> dict:
        c = sess.cfg
        p = c.get("prompt", {})
        a = c.get("audio", {})
        return {
            "prompt": {
                "maxLeadChars": p.get("max_lead_chars", 6),
                "maxLeadMs": p.get("max_lead_ms", 620),
                "anchorFraction": p.get("anchor_fraction", 0.37),
                "extrapolateAlpha": p.get("extrapolate_alpha", 0.45),
                "velocityWindowMs": p.get("velocity_window_ms", 1500),
                "minCharsPerSec": p.get("min_chars_per_sec", 1.0),
                "maxCharsPerSec": p.get("max_chars_per_sec", 12.0),
                "topInsetPx": p.get("top_inset_px", 0),
            },
            "audio": {
                "frameMs": a.get("frame_ms", 100),
                "chunkMs": a.get("chunk_ms", 100),
                "gateDb": a.get("gate_db", -45),
                "gateMarginDb": a.get("gate_margin_db", 9),
                "gateFloorMinDb": a.get("gate_floor_min_db", -50),
                "gateFloorMaxDb": a.get("gate_floor_max_db", -32),
                "stopFrames": a.get("stop_frames", 3),
                "resumeFrames": a.get("resume_frames", 2),
            },
            "wsPort": c.get("ws", {}).get("port", 8900),
            "wsPortPublic": c.get("ws", {}).get("public_port", 443),
            "httpPortPublic": c.get("http", {}).get("public_port", 443),
            "asrProvider": c.get("asr", {}).get("provider", "aliyun"),
        }

    def _json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _text(self, code: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _file(self, abspath: str, download: bool = False) -> None:
        root = os.path.realpath(WEB_DIR) if not download else None
        real = os.path.realpath(abspath)
        if root is not None and not real.startswith(root + os.sep) and real != root:
            return self._text(403, "forbidden")
        if not os.path.isfile(real):
            return self._text(404, "not found")
        if root is not None and os.path.splitext(real)[1].lower() not in _ALLOWED_EXT:
            return self._text(403, "type not allowed")

        ctype = mimetypes.guess_type(real)[0] or "application/octet-stream"
        size = os.path.getsize(real)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-cache")
        if download:
            self.send_header("Content-Disposition",
                             f'attachment; filename="{os.path.basename(real)}"')
        self.end_headers()
        with open(real, "rb") as fh:
            while True:
                blk = fh.read(1 << 20)
                if not blk:
                    break
                try:
                    self.wfile.write(blk)
                except (BrokenPipeError, ConnectionResetError):
                    return


class WebServer:
    def __init__(self, sess, host: str = "127.0.0.1", port: int = 8899,
                 verbose: bool = True) -> None:
        self.sess = sess
        self.host, self.port, self.verbose = host, port, verbose
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    def start(self) -> bool:
        try:
            httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        except OSError as exc:
            print(f"✗ HTTP 服务起不来（{self.host}:{self.port}）：{exc}")
            return False
        httpd.daemon_threads = True
        httpd.sess = self.sess  # type: ignore[attr-defined]
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever,
                                        kwargs={"poll_interval": 0.5},
                                        daemon=True, name="http")
        self._thread.start()
        if self.verbose:
            print(f"  网页服务 {self.url}")
        return True

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
