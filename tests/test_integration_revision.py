"""Fault-injected HTTP tests: stale estimates and mid-production reconfirmation."""

import concurrent.futures
from pathlib import Path
import tempfile
import threading
import unittest
import uuid

from test_integration_http import RunningApp, SHORT_STORY
from renren.errors import Problem
from renren.studio import Studio
from renren.web import make_server


class DirectorFixture:
    def __init__(self):
        self.waiting = threading.Event()
        self.release = threading.Event()

    def estimate(self, form, ctx):
        if form["title"] == "延迟的旧标题":
            self.waiting.set()
            if not self.release.wait(8):
                raise AssertionError("测试线程未放行旧预估")
        return {
            "title": form["title"] or "灯灭前",
            "style": "写实电影" if form["style"] == "自动" else form["style"],
            "low_ms": 9000, "high_ms": 11000, "plan": {"fixture": True},
        }


class ProposalFixture:
    def __init__(self):
        self.confirmed_titles = []

    def produce(self, estimate, ctx):
        self.confirmed_titles.append(estimate["title"])
        if estimate["title"] == "新标题":
            proposal = Problem("reconfirm", "模拟场景：影片比原先预计长。")
            proposal.proposal = {
                "form": estimate["form"], "title": estimate["title"],
                "style": estimate["style"], "low_ms": 12000, "high_ms": 14000,
                "plan": {"fixture": "longer"}, "actual_ms": 13000,
                "reason": "模拟场景：影片比原先预计长。",
                "options": ["接受 12 到 14 秒", "返回修改故事"],
            }
            raise proposal
        # A verified code path, not a fake approved media artifact.
        raise Problem("fixture_stop", "故障注入：已验证修订版进入制作入口。")


class ProviderTrap:
    def __getattr__(self, name):
        raise AssertionError(f"此项无联网集成测试不应访问供应商：{name}")


class RealWebAndStudio(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="renren-revision-")
        self.addCleanup(directory.cleanup)
        self.app = RunningApp(Path(directory.name))
        self.director = DirectorFixture()
        self.pipeline = ProposalFixture()
        config = {"mode": "mock", "video_provider": "apimart"}
        studio = Studio(self.app.data, config, director=self.director,
                        pipeline=self.pipeline, providers=ProviderTrap())
        studio.start()
        self.addCleanup(studio.close)
        server = make_server(studio, config, port=0)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.director.release.set)
        self.app.port = server.server_port
        self.app.origin = f"http://127.0.0.1:{server.server_port}"
        status, info = self.app.get_json("/api/info")
        self.assertEqual(status, 200)
        self.app.csrf = info["csrf"]

    def form(self, title, *, draft=None, revision=0):
        return {
            "draft": draft or str(uuid.uuid4()), "revision": revision,
            "form": {"story": SHORT_STORY, "title": title, "style": "自动", "ratio": "9:16"}
        }

    def test_old_estimate_cannot_publish_after_edit_new_estimate_and_revision(self):
        a = self.form("延迟的旧标题")
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.app.post, "/api/estimate", a)
            try:
                self.assertTrue(self.director.waiting.wait(4))
                b = self.form("新标题", draft=a["draft"], revision=1)
                status, advanced = self.app.post("/api/invalidate", {"draft": b["draft"], "revision": 1})
                self.assertEqual(status, 200, advanced)
                status, newer = self.app.post("/api/estimate", b)
                self.assertEqual(status, 200, newer)
                self.assertEqual(newer["title"], "新标题")
                self.assertEqual(self.app.works()[1]["total"], 0)
            finally:
                self.director.release.set()
            status, body = future.result(timeout=8)
            self.assertGreaterEqual(status, 400, body)

        status, body = self.app.post("/api/confirm", {**b, "estimate_id": newer["estimate_id"]})
        self.assertEqual(status, 200, body)
        original = body["id"]
        card = self.app.wait_for(original, lambda card: card and "revise" in card["actions"], timeout=8)
        self.assertEqual(card["id"], original)
        self.assertEqual(self.pipeline.confirmed_titles, ["新标题"])
        path = f"/api/works/{original}"
        status, prop = self.app.post(path + "/revise", {})
        self.assertEqual(status, 200, prop)
        self.assertEqual(prop["actual_ms"], 13000)
        self.assertEqual((prop["low_ms"], prop["high_ms"]), (12000, 14000))
        self.assertTrue(prop["reason"])
        self.assertTrue(prop["options"])
        rev = {key: prop[key] for key in ("draft", "revision", "estimate_id", "form")}
        self.assertGreaterEqual(self.app.post("/api/confirm", rev)[0], 400)
        self.assertGreaterEqual(self.app.post(
            path + "/reconfirm", {**b, "estimate_id": newer["estimate_id"]}
        )[0], 400)
        c = self.form("原作品修订", draft=prop["draft"], revision=prop["revision"] + 1)
        self.assertEqual(self.app.post("/api/invalidate", {"draft": c["draft"], "revision": c["revision"]})[0], 200)
        self.assertGreaterEqual(self.app.post(path + "/reconfirm", rev)[0], 400)
        status, new_prop = self.app.post("/api/estimate", c)
        self.assertEqual(status, 200, new_prop)
        final = {**c, "estimate_id": new_prop["estimate_id"]}
        self.assertGreaterEqual(self.app.post("/api/confirm", final)[0], 400)
        status, result = self.app.post(path + "/reconfirm", final)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["id"], original)
        status, replay = self.app.post(path + "/reconfirm", final)
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay["id"], original)
        self.assertEqual(self.app.works()[1]["total"], 1)
        self.assertEqual(self.app.get_json(path)[1]["title"], "原作品修订")


if __name__ == "__main__":
    unittest.main()
