"""Offline checks: synthetic storyboard, real Studio and local test-only HTTP transport."""
from copy import deepcopy
import json
import unittest

from renren.errors import Problem
from renren.rules import board
from renren.rules.contract import validate
import test_confirmed_capabilities as confirmed
from test_director import reference_board
from test_providers_contract import endpoint


PLAN = {"plan":{"beats":[{"index":1, "lines":[]}, {"index":2, "lines":[]}]}}


def response(data):
    return 200, {"status":"completed", "output":[{"type":"message", "content":[
        {"type":"output_text", "text":json.dumps(data)}]}]}


def request(http):
    return json.loads(json.loads(http[3])["input"][0]["content"][0]["text"])


def synthetic():
    value = reference_board()
    for shot in value["shots"]:
        shot.update(first_frame={"asset":"林地", "view":"全景"}, music="")
    return value


class BoardDiagnostics(unittest.TestCase):
    def test_empty_music_only(self):
        value = reference_board()
        first, second = value["shots"]
        first.update(music=" \t", sound="雨声")
        second.update(music="轻钢琴")
        board.validate_board(value, PLAN)
        self.assertEqual((first["music"], second["music"]), ("无配乐", "轻钢琴"))
        self.assertEqual((first["sound"], first["audio"]), ("雨声", False))
        for field in ("sound", "description", "response"):
            with self.subTest(field=field), self.assertRaisesRegex(Problem, "第2镜 "+field):
                bad = reference_board()
                bad["shots"][1][field] = " "
                board.validate_board(bad, PLAN)
        for invalid in (None, 42):
            bad = reference_board()
            bad["shots"][1]["music"] = invalid
            self.assertFalse(validate(bad, board.BOARD))
        del bad["shots"][1]["music"]
        self.assertFalse(validate(bad, board.BOARD))

    def test_end_is_exclusive_and_preserves_unsorted_state_indexes(self):
        value = reference_board()
        shot = value["shots"][0]
        shot["states"][0]["at_ms"] = 4000
        shot["states"].append(dict(shot["states"][0], field="亮度", at_ms=0))
        with self.assertRaises(board.BoardIssues) as issue:
            board.validate_board(deepcopy(value), PLAN)
        self.assertEqual(issue.exception.findings, ["shots[0].states[0].at_ms:range"])
        self.assertIn("第1镜 states[0].at_ms=4000", issue.exception.message)
        self.assertIn("3999", issue.exception.message)
        self.assertNotIn("不衔接", issue.exception.message)
        shot["states"][0]["at_ms"] = 3999
        shot.update(cue_ms=3999, reaction_ms=3999)
        board.validate_board(value, PLAN)

    def test_report_multiple_faults_with_stable_ids(self):
        value = reference_board()
        value["shots"][0].update(cue_ms=-1, reaction_ms=4000)
        value["shots"][1].update(cue_ms=600, reaction_ms=500, states=[
            dict(value["shots"][0]["states"][0], before="干")])
        with self.assertRaises(board.BoardIssues) as issue:
            board.validate_board(value, PLAN)
        self.assertEqual(issue.exception.findings, ["shots[0].cue_ms:range",
                         "shots[0].reaction_ms:range", "shots[1].reaction_ms:order",
                         "shots[1].states[0].before:continuity"])
        self.assertIn("第2镜 reaction_ms=500 早于 cue_ms=600", issue.exception.message)
        self.assertIn("s001", issue.exception.message)


class ProductionBoard(unittest.TestCase):
    setUp = confirmed.Capabilities.setUp
    context = confirmed.Capabilities.context

    def test_targeted_timing_repair_then_independent_review(self):
        ctx, estimate = self.context()
        bad = synthetic()
        bad["shots"][0]["states"][0]["at_ms"] = 4000
        good = synthetic()
        good["shots"][0]["states"][0]["at_ms"] = 3999
        with endpoint([response(bad), response(good), confirmed.respond]) as calls:
            result = board.prepare(ctx, estimate, "9:16")
        self.assertEqual(len(calls), 3)
        self.assertIn("duration_ms - 1", json.loads(calls[0][3])["instructions"])
        repair = request(calls[1])
        self.assertEqual(repair["previous_board"], bad)
        self.assertEqual(repair["only_fields"], [[0,"states",0,"at_ms"]])
        self.assertIn("at_ms=4000", repair["repair"])
        self.assertIn("3999", repair["repair"])
        self.assertEqual(request(calls[2])["data"], {"film":request(calls[0]), "board":result})
        self.assertEqual([s["music"] for s in result["shots"]], ["无配乐"]*2)
        self.assertEqual(ctx.node("screenplay")["result"], good)
        self.assertEqual(ctx.node("board:review")["status"], "passed")
        self.assertEqual(ctx.node("board:review")["deps"]["screenplay"],
                         ctx.node("screenplay")["version"])
        with endpoint([]) as replay:
            self.assertEqual(board.prepare(ctx, estimate, "9:16"), result)
        self.assertEqual(replay, [])

    def test_local_fix_cannot_change_sibling(self):
        ctx, estimate = self.context()
        bad = synthetic()
        bad["shots"][0]["reaction_ms"] = -5
        drift = synthetic()
        drift["shots"][1]["description"] = "山中突然起雾"
        with endpoint([response(bad), response(drift)]) as calls, self.assertRaises(Problem) as exc:
            board.prepare(ctx, estimate, "9:16")
        self.assertEqual(exc.exception.code, "repair_scope")
        self.assertEqual(len(calls), 2)
        self.assertIsNone(ctx.node("board:review"))
        self.assertIsNone(ctx.node("plan:s001"))

    def test_reviewer_rejection_still_requires_new_review(self):
        ctx, estimate = self.context()
        def reject(headers, body):
            _, msg = confirmed.respond(headers, body)
            finding = msg["output"][0]["content"][0]
            review = json.loads(finding["text"])
            review["findings"][2].update(verdict="wrong", correction="须说明雨停后的余波")
            finding["text"] = json.dumps(review)
            return 200, msg
        revised = synthetic()
        revised["shots"][1]["description"] += "，最后一圈水纹渐渐消失"
        with endpoint([response(synthetic()),reject,response(revised),confirmed.respond]) as calls:
            board.prepare(ctx, estimate, "9:16")
        self.assertEqual(len(calls), 4)
        self.assertIn("雨停后的余波", request(calls[2])["repair"])
        self.assertEqual(request(calls[2])["previous_board"], synthetic())
        self.assertEqual(request(calls[3])["data"]["film"], request(calls[0]))
        self.assertEqual(ctx.node("screenplay")["status"], "passed")
