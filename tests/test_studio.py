"""Fault injection with a test-only provider. No keys, browser or media tools used here."""
from contextlib import redirect_stdout,redirect_stderr
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from renren import maintenance
from renren.errors import Problem
from renren.storage import TABLES, Store
from renren.studio import Studio
from renren.scheduler import Governor


def estimated(form, ctx):
    return dict(title='试片',style='写实',low_ms=1000,high_ms=3000,plan={})


def fake_movie(ctx):
    (ctx.root/'thumb.jpg').write_bytes(b'photo')
    (ctx.root/'video.mp4').write_bytes(b'movie')
    return dict(thumb='thumb.jpg',video='video.mp4',duration_ms=2000,report={})


def done(val=1):
    return {'status':'done','result':{'units':val},'usage':{'tokens':val}}


def draft():
    return dict(draft=uuid4().hex, revision=0,
                form=dict(story='她把钥匙放回原处。',title='',style='自动',ratio='9:16'))


class Fake:
    def __init__(self):
        self.sent = []
        self.queries = []
        self.reply = done
        self.prepare = self.write = lambda:None
        self.query = done
    def preflight(self,config,kind,payload):
        pass
    def submit(self,config,kind,payload,root,*,before_send):
        self.prepare()
        with before_send():
            self.write()
            self.sent.append((config.get('video_provider'),kind,payload))
        return self.reply()
    def poll(self,config,kind,task_id,root):
        self.queries.append(task_id)
        return self.query()


class StudioTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.fake = Fake()
        self.config = {'mode':'mock','video_provider':'ark'}
        self.estimate = estimated
        self.job = lambda ctx:ctx.call('v','video',{'count':1})
        self.addCleanup(self.stop)
        self.s = None
        self.go = threading.Event()
        self.ready = threading.Event()
        self.addCleanup(self.go.set)
        self.start()

    def hold(self):
        self.ready.set()
        if not self.go.wait(6):
            raise RuntimeError('fixture timed out')

    def start(self):
        def produce(e,ctx):
            self.job(ctx)
            return fake_movie(ctx)
        self.s = Studio(self.base,self.config,providers=self.fake,
            pipeline=SimpleNamespace(produce=produce),
            director=SimpleNamespace(estimate=lambda f,c:self.estimate(f,c)))
        self.s.start()

    def stop(self):
        if self.s:
            self.s.close()
            self.s = None

    def create(self):
        d = draft()
        d.update(self.s.estimate(d))
        self.req = d
        self.w = self.s.confirm(d)['id']
        self.assertNotEqual(self.w,d['draft'])
        return self.w

    def row(self,sql,*args):
        with self.s.store.tx(False) as db:
            row = db.execute(sql,args).fetchone()
            return dict(row) if row else {}

    def await_row(self,**target):
        end = time.monotonic()+5
        while time.monotonic()<end:
            w = self.row('SELECT * FROM works WHERE id=?',self.w)
            if target.items()<=w.items():
                return w
            time.sleep(.02)
        self.fail(f'{target} not reached: {w}')

    def cli(self,*args,code=0):
        out = StringIO()
        with redirect_stdout(out),redirect_stderr(out):
            self.assertEqual(maintenance.main(['--data',str(self.base),*args]),code,out.getvalue())
        return json.loads(out.getvalue()) if not code else out.getvalue()

    def test_card_stage_active_and_stopped(self):
        def job(ctx):
            ctx.progress('核对分镜',4)
            ctx.call('screenplay','text',{})
        self.job=job
        self.fake.prepare=self.hold
        self.create()
        self.assertTrue(self.ready.wait(3))
        card,=self.s.list_works()['items']
        self.assertEqual((card['activity'],card['stage'],card['progress']),('制作中','编写分镜',4))
        self.s.action(self.w,'pause')
        paused,=self.s.list_works()['items']
        self.assertEqual(paused['activity'],'已暂停')
        self.assertNotIn('stage',paused)
        self.s.action(self.w,'cancel')
        self.assertEqual(self.s.list_works()['items'][0]['activity'],'已取消')

    def test_card_pending_remote_result_is_not_local_completion(self):
        def job(ctx):
            ctx.progress('制作镜头',64)
            ctx.call('private-node','video',{})
        def poll():
            self.hold()
            return done()
        self.job=job
        self.fake.reply=lambda:dict(status='pending',task_id='private-task')
        self.fake.query=poll
        self.create()
        self.assertTrue(self.ready.wait(3))
        card,=self.s.list_works()['items']
        self.assertEqual((card['activity'],card['stage'],card['progress']),('等待结果','生成镜头',64))
        self.assertNotIn('private-',str(card))
        self.go.set()
        self.await_row(phase='done')
        finished,=self.s.list_works()['items']
        self.assertNotIn('activity',finished)
        self.assertEqual(finished['progress'],100)

    def test_identity_pagination_delete_restore_shared(self):
        self.job = lambda c:None
        ids=[]
        for _ in range(3):
            ids.append(self.create())
            self.await_row(phase='done')
        self.assertEqual(self.s.list_works(10,2)['page'],2)
        self.assertEqual(self.s.list_works(10,2)['items'][0]['id'],ids[0])
        for page,size in ((0,1),(1,51),(1,True)):
            with self.assertRaises(Problem):
                self.s.list_works(page,size)
        self.s.action(self.w,'trash')
        self.assertEqual(self.s.list_works(2,2)['page'],1)
        self.s.action(self.w,'restore')
        self.assertEqual(self.s.detail(self.w)['status'],'已完成')
        self.assertEqual(self.s.confirm(self.req)['id'],self.w)
        shared = self.base/'shared'
        shared.write_bytes(b'common')
        root = self.s.store.files/self.w
        (root/'reference').symlink_to(shared)
        with self.s.media_lease(self.w,'download') as path:
            self.s.action(self.w,'trash')
            with self.assertRaises(Problem):
                self.s.action(self.w,'purge')
            self.assertEqual(self.s.action(self.w,'purge',{'confirm':True})['state'],'deleting')
            with self.assertRaises(Problem):
                self.s.action(self.w,'restore')
            self.assertEqual(path.read_bytes(),b'movie')
        self.assertFalse(root.exists())
        self.assertEqual(shared.read_bytes(),b'common')
        self.assertFalse(self.row('SELECT id FROM works WHERE id=?',self.w))
        for table in TABLES:
            self.assertFalse(self.row(f'SELECT work FROM {table} WHERE work=?',self.w))
        with self.assertRaises(Problem):
            self.s.confirm(self.req)
        body=dict(self.req)
        body.update(self.s.estimate(body))
        self.assertNotEqual(self.s.confirm(body)['id'],self.w)

    def test_late_write_cleanup_and_recover_failed_purge(self):
        def job(ctx):
            self.hold()
            (ctx.root/'late').write_bytes(b'data')
            ctx.call('later','image',{})
        self.job=job
        self.create()
        self.assertTrue(self.ready.wait(3))
        self.s.action(self.w,'trash')
        with patch('renren.studio.shutil.rmtree',side_effect=OSError()):
            self.assertEqual(self.s.action(self.w,'purge',{'confirm':True})['state'],'deleting')
            self.go.set()
            self.stop()
        self.assertEqual(self.fake.sent,[])
        self.start()
        self.assertEqual(self.s.list_works(trash=True)['total'],0)
        self.assertFalse((self.s.store.files/self.w).exists())

    def test_pause_before_actual_write(self):
        self.fake.prepare = self.hold
        self.create()
        self.assertTrue(self.ready.wait(3))
        self.s.action(self.w,'pause')
        self.go.set()
        self.stop()
        self.start()
        self.await_row(intent='PAUSE')
        self.assertEqual(self.fake.sent,[])
        self.assertEqual(self.row('SELECT counted FROM attempts')['counted'],0)
        self.s.action(self.w,'resume')
        self.await_row(phase='done')
        self.assertEqual(len(self.fake.sent),1)

    def test_pause_ordered_with_first_byte_no_wait_for_response(self):
        arrived,reply = threading.Event(),threading.Event()
        self.addCleanup(reply.set)
        self.fake.write = self.hold
        def answer():
            arrived.set()
            reply.wait(5)
            return done()
        self.fake.reply = answer
        self.job=lambda c:[c.call(k,'video',{'count':n}) for n,k in enumerate(['one','two'])]
        self.create()
        self.assertTrue(self.ready.wait(3))
        with ThreadPoolExecutor(1) as pool:
            pause=pool.submit(self.s.action,self.w,'pause')
            time.sleep(.06)
            self.assertFalse(pause.done())
            self.go.set()
            self.assertTrue(arrived.wait(2))
            self.assertEqual(pause.result(2)['state'],'paused')
            reply.set()
        self.stop()
        self.start()
        self.await_row(intent='PAUSE')
        self.assertEqual(len(self.fake.sent),1)
        self.assertEqual(self.row('SELECT state FROM attempts')['state'],'done')
        self.s.action(self.w,'resume')
        self.await_row(phase='done')
        self.assertEqual(len(self.fake.sent),2)

    def test_unknown_restart_then_operator_matches_remote_task(self):
        def lose():
            raise TimeoutError()
        self.fake.reply=lose
        self.create()
        self.await_row(block='unknown')
        self.stop()
        self.config['video_provider']='apimart'
        self.start()
        self.await_row(block='unknown')
        with self.assertRaises(Problem):
            self.s.action(self.w,'resume')
        self.s.action(self.w,'trash')
        self.s.action(self.w,'restore')
        self.await_row(intent='PAUSE',block='unknown')
        self.stop()
        ledger=self.cli('ledger',self.w)
        self.assertEqual(ledger['pending'],1)
        self.assertIsNone(ledger['records'][0]['estimated'])
        aid = ledger['records'][0]['id']
        self.cli('verify',aid,'--amount','0.4','--currency','CNY','--reason','供应商账单')
        self.cli('resolve',aid,'--task-id','actual.id','--reason','供应商订单')
        self.start()
        self.s.action(self.w,'resume')
        self.await_row(phase='done')
        self.assertEqual(len(self.fake.sent),1)
        self.assertEqual(self.fake.queries,['actual.id'])
        self.stop()
        ledger=self.cli('ledger',self.w)
        self.assertEqual(ledger['attempts'],1)
        self.assertEqual(ledger['verified'],{'CNY':'0.4'})
        self.assertEqual(ledger['pending'],0)

    def test_known_id_query_error_never_resubmits(self):
        self.fake.reply=lambda:dict(status='pending',task_id='job1')
        self.fake.query=lambda:(_ for _ in ()).throw(TimeoutError())
        self.create()
        self.await_row(block='query_unavailable')
        self.stop()
        self.start()
        self.fake.query=done
        self.s.action(self.w,'resume')
        self.await_row(phase='done')
        self.assertEqual(self.fake.queries,['job1','job1'])
        self.assertEqual(len(self.fake.sent),1)

    def test_crash_after_create_before_db_ack(self):
        self.fake.reply=lambda:dict(status='pending',task_id='job1')
        self.fake.query=lambda:dict(status='pending')
        self.create()
        for _ in range(100):
            if self.fake.queries:
                break
            time.sleep(.02)
        self.stop()
        db=Store(self.base)
        db.start()
        with db.tx() as conn:
            conn.execute("UPDATE attempts SET state='sending',task=NULL")
        db.close()
        self.start()
        self.await_row(block='unknown')
        self.assertEqual(len(self.fake.sent),1)

    def test_budget_attempts_and_evidence(self):
        self.fake.reply=lambda:(_ for _ in ()).throw(Problem('provider_failed','错误'))
        self.create()
        for i in (1,2):
            self.await_row(block='provider_failed')
            self.s.action(self.w,'resume')
        self.await_row(block='budget')
        with self.assertRaises(Problem):
            self.s.action(self.w,'resume')
        self.stop()
        self.cli('grant',self.w,'--node','other','--count','1','--reason','修复',code=1)
        self.cli('grant',self.w,'--node','v','--count','1','--reason','修复')
        self.fake.reply=done
        self.start()
        self.await_row(phase='done')
        self.assertEqual(len(self.fake.sent),4)
        self.stop()
        ledger=self.cli('ledger',self.w)
        self.assertEqual(ledger['attempts'],4)
        self.assertEqual(ledger['nodes']['v']['extra'],1)

    def test_quality_stall_with_duplicate_reviews(self):
        def job(ctx):
            for i in range(4):
                ctx.step('take',{'prompt':i},lambda:{'i':i})
                review=dict(issue='continuity',object='hand',reason='交接前消失',
                            interval_ms=[0,500],metrics={'missing_frames':3})
                version=ctx.node('take')['version']
                for _ in range(2):
                    ctx.quality('take',version,False,review)
        self.job=job
        self.create()
        self.await_row(block='stalled')
        self.assertEqual(self.row('SELECT stalled FROM problems')['stalled'],2)
        self.assertEqual(self.row('SELECT count(*) n FROM inspections')['n'],3)

    def test_dependency_revision_preserves_source(self):
        def job(ctx):
            ctx.step('actor',{'look':1},lambda:{})
            v1 = ctx.node('actor')['version']
            ctx.call('shot','video',{'deps':['actor']})
            shot = ctx.node('shot')['version']
            ctx.quality('shot',shot,True,dict(issue='appearance',object='actor',
                metrics={},reason='镜头只拍正面'))
            ctx.call('other','video',{})
            ctx.step('actor',{'look':2},lambda:{})
            self.assertEqual(ctx.node('shot')['status'],'review')
            self.assertEqual(ctx.node('other')['status'],'done')
            ctx.retain('shot',shot,{'reason':'只变更背面，本镜头只见正面'})
            ctx.call('shot','video',{'deps':['actor']})
            self.assertEqual(ctx.node('shot')['version'],shot)
            self.assertNotEqual(ctx.node('shot')['deps']['actor'],v1)
            self.assertEqual(json.loads(self.row('SELECT deps FROM versions WHERE id=?',shot)['deps'])['actor'],v1)
            ctx.call('other','video',{})
        self.job=job
        self.create()
        self.await_row(phase='done')
        self.assertEqual(len(self.fake.sent),2)

    def test_estimate_and_cancel_without_confirmation(self):
        def estimate(f,c):
            with self.assertRaises(Problem):
                c.call('too-early','image',{})
            c.call('estimate','text',{'story':f['story']})
            return estimated(f,c)
        self.estimate=estimate
        self.s.estimate(draft())
        self.assertEqual(self.s.list_works()['total'],0)
        self.stop()
        row=self.cli('list')[0]
        self.assertIsNone(row['created'])
        self.assertEqual(self.cli('ledger',row['id'])['attempts'],1)

    def test_resource_lanes(self):
        g=Governor(self.base)
        g.local_limit=4
        g.local_load=lambda:True
        with g.slot('media',lambda:None) as a:
            self.assertEqual(a['limit'],1)
        g.local_load=lambda:False
        with g.slot('media',lambda:None) as a:
            self.assertEqual(a['limit'],4)
        for _ in range(4):
            g.feedback('video')
        self.assertEqual(g.lanes['video'].capacity,3)
        g.feedback('video','429')
        self.assertEqual(g.lanes['video'].capacity,1)
        g.lanes['video'].waiting_until=0
        for _ in range(2):
            g.feedback('video')
        self.assertEqual(g.lanes['video'].capacity,2)

    def test_single_instance(self):
        other = Store(self.base)
        with self.assertRaises(Problem):
            other.start()

    def test_inflight_id_survives_shutdown_only_queries(self):
        self.fake.reply=lambda:dict(status='pending',task_id='job',request_id='submitted')
        def pending():
            self.ready.set()
            return {'status':'pending'}
        self.fake.query=pending
        self.create()
        self.assertTrue(self.ready.wait(2))
        self.stop()
        self.fake.query=lambda:dict(done(8),request_id='poll')
        self.start()
        self.await_row(phase='done')
        self.assertEqual(len(self.fake.sent),1)
        self.stop()
        ledger=self.cli('ledger',self.w)
        self.assertEqual(ledger['usage']['video']['tokens'],8)
        self.assertEqual(ledger['records'][0]['request'],'submitted')

    def test_explicitly_lost_result_needs_new_scope(self):
        self.fake.reply=lambda:(_ for _ in ()).throw(TimeoutError())
        self.create()
        self.await_row(block='unknown')
        self.stop()
        record,=self.cli('ledger',self.w)['records']
        self.cli('resolve',record['id'],'--accepted-lost','--reason','供应商确认原成果已不可取')
        self.start()
        self.await_row(block='lost')
        with self.assertRaises(Problem):
            self.s.action(self.w,'resume')
        self.stop()
        self.cli('grant',self.w,'--node','v','--count','1','--reason','已核实，可以补拍一次')
        self.fake.reply=done
        self.start()
        self.await_row(phase='done')
        self.assertEqual(len(self.fake.sent),2)

    def test_canceled_inflight_never_launches_downstream_or_restarts(self):
        self.job = lambda c:[c.call(node,'video',{}) for node in ('one','two')]
        def reply():
            self.hold()
            return done()
        self.fake.reply = reply
        self.create()
        self.assertTrue(self.ready.wait(2))
        self.s.action(self.w,'cancel')
        self.s.action(self.w,'trash')
        self.go.set()
        self.stop()
        self.start()
        self.s.action(self.w,'restore')
        self.await_row(intent='CANCEL')
        self.assertEqual(len(self.fake.sent),1)
        self.s.action(self.w,'resume')
        self.await_row(phase='done')
        self.assertEqual(len(self.fake.sent),2)
