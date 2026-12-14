"""Crash recovery of an actually received, unpaid local fake supplier POST."""

from contextlib import nullcontext
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid

from test_integration_http import RunningApp, SHORT_STORY


CHECKPOINT = r'''
import contextlib, http.client, sys
from pathlib import Path
from renren.errors import Problem
from renren.studio import Studio
from renren.web import make_server

class AppFixture:
    def estimate(self, form, ctx):
        return {"title":"已接收但回执未到", "style":"写实电影",
                "low_ms":9000, "high_ms":11000, "plan":{"fixture":True}}
    def produce(self, estimate, ctx):
        ctx.call("fixture:scene", "video", {"fixture":"one permitted local request"})
        raise Problem("fixture_stop", "故障注入已完成。")

class SupplierFixture:
    def preflight(self, *args):
        pass
    def submit(self, config, kind, payload, root, *, before_send=None):
        channel = http.client.HTTPConnection("127.0.0.1", int(sys.argv[2]), timeout=20)
        try:
            permit = before_send()
            with permit if hasattr(permit, "__enter__") else contextlib.nullcontext():
                channel.request("POST", "/fixture", b"fixture-recorded")
            channel.getresponse()
            raise Problem("fixture_stop", "故障注入：不应收到供应商回执。")
        finally:
            channel.close()

data, config = Path(sys.argv[1]), {"mode":"mock","video_provider":"apimart"}
studio = Studio(data, config, director=AppFixture(), pipeline=AppFixture(), providers=SupplierFixture())
try:
    with make_server(studio, config, port=0) as server:
        studio.start()
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()
except KeyboardInterrupt:
    pass
finally:
    studio.close()
'''


class ReceivedPOST(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.requests.append(self.path)
        self.server.accepted.set()
        # Keep the response open: the app cannot mistake this window for an
        # explicit nonacceptance. Kill the app at this point, before any ID.
        self.server.release.wait(12)
        self.close_connection = True

    def log_message(self, *_):
        pass


class AmbiguousSubmission(unittest.TestCase):
    def test_crash_after_supplier_receives_body_does_not_resubmit_on_restart(self):
        supplier = ThreadingHTTPServer(("127.0.0.1", 0), ReceivedPOST)
        supplier.requests = []
        supplier.accepted = threading.Event()
        supplier.release = threading.Event()
        self.addCleanup(supplier.server_close)
        runner = threading.Thread(target=supplier.serve_forever, daemon=True)
        runner.start()
        self.addCleanup(runner.join, 3)
        self.addCleanup(supplier.shutdown)
        self.addCleanup(supplier.release.set)
        scratch = tempfile.TemporaryDirectory(prefix="renren-recovery-test-")
        self.addCleanup(scratch.cleanup)
        app = RunningApp(Path(scratch.name))
        self.addCleanup(app.close)
        app.command = ["-c", CHECKPOINT, str(app.data), str(supplier.server_port)]
        app.start()

        draft = {"draft": str(uuid.uuid4()), "revision": 0,
                 "form": {"story": SHORT_STORY, "title": "", "style": "自动", "ratio": "9:16"}}
        status, est = app.post("/api/estimate", draft)
        self.assertEqual(status, 200, est)
        status, work = app.post("/api/confirm", {**draft, "estimate_id": est["estimate_id"]})
        self.assertEqual(status, 200, work)
        self.assertTrue(supplier.accepted.wait(6), "未在独立的供应商假服务上观测到真实请求")
        self.assertEqual(supplier.requests, ["/fixture"])
        # A normal SIGINT would give the provider code time to handle the result.
        # Use SIGKILL only on this test-owned subprocess, in its isolated directory.
        app.process.kill()
        app.process.wait(timeout=4)
        app.process = None
        supplier.release.set()

        app.start()
        work_id = work["id"]
        status, detail = app.get_json(f"/api/works/{work_id}")
        self.assertEqual(status, 200, detail)
        self.assertIn("可能已接单", detail["message"])
        status, reason = app.post(f"/api/works/{work_id}/resume", {})
        self.assertGreaterEqual(status, 400, reason)
        # Give the real scheduler at least one full tick after restart.
        time.sleep(1.15)
        self.assertEqual(supplier.requests, ["/fixture"])

