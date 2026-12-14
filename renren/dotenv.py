"""Load live provider credentials as literal values, never as shell code."""
import os
from pathlib import Path
import re
import stat

from .errors import Problem

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DEFAULT_KEYS = {
    "OPENAI_API_KEY", "ARK_API_KEY", "APIMART_API_KEY", "DOUBAO_ASR_API_KEY", "DOUBAO_TTS_API_KEY",
}
_LIMIT = 65536


def load_for_startup(config, config_path=None, env_file=None):
    if config.get("mode") != "live":
        return
    allowed = _DEFAULT_KEYS | {s["key_env"] for s in config.get("providers", {}).values()}
    if env_file is None:
        if config_path is None:
            return
        path = Path(config_path).expanduser().parent / ".env"
    else:
        path = Path(env_file).expanduser()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        if env_file is None:
            return  # An operator can still supply credentials from the environment.
        raise Problem("dotenv", "\u627e\u4e0d\u5230\u6307\u5b9a\u7684 .env \u6587\u4ef6\u3002", 400) from exc
    except OSError as exc:
        raise Problem("dotenv", "\u65e0\u6cd5\u8bfb\u53d6\u79c1\u6709 .env \u6587\u4ef6\u3002", 400) from exc
    try:
        with os.fdopen(fd, "rb") as f:
            entry = os.fstat(f.fileno())
            if (not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.getuid()
                    or entry.st_mode & (stat.S_IRWXG | stat.S_IRWXO)):
                raise ValueError
            raw = f.read(_LIMIT + 1)
        if len(raw) > _LIMIT or b"\x00" in raw:
            raise ValueError
        result = {}
        for line in raw.decode("utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            k, sep, v = line.partition("=")
            k, v = k.strip(), v.strip()
            if not sep or not _NAME.fullmatch(k) or k not in allowed or k in result:
                raise ValueError
            if len(v) >= 2 and v[0] in (chr(34), chr(39)) and v[-1] == v[0]:
                v = v[1:-1]
            if not v or any(not 33 <= ord(c) <= 126 for c in v):
                raise ValueError
            result[k] = v
    except (OSError, UnicodeError, ValueError) as exc:
        raise Problem("dotenv", "\u8bf7\u68c0\u67e5 .env \u7684\u6743\u9650\uff08\u4ec5\u5f53\u524d\u7528\u6237\u53ef\u8bfb\uff09\u548c KEY=value \u683c\u5f0f\u3002", 400) from exc
    for key, value in result.items():
        os.environ.setdefault(key, value)
