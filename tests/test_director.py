"""No keys, network, customer data or real acceptance claims."""
import json
import os
import hashlib
from copy import deepcopy
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from renren import director, pipeline, providers
from renren.errors import Problem
from renren.storage import fingerprint
from renren.studio import Studio
from renren.rules import board, live, sound


def form(text, **kw):
    return {"title":"","style":"自动","ratio":"9:16","story":text,**kw}


class Offline:
    config = {"mode":"mock"}
    def quality(self,*args): pass
    def node(self,key): return {"version":"1"}
    def step(self,k,p,f): return f()
    def call(self,*a): raise AssertionError("Unexpected network")


class IntakeTests(unittest.TestCase):
    def estimate(self,story,**kw):
        return director.estimate(form(story,**kw),Offline())

    def test_well_defined_open_end_and_no_followup(self):
        story = "她听见身后有人说‘等一下’，手停在门把上。画面切黑。不交代声音来自谁。全片没有配乐。"
        e = self.estimate(story)
        self.assertEqual(e["plan"]["stop"],"画面切黑")
        self.assertEqual(e["plan"]["text"],story)
        self.assertEqual(e["plan"]["beats"][0]["lines"],["等一下"])
        self.assertTrue(e["title"])
        self.assertEqual(self.estimate("星落。",title=" 雨 ")["title"]," 雨 ")

    def test_gap(self):
        for story,why in [("修表铺里发生了一件怪事。","missing_plot"),("他匆忙归来，然后……","missing_end"),
                          ("她拿出一张车票，但结尾没想好。","missing_end"),(" ","invalid_form")]:
            with self.subTest(story),self.assertRaises(Problem) as caught:
                self.estimate(story)
            self.assertEqual(caught.exception.code,why)
        with self.assertRaises(Problem):
            self.estimate("雪落。",ratio="4:3")

    def test_screen_duration_not_story_clock(self):
        text = "剪纸动画。倒计时十秒，纸船落入水中。"
        a,b = self.estimate(text), self.estimate("成片至少90秒。"+text)
        self.assertEqual(a,b)
        self.assertEqual(a["style"],"剪纸动画")
        self.assertIn("倒计时十秒",b["plan"]["text"])
        self.assertEqual(self.estimate(text,style="油画")["style"],"油画")

    def test_segmentation(self):
        beats = self.estimate("她在候车厅接通电话，目光转向窗外。" * 18)["plan"]["beats"]
        self.assertGreater(len(beats),10)
        self.assertTrue(all(4000<=b["duration_ms"]<=15000 for b in beats))

    def test_timing_repair_keeps_ending_and_dialogue(self):
        shots = reference_board()["shots"]
        clips = [dict(in_ms=0,out_ms=4000,observed=[],approved_ms=[0,4000]) for _ in shots]
        old = deepcopy(clips)
        shorter = live._adjust_length({"low_ms":7500,"high_ms":7900},{"shots":shots},clips,8000)
        self.assertLess(shorter[0]["out_ms"],4000)
        self.assertEqual(shorter[-1],old[-1])
        self.assertEqual(old,clips)
        clips[0]["observed"].append({"end_ms":3990})
        self.assertIsNone(live._adjust_length({"low_ms":7500,"high_ms":7900},{"shots":shots},clips,8000))

    def test_interval_uses_real_export(self):
        estimate={"low_ms":55000,"high_ms":65000}
        pipeline._timing(estimate,63000)
        with self.assertRaises(Problem) as caught:
            pipeline._timing(estimate,67000)
        self.assertEqual(caught.exception.code,"reconfirm")
        self.assertEqual(caught.exception.proposal["actual_ms"],67000)
        self.assertEqual(estimate["high_ms"],65000)

    def test_asr_does_not_add_missing_negation(self):
        line = {"speaker":"小周","text":"我没说"}
        s = {"start_ms":55,"end_ms":500,"text":"我说"}
        for recognition in [[s],[dict(s,text="我没说",definite=False)], [dict(s,text="我没说",confidence=.3)]]:
            with self.assertRaises(Problem):
                sound.match([line],recognition,4000)
        self.assertEqual(sound.match([line],[dict(s,text="我没"),dict(s,text="说。",start_ms=510,end_ms=850)],4000)[0]["end_ms"],850)
        with self.assertRaises(Problem):
            sound.match([],[s],4000)

    def test_no_wrong_role_or_unmeasured_lips(self):
        with self.assertRaises(Problem):
            sound.match([{"speaker":"甲","text":"去"},{"speaker":"乙","text":"好"}],
                        [{"text":"去","start_ms":0,"end_ms":300,"speaker":"3"},
                         {"text":"好","start_ms":400,"end_ms":700,"speaker":"3"}],2000)
        with self.assertRaises(Problem):
            sound._offset({"voice_activity":[{"time_ms":120,"value":1}],
                           "mouth_motion":[{"time_ms":500,"value":.1}]})


