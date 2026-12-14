"""Only fake transport, even when testing live-state gates."""
import json
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from renren import maintenance
from renren.errors import Problem
from renren.storage import digest, fingerprint
from renren.studio import Studio, UPLOAD, UPLOAD_CHECKS
from test_studio import draft, estimated, fake_movie


SECRET = "https://private-cdn.invalid/secret.png?signature=secret"


class FakeUpload:
    def __init__(self):
        self.sent = []
        self.queries = []
        self.fail = self.charge = self.hold_pending = self.unsupported = self.rate = self.fail_video = False
        self.upload_reached = threading.Event()
        self.upload_release = threading.Event()
        self.upload_release.set()
    def capability_fingerprint(self,cfg,route):
        return digest(cfg['providers']['apimart'])
    def profile(self,cfg,kind,payload):
        return {'image':'sunburst','vision':'sol','video':'apimart',UPLOAD:'apimart'}[kind]
    def preflight(self,cfg,kind,payload):
        pass
    def first_frame_preflight(self,cfg,payload):
        assert payload['refs']==[]
    def validate_upload_receipt(self,cfg,root,ref):
        assert ref['role']=='first_frame'
        assert fingerprint(root/ref['upload_receipt']['path'])==ref['upload_receipt']['sha256']
        assert SECRET in (root/ref['upload_receipt']['path']).read_text()
    def submit(self,cfg,kind,payload,root,*,before_send):
        if kind==UPLOAD:
            self.upload_reached.set()
            if not self.upload_release.wait(4):
                raise RuntimeError('test barrier timed out')
        with before_send():
            self.sent.append((kind,payload))
        folder=root/'provider-results'
        folder.mkdir(exist_ok=True)
        if kind==UPLOAD:
            if self.fail:
                raise Problem('unknown','unknown accepted')
            if self.rate:
                err=Problem('provider_rate_limited','供应商要求稍后重试',429)
                err.retry_after_seconds=3600
                raise err
            f=folder/('source'+str(sum(k==UPLOAD for k,_ in self.sent))+'.upload.json')
            f.write_text(json.dumps({'url':SECRET}))
            result={'path':f.relative_to(root).as_posix(),'sha256':fingerprint(f),
                    'source_sha256':payload['source_sha256'],'source_version':payload['source_version'],
                    'expires_at':int(time.time())+2000,'charged':self.charge}
        elif kind=='image':
            f=folder/'input.png'; f.write_bytes(b'art with stable digest')
            result={'path':'provider-results/input.png','sha256':fingerprint(f)}
        elif kind=='vision':
            assert list(payload['images_sha256'])==payload['images']
            result={'findings':[{'check':c,'verdict':'wrong' if self.unsupported else 'supported',
                                 'observation':'桌边无人物','answer':'没有用户图片'}
                                for c in sorted(UPLOAD_CHECKS)]}
        elif self.fail_video:
            raise Problem('provider_failed','明确未完成',502)
        elif self.hold_pending:
            return dict(status='pending',task_id='fake-v1')
        else:
            result={'seconds':4}
        return dict(status='done',result=result,usage={'upload_cost_usd':0.1} if self.charge and kind==UPLOAD else {})
    def poll(self,cfg,kind,task,root):
        self.queries.append(task)
        return dict(status='pending',task_id=task) if self.hold_pending else dict(status='done',result={'seconds':4})


