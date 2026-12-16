"""Real controller, local synthetic provider, SQLite across actual service restarts."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from renren import maintenance
from renren.errors import Problem
from renren.rules import board
from renren.rules.contract import ask, mark
from renren.storage import find
from renren.studio import BOARD_FUSE, BOARD_LIMIT, BOARD_STALLED, limit
from test_board_repair import request, response, synthetic
import test_confirmed_capabilities as confirmed
import test_production_recovery as recovery
from test_providers_contract import endpoint


def corrections(n):
    value = synthetic()
    for key in ("description","camera","subject","cue","response","sound","cut","blocking","question")[:n]:
        value["shots"][0][key] = ""
    return value


def review(*indexes):
    def answer(headers, body):
        _, msg = confirmed.respond(headers,body)
        payload = msg["output"][0]["content"][0]
        result = json.loads(payload["text"])
        for i in indexes:
            result["findings"][i].update(verdict="wrong",correction="明确需要修订的位置")
        return response(result)
    return answer


class Planning(unittest.TestCase):
    setUp = recovery.Recovery.setUp
    restart = recovery.Recovery.restart
    context = recovery.Recovery.context
    records = recovery.Recovery.records
    blocked = recovery.Recovery.blocked

    def prepare(self):
        ctx, estimate = self.context()
        return board.prepare(ctx,estimate,"9:16")

    def grant(self):
        with self.studio.store.tx() as db:
            maintenance.operate(db,SimpleNamespace(command="grant",work=self.wid,
                                node="screenplay",count=1,reason="仅补一次"))
        self.studio.action(self.wid,"resume")

    def test_fewer_proven_local_faults_can_earn_fourth_submission(self):
        with endpoint([response(corrections(n)) for n in (3,2,1,0)]+[confirmed.respond]) as sent:
            self.prepare()
        self.assertEqual(len(sent),5)
        self.assertEqual(len(self.records()),4)
        self.assertEqual(len(self.records("board:review")),1)
        versions = [r["version"] for r in self.records()]
        self.assertEqual([request(msg)["repair_of"] for msg in sent[1:4]],versions[:-1])
        self.restart()
        with endpoint([]) as replay:
            self.prepare()
        self.assertFalse(replay)
        self.assertEqual(len(self.records()),4)

    def test_new_review_only_after_progress_and_new_content(self):
        replies = []
        for i in range(4):
            value = synthetic()
            value["shots"][0]["description"] += f"；第{i}个雨点"
            replies.extend([response(value),review(*range(3-i))])
        with endpoint(replies) as sent:
            self.prepare()
        self.assertEqual(len(sent),8)
        self.assertEqual(len(self.records("board:review")),4)
        self.assertEqual(len(self.records()),4)

    def test_repeated_board_rejected_before_redundant_review(self):
        same = response(synthetic())
        cosmetic = synthetic()
        for shot in cosmetic["shots"]:
            shot.update(music="无配乐",risks=["movement","movement"])
        with endpoint([same,review(0),response(cosmetic)]) as sent,self.assertRaises(Problem) as problem:
            self.prepare()
        self.assertEqual(problem.exception.code,"stalled")
        self.assertEqual(len(sent),3)
        self.assertEqual(len(self.records("board:review")),1)
        self.restart()
        self.blocked("stalled")
        with self.studio.store.tx() as db:
            maintenance._reevaluate(db,find(db,self.wid))
            self.assertEqual(find(db,self.wid)["block"],"stalled")
        self.grant()
        with endpoint([same]) as sent,self.assertRaises(Problem) as problem:
            self.prepare()
        self.assertEqual((problem.exception.code,len(sent)),("stalled",1))
        self.blocked("stalled")

    def test_returning_to_an_older_rejected_draft_stops_before_review(self):
        a, b = synthetic(), synthetic()
        b["shots"][0]["description"] += "，雨滴轻晃"
        with endpoint([response(a),review(0,1),response(b),review(0),response(a)]) as sent, \
                self.assertRaises(Problem) as raised:
            self.prepare()
        self.assertEqual((raised.exception.code,len(sent)),("stalled",5))
        self.assertEqual(len(self.records("board:review")),2)

    def test_review_to_local_regression_stops(self):
        with endpoint([response(synthetic()),review(0,1),response(corrections(1))]) as sent, self.assertRaises(Problem) as raised:
            self.prepare()
        self.assertEqual((raised.exception.code,len(sent)),("stalled",3))
        self.blocked("stalled")

    def test_value_and_wording_change_are_not_improvement_after_restart(self):
        bad, other = synthetic(), synthetic()
        bad["shots"][0]["cue_ms"] = 5000
        other["shots"][0]["cue_ms"] = 4000
        ctx, estimate = self.context()
        original = ctx.quality
        def stop(*args):
            original(*args)
            raise recovery.Crash()
        with endpoint([response(bad)]),patch.object(ctx,"quality",side_effect=stop),self.assertRaises(recovery.Crash):
            board.prepare(ctx,estimate,"9:16")
        self.restart()
        with endpoint([response(other)]) as sent, self.assertRaises(Problem) as raised:
            self.prepare()
        self.assertEqual((raised.exception.message,len(sent)),(BOARD_STALLED,1))
        self.assertEqual(len(self.records()),2)
        self.blocked("stalled")

    def test_fuse_never_becomes_default_target_or_unlimited_reset(self):
        queue = [response(corrections(i)) for i in range(BOARD_FUSE,0,-1)]
        with endpoint(queue) as sent,self.assertRaises(Problem) as raised:
            self.prepare()
        self.assertEqual((raised.exception.code,raised.exception.message),("budget",BOARD_LIMIT))
        self.assertEqual(len(sent),BOARD_FUSE)
        self.restart()
        self.blocked("budget")
        with self.studio.store.tx() as db:
            maintenance._reevaluate(db,find(db,self.wid))
            self.assertEqual(find(db,self.wid)["block"],"budget")
            self.assertEqual(limit(db,self.wid,"screenplay"),BOARD_FUSE)
            self.assertEqual(limit(db,self.wid,"shot:s001"),3)
            db.execute("SAVEPOINT other")
            db.execute("UPDATE works SET confirmed='other' WHERE id=?",(self.wid,))
            self.assertEqual(limit(db,self.wid,"screenplay"),3)
            db.execute("ROLLBACK TO other")
            db.execute("RELEASE other")
        self.grant()
        with endpoint([response(corrections(0)),confirmed.respond]) as sent:
            self.prepare()
        self.assertEqual(len(sent),2)
        self.assertEqual(len(self.records()),BOARD_FUSE+1)

    def legacy(self):
        """37deecd: lost receipt + replacement + repair, then an empty budget head."""
        ctx, estimate = self.context()
        ctx.progress("核对分镜",4)
        facts = dict(plan=estimate["plan"],style=estimate["style"],ratio="9:16")
        shape = dict(board.BOARD,shots=[dict(board.SHOT,first_frame=board.FIRST_FRAME)])
        def submit():
            return ask(ctx,"screenplay",board.STORY_DIRECTION+board.FIRST_FRAME_DIRECTION,facts,shape)
        candidate = synthetic()
        bad = synthetic()
        bad["shots"][0]["states"][0]["at_ms"] = 4000
        with endpoint([None,response(bad),response(candidate)]) as sent:
            for reason in ("状态与上一镜不衔接。","分镜缺少动作信息，或反应早于触发事件。"):
                submit()
                mark(ctx,"screenplay",issue="planning",reason=reason)
                facts["repair"] = reason
            with self.assertRaises(Problem) as raised:
                submit()
        self.assertEqual((raised.exception.code,len(sent)),("budget",3))
        self.assertEqual([r["state"] for r in self.records()],["unconfirmed","done","done"])
        old = self.records()[-1]["version"]
        with self.studio.store.tx(False) as db:
            self.assertIsNone(ctx._head(db,"screenplay")["result"])
        return old

    def test_old_empty_budget_head_click_rechecks_without_new_draft_or_edit(self):
        old = self.legacy()
        before = self.records()
        with endpoint([confirmed.respond]) as sent,patch("renren.media.preflight"):
            self.restart()
            self.restart()
            self.assertIn("resume",self.studio.list_works()["items"][0]["actions"])
            with self.studio._lease(self.wid) as root:
                self.studio._run(self.wid,root)
                self.assertFalse(sent)
                self.studio.action(self.wid,"resume")
                self.studio._run(self.wid,root)
        self.assertEqual(len(sent),1)
        self.assertEqual(request(sent[0])["data"]["board"]["shots"][1]["music"],"无配乐")
        self.assertEqual(before,self.records())
        self.assertEqual(len(self.records("board:review")),1)
        with self.studio.store.tx(False) as db:
            oldrow = db.execute("SELECT * FROM versions WHERE id=?",(old,)).fetchone()
            self.assertEqual(oldrow["status"],"failed")
            self.assertEqual(json.loads(oldrow["result"]),synthetic())
            self.assertEqual(find(db,self.wid)["block"],"provider_capability")
        ctx,_ = self.context()
        with self.studio.store.tx(False) as db:
            promoted = ctx._head(db,"screenplay")
            self.assertEqual(promoted["status"],"passed")
            self.assertEqual(json.loads(promoted["inputs"])["origin"],old)
            review_deps = json.loads(ctx._head(db,"board:review")["deps"])
            self.assertEqual(review_deps,{"screenplay":promoted["id"]})

    def test_old_recheck_is_not_approval_and_repairs_are_billed_separately(self):
        self.legacy()
        self.restart()
        self.studio.action(self.wid,"resume")
        revised = synthetic()
        revised["shots"][1]["description"] += "，余波渐止"
        with endpoint([review(0),response(revised),confirmed.respond]) as sent:
            self.prepare()
        self.assertEqual(len(sent),3)
        self.assertEqual(request(sent[1])["previous_board"],synthetic())
        self.assertEqual(len(self.records()),4)
        self.assertEqual(len(self.records("board:review")),2)
        self.assertEqual(self.context()[0].node("screenplay")["status"],"passed")

    def test_mismatched_old_records_and_unresolved_requests_do_not_unlock(self):
        old = self.legacy()
        ctx,_ = self.context()
        with self.studio.store.tx() as db:
            w = find(db,self.wid)
            self.assertTrue(ctx._legacy_screenplay(db,w))
            for sql in ("UPDATE versions SET confirmed='other' WHERE id=?",
                        "UPDATE versions SET scope='trial' WHERE id=?",
                        "UPDATE versions SET identity='other' WHERE id=?",
                        "UPDATE attempts SET route='astra' WHERE version=?",
                        "UPDATE attempts SET state='pending' WHERE version=?",
                        "UPDATE attempts SET counted=0 WHERE version=?",
                        "DELETE FROM inspections WHERE version=?"):
                with self.subTest(sql=sql):
                    db.execute("SAVEPOINT bad")
                    db.execute(sql,(old,))
                    self.assertFalse(ctx._legacy_screenplay(db,w))
                    db.execute("ROLLBACK TO bad")
                    db.execute("RELEASE bad")
        self.studio.config["providers"]["sol"]["account_label"]="different"
        self.restart()
        self.blocked("budget")

    def test_earned_repair_is_history_not_free_timing_retries(self):
        with endpoint([response(corrections(n)) for n in (3,2,1,0)]+[confirmed.respond]):
            self.prepare()
        self.assertEqual(len(self.records()),4)
        for round_number in (1,2):
            ctx,_ = self.context()
            mark(ctx,"screenplay",issue="timing",reason="预演仍需调整镜头",
                 interval=[round_number*100,round_number*100+100])
            with endpoint([]) as sent,self.assertRaises(Problem) as blocked:
                self.prepare()
            self.assertEqual((blocked.exception.code,len(sent)),("budget",0))
            self.blocked("budget")
            if round_number==1:
                self.grant()
                revised = synthetic()
                revised["shots"][0]["description"] += "，缓慢落在水里"
                with endpoint([response(revised),confirmed.respond]) as authorized:
                    self.prepare()
                self.assertEqual(len(authorized),2)
                self.assertEqual(len(self.records()),5)

    def check_granted_timing_stop(self, response_after_grant, rejected_at_review):
        with endpoint([response(corrections(n)) for n in (3,2,1,0)]+[confirmed.respond]):
            self.prepare()
        ctx,_ = self.context()
        mark(ctx,"screenplay",issue="timing",reason="预演需调整动作时间",interval=[100,200])
        with endpoint([]),self.assertRaises(Problem) as denied:
            self.prepare()
        self.assertEqual(denied.exception.code,"budget")
        self.grant()
        self.restart()
        with endpoint(response_after_grant) as sent,self.assertRaises(Problem) as denied:
            self.prepare()
        self.assertEqual((denied.exception.code,len(sent)),("budget",2 if rejected_at_review else 1))
        self.assertEqual(len(self.records()),5)
        self.assertEqual(len(self.records("board:review")),2 if rejected_at_review else 1)
        self.restart()
        self.blocked("budget")
        with self.studio.store.tx() as db:
            maintenance._reevaluate(db,find(db,self.wid))
            self.assertEqual(find(db,self.wid)["block"],"budget")
            self.assertEqual(limit(db,self.wid,"screenplay"),5)
        with endpoint([]) as replay,self.assertRaises(Problem):
            self.studio.action(self.wid,"resume")
            self.prepare()
        self.assertFalse(replay)

    def test_one_late_grant_does_not_renew_after_local_failure(self):
        self.check_granted_timing_stop([response(corrections(1))],False)

    def test_one_late_grant_does_not_renew_after_review_rejection(self):
        revised = synthetic()
        revised["shots"][0]["description"] += "，雨滴落入水中"
        self.check_granted_timing_stop([response(revised),review(0)],True)
