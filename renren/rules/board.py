"""Story-to-shot grammar and local checks. IDs from models never become file names."""
from __future__ import annotations
from collections import defaultdict
from copy import deepcopy
import json
from ..director import _plain, _speech_time
from ..errors import Problem
from ..storage import digest
from .contract import ask, encoded, local, mark, request_payload, validate

USE = {"asset": str, "view": str, "fixed": str, "variable": str}
FIRST_FRAME = {"asset": str, "view": str}
STATE = {"asset": str, "field": str, "before": str, "after": str, "cause": str, "at_ms": int}
LINE = {"speaker": str, "listener": str, "text": str, "source": str, "visible": bool,
        "start_ms": int, "end_ms": int, "delivery": ("native", "narration")}
CARD = {"name": str, "kind": ("character", "place", "prop"), "identity": str,
        "voice": str, "views": [{"view": str, "details": str}]}
SHOT = {"beat": int, "scene": str, "description": str, "subject": str, "duration_ms": int,
        "camera": str, "blocking": str, "cut": str, "sound": str, "music": str,
        "on_screen": [str], "lines": [LINE], "uses": [USE], "states": [STATE],
        "clues": [{"value": str, "means": str, "start_ms": int, "end_ms": int,
                   "area": ("top","bottom","center")}],
        "question": str, "cue": str, "cue_ms": int, "response": str, "reaction_ms": int,
        "risks": [("dialogue", "blocking", "identity", "reveal", "movement", "text", "silence")],
        "audio": bool, "sound_essential": bool}
BOARD = {"viewpoint": str, "reveal": str, "rhythm": str, "palette": str,
         "soundscape": str, "assets": [CARD], "scenes": [
            {"name": str, "place": str, "want": str, "resistance": str, "action": str,
             "change": str, "map": str}], "shots": [SHOT],
         "beds": [{"kind": ("sfx", "music"), "tags": [str], "from_beat": int, "to_beat": int}]}
STORY_DIRECTION = """
你是分镜导演。忠于已确认故事和最后画面，不虚构解释或补写关键事件。全片锁定视角、何时看懂、节奏、
风格色光与声音。每场写清谁想从谁得到什么、阻力、行动、局面变化；map 用简图文字标明地标、视线、
起点→交接→终点。按给定画幅构图，反打或重返场景保持轴线和地标。
每段 beat 从1起，一个或多个连续镜头，单镜整秒，duration_ms 为4000～15000，尽量守住各段时长。
每镜只拍一件重要变化，description 写明起初、触发、可见表演、动作结果；camera 写景别机位必要运镜，
blocking 写入画、朝向、持物与视线；cut 写剪点、下镜接续和必要停顿。写出能核对观众理解的具体问题
question；cue_ms 和 reaction_ms 是镜内触发与反应时点，跨镜触发写入 cue 且时点写0，反应不能抢先。
lines 原话逐字照用原有先后，留出自然语速和必要停顿；不把潜台词说出来，区分画中人、听者、声源、
可见口部及说话者。对白、正常画外声用 native；独立旁白确有需要才用 narration，不能替代可见对白。
sound_essential 标记是否有推动剧情的特定音效或配乐（不含对白）。正常 audio=true，同步中文原声、动作和环境声；明确无声才为 false。可选音乐留白，不得因缺少可选配乐依赖外部素材；只在确需已审外加素材时填 beds，
指定情绪或动作标签，声画原生不叠加。剧情文字写明正确值、原意、出现时段和画面区域。
角色、场景、道具使用唯一 name。身份含发型、服装、颜色、材质、配饰、轮廓和虚构音色策略；场景
identity 为稳定布局。views 仅列需要的视角图，先确定背面细节；正反面地图保持一致。每镜 uses
列真实需要的视角、约束、可变项，至少有场景，涵盖画中人。states 按资产+属性逐项记录初始和变化：
位置、行动、道具、灯光、湿度、服饰随事件延续；首次 before 为初态，之后须衔接前值，变化要有原因。
听者反应保留，允许有意留白、沉默或停格；不要套用固定结构。所有时间为镜内整数毫秒，未涉及列表为空。
"""
DIRECTION = STORY_DIRECTION + """没有配乐时 music 填“无配乐”（空白也按无配乐处理）。
0 <= cue_ms <= reaction_ms < duration_ms，0 <= states[].at_ms < duration_ms。
镜头结束前最后一个时点是 duration_ms - 1（如 5000 毫秒镜头最后时点为 4999），不能填 duration_ms。
如有 repair，基于 previous_board 仅修正指出的问题，其他内容逐项原样保留；若指定 only_fields，
只可改这些字段（路径从 shots 下一级开始，数组下标从 0 开始），不得增删或重排镜头。仍返回完整分镜，不要返回差异列表。
"""
GATE = {"findings":[{"check":str, "verdict":("supported","wrong","missing"), "at_ms":int,
                     "answer":str, "observation":str, "correction":str}]}
