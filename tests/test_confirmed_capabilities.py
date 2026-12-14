"""Strict text reuses the real, confirmed intake, never a different service's evidence."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from renren import pipeline, providers
from renren.errors import Problem
from renren.rules import board, live
from renren.rules.contract import ask, schema
from renren.storage import encode, find
from renren.studio import Context, Studio
from test_director import WitnessProvider
from test_providers_contract import endpoint, verified, video


def respond(headers, body):
    req = json.loads(body)
    assert req["text"]["format"]["strict"] and req["store"] is False
    payload = {"input":req["input"][0]["content"][0]["text"]}
    result = WitnessProvider("frame_success").submit({}, "text", payload, None)["result"]
    return 200, {"status":"completed","output":[{"type":"message","content":[
        {"type":"output_text","text":json.dumps(result)}]}]}


class Capabilities(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        cfg = providers.load_config(Path(__file__).resolve().parents[1] / "config.example.json")
        cfg.update(mode="live")
        for route in cfg["providers"].values():
            route.update(account_label="offline",key_env="TEST_OFFLINE_KEY")
        cfg["providers"]["apimart"].update(download_hosts=["media.fixture.invalid"],
                                             reference_hosts=["media.fixture.invalid"],
                                             temporary_image_upload=True)
        env = patch.dict(os.environ, TEST_OFFLINE_KEY="test-fixture-only")
        env.start()
        self.addCleanup(env.stop)
        self.studio = Studio(self.root,cfg)
        self.studio.store.start()  # Drive the production steps synchronously.
        self.addCleanup(self.studio.close)
        self.creation = {"draft":str(uuid.uuid4()),"revision":3,
                         "form":{"story":"雨落。雨停。","title":"","style":"自动","ratio":"9:16"}}
        with endpoint([respond]) as sent:
            self.creation.update(self.studio.estimate(self.creation))
            self.assertEqual(len(sent),1)
        self.wid = self.studio.confirm(self.creation)["id"]

    def context(self):
        with self.studio.store.tx(False) as db:
            row = find(db,self.wid)
            estimate = db.execute("SELECT data FROM estimates WHERE id=?",(row["confirmed"],)).fetchone()
        return Context(self.studio,row,self.studio.store.files/self.wid), json.loads(estimate[0])

    def test_same_work_planning_review_and_recut_without_an_extra_probe(self):
        ctx, estimate = self.context()
        with endpoint([respond]*3) as sent:
            ctx.preflight("text",{"instructions":"剪辑","input":"慢","schema":schema(live.EDIT)})
            board.prepare(ctx,estimate,"9:16")
            answer = ask(ctx,"recut:s001","剪辑建议",{"issues":["慢"]},live.EDIT)
            self.assertEqual(answer["choice"],"trim")
            self.assertEqual(len(sent),3)
            self.assertEqual([json.loads(s[3])["model"] for s in sent],["gpt-6.2-sol"]*3)
            with self.studio.store.tx(False) as db:
                self.assertFalse(db.execute("SELECT 1 FROM trial_reviews").fetchone())
        with endpoint([]) as sent:
            again,estimate = self.context()
            board.prepare(again,estimate,"9:16")
            self.assertEqual(sent,[])

    def test_resume_original_card_stops_at_distinct_media_capability(self):
        self.studio._failure(self.wid,Problem("provider_capability","旧版本没有认可预估"))
        self.studio.action(self.wid,"resume")
        with endpoint([respond,respond]) as sent, patch("renren.media.preflight"):
            with self.studio._lease(self.wid) as root:
                self.studio._run(self.wid,root)
            self.assertEqual([s[1] for s in sent],["/v1/responses"]*2)
        with self.studio.store.tx(False) as db:
            w = find(db,self.wid)
            self.assertEqual(w["phase"],"making:检查参考与制作条件")
            self.assertEqual(w["block"],"provider_capability")
            self.assertIn("video_720p",w["message"])
            nodes = [a[0] for a in db.execute("SELECT node FROM attempts ORDER BY stamp")]
            self.assertEqual(nodes,["intake","screenplay","board:review"])

    def test_combined_first_frame_requires_both_upload_and_video_not_unrelated_roles(self):
        cfg = self.studio.config
        verified(cfg,"apimart")
        ctx,_ = self.context()
        planned = video(refs=[{"type":"image","role":"first_frame",
                               "path":"provider-results/dry.png","temporary_upload":True}])
        needed = ["portrait","native_audio","video_720p","temporary_first_frame","first_frame"]
        with self.studio.store.tx() as db:
            db.execute("INSERT INTO trial_reviews VALUES (?,?,?,?,?,0)",
                       (self.wid,"apimart",providers.capability_fingerprint(cfg,"apimart"),
                        encode(needed),"仅试拍"))
        with self.assertRaises(Problem) as missing:
            ctx.preflight("video",planned)
        self.assertEqual(missing.exception.code,"trial_required")
        with self.studio.store.tx() as db:
            db.execute("UPDATE trial_reviews SET capabilities=?",
                       (encode(needed+["temporary_image_upload"]),))
        ctx.preflight("video",planned)
        with self.assertRaises(Problem):
            ctx.preflight("video",dict(planned,audio=False))

    def test_reconfirmation_reuses_intake_only_for_same_story(self):
        _,estimate = self.context()
        with self.assertRaises(Problem) as err:
            pipeline._timing(estimate,12000,exported=False)
        with self.studio.store.tx() as db:
            self.studio._propose(db,find(db,self.wid),err.exception)
            d = db.execute("SELECT * FROM drafts WHERE parent IS NOT NULL").fetchone()
        self.studio.action(self.wid,"reconfirm",dict(self.creation,draft=d["draft"],revision=0,estimate_id=d["latest"]))
        ctx,_ = self.context()
        with endpoint([respond]) as sent:
            ask(ctx,"recut:s001","剪辑建议",{"issues":["慢"]},live.EDIT)
            self.assertEqual(len(sent),1)
        with self.studio.store.tx() as db:
            data = dict(err.exception.proposal,title="被替换的故事")
            db.execute("UPDATE estimates SET data=? WHERE id=?",(encode(data),d["latest"]))
        with endpoint([]) as sent, self.assertRaises(Problem):
            ask(ctx,"recut:s002","剪辑建议",{"issues":["慢"]},live.EDIT)
        self.assertFalse(sent)

    def test_rejected_response_does_not_count_as_valid_storyboard(self):
        ctx, estimate = self.context()
        bad = {"status":"completed","output":[{"type":"message","content":[
            {"type":"output_text","text":'{"ok":true}'}]}]}
        with endpoint([(200,bad)]) as sent, self.assertRaises(Problem) as error:
            board.prepare(ctx,estimate,"9:16")
        self.assertEqual(error.exception.code,"provider_output")
        self.assertEqual(len(sent),1)

    def test_proof_is_rechecked_before_sending(self):
        ctx, estimate = self.context()
        sent = []
        def changed(*args,before_send,**kw):
            with self.studio.store.tx() as db:
                db.execute("UPDATE heads SET review=1 WHERE node='intake'")
            with before_send():
                sent.append(True)
        with patch.object(providers._transport,"request",side_effect=changed), self.assertRaises(Problem) as err:
            board.prepare(ctx,estimate,"9:16")
        self.assertEqual(err.exception.code,"provider_capability")
        self.assertFalse(sent)
        with self.studio.store.tx(False) as db:
            row = db.execute("SELECT state,counted FROM attempts WHERE node='screenplay'").fetchone()
            self.assertEqual(tuple(row),("unsent",0))

    def test_missing_or_stale_proof_fails_closed_without_sending(self):
        ctx,estimate = self.context()
        with self.studio.store.tx() as db:
            self.assertTrue(ctx._confirmed_intake(db))
            for change in ["UPDATE attempts SET counted=0","UPDATE attempts SET state='unknown'",
                           "UPDATE attempts SET route='astra'","UPDATE versions SET status='failed' WHERE node='intake'",
                           "DELETE FROM inspections","UPDATE versions SET scope='other'",
                           "UPDATE versions SET identity='different'","UPDATE heads SET review=1"]:
                with self.subTest(change=change):
                    db.execute("SAVEPOINT broken")
                    db.execute(change)
                    self.assertFalse(ctx._confirmed_intake(db))
                    db.execute("ROLLBACK TO broken")
                    db.execute("RELEASE broken")
            db.execute("DELETE FROM inspections")
        with endpoint([]) as sent, self.assertRaises(Problem) as error:
            board.prepare(ctx,estimate,"9:16")
        self.assertEqual(error.exception.code,"provider_capability")
        self.assertFalse(sent)

    def test_strict_text_not_transferable(self):
        ctx,_ = self.context()
        inputs = {"instructions":"核对","input":"核对","schema":schema({"ok":bool})}
        with endpoint([]) as sent:
            for kind,payload in (("text",dict(inputs,complex=True)), ("text",dict(inputs,refs=["ref"])),
                                 ("text",{"instructions":"核对","input":"核对"}),
                                 ("image",{"prompt":"画面","ratio":"9:16"}), ("video",video())):
                with self.subTest(kind=kind), self.assertRaises(Problem):
                    ctx.call("check",kind,payload)
            with self.assertRaises(Problem):
                ctx.preflight("vision",dict(inputs,images=["planned"]))
            self.studio.config["providers"]["sol"]["account_label"]="changed"
            with self.assertRaises(Problem):
                ctx.call("screenplay","text",inputs)
            self.assertFalse(sent)

    def test_reuse_current_verified_config_without_changing_cache_identity(self):
        cfg = self.studio.config
        frozen,_ = self.context()
        before = frozen._identity("image",{"prompt":"雨"},{})
        verified(cfg,"sunburst")
        runtime,_ = self.context()
        self.assertEqual(before,runtime._identity("image",{"prompt":"雨"},{}))
        self.assertEqual(frozen.config["providers"]["sunburst"]["evidence"]["live"],[])
        with self.assertRaises(Problem) as missing:
            runtime.preflight("image",{"prompt":"雨","ratio":"9:16"})
        self.assertEqual(missing.exception.code,"trial_required")
        with self.studio.store.tx() as db:
            db.execute("INSERT INTO trial_reviews VALUES (?,?,?,?,?,0)",
                       (self.wid,"sunburst",providers.capability_fingerprint(cfg,"sunburst"),
                        encode(["image_generation"]),"已检验"))
        current,_ = self.context()
        current.preflight("image",{"prompt":"雨","ratio":"9:16"})
        with self.assertRaises(Problem):
            current.preflight("image",{"prompt":"雨","ratio":"9:16","images":["dry"]})
        cfg["providers"]["sunburst"]["account_label"]="different"
        verified(cfg,"sunburst")
        changed,_ = self.context()
        with self.assertRaises(Problem):
            changed.preflight("image",{"prompt":"雨","ratio":"9:16"})