class UploadStudio(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.fake=FakeUpload()
        self.config={'mode':'live','video_provider':'apimart',
                     'providers':{'apimart':{'temporary_image_upload':True}}}
        self.shots=['s001']
        self.app=None
        self.start()
        self.addCleanup(self.close)
    def close(self):
        if self.app:
            self.app.close()
            self.app=None
    def start(self):
        self.app=Studio(self.root,self.config,director=SimpleNamespace(estimate=estimated),
                        providers=self.fake,pipeline=SimpleNamespace(produce=self.produce))
        self.app.start()
    def produce(self,est,ctx):
        key='asset:0:0'
        item=ctx.call(key,'image',{'prompt':'虚构的无人物场景','ratio':'9:16'})
        def check(k):
            v=ctx.node(k)['version']
            ctx.quality(k,v,True,{'issue':'ok','object':k,'reason':'实际查看','metrics':{}})
            return v
        v=check(key)
        def make(shot):
            review='mapping:'+shot+':review'
            ctx.call(review,'vision',{'images':[item['path']],'input':{'checks':sorted(UPLOAD_CHECKS)},'deps':[key]})
            proof={'node':key,'version':v,'path':item['path'],'sha256':item['sha256'],
                   'review':review,'review_version':check(review)}
            return ctx.call('shot:'+shot,'video',{'refs':[],'temporary_first_frame':proof,'deps':[review]})
        ctx.parallel(self.shots,make)
        return fake_movie(ctx)
    def create(self):
        d=draft()
        d.update(self.app.estimate(d))
        self.assertEqual(self.fake.sent,[])
        self.w=self.app.confirm(d)['id']
    def await_state(self,*,block=None,phase=None):
        wait=time.monotonic()+6
        while time.monotonic()<wait:
            with self.app.store.tx(False) as db:
                w=db.execute('SELECT * FROM works WHERE id=?',(self.w,)).fetchone()
                if (block is None or w['block']==block) and (phase is None or w['phase']==phase):
                    return dict(w)
            time.sleep(.02)
        self.fail(str(dict(w)))
    def count(self,kind):
        return sum(k==kind for k,_ in self.fake.sent)
    def test_shared_receipt_no_url_in_db_or_web(self):
        self.shots=['s001','s002']
        self.create()
        self.await_state(phase='done')
        self.assertEqual(self.count(UPLOAD),1)
        self.assertEqual(self.count('video'),2)
        self.assertNotIn(SECRET,repr(self.fake.sent))
        self.assertNotIn(SECRET.encode(),self.app.store.path.read_bytes())
        self.assertNotIn(SECRET,repr(self.app.detail(self.w)))
        self.app.action(self.w,'trash')
        self.app.action(self.w,'purge',{'confirm':True})
        self.assertFalse((self.app.store.files/self.w).exists())
    def test_unknown_not_repeated_on_restart(self):
        self.fake.fail=True
        self.create()
        self.await_state(block='unknown')
        self.close(); self.start()
        self.await_state(block='unknown')
        with self.assertRaises(Problem):
            self.app.action(self.w,'resume')
        self.assertEqual(self.count(UPLOAD),1)
        self.assertEqual(self.count('video'),0)
    def test_upload_charged_stops_before_video(self):
        self.fake.charge=True
        self.create()
        self.await_state(block='upload_billing')
        self.assertEqual(self.count(UPLOAD),1)
        self.assertEqual(self.count('video'),0)
        with self.app.store.tx(False) as db:
            row=db.execute("SELECT * FROM attempts WHERE kind=?",(UPLOAD,)).fetchone()
            self.assertEqual(row['state'],'done')
            self.assertEqual(json.loads(row['usage'])['upload_cost_usd'],0.1)
        with self.assertRaises(Problem):
            self.app.action(self.w,'resume')
        with self.app.store.tx() as db:
            maintenance.operate(db,SimpleNamespace(command='verify',attempt=row['id'],currency='USD',
                amount='0.1',reason='测试确认费用'))
        self.app.action(self.w,'resume')
        self.await_state(phase='done')
        self.assertEqual(self.count(UPLOAD),1)
        self.assertEqual(self.count('video'),1)
        self.assertTrue(self.fake.sent[-1][1]['refs'][0]['charge_verified'])
    def test_not_reviewed_means_no_upload(self):
        self.fake.unsupported=True
        self.create()
        self.await_state(block='upload_review')
        self.assertEqual(self.count(UPLOAD),0)
        self.assertEqual(self.count('video'),0)
    def test_paused_before_upload_send(self):
        self.fake.upload_release.clear()
        self.create()
        self.assertTrue(self.fake.upload_reached.wait(4))
        self.app.action(self.w,'pause')
        self.fake.upload_release.set()
        self.close()
        self.assertEqual(self.count(UPLOAD),0)
        self.assertEqual(self.count('video'),0)
    def test_expired_receipt_known_video_is_queried_not_reissued(self):
        self.fake.hold_pending=True
        self.create()
        until=time.monotonic()+4
        while not self.fake.queries and time.monotonic()<until:
            time.sleep(.02)
        self.assertTrue(self.fake.queries)
        self.close()
        from renren.storage import Store
        store=Store(self.root);store.start()
        with store.tx() as db:
            db.execute('UPDATE image_uploads SET expires_at=0')
        store.close()
        self.fake.hold_pending=False
        self.start()
        self.await_state(phase='done')
        with self.app.store.tx(False) as db:
            self.assertEqual(db.execute('SELECT removed FROM image_uploads').fetchone()[0],1)
        self.assertEqual(self.count(UPLOAD),1)
        self.assertEqual(self.count('video'),1)
        self.assertGreaterEqual(self.fake.queries.count('fake-v1'),2)

    def test_expired_reference_needs_separate_fixed_budget_grant(self):
        self.fake.fail_video=True
        self.create()
        self.await_state(block='provider_failed')
        with self.app.store.tx() as db:
            u=db.execute('SELECT * FROM image_uploads').fetchone()
            db.execute('UPDATE image_uploads SET expires_at=0')
        self.fake.fail_video=False
        self.app.action(self.w,'resume')
        self.await_state(block='upload_expired')
        self.assertEqual(self.count(UPLOAD),1)
        self.assertEqual(self.count('video'),1)
        with self.app.store.tx() as db:
            maintenance.operate(db,SimpleNamespace(command='grant',work=self.w,node=u['node'],
                count=1,reason='确认旧回执失效并单独同意重新上传一次'))
        self.app.action(self.w,'resume')
        self.await_state(phase='done')
        self.assertEqual(self.count(UPLOAD),2)
        self.assertEqual(self.count('video'),2)
    def test_retry_delay_survives_restart_and_reauthorization(self):
        self.fake.rate=True
        self.create()
        self.await_state(block='upload_recheck')
        with self.app.store.tx() as db:
            node=db.execute('SELECT node FROM image_upload_holds').fetchone()[0]
            maintenance.operate(db,SimpleNamespace(command='grant',work=self.w,node=node,
                count=1,reason='核实该次未受理，允许额外一次'))
        self.close(); self.start()
        self.await_state(block='upload_wait')
        self.assertEqual(self.count(UPLOAD),1)
        self.assertEqual(self.count('video'),0)

    def test_source_changes_between_review_and_actual_upload(self):
        self.fake.upload_release.clear()
        self.create()
        self.assertTrue(self.fake.upload_reached.wait(4))
        p=self.app.store.files/self.w/'provider-results'/'input.png'
        p.write_bytes(b'"another" image')
        self.fake.upload_release.set()
        self.await_state(block='upload_source')
        self.assertEqual(self.count(UPLOAD),0)
        self.assertEqual(self.count('video'),0)
    def test_switch_off_after_known_video_does_not_recreate_or_lose_task(self):
        self.fake.hold_pending=True
        self.create()
        until=time.monotonic()+4
        while not self.fake.queries and time.monotonic()<until:
            time.sleep(.02)
        self.assertTrue(self.fake.queries)
        self.close()
        self.config['providers']['apimart']['temporary_image_upload']=False
        self.fake.hold_pending=False
        self.start()
        self.await_state(phase='done')
        self.assertEqual(self.count(UPLOAD),1)
        self.assertEqual(self.count('video'),1)
        self.assertGreaterEqual(self.fake.queries.count('fake-v1'),2)
