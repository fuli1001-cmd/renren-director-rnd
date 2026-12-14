"""Release-path tests. Exercises the shipped CLI, HTTP, DB, and FFmpeg without model keys."""

from __future__ import annotations

import concurrent.futures
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid


PROJECT = Path(__file__).resolve().parents[1]
SHORT_STORY = (
    "修表铺关门前，学徒正要给来历不明的怀表上弦。"
    "突然身后的灯熄灭，发条滑落桌面。"
    "她放下怀表，伸手握住门把又停住，画面在她松开门把那一刻切黑。"
    "不交代怀表的主人。全片没有对白或旁白。"
)


class RunningApp:
    """A genuine local preview instance, isolated from the user's workspace/config."""

    def __init__(self, scratch: Path):
        self.scratch = scratch
        self.data = scratch / "app-data"
        self.process: subprocess.Popen | None = None
        self.command = ["-m", "renren", "--data", str(self.data), "--port", "0"]
        self.log = scratch / "startup.log"

    def start(self):
        # Do not inherit account-specific provider keys, config, or HOME data.
        env = dict(os.environ)
        for name in tuple(env):
            if any(part in name.upper() for part in (
                "API_KEY", "API_TOKEN", "AUTH_TOKEN", "SECRET", "PASSWORD"
            )) or name.startswith(("RENREN_", "OPENAI_", "ARK_", "APIMART_", "VOLC_")):
                del env[name]
        cache = self.scratch / "cache"
        cache.mkdir(exist_ok=True)
        env["XDG_CACHE_HOME"] = str(cache)
        with self.log.open("wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, *self.command],
                cwd=PROJECT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                env=env,
            )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                break
            match = re.search(r"http://127\.0\.0\.1:(\d+)/", self.log.read_text(errors="replace"))
            if match is None:
                time.sleep(0.05)
                continue
            self.port = int(match.group(1))
            self.origin = f"http://127.0.0.1:{self.port}"
            try:
                status, info = self.get_json("/api/info")
            except OSError:
                time.sleep(0.05)
                continue
            if status == 200 and info["mode"] == "mock" and info["csrf"]:
                self.csrf = info["csrf"]
                return
            break
        self.close()
        raise AssertionError(f"无法启动隔离模拟实例：{self.log.read_text(errors='replace')[-3000:]}")

    def close(self):
        if self.process is None:
            return
        proc, self.process = self.process, None
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=4)

    def call(self, method, path, obj=None, *, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=25)
        try:
            req_headers = dict(headers or {})
            body = None
            if obj is not None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/json")
            connection.request(method, path, body, req_headers)
            resp = connection.getresponse()
            return resp.status, dict((k.lower(), v) for k, v in resp.getheaders()), resp.read()
        finally:
            connection.close()

    def get_json(self, path, *, headers=None):
        status, _, body = self.call("GET", path, headers=headers)
        return status, json.loads(body)

    def post(self, path, obj, *, headers=None):
        req_headers = {"Origin": self.origin, "X-CSRF-Token": self.csrf}
        req_headers.update(headers or {})
        status, _, body = self.call("POST", path, obj, headers=req_headers)
        return status, json.loads(body)

    def works(self, *, size=12, trash=False, page=1):
        return self.get_json(f"/api/works?page={page}&size={size}&trash={int(trash)}")

    def wait_for(self, work_id, predicate, *, trash=False, timeout=100):
        deadline = time.monotonic() + timeout
        card = None
        while time.monotonic() < deadline:
            status, body = self.works(trash=trash)
            if status != 200:
                raise AssertionError(body)
            card = next((item for item in body["items"] if item["id"] == work_id), None)
            if predicate(card):
                return card
            if card and card["state"] in ("failed", "blocked") and not trash:
                raise AssertionError(f"制作受阻：{self.get_json(f'/api/works/{work_id}')}")
            time.sleep(0.15)
        raise AssertionError(f"等候作品状态超时：{card}")


