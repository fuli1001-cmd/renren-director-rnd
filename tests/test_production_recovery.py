"""Real Studio/HTTP boundaries, exclusively local suppliers; no vendor traffic."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_confirmed_capabilities as confirmed
import test_providers_proxy as proxy
from test_providers_contract import endpoint, verified, video
from renren import maintenance, providers
from renren.adapters import io
from renren.errors import Problem
from renren.rules import board
from renren.rules.contract import schema
from renren.storage import encode, find
from renren.studio import Studio


INPUT = dict(instructions="严格返回结果", input="一只猫", schema=schema({"ok":bool}))
JOB = "resp_saved_123"
QUEUED = (200, {"id":JOB, "status":"queued"})
DONE = {"id":JOB, "status":"completed", "output":[{"type":"message","content":[
    {"type":"output_text","text":'{"ok":true}'}]}]}


class Crash(BaseException):
    """Bypass normal exception handlers, then reopen the real SQLite ledger."""


class Recovery(unittest.TestCase):
    context = confirmed.Capabilities.context

    def setUp(self):
        confirmed.Capabilities.setUp(self)
        fast = patch("renren.studio.BACKOFF",(0,0,0))
        fast.start()
        self.addCleanup(fast.stop)

    def invoke(self, inputs=INPUT, key="screenplay"):
        return self.context()[0].call(key,"text",inputs)

    def records(self, key="screenplay"):
        with self.studio.store.tx(False) as db:
            ledger = maintenance._report(db,self.wid)
        return [r for r in ledger["records"] if r["node"]==key]

    def restart(self):
        self.studio.close()
        self.studio = Studio(self.root,self.studio.config)
        self.addCleanup(self.studio.close)
        # Use the real startup recovery but drive the scheduler synchronously.
        with patch.object(self.studio,"_worker",return_value=None):
            self.studio.start()

    def blocked(self, code):
        self.assertNotIn("resume",self.studio.list_works()["items"][0]["actions"])
        with self.assertRaises(Problem) as err:
            self.studio.action(self.wid,"resume")
        self.assertEqual(err.exception.code,code)

    def test_confirmed_sol_one_supplement_only_one_result_and_both_accounted(self):
        with endpoint([None, QUEUED, (200,DONE)]) as seen:
            self.assertEqual(self.invoke(),{"ok":True})
            self.assertEqual(self.invoke(),{"ok":True})
        self.assertEqual([r[0] for r in seen],["POST","POST","GET"])
        self.assertEqual(seen[-1][1],"/v1/responses/"+JOB)
        self.assertEqual(seen[0][3],seen[1][3])
        payload = json.loads(seen[0][3])
        self.assertIs(payload["background"],True)
        self.assertIs(payload["store"],False)
        self.assertEqual(payload["text"]["format"]["schema"],INPUT["schema"])
        rec = self.records()
        self.assertEqual([r["state"] for r in rec],["unconfirmed","done"])
        self.assertEqual(rec[0]["version"],rec[1]["version"])
        self.assertTrue(all(r["counted"] and r["pending"] and r["possible_duplicate_charge"] for r in rec))
        self.assertEqual([s[2]["X-Client-Request-Id"] for s in seen[:2]],[r["id"] for r in rec])
        self.assertEqual(rec[1]["task"],JOB)
        self.assertNotEqual(rec[1]["task"],rec[1]["request"])
        self.assertNotIn("test-fixture-only",str(rec))

    def test_interrupted_after_id_recovers_by_get_not_post(self):
        def cut(method,url,hosts,headers,body,*,before_send,**kwargs):
            if method=="POST":
                with before_send():
                    pass
                return 200,{"x-request-id":"req_trace"},io.encode_json(QUEUED[1])
            self.assertEqual((method,self.records()[0]["task"]),("GET",JOB))
            raise Crash()
        with patch.object(providers._transport,"request",side_effect=cut),self.assertRaises(Crash):
            self.invoke()
        self.restart()
        with endpoint([None,(503,{}),(200,DONE)]) as seen:
            self.assertEqual(self.invoke(),{"ok":True})
        self.assertEqual([(r[0],r[1]) for r in seen],[("GET","/v1/responses/"+JOB)]*3)
        self.assertEqual(self.records()[0]["request"],"req_trace")
        self.assertFalse(self.studio.governor.reserved)

    def test_old_screenplay_waits_for_continue_reuses_real_intake(self):
        ctx,estimate = self.context()
        with endpoint([(302,{})]),self.assertRaises(Problem):
            board.prepare(ctx,estimate,"9:16")
        # Exact 724114d shape: one unknown, counted text, no task, no request.
        with self.studio.store.tx() as db:
            db.execute("UPDATE attempts SET code='unknown' WHERE node='screenplay'")
            db.execute("UPDATE works SET phase='making:核对分镜',progress=4 WHERE id=?",(self.wid,))
        old = self.records()[0]
        self.assertEqual((old["state"],old["counted"],old["task"],old["request"]),("unknown",1,None,None))
        with endpoint([confirmed.respond,confirmed.respond]) as seen,patch("renren.media.preflight"):
            self.restart()
            self.restart()
            with self.studio._lease(self.wid) as root:
                self.studio._run(self.wid,root)
                self.assertFalse(seen)
                self.assertIn("resume",self.studio.list_works()["items"][0]["actions"])
                self.assertIn("补发一次",self.studio.detail(self.wid)["message"])
                self.studio.action(self.wid,"resume")
                self.studio._run(self.wid,root)
        self.assertEqual(len(seen),2)  # replacement screenplay, then independent review
        self.assertEqual([r["version"] for r in self.records()],[old["version"]]*2)
        self.assertEqual(len(self.records("intake")),1)
        with self.studio.store.tx(False) as db:
            self.assertEqual(find(db,self.wid)["block"],"provider_capability")

    def test_second_unknown_stays_blocked_across_restart(self):
        with endpoint([None,None]) as seen,self.assertRaises(Problem):
            self.invoke()
        self.assertEqual(len(seen),2)
        self.blocked("unknown")
        self.restart()
        self.blocked("unknown")
        self.assertIn("不",self.studio.detail(self.wid)["message"])
        self.assertEqual([r["state"] for r in self.records()],["unconfirmed","unknown"])

    def test_guard_crash_reserves_one_replacement_even_after_restart(self):
        def crash(*args,before_send,**kwargs):
            with before_send():
                raise Crash()
        for _ in range(2):
            with patch.object(providers._transport,"request",side_effect=crash),self.assertRaises(Crash):
                self.invoke()
            self.restart()
        self.blocked("unknown")
        self.assertEqual([r["state"] for r in self.records()],["unconfirmed","unknown"])

    def test_setup_crash_is_provably_unsent_and_old_unknown_cannot_change_inputs(self):
        with patch.object(providers._transport,"request",side_effect=Crash()),self.assertRaises(Crash):
            self.invoke()
        self.restart()
        self.assertEqual(self.records()[0]["counted"],0)
        with endpoint([None]) as seen,patch.object(self.studio.stop,"wait",side_effect=Crash()),self.assertRaises(Crash):
            self.invoke()
        self.assertEqual(len(seen),1)
        self.restart()
        with endpoint([(200,DONE)]) as seen:
            with self.assertRaises(Problem):
                self.invoke(dict(INPUT,input="另一部作品"))
            self.assertFalse(seen)
            self.assertEqual(self.invoke(),{"ok":True})
        self.assertEqual(len(seen),1)

    def test_unsent_connections_bounded_zero_cost_even_before_supplement(self):
        attempts = 0
        def fail(*args,before_send,**kwargs):
            nonlocal attempts
            attempts += 1
            if attempts==1:
                with before_send():
                    raise io.TransportError()
            raise io.ConnectError()
        with (patch.object(providers._transport,"request",side_effect=fail),
              patch("renren.studio.BACKOFF",(1,2,4)),
              patch.object(self.studio.stop,"wait",return_value=False) as delays,
              self.assertRaises(Problem) as err):
            self.invoke()
        self.assertEqual(err.exception.code,"provider_connection")
        self.assertEqual([r.args[0] for r in delays.call_args_list],[1,1,2,4])
        self.assertEqual([r["counted"] for r in self.records()],[1,0,0,0,0])
        self.restart()
        with endpoint([(200,DONE)]) as seen:
            self.assertEqual(self.invoke(),{"ok":True})
        self.assertEqual(len(seen),1)
        self.assertEqual(sum(r["counted"] for r in self.records()),2)

    def test_terminal_replacement_requires_explicit_grant(self):
        with endpoint([None,(200,dict(DONE,output=[]))]) as seen,self.assertRaises(Problem):
            self.invoke()
        self.assertEqual(len(seen),2)
        self.restart()
        self.blocked("text_limit")
        self.assertEqual(self.records()[1]["task"],JOB)
        with self.studio.store.tx() as db:
            maintenance.operate(db,SimpleNamespace(command="grant",work=self.wid,node="screenplay",
                                                   count=1,accept_duplicate_charge=True,reason="认可本次新增费用"))
            self.assertIsNone(find(db,self.wid)["block"])
        self.studio.action(self.wid,"resume")
        with endpoint([(200,dict(DONE,id="resp_authorized"))]) as seen:
            self.assertEqual(self.invoke(),{"ok":True})
        self.assertEqual(len(seen),1)

    def test_explicit_risk_acceptance_is_one_shot_same_version_and_not_automatic(self):
        with endpoint([None,None]),self.assertRaises(Problem):
            self.invoke()
        args = SimpleNamespace(command="grant",work=self.wid,node="screenplay",count=1,reason="同意风险")
        with self.studio.store.tx() as db:
            with self.assertRaises(Problem):
                maintenance.operate(db,args)
            args.accept_duplicate_charge = True
            args.count = 2
            with self.assertRaises(Problem):
                maintenance.operate(db,args)
            args.count = 1
            self.assertTrue(maintenance.operate(db,args)["resume_required"])
            self.assertFalse(db.execute("SELECT 1 FROM grants").fetchone())
            with self.assertRaises(Problem):
                maintenance.operate(db,args)
        self.restart()
        self.assertEqual(self.studio.detail(self.wid)["status"],"已暂停")
        self.studio.action(self.wid,"resume")
        with endpoint([None]) as seen:
            with self.assertRaises(Problem):
                self.invoke(dict(INPUT,input="不属于本次授权"))
            self.assertFalse(seen)
            with self.assertRaises(Problem):
                self.invoke()
            self.assertEqual(len(seen),1)
        self.restart()
        self.blocked("unknown")
        rows = self.records()
        self.assertEqual([r["state"] for r in rows],["unconfirmed","unconfirmed","unknown"])
        self.assertEqual(len({r["version"] for r in rows}),1)
        self.assertTrue(all(r["counted"] and r["pending"] for r in rows))

    def test_changed_route_bad_id_terminal_schema_and_expiry(self):
        with endpoint([QUEUED,(200,dict(DONE,id="resp_wrong"))]) as seen,self.assertRaises(Problem):
            self.invoke()
        self.assertEqual(self.records()[0]["state"],"pending")
        self.studio.config["providers"]["sol"]["account_label"]="different"
        with endpoint([]) as seen,self.assertRaises(Problem):
            self.invoke()
        self.assertFalse(seen)
        self.studio.config["providers"]["sol"]["account_label"]="offline"
        with endpoint([(200,dict(DONE,output=[]))]) as seen,self.assertRaises(Problem) as err:
            self.invoke()
        self.assertEqual((err.exception.code,seen[0][0]),("provider_output","GET"))
        self.assertEqual(self.records()[0]["state"],"failed")
        with endpoint([(200,dict(QUEUED[1],id="resp_gone"))]+[(404,{})]*4) as seen,self.assertRaises(Problem):
            # A distinct response ID for the new submission.
            self.invoke(key="board:review")
        self.assertEqual([r[0] for r in seen],["POST"]+["GET"]*4)
        self.blocked("lost")
        self.assertEqual(self.records("board:review")[0]["state"],"accepted_lost")
        self.assertFalse(self.studio.governor.reserved)

    def test_auth_quota_rejection_and_stale_proof_never_supplement(self):
        for code in (400,401,402,403,429):
            with self.subTest(status=code),endpoint([(code,{})]) as seen,self.assertRaises(Problem):
                self.invoke(key="test:"+str(code))
            self.assertEqual(len(seen),1)
        def pause(*args,before_send,**kwargs):
            with before_send():
                pass
            self.studio.action(self.wid,"pause")
            raise io.TransportError()
        with patch.object(providers._transport,"request",side_effect=pause) as request,self.assertRaises(Problem):
            self.invoke()
        self.assertEqual(request.call_count,1)
        self.studio.action(self.wid,"resume")
        with self.studio.store.tx() as db:
            db.execute("UPDATE heads SET review=1 WHERE node='intake'")
        with endpoint([]) as seen,self.assertRaises(Problem):
            self.invoke()
        self.assertFalse(seen)

    def test_video_unknown_no_resend_even_with_available_budget(self):
        cfg = self.studio.config
        verified(cfg,"apimart")
        with self.studio.store.tx() as db:
            db.execute("INSERT INTO trial_reviews VALUES (?,?,?,?,?,0)",
                       (self.wid,"apimart",providers.capability_fingerprint(cfg,"apimart"),
                        encode(cfg["providers"]["apimart"]["evidence"]["live"]),"离线"))
        with endpoint([None]) as seen,self.assertRaises(Problem):
            self.context()[0].call("shot:1","video",video())
        self.assertEqual(len(seen),1)
        self.restart()
        self.blocked("unknown")


class BackgroundProxy(proxy._ProxyTestBase):
    def test_post_and_exact_get_inside_same_verified_tunnel(self):
        server,client = self.tls_pair(proxy.OFFICIAL)
        def respond(connect,method,headers,body):
            return DONE if method.startswith(b"GET ") else QUEUED[1]
        with proxy.fake_connect(server,response_for=respond) as (url,events):
            self.cfg["providers"]["sol"]["http_proxy"] = url
            verified(self.cfg,"sol")
            with (patch.object(io.ssl,"create_default_context",return_value=client),
                  patch.object(io,"secure_target",side_effect=AssertionError("no direct connection"))):
                pending = providers.submit(self.cfg,"text",INPUT,self.root,background_id="f"*32)
                answer = providers.poll_text(self.cfg,"sol",pending["task_id"],INPUT)
                self.assertEqual(answer["result"],{"ok":True})
        self.assertEqual([e[1] for e in events if e[0]=="application"],
                         [b"POST /v1/responses HTTP/1.1\r\n",b"GET /v1/responses/resp_saved_123 HTTP/1.1\r\n"])
        for bad in ("req_abc","resp_","resp_a?","resp_a/b","resp_../a","resp_%2F","resp_x#"):
            with self.subTest(identifier=bad),self.assertRaises(ValueError):
                io._proxy_destination("GET","https://api.openai.com/v1/responses/"+bad,
                                      {proxy.OFFICIAL},None,None)
