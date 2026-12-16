"""Offline ledger tools and explicitly authorized single-request provider trials."""
import argparse
from contextlib import ExitStack
from decimal import Decimal, InvalidOperation
from pathlib import Path
import hashlib
import os
import json
import re
import sqlite3
import sys
import shutil
import time

from .errors import Problem
from .storage import Store, event, find, uid, encode, fingerprint, private_file, digest, reviewed
from .studio import (BOARD_LIMIT, BOARD_TEXT, Context, Pending, Studio, HARD, LIMIT, STALLED,
                     TEXT_LIMIT, UNKNOWN, UPLOAD, UPLOAD_REVIEW, block, extras, limit, require, spent, stalled)


def _reevaluate(db, w):
    wid = w['id']
    if w['block'] not in HARD:
        return
    code, message = None, None
    for row in db.execute("SELECT DISTINCT node FROM problems WHERE work=? AND clear=0",(wid,)):
        if stalled(db,wid,row['node']):
            code, message = 'stalled', STALLED
    for row in db.execute("""SELECT node FROM attempts WHERE work=? GROUP BY node
                            HAVING max(state='unknown')=0 AND max(state='pending')=0""",(wid,)):
        key = row[0]
        last = db.execute("""SELECT state FROM attempts WHERE work=? AND node=? AND counted=1
                           ORDER BY stamp DESC LIMIT 1""",(wid,key)).fetchone()
        if not last or spent(db,wid,key)<limit(db,wid,key):
            continue
        if last[0]!='done':
            code, message = ('upload_recheck' if key.startswith('apimart-upload:') else 'budget'), LIMIT
        elif key in BOARD_TEXT and db.execute("""SELECT 1 FROM heads h JOIN versions v ON h.version=v.id
                WHERE h.work=? AND h.node=? AND v.status='running' AND v.result IS NULL
                  AND NOT EXISTS (SELECT 1 FROM attempts WHERE work=h.work AND version=v.id)""",
                (wid,key)).fetchone():
            # Last revision returned; the next one hit its cost guard *before* a send.
            code, message = 'budget', BOARD_LIMIT
    if db.execute("""SELECT 1 FROM attempts a JOIN image_uploads i ON i.attempt=a.id
                    WHERE a.work=? AND a.state='done' AND a.pending=1
                    AND json_extract(i.result,'$.charged')=1""",(wid,)).fetchone():
        code,message = 'upload_billing',UPLOAD_REVIEW
    if db.execute("SELECT 1 FROM attempts WHERE work=? AND state='text_failed'",(wid,)).fetchone():
        code, message = 'text_limit', TEXT_LIMIT
    if db.execute("SELECT 1 FROM attempts WHERE work=? AND state='accepted_lost'",(wid,)).fetchone():
        code, message = 'lost', '原请求已受理但结果无法取回。如需重新制作，请核对费用并为该步骤明确追加次数。'
    if db.execute("SELECT 1 FROM attempts WHERE work=? AND state='unknown'",(wid,)).fetchone():
        code, message = 'unknown', UNKNOWN
    elif not code and w['proposal']:
        code, message = 'reconfirm','方案有变，请重新确认。'
    db.execute('UPDATE works SET block=?,message=? WHERE id=?',(code,message,wid))