FIRST_FRAME_DIRECTION = """
只有需要真正从一张图显示的构图开始、而且该图恰好是本镜唯一需要的空间参考时，明确填写
first_frame 的 asset 和 view，二者须与唯一的 uses 一致。该镜不得有人物入镜，也不得舍弃任何独立的人物、
空间或道具参考来适配单图。不要在首帧图泄漏随后才出现的动作、状态或线索。所选 view 的 details
精确描述开场时的实际构图和初态（景别、朝向、时空和必要地标）。不适合就将 asset、view 同时留空，
保留完整 uses，不能将普通参考图或多张图当作首帧。仅应用为本作品绘制的虚构画面可经此途径发送。
"""


def temporary_first_frames(config):
    return (config.get("mode")=="live" and config.get("video_provider","apimart")=="apimart"
            and config.get("providers",{}).get("apimart",{}).get("temporary_image_upload") is True)


def first_frame_for(shot):
    value = shot.get("first_frame")
    return value if value and value["asset"] and value["view"] else None


def insist(condition, reason, code="storyboard"):
    if not condition:
        raise Problem(code, reason)


def index_unique(rows, field):
    table = {v[field]:v for v in rows}
    insist(table and len(table) == len(rows) and all(k.strip() for k in table),
           "分镜里有重名或未定义的场景、人物、道具或视角。")
    return table


MEDIA_REVIEW = ("独立质检，不得接受制作方自评。逐一回答 checks，check 原样返回检查名，不得合并。"
            "计划是核对依据而非实拍证明；有图时必须独立观察实图；按时码序列说明看到什么、何时发生，"
            "at_ms 只能取实际提供的时码（无时码填0）。仅有直接证据可写 supported，"
            "实质矛盾填 wrong 并提供最小修复建议，缺观测填 missing；不能假称听过音频。"
            "按本片风格和留白判断，动作可等效表达，反应不得抢在线索之前，不把遮挡、合法换装当作穿帮。")

STORYBOARD_REVIEW_V1 = (
    "这是开拍前的独立分镜审核，只审核拍摄计划，不验收成片，不接受制作方自评。"
    "输入 data.film 中的用户原故事（plan.text）、已确认情节、对白、结尾、风格和画幅，"
    "以及 data.board 中的镜头文字、状态、参考视角描述和计划时点，是本阶段的直接证据。"
    "不需成片画面、实拍音轨或已生成的参考图；不得把没有这些素材判为 missing，也不得声称已看过、听过或实测。"
    "逐一回答 checks，check 原样返回，不得合并。对每项判断，在 observation 指出相关故事内容、镜号或分镜字段与具体依据；"
    "此阶段没有实拍时码，at_ms 一律填 0，可在说明中引用计划时点。"
    "文字证据具体且满足规则填 supported；有矛盾填 wrong 并给出最小修正；"
    "缺少该项必需的故事或分镜信息、因此不能作判断时才填 missing，并说明缺什么。"
    "按原意与风格判断，保留有意留白；不要因为没解释用户有意留白的内容而拒绝。"
)


STORYBOARD_REVIEW = STORYBOARD_REVIEW_V1 + (
    "\n拍摄方案预估中的 action_ms、pause_ms、overlap_ms 是估时参考，不是单镜或单段的硬时刻。"
    "pause_ms=0 不等于不能短等；不要仅因镜内动作或停顿和估时不同而判错。"
    "分别判断动作及物理时序、对白语速、叙事停顿及全片时长，不把同一根因重复判在多个检查项。"
    "继续核对真实因果、可见动作、对白、结尾及可拍性；硬性的全片时长由程序按用户已确认的成片区间校验。"
)
TIMING_V1 = "时长、自然语速和必要停顿"
TIMING_CHECKS = ("动作与物理时序可拍性", "对白时长与自然语速", "叙事停顿与全片节奏")
FIRST_FRAME_CHECK = "显式首帧确实是画面开始，且没有放弃原本必需的人物、空间或道具参考"
BASE_CHECKS = ("原意、对白和结尾留白", "动机和信息揭晓次序", "逐镜动作、反应与剪点",
               "场景状态、轴线和交接", "参考视角和画幅可拍性")


