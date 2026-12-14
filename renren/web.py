"""Local, origin-checked HTTP interface. No generic static or data directory serving."""
import json
import os
import re
import secrets
import stat
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from .errors import Problem


_STATIC = Path(__file__).with_name("static")
_ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/mark.svg": ("mark.svg", "image/svg+xml"),
    "/projector.svg": ("projector.svg", "image/svg+xml"),
}
_WORK = r"/api/works/([A-Za-z0-9_-]{1,128})"
_ACTION = re.compile(_WORK + r"/(pause|resume|cancel|trash|restore|purge|revise|reconfirm)")
_MEDIA = re.compile(_WORK + r"/media/(thumb|video|download|srt)")
_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "media-src 'self'; connect-src 'self'; form-action 'none'; base-uri 'none'; "
        "frame-ancestors 'none'; object-src 'none'")
_NOT_FOUND = "未找到这个页面或作品。"
_FORBIDDEN = "来源验证失败，请从本机工作室地址重新打开。"
_BAD = "请求格式有误，请刷新后重试。"


def _object(pairs):
    # Reject duplicate JSON keys at every level rather than letting the last win.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError()
    return result


def _reject(_):
    raise ValueError()


def _page(query):
    try:
        values = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
        if set(values) - {"page", "size", "trash"} or any(len(v) != 1 for v in values.values()):
            raise ValueError()
        page, size, trash = (values.get(k, [d])[0] for k, d in
                             (("page", "1"), ("size", "12"), ("trash", "0")))
        if not all(re.fullmatch("[1-9][0-9]*", val) for val in (page, size)):
            raise ValueError()
        if int(size) > 50 or trash not in {"0", "1"}:
            raise ValueError()
        return int(page), int(size), trash == "1"
    except ValueError:
        raise Problem("invalid_page", "页码必须为正整数，每页 1 至 50 部；回收站参数为 0 或 1。", 400)


def _range(value, length):
    """One inclusive range, supporting open ends and suffixes; None = unsatisfiable."""
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value)
    if not match or not any(match.groups()) or not length:
        return None
    start, end = match.groups()
    if not start:
        return (max(0, length - int(end)), length - 1) if int(end) else None
    first, last = int(start), min(length - 1, int(end)) if end else length - 1
    return (first, last) if first <= last else None


class _Server(ThreadingHTTPServer):
    daemon_threads = False  # drain active read leases before closing Studio
    request_queue_size = 32

    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(12)
        return conn, addr

    def handle_error(self, request, client_address):
        # A disconnect must not write a traceback, media path or request to stderr.
        pass