def _report(db,wid):
    find(db,wid)
    costs, nodes, records, usage = {}, {}, [], {}
    diagnostics = {}
    duplicate_risk = set()
    for entry in db.execute("SELECT data FROM events WHERE work=? AND kind='text_supplement'",(wid,)):
        pair = json.loads(entry[0])
        duplicate_risk.update((pair['original'],pair['replacement']))
    for item in db.execute("SELECT data FROM events WHERE work=? AND kind='ark_submit_diagnostic' ORDER BY seq",(wid,)):
        from .providers import safe_ark_submit_diagnostic
        record = json.loads(item[0])
        if isinstance(record,dict) and isinstance(record.get('attempt'),str):
            diagnostic = safe_ark_submit_diagnostic(record.get('diagnostic'))
            if diagnostic:
                diagnostics[record['attempt']] = diagnostic
    for r in db.execute("""SELECT id,node,version,kind,route,stamp,state,code,counted,task,request,
                   usage,estimated,currency,pending,verified,verify_currency,cancel_state
                   FROM attempts WHERE work=? ORDER BY stamp""",(wid,)):
        record = dict(r)
        if r['id'] in duplicate_risk:
            record['possible_duplicate_charge'] = True
        record['usage'] = json.loads(r['usage']) if r['usage'] else None
        if r['kind']=='video' and r['route']=='ark' and r['id'] in diagnostics:
            record['diagnostic'] = diagnostics[r['id']]
        records.append(record)
        row = nodes.setdefault(r['node'],dict(attempts=0,extra=extras(db,wid,r['node']),
                                                 pending=0,verified={},usage={}))
        row['attempts'] += r['counted']
        row['pending'] += r['pending']
        for key,value in (record['usage'] or {}).items():
            if type(value) not in (int,float):
                continue
            # Never combine tokens, seconds, credits, or usage from different vendors.
            for totals in (row['usage'],usage):
                units = totals.setdefault(r['route'],{})
                units[key] = units.get(key,0)+value
        if r['verified'] is not None:
            currency = r['verify_currency']
            for totals in [costs,row['verified']]:
                totals[currency] = str(Decimal(totals.get(currency,'0')) + Decimal(r['verified']))
    grants = [dict(r) for r in db.execute('SELECT node,extra,reason,stamp FROM grants WHERE work=?',(wid,))]
    decisions = [json.loads(r[0]) for r in db.execute(
        "SELECT data FROM events WHERE work=? AND kind IN ('resolve','verify','text_authorization') ORDER BY seq",(wid,))]
    return {'work':wid,'attempts':sum(x['attempts'] for x in nodes.values()),
            'pending':sum(x['pending'] for x in nodes.values()),'verified':costs,'nodes':nodes,
            'records':records,'usage':usage,'grants':grants,'decisions':decisions}


def _authorize_text(db,w,args):
    """Authorize exactly one send of the original version; never waive a charge."""
    require(args.count==1 and w['block'] in ('text_limit','unknown') and w['intent'] in ('RUN','PAUSE')
            and not w['deleting'] and not w['trash'] and w['phase'] not in ('trial','done'),
            '仅能对已补发仍未成功的文字步骤明确授权再发一次。')
    rows = list(db.execute("""SELECT a.* FROM attempts a
        JOIN versions v ON v.work=a.work AND v.id=a.version AND v.node=a.node
        JOIN heads h ON h.work=a.work AND h.node=a.node AND h.version=v.id AND h.review=0
        WHERE a.work=? AND a.node=? AND a.route='sol' AND a.kind='text' AND a.counted=1
        AND a.cancel_state IS NULL AND v.confirmed=? AND v.scope='production' AND v.status='running'
        AND v.result IS NULL AND (a.state='text_failed' OR (a.state='unknown' AND a.code='text_exhausted'
        AND a.task IS NULL AND a.request IS NULL))
        AND EXISTS (SELECT 1 FROM attempts old WHERE old.work=a.work AND old.node=a.node
                    AND old.version=a.version AND old.state='unconfirmed')
        AND NOT EXISTS (SELECT 1 FROM attempts other WHERE other.work=a.work AND other.id!=a.id
                    AND other.state IN ('unknown','sending','pending','text_authorized','text_retry'))""",
        (args.work,args.node,w['confirmed'])))
    require(len(rows)==1,'未找到唯一、可授权的原文字步骤，不会新增调用。')
    row = rows[0]
    # Spend remaining normal allowance before adding any new budget.
    if spent(db,args.work,args.node)>=limit(db,args.work,args.node):
        db.execute('INSERT INTO grants VALUES(?,?,?,?,?,?)',
                   (uid(),args.work,args.node,1,args.reason,time.time_ns()))
    db.execute("UPDATE attempts SET state='text_authorized' WHERE id=?",(row['id'],))
    db.execute("UPDATE works SET intent='PAUSE' WHERE id=?",(args.work,))
    event(db,args.work,'text_authorization',node=args.node,version=row['version'],attempt=row['id'],
          previous=row['state'],reason=args.reason,possible_duplicate_charge=True,limit=1)
    _reevaluate(db,w)
    return dict(work=args.work,node=args.node,authorized=1,resume_required=True)


