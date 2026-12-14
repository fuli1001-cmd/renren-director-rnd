"""Text-only intake. No image, video or audio work before actual confirmation."""
from __future__ import annotations

import math
import re

from .errors import Problem
from .rules.contract import ask, local, mark

_RUNTIME = re.compile(
    r"(?:请|希望|要求|把)?(?:全片|影片|成片|视频|短片|片长|总时长|时长要求)"
    r"(?:的|制作|做成|控制|时长|片长|不超过|最多|最少|至少|约|大约|在|为|是|：|:|\s)*"
    r"[0-9零一二三四五六七八九十百两半点.]+(?:\s*[-—~至到]\s*[0-9一二三四五六七八九十百两半.]+)?\s*"
    r"(?:秒钟?|分钟?|小时|s\b)(?:左右|以内|以上|上下)?[ 。，；、,;]*")
_QUOTE = re.compile(r'“[^”]*”|「[^」]*」|‘[^’]*’|"[^"]*"')
_SPOKEN = re.compile(r'(?:说|喊|道|问|答|叫|念|读|嘀咕|低语|旁白|画外音|台词|广播|开口|回应|叮嘱|嘱咐|提醒|：|:)[，：:\s]*$')
_MARK = re.compile(r"(?:切黑|黑场|定格|戛然而止|片尾|到此为止|停在|停留在|画面停|就此结束|停在这里|落幕|为止|淡出)")
_GAP = re.compile(r"发生(?:了)?(?:一件|一些|了)?(?:大|怪|奇怪的|神秘的|意外的|重要的|什么)?事(?:情)?$|(?:剧情|情节|事件|过程|经过|内容)(?:没想好|待定|略|待补|省略|待补充)|中间发生了什么(?:不知道|再说)")
_BLANK_END = re.compile(r"(?:结尾|结局|停点|最后|如何结束|怎么结束|结束位置)(?:还|我|暂时|就|先|也|没|未|不|都|没有|暂|[:： ])*(?:知道|想好|确定|待定|定|没写|没想|待补|补充|再说|帮我想|你来写|请补充|未写)|(?:接下来|然后|之后|至于|后来|直到|这时|突然|忽然|但是|可是|正要|准备|正在|待续|接着|最后|未完|接下来呢)$")
_ACTION = re.compile(r"[了着过将把走跑看听见想笑哭说问答喊唱收送递来去停落失离转推合开关熄亮回响起灭掉找捡等遇坐站醒睡飞下到动握放拉拿抱击拆断敲拍打触松被踢丢倒拦救归还逃叫跳死生坠升变闪划消翻追浮按藏沉飘揽交写溅吹涌燃烧揭]|发现|出现|[a-zA-Z]{3,}\s+[a-zA-Z]{2,}")
_STYLE = re.compile(r"(?:水墨|国风|黑白|剪纸|定格动画|二维手绘|二维动画|手绘|三维卡通|3D卡通|油画|赛博朋克|电影感|写实|像素|水彩|动画|黏土|复古|日漫|素描)(?:风格|风|动画|电影感)?", re.I)

BEAT = {"source": str, "action_ms": int, "pause_ms": int, "overlap_ms": int,
        "lines": [str], "turn": str}
INTAKE = {"gap": ("none", "missing_plot", "missing_end", "conflict"), "question": str,
          "title": str, "style": str, "genre": str, "stop": str, "preserve": [str],
          "beats": [BEAT]}
UNDERSTAND = """
你是短剧导演，只读故事，先确认有可拍的主要事件和明确的最后画面。短、克制、开放式或有意留白均可；
无需解释悬念。冲突或缺失时给具体补充问题，其余字段用空串/空数组。不得续写关键事件或结尾。
故事总片长要求不是目标；保留剧情中的时间。题材与风格分开，自动风格优先原文明示；用短标题。
stop 为原文最后可拍段落的逐字摘录，preserve 列事实、因果、台词、停点、不可填的留白。
beats 依次分割全文，source 必须逐字原文，拼回去除空白后与输入完全相同。每段给实际说出口的原话数组
（不含引号，不含心理、屏幕字），可见动作耗时、必要停顿和声画重叠毫秒数，turn 写观众何时理解变化。
每段拍摄约4–15秒；超长对白按意群拆段，不限总段数。只使用虚构人物。
"""