def reference_board():
    usage = dict(asset="林地",view="全景",fixed="林中小径",variable="天空")
    first = dict(beat=1,scene="晨",description="雨落",subject="雨",duration_ms=4000,camera="固定全景",
                 blocking="沿林道",cut="地面溅水",sound="静默",music="无",on_screen=[],lines=[],uses=[usage],
                 states=[dict(asset="林地",field="地面",before="干",after="湿",cause="降雨",at_ms=500)],
                 clues=[],question="地面是否湿了",cue="雨落",cue_ms=400,response="水花",reaction_ms=650,
                 risks=["movement"],audio=False,sound_essential=False)
    second = dict(first,beat=2,description="雨停",states=[],question="雨是否停了",cue="云散",response="放晴")
    return dict(viewpoint="外部",reveal="渐变",rhythm="舒缓",palette="青灰",soundscape="安静",
                assets=[dict(name="林地",kind="place",identity="林中小径",voice="无",
                             views=[dict(view="全景",details="左侧松树")])],
                scenes=[dict(name="晨",place="林地",want="观察",resistance="雨",action="雨落",
                             change="湿地",map="松树→小径")],shots=[first,second],beds=[])


class WitnessProvider:
    """Loopback-free adapter. Only the production controller, cache and gates are real."""
    def __init__(self,bad=""):
        self.bad = bad
        self.calls = []
        self.videos = []
        self.rejects = 0

    def preflight(self,cfg,kind,payload):
        if self.bad=="complex_vision" and providers.profile(cfg,kind,payload)=="astra":
            providers.preflight(cfg,kind,payload)
    def preflight_reference_plan(self,cfg,refs):
        if self.bad=="capability":
            raise Problem("capability","图像不能传入")
        if self.bad.startswith("frame_"):
            providers.preflight_reference_plan(cfg,refs)
    profile = staticmethod(providers.profile)
    capability_fingerprint = staticmethod(providers.capability_fingerprint)

    def first_frame_preflight(self,cfg,payload):
        assert cfg["providers"]["apimart"]["temporary_image_upload"] and not payload["refs"]

    def validate_upload_receipt(self,cfg,root,ref):
        assert ref["role"]=="first_frame" and ref["type"]=="image"
        assert fingerprint(root/ref["path"])==ref["upload_receipt"]["source_sha256"]

    def submit(self,cfg,kind,payload,root):
        self.calls.append(kind)
        body = json.loads(payload["input"]) if "input" in payload else {}
        if kind=="apimart_image_upload":
            result = dict(file(root,"provider-results/fake.upload.json"),
                          source_sha256=payload["source_sha256"],source_version=payload["source_version"],
                          expires_at=int(time.time())+3600,charged=False)
        elif kind=="image" and self.bad.startswith("frame_"):
            (root/"provider-results").mkdir(exist_ok=True)
            result = file(root,"provider-results/approved-fixture.png")
        elif kind in ("image","video"):
            media_file = root/("simulated-"+str(len(self.calls)))
            media_file.write_text(kind+str(len(self.calls)))
            result = {"path":media_file.name,"sha256":fingerprint(media_file)}
            if kind=="video":
                self.videos.append(payload)
        elif "story" in body:
            result = {"gap":"none","question":"","genre":"观察","title":"雨","style":"写实",
                      "stop":"雨停","preserve":["雨停"],"beats":[
                          dict(source=part,action_ms=2800,pause_ms=500,overlap_ms=0,lines=[],turn=part)
                          for part in ["雨落。","雨停。"]]}
        elif "checks" in body:
            times = body["observed_times_ms"] or [0]
            result = {"findings":[dict(check=c,verdict="supported",at_ms=times[len(times)//2],
                                     observation="离线样本观测",answer="仅用于测试",correction="") for c in body["checks"]]}
            if self.bad=="asset" and "身份、轮廓、材质及视角细节" in body["checks"]:
                result["findings"] = []
            if self.bad=="frame_wrongproof":
                for proof in result["findings"]:
                    if proof["check"].startswith("仅有应用生成的虚构画面"):
                        proof.update(verdict="wrong",correction="不使用未核对的人物肖像")
            if self.bad=="repair" and "地面是否湿了" in body["checks"] and "interval" in body["data"] and not self.rejects:
                result["findings"][0].update(verdict="wrong",correction="保持地面潮湿")
                self.rejects += 1
            if self.bad=="cut" and "地面是否湿了" in body["checks"] and "previous" in body["data"] and not self.rejects:
                result["findings"][0].update(verdict="wrong",correction="从开始处去掉100毫秒")
                self.rejects += 1
        elif "issues" in body:
            result = dict(choice="trim",reason="去掉冒头空帧",trim_start_ms=100,trim_end_ms=0,
                          audio_offset_ms=0,gain_db=0,brightness=0,contrast=1,saturation=1)
        else:
            result = reference_board()
            if self.bad.startswith("frame_"):
                for shot in result["shots"]:
                    shot["first_frame"] = {"asset":"林地","view":"全景"}
                if self.bad=="frame_multi":
                    # Entire plan must be checked before even the first shot buys an image.
                    shot = result["shots"][1]
                    result["assets"].append(dict(name="雨伞",kind="prop",identity="绿色伞",
                                                 voice="无",views=[dict(view="近景",details="扫过地面")]))
                    shot["uses"] = [*shot["uses"],dict(asset="雨伞",view="近景",fixed="颜色",variable="角度")]
                if self.bad=="frame_unspecified":
                    result["shots"][1]["first_frame"] = {"asset":"","view":""}
            if self.bad=="complex_vision":
                result["scenes"].append(dict(result["scenes"][0],name="午",change="雨停"))
                result["shots"][1]["scene"]="午"
            if self.bad=="essential":
                result["shots"][0]["sound_essential"]=True
            if self.bad=="sequence" and "repair" not in body:
                result["shots"][0]["reaction_ms"]=15
        return {"status":"done","result":result,"usage":{}}


def file(root,name):
    path=root/name
    path.write_text(name)
    return {"path":name,"sha256":fingerprint(path)}


def fake_probe(root,path):
    return dict(width=720,height=1280,video_codec="h264",audio_codec="aac",has_audio=True,
                mock=False,duration_ms=7900 if path=="film7900" else 8000,frames_count=192)


def fake_obs(root,path,**kw):
    duration=4000 if path.startswith("simulated") else fake_probe(root,path)["duration_ms"]
    return dict(frames=[dict(path=path,time_ms=t) for t in range(0,duration,200)],audio=None,
                measurements=dict(mock=False,has_audio=False,video_duration_ms=duration,duration_ms=duration,
                video_start_ms=0,voice_activity=[{"rms_dbfs":-120}],sound_field=[
                    dict(time_ms=t,left_dbfs=-120,right_dbfs=-120) for t in range(0,duration,100)],frames=[]))


def fake_finish(root,clips,*a,**kw):
    elapsed, cuts = 0, []
    for c in clips:
        end = elapsed+c["out_ms"]-c["in_ms"]
        cuts.append(dict(c,start_ms=elapsed,end_ms=end))
        elapsed = end
    movie = file(root,"film"+str(elapsed))
    return dict(video=movie["path"],sha256=movie["sha256"],duration_ms=elapsed,thumb=file(root,"cover")["path"],
                srt=None,report={"timeline":cuts,"loudness":{}})


class Orchestration(unittest.TestCase):
    def run_fake(self,fault=""):
        adapter = WitnessProvider(fault)
        with tempfile.TemporaryDirectory() as dir, patch.multiple(pipeline.media,
              preflight=lambda: True,observe=fake_obs,probe=fake_probe,finish=fake_finish,
              animatic=lambda root,*a:file(root,"animatic")):
            cfg = dict(mode="live",video_provider="ark")
            if fault.startswith("frame_"):
                route = {"temporary_image_upload":True,"reference_hosts":["fixture.invalid"]}
                cfg = dict(mode="live",video_provider="apimart",providers={"apimart":route})
                if fault=="frame_mapped":
                    sha = hashlib.sha256(b"provider-results/approved-fixture.png").hexdigest()
                    route["media_refs"] = {sha:"asset://fake-vetted-first-frame"}
            if fault=="complex_vision":
                route = dict(model="gpt-6.2-astra",key_env="RENREN_TEST_ONLY_ASTRA",
                             account_label="fixture", evidence={
                                 k:["structured_output","text"] for k in ("documented","contract","account","live")})
                cfg["providers"] = {"astra":route}
                route["evidence"]["configuration_sha256"] = providers.capability_fingerprint(cfg,"astra")
            s = Studio(Path(dir),cfg,providers=adapter)
            s.store.start()
            try:
                req = dict(draft=str(uuid.uuid4()),revision=0,form=form("雨落。雨停。"))
                result = s.estimate(req)
                self.assertEqual(adapter.calls,["text"])
                work = s.confirm(dict(req,estimate_id=result["estimate_id"]))["id"]
                with s.store.tx(False) as db:
                    row = db.execute("SELECT * FROM works WHERE id=?",(work,)).fetchone()
                from renren.studio import Context
                root = s.store.files/work
                ctx = Context(s,row,root)
                with s.store.tx(False) as db:
                    e = json.loads(db.execute("SELECT data FROM estimates WHERE id=?",(row["confirmed"],)).fetchone()[0])
                if fault=="complex_vision":
                    with self.assertRaises(Problem) as rejection:
                        pipeline.produce(e,ctx)
                    self.assertEqual(rejection.exception.code,"provider_capability")
                    self.assertIn("vision",rejection.exception.message)
                    self.assertEqual(ctx.node("board:review")["status"],"passed")
                    self.assertEqual(adapter.calls,["text"]*3)
                    return
                if fault in ("frame_multi","frame_unspecified"):
                    with self.assertRaises(Problem) as rejection:
                        pipeline.produce(e,ctx)
                    self.assertEqual(rejection.exception.code,"provider_capability")
                    self.assertFalse({"image","video","apimart_image_upload"}.intersection(adapter.calls))
                    return
                if fault in ("asset","capability","essential","frame_wrongproof"):
                    with self.assertRaises(Problem):
                        pipeline.produce(e,ctx)
                    self.assertNotIn("video",adapter.calls)
                    self.assertNotIn("apimart_image_upload",adapter.calls)
                    if fault in ("capability","essential"):
                        self.assertNotIn("image",adapter.calls)
                    return
                result = pipeline.produce(e,ctx)
                self.assertIn(result["duration_ms"],[8000,7900])
                self.assertEqual(result["report"]["trials"],["s001"])
                self.assertEqual(len(adapter.videos),3 if fault=="repair" else 2)
                self.assertEqual(len(adapter.videos[0]["refs"]),1)
                self.assertIn("固定全景",adapter.videos[0]["prompt"])
                if fault in ("frame_success","frame_mapped"):
                    with_upload = fault=="frame_success"
                    self.assertEqual(adapter.calls.count("apimart_image_upload"),int(with_upload))
                    self.assertEqual(adapter.calls.count("image"),1)
                    for request in adapter.videos:
                        self.assertEqual(request["refs"][0]["role"],"first_frame")
                        self.assertEqual("upload_receipt" in request["refs"][0],with_upload)
                    self.assertEqual(ctx.node("plan:s001")["result"]["shot"]["uses"],
                                     reference_board()["shots"][0]["uses"])
                    node = ctx.node("shot:s001")
                    if with_upload:
                        self.assertEqual(node["inputs"]["refs"],[])
                        proof = node["inputs"]["temporary_first_frame"]
                        self.assertEqual(proof["sha256"],ctx.node("asset:0:0")["result"]["sha256"])
                        self.assertNotIn("upload_receipt",repr(node))
                    else:
                        self.assertNotIn("temporary_first_frame",node["inputs"])
                if fault=="repair":
                    self.assertIn("局部修正",adapter.videos[1]["prompt"])
                if fault=="cut":
                    self.assertEqual(result["report"]["timeline"][0]["in_ms"],100)
                self.assertEqual(ctx.node("plan:s002")["result"]["shot"]["state_at_cut"][0]["value"],"湿")
                count = len(adapter.calls)
                if fault=="frame_success":
                    # Turning off future uploads does not discard the exact approved takes.
                    s.config["providers"]["apimart"]["temporary_image_upload"]=False
                pipeline.produce(e,ctx)
                self.assertEqual(len(adapter.calls),count, adapter.calls[count:])
            finally:
                s.close()

    def test_essential_unverifiable_audio_stops_early(self): self.run_fake("essential")
    def test_preflight_blocks_before_paid_assets(self): self.run_fake("capability")
    @patch.dict(os.environ, RENREN_TEST_ONLY_ASTRA="offline-fixture")
    def test_multiscene_requires_complex_vision_before_any_media(self): self.run_fake("complex_vision")
    def test_missing_evidence_blocks_video(self): self.run_fake("asset")
    def test_local_repair_not_sibling(self): self.run_fake("repair")
    def test_repair_before_media_and_replay(self): self.run_fake("sequence")
    def test_cut_not_reshoot(self): self.run_fake("cut")
    def test_apimart_explicit_first_frame_uploads_once_for_same_source(self): self.run_fake("frame_success")
    def test_apimart_compatible_reviewed_asset_without_upload(self): self.run_fake("frame_mapped")
    def test_apimart_no_collapse_of_independent_references(self): self.run_fake("frame_multi")
    def test_apimart_no_implicit_first_frame(self): self.run_fake("frame_unspecified")
    def test_apimart_rejected_origin_cannot_upload(self): self.run_fake("frame_wrongproof")