def operate(db,args):
    if args.command=='list':
        return [dict(row) for row in db.execute("""SELECT id,title,created,phase,intent,block FROM works
                              WHERE deleting=0 ORDER BY touched DESC""")]
    if args.command=='ledger':
        return _report(db,args.work)
    require(args.reason.strip(),'请记录核查依据，不要写入密钥。')
    if args.command=='grant':
        w = find(db,args.work)
        if getattr(args,'accept_duplicate_charge',False):
            return _authorize_text(db,w,args)
        require(not w['deleting'] and not w['trash'] and w['phase']!='trial' and w['block'] in ('budget','stalled','lost','upload_recheck','upload_expired'),
                '请先核查达到尝试或无改善上限的作品。')
        require(1<=args.count<=10,'一次仅可为一个步骤追加 1 至 10 次。')
        lost = db.execute("SELECT id FROM attempts WHERE work=? AND node=? AND state='accepted_lost'",
                          (args.work,args.node)).fetchone()
        done_upload = db.execute("""SELECT expires_at FROM image_uploads i JOIN attempts a ON i.attempt=a.id
                                  WHERE i.work=? AND i.node=? ORDER BY a.stamp DESC LIMIT 1""",
                                 (args.work,args.node)).fetchone()
        eligible_upload = args.node.startswith('apimart-upload:') and (
            not done_upload or done_upload[0]<=int(time.time())+300)
        require(lost or ((eligible_upload or not args.node.startswith('apimart-upload:')) and
                spent(db,args.work,args.node)>=limit(db,args.work,args.node)) or
                stalled(db,args.work,args.node),'该步骤未达到上限。')
        if lost:
            db.execute("UPDATE attempts SET state='lost_released' WHERE id=?",(lost['id'],))
        db.execute('INSERT INTO grants VALUES(?,?,?,?,?,?)',
                   (uid(),args.work,args.node,args.count,args.reason,time.time_ns()))
        event(db,args.work,'grant',node=args.node,extra=args.count,reason=args.reason)
        _reevaluate(db,w)
        return dict(work=args.work,node=args.node,added=args.count)
    row = db.execute('SELECT * FROM attempts WHERE id=?',(args.attempt,)).fetchone()
    require(row,'没有这个尝试记录。')
    w = find(db,row['work'])
    require(not w['deleting'],'正在彻底删除。')
    if args.command=='resolve':
        require(row['state'] in ('unknown','text_retry'),'仅处理尚未查明的受理记录。')
        if row['state']=='text_retry' and w['block'] not in HARD:
            db.execute("UPDATE works SET block='unknown',intent=CASE WHEN intent='RUN' THEN 'PAUSE' ELSE intent END WHERE id=?",
                       (w['id'],))
            w = find(db,w['id'])
        if args.task_id is not None:
            require(row['kind']=='video' and re.fullmatch(r'[A-Za-z0-9_.:-]{1,256}',args.task_id),
                    '仅可为可查询的视频任务补录已核实的任务编号。')
            db.execute("UPDATE attempts SET state='pending',task=?,code=NULL WHERE id=?",
                       (args.task_id,row['id']))
        elif args.accepted_lost:
            db.execute("UPDATE attempts SET state='accepted_lost',code=NULL WHERE id=?",(args.attempt,))
        else:
            db.execute("UPDATE attempts SET state='not_accepted',code=NULL WHERE id=?",(row['id'],))
        event(db,w['id'],'resolve',attempt=row['id'],task=args.task_id,accepted_lost=args.accepted_lost,reason=args.reason)
        _reevaluate(db,w)
    elif args.command=='verify':
        require(re.fullmatch(r'[A-Z]{3}',args.currency) and
                re.fullmatch(r'[0-9]{1,15}(?:\.[0-9]{1,10})?',args.amount),
                '请提供非负金额和三位大写币种代码。')
        event(db,w['id'],'verify',attempt=row['id'],amount=args.amount,currency=args.currency,
              reason=args.reason,previous=row['verified'],previous_currency=row['verify_currency'])
        db.execute('UPDATE attempts SET verified=?,verify_currency=?,pending=0 WHERE id=?',
                   (args.amount,args.currency,row['id']))
        if row['kind']==UPLOAD:
            _reevaluate(db,w)
    return dict(work=w['id'],attempt=row['id'],operation=args.command)



