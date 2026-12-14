"""Stable speech evidence. Never infer a speaker's identity from a provider label alone."""
from __future__ import annotations
import re
import unicodedata
from statistics import median

from .. import media
from ..errors import Problem
from .contract import ask, mark
from .board import insist, inspect


def normalized(words):
    return re.sub(r"[^\w]", "", unicodedata.normalize("NFKC", words)).casefold()


def match(lines, segments, end):
    """Merge ASR fragments only at exact script boundaries. Never fabricate cue times."""
    pos, prev, mapped = 0, 0, []
    for s in segments:
        insist(type(s.get("start_ms")) is int and type(s.get("end_ms")) is int and
               prev <= s["start_ms"] < s["end_ms"] <= end and
               s.get("definite",True) is True and s.get("confidence",1) >= .72 and normalized(s["text"]),
               "语音识别时码不稳定、重叠或置信度偏低，请先复听原声，不自动重拍。","uncertain_speech")
        prev = s["end_ms"]
    by_label = {}
    for line in lines:
        source, words, ids = pos, "", set()
        expected = normalized(line["text"])
        while pos < len(segments) and len(words)<len(expected):
            s = segments[pos]
            words += normalized(s["text"])
            if s.get("speaker"):
                ids.add(str(s["speaker"]))
            pos += 1
        insist(expected and expected == words and pos>source,
               "实际录音与台词不完全一致，可能有漏字、同音或分句偏差。请先复听，字幕不能代为改词。","uncertain_speech")
        insist(len(ids)<=1 and all(by_label.get(i,line["speaker"])==line["speaker"] for i in ids),
               "说话人标记与角色对应不明，请核对声音和可见口型。","speaker")
        by_label.update({i:line["speaker"] for i in ids})
        mapped.append(dict(line, start_ms=segments[source]["start_ms"],end_ms=segments[pos-1]["end_ms"],
                           speaker_labels=sorted(ids)))
    insist(pos==len(segments), "实拍出现未计划的语音，请先复核原声。","unexpected_voice")
    return mapped


def transcribe(ctx, key, obs, lines):
    stats = obs["measurements"]
    insist(not any(p.get("cancellation") for p in stats["sound_field"]),
           "两侧声道相消，不能据此认定无对白，请先复核原声。","audio_phase")
    if not obs["audio"]:
        insist(not lines,"片段缺少所需对白的音轨。","missing_audio")
        return []
    if not lines and all(v["rms_dbfs"] < -75 for v in stats["voice_activity"]) and stats["voice_activity"]:
        return []
    response = ctx.call(key+":asr","asr",{"path":obs["audio"], "deps":[key]})
    segments = response.get("segments")
    insist(isinstance(segments,list),"语音服务未给出完整稳定分句。","uncertain_speech")
    if segments and lines and all(s.get("text") and "start_ms" not in s for s in segments):
        insist(normalized("".join(s["text"] for s in segments))==normalized("".join(l["text"] for l in lines)),
               "无法用字幕或时间对齐掩盖台词差异。","uncertain_speech")
        aligned = ctx.call(key+":alignment","alignment",{"path":obs["audio"],"text":"\n".join(l["text"] for l in lines),
                                                             "deps":[key,key+":asr"]})
        segments = aligned["segments"]
    mapped = match(lines, segments, stats["duration_ms"])
    mark(ctx,key+":asr",reason="在实际音轨上逐句核对原文、分句时码和角色标记。")
    return mapped


BOX = {"time_ms": int, "x": float, "y": float, "w": float, "h": float}
LOCATE = {"speaker":str,"visible":bool,"source":str,"basis":str,"regions":[BOX]}


def _locate(ctx,key,path,line):
    a,b = line["start_ms"],line["end_ms"]
    wanted = list(range(a,b,100))
    obs = ctx.step(key+":frames",{"path":path,"times":wanted},
                   lambda:media.observe(ctx.root,path,times_ms=wanted,picture_only=True))
    frames = obs["frames"]
    insist(frames, "说话时没有取得实际画面。","mouth_evidence")
    boxes = []
    for i in range(0,len(frames),24):
        group = frames[i:i+24]
        times = [f["time_ms"] for f in group]
        loc = ask(ctx,key+f":face:{i//24}",
            "按时序列出画面中说话者，说明声源判断依据。嘴部清晰可见时逐帧给出嘴唇矩形，"
            "坐标按画幅归一化，时码逐一对应。若是有证据支持的画外声，说明依据且不编造嘴部。"
            "无法确定身份时 speaker 写空。不得按剧本要求臆造观测。",
            {"line":line,"times":times},LOCATE,images=[f["path"] for f in group],deps=[key+":frames"])
        insist(loc["speaker"]==line["speaker"] and loc["visible"]==line["visible"]
               and loc["basis"].strip() and loc["source"].strip(),"声源或角色不明确，请复核说话镜头。","speaker")
        if loc["visible"]:
            insist([b["time_ms"] for b in loc["regions"]]==times,
                   "缺少逐帧口型位置，暂不能确认声画同步。","mouth_evidence")
            boxes.extend(loc["regions"])
    return boxes


def _offset(row):
    motion = row["mouth_motion"]
    active = [a["time_ms"] for a in row["voice_activity"] if a["value"] >= .4]
    insist(active,"核对区间内没有可确认的声音。","silent_speech")
    if not motion:
        return None
    changes = [m["value"] for m in motion]
    threshold = max(.004,median(changes)*.55)
    hits = [m["time_ms"] for m in motion if m["value"]>=threshold]
    insist(hits,"有对白却无法确认嘴部运动，请复核近景。","mouth_evidence")
    shift = max(abs(hits[0]-active[0]),abs(hits[-1]-active[-1]))
    insist(shift<=200,"可见嘴部与声音相差超过 200 毫秒，请复核这句对白。","lip_offset")
    return shift


def speech_review(ctx, path, lines, key):
    """Use first checked appearance as a local comparison baseline for subsequent lines."""
    refs, records = {}, []
    for index,line in enumerate(lines):
        name = line["speaker"]
        node = key+f":utterance:{index}"
        regions = _locate(ctx,node,path,line)
        window = {k:line[k] for k in ("speaker","start_ms","end_ms","visible")}
        window["regions"] = regions
        if name in refs:
            window["reference"] = refs[name]["path"]
        observed = ctx.step(node,{"window":window,"path":path,"deps":[key]},
                            lambda:{"rows":media.speech_evidence(ctx.root,path,[window])})["rows"][0]
        missing = set(observed["missing"])
        if name not in refs:
            missing.discard("reference")
        insist(not missing and observed["timbre"]["features"] and
               (not line["visible"] or observed["mouth_motion"]),
               "本句无法可靠判断音色、语音或口型，不能当作已通过。","voice_evidence")
        offset = _offset(observed)
        similarity = observed["timbre"]["similarity"]
        if name in refs:
            insist(similarity is not None and similarity >= .76,
                   "同一角色的声音出现明显差异，需要复听该段原声。","voice_drift")
        else:
            refs[name] = ctx.step(node+":voice",{"path":path,"window":window,"deps":[node]},
                lambda:media.excerpt(ctx.root,path,line["start_ms"],line["end_ms"]))
        records.append({"speaker":name, "source":line["source"],"baseline_sha":refs[name]["sha256"],
                        "speaker_labels":line["speaker_labels"],"visible":line["visible"],
                        "start_ms":line["start_ms"],"end_ms":line["end_ms"],"edge_error_ms":offset,
                        "similarity":similarity,"measurement":node})
    return records
