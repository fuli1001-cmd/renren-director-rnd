"""Old and new storyboard audit requests run against a local fixture, never a supplier."""
import unittest
from unittest.mock import patch
from hashlib import sha256
import json

from renren.errors import Problem
from renren.rules import board
from renren.studio import Studio
from renren.storage import find
import test_confirmed_capabilities as confirmed
from test_board_repair import response, synthetic, request
from test_providers_contract import endpoint


def instructions(call):
    return json.loads(call[3])["instructions"]


def answer(checks, *, verdict="supported", at=0):
    return response({"findings":[{"check":check,"verdict":verdict,"at_ms":at,
        "answer":"有明确对应","observation":"s001 的人物动作与故事第一段一致",
        "correction":""} for check in checks]})


def missing(headers, body):
    data = json.loads(json.loads(body)["input"][0]["content"][0]["text"])
    return answer(data["checks"], verdict="missing")


def planning_reviewer(headers, body):
    req = json.loads(body)
    data = json.loads(req["input"][0]["content"][0]["text"])
    correct = ("开拍前的独立分镜审核" in req["instructions"]
               and "data.film" in req["instructions"] and "data.board" in req["instructions"]
               and "不得把没有这些素材判为 missing" in req["instructions"]
               and data["observed_times_ms"]==[]
               and data["data"]["film"]["plan"]["text"]=="雨落。雨停。"
               and data["data"]["board"]["shots"][0]["id"]=="s001")
    return answer(data["checks"], verdict="supported" if correct else "missing")


