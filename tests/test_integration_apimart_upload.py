"""Confirmed production from the real local HTTP entry, against loopback fixtures only."""

from collections import deque
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import io
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from renren import maintenance, pipeline, providers
from renren.studio import Studio
from renren.web import make_server
from test_director import WitnessProvider
from test_director import fake_finish, fake_obs, fake_probe, file
from test_integration_http import PROJECT, RunningApp
from test_providers_contract import LocalTransport, verified


HOST = "media.fixture.invalid"
URL = f"https://{HOST}/generated.png?signature=temporary-frame-fixture"
SENTINEL = b"temporary-frame-fixture"
KEY = "RENREN_APIMART_INTEGRATION_KEY"
CREDENTIAL = "unusable-offline-apimart-key"
LOCAL_RESOLVER = socket.getaddrinfo


class ProviderFixture(WitnessProvider):
    """Fake semantics and image bytes, real APIMart adapter + durable controller."""
    def __init__(self, art, incompatible=False):
        super().__init__()
        self.art = art
        self.incompatible = incompatible

    def capability_fingerprint(self, *args):
        return providers.capability_fingerprint(*args)

    def first_frame_preflight(self, *args):
        return providers.first_frame_preflight(*args)

    def validate_upload_receipt(self, *args):
        return providers.validate_upload_receipt(*args)

    def profile(self, config, kind, payload):
        return providers.profile(config, kind, payload)

    def preflight(self, config, kind, payload):
        if kind in ("apimart_image_upload", "video"):
            return providers.preflight(config, kind, payload)

    def preflight_reference_plan(self, config, refs, *args, **kwargs):
        return providers.preflight_reference_plan(config, refs, *args, **kwargs)

    def submit(self, cfg, kind, payload, root, *, before_send=None):
        if kind in ("apimart_image_upload", "video"):
            return providers.submit(cfg, kind, payload, root, before_send=before_send)
        # The local fixture represents the fake text/image provider's bytes being
        # accepted immediately; state still records its actual dispatch boundary.
        permission = before_send() if before_send else None
        with (permission if hasattr(permission, "__enter__") else contextlib.nullcontext()):
            if kind == "image":
                self.calls.append(kind)
                name = f"provider-results/generated-{len(self.calls)}.png"
                (root / "provider-results").mkdir(exist_ok=True)
                (root / name).write_bytes(self.art)
                return {"status":"done","result":{"path":name,"sha256":hashlib.sha256(self.art).hexdigest()},
                        "usage":{}}
            result = super().submit(cfg, kind, payload, root)
            body = json.loads(payload["input"])
            if isinstance(result["result"], dict) and "shots" in result["result"]:
                for shot in result["result"]["shots"]:
                    if cfg["providers"]["apimart"].get("temporary_image_upload") is not True:
                        continue
                    shot["first_frame"] = {"asset":"林地","view":"全景"}
                if self.incompatible:
                    another = {"asset":"木门","view":"正面","fixed":"树旁","variable":"光线"}
                    result["result"]["assets"].append(
                        {"name":"木门","kind":"prop","identity":"旧木门","voice":"无",
                         "views":[{"view":"正面","details":"绿漆"}]}
                    )
                    result["result"]["shots"][1]["uses"].append(another)
            return result

    def poll(self, *args):
        return providers.poll(*args)

    def cancel(self, *args):
        return providers.cancel(*args)


def sample(folder, name, parameters):
    target = folder / name
    subprocess.run(["ffmpeg","-v","error","-y",*parameters,str(target)],
                   check=True,capture_output=True,timeout=20)
    return target.read_bytes()


def fixture_dns(host, *args, **kwargs):
    # The only reason to resolve a hostname is to validate the returned link.
    # Never consult DNS here, not even if the product uses an unexpected host.
    if host == "127.0.0.1":
        return LOCAL_RESOLVER(host, *args, **kwargs)
    if host != HOST:
        raise AssertionError(f"Unexpected DNS request: {host!r}")
    return [(socket.AF_INET,socket.SOCK_STREAM,6,"",("93.184.216.34",443))]


@contextlib.contextmanager
def endpoint(responses):
    queue, requests = deque(responses), []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_):
            pass

        def perform(self):
            raw=self.rfile.read(int(self.headers.get("Content-Length",0)))
            requests.append((self.command,self.path,dict(self.headers),raw))
            self.close_connection=True
            response=queue.popleft() if queue else (500,{})
            if response is None:
                self.connection.shutdown(socket.SHUT_WR)
                return
            status,value=response
            if callable(value):
                value=value(raw)
            body=value if isinstance(value,bytes) else json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Length",str(len(body)))
            self.send_header("X-Request-Id","loopback-only")
            self.end_headers()
            self.wfile.write(body)

        do_GET=do_POST=perform
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    worker=threading.Thread(target=server.serve_forever,args=(.025,),daemon=True)
    worker.start()
    try:
        with patch.object(providers,"_transport",LocalTransport(server.server_port)):
            yield requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join(3)


