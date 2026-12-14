"""Private file and receipt mechanics for the narrowly scoped APIMart upload."""
import hashlib
import math
import os
from pathlib import Path
import stat
import time
from urllib.parse import urlsplit
from uuid import uuid4

from ..errors import Problem
from . import io

UPLOAD_MIB = 16 * io.MiB
RETENTION_SECONDS = 3 * 24 * 60 * 60
MIN_VALIDITY = 5 * 60
RECEIPT_LIMIT = 8 * 1024


def read_owned(root, path, maximum):
    """Open the exact relative source using nofollow and verify the opened inode."""
    if (not isinstance(path, str) or not path or "\\" in path or "\x00" in path or ":" in path):
        raise Problem("upload_source", "没有可安全访问的本作品首帧。", 409)
    p = Path(path)
    if p.is_absolute() or not p.parts or ".." in p.parts:
        raise Problem("upload_source", "首帧文件不在本作品的私有目录。", 409)
    dfd = None
    fd = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        dfd = os.open(root, flags)
        for part in p.parts[:-1]:
            child = os.open(part, flags, dir_fd=dfd)
            os.close(dfd)
            dfd = child
        fd = os.open(p.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        with os.fdopen(fd, "rb") as f:
            fd = None
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not 0 < st.st_size <= maximum:
                raise ValueError
            data = f.read(maximum + 1)
            if len(data) != st.st_size or len(data) > maximum:
                raise ValueError
            return data
    except (OSError, ValueError, AttributeError, NotImplementedError) as exc:
        raise Problem("upload_source", "首帧或链接回执不可安全读取，可能是链接、替换文件或已清理。", 409) from exc
    finally:
        if fd is not None:
            os.close(fd)
        if dfd is not None:
            os.close(dfd)


def image_part(data):
    """Validate only the uploaded bytes, then construct a single file form part."""
    try:
        fmt = io.image_type(data)
        w, h = io.picture_dimensions(data)
        if w * h > 40_000_000 or max(w, h) > 32_768:
            raise ValueError
        io._ff("ffmpeg", ["-xerror", "-f", "image2pipe", "-i", "pipe:0",
                          "-f", "null", "-"], data, 25)
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise Problem("upload_source", "上传首帧必须是可完整解码、尺寸合规的 PNG、JPEG 或 WebP。", 409) from exc
    boundary = uuid4().hex
    filename = "frame-" + uuid4().hex + (".jpg" if fmt == "jpeg" else "." + fmt)
    mime = "image/" + fmt
    header = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\""
              f"\r\nContent-Type: {mime}\r\n\r\n").encode("ascii")
    body = header + data + f"\r\n--{boundary}--\r\n".encode("ascii")
    return f"multipart/form-data; boundary={boundary}", body, mime, filename


def public_url(url, hosts):
    if not isinstance(url, str) or not 9 <= len(url) <= 4096:
        raise ValueError("invalid receipt URL")
    try:
        # DNS-check public routing, but don't fetch, echo or expose the URL.
        io.secure_target(url, set(hosts))
        # Defense in depth: only actual absolute file URLs, not a bare origin.
        if not urlsplit(url).path or urlsplit(url).path == "/":
            raise ValueError("invalid receipt URL path")
    except (io.TransportError, ValueError) as exc:
        raise ValueError("invalid public receipt URL") from exc
    return url


def safe_receipt(obj, *, image, content_type, filename, hosts, now=None):
    """Reduce APIMart's response to private link metadata and public usage."""
    now = int(time.time()) if now is None else now
    if not isinstance(obj, dict):
        raise ValueError("invalid receipt envelope")
    created, expires = obj.get("created_at"), obj.get("expires_at")
    if (obj.get("file_type") != "image" or obj.get("content_type") != content_type
            or obj.get("filename") != filename or type(obj.get("bytes")) is not int
            or obj["bytes"] != len(image) or type(obj.get("retention_days")) is not int
            or obj["retention_days"] != 3 or type(created) is not int or type(expires) is not int
            or abs(now - created) > MIN_VALIDITY or not created < expires <= created + 7*24*60*60):
        raise ValueError("inconsistent upload metadata")
    expires = min(expires, created + RETENTION_SECONDS, now + RETENTION_SECONDS)
    if expires <= now + MIN_VALIDITY:
        raise ValueError("insufficient time to retrieve uploaded file")
    url = public_url(obj.get("url"), hosts)
    usage = {"upload_bytes": len(image), "charged": False, "cost_usd": 0, "retention_days": 3}
    if "overage" in obj:
        charged = obj["overage"]
        if (not isinstance(charged, dict) or charged.get("charged") is not True
                or type(charged.get("bytes")) is not int or charged["bytes"] != len(image)
                or charged.get("retention_days") != 3):
            raise ValueError("unverifiable charge")
        for name in ("cost_usd", "price_per_gb_usd"):
            value = charged.get(name)
            if (type(value) not in (int, float) or not 0 <= value <= 10**8 or not math.isfinite(value)):
                raise ValueError("invalid charge amount")
            usage[name] = value
        usage["charged"] = True
    return url, expires, usage


def store_receipt(root, data):
    """Write the secret URL only to an atomic, durable, owner-only private file."""
    parent = root / "provider-results"
    rid = uuid4().hex
    name, temp = rid + ".upload.json", "." + rid + ".partial"
    dfd = None
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                os.mkdir(parent.name, 0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
            dfd = os.open(parent.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        finally:
            os.close(root_fd)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=dfd)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        os.fsync(dfd)
        return {"path": parent.name + "/" + name, "sha256": hashlib.sha256(data).hexdigest()}
    except (OSError, ValueError, AttributeError, NotImplementedError) as exc:
        if dfd is not None:
            for path in (temp, name):
                try:
                    os.unlink(path, dir_fd=dfd)
                except OSError:
                    pass
        raise Problem("unknown", "已提交首帧上传，但回执未可靠保存，未重传。", 502) from exc
    finally:
        if dfd is not None:
            os.close(dfd)
