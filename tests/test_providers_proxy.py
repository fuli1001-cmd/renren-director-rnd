"""Real CONNECT and separately verified TLS against a local-only test proxy."""
import base64
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import shutil
import socketserver
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from renren import providers
from renren.adapters import io
from renren.errors import Problem
from test_providers_contract import verified, video

OFFICIAL = "api.openai.com"
TOKEN = "only-inside-verified-tls"
_REAL_SSL_CONTEXT = ssl.create_default_context


def _bytes_line(file):
    return file.readline(8192)


def _message(file):
    first = _bytes_line(file)
    fields = {}
    for _ in range(30):
        row = _bytes_line(file)
        if row in (b"\r\n",b"\n",b""):
            break
        k,v=row.strip().split(b":",1)
        fields[k.strip().lower()]=v.strip()
    return first, fields


@contextmanager
def fake_connect(server_tls=None, connect_code=200, response_for=None):
    events = []
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            connect_line, connect_headers = _message(self.rfile)
            events.append(("connect",connect_line,connect_headers))
            self.wfile.write(f"HTTP/1.1 {connect_code} fixture\r\n\r\n".encode("ascii"))
            if connect_code != 200:
                return
            try:
                with server_tls.wrap_socket(self.connection,server_side=True) as sock:
                    with sock.makefile("rb") as stream:
                        method, fields = _message(stream)
                        data = stream.read(int(fields.get(b"content-length",b"0")))
                        events.append(("application",method,fields,data))
                        path = method.split()[1]
                        if response_for is not None:
                            result = response_for(connect_line,method,fields,data)
                        elif path == b"/v1/responses":
                            result = {"status":"completed","output":[{"type":"message","content":[
                                {"type":"output_text","text":'{"ok":true}'}]}]}
                        else:
                            result = {"data":[{"b64_json":fields[b"accept-fixture-image"].decode("ascii")}]}
                        if result is None:
                            return  # The server accepted the request bytes but lost the response.
                        body = result if isinstance(result,bytes) else json.dumps(result).encode("utf-8")
                        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: "+str(len(body)).encode("ascii")
                                     +b"\r\nConnection: close\r\n\r\n"+body)
            except (ssl.SSLError, OSError):
                return  # A deliberate TLS verification failure must not produce an HTTP POST.
    server = socketserver.TCPServer(("127.0.0.1",0),Handler)
    thread = threading.Thread(target=server.serve_forever,args=(.01,),daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", events
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class _ProxyTestBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        env=patch.dict(os.environ,TEST_PROXY_OPENAI_KEY=TOKEN)
        env.start()
        self.addCleanup(env.stop)
        self.cfg=providers.load_config(Path(__file__).resolve().parents[1]/"config.example.json")
        self.cfg["mode"]="live"
        for route in ("sol","astra","sunburst","flare"):
            self.cfg["providers"][route].update(account_label="fixture",key_env="TEST_PROXY_OPENAI_KEY")
            verified(self.cfg,route)
        self.form={"instructions":"返回 JSON","input":"虚构样例"}

    def tls_pair(self, subject, other_names=()):
        if not shutil.which("openssl"):
            self.skipTest("the local CONNECT certificate fixture requires openssl")
        crt=self.root/"fixture.crt"
        key=self.root/"fixture.key"
        subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes",
                        "-subj","/CN="+subject,"-addext","subjectAltName="+
                        ",".join("DNS:"+name for name in (subject,*other_names)),
                        "-days","1","-keyout",str(key),"-out",str(crt)],
                        check=True,capture_output=True,timeout=20)
        server=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(crt,key)
        return server,_REAL_SSL_CONTEXT(cafile=str(crt))

