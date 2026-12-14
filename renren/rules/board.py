"""Story-to-shot grammar and local checks. IDs from models never become file names."""
from __future__ import annotations
from collections import defaultdict
from ..director import _plain, _speech_time
from ..errors import Problem
from ..storage import digest
from .contract import ask, encoded, local, mark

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
DIRECTION = """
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


def inspect(ctx, key, data, checks, *, deps=(), images=(), times=(), complex=False):
    """Each question requires its own answer tied to submitted frames when present."""
    duty = ("独立质检，不得接受制作方自评。逐一回答 checks，check 原样返回检查名，不得合并。"
            "计划是核对依据而非实拍证明；有图时必须独立观察实图；按时码序列说明看到什么、何时发生，"
            "at_ms 只能取实际提供的时码（无时码填0）。仅有直接证据可写 supported，"
            "实质矛盾填 wrong 并提供最小修复建议，缺观测填 missing；不能假称听过音频。"
            "按本片风格和留白判断，动作可等效表达，反应不得抢在线索之前，不把遮挡、合法换装当作穿帮。")
    item = ask(ctx, key, duty, {"checks": checks, "observed_times_ms": list(times), "data": data},
               GATE, deps=deps, images=images, complex=complex)
    answers = item["findings"]
    ok = len(answers) == len(checks) and {a["check"] for a in answers} == set(checks)
    ok = ok and all(a["at_ms"] in (times or (0,)) and a["answer"].strip() and a["observation"].strip()
                    for a in answers)
    if not ok or any(a["verdict"] == "missing" for a in answers):
        raise Problem("missing_review", "缺少与本片对应的可复查证据，已暂停该步骤。请核对评审能力和实际素材。")
    mark(ctx, key, reason="逐项记录核对结果和观测位置。", findings=answers)
    return [a for a in answers if a["verdict"] == "wrong"]


def validate_board(board, estimate):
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
        insist(s["scene"] in scenes and 4000 <= d <= 15000 and d%1000 == 0,
               "单镜必须为 4 到 15 秒整秒，且属于已知场景。")
        insist(all(v.strip() for v in s.values() if type(v) is str)
               and 0 <= s["cue_ms"] <= s["reaction_ms"] < d,
               "分镜缺少动作信息，或反应早于触发事件。")
        refs = set()
        for ref in s["uses"]:
            card = cards.get(ref["asset"])
            insist(card and ref["view"] in index_unique(card["views"],"view")
                   and all(v.strip() for v in ref.values()), "镜头没有对应的角色或视角参考。")
            refs.add(ref["asset"])
        place = scenes[s["scene"]]["place"]
        insist(place in refs and set(s["on_screen"]) <= refs and len(s["uses"]) <= 9,
               "镜头缺少场景或人物参考，或参考图超过单镜上限，请拆分镜头。")
        if "first_frame" in s:
            frame = s["first_frame"]
            if frame["asset"] != "" or frame["view"] != "":
                insist(first_frame_for(s) and len(s["uses"]) == 1 and not s["on_screen"] and
                       frame["asset"] == place and all(frame[k] == s["uses"][0][k] for k in FIRST_FRAME),
                       "临时首帧仅支持本身满足全部画面参考的单张虚构场景图。不能替代独立的人物、"
                       "道具或其他视角；请先核对供应商资产或选择已核验的渠道，尚未制作媒体。",
                       "provider_capability")
        before = 0
        for line in s["lines"]:
            native = line["delivery"] == "native"
            insist(line["text"].strip() and line["source"].strip() and
                   cards.get(line["speaker"],{}).get("kind") == "character"
                   and before <= line["start_ms"] < line["end_ms"] <= d-100
                   and line["end_ms"]-line["start_ms"] >= .68*_speech_time(line["text"])
                   and (not native or s["audio"]) and
                   (not line["visible"] or (native and line["speaker"] in s["on_screen"])),
                   "台词缺少说话人、声源或停顿，或画外音替代了可见对白。")
            lines[s["beat"]].append(line["text"])
            before = line["end_ms"]
        for clue in s["clues"]:
            insist(clue["value"].strip() and clue["means"].strip()
                   and 0 <= clue["start_ms"] < clue["end_ms"] <= d, "画面线索缺少原值或显示时点。")
        for delta in sorted(s["states"],key=lambda a:a["at_ms"]):
            k = (delta["asset"], delta["field"])
            old = continuity.get(k)
            insist(k[0] in cards and all(v.strip() for v in delta.values() if type(v) is str)
                   and 0 <= delta["at_ms"] < d and (not old or old["value"] == delta["before"]),
                   "角色、道具或场景状态与上一镜不衔接，需核对变化的时间和原因。")
            continuity[k] = {"value": delta["after"], "since":s["id"], "version":digest(delta)}
        s["state_at_cut"] = [{"asset":k[0],"field":k[1],**v} for k,v in continuity.items() if k[0] in refs]
        s["geometry"] = scenes[s["scene"]]["map"]
        s["risks"] = sorted(set(s["risks"]) | ({"dialogue"} if s["lines"] else set())
                            | ({"text"} if s["clues"] else set()))
    for b in beats:
        insist(_plain("".join(lines[b["index"]])) == _plain("".join(b["lines"])),
               "分镜改变了已确认的台词或顺序。")
    for bed in board["beds"]:
        insist(bed["tags"] and 1 <= bed["from_beat"] <= bed["to_beat"] <= len(beats),
               "配乐或音效的适用区间不正确。")
    return shots


def prepare(ctx, estimate, ratio):
    from ..pipeline import _timing
    # Keep planning inputs stable across time-only reconfirmations.
    facts = dict(plan=estimate["plan"], style=estimate["style"], ratio=ratio)
    temporary = temporary_first_frames(ctx.config)
    design = dict(BOARD,shots=[dict(SHOT,first_frame=FIRST_FRAME)]) if temporary else BOARD
    direction = DIRECTION + (FIRST_FRAME_DIRECTION if temporary else "")
    for _ in range(3):
        record = ctx.node("screenplay")
        if record and record["status"] == "failed":
            facts["repair"] = record["evidence"][-1]["reason"]
        elif record and record["status"] in {"done", "passed"}:
            import json
            previous = json.loads(record["inputs"]["input"])
            if all(previous.get(k)==facts.get(k) for k in ("plan","style","ratio")):
                facts = previous
        board = ask(ctx, "screenplay", direction, facts, design)
        try:
            shots = validate_board(board, estimate)
            checks = ["原意、对白和结尾留白","动机和信息揭晓次序","逐镜动作、反应与剪点",
                      "场景状态、轴线和交接","参考视角和画幅可拍性","时长、自然语速和必要停顿"]
            if any(first_frame_for(shot) for shot in shots):
                checks.append("显式首帧确实是画面开始，且没有放弃原本必需的人物、空间或道具参考")
            problems = inspect(ctx, "board:review", {"film":facts, "board":board}, checks,
                deps=["screenplay"], complex=len(board["scenes"])>1)
            if not problems:
                break
            reason = encoded(problems)
        except Problem as ex:
            if ex.code != "storyboard":
                raise
            reason = ex.message
        mark(ctx, "screenplay", issue="planning", reason=reason)
    else:
        raise Problem("planning", "分镜仍有不一致，未开始生成素材。请检查分镜评审记录。")
    mark(ctx, "screenplay", reason="原文、镜序、台词、时间和状态衔接已复核。")
    _timing(estimate, sum(s["duration_ms"] for s in shots), exported=False)
    # Per-shot snapshots contain the active state values, not the entire previous film.
    for s in shots:
        local(ctx, "plan:"+s["id"], {"shot":s, "style":estimate["style"],"ratio":ratio,
                                     "palette":board["palette"],"soundscape":board["soundscape"]})
    return board