def _trial_token(store,request_sha,origin):
    return digest([store.install_id,request_sha,origin]) if origin else digest([store.install_id,request_sha])


def _approved_trial_source(db,wid,kind,capability):
    require(isinstance(wid,str) and re.fullmatch(r'[a-f0-9]{32}',wid),
            '请指定本数据目录中已复核试验的作品编号。','trial_source')
    row=db.execute('''SELECT w.id,w.confirmed,v.id AS version,v.result,v.files,v.inputs,
               a.id AS attempt,a.pending,r.route,r.fingerprint,r.capabilities
            FROM works w JOIN attempts a ON a.work=w.id JOIN versions v ON a.version=v.id
            JOIN trial_reviews r ON r.work=w.id
            WHERE w.id=? AND w.phase='trial' AND w.deleting=0 AND w.trash=0 AND w.block IS NULL
              AND a.kind=? AND a.state='done' AND v.status='done' ''',(wid,kind)).fetchone()
    require(row and capability in json.loads(row['capabilities']),
            '指定试验尚未完成人工复核，或没有对应的生成来源。','trial_source')
    return row


def _apimart_against_ledger(store,config,kind,payload,source_work,fictional=False):
    from . import providers
    require(config.get('mode')=='live' and config.get('video_provider')=='apimart'
            and config.get('providers',{}).get('apimart',{}).get('temporary_image_upload') is True,
            '此单次试验必须明确开启 APIMart 临时首帧能力。','trial_source')
    with store.tx(False) as db:
        if kind==UPLOAD:
            require(payload=={} and fictional, '上传试验只能指定已复核的无真人、无第三方素材虚构图，不能提供本地文件或 URL。','trial_source')
            src=_approved_trial_source(db,source_work,'image','image_generation')
            require(not json.loads(src['inputs']).get('images') and src['route'] in ('sunburst','flare'),
                    '仅能使用本应用真实生成且未引用外部图片的已复核试验结果。','trial_source')
            artifact=json.loads(src['result'])
            path,sha=artifact.get('path'),artifact.get('sha256')
            require(isinstance(path,str) and re.fullmatch(r'provider-results/[a-f0-9]{32}\.(?:png|jpe?g|webp)',path)
                    and isinstance(sha,str) and json.loads(src['files']).get(path)==sha,
                    '生成图片没有可核对的本机文件摘要。','trial_source')
            request=dict(path=path,source_sha256=sha,source_version=src['version'])
            origin=dict(work=source_work,version=src['version'],kind='image',fictional=True)
            return request,{path:sha},origin,{path:source_work}
        require(kind=='video' and set(payload)=={'prompt','ratio','duration','audio'} and not fictional,
                '首帧试拍仅填视频提示、画幅、时长和是否出声，不接受自填引用。','trial_source')
        src=_approved_trial_source(db,source_work,UPLOAD,'temporary_image_upload')
        orig=db.execute("SELECT data FROM events WHERE work=? AND kind='approved_trial'",(source_work,)).fetchone()
        upstream=json.loads(orig[0]).get('origin') if orig else None
        require(upstream and upstream.get('fictional') is True and src['route']=='apimart' and
                src['fingerprint']==providers.capability_fingerprint(config,'apimart'),
                '首帧回执不是同一 APIMart 配置的独立试验。','trial_source')
        img=_approved_trial_source(db,upstream['work'],'image','image_generation')
        artifact=json.loads(img['result'])
        rec=db.execute('SELECT * FROM image_uploads WHERE work=? AND attempt=?',
                       (source_work,src['attempt'])).fetchone()
        receipt=json.loads(src['result'])
        require(rec and json.loads(rec['result'])==receipt and rec['signature']==src['fingerprint']
                and img['version']==upstream['version']==receipt['source_version']
                and artifact['sha256']==receipt['source_sha256'] and
                (not receipt['charged'] or src['pending']==0),
                '本机回执、原始审核图片或费用核对不匹配。','trial_source')
        image_path,receipt_path=artifact['path'],receipt['path']
        ref=dict(path=image_path,type='image',role='first_frame',upload_receipt=receipt)
        if receipt['charged']:
            ref['charge_verified']=True
        origin=dict(work=source_work,version=src['version'],kind=UPLOAD,image_work=img['id'],
                    image_version=img['version'])
        return (dict(payload,refs=[ref]),{image_path:artifact['sha256'],receipt_path:receipt['sha256']},
                origin,{image_path:img['id'],receipt_path:source_work})