class ProviderProxyTests(_ProxyTestBase):
    def test_only_per_route_literal_local_url_and_old_fallback_fingerprint(self):
        route=self.cfg["providers"]["sol"]
        base=providers.capability_fingerprint(self.cfg,"sol")
        original_trial=providers.trial_fingerprint(self.cfg,"text",self.form)
        route["http_proxy"]=None
        self.assertEqual(providers.capability_fingerprint(self.cfg,"sol"),base)
        self.assertEqual(providers.trial_fingerprint(self.cfg,"text",self.form),original_trial)
        for invalid in ("http://localhost:7890","HTTPS://127.0.0.1:7890","https://127.0.0.1:7890",
                        "http://127.0.0.1:0","http://127.0.0.1:07890","http://127.0.0.1:65536",
                        "http://127.0.0.1:7890/","http://127.0.0.1:7890?x=1",
                        "http://u:p@127.0.0.1:7890","http://127.0.0.2:7890","http://[::1]:7890",
                        "http://127.0.0.1:7890\n",True):
            with self.subTest(invalid=invalid):
                route["http_proxy"]=invalid
                with self.assertRaises(Problem):
                    providers.preflight(self.cfg,"text",self.form)
        self.assertEqual(io.loopback_http_proxy_port("http://127.0.0.1:1"),1)
        self.assertEqual(io.loopback_http_proxy_port("http://127.0.0.1:65535"),65535)
        route["http_proxy"]="http://127.0.0.1:7890"
        proxy_hash=providers.capability_fingerprint(self.cfg,"sol")
        self.assertNotEqual(proxy_hash,base)
        self.assertNotEqual(providers.trial_fingerprint(self.cfg,"text",self.form),original_trial)
        with self.assertRaises(Problem):
            providers.trial_adapter(self.cfg,"text",self.form,original_trial)
        # No proxy configuration may be attached to any non-OpenAI route.
        for name in ("apimart","asr","tts"):
            other=self.cfg["providers"][name]
            other["http_proxy"]=None
            with self.assertRaises(Problem):
                providers._check_route_config(name,other)

    def test_local_connect_has_no_key_tls_is_verified_and_only_post_is_tunneled(self):
        server,client=self.tls_pair(OFFICIAL)
        sni=[]
        server.set_servername_callback(lambda sock, hostname, ctx: sni.append(hostname))
        route=self.cfg["providers"]["sol"]
        with fake_connect(server) as (proxy,events):
            route["http_proxy"]=proxy
            verified(self.cfg,"sol")
            hook=Mock(side_effect=lambda: nullcontext())
            with (patch.object(io.ssl,"create_default_context",return_value=client),
                  patch.object(io,"secure_target",side_effect=AssertionError("no direct fallback"))):
                result=providers.submit(self.cfg,"text",self.form,self.root,before_send=hook)
            hook.assert_called_once()
            self.assertEqual(result["result"],{"ok":True})
        self.assertEqual(sni,[OFFICIAL])
        self.assertEqual([e[0] for e in events],["connect","application"])
        self.assertEqual(events[0][1],b"CONNECT api.openai.com:443 HTTP/1.1\r\n")
        self.assertEqual(events[0][2],{b"host":b"api.openai.com:443"})
        self.assertEqual(events[1][1],b"POST /v1/responses HTTP/1.1\r\n")
        self.assertEqual(events[1][2][b"authorization"],b"Bearer "+TOKEN.encode("ascii"))
        self.assertNotIn(TOKEN,repr(events[0]))

    def test_proxy_can_tunnel_only_fixed_methods_and_destinations(self):
        forbidden=[
            ("GET","https://api.openai.com/v1/responses"),
            ("POST","https://api.openai.com/v1/audio/speech"),
            ("POST","https://api.openai.com/v1/responses?user=1"),
            ("POST","https://api.apimart.ai/v1/images/generations"),
            ("GET","https://api.apimart.ai/v1/account"),
            ("POST","https://api.apimart.ai/v1/videos/generations?other=1"),
            ("POST","https://getapib.org/result.mp4"),
            ("POST","https://api.openai.com:444/v1/responses"),
            ("POST","http://api.openai.com/v1/responses"),
        ]
        with patch.object(io,"connect_address") as connect:
            for method,url in forbidden:
                with self.subTest(method=method,url=url),self.assertRaises(io.ConnectError):
                    io.HttpTransport().request(method,url,{OFFICIAL,"api.apimart.ai"},
                                               http_proxy="http://127.0.0.1:7890")
            connect.assert_not_called()

    def test_apimart_video_proxy_scope_is_fixed(self):
        hosts={"api.apimart.ai","getapib.org"}
        auth={"Authorization": "Bearer test"}
        for method, url, headers, body in (
            ("POST","https://api.apimart.ai/v1/videos/generations",auth,b"{}"),
            ("GET","https://api.apimart.ai/v1/tasks/task_123",auth,None),
            ("GET","https://getapib.org/video.mp4",None,None),
        ):
            self.assertEqual(io._proxy_destination(method,url,hosts,headers,body).scheme,"https")
        for url, headers in (("https://getapib.org/video.mp4",auth),
                             ("https://unknown.example/video.mp4",None)):
            with self.assertRaises(ValueError):
                io._proxy_destination("GET",url,hosts|{"unknown.example"},headers,None)

    def test_proxy_refusal_and_wrong_tls_name_never_fallback_or_post(self):
        wrong,trusts_wrong=self.tls_pair("not.openai.com")
        for context,code in ((None,403),(wrong,200)):
            with self.subTest(connect_status=code), fake_connect(context,code) as (proxy,events):
                route=self.cfg["providers"]["sol"]
                route["http_proxy"]=proxy
                verified(self.cfg,"sol")
                hook=Mock()
                with (patch.object(io.ssl,"create_default_context",return_value=trusts_wrong),
                      patch.object(io,"secure_target",side_effect=AssertionError("no direct fallback"))):
                    with self.assertRaises(Problem) as cm:
                        providers.submit(self.cfg,"text",self.form,self.root,before_send=hook)
                self.assertEqual(cm.exception.code,"provider_connection")
                hook.assert_not_called()
                self.assertEqual([e[0] for e in events],["connect"])

    def test_each_openai_image_route_passes_its_own_proxy_only_for_image_post(self):
        target=self.root/"pixel.png"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=size=20x20",
                        "-frames:v","1","-threads","1",str(target)],
                       check=True,capture_output=True,timeout=10)
        data={"data":[{"b64_json":base64.b64encode(target.read_bytes()).decode("ascii")}]}
        capture=Mock(return_value=(200,{},json.dumps(data).encode("utf-8")))
        for route,proxy in (("sunburst","http://127.0.0.1:7890"),("flare","http://127.0.0.1:7891")):
            self.cfg["providers"][route]["http_proxy"]=proxy
            verified(self.cfg,route)
        with patch.object(providers._transport,"request",capture):
            for fast in (False,True):
                for edit in (False,True):
                    providers.submit(self.cfg,"image",{"prompt":"合成色块","ratio":"9:16","fast":fast,
                                  "images":["pixel.png"] if edit else []},self.root)
        entries=[(c.args[0],c.args[1],c.kwargs["http_proxy"]) for c in capture.call_args_list]
        self.assertEqual(entries,[
            ("POST","https://api.openai.com/v1/images/generations","http://127.0.0.1:7890"),
            ("POST","https://api.openai.com/v1/images/edits","http://127.0.0.1:7890"),
            ("POST","https://api.openai.com/v1/images/generations","http://127.0.0.1:7891"),
            ("POST","https://api.openai.com/v1/images/edits","http://127.0.0.1:7891")])