def _without_length(text):
    return "".join(piece if _QUOTE.fullmatch(piece) else _RUNTIME.sub("", piece)
                   for piece in re.split(f"({_QUOTE.pattern})", text)).strip()


def _plain(text):
    return re.sub(r"\s+", "", text)


def _speech_time(text):
    return round(len(re.sub(r"[\W_]", "", text)) * 235 + len(re.findall(r"[，。？！、；]", text)) * 130)


def _mock(form, text):
    """Approximation for an offline walkthrough only; no claim to semantic understanding."""
    body = text.strip(" 。！？、，；….,!\n\t：？?")
    # A closing production instruction (e.g. no music) is not the final dramatic beat.
    clauses = list(re.finditer(r"[^。，！；\n,;!?？]+", body))
    while clauses and re.match(r"^(?:全片|影片|视频|本片|故事)?(?:不交代|不解释|不揭示|不说明|不展示|有意留白|开放(?:式)?结尾|(?:没有|无需|不加|无|不要)(?:对白|台词|旁白|配乐|音乐))", clauses[-1].group().strip()):
        clauses.pop()
    if clauses:
        body = body[:clauses[-1].end()]
    parts = [v.strip() for v in re.split(r"[。，！；\n,;!?？]+", body) if v.strip()]
    if not parts or any(_GAP.search(v) for v in parts) or not _ACTION.search(body) or re.fullmatch(
            r"(?:请|帮我|想)?(?:写|拍|做|讲|制作|生成)?(?:一个|一部|一段)?(?:关于)?[^，。！？]*?(?:的故事|短剧|故事梗概|电影|小故事|故事|题材|视频)", body):
        hint = (parts[0][:22] + "：") if parts else ""
        raise Problem("missing_plot", hint + "请写出实际发生的关键事件，以及最后停在哪个画面或动作。", 422)
    if _BLANK_END.search(body) or (not _MARK.search(parts[-1]) and
            re.search(r"^(?:有(?:一个|一位)|从前有|故事发生在|讲述的是|主角是|背景是|一个关于|场景是)[^，。]*$", body)):
        raise Problem("missing_end", f"“{parts[-1][:22]}”之后影片停在哪个画面或动作？可以留下悬念，不用解释原因。", 422)
    playable = text[:text.find(body)+len(body)] if body else text
    groups = []
    for m in re.finditer(r'(?:“[^”]*”|「[^」]*」|‘[^’]*’|"[^"]*"|[^。！？；\n])+[。！？；\n]*|[。！？；\n]+', playable):
        token = m.group()
        while len(token) > 48:
            stop = max(token.rfind(c, 10, 47) + 1 for c in "、，；,:：") or 44
            groups.append(token[:stop])
            token = token[stop:]
        if token:
            if groups and (len(groups[-1]) + len(token) < 23 or not token.strip("。！？；\n ")):
                groups[-1] += token
            else:
                groups.append(token)
    beats = []
    speech = [(m.start()+1, m.end()-1) for m in _QUOTE.finditer(text)
              if _SPOKEN.search(text[:m.start()]) and not re.search(r"写着|显示|屏幕|字样|消息|短信", text[max(0,m.start()-8):m.start()])]
    cursor = 0
    for group in groups:
        lines = [text[max(cursor, a):min(b, cursor + len(group))] for a, b in speech
                 if min(b, cursor + len(group)) > max(cursor, a)]
        cursor += len(group)
        action = 1550 + 145 * len(group) + 360 * len(re.findall("[，；、。]", group))
        voice = sum(_speech_time(line) for line in lines)
        beats.append(dict(source=group, action_ms=min(13500,action), pause_ms=650, turn=group.strip(),
                          overlap_ms=min(action, voice), lines=lines))
    style = _STYLE.search(text)
    suspense = bool(re.search(r"悬疑|神秘|不见|秘密|失踪|陌生|突然|空无一人", text))
    title = re.sub(r"^[^，。]*?(?:风格|风)[:：，]", "", body).strip()
    title = re.sub(r"[^\w]", "", _QUOTE.sub("",title))[:10] or re.sub(r"[^\w]", "",body)[:10]
    return {"coverage": text, "gap": "none", "question": "", "title": title,
            "style": style.group() if style else ("悬疑写实电影感" if suspense else "温情写实"),
            "genre": "悬疑" if suspense else "剧情", "stop": parts[-1], "preserve": parts,
            "beats": beats}