class HttpLifecycle(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="renren-integration-")
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)
        self.app = RunningApp(self.scratch)
        self.addCleanup(self.app.close)
        self.app.start()

    def draft(self, **overrides):
        form = {"story": SHORT_STORY, "title": "", "style": "自动", "ratio": "9:16"}
        form.update(overrides)
        return {"draft": str(uuid.uuid4()), "revision": 0, "form": form}

    def estimate(self, draft):
        status, body = self.app.post("/api/estimate", draft)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["revision"], draft["revision"])
        self.assertTrue(body["title"])
        self.assertTrue(body["style"])
        self.assertNotEqual(body["style"], "自动")
        self.assertGreater(body["low_ms"], 0)
        self.assertGreaterEqual(body["high_ms"], body["low_ms"])
        return {**draft, "estimate_id": body["estimate_id"]}, body

    def confirm(self, confirmation):
        status, body = self.app.post("/api/confirm", confirmation)
        self.assertIn(status, (200, 201), body)
        self.assertTrue(body["id"])
        return body["id"]

    def test_same_form_stale_estimate_and_idempotent_confirmation(self):
        req = self.draft()
        stale, _ = self.estimate(req)
        self.assertEqual(self.app.works()[1]["total"], 0)  # estimate must not start a work
        # Server rejects an existing estimate used with unverified fields.
        bad = {**stale, "form": {**req["form"], "title": "另一标题"}}
        self.assertGreaterEqual(self.app.post("/api/confirm", bad)[0], 400)
        status, body = self.app.post("/api/invalidate", {"draft": req["draft"], "revision": 2})
        self.assertIn(status, (200, 201), body)
        self.assertGreaterEqual(self.app.post("/api/confirm", stale)[0], 400)
        fresh, _ = self.estimate({**req, "revision": 2})  # same field values, new revision
        self.assertNotEqual(fresh["estimate_id"], stale["estimate_id"])
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(self.confirm, (fresh, fresh)))
        self.assertEqual(ids[0], ids[1])
        self.assertNotEqual(ids[0], req["draft"])
        self.assertEqual(self.app.works()[1]["total"], 1)
        self.assertGreaterEqual(self.app.post("/api/confirm", stale)[0], 400)

    def test_user_controls_local_origin_and_invalid_input(self):
        status, headers, raw = self.app.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("人人导演", raw.decode())
        self.assertIn("content-security-policy", headers)
        self.assertNotIn("access-control-allow-origin", headers)
        self.assertGreaterEqual(self.app.call("GET", "/", headers={"Host": "nonlocal.invalid"})[0], 400)
        self.assertGreaterEqual(self.app.call("GET", "/api/info", headers={"Origin": "https://outside.invalid"})[0], 400)

        valid = self.draft()
        for headers in (
            {"Origin": "https://outside.invalid"},
            {"Origin": "null"},
            {"X-CSRF-Token": "invalid"},
            {"Content-Type": "text/plain"},
        ):
            with self.subTest(headers=headers):
                status, _, _ = self.app.call(
                    "POST", "/api/estimate", valid,
                    headers={"Origin": self.app.origin, "X-CSRF-Token": self.app.csrf, **headers}
                )
                self.assertGreaterEqual(status, 400)

        for bad in (self.draft(story=""), self.draft(ratio="4:3")):
            status, body = self.app.post("/api/estimate", bad)
            self.assertGreaterEqual(status, 400)
            self.assertIsInstance(body["error"], str)
        self.assertEqual(self.app.works()[1]["total"], 0)
        for query in ("page=0", "size=51", "page=not_a_number", "size=-1"):
            with self.subTest(query=query):
                status, _ = self.app.get_json("/api/works?" + query)
                self.assertGreaterEqual(status, 400)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg and ffprobe")
    def test_mock_portrait_has_marked_video_and_utf8_subtitle_download(self):
        story = (
            "下雨时，店员推开修表铺的门，发现柜台上多了一个信封。"
            "她说：“不要拆开。”她把信封倒扣，手停在信封上，切黑。"
        )
        req, _ = self.estimate(self.draft(story=story, title="倒扣的信封", ratio="9:16"))
        work_id = self.confirm(req)
        finished = self.app.wait_for(work_id, lambda card: card and card["state"] == "done")
        self.assertIn("srt", finished["actions"])
        media = f"/api/works/{work_id}/media"
        status, _, data = self.app.call("GET", media + "/download")
        self.assertEqual(status, 200)
        saved = self.scratch / "portrait.mp4"
        saved.write_bytes(data)
        result = subprocess.run([
            "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(saved)
        ], check=True, capture_output=True, timeout=20)
        probe = json.loads(result.stdout)
        video = next(s for s in probe["streams"] if s["codec_type"] == "video")
        self.assertEqual(video["width"] * 16, video["height"] * 9)
        self.assertIn("模拟演示", probe["format"].get("tags", {}).get("comment", ""))
        status, headers, srt = self.app.call("GET", media + "/srt")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-disposition"].startswith("attachment"))
        text = srt.decode("utf-8")
        self.assertIn("不要拆开", text)
        self.assertRegex(text, r"\d{2}:\d{2}:\d{2},\d{3} --> \d{2}:\d{2}:\d{2},\d{3}")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg and ffprobe")
    def test_visible_mock_media_restart_range_download_restore_and_purge(self):
        req, estimate = self.estimate(self.draft(title="关门之前", ratio="16:9"))
        work_id = self.confirm(req)
        card = self.app.wait_for(work_id, lambda card: card and card["state"] == "done")
        self.assertEqual(card["title"], "关门之前")
        self.assertIn("play", card["actions"])
        self.assertIn("download", card["actions"])

        self.app.close()
        self.app.start()
        item = self.app.wait_for(work_id, lambda card: card and card["state"] == "done", timeout=10)
        self.assertEqual(item["title"], "关门之前")
        media = f"/api/works/{work_id}/media"
        status, headers, data = self.app.call("GET", media + "/video", headers={"Range": "bytes=0-23"})
        self.assertEqual(status, 206, headers)
        self.assertTrue(headers["content-range"].startswith("bytes 0-23/"))
        self.assertEqual(len(data), 24)
        status, headers, full = self.app.call("GET", media + "/download")
        self.assertEqual(status, 200, headers)
        self.assertTrue(headers["content-disposition"].startswith("attachment"))
        self.assertEqual(data, full[:24])
        status, thumb, thumb_bytes = self.app.call("GET", media + "/thumb")
        self.assertEqual(status, 200, thumb)
        self.assertTrue(thumb["content-type"].startswith("image/"))
        self.assertTrue(thumb_bytes)

        saved = self.scratch / "用户已另存的影片.mp4"
        saved.write_bytes(full)
        result = subprocess.run([
            "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(saved)
        ], check=True, capture_output=True, timeout=20)
        probe = json.loads(result.stdout)
        video = next(s for s in probe["streams"] if s["codec_type"] == "video")
        self.assertEqual(video["width"] * 9, video["height"] * 16)
        self.assertIn("模拟演示", probe["format"].get("tags", {}).get("comment", ""),
                      "真正交付的模拟文件必须保留模拟标签")
        actual_ms = round(float(probe["format"]["duration"]) * 1000)
        self.assertGreaterEqual(actual_ms, estimate["low_ms"])
        self.assertLessEqual(actual_ms, estimate["high_ms"])
        subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-xerror",
                        "-i", str(saved), "-map", "0:v", "-map", "0:a?",
                        "-f", "null", "-"], check=True, capture_output=True, timeout=35)

        actions = f"/api/works/{work_id}"
        self.assertIn(self.app.post(actions + "/trash", {})[0], (200, 202))
        self.assertEqual(self.app.works()[1]["total"], 0)
        self.assertEqual(self.app.works(trash=True)[1]["items"][0]["id"], work_id)
        self.assertIn(self.app.post(actions + "/restore", {})[0], (200, 202))
        self.assertEqual(self.app.works(trash=True)[1]["total"], 0)
        status, _, restored = self.app.call("GET", media + "/download")
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(restored).digest(), hashlib.sha256(full).digest())

        self.app.post(actions + "/trash", {})
        self.assertGreaterEqual(self.app.post(actions + "/purge", {})[0], 400)
        self.assertIn(self.app.post(actions + "/purge", {"confirm": True})[0], (200, 202))
        self.app.wait_for(work_id, lambda card: card is None, trash=True, timeout=15)
        self.app.close()
        self.app.start()
        self.assertEqual(self.app.works()[1]["total"], 0)
        self.assertEqual(self.app.works(trash=True)[1]["total"], 0)
        self.assertGreaterEqual(self.app.call("GET", media + "/download")[0], 400)
        self.assertGreaterEqual(self.app.post(actions + "/restore", {})[0], 400)
        self.assertGreaterEqual(self.app.post("/api/confirm", req)[0], 400)
        self.assertEqual(saved.read_bytes(), full)
        self.assertFalse(any(work_id in str(path) for path in self.app.data.rglob("*")))
        # Check logical content across the local database, not physical recovery of
        # SQLite pages or external backups. Identifiers are returned by SQLite.
        database = self.app.data / "studio.sqlite3"
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        try:
            for table, in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ):
                with self.subTest(table=table):
                    quoted = '"' + table.replace('"', '""') + '"'
                    for row in connection.execute("SELECT * FROM " + quoted):
                        rendered = repr(row)
                        self.assertNotIn(work_id, rendered)
                        self.assertNotIn("关门之前", rendered)
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
