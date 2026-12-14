import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from renren import director, providers
from renren.adapters import io
from renren.dotenv import load_for_startup
from renren.errors import Problem
from renren.studio import Studio
from test_studio import draft


class StartupEstimateTests(unittest.TestCase):
    def sample_config(self):
        c = providers.load_config(Path(__file__).resolve().parents[1] / "config.example.json")
        c["mode"] = "live"
        c["providers"]["sol"]["account_label"] = "offline-test"
        return c

    def test_live_draft_runs_one_strict_request_and_checks_reply(self):
        form = dict(story="\u96ea\u843d\u3002",
                    title="Test",style="\u6c34\u5f69",ratio="9:16")
        story = form["story"]
        good = director._mock(form,story)
        good.pop("coverage")
        good.update(style=form["style"],stop=story)
        good["beats"][0]["source"]=story
        for ok in (True,False):
            with self.subTest(ok=ok), tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ,{"OPENAI_API_KEY":"fixture-token"}):
                    c = self.sample_config()
                    req = draft()
                    req["form"] = form.copy()
                    response = {"status":"completed","output":[{"type":"message","content":[
                        {"type":"output_text","text":json.dumps(good if ok else {"unexpected":True})}]}]}
                    seen=[]
                    def fake(method,url,hosts,headers,body,*,before_send,**kwargs):
                        self.assertEqual((method,url),("POST","https://api.openai.com/v1/responses"))
                        with before_send():
                            seen.append(io.decode_json(body))
                        return 200,{},io.encode_json(response)
                    studio = Studio(Path(tmp),c)
                    studio.start()
                    try:
                        with patch.object(providers._transport,"request",side_effect=fake):
                            if ok:
                                result=studio.estimate(req)
                                self.assertLess(result["low_ms"],result["high_ms"])
                                self.assertEqual(studio.estimate(req),result)
                            else:
                                with self.assertRaises(Problem) as err:
                                    studio.estimate(req)
                                self.assertEqual(err.exception.code,"provider_output")
                            self.assertEqual(len(seen),1)
                            self.assertIs(seen[0]["text"]["format"]["strict"],True)
                            self.assertFalse(c["providers"]["sol"]["evidence"]["live"])
                            with studio.store.tx(False) as db:
                                self.assertEqual(db.execute("SELECT count(*) FROM estimates").fetchone()[0],int(ok))
                    finally: studio.close()

    def test_estimate_path_does_not_enable_other_provider_calls(self):
        cfg=self.sample_config()
        payload={"input":"test","instructions":"test",
                 "schema":{"type":"object","properties":{"ok":{"type":"boolean"}},
                           "required":["ok"],"additionalProperties":False}}
        with patch.dict(os.environ,{"OPENAI_API_KEY":"fixture-token"}):
            with self.assertRaises(Problem):
                providers.preflight(cfg,"text",payload)
            for kind,bad in [("text",dict(payload,images=["file.png"])),
                              ("text",dict(payload,complex=True)),("video",payload)]:
                with self.assertRaises(Problem):
                    providers.preflight_estimate(cfg,kind,bad)

    def test_dotenv_only_live_private_and_literal(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ,{},clear=True):
            p=Path(temp)/".env"
            p.write_text("OPENAI_API_KEY='literal$token'\nARK_API_KEY=choice==\n")
            p.chmod(0o600)
            config=self.sample_config()
            load_for_startup({"mode":"mock"},Path(temp)/"ordinary.json")
            self.assertNotIn("OPENAI_API_KEY",os.environ)
            os.environ["OPENAI_API_KEY"]="override"
            load_for_startup(config,Path(temp)/"live.json")
            self.assertEqual(os.environ["OPENAI_API_KEY"],"override")
            self.assertEqual(os.environ["ARK_API_KEY"],"choice==")
            del os.environ["OPENAI_API_KEY"]
            load_for_startup(config,Path(temp)/"live.json")
            self.assertEqual(os.environ["OPENAI_API_KEY"],"literal$token")
            p.chmod(0o644)
            with self.assertRaises(Problem): load_for_startup(config,Path(temp)/"live.json")
            alt=Path(temp)/"symlink"
            alt.symlink_to(p)
            with self.assertRaises(Problem): load_for_startup(config,env_file=alt)
            p.chmod(0o600)
            p.write_text("PATH=untrusted\n")
            with self.assertRaises(Problem): load_for_startup(config,env_file=p)
