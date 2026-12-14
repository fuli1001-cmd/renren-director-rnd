"""Private per-installation storage. Transactions here never enclose vendor I/O."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4
from .errors import Problem


def uid():
    return uuid4().hex


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False,
                      separators=(',', ':'), sort_keys=True)


def digest(obj):
    return hashlib.sha256(encode(obj).encode()).hexdigest()


def private_file(root, name):
    if not isinstance(name, str) or not name or '\x00' in name:
        raise Problem('bad_file', '文件记录无效，请检查作品目录。')
    p = Path(name)
    if p.is_absolute() or '..' in p.parts or '\\' in name or ':' in name:
        raise Problem('bad_file', '不能读取作品目录以外的文件。')
    candidate = root
    for part in p.parts:
        candidate /= part
        if candidate.is_symlink():
            raise Problem('bad_file', '素材不能指向链接。')
    if not candidate.is_file() or root.is_symlink() or candidate.stat().st_nlink != 1:
        raise Problem('missing_file', '找不到安全可用的本地素材，请检查文件。', 404)
    return candidate


def fingerprint(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


# Relations reference the work directly even when there's a second logical parent.
# secure_delete + rollback journal (not WAL) avoids leaving a history file on purge.
SCHEMA = """
CREATE TABLE IF NOT EXISTS installation (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS works (
 id TEXT PRIMARY KEY, created INTEGER, config TEXT NOT NULL,
 intent TEXT NOT NULL DEFAULT 'RUN', prior TEXT, epoch INTEGER NOT NULL DEFAULT 0,
 phase TEXT NOT NULL DEFAULT 'draft', block TEXT, message TEXT, progress INTEGER,
 confirmed TEXT, proposal TEXT, title TEXT, story TEXT, style TEXT, ratio TEXT,
 low_ms INTEGER, high_ms INTEGER, duration_ms INTEGER, video TEXT, thumb TEXT, srt TEXT,
 report TEXT, hashes TEXT, deleting INTEGER NOT NULL DEFAULT 0,
 trash INTEGER NOT NULL DEFAULT 0, touched INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS pages ON works(trash,created DESC,id DESC) WHERE created IS NOT NULL;
CREATE TABLE IF NOT EXISTS trial_reviews (
 work TEXT PRIMARY KEY REFERENCES works(id) ON DELETE CASCADE, route TEXT NOT NULL,
 fingerprint TEXT NOT NULL, capabilities TEXT NOT NULL, reason TEXT NOT NULL, stamp INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS drafts (
 draft TEXT PRIMARY KEY, work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 revision INTEGER NOT NULL, form TEXT, latest TEXT, parent TEXT, proposal TEXT,
 token TEXT, opened INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS estimates (
 id TEXT PRIMARY KEY, work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 draft TEXT NOT NULL, revision INTEGER NOT NULL, data TEXT NOT NULL, confirmed INTEGER,
 UNIQUE(draft,revision)
);
CREATE TABLE IF NOT EXISTS events (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 stamp INTEGER NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS versions (
 id TEXT PRIMARY KEY, work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 node TEXT NOT NULL, kind TEXT NOT NULL, identity TEXT NOT NULL, inputs TEXT NOT NULL,
 result TEXT, files TEXT, created INTEGER NOT NULL, status TEXT NOT NULL,
 confirmed TEXT, deps TEXT NOT NULL, scope TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS versions_lookup ON versions(work,node,identity);
CREATE TABLE IF NOT EXISTS heads (
 work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE, node TEXT NOT NULL,
 version TEXT NOT NULL, review INTEGER NOT NULL DEFAULT 0, deps TEXT NOT NULL,
 PRIMARY KEY(work,node)
);
CREATE TABLE IF NOT EXISTS reuse (
 work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 node TEXT NOT NULL, origin TEXT NOT NULL, deps TEXT NOT NULL, identity TEXT NOT NULL,
 PRIMARY KEY(work,node,identity)
);
CREATE TABLE IF NOT EXISTS edges (
 work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 parent TEXT NOT NULL, child TEXT NOT NULL, PRIMARY KEY(work,parent,child)
);
CREATE INDEX IF NOT EXISTS edge_child ON edges(work,child);
CREATE TABLE IF NOT EXISTS attempts (
 id TEXT PRIMARY KEY, work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 node TEXT NOT NULL, version TEXT NOT NULL, kind TEXT NOT NULL, route TEXT NOT NULL,
 bucket TEXT NOT NULL, stamp INTEGER NOT NULL, task TEXT, request TEXT, state TEXT NOT NULL,
 code TEXT, estimated TEXT, currency TEXT, usage TEXT, verified TEXT, verify_currency TEXT,
 pending INTEGER NOT NULL DEFAULT 1, counted INTEGER NOT NULL DEFAULT 1, cancel_state TEXT
);
CREATE TABLE IF NOT EXISTS image_upload_holds (
 work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 node TEXT NOT NULL, not_before INTEGER NOT NULL, PRIMARY KEY(work,node)
);
CREATE TABLE IF NOT EXISTS image_bindings (
 work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 version TEXT PRIMARY KEY, hashes TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS image_uploads (
 work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE, node TEXT NOT NULL,
 attempt TEXT PRIMARY KEY, signature TEXT NOT NULL, path TEXT NOT NULL, expires_at INTEGER NOT NULL,
 result TEXT NOT NULL, removed INTEGER NOT NULL DEFAULT 0, UNIQUE(work,path)
);
CREATE INDEX IF NOT EXISTS upload_expiry ON image_uploads(removed,expires_at);
CREATE INDEX IF NOT EXISTS attempts_work ON attempts(work,node,state);
CREATE UNIQUE INDEX IF NOT EXISTS tasks ON attempts(bucket,task) WHERE task IS NOT NULL;
CREATE TABLE IF NOT EXISTS inspections (
 work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE, node TEXT NOT NULL,
 version TEXT NOT NULL, issue TEXT NOT NULL, passed INTEGER NOT NULL,
 evidence TEXT NOT NULL, stamp INTEGER NOT NULL, PRIMARY KEY(work,node,version,issue)
);
CREATE TABLE IF NOT EXISTS problems (
 work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE, node TEXT NOT NULL,
 issue TEXT NOT NULL, best TEXT, stalled INTEGER NOT NULL DEFAULT 0, clear INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(work,node,issue)
);
CREATE TABLE IF NOT EXISTS grants (
 id TEXT PRIMARY KEY, work TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
 node TEXT NOT NULL, extra INTEGER NOT NULL, reason TEXT NOT NULL, stamp INTEGER NOT NULL
);
"""
TABLES = ('image_upload_holds','image_bindings','image_uploads','trial_reviews','drafts','estimates','events','versions','heads','reuse','edges','attempts',
          'inspections','problems','grants')


def event(db, work, kind, **info):
    db.execute('INSERT INTO events(work,stamp,kind,data) VALUES (?,?,?,?)',
               (work, time.time_ns(), kind, encode(info)))


def find(db, wid):
    row = db.execute('SELECT * FROM works WHERE id=?', (wid,)).fetchone()
    if row is None:
        raise Problem('not_found', '找不到这部作品。', 404)
    return row


class Store:
    def __init__(self, data):
        self.data = Path(data).expanduser().resolve()
        self.data.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.files = self.data / 'works'
        self.path = self.data / 'studio.sqlite3'
        self.lock = None

    def start(self):
        if self.lock:
            return
        lock = (self.data / 'studio.lock').open('a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            raise Problem('locked', '这个数据目录正在使用，请先关闭另一个服务或维护程序。') from None
        self.lock = lock
        try:
            if self.files.is_symlink() or self.path.is_symlink():
                raise Problem('unsafe_storage', '数据目录中存在不安全的链接。')
            self.files.mkdir(mode=0o700, exist_ok=True)
            with self.tx() as db:
                db.executescript(SCHEMA)
                db.execute('INSERT OR IGNORE INTO installation VALUES(1,?)',(uid(),))
                self.install_id = db.execute('SELECT id FROM installation').fetchone()[0]
            self.path.chmod(0o600)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.lock:
            self.lock.close()
            self.lock = None

    @contextlib.contextmanager
    def tx(self, write=True):
        if not self.lock:
            raise Problem('closed', '本机服务未启动。', 503)
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA secure_delete=ON')
            db.execute('PRAGMA synchronous=FULL')
            db.execute('PRAGMA temp_store=MEMORY')
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db
            db.commit()
        finally:
            db.close()



def reviewed(db, route, signature):
    caps = set()
    for row in db.execute('SELECT capabilities FROM trial_reviews WHERE route=? AND fingerprint=?',
                          (route,signature)):
        caps.update(json.loads(row[0]))
    return caps