@contextlib.contextmanager
def web_app(data, config, provider):
    studio = Studio(data,config,providers=provider)
    studio.start()
    server = make_server(studio,config,port=0)
    thread = threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:
        app = RunningApp(data.parent)
        app.port = server.server_port
        app.origin = f"http://127.0.0.1:{app.port}"
        status, info = app.get_json("/api/info")
        assert status == 200
        app.csrf = info["csrf"]
        yield app, studio, info
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
        studio.close()


class ApimartUpload(unittest.TestCase):
    def initial_config(self, enabled):
        config = providers.load_config(PROJECT / "config.example.json")
        config.update(mode="live",video_provider="apimart")
        for name, route in config["providers"].items():
            route.update(account_label="offline-test-only",key_env=KEY)
            if name in ("apimart","ark"):
                route["download_hosts"] = [HOST]
            if name=="apimart":
                route.update(temporary_image_upload=enabled,reference_hosts=[HOST])
            verified(config, name)
        return config

    def confirm(self, app, requests):
        creation = {"draft":str(uuid.uuid4()),"revision":0,
                    "form":{"story":"雨落。雨停。","title":"","style":"自动","ratio":"9:16"}}
        status, estimate = app.post("/api/estimate",creation)
        self.assertEqual(status,200,estimate)
        self.assertEqual(requests, [], "等待用户确认之前不能上传或提交视频")
        status, confirmed = app.post("/api/confirm",{**creation,"estimate_id":estimate["estimate_id"]})
        self.assertEqual(status,200,confirmed)
        return confirmed["id"]

    def run_case(self, fault=""):
        with tempfile.TemporaryDirectory(prefix="renren-apimart-integration-") as temp:
            scratch=Path(temp)
            art=sample(scratch,"reference.png",["-f","lavfi","-i","color=size=864x1536",
                                                "-frames:v","1","-threads","1"])
            video=sample(scratch,"video.mp4",["-f","lavfi","-i","color=size=32x32:duration=0.2",
                                              "-an","-c:v","libx264","-movflags","faststart"])
            created=int(time.time())
            upload={
                "url":URL,"filename":"reference.png","content_type":"image/png","file_type":"image",
                "bytes":len(art),"created_at":created,"retention_days":3,"expires_at":created+259200,
            }
            if fault=="overage":
                upload["overage"]={"charged":True,"bytes":len(art),"cost_usd":0.001,
                                   "price_per_gb_usd":0.03,"retention_days":3}
            if fault=="expired":
                upload.update(created_at=created-259180,expires_at=created+20)
            def echoed_filename(raw):
                match=re.search(rb'filename="([A-Za-z0-9_.-]+)"',raw)
                if not match:
                    return {}
                return {**upload,"filename":match.group(1).decode("ascii")}

            responses=[(200,echoed_filename)]
            if fault=="unknown":
                responses=[None]
            if not fault:
                for ticket in ("ticket-one","ticket-two"):
                    responses.extend([
                        (200,{"data":[{"task_id":ticket}]}),
                        (200,{"data":{"id":ticket,"status":"completed","result":{
                            "videos":[{"url":[f"https://{HOST}/{ticket}.mp4"]}]}}}),
                        (200,video),
                    ])
            cfg=self.initial_config(fault!="disabled")
            witness=ProviderFixture(art,fault=="multi")
            data=scratch/"app-data"
            # Existing renderer emits no real content: tests assert routing and
            # storage around it, not creative/credential/provider acceptance.
            def observe(root,path,**kw):
                if path.startswith("simulated") or path in ("animatic","film8000","film7900"):
                    return fake_obs(root,path,**kw)
                result=fake_obs(root,"simulated-from-fixture",**kw)
                for frame in result["frames"]:
                    frame["path"]=path
                return result

            with (patch.dict(os.environ,{KEY:CREDENTIAL}),
                  patch("renren.adapters.io.socket.getaddrinfo",side_effect=fixture_dns),
                  patch.multiple(pipeline.media,preflight=lambda:True,observe=observe,probe=fake_probe,
                                 finish=fake_finish,animatic=lambda root,*a:file(root,"animatic")),
                  endpoint(responses) as requests,
                  contextlib.ExitStack() as running):
                app,studio,info = running.enter_context(web_app(data,cfg,witness))
                self.assertEqual(info["apimart_temporary_image_upload"], fault!="disabled")
                self.assertEqual(requests,[])
                work=self.confirm(app,requests)
                target="done" if not fault else ("failed","blocked")
                if isinstance(target,str):
                    target=(target,)
                deadline=time.monotonic()+7
                while time.monotonic()<deadline:
                    rows=app.works()[1]["items"]
                    if any(row["id"]==work and row["state"] in target for row in rows):
                        break
                    time.sleep(.05)
                else:
                    with studio.store.tx(False) as db:
                        nodes = [tuple(r) for r in db.execute(
                            "SELECT node,kind,status FROM versions WHERE work=? ORDER BY created",(work,))]
                    self.fail(f"作品未达预期状态：{app.get_json('/api/works/'+work)}；节点 {nodes}")
                uploads=[r for r in requests if r[0]=="POST" and r[1].startswith("/v1/uploads/images")]
                videos=[r for r in requests if r[0]=="POST" and r[1]=="/v1/videos/generations"]
                for endpoint_path in ("/","/app.js","/api/info","/api/works","/api/works/"+work):
                    status,headers,response=app.call("GET",endpoint_path)
                    self.assertEqual(status,200,endpoint_path)
                    self.assertNotIn(SENTINEL,response)
                    self.assertNotIn(CREDENTIAL.encode(),response)
                with studio.store.tx(False) as db:
                    self.assertNotIn(SENTINEL, "\n".join(db.iterdump()).encode())
                    got=list(db.execute("SELECT kind,state,usage FROM attempts WHERE work=?",(work,)))
                    ledger=json.dumps(maintenance._report(db,work)).encode()
                    self.assertNotIn(SENTINEL,ledger)
                    self.assertNotIn(CREDENTIAL.encode(),ledger)
                if fault in ("disabled","multi"):
                    self.assertFalse(uploads or videos)
                    self.assertNotIn("image",witness.calls)
                    return
                self.assertEqual(len(uploads),1,app.get_json("/api/works/"+work)[1]["message"])
                self.assertEqual(uploads[0][1],"/v1/uploads/images?retention_days=3")
                self.assertIn(art,uploads[0][3])
                self.assertEqual(uploads[0][3].count(b'name="file"'),1)
                self.assertEqual([r["kind"] for r in got].count("apimart_image_upload"),1)
                if fault:
                    self.assertFalse(videos)
                    if fault=="unknown":
                        self.assertTrue(any(r["kind"]=="apimart_image_upload" and r["state"]=="unknown" for r in got))
                        self.assertGreaterEqual(app.post("/api/works/"+work+"/resume",{})[0],400)
                        running.close()
                        with contextlib.redirect_stdout(io.StringIO()) as report:
                            self.assertEqual(maintenance.main(["--data",str(data),"ledger",work]),0)
                        self.assertNotIn(SENTINEL,report.getvalue().encode())
                        self.assertNotIn(CREDENTIAL,report.getvalue())
                        with web_app(data,cfg,witness) as (reopened,_,_):
                            self.assertIn("可能已接单",reopened.get_json("/api/works/"+work)[1]["message"])
                            self.assertGreaterEqual(reopened.post("/api/works/"+work+"/resume",{})[0],400)
                        self.assertEqual(len(requests),1)
                    if fault=="overage":
                        self.assertTrue(any(r["kind"]=="apimart_image_upload" and "0.001" in (r["usage"] or "") for r in got))
                    return
                self.assertEqual(len(videos),2)
                self.assertEqual([r["kind"] for r in got].count("video"),2)
                for req in videos:
                    body=json.loads(req[3])
                    self.assertEqual(body["image_urls"],[URL])
                    self.assertNotIn("image_with_roles",body)
                    self.assertNotIn(URL,body["prompt"])
                link_files=[p for p in app.data.rglob("*") if p.is_file() and SENTINEL in p.read_bytes()]
                self.assertEqual(len(link_files),1,link_files)
                self.assertIn(work,link_files[0].parts)
                self.assertEqual(link_files[0].stat().st_mode & 0o077,0)
                self.assertEqual(app.post("/api/works/"+work+"/trash",{})[0],200)
                self.assertEqual(app.post("/api/works/"+work+"/purge",{"confirm":True})[0],200)
                self.assertFalse(link_files[0].exists())

    def test_single_source_upload_reused_for_two_confirmed_shots_without_link_exposure(self):
        self.run_case()

    def test_stops_before_paid_preparation_when_opt_in_off_or_requires_multiple_refs(self):
        for fault in ("disabled","multi"):
            with self.subTest(fault=fault):
                self.run_case(fault)

    def test_unknown_expiry_and_overage_never_dispatch_video(self):
        for fault in ("unknown","expired","overage"):
            with self.subTest(fault=fault):
                self.run_case(fault)