class ArkProxyTests(_ProxyTestBase):
    def setUp(self):
        super().setUp()
        self.cfg["video_provider"] = "ark"
        self.route = self.cfg["providers"]["ark"]
        self.route.update(account_label="fixture-ark",key_env="TEST_PROXY_OPENAI_KEY",
                          download_hosts=sorted(io.ARK_RESULT_HOSTS))
        verified(self.cfg,"ark")

    @staticmethod
    def signed(host):
        return f"https://{host}/fixtures/item.mp4?X-Tos-Algorithm=TOS4-HMAC-SHA256&X-Tos-Signature="+"a"*64

    def test_ark_proxy_identity_is_opt_in_and_old_approval_is_not_reused(self):
        baseline = providers.capability_fingerprint(self.cfg,"ark")
        frozen = providers.trial_fingerprint(self.cfg,"video",video())
        self.route["http_proxy"] = None
        self.assertEqual(providers.capability_fingerprint(self.cfg,"ark"),baseline)
        self.assertEqual(providers.trial_fingerprint(self.cfg,"video",video()),frozen)
        self.route["http_proxy"] = "http://127.0.0.1:7890"
        self.assertNotEqual(providers.capability_fingerprint(self.cfg,"ark"),baseline)
        self.assertNotEqual(providers.trial_fingerprint(self.cfg,"video",video()),frozen)
        with self.assertRaises(Problem):
            providers.trial_adapter(self.cfg,"video",video(),frozen)
        self.route["http_proxy"] = "http://other.invalid:7890"
        with self.assertRaises(Problem):
            providers.preflight(self.cfg,"video",video())

    def test_ark_connect_api_post_polls_and_both_signed_download_hosts_without_key(self):
        names = sorted(io.ARK_RESULT_HOSTS)
        server,client = self.tls_pair(io.ARK_TASK_HOST,names)
        cert_names = []
        server.set_servername_callback(lambda sock,name,ctx:cert_names.append(name))
        clip = self.root/"fixture.mp4"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=size=64x64:duration=0.2",
                        "-an","-c:v","libx264","-movflags","faststart",str(clip)],
                       check=True,capture_output=True,timeout=10)
        mp4 = clip.read_bytes()
        cases = iter([{"id":"made1"}, {"id":"made1","status":"running"},
                      {"id":"made1","status":"succeeded","content":{"video_url":self.signed(names[0])}},
                      mp4,
                      {"id":"made1","status":"succeeded","content":{"video_url":self.signed(names[1])}},
                      mp4])
        def response(*args):
            return next(cases)
        with fake_connect(server,response_for=response) as (proxy,events):
            self.route["http_proxy"] = proxy
            verified(self.cfg,"ark")
            hook = Mock(side_effect=nullcontext)
            with (patch.object(io.ssl,"create_default_context",return_value=client),
                  patch.object(io,"secure_target",side_effect=AssertionError("no direct outbound attempt"))):
                start = providers.submit(self.cfg,"video",video(),self.root,before_send=hook)
                self.assertEqual(start["task_id"],"made1")
                self.assertEqual(providers.poll(self.cfg,"video","made1",self.root)["status"],"pending")
                for _ in names:
                    receipt = providers.poll(self.cfg,"video","made1",self.root)
                    self.assertEqual((self.root/receipt["result"]["path"]).read_bytes(),mp4)
            hook.assert_called_once()
        self.assertEqual(cert_names,[io.ARK_TASK_HOST]*3+[names[0],io.ARK_TASK_HOST,names[1]])
        connects = [r for r in events if r[0]=="connect"]
        requests = [r for r in events if r[0]=="application"]
        for record,name in zip(connects,cert_names,strict=True):
            authority = (name+":443").encode("ascii")
            self.assertEqual(record[1],b"CONNECT "+authority+b" HTTP/1.1\r\n")
            self.assertEqual(record[2],{b"host":authority})
        self.assertEqual([r[1].split()[0] for r in requests],[b"POST"]+[b"GET"]*5)
        self.assertTrue(requests[0][1].startswith(b"POST /api/v3/contents/generations/tasks "))
        self.assertEqual(json.loads(requests[0][3])["model"],"doubao-seedance-2-0-260128")
        for request,name in zip(requests,cert_names,strict=True):
            if name in names:
                self.assertNotIn(b"authorization",request[2])
                self.assertIn(b"X-Tos-Signature",request[1])
            else:
                self.assertEqual(request[2][b"authorization"],("Bearer "+TOKEN).encode())

    def test_ark_transport_rejects_unsigned_or_unapproved_or_credentialed_result_hosts(self):
        good = sorted(io.ARK_RESULT_HOSTS)[0]
        bad = "outside.fixture.invalid"
        tests = [
            ("GET",self.signed(good),{bad},None,None),
            ("GET",self.signed(bad),{good,bad},None,None),
            ("GET",self.signed(good),{good},{"Authorization":"Bearer test-only"},None),
            ("GET","https://"+good+"/x.mp4",{good},None,None),
            ("POST",self.signed(good),{good},None,b""),
            ("GET",self.signed(good).replace(good,good+"@127.0.0.1"),{good},None,None),
            ("GET",self.signed(good)+"#secret",{good},None,None),
            ("GET","https://"+io.ARK_TASK_HOST+io.ARK_TASK_PATH,{io.ARK_TASK_HOST},None,None),
            ("GET","https://"+io.ARK_TASK_HOST+io.ARK_TASK_PATH+"/task1?other=true",
             {io.ARK_TASK_HOST},None,None),
            ("GET","https://"+io.ARK_TASK_HOST+io.ARK_TASK_PATH+"/bad%2fpath",
             {io.ARK_TASK_HOST},None,None),
        ]
        with patch.object(io,"connect_address") as dial:
            for method,url,hosts,headers,body in tests:
                with self.assertRaises(io.ConnectError):
                    io.HttpTransport().request(method,url,hosts,headers,body,
                                               http_proxy="http://127.0.0.1:7890")
            dial.assert_not_called()

    def test_ark_intersection_rejects_extra_configured_cdn_without_direct_fallback(self):
        server,client = self.tls_pair(io.ARK_TASK_HOST)
        other = "custom.fixture.invalid"
        self.route["download_hosts"] = [other]
        reply = {"id":"known1","status":"succeeded","content":{"video_url":self.signed(other)}}
        with fake_connect(server,response_for=lambda *args:reply) as (proxy,events):
            self.route["http_proxy"] = proxy
            verified(self.cfg,"ark")
            with (patch.object(io.ssl,"create_default_context",return_value=client),
                  patch.object(io,"secure_target",side_effect=AssertionError("no fallback"))):
                with self.assertRaises(Problem) as cm:
                    providers.poll(self.cfg,"video","known1",self.root)
            self.assertEqual(cm.exception.code,"query_unavailable")
        self.assertEqual([event[0] for event in events],["connect","application"])


    def test_ark_lost_response_after_tunneled_post_is_unknown_and_not_resent(self):
        server,client = self.tls_pair(io.ARK_TASK_HOST)
        with fake_connect(server,response_for=lambda *args:None) as (proxy,events):
            self.route["http_proxy"] = proxy
            verified(self.cfg,"ark")
            hook = Mock(side_effect=nullcontext)
            with (patch.object(io.ssl,"create_default_context",return_value=client),
                  patch.object(io,"secure_target",side_effect=AssertionError("no fallback"))):
                with self.assertRaises(Problem) as cm:
                    providers.submit(self.cfg,"video",video(),self.root,before_send=hook)
            self.assertEqual(cm.exception.code,"unknown")
            hook.assert_called_once()
        self.assertEqual([event[0] for event in events],["connect","application"])
        self.assertTrue(events[1][1].startswith(b"POST "))
