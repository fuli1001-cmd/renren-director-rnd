"""Actual provider transport against the in-process loopback test fixture."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_providers_contract import endpoint
from renren import maintenance, providers
from renren.errors import Problem


class TrialCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cfg = root/'config.json'
        self.req = root/'request.json'
        self.data = root/'data'
        self.cfg.write_text(json.dumps({
            'mode':'live','providers':{'sol':{
                'model':'gpt-6.2-sol','key_env':'TEST_RENREN_API_KEY','account_label':'fixture_only',
                'evidence':{'contract':['text','structured_output'],
                            'documented':['text','structured_output']}}}}))
        self.req.write_text(json.dumps({'kind':'text','payload':{
            'input':'x','instructions':'return JSON',
            'schema':{'type':'object','properties':{'ok':{'type':'boolean'}},
                      'required':['ok'],'additionalProperties':False}}}))
        self.trial=['trial','--config',str(self.cfg),'--request',str(self.req)]
        env=patch.dict(os.environ,TEST_RENREN_API_KEY='fixture-credential-for-localhost-only')
        env.start()
        self.addCleanup(env.stop)

    def cli(self,*args,code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(out):
            rc = maintenance.main(['--data',str(self.data),*args])
        self.assertEqual(rc,code,out.getvalue())
        return json.loads(out.getvalue()) if not code else out.getvalue()


class Trial(TrialCLI):
    def test_single_trial_sends_once_records_separate_ledger(self):
        reply={'status':'completed','output':[{'type':'message','content':[
            {'type':'output_text','text':'{"ok":true}'}]}],'usage':{'total_tokens':8}}
        with endpoint([(200,reply)]) as requests:
            token = self.cli(*self.trial)['trial_sha256']
            self.cli(*self.trial,'--approve','other',code=1)
            self.assertEqual(requests,[])
            receipt = self.cli(*self.trial,'--approve',token)
            self.assertEqual(receipt['status'],'awaiting_review')
            self.assertEqual(json.loads(Path(receipt['review_file']).read_text()),{'ok':True})
            self.assertEqual(self.cli(*self.trial,'--approve',token),receipt)
            self.assertEqual(len(requests),1)
            self.assertEqual(self.cli('ledger',receipt['work_id'])['attempts'],1)
            self.assertNotIn(b'fixture-credential-for-localhost-only',
                             (self.data/'studio.sqlite3').read_bytes())

    def test_review_matches_exact_record_and_installation(self):
        reply={'status':'completed','output':[{'type':'message','content':[
            {'type':'output_text','text':'{"ok":true}'}]}],'usage':{'total_tokens':8}}
        with endpoint([(200,reply)]) as requests:
            token = self.cli(*self.trial)['trial_sha256']
            other = self.data.parent/'elsewhere'
            self.data,first = other,self.data
            self.cli(*self.trial,'--approve',token,code=1)
            self.data = first
            self.assertEqual(requests,[])
            receipt = self.cli(*self.trial,'--approve',token)
            out = self.data.parent/'approved.json'
            review=['review-trial',receipt['work_id'],'--config',str(self.cfg),'--out',str(out),
                    '--reason','检查了结果','--approve']
            self.cli(*review,token,code=1)
            self.assertFalse(out.exists())
            req = json.loads(self.req.read_text())
            with self.assertRaises(Problem):
                providers.preflight(providers.load_config(self.cfg),req['kind'],req['payload'])
            self.cli(*review,receipt['review_sha256'])
            cfg = providers.load_config(out)
            self.assertEqual(set(cfg['providers']['sol']['evidence']['live']),{'text','structured_output'})
            providers.preflight(cfg,req['kind'],req['payload'])
            self.assertNotIn('fixture-credential',out.read_text())
            self.assertEqual(len(requests),1)
            Path(receipt['review_file']).write_text('{}')
            review[5]=str(self.data.parent/'refused.json')
            self.cli(*review,receipt['review_sha256'],code=1)
            self.assertFalse(Path(review[5]).exists())

    def test_disconnect_after_post_no_hidden_retry(self):
        with endpoint([None]) as requests:
            token = self.cli(*self.trial)['trial_sha256']
            for _ in range(2):
                self.cli(*self.trial,'--approve',token,code=1)
            self.assertEqual(len(requests),1)
            row, = self.cli('list')
            ledger = self.cli('ledger',row['id'])
            self.assertEqual(ledger['records'][0]['state'],'unknown')
            self.cli('resolve',ledger['records'][0]['id'],'--accepted-lost','--reason','核实已付')
            self.cli('grant',row['id'],'--node','trial','--count','1','--reason','核实已付',code=1)
            self.cli(*self.trial,'--approve',token,code=1)
            self.assertEqual(len(requests),1)


class APIMartLinkedTrial(TrialCLI):
    def setUp(self):
        import test_providers_upload as media_fixture
        from subprocess import run
        super().setUp()
        fixture=media_fixture.UploadContractTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        self.dns=media_fixture.fixture_dns
        self.private=media_fixture.PUBLIC
        sun=fixture.cfg['providers']['sunburst']
        sun.update(account_label='fixture-image',key_env='RR_TEST_KEY')
        sun['evidence']['contract']=['image_generation']
        self.cfg.write_text(json.dumps(fixture.cfg))
        png=self.data.parent/'synthetic.png'
        run(['ffmpeg','-v','error','-f','lavfi','-i','color=red:size=864x1536',
             '-frames:v','1','-threads','1',str(png)],check=True,capture_output=True,timeout=20)
        fixture.image=png.read_bytes()
        dest=self.data.parent/'fake.mp4'
        run(['ffmpeg','-v','error','-f','lavfi','-i','color=red:size=720x1280:duration=4',
             '-an','-c:v','libx264','-threads','1',str(dest)],check=True,capture_output=True,timeout=20)
        self.clip=dest.read_bytes()
    def reviewed(self,receipt,name,cfg=None):
        out=self.data.parent/(name+'.json')
        evidence=self.cli('review-trial',receipt['work_id'],'--config',str(cfg or self.cfg),
            '--out',str(out),'--reason','这是我已检查的虚构室内画面与视频',
            '--approve',receipt['review_sha256'])
        return evidence,out

    def request(self,kind,payload):
        self.req.write_text(json.dumps(dict(kind=kind,payload=payload)))

    def image(self, *, review=True):
        import base64
        self.request('image',{'prompt':'完全虚构的无人物房间红墙','ratio':'9:16'})
        result=(200,{'data':[{'b64_json':base64.b64encode(self.fixture.image).decode()}]})
        with endpoint([result]) as got:
            token=self.cli(*self.trial)['trial_sha256']
            rec=self.cli(*self.trial,'--approve',token)
            self.assertEqual(len(got),1)
        if review:
            self.reviewed(rec,'image-reviewed')
        return token,rec

    def test_chained_auth_no_shared_token_or_url(self):
        image_token,image=self.image()
        image_id=image['work_id']
        self.request('apimart_image_upload',{})
        auth=[*self.trial,'--source-work',image_id,'--fictional-source']
        with patch('renren.adapters.io.socket.getaddrinfo',side_effect=self.dns), endpoint([self.fixture.answer()]) as got:
            upload_token=self.cli(*auth)['trial_sha256']
            self.cli(*auth,'--approve',image_token,code=1)
            self.assertFalse(got)
            upload=self.cli(*auth,'--approve',upload_token)
            self.assertEqual(self.cli(*auth,'--approve',upload_token),upload)
        self.assertEqual(len(got),1)
        self.assertEqual(got[0][1],'/v1/uploads/images?retention_days=3')
        ev,_=self.reviewed(upload,'upload-reviewed')
        self.assertEqual(ev['approved'],['temporary_image_upload'])
        self.request('video',{'prompt':'从红墙的画面开始，始终无人','ratio':'9:16','duration':4,'audio':False})
        auth=[*self.trial,'--source-work',upload['work_id']]
        accepted=(200,{'data':[{'task_id':'test-id'}]})
        result=(200,{'data':{'task_id':'test-id','status':'completed','result':{'videos':[{'url':['https://media.fixture.invalid/output.mp4']}]}}})
        with patch('renren.adapters.io.socket.getaddrinfo',side_effect=self.dns), endpoint([accepted,None]) as first:
            vid_token=self.cli(*auth)['trial_sha256']
            self.cli(*auth,'--approve',upload_token,code=1)
            self.assertFalse(first)
            self.cli(*auth,'--approve',vid_token,code=1)  # Lost query, not lost submit.
        self.assertEqual([x[0] for x in first],['POST','GET'])
        self.assertEqual(json.loads(first[0][3])['image_urls'],[self.private])
        from renren.storage import Store
        store=Store(self.data);store.start()
        try:
            with store.tx() as db:
                db.execute('UPDATE image_uploads SET expires_at=0')
        finally:
            store.close()
        with patch('renren.adapters.io.socket.getaddrinfo',side_effect=self.dns), endpoint([result,(200,self.clip)]) as got:
            actual=self.cli(*auth,'--approve',vid_token)
            self.assertEqual(self.cli(*auth,'--approve',vid_token),actual)
        self.assertEqual([x[0] for x in got],['GET','GET'])
        self.assertFalse(list((self.data/'works'/upload['work_id']/'provider-results').glob('*.upload.json')))
        self.assertNotIn(self.private,json.dumps(actual))
        self.assertNotIn(self.private.encode(),(self.data/'studio.sqlite3').read_bytes())
        video_dir=self.data/'works'/actual['work_id']/'provider-results'
        self.assertFalse(list(video_dir.glob('*.upload.json')))
        ev,_=self.reviewed(actual,'video-reviewed')
        self.assertIn('temporary_first_frame',ev['approved'])

    def test_lost_linked_upload_still_uses_only_one_authorization(self):
        _,image=self.image()
        self.request('apimart_image_upload',{})
        auth=[*self.trial,'--source-work',image['work_id'],'--fictional-source']
        with endpoint([None]) as got:
            token=self.cli(*auth)['trial_sha256']
            self.cli(*auth,'--approve',token,code=1)
            self.cli(*auth,'--approve',token,code=1)
        self.assertEqual(len(got),1)
        trial, = [r for r in self.cli('list') if r['id']!=image['work_id']]
        rec, = self.cli('ledger',trial['id'])['records']
        self.assertEqual(rec['state'],'unknown')
        self.assertEqual(rec['counted'],1)

    def test_no_unreviewed_or_arbitrary_scoped_origin(self):
        _,image=self.image(review=False)
        self.request('apimart_image_upload',{})
        with endpoint([]) as got:
            self.cli(*self.trial,'--source-work',image['work_id'],'--fictional-source',code=1)
            self.cli(*self.trial,'--source-work',image['work_id'],code=1)
            self.cli(*self.trial,'--fictional-source',code=1)
            self.request('apimart_image_upload',{'path':'/tmp/fake.png'})
            self.cli(*self.trial,'--source-work',image['work_id'],'--fictional-source',code=1)
            self.assertFalse(got)


class ArkDiagnosticTrial(TrialCLI):
    def setUp(self):
        super().setUp()
        example = providers.load_config(Path(__file__).resolve().parents[1]/'config.example.json')
        ark = example['providers']['ark']
        ark.update(account_label='ark-diagnostic-fixture',key_env='TEST_RENREN_API_KEY',
                   download_hosts=['media.fixture.invalid'])
        ark['evidence']['contract'] = list(ark['evidence']['documented'])
        self.cfg.write_text(json.dumps({'mode':'live','video_provider':'ark','providers':{'ark':ark}}))
        self.req.write_text(json.dumps({'kind':'video','payload':{
            'prompt':'虚构的无人物小房间','ratio':'9:16','duration':5,'audio':False}}))

    def check_trial(self,response,expected,diagnostic,*,request_id=None):
        with endpoint([response]) as requests:
            transport = providers._transport
            wire = transport.request
            def headers(*args,**kwargs):
                status, metadata, body = wire(*args,**kwargs)
                return status,dict(metadata,**({'X-Request-Id':request_id} if request_id else {})),body
            with patch.object(transport,'request',side_effect=headers):
                token = self.cli(*self.trial)['trial_sha256']
                self.cli(*self.trial,'--approve',token,code=1)
                self.cli(*self.trial,'--approve',token,code=1)
        self.assertEqual([(r[0],r[1]) for r in requests],
                         [('POST','/api/v3/contents/generations/tasks')])
        work, = self.cli('list')
        report=self.cli('ledger',work['id'])
        row,=report['records']
        self.assertEqual(row['state'],expected)
        self.assertEqual(report['attempts'],1)
        self.assertIsNone(row['task'])
        self.assertEqual(row.get('diagnostic'),diagnostic)
        self.assertNotIn('raw-private-signed-material',json.dumps(report))
        self.assertNotIn(b'raw-private-signed-material',(self.data/'studio.sqlite3').read_bytes())

    def test_rejected_reports_only_vetted_fields_and_spends_once(self):
        detail={'error':{'code':'InvalidParameter.TaskTypeMismatch',
                         'message':'https://example.invalid/?key=raw-private-signed-material'}}
        request_id='123e4567-e89b-42d3-a456-426614174000'
        self.check_trial((400,detail),'failed',
                         {'http_status':400,'provider_code':'InvalidParameter.TaskTypeMismatch',
                          'provider_request_id':request_id},request_id=request_id)

    def test_rate_limited_preserves_denied_submission(self):
        self.check_trial((429,{'error':{'code':'raw-private-signed-material'}}),'failed',
                         {'http_status':429},request_id='https://example.invalid/raw-private-signed-material')

    def test_server_error_status_leaves_acceptance_unknown(self):
        self.check_trial((503,{'error':{'code':'raw-private-signed-material'}}),'unknown',
                         {'http_status':503})

    def test_disconnect_never_invents_provider_status(self):
        self.check_trial(None,'unknown',None)
