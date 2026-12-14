import base64
from email import policy
from email.parser import BytesParser
from collections import deque
from contextlib import contextmanager
import gzip
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import struct
import time
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from renren import providers
from renren.adapters import io, voice
from renren.errors import Problem
from renren.storage import encode as encode_studio_config

class LocalTransport(io.HttpTransport):
    def __init__(self, port):
        super().__init__(2)
        self.port = port
    def connection(self, url, hosts):
        p = urlsplit(url)
        if p.scheme != "https" or p.hostname not in hosts:
            raise io.TransportError
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=2), p

@contextmanager
def endpoint(responses):
    requests, queue = [], deque(responses)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def perform(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            requests.append((self.command, self.path, dict(self.headers), raw))
            self.close_connection = True
            response = queue.popleft() if queue else (500, {})
            if response is None:
                self.connection.shutdown(socket.SHUT_WR)
                return
            reply = response(self.headers,raw) if callable(response) else response
            status, value, *custom = reply
            body = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(status)
            for key,value in (custom[0] if custom else {"X-Request-Id":"request-fixture"}).items():
                self.send_header(key,value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = perform
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, args=(.025,), daemon=True)
    worker.start()
    try:
        with patch.object(providers, "_transport", LocalTransport(server.server_port)):
            yield requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join()

def verified(config, name):
    evidence = config["providers"][name]["evidence"]
    for k in ("contract", "account", "live"):
        evidence[k] = list(evidence["documented"])
    evidence["configuration_sha256"] = providers.capability_fingerprint(config, name)

def packet(payload, final=False):
    raw = gzip.compress(json.dumps(payload).encode())
    return bytes((0x11, 0x93 if final else 0x91, 0x11, 0)) + struct.pack(
        ">iI", -2 if final else 1, len(raw)) + raw

def video(**kw):
    return {"prompt":"两个人在门口。","ratio":"9:16","duration":4,"audio":True,"refs":[],**kw}

class ProviderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, TEST_RENREN_API_KEY="private-fixture-only")
        self.addCleanup(env.stop)
        env.start()
        self.cfg = providers.load_config(Path(__file__).resolve().parents[1] / "config.example.json")
        self.cfg["mode"] = "live"
        for name, route in self.cfg["providers"].items():
            route.update(account_label="test",key_env="TEST_RENREN_API_KEY")
            if name in ("apimart","ark"):
                route["download_hosts"]=["media.fixture.invalid"]
            if name == "tts":
                route["voices"]=["fixture-voice"]
            verified(self.cfg,name)
    def sample(self, filename, options):
        p=self.root/filename
        subprocess.run(["ffmpeg","-v","error","-y",*options,str(p)],
                       check=True,capture_output=True,timeout=20)
        return p.read_bytes()
    def picture(self):
        return self.sample("ref.png",["-f","lavfi","-i","color=size=864x1536",
                                     "-frames:v","1","-threads","1"])
    def test_text_two_models_and_refusal(self):
        buf = self.picture()
        payload={"instructions":"回传对象","input":{"time":20},"images":["ref.png"],
                 "schema":{"type":"object","properties":{"ok":{"type":"boolean"}},
                           "required":["ok"],"additionalProperties":False}}
        good={"status":"completed","output":[{"type":"message","content":[
            {"type":"output_text","text":"{\"ok\":true}"}]}],"usage":{"total_tokens":8}}
        refusal={"status":"completed","output":[{"type":"message","content":[{"type":"refusal"}]}]}
        with endpoint([(200,good),(200,good),(200,refusal)]) as reqs:
            for complex in (False,True):
                r=providers.submit(self.cfg,"vision",{**payload,"complex":complex},self.root)
                self.assertEqual(r["result"],{"ok":True})
                self.assertEqual(r["usage"]["total_tokens"],8)
            with self.assertRaises(Problem) as cm:
                providers.submit(self.cfg,"vision",payload,self.root)
            self.assertEqual(cm.exception.code,"provider_refused")
        bodies=[json.loads(x[3]) for x in reqs]
        self.assertEqual([x["model"] for x in bodies[:2]],["gpt-6.2-sol","gpt-6.2-astra"])
        self.assertEqual({x[1] for x in reqs},{"/v1/responses"})
        self.assertIs(bodies[0]["store"],False)
        self.assertIs(bodies[0]["text"]["format"]["strict"],True)
        url=bodies[0]["input"][0]["content"][1]["image_url"]
        self.assertEqual(base64.b64decode(url.split(",",1)[1]),buf)
    def test_images_create_and_edit_both_models(self):
        buf=self.picture()
        result={"data":[{"b64_json":base64.b64encode(buf).decode()}]}
        with endpoint([(200,result)]*4) as reqs:
            for fast in (False,True):
                for edit in (False,True):
                    res=providers.submit(self.cfg,"image",{
                        "prompt":"调亮","ratio":"9:16","images":["ref.png"] if edit else [],"fast":fast},self.root)
                    self.assertEqual((self.root/res["result"]["path"]).read_bytes(),buf)
        for i, (_,path,h,raw) in enumerate(reqs):
            model="gpt-image-2.6-flare" if i>1 else "gpt-image-2.6-sunburst"
            if i%2:
                self.assertEqual(path,"/v1/images/edits")
                self.assertIn("multipart/form-data",h["Content-Type"])
                for value in (b'name="image"',model.encode(),b"864x1536",buf): self.assertIn(value,raw)
            else:
                self.assertEqual(path,"/v1/images/generations")
                self.assertEqual(json.loads(raw)["model"],model)
                self.assertEqual(json.loads(raw)["size"],"864x1536")
    def test_video_independent_contracts_and_resume_get_only(self):
        img=self.picture()
        raw=self.sample("test.mp4",["-f","lavfi","-i","color=size=64x64:duration=0.2",
                                     "-an","-c:v","libx264","-movflags","faststart"])
        url="https://media.fixture.invalid/test.mp4?sig=test"
        for route in ("apimart","ark"):
            self.cfg["video_provider"]=route
            if route=="apimart":
                self.cfg["providers"][route]["media_refs"]={hashlib.sha256(img).hexdigest():"asset://v1"}
                verified(self.cfg,route)
                accepted={"data":[{"task_id":"task1"}]}
                pending={"data":{"id":"task1","status":"processing"}}
                done={"data":{"id":"task1","status":"completed",
                              "result":{"videos":[{"url":[url]}]}}}
            else:
                accepted={"id":"task1"}
                pending={"id":"task1","status":"running"}
                done={"id":"task1","status":"succeeded","content":{"video_url":url}}
            with endpoint([(200,accepted),None,(200,pending),(200,done),(200,raw)]) as reqs:
                refs=[{"path":"ref.png","type":"image","role":"reference_image"}]
                r=providers.submit(self.cfg,"video",video(refs=refs,duration=15 if route=="ark" else 4,
                     ratio="16:9" if route=="ark" else "9:16",audio=(route=="apimart")),self.root)
                task=r["task_id"]
                with self.assertRaises(Problem) as cm: providers.poll(self.cfg,"video",task,self.root)
                self.assertEqual(cm.exception.code,"query_unavailable")
                self.assertEqual(providers.poll(self.cfg,"video",task,self.root)["status"],"pending")
                res=providers.poll(self.cfg,"video",task,self.root)
                self.assertEqual((self.root/res["result"]["path"]).read_bytes(),raw)
            self.assertEqual([r[0] for r in reqs],["POST","GET","GET","GET","GET"])
            self.assertNotIn("Authorization",reqs[-1][2])
            body=json.loads(reqs[0][3])
            if route=="apimart":
                self.assertEqual(body["image_urls"],["asset://v1"])
                self.assertEqual(body["size"],"9:16")
                self.assertIs(body["generate_audio"],True)
            else:
                self.assertEqual(body["ratio"],"16:9")
                self.assertIs(body["generate_audio"],False)
                self.assertEqual(base64.b64decode(body["content"][1]["image_url"]["url"].split(",",1)[1]),img)
    def test_lost_post_not_resent_and_pause_hook(self):
        def stop(): raise Problem("paused","已暂停")
        with endpoint([None]) as reqs:
            for hook,code in ((stop,"paused"),(None,"unknown")):
                with self.assertRaises(Problem) as cm:
                    providers.submit(self.cfg,"video",video(),self.root,before_send=hook)
                self.assertEqual(cm.exception.code,code)
        self.assertEqual([r[0] for r in reqs],["POST"])
    def test_invalid_reference_version_range_audio_and_config(self):
        self.picture()
        self.cfg["providers"]["apimart"]["media_refs"]={hashlib.sha256(b"versionA").hexdigest():"asset://v1"}
        verified(self.cfg,"apimart")
        with endpoint([]) as reqs:
            for p in [video(duration=16),video(duration=3),video(refs=[
                        {"path":"ref.png","type":"image","role":"reference_image"}]),
                      video(refs=[{"path":"bad.wav","type":"audio","role":"reference_audio"}])]:
                with self.assertRaises(Problem): providers.submit(self.cfg,"video",p,self.root)
            self.cfg["providers"]["apimart"]["account_label"]="changed"
            with self.assertRaises(Problem) as cm: providers.submit(self.cfg,"video",video(),self.root)
            self.assertEqual(cm.exception.code,"provider_capability")
        self.assertEqual(reqs,[])
    def test_studio_snapshot_preserves_capability_hash_for_nested_refs(self):
        cfg = self.cfg
        cfg["providers"]["apimart"]["media_refs"] = {"b"*64:"asset://v2", "a"*64:"asset://v1"}
        verified(cfg, "apimart")
        restored = json.loads(encode_studio_config(cfg))
        self.assertEqual(providers.capability_fingerprint(cfg, "apimart"),
                         providers.capability_fingerprint(restored, "apimart"))
        providers.preflight(restored, "video", video())
        providers.preflight_reference_plan(restored, [{"type":"image","sha256":"a"*64}])
        with self.assertRaises(Problem):
            providers.preflight_reference_plan(restored, [{"type":"image"}])
        restored["video_provider"] = "ark"
        providers.preflight_reference_plan(restored, [{"type":"image"}])
        with self.assertRaises(Problem):
            providers.preflight_reference_plan(restored, [{"type":"audio"}])

    def test_apimart_reference_probes_run_before_sending(self):
        voice_bytes = self.sample("voice.wav", ["-f","lavfi","-i","sine=duration=15.2"])
        ok_voice = self.sample("brief.wav", ["-f","lavfi","-i","sine=duration=1"])
        short = self.sample("short.mp4", ["-f","lavfi","-i","color=size=640x480:duration=0.5",
                                         "-c:v","libx264","-threads","1","-movflags","faststart"])
        small = self.sample("small.mp4", ["-f","lavfi","-i","color=size=64x64:duration=2",
                                         "-c:v","libx264","-threads","1","-movflags","faststart"])
        okay = self.sample("okay.mp4", ["-f","lavfi","-i","color=size=640x480:duration=2",
                                        "-c:v","libx264","-threads","1","-movflags","faststart"])
        img = self.picture()
        self.cfg["providers"]["apimart"]["media_refs"] = {
            hashlib.sha256(b).hexdigest(): "asset://ref" + str(i)
            for i,b in enumerate((voice_bytes,short,small,okay,img,ok_voice))}
        verified(self.cfg, "apimart")
        with endpoint([(200,{"data":[{"task_id":"task1"}]})]) as reqs:
            for path in ("short.mp4","small.mp4"):
                with self.assertRaises(Problem):
                    providers.submit(self.cfg,"video",video(refs=[
                      {"path":path,"type":"video","role":"reference_video"}]),self.root)
            with self.assertRaises(Problem):
                providers.submit(self.cfg,"video",video(refs=[
                  {"path":"ref.png","type":"image","role":"reference_image"},
                  {"path":"voice.wav","type":"audio","role":"reference_audio"}]),self.root)
            self.assertEqual(reqs,[])
            self.assertEqual(providers.submit(self.cfg,"video",video(refs=[
                  {"path":"okay.mp4","type":"video","role":"reference_video"},
                  {"path":"brief.wav","type":"audio","role":"reference_audio"}]),
                  self.root)["task_id"],"task1")
        self.assertEqual(json.loads(reqs[0][3])["video_urls"],["asset://ref3"])
        self.assertEqual(json.loads(reqs[0][3])["audio_urls"],["asset://ref5"])

    def test_dns_tcp_tls_fail_before_post_and_before_send_guard(self):
        public = [(socket.AF_INET,socket.SOCK_STREAM,6,"",("93.184.216.34",443))]
        for stage in ("dns", "tcp", "tls"):
            with self.subTest(stage=stage):
                lookup = {"side_effect": socket.gaierror("fixture lookup failed")} if stage == "dns" else {
                    "return_value": public}
                sock = Mock()
                dial = {"side_effect": ConnectionRefusedError("fixture TCP refusal")} if stage == "tcp" else {
                    "return_value": sock}
                context = Mock()
                context.wrap_socket.side_effect = TimeoutError("fixture TLS handshake timed out")
                hook = Mock()
                with (patch.object(providers,"_transport",io.HttpTransport()),
                      patch.object(io.socket,"getaddrinfo",**lookup),
                      patch.object(io,"connect_address",**dial) as conn,
                      patch.object(io.ssl,"create_default_context",return_value=context),
                      patch.object(io._PinnedHTTPS,"request") as post):
                    with self.assertRaises(Problem) as cm:
                        providers.submit(self.cfg,"text",{"instructions":"只返回JSON","input":"本地样本"},
                                         self.root,before_send=hook)
                    self.assertEqual(cm.exception.code,"provider_connection")
                    self.assertIn("请求未发送",str(cm.exception))
                    hook.assert_not_called()
                    post.assert_not_called()
                    self.assertEqual(conn.call_count,0 if stage=="dns" else 1)
                    self.assertEqual(context.wrap_socket.call_count,1 if stage=="tls" else 0)
                if stage == "tls":
                    sock.close.assert_called_once()

    def test_after_send_write_failure_stays_unknown(self):
        hook = Mock(return_value=None)
        with endpoint([]) as reqs:
            class WriteFails(http.client.HTTPConnection):
                def request(self, *args, **kwargs):
                    raise BrokenPipeError("don't assume how many bytes reached the server")
            transport = providers._transport
            with patch.object(transport,"connection",side_effect=lambda url,hosts: (
                    WriteFails("127.0.0.1",transport.port,timeout=2),urlsplit(url))):
                with self.assertRaises(Problem) as cm:
                    providers.submit(self.cfg,"video",video(),self.root,before_send=hook)
        self.assertEqual(cm.exception.code,"unknown")
        hook.assert_called_once()
        self.assertEqual(reqs,[])

    def test_ark_submit_vetted_error_metadata_does_not_change_retry_handling(self):
        self.cfg["video_provider"] = "ark"
        rid = "123e4567-e89b-42d3-a456-426614174000"
        headers = {"X-REQUEST-ID":rid,"X-Not-Diagnostic":"secret-header"}
        cases = [(400,"InvalidParameter.TaskTypeMismatch","provider_rejected",502),
                 (429,"RateLimitExceeded.EndpointRPMExceeded","provider_rate_limited",429),
                 (503,"ServiceConnectionRefused","unknown",502),
                 (200,"InvalidParameter.UnsupportedParameter","unknown",502)]
        with endpoint([(status, {"error":{"code":wire_code,
                                         "message":"https://example.invalid/private?token=LEAK",
                                         "param":"private script or key"}},
                        headers) for status,wire_code,_,_ in cases] + [None]) as reqs:
            for status,wire_code,code,public_status in cases:
                with self.assertRaises(Problem) as cm:
                    providers.submit(self.cfg,"video",video(),self.root)
                err=cm.exception
                self.assertEqual((err.code,err.status),(code,public_status))
                self.assertEqual(err.diagnostic,{"http_status":status,
                                "provider_code":wire_code,"provider_request_id":rid})
                self.assertNotIn("LEAK",str(err))
            with self.assertRaises(Problem) as cm:
                providers.submit(self.cfg,"video",video(),self.root)
            self.assertEqual(cm.exception.code,"unknown")
            self.assertFalse(hasattr(cm.exception,"diagnostic"))
        self.assertEqual([entry[0] for entry in reqs],["POST"]*5)

    def test_ark_diagnostic_drops_unknown_values_and_key_or_payload_echo(self):
        self.cfg["video_provider"] = "ark"
        key_like_id = "123e4567-e89b-42d3-a456-426614174000"
        with (patch.dict(os.environ,TEST_RENREN_API_KEY=key_like_id),
              endpoint([
                (400,{"error":{"code":"InvalidParameter.sk-redacted","message":"sensitive raw body"}},
                 {"X-Request-Id":key_like_id}),
                (400,{"error":{"code":"InvalidParameter","message":"not retained"}},
                 {"X-Request-Id":"https://example.invalid/download?sig=private"}),
                (400,{"error":{"code":"NeverSeenDiagnosticCode"}},
                 {"X-Request-Id":"02"+"abcde12345"*5+"z"})]) as reqs):
            for expected in ({"http_status":400},{"http_status":400},{"http_status":400}):
                with self.assertRaises(Problem) as cm:
                    providers.submit(self.cfg,"video",
                       video(prompt="引用数据内容 InvalidParameter"),self.root)
                self.assertEqual(cm.exception.diagnostic,expected)
        self.assertEqual(len(reqs),3)

    def test_only_ark_submit_reads_diagnostics_not_polling_or_other_provider(self):
        mock=(400,{"error":{"code":"InvalidParameter"}},
              {"X-Request-Id":"123e4567-e89b-42d3-a456-426614174000"})
        with endpoint([mock,mock]) as reqs:
            with self.assertRaises(Problem) as cm:
                providers.submit(self.cfg,"video",video(),self.root)
            self.assertFalse(hasattr(cm.exception,"diagnostic"))
            self.cfg["video_provider"] = "ark"
            with self.assertRaises(Problem) as cm:
                providers.poll(self.cfg,"video","task1",self.root)
            self.assertEqual(cm.exception.code,"query_unavailable")
            self.assertFalse(hasattr(cm.exception,"diagnostic"))
        self.assertEqual([entry[0] for entry in reqs],["POST","GET"])

    def test_http_send_scope_covers_body_not_response_wait(self):
        lock = threading.Lock()
        held_inside_send = []
        lock_free_on_response = []

        class GuardedConnection(http.client.HTTPConnection):
            def request(self,*args,**kwargs):
                held_inside_send.append(lock.locked())
                return super().request(*args,**kwargs)
            def getresponse(self,*args,**kwargs):
                lock_free_on_response.append(not lock.locked())
                return super().getresponse(*args,**kwargs)

        @contextmanager
        def guard():
            with lock:
                yield

        with endpoint([None]) as reqs:
            transport = providers._transport
            def connection(target, hosts):
                return GuardedConnection("127.0.0.1",transport.port,timeout=2),urlsplit(target)
            with patch.object(transport,"connection",new=connection):
                with self.assertRaises(Problem) as cm:
                    providers.submit(self.cfg,"video",video(),self.root,before_send=guard)
        self.assertEqual(cm.exception.code,"unknown")
        self.assertEqual(held_inside_send,[True])
        self.assertEqual(lock_free_on_response,[True])
        self.assertEqual([r[0] for r in reqs],["POST"])

    def test_trial_bound_production_unchanged_one_post_and_honest_receipt(self):
        f = self.picture()
        kind = "image"
        payload = {"prompt":"试验素材","images":["ref.png"],"ratio":"9:16"}
        files = {"ref.png":hashlib.sha256(f).hexdigest()}
        self.cfg["providers"]["sunburst"]["evidence"]["account"] = []
        self.cfg["providers"]["sunburst"]["evidence"]["live"] = []
        approved = providers.trial_fingerprint(self.cfg,kind,payload,files)
        value = {"data":[{"b64_json":base64.b64encode(f).decode()}]}
        with endpoint([(200,value)]) as reqs:
            with self.assertRaises(Problem): providers.submit(self.cfg,kind,payload,self.root)
            with self.assertRaises(Problem):
                providers.trial_adapter(self.cfg,kind,{**payload,"ratio":"16:9"},approved,files)
            trial = providers.trial_adapter(self.cfg,kind,payload,approved,files)
            (self.root/"ref.png").write_bytes(b"not approved")
            with self.assertRaises(Problem): trial.submit(self.cfg,kind,payload,self.root)
            self.assertEqual(reqs,[])
            (self.root/"ref.png").write_bytes(f)
            res = trial.submit(self.cfg,kind,payload,self.root)
            with self.assertRaises(Problem): trial.submit(self.cfg,kind,payload,self.root)
            with self.assertRaises(Problem): providers.submit(self.cfg,kind,payload,self.root)
        self.assertEqual([r[0] for r in reqs],["POST"])
        receipt = providers.trial_evidence(self.cfg,kind,payload,res["result"],self.root,files_sha256=files)
        self.assertEqual(receipt["status"],"awaiting_review")
        self.assertEqual(receipt["exercised"],["image_edit"])
        self.assertTrue(receipt["protocol_checks"]["matches_dimensions"])
        self.assertNotIn("live", receipt)
        wrong = providers.trial_evidence(self.cfg,kind,{**payload,"ratio":"16:9"},res["result"],self.root,
                                        files_sha256=files)
        self.assertEqual(wrong["status"],"output_mismatch")

    def test_trial_plain_json_does_not_earn_strict_schema_capability(self):
        trial_data = {"instructions":"回传对象","input":"测试"}
        format_ = {"type":"object","properties":{"ok":{"type":"boolean"}},
                   "required":["ok"],"additionalProperties":False}
        response = {"status":"completed","output":[{"type":"message","content":[
            {"type":"output_text","text":'{"ok":true}'}]}]}
        malformed = {"status":"completed","output":[{"type":"message","content":[
            {"type":"output_text","text":'{"ok":1}'}]}]}
        strict = {**trial_data,"schema":format_}
        self.cfg["providers"]["sol"]["evidence"]["live"] = []
        self.cfg["providers"]["sol"]["evidence"]["account"] = []

        def run(payload):
            approval = providers.trial_fingerprint(self.cfg,"text",payload)
            adapter = providers.trial_adapter(self.cfg,"text",payload,approval)
            return adapter.submit(self.cfg,"text",payload,self.root)["result"]

        with endpoint([(200,response),(200,response),(200,malformed)]) as reqs:
            for schema in ({}, {**format_,"additionalProperties":True},
                           {**format_,"required":[]}, {**format_,"$ref":"ignored"},
                           {**format_,"properties":{"ok":{"type":"string","pattern":"X"}}}):
                with self.assertRaises(Problem): run({**trial_data,"schema":schema})
            self.assertEqual(reqs,[])
            plain = providers.trial_evidence(self.cfg,"text",trial_data,run(trial_data),self.root)
            checked = providers.trial_evidence(self.cfg,"text",strict,run(strict),self.root)
            with self.assertRaises(Problem) as cm: run(strict)
            self.assertEqual(cm.exception.code,"provider_output")
        formats = [json.loads(r[3])["text"]["format"] for r in reqs]
        self.assertEqual(formats[0],{"type":"json_object"})
        self.assertIs(formats[1]["strict"],True)
        self.assertEqual(formats[1]["schema"],format_)
        self.assertEqual(plain["exercised"],["text"])
        self.assertEqual(checked["exercised"],["structured_output","text"])
        self.assertIs(checked["protocol_checks"]["matches_schema"],True)
        bad = providers.trial_evidence(self.cfg,"text",strict,{"ok":1},self.root)
        self.assertEqual(bad["status"],"output_mismatch")

    def test_silent_trial_receipt_uses_audio_match_not_audio_presence(self):
        for has_audio in (False, True):
            with self.subTest(has_audio=has_audio):
                filename = "with_audio.mp4" if has_audio else "silent.mp4"
                options = ["-f","lavfi","-i","color=size=720x1280:duration=4"]
                if has_audio:
                    options += ["-f","lavfi","-i","sine=duration=4","-c:a","aac","-shortest"]
                else:
                    options += ["-an"]
                options += ["-c:v","libx264","-threads","1","-preset","ultrafast",
                            "-movflags","faststart"]
                data = self.sample(filename, options)
                receipt = providers.trial_evidence(
                    self.cfg, "video", video(audio=False),
                    {"path":filename,"sha256":hashlib.sha256(data).hexdigest()}, self.root)
                checks = receipt["protocol_checks"]
                self.assertIs(checks["has_audio"], has_audio)
                self.assertIs(checks["matches_audio"], not has_audio)
                self.assertTrue(checks["matches_dimensions"])
                self.assertTrue(checks["matches_duration"])
                self.assertEqual(receipt["status"], "output_mismatch" if has_audio else "awaiting_review")

    def test_redirect_and_dns_private_addresses_rejected(self):
        pub=(socket.AF_INET,socket.SOCK_STREAM,6,"",("93.184.216.34",443))
        local=(socket.AF_INET,socket.SOCK_STREAM,6,"",("127.0.0.1",443))
        with patch("socket.getaddrinfo",return_value=[pub,local]):
            with self.assertRaises(io.TransportError):
                io.secure_target("https://media.fixture.invalid/clip",{"media.fixture.invalid"})
        with endpoint([(302,{})]) as reqs:
            with self.assertRaises(Problem) as cm: providers.submit(self.cfg,"video",video(),self.root)
            self.assertEqual(cm.exception.code,"unknown")
        self.assertEqual(len(reqs),1)
    def test_tts_requires_complete_decodable_stream(self):
        buf=self.sample("speech.mp3",["-f","lavfi","-i","sine=frequency=500:duration=0.2"])
        cut=len(buf)//2
        partial=b"\n".join(json.dumps({"code":0,"data":base64.b64encode(x).decode()}).encode()
                           for x in (buf[:cut],buf[cut:]))
        with endpoint([(200,partial+b'\n{"code":20000000}'),(200,partial)]) as reqs:
            payload={"text":"示例","voice":"fixture-voice"}
            val=providers.submit(self.cfg,"tts",payload,self.root)["result"]
            self.assertEqual((self.root/val["path"]).read_bytes(),buf)
            with self.assertRaises(Problem) as cm: providers.submit(self.cfg,"tts",payload,self.root)
            self.assertEqual(cm.exception.code,"unknown")
        self.assertEqual(reqs[0][2]["X-Api-Resource-Id"],"seed-tts-2.0")
    def test_asr_binary_order_final_stable_and_dedup(self):
        yes={"text":"不是三号","definite":True,"start_time":20,"end_time":200,
             "additions":{"speaker_id":"2"}}
        no={**yes,"text":"是四号","definite":False}
        replies=deque([packet({"result":{"utterances":[no]}}),packet({"result":{"utterances":[yes]}}),
                       packet({"result":{"utterances":[yes]}},final=True)])
        sent=[]
        held=[]
        lock=threading.Lock()
        @contextmanager
        def guard():
            with lock:
                yield
        class Stream:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def recv(self,timeout): return replies.popleft()
            def send(self,b):
                sent.append(b)
                held.append(lock.locked())
        pcm=b"\x00\x00"*4000
        with patch.object(voice,"_connect_ws",return_value=Stream()):
            out=voice.stream_asr(pcm,voice.headers("fixture","volc.seedasr.sauc.duration"),guard)
        self.assertEqual(held,[True,False,False])
        self.assertEqual(out,[{"text":"不是三号","start_ms":20,"end_ms":200,"speaker":"2"}])
        self.assertEqual([x[:4].hex() for x in sent],["11101100","11200100","11220100"])
        self.assertEqual(b"".join(gzip.decompress(x[8:]) for x in sent[1:]),pcm)
        with self.assertRaises(ValueError): voice.parse_asr_packet(packet({},final=True)[:-1])