def _timed(raw, form, text, mock):
    if raw["gap"] != "none":
        raise Problem(raw["gap"], raw["question"].strip()[:280] or "请补充具体的关键事件和最后画面。", 422)
    beats = raw["beats"]
    style = raw["style"].strip() if form["style"] == "自动" else form["style"]
    title = form["title"] if form["title"].strip() else raw["title"].strip()[:24]
    if (not title or not style or style == "自动" or not raw["genre"] or not raw["preserve"] or not beats
            or not raw["stop"].strip() or raw["stop"] not in text
            or _plain(raw.get("coverage", "".join(b["source"] for b in beats))) != _plain(text)):
        raise Problem("plan_gap", "文字分析没有完整保留故事、风格或停点，请重新预估。")
    total = 0
    timed = []
    for i, beat in enumerate(beats, 1):
        action, pause, overlap = (beat[k] for k in ("action_ms", "pause_ms", "overlap_ms"))
        voice = sum(_speech_time(s) for s in beat["lines"])
        if (not beat["source"].strip() or not beat["turn"].strip() or min(action, pause, overlap) < 0
                or any(not s.strip() or _plain(s) not in _plain(beat["source"]) for s in beat["lines"])):
            raise Problem("plan_gap", f"第 {i} 段的内容或台词与原文不符，需重新核对。")
        length = max(4000, math.ceil((voice + action + pause - min(voice, action, overlap))/1000) * 1000)
        if length > 15000:
            raise Problem("segment_length", f"第 {i} 段超出单次 15 秒的拍摄能力，请在动作或对白间标出可切换镜头的位置。")
        timed.append(dict(beat, index=i, speech_ms=voice, duration_ms=length, start_ms=total))
        total += length
    tolerance = max(1000, math.ceil(total * .1 / 1000) * 1000)
    return dict(title=title, style=style, low_ms=max(1000, total-tolerance), high_ms=total+tolerance,
                plan=dict(text=text, stop=raw["stop"], preserve=raw["preserve"], genre=raw["genre"],
                          beats=timed, duration_ms=total, simulation=mock))


def estimate(form, ctx):
    if (not isinstance(form, dict) or set(form) != {"story", "style", "title", "ratio"}
            or any(type(f) is not str for f in form.values()) or not form["style"].strip()
            or form["ratio"] not in ("9:16", "16:9") or not form["story"].strip()):
        raise Problem("invalid_form", "请填写故事并选择视觉风格和 9:16 或 16:9 画幅。", 422)
    text = _without_length(form["story"])
    if not text:
        raise Problem("missing_plot", "请提供故事的主要事件和最后画面，片长由情节估算。", 422)
    data = {"story": text, "style": form["style"], "ratio": form["ratio"]}
    mock = ctx.config["mode"] == "mock"
    if mock:
        raw = ctx.step("intake", {"form": form}, lambda: _mock(form, text))
    else:
        raw = ask(ctx, "intake", UNDERSTAND, data, INTAKE)
    result = _timed(raw, form, text, mock)
    mark(ctx, "intake", reason="保留原故事的事件和停点，按对白、动作重叠及停顿计算时长。",
         simulation=mock)
    return local(ctx, "estimate", result, ["intake"])