class _Handler(BaseHTTPRequestHandler):
    server_version = "Renren"
    sys_version = ""

    def log_message(self, *args):
        pass  # request paths, local IDs and payloads are private

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self._started = True
        super().end_headers()

    def _send(self, status, data, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, status, data):
        self._send(status, json.dumps(data, ensure_ascii=False, allow_nan=False).encode(),
                   "application/json; charset=utf-8")

    def send_error(self, code, message=None, explain=None):
        self.close_connection = True
        self._json(code, {"error": _BAD, "code": "invalid_request"})

    def _one(self, name):
        values = self.headers.get_all(name, [])
        if len(values) > 1:
            raise Problem("invalid_header", _BAD, 400)
        return values[0] if values else None

    def _origin(self):
        host = self._one("Host")
        if host not in self.server.hosts:
            raise Problem("bad_host", _FORBIDDEN, 403)
        expected = "http://" + host
        origin = self._one("Origin")
        source = self._one("Sec-Fetch-Site")
        ref = self._one("Referer")
        if ((origin is not None and origin != expected) or
                source not in (None, "none", "same-origin") or
                (ref is not None and not ref.startswith(expected + "/"))):
            raise Problem("bad_origin", _FORBIDDEN, 403)
        if self.command == "POST":
            token = self._one("X-CSRF-Token") or ""
            if (origin != expected or source == "none" or not token.isascii()
                    or not secrets.compare_digest(token, self.server.csrf)):
                raise Problem("csrf", "页面验证已失效，请刷新页面后重试。", 403)

    def _body(self):
        if (self._one("Transfer-Encoding") is not None or self._one("Content-Encoding") is not None
                or not re.fullmatch(r"application/json(?:\s*;\s*charset=utf-8)?",
                                    self._one("Content-Type") or "", re.I)):
            raise Problem("invalid_type", _BAD, 415)
        size = self._one("Content-Length") or ""
        if not re.fullmatch("[0-9]{1,12}", size):
            raise Problem("invalid_length", _BAD, 400)
        # Transport memory protection, not a screenplay length/scene/character limit.
        if int(size) > 32 * 1024 * 1024:
            raise Problem("large_request", "这次请求超出本机接收空间，请检查输入或释放资源后重试。", 413)
        try:
            raw = self.rfile.read(int(size))
            if len(raw) != int(size):
                raise ValueError()
            payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_reject)
            if not isinstance(payload, dict):
                raise ValueError()
            json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, RecursionError):
            raise Problem("invalid_json", _BAD, 400)
        return payload

    def _media(self, work, kind):
        with self.server.studio.media_lease(work, kind) as path:
            path = Path(path)
            if path.is_symlink() or not path.is_file():
                raise Problem("missing_media", "作品文件不可用，请查看作品状态。", 404)
            with path.open("rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise Problem("invalid_media", "作品文件不可用。", 404)
                length = info.st_size
                mime = "video/mp4"
                if kind == "thumb":
                    mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                            ".webp": "image/webp", ".png": "image/png"}.get(path.suffix.lower())
                    if not mime:
                        raise Problem("invalid_media", "无法读取封面。", 404)
                elif kind == "srt":
                    mime = "application/x-subrip; charset=utf-8"
                requested = self._one("Range")
                span = (0, length - 1) if requested is None else _range(requested, length)
                if span is None:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{length}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start, end = span
                remaining = end - start + 1
                file.seek(start)
                self.send_response(200 if requested is None else 206)
                self.send_header("Content-Type", mime)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(remaining))
                if requested is not None:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{length}")
                if kind in {"download", "srt"}:
                    ext = "mp4" if kind == "download" else "srt"
                    self.send_header("Content-Disposition", f'attachment; filename="film-{work}.{ext}"')
                self.end_headers()
                while self.command != "HEAD" and remaining > 0:
                    block = file.read(min(remaining, 128 * 1024))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
                self.wfile.flush()

    def _dispatch(self):
        self._origin()
        path, _, query = self.path.partition("?")
        if "?" in self.path and (path != "/api/works" or self.command == "POST"):
            raise Problem("invalid_query", _BAD, 400)
        service = self.server.studio
        if self.command == "POST":
            body = self._body()
            if path == "/api/estimate":
                return self._json(200, service.estimate(body))
            if path == "/api/invalidate":
                return self._json(200, service.invalidate(body) or {})
            if path == "/api/confirm":
                return self._json(200, service.confirm(body))
            if (match := _ACTION.fullmatch(path)):
                work, action = match.groups()
                if action == "purge" and body.get("confirm") is not True:
                    raise Problem("confirmation", "彻底删除前需要确认。", 400)
                return self._json(200, service.action(work, action, body))
        elif path in _ASSETS:
            name, mime = _ASSETS[path]
            return self._send(200, (_STATIC / name).read_bytes(), mime)
        elif path == "/api/info":
            info = {
                "mode": self.server.mode,
                "csrf": self.server.csrf,
                "apimart_temporary_image_upload": self.server.apimart_temporary_image_upload,
            }
            if self.server.mode == "live":
                info["video_service"] = self.server.video_service
            return self._json(200, info)
        elif path == "/api/works":
            return self._json(200, service.list_works(*_page(query)))
        elif (match := re.fullmatch(_WORK, path)):
            return self._json(200, service.detail(match.group(1)))
        elif (match := _MEDIA.fullmatch(path)):
            return self._media(*match.groups())
        raise Problem("not_found", _NOT_FOUND, 404)

    def do_GET(self):
        self._started = False
        try:
            self._dispatch()
        except (TimeoutError, ConnectionError):
            self.close_connection = True
        except Problem as exc:
            if not self._started:
                self._json(exc.status, {"error": exc.message, "code": exc.code})
        except Exception:
            if not self._started:
                self._json(500, {"error": "暂时无法完成，请检查本机服务和可用空间。", "code": "internal"})

    do_HEAD = do_GET
    do_POST = do_GET


def make_server(studio, config, port=8765):
    """Return a bound local server; caller owns startup and shutdown of Studio."""
    mode = config["mode"]
    if mode not in ("mock", "live"):
        raise ValueError("未知运行模式")
    server = _Server(("127.0.0.1", port), _Handler)
    suffix = ":" + str(server.server_port) if server.server_port != 80 else ""
    server.hosts = {"127.0.0.1" + suffix, "localhost" + suffix}
    server.csrf = secrets.token_urlsafe(32)
    server.mode = mode
    video_provider = config.get("video_provider", "apimart")
    server.video_service = "火山方舟" if video_provider == "ark" else "APIMart"
    server.apimart_temporary_image_upload = (
        mode == "live"
        and video_provider == "apimart"
        and config.get("providers", {}).get("apimart", {}).get("temporary_image_upload") is True
    )
    server.studio = studio
    return server
