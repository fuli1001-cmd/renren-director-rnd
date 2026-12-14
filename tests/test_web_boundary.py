"""Local HTTP policy and read-lease tests. No account, external network or model calls."""
import contextlib
import http.client
import io
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from xml.etree import ElementTree

from renren.web import make_server
from renren.errors import Problem


class Stub:
    def __init__(self, root):
        self.path = root / "fixture.mp4"
        self.path.write_bytes(b"0123456789")
        self.events = []
        self.released = threading.Event()

    @contextlib.contextmanager
    def media_lease(self, key, kind):
        self.events.append(("begin", key, kind))
        try:
            yield self.path
        finally:
            self.events.append(("end", key, kind))
            self.released.set()

    def detail(self, key):
        if key == "fail":
            raise ValueError("sensitive-input-must-not-leak")
        raise Problem("conflict", "作品暂时不能播放。", 409)

    def list_works(self, page, size, trash):
        return dict(page=page, size=size, trash=trash)

    def estimate(self, obj):
        self.events.append("estimate")
        return {"title": obj.get("title")}

    def action(self, key, action, obj):
        self.events.append((key, action))
        return {"id": key, "state": "deleting"}


class HttpBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.stub = Stub(Path(directory.name))
        server = make_server(cls.stub, {"mode": "mock", "secret": "never-in-http"}, 0)
        cls.addClassCleanup(server.server_close)
        assert server.server_address[0] == "127.0.0.1"
        cls.port = server.server_port
        cls.host = f"127.0.0.1:{cls.port}"
        cls.origin = "http://" + cls.host
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 2)
        cls.addClassCleanup(server.shutdown)

    def setUp(self):
        self.stub.events.clear()
        status, _, data = self.call("/api/info")
        self.assertEqual(status, 200)
        self.auth = {"Origin": self.origin, "X-CSRF-Token": json.loads(data)["csrf"],
                     "Content-Type": "application/json"}

    def call(self, path, method="GET", headers=None, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        with contextlib.closing(c):
            c.request(method, path, body=body, headers=headers or {})
            response = c.getresponse()
            return response.status, response.headers, response.read()

    def test_resources_and_errors_have_strict_policy(self):
        for path in ("/", "/mark.svg", "/projector.svg", "/app.js", "/app.css", "/api/info",
                     "/api/works/w/media/video", "/api/works/fail"):
            with self.subTest(path=path):
                status, headers, data = self.call(path)
                self.assertEqual(status, 500 if path.endswith("/fail") else 200)
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
                self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertIsNone(headers["Access-Control-Allow-Origin"])
                self.assertNotIn(b"never-in-http", data)
                self.assertNotIn(b"sensitive-input", data)
                if path.endswith(".svg"):
                    ElementTree.fromstring(data)
        status, _, data = self.call("/api/works/blocked")
        self.assertEqual((status, json.loads(data)), (409, {"code":"conflict", "error":"作品暂时不能播放。"}))

    def test_foreign_document_subresources_media_and_writes(self):
        for path in ("/", "/app.js", "/api/info", "/api/works/w/media/video"):
            for bad in ({"Host": "localhost.invalid"}, {"Host": "127.0.0.1"},
                        {"Sec-Fetch-Site":"cross-site"}, {"Sec-Fetch-Site":"same-site"},
                        {"Origin":"null"}, {"Referer": self.origin + ".invalid/"},
                        {"Origin": f"http://localhost:{self.port}"}):
                self.assertEqual(self.call(path, headers=bad)[0], 403)
        for bad in ({"Content-Type":"text/plain"}, {"Origin":"https://elsewhere.invalid"},
                    {"Sec-Fetch-Site":"none"}, {"X-CSRF-Token":"wrong"}, {"Origin":""}, {}):
            headers = {**self.auth, **bad} if bad else {}
            status, _, _ = self.call("/api/estimate", "POST", headers, b"{}")
            self.assertIn(status, (403,415))
        self.assertFalse(self.stub.events)
        self.assertEqual(self.call("/api/estimate","POST", self.auth, b"{}")[0], 200)

    def test_duplicate_host_rejected(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=4) as conn:
            conn.sendall(f"GET /api/info HTTP/1.1\r\nHost: {self.host}\r\nHost: rogue\r\n\r\n".encode())
            self.assertIn(b" 400 ", conn.recv(512).split(b"\r\n")[0])

    def test_malformed_payload_and_no_ambiguous_deletion(self):
        for bad in (b"[]", b"123", b'{"x":1,"x":2}', b'{"x":"\\udc00"}', b'{"x":NaN}', b"\xff"):
            self.assertEqual(self.call("/api/estimate","POST",self.auth,bad)[0], 400)
        for bad in (b"{}", b'{"confirm":1}', b'{"confirm":"true"}', b'{"confirm":false}'):
            self.assertEqual(self.call("/api/works/w/purge","POST",self.auth,bad)[0], 400)
        self.assertFalse(self.stub.events)
        status, _, payload = self.call("/api/works/w/purge","POST",self.auth,b'{"confirm":true}')
        self.assertEqual((status,json.loads(payload)["state"]), (200,"deleting"))
        self.assertEqual(self.stub.events,[("w","purge")])

    def test_parameters_and_paths(self):
        for query in ("page=0", "page=-1", "page=1.5", "size=51", "size=0", "size=",
                      "trash=true", "page=2&page=1", "size=%00", "offset=1"):
            self.assertEqual(self.call("/api/works?" + query)[0], 400)
        self.assertEqual(json.loads(self.call("/api/works?size=50&page=2&trash=1")[2]),
                         {"size":50, "page":2, "trash":True})
        for path in ("/../web.py", "/%2e%2e/config.json", "/api/works/../media/video",
                     "/api/works/w/media/config", "/api/works/w/media/thumb?path=foo"):
            self.assertIn(self.call(path)[0], (400,404))
        self.assertFalse(self.stub.events)

    def test_ranges_download_and_lease(self):
        def call_then_release(*args, **kwargs):
            # The client can read the full response before the handler exits
            # its media lease. Wait for this request, not a previous release.
            self.stub.released.clear()
            reply = self.call(*args, **kwargs)
            self.assertTrue(self.stub.released.wait(3), "media lease was not released")
            return reply

        for value, expected in (("bytes=4-6", b"456"), ("bytes=8-", b"89"),
                                ("bytes=0-20", b"0123456789"), ("bytes=-4", b"6789")):
            status, headers, payload = call_then_release("/api/works/w/media/video", headers={"Range":value})
            self.assertEqual((status, payload), (206,expected))
            self.assertEqual(headers["Content-Length"], str(len(expected)))
            self.assertTrue(headers["Content-Range"].endswith("/10"))
        for value in ("bytes=9-4","bytes=10-","bytes=-0","bytes=1-2,3-5","other=0-1","bytes=-"):
            status, headers, _ = call_then_release("/api/works/w/media/video", headers={"Range":value})
            self.assertEqual((status,headers["Content-Range"]), (416,"bytes */10"))
        status, headers, payload = call_then_release("/api/works/w/media/video", "HEAD")
        self.assertEqual((status, headers["Content-Length"], payload), (200,"10",b""))
        status, headers, payload = call_then_release("/api/works/w/media/download")
        self.assertEqual((status,payload), (200,b"0123456789"))
        self.assertIn('attachment; filename="film-w.mp4"', headers["Content-Disposition"])
        self.assertEqual(self.stub.events[0], ("begin","w","video"))
        self.assertEqual(self.stub.events[-1], ("end","w","download"))
        self.assertEqual(len(self.stub.events), 24)
        self.assertEqual([t[0] for t in self.stub.events], ["begin","end"] * 12)

    def test_disconnect_releases_in_flight_media(self):
        # A sparse file larger than the socket buffers makes the writer wait.
        original = self.stub.path
        self.addCleanup(setattr, self.stub, "path", original)
        self.stub.path = original.with_name("long.mp4")
        with self.stub.path.open("wb") as out:
            out.truncate(64 * 1024 * 1024)
        self.stub.released.clear()
        with socket.socket() as sock:
            sock.settimeout(4)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.connect(("127.0.0.1", self.port))
            sock.sendall(f"GET /api/works/w/media/video HTTP/1.1\r\nHost: {self.host}\r\n\r\n".encode())
            self.assertIn(b" 200 ", sock.recv(512).split(b"\r\n")[0])
            self.assertFalse(self.stub.released.wait(.05))
        self.assertTrue(self.stub.released.wait(3))
        self.assertEqual(self.stub.events,[("begin","w","video"),("end","w","video")])

    def test_live_info_uses_only_selected_public_name(self):
        settings = {
            "mode":"live", "video_provider":"ark",
            "providers":{"apimart":{"temporary_image_upload":True}, "secret":"sensitive"},
        }
        with make_server(self.stub, settings, 0) as server:
            thread = threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                self.port = server.server_port
                status, _, payload = self.call("/api/info")
                self.assertEqual(status,200)
                info = json.loads(payload)
                self.assertEqual(info["video_service"],"火山方舟")
                self.assertIs(info["apimart_temporary_image_upload"], False)
                self.assertEqual(set(info), {"mode","video_service","csrf","apimart_temporary_image_upload"})
                self.assertNotEqual(info["csrf"], self.auth["X-CSRF-Token"])
            finally:
                server.shutdown()
                thread.join(2)

    def test_no_request_in_log(self):
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            status, _, payload = self.call("/sensitive-input", "OPTIONS")
        self.assertGreaterEqual(status, 400)
        self.assertNotIn(b"sensitive-input", payload)
        self.assertNotIn("sensitive-input", output.getvalue())

    def test_upload_info_only_for_effective_live_apimart_boolean(self):
        for mode, route, option, expected in (
            ("mock", "apimart", True, False),
            ("live", "ark", True, False),
            ("live", "apimart", None, False),
            ("live", "apimart", False, False),
            ("live", "apimart", 1, False),
            ("live", "apimart", True, True),
        ):
            with self.subTest(mode=mode, route=route, option=option):
                apimart = {"reference_hosts":["unpublished.invalid"], "key_env":"PRIVATE_KEY_NAME"}
                if option is not None:
                    apimart["temporary_image_upload"] = option
                config = {"mode":mode, "video_provider":route, "providers":{"apimart":apimart}}
                with make_server(self.stub, config, 0) as server:
                    self.assertIs(server.apimart_temporary_image_upload, expected)
