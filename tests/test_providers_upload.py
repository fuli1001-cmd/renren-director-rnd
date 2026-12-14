"""No supplier contact: exercise exact multipart, URL boundary, validation, and trial scope."""
import hashlib
import json
import os
from pathlib import Path
import socket
import tempfile
import time
import unittest
from email import policy
from email.parser import BytesParser
from unittest.mock import patch

from renren import providers
from renren.errors import Problem
from test_providers_contract import endpoint, verified, video

PUBLIC = ("https://media.fixture.invalid/rand-image.png?key=private-fixture-only")
DNS = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34",443))]
_REAL_DNS = socket.getaddrinfo


def fixture_dns(host, *args, **kw):
    if host == "media.fixture.invalid":
        return DNS
    if host == "127.0.0.1":
        return _REAL_DNS(host, *args, **kw)
    raise AssertionError("test unexpectedly tried to resolve a non-fixture host")
IMAGE_CAP = "temporary_image_upload"
VIDEO_CAP = "temporary_first_frame"
KIND = "apimart_image_upload"


class UploadContractTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = providers.load_config(Path(__file__).resolve().parents[1]/"config.example.json")
        self.cfg.update(mode="live",video_provider="apimart")
        self.route = self.cfg["providers"]["apimart"]
        self.route.update(account_label="fixture", key_env="RR_TEST_KEY",
                          download_hosts=["media.fixture.invalid"],
                          reference_hosts=["media.fixture.invalid"],
                          temporary_image_upload=True)
        verified(self.cfg,"apimart")
        env = patch.dict(os.environ,RR_TEST_KEY="test-only")
        env.start()
        self.addCleanup(env.stop)
        from subprocess import run
        run(["ffmpeg","-v","error","-f","lavfi","-i","color=red:size=80x48",
             "-frames:v","1","-threads","1",str(self.root/"frame.png")],
            check=True,capture_output=True,timeout=10)
        self.image = (self.root/"frame.png").read_bytes()
        self.sha = hashlib.sha256(self.image).hexdigest()
        self.payload = {"path":"frame.png","source_sha256":self.sha,"source_version":"source-v1"}

    def answer(self, **override):
        def respond(h,raw):
            self.assertIn("multipart/form-data",h["Content-Type"])
            mime = "Content-Type: " + h["Content-Type"]+"\r\nMIME-Version: 1.0\r\n\r\n"
            message = BytesParser(policy=policy.default).parsebytes(mime.encode()+raw)
            part, = list(message.iter_parts())
            self.assertEqual(part.get_param("name",header="content-disposition"),"file")
            filename = part.get_filename()
            self.assertRegex(filename,r"^frame-[a-f0-9]{32}\.png$")
            self.assertEqual(part.get_payload(decode=True),self.image)
            self.assertEqual(h["Authorization"],"Bearer test-only")
            stamp=int(time.time())
            return 200,{"url":PUBLIC,"filename":filename,"content_type":"image/png","file_type":"image",
                       "bytes":len(self.image),"created_at":stamp,"retention_days":3,
                       "expires_at":stamp+259200, **override}
        return respond

    def readout(self, result):
        return {"path":self.payload["path"],"type":"image","role":"first_frame",
                "upload_receipt":result}

    def test_upload_then_sole_frame_video_different_requests_and_private_url(self):
        accepted = (200,{"data":[{"task_id":"vid1"}]})
        pending = (200,{"data":{"id":"vid1","status":"pending"}})
        with patch("renren.adapters.io.socket.getaddrinfo",side_effect=fixture_dns), endpoint([
                self.answer(),accepted,pending,pending]) as reqs:
            record = providers.submit(self.cfg,KIND,self.payload,self.root)
            result = record["result"]
            self.assertEqual(record["usage"]["cost_usd"],0)
            self.assertFalse(result["charged"])
            self.assertEqual(result["source_sha256"],self.sha)
            self.assertNotIn(PUBLIC,json.dumps(record))
            secret = self.root/result["path"]
            self.assertRegex(result["path"],r"^provider-results/[a-f0-9]{32}\.upload\.json$")
            self.assertEqual(secret.stat().st_mode & 0o777,0o600)
            self.assertEqual(json.loads(secret.read_text())["url"],PUBLIC)
            self.assertEqual(hashlib.sha256(secret.read_bytes()).hexdigest(),result["sha256"])
            providers.validate_upload_receipt(self.cfg,self.root,self.readout(result))
            task = providers.submit(self.cfg,"video",video(refs=[self.readout(result)]),self.root)["task_id"]
            self.assertEqual(task,"vid1")
            for _ in range(2):
                self.assertEqual(providers.poll(self.cfg,"video",task,self.root)["status"],"pending")
        self.assertEqual([(x[0],x[1]) for x in reqs],[
            ("POST","/v1/uploads/images?retention_days=3"),("POST","/v1/videos/generations"),
            ("GET","/v1/tasks/vid1"),("GET","/v1/tasks/vid1")])
        encoded = json.loads(reqs[1][3])
        self.assertEqual(encoded["image_urls"],[PUBLIC])
        self.assertNotIn("image_with_roles",encoded)
        self.assertNotIn("upload_receipt",encoded)
        self.assertNotIn("source-v1",json.dumps(encoded))

    def test_default_fingerprint_and_no_upload_for_legacy_asset_off_mock_ark(self):
        self.route.pop("temporary_image_upload")
        original = providers.capability_fingerprint(self.cfg,"apimart")
        self.route["temporary_image_upload"] = False
        self.assertEqual(providers.capability_fingerprint(self.cfg,"apimart"),original)
        self.route["temporary_image_upload"] = True
        self.assertNotEqual(providers.capability_fingerprint(self.cfg,"apimart"),original)
        with endpoint([(200,{"data":[{"task_id":"ordinary"}]})]) as reqs:
            for mode, route, enabled in [
                ("mock","apimart",True),("live","ark",True),("live","apimart",False)]:
                self.cfg.update(mode=mode,video_provider=route)
                self.route["temporary_image_upload"]=enabled
                verified(self.cfg,"apimart")
                with self.assertRaises(Problem):
                    providers.submit(self.cfg,KIND,self.payload,self.root)
            self.cfg.update(mode="live",video_provider="apimart")
            self.route.update(media_refs={self.sha:"asset://reviewed-portrait"},temporary_image_upload=False)
            verified(self.cfg,"apimart")
            providers.submit(self.cfg,"video",video(refs=[{
                "path":"frame.png","type":"image","role":"reference_image"}]),self.root)
        self.assertEqual([x[1] for x in reqs],["/v1/videos/generations"])

    def test_preflight_blocks_mixed_plan_unproven_gates_and_corrupt_source(self):
        planned = {"type":"image","role":"first_frame","temporary_upload":True}
        providers.preflight_reference_plan(self.cfg,[planned])
        providers.first_frame_preflight(self.cfg,video())
        self.route["evidence"]["live"].remove(IMAGE_CAP)
        with self.assertRaises(Problem):
            providers.first_frame_preflight(self.cfg,video())
        verified(self.cfg,"apimart")
        with endpoint([]) as reqs:
            for case in ([planned,planned],[{**planned,"role":"reference_image"}]):
                with self.assertRaises(Problem): providers.preflight_reference_plan(self.cfg,case)
            with self.assertRaises(Problem):
                providers.submit(self.cfg,"video",video(temporary_first_frame={}),self.root)
            with self.assertRaises(Problem):
                providers.submit(self.cfg,KIND,{**self.payload,"source_sha256":"0"*64},self.root)
            os.link(self.root/"frame.png",self.root/"leak.png")
            with self.assertRaises(Problem):
                providers.submit(self.cfg,KIND,self.payload,self.root)
            (self.root/"leak.png").unlink()
            (self.root/"linked.png").symlink_to("frame.png")
            with self.assertRaises(Problem):
                providers.submit(self.cfg,KIND,{**self.payload,"path":"linked.png"},self.root)
        self.assertEqual(reqs,[])

    def test_bad_metadata_private_hosts_and_lost_reply_all_unknown_once(self):
        unsafe = self.answer(url="https://127.0.0.1/f.png")
        cases = [self.answer(retention_days=7),self.answer(bytes=5),
                 self.answer(expires_at=int(time.time())+299),unsafe,None]
        with patch("renren.adapters.io.socket.getaddrinfo",side_effect=fixture_dns), endpoint(cases) as reqs:
            for _ in cases:
                with self.assertRaises(Problem) as cm:
                    providers.submit(self.cfg,KIND,self.payload,self.root)
                self.assertEqual(cm.exception.code,"unknown")
                self.assertNotIn(PUBLIC,str(cm.exception))
        self.assertEqual(len(reqs),len(cases))
        self.assertFalse((self.root/"provider-results").exists())

    def test_charged_record_saved_and_no_video_supported_after_expiry_or_tamper(self):
        billed = {"charged":True,"bytes":len(self.image),"cost_usd":0.01,
                  "price_per_gb_usd":1.2,"retention_days":3}
        with patch("renren.adapters.io.socket.getaddrinfo",side_effect=fixture_dns), endpoint([
                self.answer(overage=billed),self.answer()]) as reqs:
            charged = providers.submit(self.cfg,KIND,self.payload,self.root)
            self.assertTrue(charged["result"]["charged"])
            self.assertEqual(charged["usage"]["cost_usd"],0.01)
            with self.assertRaises(Problem):
                providers.submit(self.cfg,"video",video(refs=[self.readout(charged["result"])]),self.root)
            result = providers.submit(self.cfg,KIND,self.payload,self.root)["result"]
            with patch("renren.providers.time.time",return_value=result["expires_at"]-1):
                with self.assertRaises(Problem):
                    providers.submit(self.cfg,"video",video(refs=[self.readout(result)]),self.root)
            (self.root/"frame.png").write_bytes(b"replaced source")
            with self.assertRaises(Problem):
                providers.submit(self.cfg,"video",video(refs=[self.readout(result)]),self.root)
        self.assertEqual([x[1] for x in reqs],["/v1/uploads/images?retention_days=3"]*2)

    def test_durably_reviewed_charge_allows_same_valid_receipt(self):
        billed = {"charged":True,"bytes":len(self.image),"cost_usd":0.01,
                  "price_per_gb_usd":1.2,"retention_days":3}
        with patch("renren.adapters.io.socket.getaddrinfo",side_effect=fixture_dns), endpoint([
                self.answer(overage=billed),(200,{"data":[{"task_id":"v1"}]})]) as reqs:
            result = providers.submit(self.cfg,KIND,self.payload,self.root)["result"]
            with self.assertRaises(Problem):
                providers.submit(self.cfg,"video",video(refs=[self.readout(result)]),self.root)
            # This bit is minted/verified by Studio's durable lineage/charge gate.
            ref = {**self.readout(result),"charge_verified":True}
            self.assertEqual(providers.submit(self.cfg,"video",video(refs=[ref]),self.root)["task_id"],"v1")
        self.assertEqual(len(reqs),2)

    def test_exact_owned_trial_proof_required_and_does_not_approve_video(self):
        files = {"frame.png":self.sha}
        for field in ("account","live"):
            self.route["evidence"][field]=[]
        sha = providers.trial_fingerprint(self.cfg,KIND,self.payload,files)
        with self.assertRaises(Problem):
            providers.trial_adapter(self.cfg,KIND,self.payload,sha,files)
        trial = providers.trial_adapter(self.cfg,KIND,self.payload,sha,files,trusted_temporary=True)
        with patch("renren.adapters.io.socket.getaddrinfo",side_effect=fixture_dns), endpoint([self.answer()]) as reqs:
            result = trial.submit(self.cfg,KIND,self.payload,self.root)["result"]
            with self.assertRaises(Problem): trial.submit(self.cfg,KIND,self.payload,self.root)
        proof = providers.trial_evidence(self.cfg,KIND,self.payload,result,self.root,files_sha256=files)
        self.assertEqual(proof["exercised"],[IMAGE_CAP])
        self.assertEqual(proof["status"],"awaiting_review")
        self.assertNotIn(PUBLIC,json.dumps(proof))
        self.assertEqual(len(reqs),1)

    def test_versioned_edits_and_vision_do_not_transmit_changed_inputs(self):
        with endpoint([]) as reqs:
            identity={"images":["frame.png"],"images_sha256":{"frame.png":"0"*64}}
            ai = self.cfg["providers"]
            for name in ("sol","sunburst"):
                ai[name].update(account_label="fixture",key_env="RR_TEST_KEY")
                verified(self.cfg,name)
            with self.assertRaises(Problem):
                providers.submit(self.cfg,"image",{**identity,"ratio":"9:16","prompt":"修正"},self.root)
            with self.assertRaises(Problem):
                providers.submit(self.cfg,"vision",{**identity,"instructions":"核验","input":"角色"},self.root)
        self.assertEqual(reqs,[])
