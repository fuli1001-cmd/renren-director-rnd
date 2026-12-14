"""Admission control; waiting never consumes a submission attempt."""
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import os
import shutil
import threading
import time
from .errors import Problem


@dataclass
class Lane:
    capacity: int = 1
    successes: int = 0
    waiting_until: float = 0.
    strikes: int = 0


def pressure(directory):
    """Measure host pressure, not fixed story/scene/shot limits."""
    if shutil.disk_usage(directory).free < (128 << 20):
        raise Problem('disk', '保存空间不足，请清理磁盘后继续。')
    cpu = os.cpu_count() or 1
    try:
        busy = os.getloadavg()[0] > cpu * .9
    except (AttributeError, OSError):
        busy = False
    try:
        mem = Path('/proc/meminfo').read_text().split('MemAvailable:')[1].split()[0]
        if int(mem) < 120 * 1024:
            raise Problem('memory', '可用内存过少，请关闭部分应用后继续。')
        busy |= int(mem) < 900 * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        busy |= float(Path('/proc/pressure/io').read_text().split('avg10=')[1].split()[0]) >= 10
    except (OSError, ValueError, IndexError):
        pass
    return bool(busy)


class Governor:
    """Keep each service's unresolved remote tasks counted across process restarts."""
    def __init__(self, root):
        self.root = root
        self.cv = threading.Condition()
        self.lanes = {}
        self.active = Counter()
        self.reserved = {}
        self.local_limit = max(1, min(4, (os.cpu_count() or 2)//2))
        self.local_load = lambda: pressure(root)

    def reserve(self, task, bucket):
        with self.cv:
            self.reserved[task] = bucket
            self.cv.notify_all()

    def release(self, task):
        with self.cv:
            self.reserved.pop(task, None)
            self.cv.notify_all()

    def feedback(self, bucket, code=None):
        with self.cv:
            lane = self.lanes.setdefault(bucket, Lane())
            if code in {'rate_limit', 'rate_limited', 'throttled', '429', 'busy','overloaded'}:
                lane.capacity = max(1, lane.capacity//2)
                lane.strikes = min(6, lane.strikes + 1)
                lane.waiting_until = time.monotonic() + 2 ** lane.strikes
                lane.successes = 0
            elif code is None:
                lane.successes += 1
                if lane.successes >= 2 and lane.waiting_until <= time.monotonic():
                    lane.capacity = min(4, lane.capacity + 1)
                    lane.successes = lane.strikes = 0
            else:
                lane.successes = 0
            self.cv.notify_all()

    @contextmanager
    def slot(self, bucket, check, *, remote=False):
        if not remote:
            bucket = 'local'
        started = time.monotonic()
        while True:
            check()
            busy = self.local_load() if not remote else False
            with self.cv:
                lane = self.lanes.setdefault(bucket, Lane())
                capacity = lane.capacity if remote else (1 if busy else self.local_limit)
                held = sum(x == bucket for x in self.reserved.values())
                running = self.active[bucket]
                if running + held < capacity and lane.waiting_until <= time.monotonic():
                    self.active[bucket] += 1
                    break
                if remote and held and not running and time.monotonic() - started > 60:
                    raise Problem('quota_wait', '服务还有任务未完成，请核对在途任务后继续。')
                self.cv.wait(.15)
        try:
            check()
            yield {'bucket': bucket, 'limit': capacity, 'inflight': running + held + 1,
                   'pressure': busy}
        finally:
            with self.cv:
                self.active[bucket] -= 1
                self.cv.notify_all()
