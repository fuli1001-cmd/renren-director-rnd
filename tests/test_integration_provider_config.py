"""Truth-in-config checks. Only the local test endpoint is contacted."""

from base64 import b64decode
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from renren import maintenance, providers
from renren.errors import Problem
from test_integration_http import PROJECT
from test_providers_contract import endpoint


class ProviderConfig(unittest.TestCase):
    def test_release_config_starts_mock_and_can_preview_an_exact_text_trial(self):
        source = PROJECT / "config.example.json"
        config = providers.load_config(source)
        self.assertEqual(config["mode"], "mock")
        for name, route in config["providers"].items():
            with self.subTest(route=name):
                self.assertEqual(route["evidence"]["account"], [])
                self.assertEqual(route["evidence"]["live"], [])
                self.assertIsNone(route["evidence"]["configuration_sha256"])
        config["mode"] = "live"
        config["providers"]["sol"]["account_label"] = "只用于离线预览"
        payload = json.loads((PROJECT / "docs" / "trial-text.example.json").read_text(encoding="utf-8"))
        schema = payload["payload"]["schema"]
        self.assertEqual(schema["required"], ["ok"])
        self.assertIs(schema["additionalProperties"], False)
        with tempfile.TemporaryDirectory(prefix="renren-trial-preview-") as temp:
            folder = Path(temp)
            local = folder / "config.json"
            request = folder / "request.json"
            local.write_text(json.dumps(config), encoding="utf-8")
            request.write_text(json.dumps(payload), encoding="utf-8")
            args = ["--data", str(folder / "isolated"), "trial",
                    "--config", str(local), "--request", str(request)]
            with endpoint([]) as calls:
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(maintenance.main(args), 0)
                tip = json.loads(out.getvalue())
                self.assertEqual(tip["route"], "sol")
                self.assertRegex(tip["trial_sha256"], r"^[a-f0-9]{64}$")
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertNotEqual(maintenance.main(args + ["--approve", "0" * 64]), 0)
                self.assertEqual(calls, [])
        with self.assertRaises(Problem):
            providers.preflight(config, "text", payload["payload"])

    def test_sol_loopback_proxy_requires_new_local_trial_approval(self):
        config = providers.load_config(PROJECT / "config.example.json")
        self.assertTrue(all("http_proxy" not in route for route in config["providers"].values()))
        config["mode"] = "live"
        config["providers"]["sol"]["account_label"] = "fixture-only"
        prior_apimart = providers.capability_fingerprint(config, "apimart")
        with tempfile.TemporaryDirectory(prefix="renren-sol-proxy-preview-") as temp:
            folder = Path(temp)
            local = folder / "config.json"
            args = ["--data", str(folder / "ledger"), "trial", "--config", str(local),
                    "--request", str(PROJECT / "docs" / "trial-text.example.json")]

            def preview():
                local.write_text(json.dumps(config), encoding="utf-8")
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(maintenance.main(args), 0)
                info=json.loads(out.getvalue())
                self.assertEqual(info["route"], "sol")
                return info["trial_sha256"]

            with endpoint([]) as calls:
                direct = preview()
                config["providers"]["sol"]["http_proxy"] = "http://127.0.0.1:7890"
                proxied = preview()
                self.assertNotEqual(direct, proxied)
                self.assertEqual(providers.capability_fingerprint(config, "apimart"), prior_apimart)
                self.assertEqual(providers.load_config(local)["providers"]["sol"]["http_proxy"],
                                 "http://127.0.0.1:7890")
                with contextlib.redirect_stderr(io.StringIO()) as refused:
                    self.assertNotEqual(maintenance.main(args + ["--approve", direct]), 0)
                self.assertIn("未提交", refused.getvalue())
                self.assertEqual(calls, [])

    def test_ark_proxy_changes_only_its_own_trial_fingerprint(self):
        config = providers.load_config(PROJECT / "config.example.json")
        self.assertNotIn("http_proxy", config["providers"]["ark"])
        config.update(mode="live", video_provider="ark")
        config["providers"]["ark"]["account_label"] = "loopback-fixture-only"
        unaffected = {route: providers.capability_fingerprint(config, route)
                      for route in ("sol", "astra", "sunburst", "flare", "apimart")}
        with tempfile.TemporaryDirectory(prefix="renren-ark-proxy-preview-") as temp:
            folder = Path(temp)
            local = folder / "config.json"
            request = folder / "request.json"
            job = {"kind":"video","payload":{
                "prompt":"完全虚构的空景，纸风车转动。", "ratio":"9:16",
                "duration":4, "audio":False, "refs":[],
            }}
            request.write_text(json.dumps(job), encoding="utf-8")
            args = ["--data", str(folder / "ledger"), "trial", "--config", str(local),
                    "--request", str(request)]

            def preview():
                local.write_text(json.dumps(config), encoding="utf-8")
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(maintenance.main(args), 0)
                info = json.loads(out.getvalue())
                self.assertEqual(info["route"], "ark")
                return info["trial_sha256"]

            with endpoint([]) as calls:
                direct = preview()
                config["providers"]["ark"]["http_proxy"] = "http://127.0.0.1:7890"
                proxy = preview()
                self.assertNotEqual(direct, proxy)
                for route, fingerprint in unaffected.items():
                    self.assertEqual(providers.capability_fingerprint(config, route), fingerprint)
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertNotEqual(maintenance.main(args + ["--approve", direct]), 0)
                self.assertIn("未提交", err.getvalue())
                self.assertEqual(calls, [])
                for illegal in ("http://localhost:7890", "http://10.0.0.2:7890",
                                "http://127.0.0.1:7890/?target=example.invalid"):
                    config["providers"]["ark"]["http_proxy"] = illegal
                    local.write_text(json.dumps(config), encoding="utf-8")
                    with self.subTest(invalid_proxy=illegal), self.assertRaises(Problem):
                        providers.load_config(local)
                self.assertEqual(calls, [])

    def test_video_contract_resolution_ratio_sound_and_existing_reference_versions(self):
        # One transparent pixel; exact private bytes must reach the test endpoint.
        raw = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMB/UpvLykAAAAASUVORK5CYII=")
        sha = hashlib.sha256(raw).hexdigest()
        config = providers.load_config(PROJECT / "config.example.json")
        config["mode"] = "live"
        with tempfile.TemporaryDirectory(prefix="renren-config-contract-") as temp:
            root = Path(temp)
            (root / "reference.png").write_bytes(raw)
            for route, ratio in (("ark", "9:16"), ("ark", "16:9"),
                                 ("apimart", "9:16"), ("apimart", "16:9")):
                config["video_provider"] = route
                settings = config["providers"][route]
                settings.update(key_env="RENREN_FAKE_TRIAL_KEY",
                                account_label="只用于离线传输测试",
                                download_hosts=["media.fixture.invalid"])
                if route == "apimart":
                    settings["media_refs"] = {sha: "asset://v1"}
                response = ({"data":[{"task_id":"example-1"}]} if route == "apimart" else {"id":"example-1"})
                for audio in (False, True):
                    with self.subTest(route=route, ratio=ratio, audio=audio):
                        payload = {"prompt":"样本，不用于作品", "ratio":ratio, "duration":5,
                                   "audio":audio, "refs":[{"path":"reference.png","type":"image",
                                                            "role":"reference_image"}]}
                        refs = {"reference.png": sha}
                        approval = providers.trial_fingerprint(config, "video", payload, refs)
                        with patch.dict(os.environ, RENREN_FAKE_TRIAL_KEY="test-transport-only"), endpoint([(200,response)]) as calls:
                            adapter = providers.trial_adapter(config, "video", payload, approval, refs)
                            result = adapter.submit(config, "video", payload, root)
                            self.assertEqual(result["status"], "pending")
                            self.assertEqual(result["task_id"], "example-1")
                            self.assertEqual(result["request_id"], "request-fixture")
                        sent, = calls
                        body = json.loads(sent[3])
                        self.assertEqual(body["resolution"], "720p")
                        self.assertEqual(body["duration"], 5)
                        self.assertIs(body["generate_audio"], audio)
                        self.assertEqual(body["size" if route == "apimart" else "ratio"], ratio)
                        if route == "apimart":
                            self.assertEqual(body["image_urls"], ["asset://v1"])
                        else:
                            value = body["content"][1]["image_url"]["url"]
                            self.assertEqual(b64decode(value.split(",", 1)[1]), raw)


if __name__ == "__main__":
    unittest.main()
