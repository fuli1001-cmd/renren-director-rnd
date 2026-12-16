"""Estimate is advisory. Specific issue transitions and the legacy one-shot are bounded."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from renren import maintenance
from renren.errors import Problem
from renren.rules import board
from renren.storage import find
from test_board_repair import response, synthetic, request
import test_production_recovery as recovery
from test_providers_contract import endpoint


def variant(ms):
    value = synthetic()
    value["shots"][1]["states"] = [
        dict(asset="林地",field="雨滴",before="停在枝头",after="下落",cause="雨滴脱离",at_ms=ms),
        dict(asset="林地",field="雨滴",before="下落",after="入水",cause="落入水面",at_ms=1000),
    ]
    return value


def review(reject=None):
    def send(headers, body):
        req = json.loads(body)
        data = json.loads(req["input"][0]["content"][0]["text"])
        results = [{"check":key,"verdict":"wrong" if key==reject else "supported","at_ms":0,
                    "answer":"已审核","observation":"相关时序已和 s002 核对",
                    "correction":"校对镜内时点" if key==reject else ""} for key in data["checks"]]
        return response({"findings":results})
    return send


class TimingReview(unittest.TestCase):
    setUp = recovery.Recovery.setUp
    restart = recovery.Recovery.restart
    context = recovery.Recovery.context
    records = recovery.Recovery.records
    blocked = recovery.Recovery.blocked

    def prepare(self):
        ctx,estimate = self.context()
        ctx.progress("核对分镜",4)
        return board.prepare(ctx,estimate,"9:16")

    def legacy(self):
        old_checks = board.storyboard_checks
        checks = lambda value,**_: old_checks(value,legacy=True)
        def missing(headers,body):
            status,item = review()(headers,body)
            output=item["output"][0]["content"][0]
            findings=json.loads(output["text"])
            findings["findings"][0]["verdict"] = "missing"
            return response(findings)
        with patch.object(board,"storyboard_checks",checks), patch.object(
                board,"STORYBOARD_REVIEW",board.MEDIA_REVIEW), endpoint(
                    [None,response(variant(500)),missing]), self.assertRaises(Problem) as first:
            self.prepare()
        self.assertEqual(first.exception.code,"missing_review")
        with patch.object(board,"storyboard_checks",checks), patch.object(
                board,"STORYBOARD_REVIEW",board.STORYBOARD_REVIEW_V1), endpoint(
                    [review(board.TIMING_V1),response(variant(870)),review(board.TIMING_V1)]) as old, \
                self.assertRaises(Problem) as failure:
            self.prepare()
        self.assertEqual(failure.exception.code,"stalled")
        self.assertEqual(len(old),3)
        self.assertEqual(len(self.records("board:review")),3)
        self.assertEqual(self.records()[0]["state"],"unconfirmed")

    def test_different_issue_is_not_called_same_defect_or_paid_automatically(self):
        physical,_,pacing = board.TIMING_CHECKS
        with endpoint([response(variant(500)),review(physical),response(variant(870)),review(pacing)]) as calls, \
                self.assertRaises(Problem) as failure:
            self.prepare()
        self.assertEqual(len(calls),4)
        self.assertEqual(failure.exception.code,"stalled")
        self.assertIn("发现了其他问题",failure.exception.message)
        plan = request(calls[1])["data"]["film"]["plan"]
        self.assertIn("text",plan)
        self.assertNotIn("duration_ms",plan)
        self.assertIn("turn",plan["beats"][0])
        for field in ("start_ms","duration_ms","action_ms","pause_ms","speech_ms","overlap_ms"):
            self.assertNotIn(field,plan["beats"][0])

    def test_relabeling_without_timing_change_is_not_progress(self):
        a,b = variant(500),variant(500)
        b["shots"][0]["description"] += "，换一种说法"
        physical,_,pacing = board.TIMING_CHECKS
        with endpoint([response(a),review(physical),response(b),review(pacing)]) as calls, \
                self.assertRaises(Problem) as failure:
            self.prepare()
        self.assertEqual((failure.exception.code,len(calls)),("stalled",4))

    def test_failed_rule_return_even_in_smaller_set_stops(self):
        physical,speech,pacing = board.TIMING_CHECKS
        initial = dict(findings=[physical,speech,pacing])
        self.assertTrue(board.review_progress(initial,dict(findings=[speech,pacing])))
        self.assertFalse(board.review_progress(
            dict(findings=[speech,pacing],retired=[physical]),dict(findings=[physical])))
        self.assertFalse(board.review_progress(
            dict(findings=[physical]),dict(findings=[speech])))

    def test_original_stalled_card_one_audit_no_media_then_pause(self):
        self.legacy()
        before = self.records()
        old_audits = self.records("board:review")
        self.restart()
        self.restart()
        with endpoint([review()]) as calls, patch("renren.media.preflight"), self.studio._lease(self.wid) as root:
            self.studio._run(self.wid,root)
            self.assertEqual(calls,[])
            self.studio.action(self.wid,"resume")
            self.studio._run(self.wid,root)
        self.assertEqual(len(calls),1)
        self.assertEqual(before,self.records())
        self.assertEqual(self.records("board:review")[:-1],old_audits)
        self.assertEqual(request(calls[0])["data"]["board"]["shots"][1]["states"][0]["at_ms"],870)
        with self.studio.store.tx(False) as db:
            self.assertEqual(find(db,self.wid)["block"],"board_timing_verified")
        self.restart()
        with endpoint([]) as next_calls, patch("renren.media.preflight"), self.studio._lease(self.wid) as root:
            self.studio.action(self.wid,"resume")
            self.studio._run(self.wid,root)
        self.assertFalse(next_calls)
        with self.studio.store.tx(False) as db:
            self.assertEqual(find(db,self.wid)["phase"],"making:检查参考与制作条件")

    def test_recovery_wrong_stays_stalled_no_new_screenplay_allowance(self):
        self.legacy()
        before = self.records()
        self.restart()
        self.studio.action(self.wid,"resume")
        with endpoint([review(board.TIMING_CHECKS[0])]) as calls,self.assertRaises(Problem) as failure:
            self.prepare()
        self.assertEqual(failure.exception.code,"stalled")
        self.assertEqual(len(calls),1)
        self.assertEqual(self.records(),before)
        self.restart()
        self.blocked("stalled")

    def test_recovery_unknown_cannot_supplement(self):
        self.legacy()
        self.restart()
        self.studio.action(self.wid,"resume")
        with endpoint([None]) as calls,self.assertRaises(Problem) as failure:
            self.prepare()
        self.assertEqual(failure.exception.code,"unknown")
        self.assertEqual(len(calls),1)
        self.restart()
        self.blocked("unknown")

    def test_failed_rescue_cannot_use_old_review_grant_to_send_again(self):
        self.legacy()
        with self.studio.store.tx() as db:
            maintenance.operate(db,SimpleNamespace(command="grant",work=self.wid,
                node="board:review",count=2,reason="测试历史人工额度"))
        self.restart()
        self.studio.action(self.wid,"resume")
        with endpoint([(400,{})]) as calls,patch("renren.media.preflight"),self.studio._lease(self.wid) as root:
            self.studio._run(self.wid,root)
        self.assertEqual(len(calls),1)
        self.restart()
        self.studio.action(self.wid,"resume")
        with endpoint([]) as replay,patch("renren.media.preflight"),self.studio._lease(self.wid) as root:
            self.studio._run(self.wid,root)
        self.assertEqual(replay,[])
        self.blocked("stalled")

    def test_legacy_recovery_needs_both_verified_reviews(self):
        self.legacy()
        with self.studio.store.tx() as db:
            db.execute("""UPDATE attempts SET request=NULL,task=NULL WHERE id=(
                          SELECT id FROM attempts WHERE work=? AND node='board:review'
                          ORDER BY stamp DESC LIMIT 1)""",(self.wid,))
        self.restart()
        self.blocked("stalled")

    def test_legacy_recovery_rejects_unchanged_physical_evidence(self):
        old_variant = variant
        def cosmetic(ms):
            value = old_variant(500)
            value["shots"][0]["description"] += f"，文字修订{ms}"
            return value
        with patch(__name__+".variant",side_effect=cosmetic):
            self.legacy()
        self.restart()
        self.blocked("stalled")

    def test_bad_upgrade_binding_never_uses_normal_allowance(self):
        self.legacy()
        with self.studio.store.tx() as db:
            maintenance.operate(db,SimpleNamespace(command="grant",work=self.wid,
                node="board:review",count=2,reason="测试历史人工额度"))
        self.restart()
        self.studio.action(self.wid,"resume")
        with self.studio.store.tx() as db:
            db.execute("UPDATE events SET data='{}' WHERE work=? AND kind='board_timing_recheck'",(self.wid,))
        with endpoint([]) as calls,self.assertRaises(Problem) as failure:
            self.prepare()
        self.assertEqual(failure.exception.code,"unresolved")
        self.assertFalse(calls)