def _stage_scoped_trial(root,kind,payload,hashes,source_roots):
    from .adapters.upload import read_owned
    if kind=='video':
        require(payload['refs'][0]['upload_receipt']['expires_at']>int(time.time())+300,
                '原试验上传回执已到期，未提交新试拍。','upload_expired')
    for name,location in source_roots.items():
        data=read_owned(location,name,4*1024**2)
        require(hashlib.sha256(data).hexdigest()==hashes[name],
                '本机来源文件与已核对的版本不同，试验未提交。','trial_source')
        dst=root/name
        dst.parent.mkdir(mode=0o700,exist_ok=True)
        require(not dst.parent.is_symlink(),'试验目录不可安全写入。','trial_source')
        if not dst.exists():
            fd=os.open(dst,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,'wb') as f:
                f.write(data)
        require(hashlib.sha256(read_owned(root,name,4*1024**2)).hexdigest()==hashes[name],
                '工作区内副本与已确认来源不同，试验未提交。','trial_source')


def _clear_trial_link(root, path):
    if path:
        try:
            private_file(root,path).unlink()
        except Problem as exc:
            if exc.code!='missing_file':
                raise


def run_trial(args):
    """Opt-in, content-bound one-shot probe using the normal durable submission path.

    No background worker ever submits/polls a trial: the operator repeats the same
    approved command to query a known ID. It cannot initiate a second POST.
    """
    from . import providers
    config = providers.load_config(args.config.expanduser())
    config = {k:v for k,v in config.items() if k in {'mode','providers','video_provider','sound_library'}}
    source = args.request.expanduser().resolve()
    require(source.stat().st_size<=65536,'请使用小型试验请求文件。')
    job = json.loads(source.read_text(encoding='utf-8'))
    require(isinstance(job,dict) and set(job)=={'kind','payload'} and
            isinstance(job['payload'],dict) and 'deps' not in job['payload'],
            '试验文件只包含 kind 和 payload。')
    kind,payload = job['kind'],job['payload']
    require(isinstance(kind,str) and isinstance(payload.get('images',[]),list) and
            isinstance(payload.get('refs',[]),list) and
            all(isinstance(r,dict) and 'path' in r for r in payload.get('refs',[])),
            '请核对试验文件引用。')
    source_work=getattr(args,'source_work',None)
    fictional=getattr(args,'fictional_source',False)
    require('temporary_first_frame' not in payload and
            not any('temporary_upload' in x or 'upload_receipt' in x for x in payload.get('refs',[])),
            '不能直接将首帧路径或上传回执写入试验请求。','trial_source')
    require(source_work or (kind!=UPLOAD and not fictional),
            '首帧上传必须从独立且已复核的生成图试验开始。','trial_source')
    app = Studio(args.data,config,providers=False,director=False,pipeline=False)
    try:
        app.store.start()
        app._sweep_receipts()
        origin, locations, references = None, {}, {}
        if source_work:
            payload,hashes,origin,locations = _apimart_against_ledger(
                app.store,config,kind,payload,source_work,fictional)
        else:
            paths = list(payload.get('images',[]))
            paths.extend(r['path'] for r in payload.get('refs',[]))
            if 'path' in payload:
                paths.append(payload['path'])
            require(len(paths)<=2 and all(isinstance(x,str) for x in paths),'试验只接受至多两份本地样本。')
            references = {name:private_file(source.parent,name) for name in paths}
            require(all(p.stat().st_size<=4*1024**2 for p in references.values()),'单个试验样本最多 4 MiB。')
            hashes = {name:fingerprint(file) for name,file in references.items()}
        request_sha = providers.trial_fingerprint(config,kind,payload,hashes)
        token = _trial_token(app.store,request_sha,origin)
        if not args.approve:
            return {'trial_sha256':token,'kind':kind,'route':providers.profile(config,kind,payload),
                    **({'source':origin,'files_sha256':hashes} if origin else {}),
                    'message':'尚未提交。请核对请求、服务、素材及费用。加 --approve 和以上指纹最多提交一次。'}
        require(args.approve==token,'数据目录、请求、素材或配置已改变，未提交。')
        app.providers = providers.trial_adapter(config,kind,payload,request_sha,hashes,
                                               **({'trusted_temporary':True} if origin else {}))
        with app.store.tx() as db:
            w = db.execute("SELECT * FROM works WHERE phase='trial' AND confirmed=?",(token,)).fetchone()
            if not w:
                wid = uid()
                db.execute("""INSERT INTO works(id,config,touched,phase,title,confirmed)
                              VALUES(?,?,?,'trial',?,?)""",
                           (wid,encode(config),time.time_ns(),'能力试验：'+kind,token))
                event(db,wid,'approved_trial',sha256=token,files=hashes,origin=origin,limit=1)
                w = find(db,wid)
            wid = w['id']
            old = db.execute("SELECT * FROM attempts WHERE work=? AND counted=1",(wid,)).fetchone()
            if old and old['state']=='sending':
                db.execute("UPDATE attempts SET state='unknown' WHERE id=?",(old['id'],))
                block(db,wid,'unknown',UNKNOWN)
        secret_copy = payload['refs'][0]['upload_receipt']['path'] if origin and kind=='video' else None
        if old and secret_copy:
            with app._lease(wid) as root:
                _clear_trial_link(root,secret_copy)
        require(not old or old['state'] in ('pending','done'),
                '本次授权已使用，未重新提交。请用 list 和 ledger 核对试验。','trial_spent')
        with app._lease(wid,create=True) as root:
            ctx = Context(app,w,root,trial=token,scoped_trial=bool(origin))
            if old and old['state']=='pending':
                result = ctx._poll(old['id'])
            elif old:
                result = ctx.node('trial')['result']
            elif origin:
                try:
                    with ExitStack() as leases:
                        leased={work:leases.enter_context(app._lease(work)) for work in set(locations.values())}
                        _stage_scoped_trial(root,kind,payload,hashes,
                                            {name:leased[work] for name,work in locations.items()})
                        result=ctx.call('trial',kind,payload)
                finally:
                    # Keep only the original upload work's private link, never a redundant usable copy.
                    _clear_trial_link(root,secret_copy)
            else:
                for name,file in references.items():
                    dst = root/name
                    dst.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                    if not dst.exists():
                        with file.open('rb') as src, dst.open('xb') as target:
                            shutil.copyfileobj(src,target)
                    require(fingerprint(private_file(root,name))==hashes[name],
                            '试验素材发生变化，未提交。')
                result = ctx.call('trial',kind,payload)
            if isinstance(result,Pending):
                result=ctx._poll(result.attempt)
            receipt = providers.trial_evidence(config,kind,payload,result,root,files_sha256=hashes)
            receipt['request_sha256'] = receipt['trial_sha256']
            receipt['trial_sha256'] = token
            with app.store.tx() as db:
                existing = db.execute("SELECT report FROM works WHERE id=?",(wid,)).fetchone()
                if not existing['report']:
                    db.execute("UPDATE works SET report=? WHERE id=?",(encode(receipt),wid))
                    event(db,wid,'trial_receipt',receipt=receipt)
            # Private local review only: model output is data, never an instruction.
            record = root / ('result-'+token+'.json')
            if not record.exists():
                with record.open('x',encoding='utf-8') as out:
                    json.dump(result,out,ensure_ascii=False,indent=2)
            require(json.loads(private_file(root,record.name).read_text('utf-8'))==result,
                    '本地试验结果与账本不符。')
            return dict(receipt,work_id=wid,review_file=str(record),review_sha256=digest([wid,token,result,receipt]))
    finally:
        app.close()


