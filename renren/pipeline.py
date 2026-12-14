"""Confirmed-production orchestration; only Context submits supplier calls."""
from __future__ import annotations
from . import media
from .errors import Problem
from .rules.contract import checked_file, local, mark


def _mock_shots(plan, ratio):
    shots = []
    for b in plan["beats"]:
        cursor = 200
        total = sum(map(len, b["lines"]))
        lines = []
        for i, words in enumerate(b["lines"]):
            span = int((b["duration_ms"] - 650) * len(words) / total)
            lines.append({"speaker": "模拟台词", "text": words, "start_ms": cursor, "end_ms": cursor+span})
            cursor += span
        shots.append({"id": f's{b["index"]:03}', "description": b["source"].strip(),
                      "duration_ms": b["duration_ms"], "lines": lines, "ratio": ratio,
                      "turn": b["turn"], "risks": ["disclosure"] + (["speech"] if lines else [])})
    return shots


def _trials(shots):
    """Pick the fewest in a greedy cover, not a fixed number for each production."""
    needs = {risk for shot in shots for risk in shot["risks"]}
    picked = []
    while needs:
        candidate = max(shots, key=lambda s: len(set(s["risks"]) & needs))
        picked.append(candidate["id"])
        needs.difference_update(candidate["risks"])
    return picked or [shots[0]["id"]]


def _preview(ctx, shots, ratio, mock, dependencies):
    preview = ctx.step("preview", {"shots": shots, "ratio": ratio, "deps": dependencies},
                       lambda: media.animatic(ctx.root, shots, ratio))
    checked_file(ctx.root, preview)
    observation = ctx.step("preview:probe", {"media": preview, "deps": ["preview"]},
                           lambda: media.probe(ctx.root, preview["path"]))
    length = sum(s["duration_ms"] for s in shots)
    if not observation.get("frames_count") or abs(observation["duration_ms"]-length) > 125:
        raise Problem("preview", "预演没有完整覆盖分镜，尚未开始试拍。")
    ctx.evidence("preview:timing", {"simulation": mock, "duration_ms": length,
                                   "observed_ms": observation["duration_ms"],
                                   "order": [s["id"] for s in shots]})
    return preview


def _demo_take(ctx, shot, ratio):
    key = "shot:" + shot["id"]
    item = ctx.step(key, {"shot": shot, "ratio": ratio},
                    lambda: media.synthetic(ctx.root, shot, ratio))
    checked_file(ctx.root, item)
    spec = ctx.step(key + ":probe", {"media": item, "deps": [key]},
                    lambda: media.probe(ctx.root, item["path"]))
    if (not spec.get("mock") or not spec.get("has_audio") or
            abs(spec["video_duration_ms"] - shot["duration_ms"]) > 50):
        raise Problem("mock_shot", "模拟素材缺少标记、声音或时长不符，请检查本机媒体工具。")
    version = mark(ctx, key, reason="仅核验合成片段的规格、时长和模拟标识。", simulation=True)
    return dict(id=shot["id"], path=item["path"], sha256=item["sha256"], in_ms=0,
                out_ms=shot["duration_ms"], source_key=key, version=version)


def _timing(estimate, actual, *, exported=True):
    if estimate["low_ms"] <= actual <= estimate["high_ms"]:
        return
    reason = ("保留必要动作和结尾后，实际成片时长超出了您确认的范围。" if exported
              else "详细分镜中的动作和台词需要调整原预估范围，尚未开始拍摄。")
    err = Problem("reconfirm", reason)
    margin = max(1000, round(actual*.05 / 1000)*1000)
    err.proposal = dict(estimate, low_ms=max(1000, actual-margin), high_ms=actual+margin,
                        actual_ms=actual if exported else None, reason=reason,
                        options=["按新时长范围继续", "返回修改故事并重新预估", "取消制作"])
    raise err


