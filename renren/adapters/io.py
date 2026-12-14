"""Bounded, no-retry HTTP and private media I/O."""
import base64
from contextlib import nullcontext
from decimal import Decimal, InvalidOperation
import binascii
import hashlib
import http.client
import ipaddress
import json
import os
import re
from pathlib import Path
import socket
import ssl
import subprocess
from time import monotonic
from urllib.parse import parse_qsl, urlsplit
import uuid

from ..errors import Problem

MiB = 1024 * 1024


class TransportError(Exception):
    """A response was not safely returned; no assumptions about acceptance."""


class ConnectError(TransportError):
    """The request never crossed the application-send boundary."""


def transient_connection(exc):
    """Never retry a blocked destination, invalid URL or untrusted certificate."""
    while exc is not None:
        if isinstance(exc, (ValueError, TypeError, ssl.SSLCertVerificationError)):
            return False
        exc = exc.__cause__
    return True


def secure_target(url, hosts):
    """Validate and resolve once; connect to the exact checked public address."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (
            any(ord(c) < 33 or c == "\\" for c in url)
            or parts.scheme != "https" or host not in hosts
            or parts.username is not None or parts.password is not None
            or parts.port not in (443, None) or parts.fragment
        ):
            raise ValueError
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if not addresses:
            raise ValueError
        for _, _, _, _, addr in addresses:
            ip = ipaddress.ip_address(addr[0])
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                raise ValueError
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                raise ValueError
        return parts, addresses[0]
    except (ValueError, TypeError, OSError) as exc:
        raise TransportError("invalid or unreachable HTTPS target") from exc


def connect_address(address, timeout):
    family, kind, proto, _, addr = address
    sock = socket.socket(family, kind, proto)
    try:
        sock.settimeout(timeout)
        sock.connect(addr)
        return sock
    except BaseException:
        sock.close()
        raise


def secure_socket(url, hosts, timeout):
    parts, addr = secure_target(url, hosts)
    return parts, connect_address(addr, timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, hostname, addr, timeout):
        super().__init__(hostname, port=443, timeout=timeout,
                         context=ssl.create_default_context())
        self.addr = addr

    def connect(self):
        sock = connect_address(self.addr, self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


_OPENAI_HOST = "api.openai.com"
OPENAI_RESPONSE_ID = re.compile(r"resp_[A-Za-z0-9_-]{1,195}\Z")
_OPENAI_PROXY_TARGETS = {
    "https://api.openai.com/v1/responses",
    "https://api.openai.com/v1/images/generations",
    "https://api.openai.com/v1/images/edits",
}
ARK_TASK_HOST = "ark.cn-beijing.volces.com"
ARK_TASK_PATH = "/api/v3/contents/generations/tasks"
ARK_RESULT_HOSTS = frozenset({
    "ark-content-generation-cn-beijing.tos-cn-beijing.volces.com",
    "ark-acg-cn-beijing.tos-cn-beijing.volces.com",
})
_ARK_QUERY_PATH = re.compile(re.escape(ARK_TASK_PATH) + r"/[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,199}\Z")
_TOS_SIGNATURE = re.compile(r"[0-9a-fA-F]{64}\Z")
_APIMART_TASK_HOST = "api.apimart.ai"
_APIMART_TASK_ROUTE = re.compile(r"/v1/tasks/[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,199}\Z")
APIMART_RESULT_HOSTS = frozenset({"getapib.org"})

_LOOPBACK_HTTP_PROXY = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})\Z")
_CONNECT_OK = re.compile(rb"HTTP/1\.[01] 200(?: [^\r\n]*)?\Z")


def loopback_http_proxy_port(value):
    """Only a literal IPv4 loopback HTTP proxy, not arbitrary proxy URL syntax."""
    pattern = _LOOPBACK_HTTP_PROXY.fullmatch(value) if isinstance(value,str) else None
    if pattern and int(pattern.group(1)) <= 65535:
        return int(pattern.group(1))
    raise ValueError("invalid local HTTP proxy")


def _proxy_destination(method, url, hosts, headers, body):
    """Return only an explicitly permitted provider target; never route arbitrary URLs."""
    if (not isinstance(url,str) or len(url) > 16384 or not url.startswith("https://")
            or any(not 33 <= ord(c) <= 126 or c == "\\" for c in url)):
        raise ValueError("invalid local proxy destination")
    parts = urlsplit(url)
    host = parts.hostname
    if (host is None or host not in hosts or parts.netloc not in (host, host + ":443")
            or "#" in url or parts.username is not None or parts.password is not None):
        raise ValueError("invalid local proxy authority")
    if method == "POST" and url in _OPENAI_PROXY_TARGETS:
        return parts
    if (method == "GET" and body is None and host == _OPENAI_HOST and "?" not in url
            and parts.path.startswith("/v1/responses/")
            and OPENAI_RESPONSE_ID.fullmatch(parts.path.removeprefix("/v1/responses/"))):
        return parts
    if host == ARK_TASK_HOST and "?" not in url:
        if ((method == "POST" and parts.path == ARK_TASK_PATH) or
                (method == "GET" and body is None and _ARK_QUERY_PATH.fullmatch(parts.path))):
            return parts
    if (host in ARK_RESULT_HOSTS and method == "GET" and not headers and body is None
            and parts.path not in ("", "/") and not parts.path.startswith("//")
            and parts.query):
        q = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=64)
        signatures = [v for k,v in q if k == "X-Tos-Signature"]
        algorithms = [v for k,v in q if k == "X-Tos-Algorithm"]
        if len(signatures) == 1 and _TOS_SIGNATURE.fullmatch(signatures[0]) and algorithms == ["TOS4-HMAC-SHA256"]:
            return parts
    if host == _APIMART_TASK_HOST and "?" not in url:
        if ((method == "POST" and parts.path == "/v1/videos/generations")
                or (method == "GET" and body is None and _APIMART_TASK_ROUTE.fullmatch(parts.path))):
            return parts
    if (host in APIMART_RESULT_HOSTS and method == "GET" and not headers and body is None
            and parts.path not in ("", "/") and not parts.path.startswith("//")):
        return parts
    raise ValueError("unsupported local proxy destination")


class _ProviderTunnel(http.client.HTTPSConnection):
    def __init__(self, host, port, timeout):
        super().__init__(host, port=443, timeout=timeout,
                         context=ssl.create_default_context())
        self.proxy_port = port

    def connect(self):
        # The proxy socket is a fixed loopback address, without DNS, redirects
        # or environment settings. Upstream SNI names the validated provider host.
        address = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                   ("127.0.0.1", self.proxy_port))
        sock = connect_address(address, self.timeout)
        try:
            # Deliberately exclude API authorization and application headers
            # from the unencrypted CONNECT exchange.
            authority = (self.host + ":443").encode("ascii")
            sock.sendall(b"CONNECT " + authority + b" HTTP/1.1\r\nHost: " + authority + b"\r\n\r\n")
            raw = bytearray()
            bound = monotonic() + self.timeout
            while not raw.endswith(b"\r\n\r\n"):
                remaining = bound - monotonic()
                if len(raw) >= 8192 or remaining <= 0:
                    raise OSError("local proxy CONNECT response exceeded bounds")
                sock.settimeout(remaining)
                byte = sock.recv(1)
                if not byte:
                    raise OSError("local proxy closed CONNECT")
                raw.extend(byte)
            code = bytes(raw).split(b"\r\n",1)[0]
            if _CONNECT_OK.fullmatch(code) is None:
                raise OSError("local proxy denied CONNECT")
            sock.settimeout(self.timeout)
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def send_scope(before_send, **kwargs):
    if before_send is None:
        return nullcontext()
    scope = before_send(**kwargs)
    return nullcontext() if scope is None else scope


class HttpTransport:
    def __init__(self, timeout=30):
        self.timeout = timeout

    def connection(self, url, hosts):
        parts, addr = secure_target(url, hosts)
        return _PinnedHTTPS(parts.hostname, addr, self.timeout), parts

    def request(self, method, url, hosts, headers=None, body=None, *,
                maximum=16 * MiB, before_send=None, http_proxy=None):
        conn = None
        try:
            try:
                if http_proxy is None:
                    conn, parts = self.connection(url, hosts)
                else:
                    parts = _proxy_destination(method, url, hosts, headers, body)
                    conn = _ProviderTunnel(parts.hostname, loopback_http_proxy_port(http_proxy),
                                           self.timeout)
                conn.connect()
            except (TransportError, OSError, ValueError, http.client.HTTPException) as exc:
                # DNS, TCP and TLS are completed before entering the guarded
                # application request send. No HTTP request has started here.
                raise ConnectError("HTTPS connection setup failed before request") from exc
            target = parts.path or "/"
            if parts.query:
                target += "?" + parts.query
            with send_scope(before_send):
                try:
                    conn.request(method, target, body=body, headers=headers or {})
                except (OSError, ValueError, http.client.HTTPException) as exc:
                    raise TransportError("request transmission failed") from exc
            try:
                with conn.getresponse() as response:
                    try:
                        declared = response.headers.get("Content-Length")
                        if declared and int(declared) > maximum:
                            raise TransportError("response too large")
                        data = response.read(maximum + 1)
                        # Bounded reads don't detect truncated Content-Length automatically.
                        if len(data) > maximum or (declared and len(data) != int(declared)):
                            raise TransportError("invalid response length")
                    except (TransportError, OSError, ValueError, http.client.HTTPException):
                        # Losing an error body must not turn a known HTTP rejection
                        # (auth, quota, refusal) into an ambiguous paid submission.
                        if not 300 <= response.status < 500:
                            raise
                        data = b""
                    return response.status, dict(response.headers), data
            except (OSError, ValueError, http.client.HTTPException) as exc:
                raise TransportError("response unavailable") from exc
        finally:
            if conn:
                conn.close()


def decode_json(data):
    return json.loads(data.decode("utf-8"), parse_constant=_not_json_number)


def _not_json_number(value):
    raise ValueError("non-finite number")


def encode_json(obj):
    try:
        return json.dumps(obj, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise Problem("invalid_provider_input", "模型输入不是有效的 JSON。", 400) from exc


def read_private(root, path, maximum):
    try:
        if not isinstance(path, str) or "\\" in path or "\x00" in path:
            raise ValueError
        rel = Path(path)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise ValueError
        base = root.resolve(strict=True)
        target = base
        for component in rel.parts:
            target /= component
            if target.is_symlink():
                raise ValueError
        if not target.is_file():
            raise ValueError
        with target.open("rb") as f:
            data = f.read(maximum + 1)
        if not data or len(data) > maximum:
            raise ValueError
        return data
    except (ValueError, OSError) as exc:
        raise Problem("invalid_provider_input", "引用素材不在本作品目录内、无法读取或大小不符。", 400) from exc


def image_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    raise ValueError("invalid image")


def image_url(data):
    fmt = image_type(data)
    return f"data:image/{fmt};base64," + base64.b64encode(data).decode("ascii")


def b64_bytes(value, size):
    if not isinstance(value, str) or len(value) > (size + 2) // 3 * 4:
        raise ValueError("invalid byte length")
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid Base64") from exc
    if not data or len(data) > size:
        raise ValueError("invalid data")
    return data


def image_multipart(model, prompt, size, image_data):
    boundary = uuid.uuid4().hex
    mode = image_type(image_data)
    head = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{model}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"prompt\"\r\n\r\n{prompt}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"size\"\r\n\r\n{size}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"source.{mode}\""
        f"\r\nContent-Type: image/{mode}\r\n\r\n"
    ).encode("utf-8")
    data = head + image_data + f"\r\n--{boundary}--\r\n".encode("ascii")
    return f"multipart/form-data; boundary={boundary}", data


def _store(root, data, ext):
    try:
        root = root.resolve(strict=True)
        parent = root / "provider-results"
        parent.mkdir(mode=0o700, exist_ok=True)
        if parent.is_symlink() or not parent.is_dir():
            raise OSError
        final = parent / (uuid.uuid4().hex + "." + ext)
        fd = os.open(final, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            final.unlink(missing_ok=True)
            raise
        return {"path": final.relative_to(root).as_posix(),
                "sha256": hashlib.sha256(data).hexdigest()}
    except OSError as exc:
        raise Problem("provider_artifact_storage", "供应商已返回结果，但本机未能保存文件。", 503) from exc


def _ff(binary, arguments, data, timeout):
    try:
        return subprocess.run([binary, "-v", "error", "-protocol_whitelist", "pipe", *arguments],
                              input=data, capture_output=True, check=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("local media decode failed") from exc


def decode_check_image(data):
    fmt = image_type(data)
    _ff("ffmpeg", ["-xerror", "-f", "image2pipe", "-i", "pipe:0", "-frames:v", "1",
                   "-f", "null", "-"], data, 15)
    return fmt


def picture_dimensions(data):
    image_type(data)
    meta = decode_json(_ff("ffprobe", ["-f","image2pipe","-show_entries",
                       "stream=width,height","-of","json","pipe:0"],data,15))
    dim = meta["streams"][0]
    w,h = dim["width"],dim["height"]
    if type(w) is not int or type(h) is not int or min(w,h) <= 0:
        raise ValueError("invalid picture dimensions")
    return w,h


def save_image(root, data):
    return _store(root, data, decode_check_image(data))


def video_metadata(data):
    if data[4:8] != b"ftyp":
        raise ValueError("invalid MP4")
    meta = decode_json(_ff("ffprobe", ["-f", "mov", "-show_entries",
                                     "stream=codec_type,width,height,duration",
                                     "-of", "json", "pipe:0"], data, 20))
    return meta["streams"]


def save_video(root, data):
    videos = [s for s in video_metadata(data) if s["codec_type"] == "video"]
    if not videos or not videos[0].get("width") or not videos[0].get("height"):
        raise ValueError("missing video")
    return _store(root, data, "mp4")


def save_tts(root, data):
    _ff("ffmpeg", ["-xerror", "-f", "mp3", "-i", "pipe:0", "-f", "null", "-"],
        data, 25)
    return _store(root, data, "mp3")


def reference_duration(data, kind):
    """Inspect local bytes behind a published reference, not inferred extension."""
    if data[4:8] == b"ftyp":
        fmt = "mov"
    elif kind == "audio" and data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        fmt = "wav"
    elif kind == "audio" and (data.startswith(b"ID3") or
                              (len(data) > 2 and data[0] == 255 and data[1] & 224 == 224)):
        fmt = "mp3"
    elif kind == "audio" and data.startswith(b"OggS"):
        fmt = "ogg"
    else:
        raise ValueError("unsupported multimodal reference format")
    if kind == "audio":
        # Many WAV/MP3 files don't expose duration to ffprobe on pipe input.
        # Decode at most 20s to canonical PCM; any clip reaching that bound
        # already exceeds both the 15s video reference and 5s trial limits.
        samples = _ff("ffmpeg", ["-xerror","-f",fmt,"-i","pipe:0","-map","0:a:0",
            "-vn","-ac","1","-ar","16000","-t","20","-f","s16le","pipe:1"],data,25)
        if not samples or len(samples) % 2:
            raise ValueError("invalid audio reference")
        return Decimal(len(samples)) / 32000, None, None
    measured = decode_json(_ff("ffprobe", ["-f", fmt, "-show_entries",
            "format=duration:stream=codec_type,width,height,duration", "-of", "json", "pipe:0"],
            data, 20))
    for stream in measured.get("streams", []):
        if stream.get("codec_type") != kind:
            continue
        for value in (stream.get("duration"), measured.get("format", {}).get("duration")):
            try:
                duration = Decimal(value)
                if duration.is_finite() and duration > 0:
                    return duration, stream.get("width"), stream.get("height")
            except (InvalidOperation, TypeError, ValueError):
                continue
    raise ValueError("reference timing unavailable")


def pcm16_mono(data):
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        fmt = "wav"
    elif data[4:8] == b"ftyp":
        fmt = "mov"
    else:
        raise ValueError("unsupported local audio; WAV or MP4 required")
    pcm = _ff("ffmpeg", ["-xerror", "-f", fmt, "-i", "pipe:0",
                         "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
                         "-t", "300", "-f", "s16le", "pipe:1"], data, 45)
    if not pcm or len(pcm) % 2 or len(pcm) >= 300 * 32000:
        raise ValueError("empty or oversized audio")
    return pcm
