"""Application service. Only Context.call may initiate a production API request."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
import inspect
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import time
from uuid import UUID

from .errors import Problem
from .scheduler import Governor
from .storage import Store, TABLES, digest, encode, event, find, fingerprint, private_file, uid, reviewed

UNKNOWN = '服务可能已接单，暂时不能重试。请先在本机核对接单和费用记录。'
TEXT_RESUME = '上次文字请求没有回执。点「继续」将只补发一次，原请求也可能收费。'
TEXT_STOP = '文字请求补发后仍未收到回执，已保留进度。多次请求都可能收费，不会再自动提交。'
TEXT_LIMIT = '文字任务补发后仍没有可用结果。进度已保留，未再次提交；如需再试，请先明确为此步骤追加一次授权。'
BACKOFF = (1, 2, 4)
LIMIT = '已达到尝试上限，请核查失败原因和费用，必要时仅为此步骤增加有限次数。'
STALLED = '同一问题连续处理后没有改善，请先核查原因，再决定是否追加尝试。'
STALE = '内容已更改或本次预估已失效，请重新预估。'
UPLOAD = 'apimart_image_upload'
UPLOAD_CHECKS = {'首帧构图、起始状态和揭晓时点',
                 '仅有应用生成的虚构画面，不含真人肖像、第三方素材、用户照片、商标或水印'}
UPLOAD_REVIEW = '首帧图片上传已报告费用，请先核对这笔上传费用，再继续视频制作。'
UPLOAD_EXPIRED = '首帧图片链接已过期或剩余时间不足，未自动再次上传。请核对原账单或改用已核验的素材方案。'
HARD = {'unknown','budget','stalled','lost','upload_billing','upload_recheck','upload_expired','text_limit'}
FORM = {'story','title','style','ratio'}
BOARD_TEXT = ('screenplay','board:review')
TIMING_REVIEW_RESUME = 'timing_review_and_make'
BOARD_FUSE = 8
PLANNING = digest(['planning','screenplay',None])
BOARD_OK = digest(['ok','screenplay',None])
BOARD_STALLED = '分镜修订没有减少问题，已暂停，未继续付费重试。请先查看分镜检查记录。'
BOARD_NEW_ISSUES = '上一轮部分问题已不再被报告，但分镜审核发现了其他问题。已暂停，未自动付费重试。'
BOARD_LIMIT = '分镜制作已触发费用保护，进度已保留。请核对费用后再决定是否追加。'
BOARD_MISMATCH = '现有分镜与已确认的故事或原请求不符，已保留记录，未重新提交。'


def require(condition, message=STALE, code='stale', status=409):
    if not condition:
        raise Problem(code, message, status)


def form_data(obj):
    require(isinstance(obj, dict) and set(obj) == FORM and
            all(isinstance(x, str) for x in obj.values()) and
            obj['story'].strip() and obj['style'].strip() and obj['ratio'] in {'9:16','16:9'},
            '请填写故事，并选择视觉风格和画面比例。', 'invalid_form', 400)
    return obj


def fields(body):
    d, rev = body.get('draft'), body.get('revision')
    require(isinstance(d, str) and type(rev) is int and 0 <= rev < 2**63,
            '请重新打开表单。', 'invalid_draft', 400)
    try:
        UUID(d.removeprefix('rev-'))
    except ValueError:
        raise Problem('invalid_draft', '请重新打开表单。', 400) from None
    return d, rev


def estimate_data(out, form):
    require(isinstance(out, dict) and isinstance(out.get('plan'), dict)
            and type(out.get('low_ms')) is int and type(out.get('high_ms')) is int
            and 0 < out['low_ms'] <= out['high_ms'] < 2**63
            and all(isinstance(out.get(k), str) and out[k].strip() for k in ('style','title')),
            '未能获得完整的拍摄方案，请检查预估结果。', 'invalid_estimate')
    require(form['style']=='自动' or out['style']==form['style'],
            '拍摄方案与您选择的风格不一致，请重新预估。','invalid_estimate')
    return dict(out, form=form, title=form['title'] if form['title'].strip() else out['title'])


def preview(eid, rev, data):
    return dict(estimate_id=eid, revision=rev,
                **{k: data.get(k) for k in ('low_ms','high_ms','style','title')})


def display(w):
    if w['deleting']:
        return 'deleting'
    if w['phase']=='done':
        return 'done'
    if w['block']:
        return 'blocked' if w['block'] in HARD or w['proposal'] else 'failed'
    if w['intent']!='RUN':
        return 'paused'
    return 'working'


# Card labels are deliberately public and finite: never display node names,
# prompt text, task IDs or provider messages from the ledger.
STAGES = {
    '核对分镜':'核对分镜', '分镜预演':'分镜预演', '模拟试拍':'模拟试拍',
    '模拟制作':'模拟制作', '剪辑与导出':'剪辑导出', '检查模拟文件':'检查样片',
    '检查参考与制作条件':'准备素材', '预演镜序和节奏':'预演分镜',
    '试拍关键镜头':'试拍镜头', '制作镜头':'生成镜头',
    '剪辑和核对实际声音':'剪辑与校音', '检查成片':'检查成片',
}
REQUEST_STAGES = {'image':'生成参考图', 'vision':'检查画面', UPLOAD:'上传首帧',
                  'tts':'合成旁白', 'asr':'识别对白', 'alignment':'对齐字幕'}


def card_activity(db, w, active):
    state = display(w)
    if w['trash'] or state == 'done':
        return {}
    if state != 'working':
        label = {'paused':'已暂停', 'failed':'制作中断', 'blocked':'等待处理',
                 'deleting':'正在删除'}[state]
        if w['intent'] == 'CANCEL':
            label = '已取消'
        elif w['proposal'] and w['block'] == 'reconfirm':
            label = '等待确认'
        return {'activity':label}
    if w['id'] not in active:
        return {'activity':'排队中'}
    stage = STAGES.get(w['phase'].removeprefix('making:'), '准备制作')
    attempt = db.execute("""SELECT node,kind,state FROM attempts
                         WHERE work=? AND state IN ('sending','pending')
                         ORDER BY stamp DESC LIMIT 1""", (w['id'],)).fetchone()
    if attempt:
        stage = {'screenplay':'编写分镜', 'board:review':'审核分镜'}.get(
            attempt['node'], REQUEST_STAGES.get(attempt['kind'], stage))
        if attempt['state'] == 'pending':
            return {'activity':'等待结果', 'stage':stage}
    return {'activity':'制作中', 'stage':stage}


def actions(w):
    if w['deleting']:
        return ['purge']
    if w['trash']:
        return ['restore','purge']
    if w['phase']=='done':
        return ['play','download','trash'] + (['srt'] if w['srt'] else [])
    if w['block'] in HARD:
        return ['trash'] + ([] if w['intent']=='CANCEL' else ['cancel'])
    if w['proposal'] and w['intent'] != 'CANCEL':
        return ['revise','cancel','trash']
    if display(w)=='working':
        return ['pause','trash']
    return ['resume','trash'] + ([] if w['intent']=='CANCEL' else ['cancel'])


def block(db, wid, code, message):
    # UNKNOWN takes precedence over quota and user-facing transient problems.
    order = {None:0, 'reconfirm':2, 'budget':3, 'stalled':3, 'lost':4, 'unknown':5, 'upload_billing':3, 'upload_recheck':3, 'text_limit':4}
    w = find(db, wid)
    if w['deleting'] or w['phase']=='done':
        return
    if order.get(w['block'], 1) <= order.get(code, 1):
        db.execute('UPDATE works SET block=?,message=? WHERE id=?',(code,message,wid))
    event(db, wid, 'blocked', code=code)


def text_limit(db,wid,attempt):
    # A definitive failure of the replacement is not another unknown receipt.
    # It still must not allow a third ordinary submission.
    if db.execute("""UPDATE attempts SET state='text_failed' WHERE id=? AND work=?
                     AND kind='text' AND state='failed' AND version IN
                     (SELECT version FROM attempts WHERE work=? AND state='unconfirmed')""",
                  (attempt,wid,wid)).rowcount:
        block(db,wid,'text_limit',TEXT_LIMIT)
        return True
    return False


def current(db, draft):
    return db.execute('SELECT * FROM drafts WHERE draft=?',(draft,)).fetchone()


def permitted(w, row):
    require(not w['deleting'] and not w['trash'] and w['intent']!='CANCEL')
    if row['parent']:
        require(w['confirmed']==row['parent'] and w['proposal']==row['draft'])
    else:
        require(w['confirmed'] is None)
    if w['block'] in HARD:
        raise Problem(w['block'], w['message'])


def usable(w):
    if w['block'] in HARD:
        raise Problem(w['block'], w['message'])
    require(not w['deleting'] and w['intent']=='RUN' and not w['block']
            and w['confirmed'] and w['phase']!='done',
            '当前作品已暂停或暂时不能继续。','interrupted')


class Studio:
    def __init__(self, data, config, *, director=None, pipeline=None, providers=None):
        if director is None:
            from . import director
        if pipeline is None:
            from . import pipeline
        if providers is None:
            from . import providers
        self.director, self.pipeline, self.providers = director, pipeline, providers
        self.store = Store(data)
        allowed = {'mode','video_provider','providers','sound_library'}
        self.config = json.loads(encode({k:v for k,v in config.items() if k in allowed}))
        self.governor = Governor(self.store.data)
        self.cv = threading.Condition()
        self.stop = threading.Event()
        self.leases, self.active = Counter(), set()
        self.threads = []
        self.pool = ThreadPoolExecutor(6, 'shots')
        self.local = threading.local()
        self.sends = [threading.RLock() for _ in range(257)]
        self.keys = [threading.RLock() for _ in range(257)]
        self.upload_keys = [threading.RLock() for _ in range(257)]
        self.next_receipt_sweep = 0

    def start(self):
        if self.threads:
            return
        self.store.start()
        with self.store.tx() as db:
            deleting = [r[0] for r in db.execute('SELECT id FROM works WHERE deleting=1')]
            db.execute('UPDATE drafts SET token=NULL')
            self._recover_submissions(db)
            # No automatic call or entitlement: offer a local recheck on Continue.
            for w in list(db.execute("""SELECT * FROM works WHERE block='budget' AND
                    intent IN ('RUN','PAUSE') AND trash=0 AND deleting=0 AND phase='making:核对分镜'""")):
                try:
                    eligible = Context(self,w,self.store.files/w['id'])._legacy_screenplay(db,w)
                except (ValueError,TypeError,KeyError,AttributeError,Problem):
                    eligible = False
                if eligible:
                    db.execute("""UPDATE works SET block='screenplay_recheck',message=? WHERE id=?""",
                               ('已保留上次分镜。点「继续」先在本机复查，仍须通过独立审核。',w['id']))
            for w in list(db.execute("""SELECT * FROM works WHERE block='stalled' AND
                    intent IN ('RUN','PAUSE') AND trash=0 AND deleting=0 AND phase='making:核对分镜'""")):
                try:
                    eligible = Context(self,w,self.store.files/w['id'])._upgrade_timing_review(db,w)
                except (ValueError,TypeError,KeyError,AttributeError,Problem):
                    eligible = False
                if eligible:
                    db.execute("UPDATE works SET block='board_timing_recheck',message=? WHERE id=?",
                               ('已保留修订后的分镜。新版页面可确认复审通过后直接继续制作，可能产生费用。',w['id']))
            for r in db.execute("SELECT id,bucket FROM attempts WHERE state='pending'"):
                self.governor.reserve(*r)
            ids = [r[0] for r in db.execute('SELECT id FROM works WHERE deleting=0')]
            registered = {(r['work'],r['path']) for r in db.execute('SELECT work,path FROM image_uploads')}
        for wid in deleting:
            self._clean(wid)
        for wid in ids:
            root = self.store.files / wid
            if root.is_dir() and not root.is_symlink():
                provider_dir = root / 'provider-results'
                if not provider_dir.is_symlink():
                    candidates = list(provider_dir.glob('*.upload.json')) + list(provider_dir.glob('.*.partial'))
                    for orphan in candidates:
                        rel = orphan.relative_to(root).as_posix()
                        if (wid,rel) not in registered and orphan.is_file():
                            try:
                                orphan.unlink()
                            except OSError:
                                pass
                for scratch in root.glob('.working-*'):
                    if scratch.is_dir() and not scratch.is_symlink():
                        shutil.rmtree(scratch, ignore_errors=True)
        self._sweep_receipts()
        for i in range(4):
            th = threading.Thread(name=f'work-{i}',target=self._worker, daemon=True)
            self.threads.append(th)
            th.start()

    def _recover_submissions(self,db):
        # Only the new, guarded text path proves a crash preceded the HTTP send.
        # Old sending rows (including rows without a count) are still ambiguous.
        db.execute("""UPDATE attempts SET state='unsent',code='interrupted',counted=0,pending=0
                      WHERE state='sending' AND kind='text' AND code='connecting'""")
        db.execute("""UPDATE attempts SET state='unknown',
                      code=CASE WHEN code='text_sent' THEN code ELSE 'interrupted' END
                      WHERE state='sending'""")
        for wid, in list(db.execute("SELECT DISTINCT work FROM attempts WHERE state='unknown'")):
            w = find(db,wid)
            unknown = list(db.execute("SELECT * FROM attempts WHERE work=? AND state='unknown'",(wid,)))
            # Previously stopped cards stay stopped until the user clicks Continue.
            if len(unknown)==1 and not w['deleting'] and w['phase']!='trial':
                row = unknown[0]
                legacy = row['code']=='unknown' and w['block']=='unknown'
                if legacy or row['code']=='text_sent':
                    ctx = Context(self,w,self.store.files/wid)
                    if ctx._can_supplement(db,row):
                        db.execute("UPDATE attempts SET state='text_retry' WHERE id=?",(row['id'],))
                        if w['block']=='unknown':
                            db.execute("UPDATE works SET block='text_resume',message=? WHERE id=?",
                                       (TEXT_RESUME,wid))
                        continue
            repeated = False
            for row in unknown:
                if row['code']=='text_sent' and db.execute(
                    "SELECT 1 FROM attempts WHERE work=? AND version=? AND state='unconfirmed'",
                    (wid,row['version'])).fetchone():
                    db.execute("UPDATE attempts SET code='text_exhausted' WHERE id=?",(row['id'],))
                    repeated = True
                repeated |= row['code']=='text_exhausted'
            block(db,wid,'unknown',TEXT_STOP if repeated else UNKNOWN)

    def close(self):
        self.stop.set()
        self._wake()
        for th in self.threads:
            th.join()
        with self.cv:
            self.cv.wait_for(lambda: not self.leases)
        self.pool.shutdown(wait=True)
        self.store.close()

    def _wake(self):
        with self.cv:
            self.cv.notify_all()

    @contextmanager
    def _lease(self, wid, *, create=False):
        with self.cv:
            require(not self.stop.is_set(), '服务正在停止。','interrupted')
            with self.store.tx(False) as db:
                require(not find(db,wid)['deleting'], '作品正在清理。','deleting')
            root = self.store.files / wid
            require(not root.is_symlink(), '作品目录不可用。', 'bad_file')
            if create:
                root.mkdir(mode=0o700, exist_ok=True)
            self.leases[wid] += 1
        try:
            yield root
        finally:
            with self.cv:
                self.leases[wid] -= 1
                if not self.leases[wid]:
                    del self.leases[wid]
                    self._clean(wid)
                self.cv.notify_all()

    def _clean(self, wid):
        if self.leases[wid]:
            return False
        with self.store.tx(False) as db:
            if not db.execute('SELECT 1 FROM works WHERE id=? AND deleting=1',(wid,)).fetchone():
                return False
        root = self.store.files / wid
        try:
            if root.is_symlink():
                root.unlink()
            elif root.exists():
                shutil.rmtree(root)
            if os.path.lexists(root):
                return False
            with self.store.tx() as db:
                db.execute('DELETE FROM works WHERE id=? AND deleting=1',(wid,))
                for table in TABLES:
                    if db.execute(f'SELECT 1 FROM {table} WHERE work=?',(wid,)).fetchone():
                        raise sqlite3.DatabaseError()
            return True
        except (OSError, sqlite3.Error):
            return False

    def _draft(self, db, d, rev, form=None):
        row = current(db,d)
        if not row:
            require(not d.startswith('rev-'))
            wid = uid()
            db.execute('INSERT INTO works(id,config,touched) VALUES (?,?,?)',
                       (wid,encode(self.config),time.time_ns()))
            db.execute('INSERT INTO drafts(draft,work,revision,opened) VALUES(?,?,?,?)',
                       (d,wid,rev,time.time_ns()))
            row = current(db,d)
        w = find(db,row['work'])
        permitted(w,row)
        require(json.loads(w['config']).get('mode')==self.config.get('mode'),
                '本次草稿创建时使用了不同的运行模式，请先恢复原来的配置。','mode')
        require(rev >= row['revision'])
        if rev > row['revision']:
            db.execute('UPDATE drafts SET revision=?,latest=NULL,form=NULL,token=NULL WHERE draft=?',
                       (rev,d))
            row = current(db,d)
        if form is not None:
            require(not row['form'] or row['form']==encode(form))
            db.execute('UPDATE drafts SET form=? WHERE draft=?',(encode(form),d))
        return w, row

    def invalidate(self, body):
        d, rev = fields(body)
        with self.store.tx() as db:
            self._draft(db,d,rev)
        return {'revision':rev}

    def estimate(self, body):
        d, rev = fields(body)
        form = form_data(body.get('form'))
        token = uid()
        with self.store.tx() as db:
            w,row = self._draft(db,d,rev,form)
            wid = w['id']
            if row['latest']:
                out = db.execute('SELECT data FROM estimates WHERE id=?',(row['latest'],)).fetchone()
                return preview(row['latest'],rev,json.loads(out[0]))
            require(not row['token'], '本次预估还在进行，请稍候。','busy')
            db.execute('UPDATE drafts SET token=? WHERE draft=?',(token,d))
            event(db,wid,'estimating',revision=rev)
        try:
            with self._lease(wid, create=True) as root:
                ctx = Context(self,w,root,(d,rev,token))
                ctx.check()
                data = estimate_data(self.director.estimate(form,ctx),form)
                eid = uid()
                with self.store.tx() as db:
                    ctx._check(db)
                    db.execute('INSERT INTO estimates VALUES (?,?,?,?,?,NULL)',
                               (eid,wid,d,rev,encode(data)))
                    db.execute('UPDATE drafts SET latest=?,token=NULL WHERE draft=?',(eid,d))
                    event(db,wid,'estimated',estimate=eid)
                return preview(eid,rev,data)
        except BaseException:
            with self.store.tx() as db:
                db.execute('UPDATE drafts SET token=NULL WHERE draft=? AND token=?',(d,token))
            raise

    def confirm(self, body):
        return self._confirm(body,None)

    def _confirm(self, body, original):
        d, rev = fields(body)
        form = form_data(body.get('form'))
        eid = body.get('estimate_id')
        require(isinstance(eid,str))
        with self.store.tx() as db:
            row = current(db,d)
            require(row and bool(row['parent']) == (original is not None)
                    and (not original or original==row['work'])
                    and row['latest']==eid and rev==row['revision'] and row['form']==encode(form))
            wid = row['work']
            w = find(db,wid)
            est = db.execute('SELECT * FROM estimates WHERE id=? AND work=? AND draft=? AND revision=?',
                             (eid,wid,d,rev)).fetchone()
            require(est and not w['deleting'])
            if est['confirmed']:
                require(not original or w['intent'] not in {'TRASH','CANCEL'})
                return {'id':wid, 'state':display(w)} if original else {'id':wid}
            permitted(w,row)
            require(json.loads(w['config']).get('mode')==self.config.get('mode'),
                    '确认时的运行模式已改变，请先恢复原来的配置。','mode')
            data = json.loads(est['data'])
            require(data['form']==form)
            stamp = time.time_ns()
            db.execute('UPDATE estimates SET confirmed=? WHERE id=?',(stamp,eid))
            db.execute("""UPDATE works SET created=coalesce(created,?),confirmed=?,proposal=NULL,
                title=?,story=?,style=?,ratio=?,low_ms=?,high_ms=?,epoch=epoch+1,
                intent='RUN',phase='queued',block=NULL,message=NULL,progress=NULL,touched=?
                WHERE id=?""",(stamp,eid,data['title'],form['story'],data['style'],form['ratio'],
                               data['low_ms'],data['high_ms'],stamp,wid))
            event(db,wid,'reconfirmed' if original else 'confirmed',estimate=eid)
        self._wake()
        return {'id':wid,'state':'working'} if original else {'id':wid}

    def list_works(self, page=1, size=12, trash=False):
        require(type(page) is int and page>0 and type(size) is int and 1<=size<=50,
                '页码应为正整数，每页应为 1 至 50 条。','invalid_page',400)
        # Snapshot the running workers before entering the database transaction.
        with self.cv:
            active = frozenset(self.active)
        with self.store.tx(False) as db:
            total = db.execute('SELECT count(*) FROM works WHERE trash=? AND created IS NOT NULL',
                               (bool(trash),)).fetchone()[0]
            page = min(page, max(1,(total+size-1)//size))
            rows = db.execute("""SELECT id,title,thumb IS NOT NULL AS thumb,srt IS NOT NULL AS srt,
                       progress,intent,phase,block,proposal,trash,deleting FROM works
                       WHERE trash=? AND created IS NOT NULL ORDER BY created DESC,id DESC
                       LIMIT ? OFFSET ?""",(bool(trash),size,(page-1)*size))
            items = [dict(id=w['id'],title=w['title'],state=display(w),actions=actions(w),
                          thumbnail=f"/api/works/{w['id']}/media/thumb" if w['thumb'] else None,
                          progress=w['progress'], **card_activity(db,w,active),
                          **({'resume_scope': TIMING_REVIEW_RESUME}
                             if w['block']=='board_timing_recheck' and not w['trash'] else {})) for w in rows]
        return dict(page=page,size=size,total=total,items=items)

    def detail(self, wid):
        with self.store.tx(False) as db:
            w = find(db,wid)
            require(w['created'],'作品尚未创建。','not_found',404)
            status = {'deleting':'正在彻底删除','working':'制作中','done':'已完成',
                      'paused':'已暂停','failed':'制作遇到问题','blocked':'等待处理'}[display(w)]
            if w['intent']=='CANCEL':
                status = '已取消'
            if w['proposal'] and w['block']=='reconfirm':
                status = '等待重新确认'
            return dict(status=status,message=w['message'] or '',
                        **{k:w[k] for k in ('id','title','story','style','ratio',
                                             'duration_ms','low_ms','high_ms')})

    @contextmanager
    def media_lease(self, wid, kind):
        kind = 'video' if kind=='download' else kind
        require(kind in {'video','thumb','srt'},'找不到文件。','not_found',404)
        with self._lease(wid) as root:
            with self.store.tx(False) as db:
                w = find(db,wid)
                require(w['phase']=='done' and w[kind] and
                        (not w['trash'] or kind=='thumb'), '当前无法读取这份文件。','not_found',404)
            path = private_file(root,w[kind])
            require(fingerprint(path)==json.loads(w['hashes'])[kind],
                    '文件发生变化，请检查本地文件。','changed_file')
            yield path

    def action(self, wid, action, body=None):
        body = body or {}
        if action=='reconfirm':
            return self._confirm(body,wid)
        with self.sends[hash(wid)%len(self.sends)], self.cv:
            with self.store.tx() as db:
                w = find(db,wid)
                require(w['created'] is not None, '作品尚未创建。','not_found',404)
                if 'resume_scope' in body:
                    require(action=='resume' and w['block']=='board_timing_recheck' and
                            body['resume_scope']==TIMING_REVIEW_RESUME,
                            '作品状态已变化，请刷新后再继续。','stale')
                if action=='purge':
                    require(body.get('confirm') is True and w['trash'],'请确认要彻底删除这部作品。')
                    pending = list(db.execute("SELECT id FROM attempts WHERE work=? AND state='pending'",(wid,)))
                    # Keep only the directory locator and an anonymous trash entry while draining.
                    for table in TABLES:
                        db.execute(f'DELETE FROM {table} WHERE work=?',(wid,))
                    db.execute("""UPDATE works SET deleting=1,title='正在彻底删除',story=NULL,
                        style=NULL,ratio=NULL,progress=NULL,low_ms=NULL,high_ms=NULL,duration_ms=NULL,
                        thumb=NULL,srt=NULL,report=NULL,hashes=NULL,video=NULL,config='{}',
                        block=NULL,message=NULL,confirmed=NULL,prior=NULL,proposal=NULL,
                        phase='deleting',epoch=epoch+1 WHERE id=?""",(wid,))
                else:
                    require(not w['deleting'],'作品正在彻底删除。','deleting')
                    if action=='revise':
                        require('revise' in actions(w))
                        return self._revise(db,w)
                    if action=='trash':
                        if not w['trash']:
                            db.execute("""UPDATE works SET trash=1,prior=intent,intent='TRASH',
                                          epoch=epoch+1 WHERE id=?""",(wid,))
                    elif action=='restore':
                        require(w['trash'],'作品不在回收站。')
                        db.execute("""UPDATE works SET trash=0,intent=CASE WHEN prior='RUN'
                                  AND phase!='done' THEN 'PAUSE' ELSE prior END,
                                  prior=NULL,epoch=epoch+1 WHERE id=?""",(wid,))
                    else:
                        require(not w['trash'] and w['phase']!='done','当前作品不能执行此操作。')
                        if action=='resume':
                            if w['block'] in HARD:
                                raise Problem(w['block'],w['message'])
                            if w['proposal']:
                                require(w['intent']=='CANCEL','请打开修改后的方案重新确认。')
                                db.execute("UPDATE works SET intent='PAUSE' WHERE id=?",(wid,))
                            elif w['intent']!='RUN' or w['block']:
                                require(not (self.config.get('mode')=='mock' and
                                        json.loads(w['config']).get('mode')=='live'),
                                        '请使用原来的真实服务配置重新启动。','mode')
                                self.governor.local_load()
                                if w['block']=='screenplay_recheck':
                                    ctx = Context(self,w,self.store.files/wid)
                                    require(ctx._legacy_screenplay(db,w,activate=True),BOARD_MISMATCH,'unresolved')
                                if w['block']=='board_timing_recheck':
                                    ctx = Context(self,w,self.store.files/wid)
                                    require(ctx._upgrade_timing_review(db,w,activate=True,
                                            continue_make=body.get('resume_scope')==TIMING_REVIEW_RESUME),
                                            BOARD_MISMATCH,'unresolved')
                                db.execute("""UPDATE works SET intent='RUN',block=NULL,message=NULL,
                                            epoch=epoch+1,touched=? WHERE id=?""",(time.time_ns(),wid))
                        elif action in ('pause','cancel'):
                            intent = action.upper()
                            require(intent!='PAUSE' or w['intent']!='CANCEL')
                            db.execute('UPDATE works SET intent=?,epoch=epoch+1 WHERE id=?',(intent,wid))
                        else:
                            raise Problem('bad_action','不支持这项操作。',400)
                    if action in ('trash','cancel'):
                        db.execute("""UPDATE attempts SET cancel_state='requested' WHERE work=?
                                   AND state IN ('pending','sending')""",(wid,))
                    event(db,wid,'action',action=action)
                    state = display(find(db,wid))
            if action=='purge':
                for r in pending:
                    self.governor.release(r[0])
                state = 'deleted' if self._clean(wid) else 'deleting'
            self.cv.notify_all()
        return dict(id=wid,state=state)

    def _revise(self,db,w):
        r = current(db,w['proposal'])
        permitted(w,r)
        proposal = json.loads(r['proposal'])
        draft = preview(None,r['revision'],{})
        if r['latest']:
            data = db.execute('SELECT data FROM estimates WHERE id=?',(r['latest'],)).fetchone()[0]
            draft = preview(r['latest'],r['revision'],json.loads(data))
        return dict(draft,draft=r['draft'],form=json.loads(r['form']) if r['form'] else proposal['form'],
                    reason=proposal['reason'],options=proposal['options'],actual_ms=proposal['actual_ms'])

    def _propose(self, db, w, exc):
        proposal = dict(exc.proposal)
        form = form_data(proposal['form'])
        proposal = estimate_data(proposal,form)
        proposal.setdefault('actual_ms', None)
        proposal.setdefault('reason',exc.message)
        proposal.setdefault('options',['接受修改后的方案','返回修改','取消制作'])
        d, eid = 'rev-'+uid(),uid()
        db.execute("""INSERT INTO drafts(draft,work,revision,form,latest,parent,proposal,opened)
                   VALUES(?,?,0,?,?,?,?,?)""",
                   (d,w['id'],encode(form),eid,w['confirmed'],encode(proposal),time.time_ns()))
        db.execute('INSERT INTO estimates VALUES (?,?,?,0,?,NULL)',(eid,w['id'],d,encode(proposal)))
        db.execute('UPDATE works SET proposal=? WHERE id=?',(d,w['id']))
        block(db,w['id'],'reconfirm',proposal['reason'])

    def _worker(self):
        while not self.stop.is_set():
            wid = None
            try:
                self._sweep_receipts()
                with self.cv:
                    with self.store.tx(False) as db:
                        ready = db.execute("""SELECT id FROM works w WHERE deleting=0 AND phase!='trial' AND (
                            EXISTS (SELECT 1 FROM attempts a WHERE a.work=w.id AND a.state='pending'
                             AND (a.cancel_state='requested' OR (a.code IS NULL AND
                             (a.cancel_state IS NULL OR a.cancel_state='unsupported'))))
                            OR (created IS NOT NULL AND phase!='done' AND intent='RUN'
                                AND block IS NULL)) ORDER BY touched""")
                        wid = next((row[0] for row in ready if row[0] not in self.active), None)
                    if not wid:
                        self.cv.wait(1)
                        continue
                    self.active.add(wid)
                with self._lease(wid,create=True) as root:
                    self._run(wid,root)
            except Problem as e:
                if wid and e.code not in {'not_found','deleting','interrupted','stale'}:
                    self._failure(wid,e)
            except Exception:
                if wid:
                    self._failure(wid,Problem('local_error','本机处理失败，请检查可用空间和依赖后继续。'))
                self.stop.wait(.2)
            finally:
                if wid:
                    with self.cv:
                        self.active.discard(wid)
                        self.cv.notify_all()

    def _sweep_receipts(self):
        # Keep the durable attempt and checksum; only the secret bearer-like URL expires.
        with self.cv:
            if time.monotonic() < self.next_receipt_sweep:
                return
            self.next_receipt_sweep = time.monotonic() + 60
            with self.store.tx(False) as db:
                rows = list(db.execute('SELECT work,path FROM image_uploads WHERE expires_at<=? AND removed=0',
                                       (int(time.time()),)))
            for w, path in rows:
                root = self.store.files / w
                try:
                    private_file(root,path).unlink()
                except Problem as exc:
                    if exc.code!='missing_file':
                        continue
                except OSError:
                    continue  # Retry on the next cleanup pass.
                with self.store.tx() as db:
                    db.execute('UPDATE image_uploads SET removed=1 WHERE work=? AND path=?',(w,path))

    def _failure(self,wid,error):
        try:
            with self.store.tx() as db:
                block(db,wid,error.code,error.message)
        except (Problem,sqlite3.Error):
            pass

    def _run(self,wid,root):
        with self.store.tx(False) as db:
            w = find(db,wid)
            outstanding = list(db.execute("SELECT * FROM attempts WHERE work=? AND state='pending'",(wid,)))
        ctx = Context(self,w,root)
        if ctx.config.get('mode')=='live' and self.config.get('mode')!='live':
            with self.store.tx() as db:
                db.execute("UPDATE attempts SET code='mode',cancel_state=NULL WHERE work=? AND state='pending'",(wid,))
            raise Problem('mode','请使用原来的真实服务配置重新启动，再继续。')
        for rec in outstanding:
            ctx._poll(rec['id'])
        with self.store.tx(False) as db:
            w = find(db,wid)
            if w['block'] or w['intent']!='RUN' or w['phase']=='done' or not w['confirmed']:
                return
            ctx._check(db)
            est = db.execute('SELECT data FROM estimates WHERE work=? AND id=? AND confirmed IS NOT NULL',
                             (wid,w['confirmed'])).fetchone()
            require(est,'找不到确认记录，请核查本地数据。','confirmation')
        try:
            result = self.pipeline.produce(json.loads(est[0]),ctx)
            ctx.check()
            duration = result.get('duration_ms')
            require(type(duration) is int and w['low_ms']<=duration<=w['high_ms'],
                    '成片时长超出已确认的区间，需要重新检查。','duration')
            hashes = {k:fingerprint(private_file(root,result.get(k))) for k in ('video','thumb','srt')
                      if k!='srt' or result.get('srt')}
            with self.store.tx() as db:
                ctx._check(db)
                db.execute("""UPDATE works SET video=?,thumb=?,srt=?,duration_ms=?,report=?,hashes=?,
                    progress=100,phase='done' WHERE id=?""",
                    (result['video'],result['thumb'],result.get('srt'),duration,
                     encode(result['report']),encode(hashes),wid))
                event(db,wid,'published',hashes=hashes)
        except Problem as exc:
            if exc.code in {'interrupted','stale','not_found','deleting'}:
                return
            with self.store.tx() as db:
                now = find(db,wid)
                if now['deleting'] or now['epoch']!=w['epoch']:
                    return
                if exc.code=='reconfirm' and hasattr(exc,'proposal') and not now['block']:
                    self._propose(db,w,exc)
                else:
                    block(db,wid,exc.code,exc.message)


def mark_review(db,wid,key):
    db.execute("""WITH RECURSIVE touched(node) AS (
        SELECT child FROM edges WHERE work=? AND parent=?
        UNION SELECT child FROM edges JOIN touched ON parent=touched.node WHERE work=?)
        UPDATE heads SET review=1 WHERE work=? AND node IN (SELECT node FROM touched)""",
        (wid,key,wid,wid))


def put_head(db,wid,key,version,deps):
    if not db.execute('SELECT 1 FROM heads WHERE work=? AND node=? AND version=?',
                      (wid,key,version)).fetchone():
        mark_review(db,wid,key)
    db.execute('DELETE FROM edges WHERE work=? AND child=?',(wid,key))
    for parent in deps:
        cycle = db.execute("""WITH RECURSIVE chain(node) AS (SELECT ?
            UNION SELECT parent FROM edges JOIN chain ON child=chain.node WHERE work=?)
            SELECT 1 FROM chain WHERE node=?""",(parent,wid,key)).fetchone()
        require(not cycle,'步骤依赖出现循环。','cycle')
        db.execute('INSERT INTO edges VALUES (?,?,?)',(wid,parent,key))
    db.execute('INSERT OR REPLACE INTO heads VALUES(?,?,?,0,?)',(wid,key,version,encode(deps)))


def extras(db,wid,key):
    return db.execute('SELECT coalesce(sum(extra),0) FROM grants WHERE work=? AND node=?',
                      (wid,key)).fetchone()[0]


def spent(db,wid,key):
    return db.execute('SELECT count(*) FROM attempts WHERE work=? AND node=? AND counted=1',
                      (wid,key)).fetchone()[0]


def planning_decision(db,wid):
    row = db.execute("""SELECT p.best FROM problems p JOIN works w ON p.work=w.id
                      WHERE p.work=? AND p.node='screenplay' AND p.issue=? AND p.clear=0
                      AND json_extract(p.best,'$.confirmed')=w.confirmed""",(wid,PLANNING)).fetchone()
    return json.loads(row[0]) if row else {}


def stalled(db,wid,key):
    allowance = extras(db,wid,key)
    for row in db.execute("SELECT * FROM problems WHERE work=? AND node=? AND clear=0",(wid,key)):
        if key=='screenplay' and row['issue']==PLANNING:
            best = json.loads(row['best'])
            if 'phase' in best:
                if best.get('stop_at',-1)>=allowance:
                    return True
                continue
        if row['stalled'] >= 2+allowance:
            return True
    return False


def limit(db,wid,key):
    """Additional room is earned one revision at a time, not a pool of eight retries."""
    base = 1 if key.startswith('apimart-upload:') else 3
    if key in BOARD_TEXT:
        policy = planning_decision(db,wid)
        # Once a board passes, its paid revisions remain spent. They must neither
        # buy later timing edits nor consume a future explicit one-off grant.
        paid = db.execute("""SELECT evidence FROM inspections WHERE work=? AND node='screenplay'
                           AND issue=? AND passed=1 ORDER BY stamp DESC LIMIT 1""",(wid,BOARD_OK)).fetchone()
        used = json.loads(paid[0]).get('automatic_used',{}).get(key,0) if paid else 0
        base = min(BOARD_FUSE,max(base,used,policy.get(key,0)))
    return base+extras(db,wid,key)


def planning_progress(db,wid,prior,current,evidence):
    # Error positions/check names are program-defined; mutable prose is not progress.
    old = planning_decision(db,wid)
    # Once this board has passed independent review, a downstream revision is
    # not a new first-round planning run. Check the recorded pass, including an
    # inherited board retained across a duration-only reconfirmation.
    def shooting_brief(row):
        facts = json.loads(json.loads(row['inputs'])['input'])
        return tuple(facts[k] for k in ('plan','style','ratio'))

    brief = shooting_brief(current)
    approved = db.execute("""SELECT v.confirmed,v.inputs FROM inspections i JOIN versions v
            ON v.id=i.version AND v.work=i.work AND v.node=i.node
            WHERE i.work=? AND i.node='screenplay' AND i.issue=? AND i.passed=1
              AND v.scope='production'""",(wid,BOARD_OK))
    after_review = old.get('after_review') or any(v['confirmed']==current['confirmed'] or
                                                shooting_brief(v)==brief for v in approved)
    version = current['id']
    phase, findings = evidence['phase'], evidence['findings']
    require(phase in ('local','review') and isinstance(findings,list) and findings and
            all(isinstance(f,str) and f.strip() for f in findings),
            '缺少可核对的分镜检查结果。','evidence')
    from .rules.board import review_progress
    same_phase = old.get('phase')==phase
    improved = (not old.get('phase') or (old['phase']=='local' and phase=='review') or
                (same_phase and (review_progress(old,evidence) if phase=='review' else
                                 set(findings)<set(old['findings']))))

    stopped = (not improved or evidence.get('repeat',False) or findings==['repair_scope'] or
               bool(json.loads(current['inputs']).get('review_upgrade')))
    decision = dict(old,version=version,confirmed=find(db,wid)['confirmed'])
    if stopped:
        decision.setdefault('phase',phase)
        decision.setdefault('findings',sorted(set(findings)))
        decision['stop_at'] = extras(db,wid,'screenplay')
    else:
        decision.update(phase=phase,findings=sorted(set(findings)))
        if phase=='review':
            retired = set(old.get('retired',())) | (set(old['findings'])-set(findings) if same_phase else set())
            decision.update(retired=sorted(retired))
        decision.pop('stop_at',None)
        if not after_review:
            for key in BOARD_TEXT:
                # One next correction, and one review of the new locally valid result.
                decision[key] = min(BOARD_FUSE,max(3,spent(db,wid,key)-extras(db,wid,key)+1))
    if after_review:
        decision['after_review'] = True
        for key in BOARD_TEXT:
            decision.pop(key,None)
    count = (prior['stalled']+1 if prior else 1) if stopped else 0
    db.execute('INSERT OR REPLACE INTO problems VALUES (?,?,?,?,?,0)',
               (wid,'screenplay',PLANNING,encode(decision),count))
    event(db,wid,'screenplay_decision',version=version,phase=phase,
          findings=sorted(set(findings)),continue_repair=not stopped and
          spent(db,wid,'screenplay')<limit(db,wid,'screenplay'))
    return stopped


def media_files(root,obj):
    hashes = {}
    def visit(value):
        if isinstance(value,dict):
            for k,v in value.items():
                if k in ('path','video','thumb','srt','audio') and isinstance(v,str) and v:
                    try:
                        path = private_file(root,v)
                    except (Problem,OSError,ValueError):
                        if k=='path' and value.get('sha256'):
                            raise
                        continue  # metadata, not a file
                    if v not in hashes:
                        hashes[v] = fingerprint(path)
                    require(k!='path' or not value.get('sha256') or value['sha256']==hashes[v],
                            '素材校验值与记录不同。','changed_file')
                elif isinstance(v,(dict,list)):
                    visit(v)
        elif isinstance(value,list):
            for item in value:
                visit(item)
    visit(obj)
    return hashes


class Context:
    def __init__(self,studio,w,root,draft=None,*,trial=None,scoped_trial=False):
        self.studio = studio
        self.work_id = w['id']
        self.epoch, self.confirmed = w['epoch'],w['confirmed']
        self.config, self.root, self.draft = json.loads(w['config']),root,draft
        self.tx = studio.store.tx
        self.trial = trial
        self.scoped_trial = bool(trial and scoped_trial)
        self.scope = encode(draft[:2]) if draft else (trial or 'production')
        # Refresh evidence only, never the actual routes or the cache identity of prior work.
        self._snapshot = self.config
        if not trial and not draft and self.config.get('mode')=='live' and studio.config.get('mode')=='live':
            from . import providers
            if studio.providers is providers:
                self.config = json.loads(w['config'])
                for route,settings in self.config.get('providers',{}).items():
                    evidence = studio.config.get('providers',{}).get(route,{}).get('evidence',{})
                    signature = providers.capability_fingerprint(self.config,route)
                    if (evidence.get('configuration_sha256')==signature and
                            providers.capability_fingerprint(studio.config,route)==signature):
                        settings['evidence'] = evidence

    def _check(self,db):
        require(not self.studio.stop.is_set(),'服务正在停止。','interrupted')
        w = find(db,self.work_id)
        require(w['epoch']==self.epoch and w['confirmed']==self.confirmed and not w['deleting'],
                '这部作品的状态已改变。','interrupted')
        require(self.studio.config.get('mode')==self.config.get('mode'),
                '服务模式已改变，请先恢复原来的配置。','mode')
        if self.trial:
            require(w['phase']=='trial' and w['confirmed']==self.trial and not w['block']
                    and w['intent']=='RUN', '能力试验未获准或已经暂停。','trial')
        elif self.draft:
            d,rev,token = self.draft
            row = current(db,d)
            require(row and row['token']==token and row['revision']==rev)
            permitted(w,row)
        else:
            usable(w)
        return w

    def check(self):
        with self.tx(False) as db:
            self._check(db)

    def progress(self,stage,percent=None):
        with self.tx() as db:
            self._check(db)
            if not self.draft:
                db.execute('UPDATE works SET phase=?,progress=? WHERE id=?',
                           ('making:'+stage,None if percent is None else max(0,min(int(percent),99)),self.work_id))
            event(db,self.work_id,'stage',stage=stage,percent=percent)

    def evidence(self,key,data):
        with self.tx() as db:
            self._check(db)
            event(db,self.work_id,'evidence',node=key,data=data,confirmed=self.confirmed)

    def parallel(self,items,fn):
        self.check()
        if getattr(self.studio.local,'nested',False):
            return [fn(item) for item in items]
        def branch(item):
            self.studio.local.nested = True
            try:
                self.check()
                return fn(item)
            finally:
                self.studio.local.nested = False
        pending = []
        try:
            for item in items:
                pending.append(self.studio.pool.submit(branch,item))
            return [future.result() for future in pending]
        finally:
            for f in pending:
                f.cancel()
            wait(pending)  # never release the work lease while a sibling may write

    def _head(self,db,key):
        return db.execute("""SELECT v.*,h.review,h.deps AS current_deps FROM heads h
               JOIN versions v ON h.version=v.id WHERE h.work=? AND h.node=?""",
               (self.work_id,key)).fetchone()

    def node(self,key):
        with self.tx(False) as db:
            self._check(db)
            v = self._head(db,key)
            if not v or not v['result']:
                return None
            reviews = db.execute('SELECT evidence FROM inspections WHERE work=? AND version=?',
                                 (self.work_id,v['id']))
            return dict(version=v['id'],status='review' if v['review'] else v['status'],
                        result=json.loads(v['result']),deps=json.loads(v['current_deps']),
                        inputs=json.loads(v['inputs']),evidence=[json.loads(r[0]) for r in reviews])

    def _matches_screenplay(self,v,facts,spec):
        if (v['work']!=self.work_id or v['node']!='screenplay' or v['scope']!='production'
                or v['kind'] not in ('text','local:screenplay') or json.loads(v['deps'])
                or (v['confirmed']!=self.confirmed and v['status']!='passed')):
            return False
        payload = json.loads(v['inputs'])
        request = json.loads(payload['input'])
        return (payload.pop('deps',None)==[] and payload.get('complex') is False
                and payload.get('schema')==spec and
                all(request.get(k)==facts[k] for k in ('plan','style','ratio'))
                and v['identity']==digest([v['kind'],'production',self._snapshot,payload,{},{}]))

    def _legacy_screenplay(self,db,w,*,activate=False):
        """Only revive the old empty budget head; never restart a paid job on boot."""
        from .rules.board import BOARD, SHOT, FIRST_FRAME, temporary_first_frames
        from .rules.contract import schema, validate
        wid = self.work_id
        head = self._head(db,'screenplay')
        if (self.config.get('mode')!='live' or self.studio.config.get('mode')!='live'
                or w['phase']!='making:核对分镜' or w['proposal'] or not w['confirmed']
                or not head or head['review'] or head['status']!='running' or head['result']
                or not self._confirmed_intake(db) or not self._board_route()
                or spent(db,wid,'screenplay')!=3 or extras(db,wid,'screenplay')
                or json.loads(head['current_deps'])
                or db.execute("""SELECT 1 FROM attempts a WHERE work=? AND state='unconfirmed'
                        AND NOT EXISTS (SELECT 1 FROM attempts b WHERE b.work=a.work AND b.node=a.node
                            AND b.version=a.version AND b.state='done' AND b.counted=1)""",(wid,)).fetchone()
                or db.execute("""SELECT 1 FROM attempts WHERE work=? AND
                    (version=? OR node='board:review' OR state IN
                    ('unknown','pending','sending','accepted_lost','text_failed','text_retry','text_authorized'))""",
                    (wid,head['id'])).fetchone()
                or db.execute("SELECT 1 FROM problems WHERE work=? AND clear=0 AND stalled>=2",(wid,)).fetchone()):
            return False
        prior = db.execute("""SELECT v.*,i.evidence FROM attempts a
            JOIN versions v ON v.work=a.work AND v.node=a.node AND v.id=a.version
            JOIN inspections i ON i.work=v.work AND i.node=v.node AND i.version=v.id
            WHERE a.work=? AND a.node='screenplay' AND a.kind='text' AND a.route='sol'
              AND a.counted=1 AND a.state='done' AND a.cancel_state IS NULL
              AND v.status='failed' AND v.kind='text' AND v.result IS NOT NULL AND i.issue=? AND i.passed=0
              AND a.stamp=(SELECT max(stamp) FROM attempts WHERE work=? AND node='screenplay' AND counted=1)
            """,(wid,PLANNING,wid)).fetchone()
        if not prior:
            return False
        estimate = json.loads(db.execute(
            "SELECT data FROM estimates WHERE id=? AND work=? AND confirmed IS NOT NULL",
            (self.confirmed,wid)).fetchone()[0])
        facts = dict(plan=estimate['plan'],style=estimate['style'],ratio=estimate['form']['ratio'])
        design = (dict(BOARD,shots=[dict(SHOT,first_frame=FIRST_FRAME)])
                  if temporary_first_frames(self.config) else BOARD)
        spec = schema(design)
        evidence = json.loads(prior['evidence'])
        if ('phase' in evidence or evidence.get('version')!=prior['id'] or not evidence.get('reason')
                or evidence.get('issue')!='planning' or evidence.get('object')!='screenplay'
                or prior['created']>=head['created']
                or json.loads(head['inputs'])['instructions']!=json.loads(prior['inputs'])['instructions']
                or not self._matches_screenplay(prior,facts,spec)
                or not self._matches_screenplay(head,facts,spec) or head['kind']!='text'
                or json.loads(json.loads(head['inputs'])['input'])!=dict(facts,repair=evidence['reason'])
                or not validate(json.loads(prior['result']),design)):
            return False
        if activate:
            # The original version stays failed. This independent local copy still
            # has to pass both current validation and the paid, independent review.
            ver = uid()
            payload = dict(input=encode(facts),schema=spec,complex=False,origin=prior['id'],
                           result_sha256=digest(json.loads(prior['result'])))
            identity = digest(['local:screenplay','production',self._snapshot,payload,{},{}])
            db.execute("""INSERT INTO versions(id,work,node,kind,identity,inputs,result,files,created,
                    status,confirmed,deps,scope) VALUES(?,?,'screenplay','local:screenplay',?,?,?,
                    '{}',?,'done',?,'{}','production')""",
                    (ver,wid,identity,encode(dict(payload,deps=[])),prior['result'],time.time_ns(),self.confirmed))
            put_head(db,wid,'screenplay',ver,{})
            event(db,wid,'screenplay_recheck',version=ver,origin=prior['id'],empty=head['id'])
        return True

    def _upgrade_timing_review(self,db,w,*,activate=False,continue_make=False):
        """One safe re-audit of a repaired board from the old coarse timing gate."""
        from .providers import capability_fingerprint
        from .rules.board import (BOARD, SHOT, FIRST_FRAME, GATE, TIMING_V1, MEDIA_REVIEW,
                                  STORYBOARD_REVIEW, STORYBOARD_REVIEW_V1, temporary_first_frames,
                                  validate_board, storyboard_checks, physical_timeline, review_film,
                                  review_answer_ok, repair_request)
        from .rules.contract import request_payload, schema, validate
        wid = self.work_id
        checked = planning_decision(db,wid)
        head = self._head(db,'screenplay')
        used = spent(db,wid,'board:review')
        if (self.config.get('mode')!='live' or self.studio.config.get('mode')!='live'
                or w['block'] not in ('stalled','board_timing_recheck') or w['phase']!='making:核对分镜'
                or w['proposal'] or w['trash'] or w['deleting'] or w['intent'] not in ('RUN','PAUSE')
                or not self.confirmed or not head or head['id']!=checked.get('version')
                or head['review'] or head['status']!='failed' or head['kind']!='text'
                or checked.get('phase')!='review' or checked.get('findings')!=[TIMING_V1]
                or not stalled(db,wid,'screenplay') or not 2<=used<BOARD_FUSE
                or not self._confirmed_intake(db) or not self._board_route()
                or db.execute("""SELECT 1 FROM events WHERE work=? AND kind='board_timing_recheck'""",(wid,)).fetchone()
                or db.execute("""SELECT 1 FROM inspections WHERE work=? AND node='screenplay' AND passed=1""",
                              (wid,)).fetchone()
                or db.execute("""SELECT 1 FROM attempts a WHERE a.work=? AND
                    (a.node NOT IN ('intake','screenplay','board:review') OR
                     a.state IN ('unknown','pending','sending','accepted_lost','text_failed','text_retry','text_authorized')
                     OR (a.state='unconfirmed' AND NOT EXISTS (SELECT 1 FROM attempts b WHERE
                         b.work=a.work AND b.node=a.node AND b.version=a.version AND b.counted=1 AND b.state='done')))""",
                    (wid,)).fetchone()):
            return False
        estimate = json.loads(db.execute("SELECT data FROM estimates WHERE id=? AND work=?",
                                         (self.confirmed,wid)).fetchone()[0])
        facts = dict(plan=estimate['plan'],style=estimate['style'],ratio=estimate['form']['ratio'])
        design = dict(BOARD,shots=[dict(SHOT,first_frame=FIRST_FRAME)]) if temporary_first_frames(self.config) else BOARD
        spec = schema(design)
        recipe = json.loads(json.loads(head['inputs'])['input'])
        previous = db.execute("""SELECT * FROM versions WHERE id=? AND work=? AND node='screenplay'
                 AND confirmed=? AND status='failed'""",(recipe.get('repair_of'),wid,self.confirmed)).fetchone()
        if not previous:
            return False
        def proof(v):
            if (not v['result'] or not self._matches_screenplay(v,facts,spec) or
                    v['confirmed']!=self.confirmed):
                return None
            if v['kind']=='text' and not db.execute("""SELECT 1 FROM attempts WHERE work=? AND version=?
                    AND node='screenplay' AND kind='text' AND route='sol' AND counted=1 AND state='done'
                    AND cancel_state IS NULL""",(wid,v['id'])).fetchone():
                return None
            row = db.execute("""SELECT evidence FROM inspections WHERE work=? AND node='screenplay'
                          AND version=? AND issue=? AND passed=0""",(wid,v['id'],PLANNING)).fetchone()
            if not row:
                return None
            grounding = json.loads(row['evidence'])
            raw = json.loads(v['result'])
            original_inputs = json.loads(v['inputs'])
            if (not validate(raw,design) or grounding.get('phase')!='review' or
                    grounding.get('findings')!=[TIMING_V1] or
                    (v['kind']=='local:screenplay' and original_inputs.get('result_sha256')!=digest(raw))):
                return None
            validate_board(raw,estimate)
            if grounding.get('review_sha256')!=digest(raw):
                return None
            checks = storyboard_checks(raw,legacy=True)
            film = json.loads(original_inputs['input'])
            film = film if 'repair' in film and 'repair_of' not in film else facts
            packet = dict(checks=checks,observed_times_ms=[],data=dict(film=film,board=raw))
            for prompt in (STORYBOARD_REVIEW_V1,MEDIA_REVIEW):
                expected = request_payload(prompt,packet,GATE,deps=['screenplay'],complex=len(raw['scenes'])>1)
                bare = {k:value for k,value in expected.items() if k!='deps'}
                route,_ = self._route('text',bare)
                if capability_fingerprint(self.config,route)!=capability_fingerprint(self.studio.config,route):
                    continue
                identity = self._identity('text',bare,{'screenplay':v['id']})
                review = db.execute("""SELECT r.result,i.evidence FROM versions r
                    JOIN attempts a ON a.work=r.work AND a.node=r.node AND a.version=r.id
                    JOIN inspections i ON i.work=r.work AND i.node=r.node AND i.version=r.id
                    WHERE r.work=? AND r.node='board:review' AND r.confirmed=? AND r.scope='production'
                      AND r.identity=? AND r.inputs=? AND r.status='passed' AND r.result IS NOT NULL
                      AND a.kind='text' AND a.route=? AND a.counted=1 AND a.state='done' AND a.cancel_state IS NULL
                      AND (a.request IS NOT NULL OR a.task IS NOT NULL) AND i.passed=1""",
                    (wid,self.confirmed,identity,encode(expected),route)).fetchone()
                if review:
                    result = json.loads(review['result'])
                    if (review_answer_ok(result,checks,()) and
                            result['findings']==json.loads(review['evidence']).get('findings') and
                            [x['check'] for x in result['findings'] if x['verdict']=='wrong']==[TIMING_V1] and
                            json.loads(grounding['reason'])==[x for x in result['findings'] if x['verdict']=='wrong']):
                        return grounding,raw
            return None
        old, revised = proof(previous), proof(head)
        prior_record = dict(version=previous['id'],inputs=json.loads(previous['inputs']),result=json.loads(previous['result']))
        if (not old or not revised or recipe!=repair_request(facts,prior_record,old[0]) or
                [s['duration_ms'] for s in old[1]['shots']]!=[s['duration_ms'] for s in revised[1]['shots']] or
                physical_timeline(old[1])==physical_timeline(revised[1]) or
                not estimate['low_ms']<=sum(s['duration_ms'] for s in revised[1]['shots'])<=estimate['high_ms']):
            return False
        if activate:
            ver = uid()
            review_payload = request_payload(STORYBOARD_REVIEW,dict(checks=storyboard_checks(revised[1]),
                         observed_times_ms=[],data=dict(film=review_film(facts),board=revised[1])),
                         GATE,complex=len(revised[1]['scenes'])>1)
            review_payload.pop('deps')
            review_identity = self._identity('text',review_payload,{'screenplay':ver})
            payload = dict(input=encode(facts),schema=spec,complex=False,origin=head['id'],
                           result_sha256=digest(json.loads(head['result'])),review_upgrade=used,
                           review_upgrade_identity=review_identity)
            identity = self._identity('local:screenplay',payload,{})
            db.execute("""INSERT INTO versions(id,work,node,kind,identity,inputs,result,files,created,
                       status,confirmed,deps,scope) VALUES(?,?,'screenplay','local:screenplay',?,?,?,
                       '{}',?,'done',?,'{}','production')""",
                       (ver,wid,identity,encode(dict(payload,deps=[])),head['result'],time.time_ns(),self.confirmed))
            put_head(db,wid,'screenplay',ver,{})
            # Only the new, explicit resume action grants production after review.
            # Keep this in the event, not in the existing provider request identity.
            scope = {'continue_make':True} if continue_make else {}
            event(db,wid,'board_timing_recheck',version=ver,origin=head['id'],board_review_attempts=used,**scope)
        return True

    def _timing_review_slot(self,db,key,ver):
        if key!='board:review':
            return 0
        board = self._head(db,'screenplay')
        if not board:
            return 0
        inputs = json.loads(board['inputs'])
        if 'review_upgrade' not in inputs:
            return 0
        # A legacy rescue never falls back to the normal allowance, even if
        # the card has old grants. Only its original accepted task may be polled.
        audit = self._head(db,key)
        used = inputs['review_upgrade']
        require(self.scope=='production' and board['scope']=='production' and board['kind']=='local:screenplay'
                and audit and audit['id']==ver and audit['kind']=='text' and audit['scope']=='production'
                and not board['review'] and not audit['review'] and
                audit['confirmed']==self.confirmed and board['confirmed']==self.confirmed and
                board['status']=='done' and json.loads(audit['deps'])=={'screenplay':board['id']} and
                type(used) is int and 2<=used<BOARD_FUSE and
                inputs.get('review_upgrade_identity')==audit['identity'],BOARD_MISMATCH,'unresolved')
        record = db.execute("SELECT data FROM events WHERE work=? AND kind='board_timing_recheck'",
                            (self.work_id,)).fetchone()
        binding = json.loads(record[0]) if record else {}
        route,_ = self._route('text',json.loads(audit['inputs']))
        from .providers import capability_fingerprint
        require(binding.get('version')==board['id'] and binding.get('origin')==inputs.get('origin') and
                binding.get('board_review_attempts')==used and
                capability_fingerprint(self.config,route)==capability_fingerprint(self.studio.config,route),
                BOARD_MISMATCH,'unresolved')
        require(used==spent(db,self.work_id,key),
                '这次旧分镜的升级复审已提交过，未再次付费。请先核对审核结果。','stalled')
        return used+1

    def pause_after_timing_review(self):
        # Old activations and empty-body clients authorized only the review.
        wid = self.work_id
        with self.tx() as db:
            self._check(db)
            head = self._head(db,'screenplay')
            if (not head or head['status']!='passed' or head['kind']!='local:screenplay' or
                    db.execute("SELECT 1 FROM events WHERE work=? AND kind='board_timing_recheck_complete'",
                               (wid,)).fetchone()):
                return
            inputs = json.loads(head['inputs'])
            if not inputs.get('review_upgrade'):
                return
            saved = db.execute("SELECT data FROM events WHERE work=? AND kind='board_timing_recheck'",(wid,)).fetchone()
            binding = json.loads(saved[0]) if saved else {}
            if (binding.get('continue_make') is True and binding.get('version')==head['id'] and
                    binding.get('origin')==inputs.get('origin') and
                    binding.get('board_review_attempts')==inputs['review_upgrade']):
                return
            db.execute("""UPDATE works SET block='board_timing_verified',intent='PAUSE',
                          message=?,epoch=epoch+1 WHERE id=?""",
                       ('新版分镜审核已通过。已暂停在开拍前，点「继续」才开始准备素材。',wid))
            event(db,wid,'board_timing_recheck_complete',version=head['id'])
        raise Problem('interrupted','新版分镜审核已通过，已暂停在开拍前。')

    def _board_route(self):
        from .providers import capability_fingerprint
        return (capability_fingerprint(self.config,'sol')==
                capability_fingerprint(self.studio.config,'sol'))

    def reuse_legacy_board_review(self,payload):
        """An exact legacy audit may already be accepted or need receipt recovery."""
        from .providers import capability_fingerprint
        from .rules.board import review_answer_ok
        key = 'board:review'
        with self.tx(False) as db:
            self._check(db)
            v = self._head(db,key)
            if not v or v['review'] or v['scope']!=self.scope or v['kind']!='text':
                return False
            deps = self._deps(db,payload.get('deps',[]))
            bare = {k:value for k,value in payload.items() if k!='deps'}
            if (json.loads(v['current_deps'])!=deps or json.loads(v['inputs'])!=payload or
                    v['identity']!=self._identity('text',bare,deps)):
                return False
            route,_ = self._route('text',bare)
            if capability_fingerprint(self.config,route)!=capability_fingerprint(self.studio.config,route):
                return False
            if v['status'] in ('done','passed') and v['result']:
                review = json.loads(payload['input'])
                if not review_answer_ok(json.loads(v['result']),review['checks'],review['observed_times_ms']):
                    return False
                states = ('done',)
            else:
                states = ('pending','text_retry','text_authorized') if v['status']=='running' else ()
            return any(row['state'] in states for row in db.execute("""SELECT state FROM attempts
                      WHERE work=? AND node=? AND version=? AND kind='text' AND route=? AND counted=1""",
                      (self.work_id,key,v['id'],route)))

    def screenplay_candidate(self,facts,design):
        """Read only the current confirmed draft, including its original pending payload."""
        from .rules.contract import schema
        wid = self.work_id
        with self.tx(False) as db:
            self._check(db)
            v = self._head(db,'screenplay')
            if not v:
                return None
            matches = self._matches_screenplay(v,facts,schema(design))
            if v['confirmed']!=self.confirmed and not matches:
                return None
            require(not v['review'] and matches and self._board_route(),BOARD_MISMATCH,'unresolved')
            inputs = json.loads(v['inputs'])
            if v['status']=='running' and not v['result']:
                require(v['kind']=='text',BOARD_MISMATCH,'unresolved')
                return dict(status='pending',inputs=inputs)
            require(v['result'] and v['status'] in ('failed','done','passed'),BOARD_MISMATCH,'unresolved')
            result = json.loads(v['result'])
            if v['kind']=='local:screenplay':
                require(inputs.get('result_sha256')==digest(result),BOARD_MISMATCH,'unresolved')
            else:
                require(db.execute("""SELECT 1 FROM attempts WHERE work=? AND version=? AND node='screenplay'
                    AND kind='text' AND state='done' AND counted=1 AND route=?""",
                    (wid,v['id'],self._route('text',inputs)[0])).fetchone(),BOARD_MISMATCH,'unresolved')
            reviews = db.execute("""SELECT evidence FROM inspections WHERE work=? AND node='screenplay'
                               AND version=? AND passed=0 ORDER BY stamp""",(wid,v['id']))
            evidence = [json.loads(r[0]) for r in reviews]
            require(v['status']!='failed' or evidence,BOARD_MISMATCH,'unresolved')
            status = 'recheck' if v['kind']=='local:screenplay' and v['status']=='done' else v['status']
            return dict(status=status,version=v['id'],inputs=inputs,result=result,evidence=evidence)

    def check_screenplay_repeat(self,signature):
        """Reject A→A or A→B→A before buying another review of the normalized A."""
        with self.tx(False) as db:
            self._check(db)
            v = self._head(db,'screenplay')
            if v['status']!='done' or (v['kind']=='local:screenplay' and
                    json.loads(v['inputs']).get('review_upgrade')):
                return
            match = db.execute("""SELECT i.evidence FROM versions old JOIN inspections i
                      ON old.id=i.version AND i.work=old.work AND i.node=old.node
                      WHERE old.work=? AND old.node='screenplay' AND old.status='failed'
                      AND old.confirmed=? AND i.passed=0 AND i.issue=?
                      AND json_extract(i.evidence,'$.review_sha256')=?
                      ORDER BY i.stamp DESC LIMIT 1""",(self.work_id,self.confirmed,PLANNING,signature)).fetchone()
        if match:
            proof = json.loads(match[0])
            self.quality('screenplay',v['id'],False,dict(proof,version=v['id'],repeat=True))

    def _targeted_revision(self,db,key,ver):
        """Extra automatic room belongs only to a correction of the inspected version."""
        current = self._head(db,key)
        board = self._head(db,'screenplay')
        policy = planning_decision(db,self.work_id)
        require(policy and current and current['id']==ver and current['kind']=='text' and not current['review']
                and current['confirmed']==self.confirmed and self.scope==current['scope']=='production'
                and board and not board['review'] and board['confirmed']==self.confirmed
                and (key=='screenplay' or (board['status']=='done' and
                     json.loads(current['deps'])=={'screenplay':board['id']}))
                and self._board_route() and board['kind']=='text',BOARD_MISMATCH,'unresolved')
        previous = db.execute("""SELECT v.inputs,v.result,i.evidence FROM versions v JOIN inspections i
                ON i.work=v.work AND i.node=v.node AND i.version=v.id
                WHERE v.work=? AND v.node='screenplay' AND v.id=? AND v.status='failed' AND
                v.confirmed=? AND v.scope='production' AND i.passed=0 AND i.issue=?""",
                (self.work_id,policy['version'],self.confirmed,PLANNING)).fetchone()
        require(previous,BOARD_MISMATCH,'unresolved')
        from .rules.board import repair_request
        source = json.loads(json.loads(previous['inputs'])['input'])
        facts = {k:source[k] for k in ('plan','style','ratio')}
        record = dict(version=policy['version'],inputs=json.loads(previous['inputs']),
                      result=json.loads(previous['result']))
        expected = repair_request(facts,record,json.loads(previous['evidence']))
        require(json.loads(board['inputs']).get('input')==encode(expected),BOARD_MISMATCH,'unresolved')

    def _deps(self,db,parents):
        deps = {}
        for key in parents:
            row = self._head(db,key)
            require(row and row['result'] and not row['review'],'请先复核依赖的素材。','dependency')
            deps[key] = row['id']
        return deps

    def invalidate(self,key,reason):
        with self.tx() as db:
            self._check(db)
            require(self._head(db,key) and reason,'没有对应的素材或原因。','dependency')
            db.execute('UPDATE heads SET review=1 WHERE work=? AND node=?',(self.work_id,key))
            mark_review(db,self.work_id,key)
            event(db,self.work_id,'review',node=key,reason=reason)

    def retain(self,key,version,evidence):
        # Retention is permission to reuse an existing result under a new dependency
        # selection. Keep both the original identity and the reviewed alias.
        with self.tx(False) as db:
            self._check(db)
            v = self._head(db,key)
            require(v and v['id']==version and v['status']=='passed' and evidence.get('reason'),
                    '只能保留已复核的合格素材。','review_required')
            deps = self._deps(db,json.loads(v['current_deps']))
        for path,sha in json.loads(v['files']).items():
            require(fingerprint(private_file(self.root,path))==sha,'待复用的文件已改变。','changed_file')
        inputs = json.loads(v['inputs'])
        identity = self._identity(v['kind'],{k:x for k,x in inputs.items() if k!='deps'},deps)
        with self.tx() as db:
            self._check(db)
            actual = self._head(db,key)
            require(actual and actual['id']==version and actual['status']=='passed' and
                    deps==self._deps(db,deps),'复核期间素材已变更。','review_required')
            db.execute('INSERT OR REPLACE INTO reuse VALUES(?,?,?,?,?)',
                       (self.work_id,key,version,encode(deps),identity))
            put_head(db,self.work_id,key,version,deps)
            event(db,self.work_id,'retained',node=key,origin=version,
                  original_deps=json.loads(v['deps']),deps=deps,evidence=evidence)
            return json.loads(v['result'])

    def quality(self,key,version,passed,evidence):
        wid = self.work_id
        measurements = evidence.get('metrics')
        require(type(passed) is bool and all(evidence.get(k) for k in ('issue','object','reason'))
                and isinstance(measurements,dict) and all(type(v) in (int,float) and
                math.isfinite(v) and v>=0 for v in measurements.values()),
                '缺少可核对的质检依据。','evidence')
        issue = digest([evidence['issue'],evidence['object'],evidence.get('interval_ms')])
        stopped = False
        planning = key=='screenplay' and issue==PLANNING and self.scope=='production' and 'phase' in evidence
        message = BOARD_STALLED if planning else STALLED
        if planning and evidence.get('findings')==['repair_scope']:
            message = '局部修订改动了无关分镜内容，已暂停，尚未制作素材。'
        with self.tx() as db:
            self._check(db)
            row = self._head(db,key)
            require(row and row['id']==version and row['result'] and not row['review'],
                    '质检所用的素材版本已改变。','review_required')
            saved = db.execute('SELECT passed FROM inspections WHERE work=? AND version=? AND issue=?',
                               (wid,version,issue)).fetchone()
            if saved:
                require(bool(saved[0])==passed,'同一版本存在相互冲突的检查结果。','quality_conflict')
                return
            if passed and key=='screenplay' and evidence['issue']=='ok':
                evidence = dict(evidence,automatic_used={
                    node:max(0,spent(db,wid,node)-extras(db,wid,node)) for node in BOARD_TEXT})
            db.execute('INSERT INTO inspections VALUES (?,?,?,?,?,?,?)',
                       (wid,key,version,issue,int(passed),encode(evidence),time.time_ns()))
            status = 'passed' if passed and row['status']!='failed' else 'failed'
            db.execute('UPDATE versions SET status=? WHERE id=?',(status,version))
            if not passed:
                mark_review(db,wid,key)
                prior = db.execute('SELECT * FROM problems WHERE work=? AND node=? AND issue=?',
                                   (wid,key,issue)).fetchone()
                if planning:
                    prior_decision = planning_decision(db,wid)
                    old_findings, new_findings = set(prior_decision.get('findings',())), set(evidence['findings'])
                    if (evidence['phase']==prior_decision.get('phase')=='review' and not evidence.get('repeat')
                            and old_findings-new_findings and new_findings-old_findings):
                        message = BOARD_NEW_ISSUES
                    stopped = planning_progress(db,wid,prior,row,evidence)
                else:
                    best = json.loads(prior['best']) if prior else {}
                    improved = bool(best and best.keys()==measurements.keys()
                                    and all(measurements[k]<=best[k] for k in best)
                                    and any(measurements[k]<best[k] for k in best))
                    stalled = (prior['stalled']+1 if prior and not improved else 0)
                    if not best or improved:
                        best = measurements
                    db.execute('INSERT OR REPLACE INTO problems VALUES (?,?,?,?,?,0)',
                               (wid,key,issue,encode(best),stalled))
                    stopped = stalled >= 2 + extras(db,wid,key)
                if stopped:
                    block(db,wid,'stalled',message)
            else:
                db.execute('UPDATE problems SET clear=1 WHERE work=? AND node=? AND issue=?',
                           (wid,key,PLANNING if key=='screenplay' and evidence['issue']=='ok' else issue))
            event(db,wid,'quality',node=key,version=version,passed=passed,issue=issue)
        if stopped:
            raise Problem('stalled',message)

    def step(self,key,inputs,fn,*,resource='local'):
        return self._execute(key,inputs,fn,'local:'+resource)

    def _apimart_config(self):
        def enabled(cfg):
            return (cfg.get('mode')=='live' and cfg.get('video_provider','apimart')=='apimart'
                    and cfg.get('providers',{}).get('apimart',{}).get('temporary_image_upload') is True)
        snapshot, current = self.config, self.studio.config
        signature = self.studio.providers.capability_fingerprint
        require(not self.draft and not self.trial and self.confirmed and
                enabled(snapshot) and enabled(current) and
                signature(snapshot,'apimart')==signature(current,'apimart'),
                '当前设置和作品确认均须允许同一 APIMart 的首帧图片上传。','upload_disabled')
        return signature(snapshot,'apimart')

    def _local_capability(self,route,required):
        if not self.trial and self.config.get('mode')=='live':
            from . import providers
            if self.studio.providers is providers:
                signature = providers.capability_fingerprint(self.config,route)
                with self.tx(False) as db:
                    require(required<=reviewed(db,route,signature),
                            '本机没有与该服务配置匹配的已复核试验，请先核对能力和数据目录。',
                            'trial_required')

    def preflight(self,kind,payload,*,reuse_key=None):
        self.check()
        route,_ = self._route(kind,payload)
        refs = payload.get('refs',[])
        if any(isinstance(x,dict) and x.get('temporary_upload') for x in refs):
            require(kind=='video' and len(refs)==1 and refs[0]==
                    {'path':'provider-results/dry.png','type':'image','role':'first_frame','temporary_upload':True},
                    '首帧上传仅支持一份本作品图像。','upload_refs')
            if reuse_key and re.fullmatch(r'shot:[A-Za-z0-9_-]+',reuse_key):
                with self.tx(False) as db:
                    row = self._head(db,reuse_key)
                    if (row and row['confirmed']==self.confirmed and row['status']=='passed'
                            and not row['review'] and row['kind']=='video' and row['files']
                            and json.loads(row['inputs']).get('temporary_first_frame')):
                        files = json.loads(row['files'])
                        if files and all(fingerprint(private_file(self.root,p))==sha for p,sha in files.items()):
                            return  # This accepted take does not need a new reference transmission.
            self._apimart_config()
            required = self.studio.providers.first_frame_preflight(self.config,dict(payload,refs=[]))
            self._local_capability(route,required)
        else:
            self._preflight_request(route,kind,payload)

    def _image_source(self,db,key,version,visiting=None):
        visiting = visiting or set()
        row = self._head(db,key)
        require(row and row['id']==version and not row['review'] and row['status']=='passed'
                and row['kind']=='image' and version not in visiting and len(visiting)<24
                and re.fullmatch(r'asset:[0-9]+:[0-9]+',key) and db.execute(
                    "SELECT 1 FROM attempts WHERE work=? AND version=? AND kind='image' "
                    "AND route IN ('sunburst','flare') AND state='done'",(self.work_id,version)).fetchone(),
                '首帧图片必须来自本作品中完成核对的图片生成记录。','upload_source')
        result, inputs, files = (json.loads(row[k]) for k in ('result','inputs','files'))
        path,sha = result.get('path'),result.get('sha256')
        require(isinstance(path,str) and re.fullmatch(r'provider-results/[A-Za-z0-9_-]+\.(?:png|jpg|jpeg|webp)',path)
                and isinstance(sha,str) and re.fullmatch(r'[a-f0-9]{64}',sha) and files.get(path)==sha,
                '首帧图片缺少本作品的源文件校验记录。','upload_source')
        parents = json.loads(row['deps'])
        edited = inputs.get('images',[])
        binding = db.execute('SELECT hashes FROM image_bindings WHERE work=? AND version=?',
                             (self.work_id,version)).fetchone()
        require(not edited or binding,'图片编辑没有经过绑定的原始生成图。','upload_source')
        bound = json.loads(binding['hashes']) if binding else {}
        for image in edited:
            matched = False
            for parent,pv in parents.items():
                obj = self._head(db,parent)
                if not obj or obj['id']!=pv or obj['kind']!='image' or not obj['result']:
                    continue
                if json.loads(obj['result']).get('path')!=image:
                    continue
                original, original_sha = self._image_source(db,parent,pv,visiting | {version})
                matched = bound.get(original)==original_sha
                break
            require(matched,'首帧图片中的编辑素材不是本作品经核对的生成图。','upload_source')
        require(fingerprint(private_file(self.root,path))==sha,
                '首帧图片与已核对版本不同。','upload_source')
        return path,sha

    def _frame_proof(self,db,asset,version,review,rv):
        self._check(db)
        path,sha = self._image_source(db,asset,version)
        row = self._head(db,review)
        require(row and row['id']==rv and row['kind']=='vision' and row['status']=='passed' and
                not row['review'] and re.fullmatch(r'mapping:[A-Za-z0-9_-]+:review',review) and
                json.loads(row['current_deps']).get(asset)==version and db.execute(
                   "SELECT 1 FROM attempts WHERE work=? AND version=? AND kind='vision' "
                   "AND route IN ('sol','astra') AND state='done'",(self.work_id,rv)).fetchone(),
                '首帧构图和虚构来源需要通过本次镜头的实际图片审核。','upload_review')
        inputs, result = map(json.loads,(row['inputs'],row['result']))
        binding = db.execute('SELECT hashes FROM image_bindings WHERE work=? AND version=?',
                             (self.work_id,rv)).fetchone()
        require(binding and json.loads(binding['hashes'])=={path:sha},
                '首帧质检回执没有绑定这张图片的确切内容。','upload_review')
        checks = inputs['input']
        if isinstance(checks,str):
            try:
                checks=json.loads(checks)
            except ValueError:
                checks={}
        findings = result.get('findings',[])
        require(inputs.get('images')==[path] and isinstance(checks,dict) and
                UPLOAD_CHECKS<=set(checks.get('checks',[])) and
                UPLOAD_CHECKS<={x.get('check') for x in findings if isinstance(x,dict)} and
                all(isinstance(x,dict) and x.get('verdict')=='supported' and x.get('answer') and x.get('observation')
                    for x in findings),
                '首帧的虚构来源或起始画面未通过核对。','upload_review')
        return dict(node=asset,version=version,path=path,sha256=sha,review=review,review_version=rv)

    def authorize_apimart_first_frame(self,asset_key,asset_version,review_key,review_version):
        self._apimart_config()
        with self.tx(False) as db:
            return self._frame_proof(db,asset_key,asset_version,review_key,review_version)

    def call(self,key,kind,payload):
        require(not self.draft or (kind=='text' and not payload.get('images')),
                '预估阶段只能分析文字。','not_confirmed')
        require(self.scoped_trial or (kind!=UPLOAD and 'images_sha256' not in payload and
                not any(isinstance(x,dict) and ('upload_receipt' in x or 'temporary_upload' in x)
                        for x in payload.get('refs',[]))),
                '不能直接提交内部首帧图片或外部链接。','upload_source')
        return self._execute(key,payload,None,kind)

    def _verified_image_inputs(self,db,key,kind,payload,deps):
        # Bind the exact bytes the vision provider observes (or the image provider edits)
        # to the approved generated inputs. Unrelated image/vision tasks are unchanged.
        images = payload.get('images',[])
        if not images or not (kind=='image' and re.fullmatch(r'asset:[0-9]+:[0-9]+',key)
                or kind=='vision' and re.fullmatch(r'mapping:[A-Za-z0-9_-]+:review',key)):
            return {}
        configured = self.config.get('mode')=='live' and self.config.get('video_provider','apimart')=='apimart' and \
                self.config.get('providers',{}).get('apimart',{}).get('temporary_image_upload') is True
        if not configured:
            return {}
        if kind=='vision':
            checks = payload.get('input')
            if isinstance(checks,str):
                try:
                    checks = json.loads(checks)
                except ValueError:
                    return {}
            if not isinstance(checks,dict) or not UPLOAD_CHECKS<=set(checks.get('checks',[])):
                return {}
        hashes = {}
        for img in images:
            for parent,version in deps.items():
                row = self._head(db,parent)
                if row and row['kind']=='image' and row['result'] and json.loads(row['result']).get('path')==img:
                    path,sha = self._image_source(db,parent,version)
                    hashes[path] = sha
                    break
            require(img in hashes,'关联的图片没有同一作品内经核对的生成来源。','upload_source')
        return hashes

    def _prepare_frame(self,payload,frame):
        signature = self._apimart_config()
        require(isinstance(frame,dict) and set(frame)==
                {'node','version','path','sha256','review','review_version'} and
                all(isinstance(v,str) for v in frame.values()) and payload.get('refs',[])==[],
                '首帧只允许使用本镜头已核验的一张图片。','upload_refs')
        with self.tx(False) as db:
            proof = self._frame_proof(db,frame['node'],frame['version'],frame['review'],frame['review_version'])
            require(frame==proof,'首帧的素材版本或校验值已改变。','upload_source')
        required = self.studio.providers.first_frame_preflight(self.config,dict(payload,refs=[]))
        self._local_capability('apimart',required)
        key = 'apimart-upload:'+digest([signature,frame['sha256']])
        upload = dict(path=frame['path'],source_sha256=frame['sha256'],source_version=frame['version'])
        with self.studio.upload_keys[hash((self.work_id,key))%len(self.studio.upload_keys)]:
            with self.tx(False) as db:
                rec = db.execute("""SELECT i.* FROM image_uploads i JOIN attempts a ON i.attempt=a.id
                                    WHERE i.work=? AND i.node=? ORDER BY a.stamp DESC LIMIT 1""",
                                 (self.work_id,key)).fetchone()
                renewal = rec and (rec['removed'] or rec['expires_at']<=int(time.time())+300)
                if renewal:
                    require(spent(db,self.work_id,key)<1+extras(db,self.work_id,key),
                            UPLOAD_EXPIRED,'upload_expired')
                    upload['after_receipt'] = rec['attempt']  # Separate immutable version, same budget/node.
            if rec and not renewal:
                upload_record = json.loads(rec['result'])
            else:
                upload_record = self._execute(key,upload,None,UPLOAD,frame=frame)
            with self.tx(False) as db:
                receipt = self._receipt_guard(db,frame,key,upload_record)
        ref = dict(path=frame['path'],type='image',role='first_frame',upload_receipt=upload_record)
        if upload_record['charged'] and not receipt['pending']:
            ref['charge_verified'] = True
        return dict(payload,refs=[ref]),key

    def _receipt_guard(self,db,frame,key,result):
        row = db.execute("""SELECT i.*,a.pending,a.state FROM image_uploads i JOIN attempts a ON a.id=i.attempt
                          WHERE i.work=? AND i.node=? AND i.path=?""",
                         (self.work_id,key,result.get('path'))).fetchone()
        require(row and row['state']=='done' and json.loads(row['result'])==result and
                row['signature']==self._apimart_config() and
                result.get('source_sha256')==frame['sha256'],
                '查不到同一作品和账号的合格首帧上传回执。','upload_receipt')
        require(not row['removed'] and row['expires_at']>int(time.time())+300,
                UPLOAD_EXPIRED,'upload_expired')
        require(not result['charged'] or not row['pending'],UPLOAD_REVIEW,'upload_billing')
        require(fingerprint(private_file(self.root,row['path']))==result['sha256'],
                '首帧回执内容已变化，不能提交视频。','upload_receipt')
        return row

    def _identity(self,kind,payload,deps):
        files = media_files(self.root,payload)
        if not kind.startswith('local:'):
            for name in payload.get('images',[]):
                files[name] = fingerprint(private_file(self.root,name))
        return digest([kind,self.scope,self._snapshot,payload,deps,files])

    def _confirmed_intake(self,db):
        """The confirmed, non-simulated estimate proves only strict text on its Sol route."""
        from . import providers
        if providers.capability_fingerprint(self.config,'sol') != providers.capability_fingerprint(
                self.studio.config,'sol'):
            return False
        # A time-only proposal carries its parent's story/plan, not a new intake.
        eid,seen,original = self.confirmed,set(),None
        while eid and eid not in seen:
            seen.add(eid)
            item = db.execute("""SELECT e.*, d.parent FROM estimates e JOIN drafts d
                ON d.work=e.work AND d.draft=e.draft AND d.latest=e.id AND d.revision=e.revision
                WHERE e.id=? AND e.work=? AND e.confirmed IS NOT NULL""",(eid,self.work_id)).fetchone()
            if not item:
                return False
            data = json.loads(item['data'])
            content = [data.get(k) for k in ('form','plan','style','title')]
            if original is not None and content!=original:
                return False
            if item['parent'] and item['revision']==0:
                eid,original = item['parent'],content
                continue
            break
        else:
            return False
        scope = encode([item['draft'],item['revision']])
        intake,plan = self._head(db,'intake'),self._head(db,'estimate')
        if (not intake or not plan or intake['review'] or plan['review'] or
                intake['work']!=self.work_id or plan['work']!=self.work_id or
                intake['scope']!=scope or plan['scope']!=scope or
                intake['kind']!='text' or intake['status']!='passed' or not intake['result'] or
                plan['kind']!='local:local' or plan['status']!='done' or not plan['result'] or
                json.loads(plan['deps'])!={'intake':intake['id']} or
                json.loads(plan['result']).get('plan')!=data.get('plan') or
                data.get('plan',{}).get('simulation') is not False):
            return False
        payload = json.loads(intake['inputs'])
        payload.pop('deps',None)
        if (not providers.is_strict_sol(self.config,'text',payload) or
                intake['identity']!=digest(['text',scope,self._snapshot,payload,{},{}])):
            return False
        row = db.execute("""SELECT i.evidence FROM attempts a JOIN inspections i
            ON i.work=a.work AND i.node=a.node AND i.version=a.version
            WHERE a.work=? AND a.version=? AND a.node='intake' AND a.kind='text'
            AND a.route='sol' AND a.state='done' AND a.counted=1 AND i.passed=1""",
            (self.work_id,intake['id'])).fetchone()
        return bool(row and json.loads(row['evidence']).get('simulation') is False)

    def _use_estimate(self,key,kind,payload):
        from . import providers
        if (self.trial or kind!='text' or self.config.get('mode')!='live'
                or self.studio.providers is not providers):
            return False
        if self.draft:
            return key=='intake'
        if not providers.is_strict_sol(self.config,kind,payload):
            return False
        with self.tx(False) as db:
            self._check(db)
            return self._confirmed_intake(db)

    def _preflight_request(self,route,kind,payload,*,key=None):
        if self._use_estimate(key,kind,payload):
            self.studio.providers.preflight_estimate(self.config,kind,payload)
            return True
        required = self.studio.providers.preflight(self.config,kind,payload)
        self._local_capability(route,required)
        return False

    def _can_supplement(self,db,row):
        """One ambiguous, counted, plain Sol production request; never a trial or media."""
        from . import providers
        manual = row['state']=='text_authorized'
        if (self.studio.providers is not providers or self.draft or self.trial or
                not self.confirmed or self.config.get('mode')!='live' or
                self.studio.config.get('mode')!='live' or row['kind']!='text' or
                row['work']!=self.work_id or row['route']!='sol' or row['counted']!=1 or
                (not manual and (row['task'] is not None or row['request'] is not None)) or
                row['cancel_state'] or row['state'] not in ('unknown','text_retry','text_authorized')):
            return False
        wid,key = self.work_id,row['node']
        v = self._head(db,key)
        if key=='board:review':
            board = self._head(db,'screenplay')
            if board and board['kind']=='local:screenplay' and json.loads(board['inputs']).get('review_upgrade'):
                return False
        if (not v or v['id']!=row['version'] or v['review'] or v['scope']!='production'
                or v['work']!=wid or v['node']!=key or v['kind']!='text'
                or v['confirmed']!=self.confirmed or v['status']!='running' or v['result']
                or spent(db,wid,key)>=limit(db,wid,key)
                or db.execute("""SELECT 1 FROM attempts WHERE work=? AND node=? AND id!=?
                    AND (state IN ('unknown','text_retry','text_authorized','pending')
                      OR (state='unconfirmed' AND ?=0))""",
                    (wid,key,row['id'],manual)).fetchone()):
            return False
        payload = json.loads(v['inputs'])
        payload.pop('deps',None)
        return (providers.is_strict_sol(self.config,'text',payload)
                and v['identity']==digest(['text',self.scope,self._snapshot,payload,json.loads(v['deps']),{}])
                and self._confirmed_intake(db))

    def _execute(self,key,inputs,fn,kind,*,frame=None):
        wid = self.work_id
        studio = self.studio
        # Serialize a logical node; never wait for remote I/O in a DB transaction.
        locks = studio.upload_keys if kind==UPLOAD else studio.keys
        lock = locks[hash((wid,key))%len(locks)] if kind==UPLOAD else locks[hash((wid,key,self.scope))%len(locks)]
        with lock:
            with self.tx(False) as db:
                self._check(db)
                deps = self._deps(db,inputs.get('deps',[]))
            payload = {k:v for k,v in inputs.items() if k!='deps'}
            identity = self._identity(kind,payload,deps)
            with self.tx() as db:
                self._check(db)
                require(deps==self._deps(db,deps),'依赖的素材已变更。','dependency')
                head = self._head(db,key)
                # Never displace the version (and its exact schema) of an accepted
                # request or of a single authorized replacement still to be sent.
                previous = db.execute("""SELECT * FROM attempts WHERE work=? AND node=?
                         AND state IN ('pending','text_retry','text_authorized')""",(wid,key)).fetchone() if not fn else None
                if previous:
                    require(head and head['id']==previous['version'] and not head['review']
                            and head['identity']==identity and head['scope']==self.scope,
                            '原请求与当前输入不同，已保留原记录，不会重新提交。','unresolved')
                cache = db.execute("""SELECT * FROM versions WHERE work=? AND node=? AND identity=?
                   AND result IS NOT NULL ORDER BY created DESC LIMIT 1""",(wid,key,identity)).fetchone()
                if not cache:
                    cache = db.execute("""SELECT v.* FROM reuse r JOIN versions v ON v.id=r.origin
                                WHERE r.work=? AND r.node=? AND r.identity=? AND v.status='passed'""",
                                (wid,key,identity)).fetchone()
                if cache and not previous:
                    require(not head or not head['review'] or head['id']!=cache['id'],
                            '素材需要复核或按新方案重新处理。','review_required')
                    put_head(db,wid,key,cache['id'],deps)
            if previous and previous['state']=='pending':
                result = self._poll(previous['id'])
                self.check()
                return result
            if cache and not previous:
                for path,sha in json.loads(cache['files']).items():
                    require(fingerprint(private_file(self.root,path))==sha,'素材文件已改变，请检查。','changed_file')
                self.check()
                return json.loads(cache['result'])
            temporary = payload.get('temporary_first_frame')
            runtime = {k:v for k,v in payload.items() if k!='after_receipt'} if kind==UPLOAD else payload
            if kind in {'vision','image'}:
                with self.tx(False) as db:
                    hashes = self._verified_image_inputs(db,key,kind,payload,deps)
                if hashes:
                    runtime = dict(payload,images_sha256=hashes)
            upload_key = None
            if temporary is not None:
                require(kind=='video' and key.startswith('shot:') and isinstance(temporary,dict) and
                        temporary.get('review')=='mapping:'+key[5:]+':review',
                        '首帧的构图核对不属于该镜头。','upload_refs')
                with self.tx(False) as db:
                    still = db.execute("""SELECT a.id,v.identity FROM attempts a JOIN versions v ON a.version=v.id
                        WHERE a.work=? AND a.node=? AND a.state='pending'""",(wid,key)).fetchone()
                    require(not still or still['identity']==identity,
                            '请先核对该镜头已经受理的原视频请求。','unresolved')
                    require(not db.execute("""SELECT 1 FROM attempts WHERE work=? AND node=?
                              AND state IN ('sending','unknown')""",(wid,key)).fetchone(),
                            '该镜头仍有未核对的原请求。','unresolved')
                    require(still or spent(db,wid,key)<3+extras(db,wid,key),LIMIT,'budget')
                if still:
                    return self._poll(still['id'])
                runtime,upload_key = self._prepare_frame(
                    {k:v for k,v in payload.items() if k!='temporary_first_frame'},temporary)
                frame = temporary
            route,bucket = ('local','local') if fn else self._route(kind,runtime)
            if not fn:
                use_estimate = self._preflight_request(route,kind,runtime,key=key)
            with studio.governor.slot(bucket,self.check,remote=not fn) as stats:
                ver = previous['version'] if previous else uid()
                with self.tx() as db:
                    self._check(db)
                    require(deps==self._deps(db,deps),'上游素材已变更，请重试。','dependency')
                    if not previous:
                        db.execute("""INSERT INTO versions(id,work,node,kind,identity,inputs,created,
                            status,confirmed,deps,scope) VALUES(?,?,?,?,?,?,?,'running',?,?,?)""",
                            (ver,wid,key,kind,identity,encode(inputs),time.time_ns(),self.confirmed,encode(deps),self.scope))
                        put_head(db,wid,key,ver,deps)
                    event(db,wid,'admit',node=key,version=ver,resource=kind,stats=stats)
                if fn:
                    self.check()
                    result = fn()
                    hashes = media_files(self.root,result)
                    with self.tx() as db:
                        self._record(db,ver,result,hashes)
                else:
                    result = self._submit(key,ver,kind,runtime,route,bucket,frame=frame,
                                          upload_key=upload_key,use_estimate=use_estimate)
            if not fn and isinstance(result,Pending):
                if self.scoped_trial:
                    return result  # Drop the private staged link before waiting for remote output.
                result = self._poll(result.attempt,inline=result.inline)
            self.check()
            return result

    def _record(self,db,version,result,hashes):
        require(isinstance(result,dict),'本步骤未返回可用结果。','bad_result')
        require(db.execute("""UPDATE versions SET result=?,files=?,status='done'
                              WHERE work=? AND id=? AND status='running'""",
                           (encode(result),encode(hashes),self.work_id,version)).rowcount,
                '当前结果已过期。','interrupted')

    def _route(self,kind,payload):
        routes = self.config.get('providers',{})
        route = getattr(self.studio.providers,'profile',lambda cfg,k,p:k)(self.config,kind,payload)
        settings = routes.get(route,{})
        account = settings.get('account_label') or settings.get('key_env','default')
        service = {'sol':'openai','astra':'openai','sunburst':'openai','flare':'openai',
                   'tts':'doubao','asr':'doubao'}.get(route,route)
        group = 'text' if kind=='vision' else kind
        return route, digest([service,account,group])[:32]

    def _submit(self,key,ver,kind,payload,route,bucket,**options):
        from . import providers
        live = (self.config.get('mode')=='live' and self.studio.providers is providers and not self.trial)
        background = (live and not self.draft and kind=='text' and not payload.get('images')
                      and route in ('sol','astra'))
        delays = iter(BACKOFF)
        while True:
            try:
                return self._submit_once(key,ver,kind,payload,route,bucket,
                                         background=background,**options)
            except Problem as exc:
                if not live or not getattr(exc,'safe_retry',False):
                    raise
                if exc.code=='text_retry':
                    # A replacement has its own bounded connection attempts.
                    delay = BACKOFF[0]
                    delays = iter(BACKOFF)
                else:
                    delay = next(delays,None)
                    if delay is None:
                        raise
                if self.studio.stop.wait(delay):
                    raise Problem('interrupted','服务正在停止。')
                self.check()

    def _submit_once(self,key,ver,kind,payload,route,bucket,*,frame=None,upload_key=None,
                     use_estimate=False,background=False):
        wid,studio = self.work_id,self.studio
        attempt = uid()
        # Only guarded background text distinguishes connecting from sending
        # durably. For other paths a crash right here remains ambiguous.
        with self.tx() as db:
            self._check(db)
            hold = db.execute('SELECT not_before FROM image_upload_holds WHERE work=? AND node=?',
                              (wid,key)).fetchone() if kind==UPLOAD else None
            require(not hold or int(time.time())>=hold[0],
                    '供应商要求等待一段时间再检查首帧上传，未重新发送。','upload_wait')
            if db.execute("""SELECT 1 FROM attempts WHERE work=? AND node=?
                           AND state IN ('unknown','pending','sending')""",(wid,key)).fetchone():
                raise Problem('unresolved','此步骤仍有未核对的请求，请先核对。')
            prior = db.execute("SELECT * FROM attempts WHERE work=? AND node=? AND state IN ('text_retry','text_authorized')",
                               (wid,key)).fetchone()
            if prior:
                require(background and prior['version']==ver and self._can_supplement(db,prior),
                        '不能确认这是同一份文字任务，已停止补发。','unresolved')
            maximum = (1 if self.trial else 1+extras(db,wid,key) if kind==UPLOAD
                       else limit(db,wid,key))
            upgrade = self._timing_review_slot(db,key,ver)
            if upgrade:
                maximum = min(BOARD_FUSE,upgrade)
            elif key in BOARD_TEXT and planning_decision(db,wid).get(key,0)>3:
                self._targeted_revision(db,key,ver)
            message = BOARD_LIMIT if key in BOARD_TEXT and maximum>=BOARD_FUSE else LIMIT
            exhausted = spent(db,wid,key) >= maximum
            if exhausted:
                block(db,wid,'upload_recheck' if kind==UPLOAD else 'budget',message)
            else:
                db.execute("""INSERT INTO attempts(id,work,node,version,kind,route,bucket,stamp,state,code)
                   VALUES(?,?,?,?,?,?,?,?,'sending',?)""",
                   (attempt,wid,key,ver,kind,route,bucket,time.time_ns(),'connecting' if background else None))
        if exhausted:
            raise Problem('upload_recheck' if kind==UPLOAD else 'budget',message)
        started = False
        @contextmanager
        def before_send(*, handshake=False):
            nonlocal started
            with studio.sends[hash(wid)%len(studio.sends)]:
                with self.tx(background) as db:
                    self._check(db)
                    v = self._head(db,key)
                    require(not started and v and v['id']==ver and not v['review'],
                            '当前请求已经停止。','interrupted')
                    if use_estimate and not self.draft:
                        require(self._confirmed_intake(db),'预估记录已变化，未发送。','provider_capability')
                    if background and not handshake:
                        # Claim in the same durable transaction that marks the
                        # HTTP boundary, not on TCP/TLS setup. Keep both charges.
                        if prior:
                            manual = prior['state']=='text_authorized'
                            old = 'failed' if manual and prior['code']!='text_exhausted' else 'unconfirmed'
                            require(db.execute("""UPDATE attempts SET state=?
                                    WHERE id=? AND state=? AND version=?""",
                                    (old,prior['id'],prior['state'],ver)).rowcount,UNKNOWN,'interrupted')
                            event(db,wid,'text_supplement',original=prior['id'],replacement=attempt,
                                  node=key,manual=manual,possible_duplicate_charge=True)
                        require(db.execute("""UPDATE attempts SET code='text_sent' WHERE id=?
                                AND state='sending' AND code='connecting'""",(attempt,)).rowcount,
                                UNKNOWN,'interrupted')
                    if frame:
                        self._apimart_config()
                        require(frame==self._frame_proof(db,frame['node'],frame['version'],
                                frame['review'],frame['review_version']),
                                '首帧核对记录已改变，未发送。','upload_source')
                        if upload_key:
                            self._receipt_guard(db,frame,upload_key,payload['refs'][0]['upload_receipt'])
                if upload_key:
                    studio.providers.validate_upload_receipt(self.config,self.root,payload['refs'][0])
                started = not handshake
                yield  # Outbound bytes only. Neither the DB nor pause waits for a response.
        try:
            send = (studio.providers.submit_estimate if use_estimate
                    else studio.providers.submit)
            if 'before_send' in inspect.signature(send).parameters:
                kwargs = {'background_id':attempt} if background else {}
                response = send(self.config,kind,payload,self.root,before_send=before_send,**kwargs)
            else:
                with before_send():
                    pass  # For injected synchronous test providers only
                response = send(self.config,kind,payload,self.root)
            if response.get('status')=='pending':
                require(kind!=UPLOAD,UNKNOWN,'unknown')
                task = response.get('task_id')
                require(isinstance(task,str) and task.strip(),UNKNOWN,'unknown')
                with studio.cv:
                    with self.tx() as db:
                        require(db.execute("""UPDATE attempts SET task=?,request=?,state='pending',code=NULL
                              WHERE id=? AND state='sending'""",(task,response.get('request_id'),attempt)).rowcount,
                              '作品已清理。','interrupted')
                    studio.governor.reserve(attempt,bucket)
                return Pending(attempt,response.get('inline') if background else None)
            result = self._complete(attempt,response,bucket,kind,bindings=payload.get('images_sha256'))
            if kind==UPLOAD and result['charged']:
                raise Problem('upload_billing',UPLOAD_REVIEW)
            return result
        except Exception as exc:
            error = exc if isinstance(exc,Problem) else Problem('unknown',UNKNOWN)
            code = error.code
            if not started and isinstance(exc,Problem) and code not in {'unknown'}:
                state = 'unsent'
            elif code=='unknown' or not isinstance(exc,Problem):
                state = 'unknown'
            else:
                state = 'failed'
            with self.tx() as db:
                if db.execute("""UPDATE attempts SET state=?,code=?,counted=?,pending=?
                               WHERE id=? AND state='sending'""",
                              (state,code,int(state!='unsent'),int(state!='unsent'),attempt)).rowcount:
                    if started and route=='ark' and kind=='video' and state in ('failed','unknown'):
                        from .providers import safe_ark_submit_diagnostic
                        diagnostic = safe_ark_submit_diagnostic(getattr(error,'diagnostic',None))
                        if diagnostic:
                            event(db,wid,'ark_submit_diagnostic',attempt=attempt,diagnostic=diagnostic)
                    if state=='unknown':
                        row = db.execute("SELECT * FROM attempts WHERE id=?",(attempt,)).fetchone()
                        if (started and background and getattr(error,'transient',False)
                                and self._can_supplement(db,row)):
                            db.execute("UPDATE attempts SET state='text_retry' WHERE id=?",(attempt,))
                            error = Problem('text_retry',TEXT_RESUME)
                            error.safe_retry = True
                        else:
                            if background:
                                db.execute("UPDATE attempts SET code=? WHERE id=?",
                                           ('text_exhausted' if prior else 'text_hold',attempt))
                            error = Problem('unknown',TEXT_STOP if prior else UNKNOWN,error.status)
                            block(db,wid,'unknown',error.message)
                    elif state=='unsent' and code=='provider_connection' and getattr(error,'transient',False):
                        error.safe_retry = True
                    elif state=='failed' and kind==UPLOAD:
                        if error.status==429:
                            delay = getattr(error,'retry_after_seconds',60)
                            db.execute('INSERT OR REPLACE INTO image_upload_holds VALUES (?,?,?)',
                                       (wid,key,int(time.time())+max(60,int(delay))))
                        block(db,wid,'upload_recheck',error.message)
                    elif state=='failed' and not text_limit(db,wid,attempt) and spent(db,wid,key)>=limit(db,wid,key):
                        block(db,wid,'budget',message)
            studio.governor.feedback(bucket,'429' if error.status==429 else code)
            raise error from None

    def _complete(self,attempt,response,bucket,kind,*,bindings=None):
        result = response.get('result')
        require(response.get('status')=='done' and isinstance(result,dict),UNKNOWN,'unknown')
        if kind==UPLOAD:
            require(set(result)=={'path','sha256','source_sha256','source_version','expires_at','charged'}
                    and isinstance(result['path'],str) and
                    re.fullmatch(r'provider-results/[A-Za-z0-9_-]+\.upload\.json',result['path']) and
                    all(isinstance(result[k],str) and re.fullmatch(r'[a-f0-9]{64}',result[k])
                        for k in ('sha256','source_sha256')) and type(result['charged']) is bool and
                    type(result['expires_at']) is int and
                    int(time.time())+300<result['expires_at']<=int(time.time())+3*86400,
                    UNKNOWN,'unknown')
        try:
            hashes = {} if kind in ('text','vision','asr','alignment',UPLOAD) else media_files(self.root,result)
            if kind==UPLOAD:
                require(fingerprint(private_file(self.root,result['path']))==result['sha256'],UNKNOWN,'unknown')
        except (Problem,OSError):
            if kind==UPLOAD:
                raise Problem('unknown',UNKNOWN) from None
            raise
        with self.tx() as db:
            row = db.execute('SELECT * FROM attempts WHERE work=? AND id=?',
                             (self.work_id,attempt)).fetchone()
            require(row and row['state'] in ('sending','pending'),'这份结果已经处理或被清理。','interrupted')
            db.execute("""UPDATE attempts SET state='done',code=NULL,usage=?,request=coalesce(request,?) WHERE id=?""",
                       (encode(response.get('usage',{})),response.get('request_id'),attempt))
            if kind==UPLOAD:
                v = db.execute('SELECT inputs FROM versions WHERE id=? AND work=?',(row['version'],self.work_id)).fetchone()
                values = json.loads(v['inputs'])
                require(all(result[k]==values[k] for k in ('source_sha256','source_version')),UNKNOWN,'unknown')
                from .providers import capability_fingerprint
                signature = (capability_fingerprint(self.config,'apimart') if self.scoped_trial else
                             self.studio.providers.capability_fingerprint(self.config,'apimart'))
                db.execute('INSERT INTO image_uploads VALUES (?,?,?,?,?,?,?,0)',
                           (self.work_id,row['node'],attempt,signature,result['path'],
                            result['expires_at'],encode(result)))
                if result['charged']:
                    block(db,self.work_id,'upload_billing',UPLOAD_REVIEW)
            if bindings:
                db.execute('INSERT INTO image_bindings VALUES (?,?,?)',
                           (self.work_id,row['version'],encode(bindings)))
            self._record(db,row['version'],result,hashes)
            event(db,self.work_id,'received',attempt=attempt,request=response.get('request_id'))
        self.studio.governor.feedback(bucket)
        self.studio.governor.release(attempt)
        return result

    def _poll_text(self,row,inline):
        from . import providers
        route = row['route']
        with self.tx(False) as db:
            v = db.execute("""SELECT * FROM versions WHERE work=? AND node=? AND id=?
                      AND kind='text' AND status='running' AND scope='production'""",
                      (self.work_id,row['node'],row['version'])).fetchone()
        require(v,'未找到原文字请求，已保留任务编号。','query_unavailable')
        payload = json.loads(v['inputs'])
        payload.pop('deps',None)
        require(v['identity']==digest(['text','production',self._snapshot,payload,json.loads(v['deps']),{}])
                and providers.capability_fingerprint(self.config,route)==
                    providers.capability_fingerprint(self.studio.config,route),
                '请恢复原文字服务配置后继续，已保留任务编号。','query_unavailable')
        return providers.poll_text(self.config,route,row['task'],payload,inline=inline)

    def _poll(self,attempt,*,inline=None):
        from . import providers
        studio = self.studio
        delays = iter(BACKOFF)
        while not studio.stop.is_set():
            with self.tx(False) as db:
                row = db.execute("SELECT * FROM attempts WHERE id=? AND work=? AND state='pending'",
                                 (attempt,self.work_id)).fetchone()
                require(row,'当前请求已结束。','interrupted')
            kind,task,bucket = row['kind'],row['task'],row['bucket']
            if row['cancel_state']=='requested':
                try:
                    canceled = bool(studio.providers.cancel(self.config,kind,task))
                except Exception:
                    canceled = False
                with self.tx() as db:
                    db.execute("""UPDATE attempts SET cancel_state=?,state=? WHERE id=? AND state='pending'""",
                               ('confirmed' if canceled else 'unsupported',
                                'canceled' if canceled else 'pending',attempt))
                if canceled:
                    studio.governor.release(attempt)
                    raise Problem('interrupted','已取消本次生成。')
            try:
                if kind=='text' and studio.providers is providers:
                    result = self._poll_text(row,inline)
                    inline = None
                else:
                    result = studio.providers.poll(self.config,kind,task,self.root)
                if result.get('status')=='done':
                    return self._complete(attempt,result,bucket,kind)
                require(result.get('status')=='pending' and result.get('task_id',task)==task,
                        '暂时无法核实原任务，请稍后继续。','query_unavailable')
                delays = iter(BACKOFF)
            except Exception as exc:
                error = exc if isinstance(exc,Problem) else Problem('query_unavailable','查询暂时不可用，已保留原任务编号。')
                if error.code=='interrupted':
                    raise
                if (not self.trial and getattr(error,'transient',False)
                        and error.code in ('query_unavailable','response_lost')):
                    delay = next(delays,None)
                    if delay is not None:
                        studio.stop.wait(delay)
                        continue
                lost = error.code=='response_lost' and kind=='text'
                terminal = lost or error.code in ('provider_failed','provider_refused','provider_output')
                with self.tx() as db:
                    db.execute("UPDATE attempts SET state=?,code=? WHERE id=? AND state='pending'",
                               ('accepted_lost' if lost else 'failed' if terminal else 'pending',error.code,attempt))
                    if lost:
                        block(db,self.work_id,'lost',error.message)
                    elif (terminal and not text_limit(db,self.work_id,attempt)
                            and spent(db,self.work_id,row['node'])>=limit(db,self.work_id,row['node'])):
                        block(db,self.work_id,'budget',LIMIT)
                if terminal:
                    studio.governor.release(attempt)
                studio.governor.feedback(bucket,'429' if error.status==429 else error.code)
                raise error from None
            studio.stop.wait(2 if self.config.get('mode')=='live' else .05)
        raise Problem('interrupted','服务正在停止。')


class Pending:
    def __init__(self,attempt,inline=None):
        self.attempt = attempt
        self.inline = inline