def storyboard_checks(board, *, legacy=False):
    return [*BASE_CHECKS, *((TIMING_V1,) if legacy else TIMING_CHECKS),
            *([FIRST_FRAME_CHECK] if any(first_frame_for(s) for s in board["shots"]) else [])]


def review_film(film):
    # These are estimator internals, not user constraints or evidence of how
    # long an individual shot must be. Legacy requests retain their exact bytes.
    advisory = {"start_ms","duration_ms","action_ms","pause_ms","speech_ms","overlap_ms"}
    plan = {k:v for k,v in film["plan"].items() if k not in advisory}
    return dict(film, plan=dict(plan,beats=[{k:v for k,v in b.items() if k not in advisory}
                                          for b in plan["beats"]]))



def physical_timeline(board):
    return [(s["beat"],s["duration_ms"],s["cue_ms"],s["reaction_ms"],
             [v["at_ms"] for v in s["states"]]) for s in board["shots"]]


def review_progress(old, evidence):
    before, after = set(old["findings"]), set(evidence["findings"])
    return not (after & set(old.get("retired", ()))) and after < before


def review_answer_ok(item, checks, times):
    if not validate(item, GATE):
        return False
    answers = item["findings"]
    return (len(answers) == len(checks) and {a["check"] for a in answers} == set(checks)
            and all(a["at_ms"] in (times or (0,)) and a["answer"].strip() and
                    a["observation"].strip() and a["verdict"] != "missing" for a in answers))


def inspect(ctx, key, data, checks, *, deps=(), images=(), times=(), complex=False):
    """Each question requires its own answer tied to the evidence for this stage."""
    evidence = {"checks": checks, "observed_times_ms": list(times), "data": data}
    planning = key == "board:review"
    duty = STORYBOARD_REVIEW if planning else MEDIA_REVIEW
    if planning:
        insist(not images and not times, "分镜审核只接收拍摄计划。", "invalid_review")
        legacy = getattr(ctx, "reuse_legacy_board_review", None)
        if legacy:
            candidates = [(MEDIA_REVIEW, checks)]
            if checks == storyboard_checks(data["board"]):
                old_checks = storyboard_checks(data["board"], legacy=True)
                candidates.extend([(MEDIA_REVIEW, old_checks), (STORYBOARD_REVIEW_V1, old_checks)])
            for old_duty, old_checks in candidates:
                old_evidence = dict(evidence, checks=old_checks)
                if legacy(request_payload(old_duty,old_evidence,GATE,deps=deps,complex=complex)):
                    duty, evidence, checks = old_duty, old_evidence, old_checks
                    break
        if duty == STORYBOARD_REVIEW and duty not in (MEDIA_REVIEW,STORYBOARD_REVIEW_V1):
            evidence = dict(evidence,data=dict(data,film=review_film(data["film"])))
    item = ask(ctx, key, duty, evidence, GATE, deps=deps, images=images, complex=complex)
    answers = item["findings"]
    if not review_answer_ok(item, checks, times):
        if planning:
            missing = [check for check in checks if any(
                a["check"] == check and a["verdict"] == "missing" for a in answers)]
            detail = "需补足的检查项：" + "、".join(missing) + "。" if missing else ""
            raise Problem("missing_review", "分镜审核没有取得足够的故事或分镜依据，尚未开始制作素材。" + detail)
        raise Problem("missing_review", "缺少与本片对应的可复查证据，已暂停该步骤。请核对评审能力和实际素材。")
    mark(ctx, key, reason="逐项记录核对结果和观测位置。", findings=answers)
    return [a for a in answers if a["verdict"] == "wrong"]