class StoryboardEvidence(unittest.TestCase):
    setUp = confirmed.Capabilities.setUp
    context = confirmed.Capabilities.context

    def restart(self):
        self.studio.close()
        self.studio = Studio(self.root,self.studio.config)
        self.addCleanup(self.studio.close)
        with patch.object(self.studio,"_worker",return_value=None):
            self.studio.start()

    def review_records(self):
        with self.studio.store.tx(False) as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM attempts WHERE node='board:review' ORDER BY stamp")]

    def test_old_missing_same_card_reviewed_with_text_no_new_screenplay(self):
        ctx, estimate = self.context()
        with endpoint([response(synthetic()), missing]) as old, patch.object(
                board,"STORYBOARD_REVIEW",board.MEDIA_REVIEW), self.assertRaises(Problem) as failure:
            board.prepare(ctx,estimate,"9:16")
        self.assertEqual(failure.exception.code,"missing_review")
        initial = self.review_records()
        self.assertEqual(len(initial),1)
        self.assertEqual(ctx.node("board:review")["status"],"done")
        self.assertEqual(ctx.node("screenplay")["status"],"done")
        self.assertIsNone(ctx.node("plan:s001"))
        self.studio._failure(self.wid,failure.exception)
        self.restart()
        self.studio.action(self.wid,"resume")
        with endpoint([planning_reviewer]) as new, patch("renren.media.preflight"):
            with self.studio._lease(self.wid) as root:
                self.studio._run(self.wid,root)
        self.assertEqual(len(new),1)
        previously = request(old[1])
        previously["data"]["film"] = board.review_film(previously["data"]["film"])
        self.assertEqual(request(new[0]),previously)
        self.assertNotEqual(instructions(new[0]),instructions(old[1]))
        attempts = self.review_records()
        self.assertEqual(attempts[0],initial[0])
        self.assertEqual(len(attempts),2)
        self.assertNotEqual(attempts[0]["version"],attempts[1]["version"])
        with self.studio.store.tx(False) as db:
            w = find(db,self.wid)
            self.assertEqual(w["phase"],"making:检查参考与制作条件")
            self.assertEqual(w["block"],"provider_capability")
            statuses = {row["node"]:row["status"] for row in db.execute(
                "SELECT h.node,v.status FROM heads h JOIN versions v ON h.version=v.id WHERE h.work=?",
                (self.wid,))}
        self.assertEqual(statuses["board:review"],"passed")
        self.assertEqual(statuses["screenplay"],"passed")

    def test_already_accepted_old_review_has_no_post(self):
        ctx, estimate = self.context()
        with endpoint([response(synthetic()),confirmed.respond]), patch.object(
                board,"STORYBOARD_REVIEW",board.MEDIA_REVIEW):
            initial = board.prepare(ctx,estimate,"9:16")
        with endpoint([]) as calls:
            self.assertEqual(board.prepare(ctx,estimate,"9:16"),initial)
        self.assertEqual(calls,[])

    def test_accepted_inflight_legacy_review_is_polled_not_resubmitted(self):
        ctx, estimate = self.context()
        task = "resp_legacy_review"
        with endpoint([response(synthetic()),(200,{"id":task,"status":"queued"})]) as old, patch.object(
                board,"STORYBOARD_REVIEW",board.MEDIA_REVIEW), patch.object(
                ctx,"_poll",side_effect=InterruptedError), self.assertRaises(InterruptedError):
            board.prepare(ctx,estimate,"9:16")
        self.restart()
        _, receipt = answer(request(old[-1])["checks"])
        with endpoint([(200,dict(receipt,id=task))]) as calls, patch("renren.media.preflight"):
            with self.studio._lease(self.wid) as root:
                self.studio._run(self.wid,root)
        self.assertEqual([(r[0],r[1]) for r in calls],[("GET","/v1/responses/"+task)])
        with self.studio.store.tx(False) as db:
            statuses = {row["node"]:row["status"] for row in db.execute(
                "SELECT h.node,v.status FROM heads h JOIN versions v ON h.version=v.id WHERE h.work=?",
                (self.wid,))}
        self.assertEqual(statuses["board:review"],"passed")
        self.assertEqual(statuses["screenplay"],"passed")

    def test_valid_legacy_rejection_is_not_mistaken_for_approval(self):
        ctx, estimate = self.context()
        def reject(headers, body):
            status, resp = confirmed.respond(headers,body)
            output = resp["output"][0]["content"][0]
            review = json.loads(output["text"])
            review["findings"][0].update(verdict="wrong",correction="补足雨停的表演细节")
            return response(review)
        with endpoint([response(synthetic()),reject]) as old, patch.object(
                board,"STORYBOARD_REVIEW",board.MEDIA_REVIEW), patch.object(
                board,"mark", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            board.prepare(ctx,estimate,"9:16")
        self.assertEqual(ctx.node("board:review")["status"],"done")
        revised = synthetic()
        revised["shots"][1]["description"] += "，最后一滴雨从松枝落下"
        with endpoint([response(revised),planning_reviewer]) as calls:
            board.prepare(ctx,estimate,"9:16")
        self.assertEqual(len(calls),2)
        self.assertIn("补足雨停的表演细节",request(calls[0])["repair"])
        self.assertEqual(len(self.review_records()),2)
        self.assertEqual(len(old),2)

    def test_missing_story_or_shot_evidence_does_not_pass(self):
        ctx, estimate = self.context()
        with endpoint([response(synthetic()),missing]), self.assertRaisesRegex(
                Problem, "尚未开始制作素材.*原意、对白和结尾留白") as failure:
            board.prepare(ctx,estimate,"9:16")
        self.assertEqual(failure.exception.code,"missing_review")
        self.assertEqual(ctx.node("board:review")["status"],"done")
        self.assertIsNone(ctx.node("plan:s001"))

    def test_prompt_change_does_not_increase_allowance(self):
        ctx, estimate = self.context()
        for i in range(3):
            with patch.object(board,"STORYBOARD_REVIEW",board.MEDIA_REVIEW+str(i)), endpoint(
                    [response(synthetic()),missing] if i==0 else [missing]), self.assertRaises(Problem):
                board.prepare(ctx,estimate,"9:16")
        with endpoint([]) as calls, self.assertRaises(Problem) as failure:
            board.prepare(ctx,estimate,"9:16")
        self.assertEqual(failure.exception.code,"budget")
        self.assertEqual(calls,[])
        self.assertEqual(len(self.review_records()),3)
        with self.studio.store.tx(False) as db:
            self.assertEqual(find(db,self.wid)["block"],"budget")

    def test_media_keeps_existing_prompt_and_missing_blocks(self):
        self.assertEqual(sha256(board.MEDIA_REVIEW.encode()).hexdigest(), "36b52c7e9ba020e0ef27fcd91c932583479ad9f8320e56665500c3cf5ffa57a5")
        _, fixture = answer(["画面动作"],verdict="missing")
        result = json.loads(fixture["output"][0]["content"][0]["text"])
        with patch.object(board, "ask", return_value=result) as ask:
            with self.assertRaisesRegex(Problem,"实际素材"):
                board.inspect(object(),"shot:review",{"subject":"遮挡"},["画面动作"],
                              images=["frame.png"],times=[100])
        self.assertEqual(ask.call_args.args[2],board.MEDIA_REVIEW)
        self.assertEqual(ask.call_args.kwargs["images"],["frame.png"])
        self.assertEqual(ask.call_args.args[3]["observed_times_ms"],[100])