def _validate_export(ctx, estimate, item, clips, mock, captions):
    ctx.check()
    spec = ctx.step("export:probe", {"video": item["video"], "digest": item["sha256"]},
                    lambda: media.probe(ctx.root, item["video"]))
    if ((spec["width"], spec["height"]) != media.SIZES[estimate["form"]["ratio"]]
            or spec["mock"] != mock or spec["duration_ms"] != item["duration_ms"]
            or not spec["has_audio"] or spec["video_codec"] != "h264" or spec["audio_codec"] != "aac"
            or bool(captions) != bool(item["srt"])):
        raise Problem("export", "导出文件的画幅、时长、声音或字幕核对失败，暂不能交付。")
    timeline = item["report"]["timeline"]
    if len(timeline) != len(clips):
        raise Problem("edit", "剪辑清单和最终镜头数量不一致。")
    for event, source in zip(timeline, clips):
        node = ctx.node(source["source_key"])
        if (not node or node["status"] != "passed" or node["version"] != source["version"]
                or any(event[k] != source[k] for k in ("id", "path", "sha256"))
                or any(abs(event[k] - source[k]) > 42 for k in ("in_ms", "out_ms"))):
            raise Problem("source", "最后剪辑使用的素材或区间未经核对，暂不能交付。")
        event.update(source_key=source["source_key"], version=source["version"])
    _timing(estimate, spec["duration_ms"])
    return item


def _demo(estimate, ctx, ratio):
    plan = estimate["plan"]
    shots = _mock_shots(plan, ratio)
    local(ctx, "board", {"shots": shots, "stop": plan["stop"], "style": estimate["style"]})
    _timing(estimate, sum(s["duration_ms"] for s in shots), exported=False)
    mark(ctx, "board", reason="模拟分镜沿用已确认的文字片段、时长和停点。", simulation=True)
    ctx.progress("分镜预演", 14)
    _preview(ctx, shots, ratio, True, ["board"])
    mark(ctx, "preview", reason="模拟预演时长和顺序已核对。", simulation=True)
    trials = _trials(shots)
    ctx.progress("模拟试拍", 30)
    takes = {}
    for candidates in ([s for s in shots if s["id"] in trials],
                       [s for s in shots if s["id"] not in trials]):
        if candidates:
            takes.update((v["id"], v) for v in ctx.parallel(candidates, lambda s: _demo_take(ctx, s, ratio)))
        ctx.progress("模拟制作", 66)
    clips = [takes[s["id"]] for s in shots]
    captions = []
    cursor = 0
    for shot in shots:
        captions.extend(dict(text=line["text"], start_ms=cursor+line["start_ms"], end_ms=cursor+line["end_ms"])
                        for line in shot["lines"])
        cursor += shot["duration_ms"]
    ctx.progress("剪辑与导出", 80)
    item = ctx.step("export", {"clips": clips, "captions": captions, "ratio": ratio, "mock": True,
                               "deps": [c["source_key"] for c in clips]},
                    lambda: media.finish(ctx.root, clips, ratio, captions, mock=True))
    ctx.progress("检查模拟文件", 95)
    item = _validate_export(ctx, estimate, item, clips, True, captions)
    item["report"].update(simulation=True, trials=trials, speech_review="not_performed",
                          subtitle_source="模拟预估时码；非实际对白", live_evidence=False)
    mark(ctx, "export", reason="仅验证模拟文件交付，不代表真实音画质量合格。", simulation=True)
    return item


def produce(estimate, ctx):
    ctx.check()
    ctx.progress("核对分镜", 4)
    ratio = estimate["form"]["ratio"]
    mock = ctx.config["mode"] == "mock"
    if estimate["plan"].get("simulation") is not mock:
        raise Problem("mode", "已确认的制作方式发生变化，请核对作品配置。")
    media.preflight()
    if mock:
        return _demo(estimate, ctx, ratio)
    from .rules.live import shoot
    return shoot(estimate, ctx, ratio)