class BoardIssues(Problem):
    """Keep issue identities independent of observed values and wording."""
    def __init__(self, issues, paths):
        super().__init__("storyboard", "；".join(issues.values()))
        self.findings = sorted(issues)
        self.paths = paths


def _normalize_music(board):
    for shot in board["shots"]:
        insist(isinstance(shot.get("music"), str), "镜头 music 须为字符串，允许留空。")
        if not shot["music"].strip():
            shot["music"] = "无配乐"


def validate_board(board, estimate):
    _normalize_music(board)
    issues, paths = {}, []

    def fault(key, reason, *fields):
        issues[key] = reason
        # Only narrow, precisely located changes can be safely field-locked.
        paths.extend(fields or (None,))

    cards = index_unique(board["assets"], "name")
    scenes = index_unique(board["scenes"], "name")
    for card in cards.values():
        insist(card["identity"].strip() and (card["kind"] != "character" or card["voice"].strip()),
               "人物身份、声音或场景描述不完整。")
        index_unique(card["views"], "view")
    for scene in scenes.values():
        insist(all(v.strip() for v in scene.values()) and cards.get(scene["place"],{}).get("kind") == "place",
               "场景缺少空间布局、人物动机或变化。")
    beats = estimate["plan"]["beats"]
    shots = board["shots"]
    order = [s["beat"] for s in shots]
    insist(sorted(set(order)) == list(range(1, len(beats)+1)) and order == sorted(order),
           "分镜遗漏或调换了已确认的情节。")
    continuity, lines = {}, defaultdict(list)
    for i, s in enumerate(shots, 1):
        s["id"] = f"s{i:03}"
        d = s["duration_ms"]
        prefix = f"shots[{i-1}]"
        if s["scene"] not in scenes:
            fault(prefix+".scene", f"第{i}镜 scene 未对应已定义的场景。")
        if not (4000 <= d <= 15000 and d%1000 == 0):
            fault(prefix+".duration_ms", f"第{i}镜 duration_ms={d}，须为 4000 至 15000 的整千毫秒。")
        for name, value in s.items():
            if type(value) is str and not value.strip() and name != "scene":
                fault(prefix+"."+name, f"第{i}镜 {name} 为空，须填明具体内容。", [i-1,name])
        cue, reaction = s["cue_ms"], s["reaction_ms"]
        for name, value in (("cue_ms", cue), ("reaction_ms", reaction)):
            if not 0 <= value < d:
                fault(prefix+"."+name+":range", f"第{i}镜 {name}={value}，须为 0 至 {d-1} 毫秒。",
                      [i-1,name])
        if 0 <= reaction < cue < d:
            fault(prefix+".reaction_ms:order", f"第{i}镜 reaction_ms={reaction} 早于 cue_ms={cue}，"
                  "反应不得早于触发。", [i-1,"cue_ms"], [i-1,"reaction_ms"])
        refs = set()
        for n, ref in enumerate(s["uses"]):
            card = cards.get(ref["asset"])
            if not (card and ref["view"] in index_unique(card["views"],"view")
                    and all(v.strip() for v in ref.values())):
                fault(f"{prefix}.uses[{n}]", f"第{i}镜 uses[{n}] 须填满各项并对应已定义的资产及视角。")
            refs.add(ref["asset"])
        scene = scenes.get(s["scene"], {})
        place = scene.get("place")
        if (place and place not in refs) or not set(s["on_screen"]) <= refs or len(s["uses"]) > 9:
            fault(prefix+".uses", f"第{i}镜 uses 共 {len(s['uses'])} 项，须涵盖场景和出镜人物且最多 9 项。")
        if "first_frame" in s and scene:
            frame = s["first_frame"]
            if frame["asset"] != "" or frame["view"] != "":
                insist(first_frame_for(s) and len(s["uses"]) == 1 and not s["on_screen"] and
                       frame["asset"] == place and all(frame[k] == s["uses"][0][k] for k in FIRST_FRAME),
                       "临时首帧仅支持本身满足全部画面参考的单张虚构场景图。不能替代独立的人物、"
                       "道具或其他视角；请先核对供应商资产或选择已核验的渠道，尚未制作媒体。",
                       "provider_capability")
        before = 0
        for n, line in enumerate(s["lines"]):
            native = line["delivery"] == "native"
            if not (line["text"].strip() and line["source"].strip() and
                   cards.get(line["speaker"],{}).get("kind") == "character"
                   and before <= line["start_ms"] < line["end_ms"] <= d-100
                   and line["end_ms"]-line["start_ms"] >= .68*_speech_time(line["text"])
                   and (not native or s["audio"]) and
                   (not line["visible"] or (native and line["speaker"] in s["on_screen"]))):
                fault(f"{prefix}.lines[{n}]", f"第{i}镜 lines[{n}] 须有说话人、声源和正确的原声或旁白方式；"
                      f"实际 {line['start_ms']} 至 {line['end_ms']}，须在 {before} 至 {d-100} 毫秒内并留够语速。")
            lines[s["beat"]].append(line["text"])
            before = line["end_ms"]
        for n, clue in enumerate(s["clues"]):
            if not (clue["value"].strip() and clue["means"].strip()
                    and 0 <= clue["start_ms"] < clue["end_ms"] <= d):
                fault(f"{prefix}.clues[{n}]", f"第{i}镜 clues[{n}] 须有原值和原意；"
                      f"实际 {clue['start_ms']} 至 {clue['end_ms']}，须在 0 至 {d} 毫秒内且结束晚于开始。")
        for n, delta in sorted(enumerate(s["states"]), key=lambda a:a[1]["at_ms"]):
            k = (delta["asset"], delta["field"])
            old = continuity.get(k)
            key = f"{prefix}.states[{n}]"
            where = f"第{i}镜 states[{n}]"
            if k[0] not in cards:
                fault(key+".asset", where+".asset 未对应已定义的资产。")
            for name, value in delta.items():
                if type(value) is str and not value.strip():
                    fault(key+"."+name, where+"."+name+" 为空，须填明具体内容。", [i-1,"states",n,name])
            if not 0 <= delta["at_ms"] < d:
                fault(key+".at_ms:range", f"{where}.at_ms={delta['at_ms']}，镜长 {d} 毫秒，"
                      f"须为 0 至 {d-1} 毫秒。", [i-1,"states",n,"at_ms"])
            if old and old["value"] != delta["before"]:
                fault(key+".before:continuity", f"{where}.before 与 {old['since']} 中同一资产属性的"
                      "最近一次 after 不一致，须衔接前值。")
            continuity[k] = {"value": delta["after"], "since":s["id"], "version":digest(delta)}
        s["state_at_cut"] = [{"asset":k[0],"field":k[1],**v} for k,v in continuity.items() if k[0] in refs]
        s["geometry"] = scene.get("map")
        s["risks"] = sorted(set(s["risks"]) | ({"dialogue"} if s["lines"] else set())
                            | ({"text"} if s["clues"] else set()))
    for b in beats:
        if _plain("".join(lines[b["index"]])) != _plain("".join(b["lines"])):
            fault(f"beat:{b['index']}:lines", f"第{b['index']}段 lines 须逐字保留已确认的台词和顺序。")
    for n, bed in enumerate(board["beds"]):
        if not (bed["tags"] and 1 <= bed["from_beat"] <= bed["to_beat"] <= len(beats)):
            fault(f"beds[{n}]", f"beds[{n}] 须有标签，起止段须在 1 至 {len(beats)} 之内且不得倒置。")
    if issues:
        raise BoardIssues(issues, [] if None in paths else paths)
    return shots