def review_trial(store,args):
    """Review cannot attest to a different file, configuration or untried capability."""
    from . import providers
    require(args.reason.strip(),'请说明实际验看的结果。')
    config = providers.load_config(args.config.expanduser())
    require(config.get('mode')=='live','仅允许对实际服务配置核验能力。')
    with store.tx(False) as db:
        w = find(db,args.work)
        require(w['phase']=='trial' and w['report'] and not w['block'],'试验尚未完成。')
        row = db.execute("""SELECT v.kind,v.inputs,v.result,v.files FROM versions v JOIN attempts a
             ON v.id=a.version WHERE a.work=? AND a.state='done' AND v.status='done'""",
             (args.work,)).fetchone()
        evidence = db.execute("SELECT data FROM events WHERE work=? AND kind='approved_trial'",
                              (args.work,)).fetchone()
    require(row and evidence,'找不到已完成的试验和授权。')
    token = w['confirmed']
    root = store.files / args.work
    payload,result,receipt = map(json.loads,(row['inputs'],row['result'],w['report']))
    require(receipt['status']=='awaiting_review' and args.approve==digest([args.work,token,result,receipt]),
            '本次试验还不满足核对条件或复核指纹不同。')
    require(json.loads(private_file(root,'result-'+token+'.json').read_text('utf-8'))==result,
            '试验结果和原始记录不一致。')
    approved = json.loads(evidence[0])
    origin = approved.get('origin')
    refs = approved['files']
    checked_refs = dict(refs)
    if origin:
        source_payload = {} if row['kind']==UPLOAD else {k:v for k,v in payload.items() if k!='refs'}
        validated,shas,bound,_ = _apimart_against_ledger(
            store,config,row['kind'],source_payload,origin['work'],fictional=row['kind']==UPLOAD)
        require((validated,shas,bound)==(payload,refs,origin),
                '试验的生成图片、上传回执和输入版本不再匹配。','trial_source')
    if origin and row['kind']=='video':
        # The wire-bound link is deliberately deleted; keep the exact SHA in approval evidence.
        checked_refs.pop(payload['refs'][0]['upload_receipt']['path'])
    for name,sha in {**checked_refs,**json.loads(row['files'])}.items():
        require(fingerprint(private_file(root,name))==sha,'试验素材已改变，不能使用此次记录。')
    check = providers.trial_evidence(config,row['kind'],payload,result,root,files_sha256=refs)
    check['request_sha256'] = check['trial_sha256']
    check['trial_sha256'] = _trial_token(store,check['request_sha256'],origin)
    require(check==receipt and check['trial_sha256']==token,
            '配置版本、来源或试验结果不一致，请检查后再复核。')
    route = receipt['route']
    with store.tx() as db:
        db.execute('INSERT OR IGNORE INTO trial_reviews VALUES(?,?,?,?,?,?)',
            (args.work,route,receipt['configuration_sha256'],encode(receipt['exercised']),
             args.reason,time.time_ns()))
        event(db,args.work,'review_trial',reason=args.reason,fingerprint=args.approve)
        for name,settings in config['providers'].items():
            sig = providers.capability_fingerprint(config,name)
            caps = sorted(reviewed(db,name,sig))
            settings.setdefault('evidence',{}).update(configuration_sha256=sig if caps else None,
                                                      account=caps,live=caps)
    # Do not copy arbitrary top-level settings or overwrite any existing config.
    output = {k:v for k,v in config.items() if k in {'mode','providers','video_provider','sound_library'}}
    with args.out.expanduser().open('x',encoding='utf-8') as out:
        json.dump(output,out,ensure_ascii=False,indent=2)
        out.write('\n')
    return {'work':args.work,'route':route,'approved':receipt['exercised'],'out':str(args.out)}