def _check_revision(board, request):
    """Reject collateral edits; never pass a merged board as the provider's own response."""
    fields = request.get("only_fields")
    if not fields:
        return
    expected = deepcopy(request["previous_board"])
    _normalize_music(expected)
    _normalize_music(board)
    try:
        for path in fields:
            before, after = expected["shots"], board["shots"]
            for k in path[:-1]:
                before, after = before[k], after[k]
            before[path[-1]] = after[path[-1]]
    except (IndexError, KeyError, TypeError):
        raise Problem("repair_scope", "局部修订改变了原分镜结构，已暂停，尚未制作素材。") from None
    insist(board == expected, "局部修订改动了无关分镜内容，已暂停，尚未制作素材。", "repair_scope")


def repair_request(facts, record, issue):
    request = dict(facts, repair_of=record["version"], repair=issue["reason"],
                   previous_board=record["result"])
    if issue.get("findings") == ["repair_scope"]:
        # A granted retry must never take collateral changes as its new baseline.
        prior = json.loads(record["inputs"]["input"])
        request.update(previous_board=prior["previous_board"], repair=prior["repair"])
    if issue.get("only_fields"):
        request["only_fields"] = issue["only_fields"]
    return request


def _draft(ctx, facts, design, direction):
    # Studio binds requests to the confirmed story, schema and provider before returning them.
    lookup = getattr(ctx, "screenplay_candidate", None)
    record = lookup(facts, design) if lookup else ctx.node("screenplay")
    request = facts
    if record and record["status"] in {"pending", "done", "passed", "recheck"}:
        request = json.loads(record["inputs"]["input"])
        result = (ctx.call("screenplay", "text", record["inputs"])
                  if record["status"] == "pending" else record["result"])
    else:
        if record and record["status"] == "failed":
            issue = next(e for e in reversed(record["evidence"]) if e["issue"] != "ok")
            request = repair_request(facts, record, issue)
        result = ask(ctx, "screenplay", direction, request, design)
    insist(validate(result, design), "分镜缺少必要字段，已暂停。请检查模型的结构化输出能力。", "invalid_review")
    board = deepcopy(result)  # Preserve raw evidence; normalization and derived fields are local only.
    try:
        _check_revision(board, request)
    except Problem as ex:
        if ex.code != "repair_scope":
            raise
        mark(ctx, "screenplay", issue="planning", reason=ex.message, phase="local",
             findings=["repair_scope"], only_fields=request["only_fields"])
        raise
    # A pending legacy review must retain its exact input identity. New reviews are blind.
    legacy = ("repair" in request and "repair_of" not in request and record["status"] != "recheck")
    return board, request if legacy else facts


def prepare(ctx, estimate, ratio):
    from ..pipeline import _timing
    # Keep planning inputs stable across time-only reconfirmations.
    facts = dict(plan=estimate["plan"], style=estimate["style"], ratio=ratio)
    temporary = temporary_first_frames(ctx.config)
    design = dict(BOARD,shots=[dict(SHOT,first_frame=FIRST_FRAME)]) if temporary else BOARD
    direction = DIRECTION + (FIRST_FRAME_DIRECTION if temporary else "")
    remaining = {}
    while True:
        board, film = _draft(ctx, facts, design, direction)
        signature = None
        try:
            shots = validate_board(board, estimate)
        except Problem as ex:
            if ex.code != "storyboard":
                raise
            phase, reason = "local", ex.message
            findings, fields = getattr(ex, "findings", [ex.message]), getattr(ex, "paths", [])
        else:
            # Compare what the reviewer will actually see, not cosmetic changes to raw JSON.
            signature = digest(board)
            if hasattr(ctx, "check_screenplay_repeat"):
                ctx.check_screenplay_repeat(signature)
            checks = storyboard_checks(board)
            problems = inspect(ctx, "board:review", {"film":film, "board":board}, checks,
                deps=["screenplay"], complex=len(board["scenes"])>1)
            if not problems:
                break
            phase, reason = "review", encoded(problems)
            findings, fields = sorted(p["check"] for p in problems), []
        progress = dict(findings=findings)
        mark(ctx, "screenplay", issue="planning", reason=reason, phase=phase,
             only_fields=fields, review_sha256=signature, **progress)
        # Studio also enforces progress across restarts. Guard this loop even with a test double.
        previous = remaining.get(phase)
        if previous:
            improved = review_progress(previous,progress) if phase == "review" else set(findings)<set(previous["findings"])
            if not improved:
                raise Problem("stalled", "分镜修订未减少问题，已暂停，尚未制作素材。")
            progress["retired"] = sorted(set(previous.get("retired",())) | (set(previous["findings"])-set(findings)))
        remaining[phase] = progress
    mark(ctx, "screenplay", reason="原文、镜序、台词、时间和状态衔接已复核。")
    _timing(estimate, sum(s["duration_ms"] for s in shots), exported=False)
    # Per-shot snapshots contain the active state values, not the entire previous film.
    for s in shots:
        local(ctx, "plan:"+s["id"], {"shot":s, "style":estimate["style"],"ratio":ratio,
                                     "palette":board["palette"],"soundscape":board["soundscape"]})
    halt = getattr(ctx, "pause_after_timing_review", None)
    if halt:
        halt()
    return board