def main(argv=None):
    parser = argparse.ArgumentParser(description='停服后运行。只根据已核实的供应商凭据处理，勿输入密钥。')
    parser.add_argument('--data',type=Path,default=Path.home()/'.local/share/renren-director')
    commands = parser.add_subparsers(dest='command',required=True)
    commands.add_parser('list',help='列出作品及尚未确认的草稿')
    commands.add_parser('ledger',help='查看逐笔账本和追加记录').add_argument('work')
    resolve = commands.add_parser('resolve',help='核实未知请求；原本运行中的作品可在下次启动时继续')
    resolve.add_argument('attempt')
    choice = resolve.add_mutually_exclusive_group(required=True)
    choice.add_argument('--task-id')
    choice.add_argument('--not-accepted',action='store_true')
    choice.add_argument('--accepted-lost',action='store_true')
    trial = commands.add_parser('trial',help='单独能力试验，不带 --approve 时只计算本地指纹')
    trial.add_argument('--config',type=Path,required=True)
    trial.add_argument('--request',type=Path,required=True)
    trial.add_argument('--approve',metavar='SHA256')
    trial.add_argument('--source-work',help='首帧试验的上一个已复核试验编号')
    trial.add_argument('--fictional-source',action='store_true',
                       help='上传试验：已人工确认该生成图不含真人、第三方素材或私人照片')
    review = commands.add_parser('review-trial',help='人工验看后，仅导出本库已复核的能力，不重新发送请求')
    review.add_argument('work')
    review.add_argument('--config',type=Path,required=True)
    review.add_argument('--out',type=Path,required=True)
    review.add_argument('--reason',required=True)
    review.add_argument('--approve',required=True,metavar='REVIEW_SHA256')
    verify = commands.add_parser('verify',help='账单金额核对，不改变任务受理状态')
    verify.add_argument('attempt')
    verify.add_argument('--amount',required=True)
    verify.add_argument('--currency',required=True)
    grant = commands.add_parser('grant',help='只为已达限的指定步骤追加有限次数')
    grant.add_argument('work')
    grant.add_argument('--node',required=True)
    grant.add_argument('--count',type=int,required=True)
    grant.add_argument('--accept-duplicate-charge',action='store_true',
                       help='只对已补发仍失败的原 Sol 文字步骤，明确接受潜在重复费用并授权再发一次')
    for cmd in [grant,resolve,verify]:
        cmd.add_argument('--reason',required=True)
    args = parser.parse_args(argv)
    store = None
    try:
        if args.command=='trial':
            print(json.dumps(run_trial(args),ensure_ascii=False,indent=2))
            return 0
        require((args.data.expanduser()/'studio.sqlite3').is_file(),'请指定现有数据目录。')
        store = Store(args.data)
        store.start()
        if args.command=='review-trial':
            data = review_trial(store,args)
        else:
            with store.tx() as db:
                data = operate(db,args)
        print(json.dumps(data,ensure_ascii=False,indent=2))
        return 0
    except Problem as exc:
        print(exc.message,file=sys.stderr)
    except (sqlite3.Error,OSError,InvalidOperation,ValueError,TypeError):
        print('未能完成操作，请核对标识、目录与文件权限。',file=sys.stderr)
    finally:
        if store:
            store.close()
    return 1


if __name__=='__main__':
    sys.exit(main())
