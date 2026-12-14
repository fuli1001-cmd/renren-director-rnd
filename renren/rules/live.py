"""Reference checks → timed rehearsal → representative takes → edit → release gates."""
from __future__ import annotations
from copy import deepcopy

from .. import media
from ..errors import Problem
from ..pipeline import _preview, _timing, _trials, _validate_export
from .contract import ask, checked_file, encoded, local, mark
from .board import first_frame_for, prepare, inspect, insist
from .references import assets, preflight, collect_sounds, narrator, request_media
from .sound import transcribe, speech_review


def _frames(rows, n, start=0, stop=None):
    source = [r for r in rows if start <= r["time_ms"] and (stop is None or r["time_ms"] < stop)]
    if len(source) <= n:
        return source
    return [source[round(i*(len(source)-1)/(n-1))] for i in range(n)]


def _review(ctx, key, frames, checks, data, deps, refs=(), complex=False):
    insist(len(frames)>=2,"镜头缺少可逐时核对的画面。","missing_frames")
    return inspect(ctx,key,dict(data,reference_image_count=len(refs)),checks,
                   deps=deps,images=list(refs)+[f["path"] for f in frames],
                   times=[f["time_ms"] for f in frames],complex=complex)


def _observe(ctx, key, item, dependencies, times=None):
    path = item.get("path") or item["video"]
    obs = ctx.step(key,{"path":path,"sha256":item["sha256"],"times":times,"deps":dependencies},
                   lambda:media.observe(ctx.root,path,times_ms=times))
    insist(obs["frames"],"没有读到可检查的实际画面。","missing_frames")
    return obs


def _rehearse(ctx, board, ratio):
    shots = board["shots"]
    dependencies = ["mapping:"+s["id"] for s in shots]
    preview = _preview(ctx, shots, ratio, False, dependencies)
    obs = _observe(ctx,"preview:observed",preview,["preview"])
    cursor = 0
    for shot in shots:
        end = cursor + shot["duration_ms"]
        frames = _frames(obs["frames"],20,max(0,cursor-650),end+650)
        wrong = _review(ctx, "preview:check:"+shot["id"],frames,
                        ["占位构图的先后顺序与揭晓","动作、对白和反应的可用时间","切点与停顿"],
                        {"storyboard":shot,"start_ms":cursor,"end_ms":end,
                         "note":"内部文字占位预演，不判断真实表演、身份或音色。"},
                        ["preview:observed"])
        if wrong:
            mark(ctx,"preview",issue="timing",reason=encoded(wrong),interval=[cursor,end])
            mark(ctx,"screenplay",issue="timing",reason=encoded(wrong),interval=[cursor,end])
            return False
        cursor = end
    mark(ctx,"preview",reason="可播放预演的镜序、台词和停顿已逐镜核查。")
    return True


def _instruction(shot, registry, ratio, style, board, *, ctx=None):
    uses = [registry[(r["asset"],r["view"])] for r in shot["uses"]]
    mapping = [dict(r,ref=i+1) for i,r in enumerate(shot["uses"])]
    first_frame = first_frame_for(shot)
    if first_frame:
        insist(ctx is not None and len(uses)==1,"首帧没有唯一、已核对的参考图。","reference_conflict")
        mapping[0]["role"] = "first_frame"
    cast = {c["name"]:c["voice"] for c in board["assets"] if c["kind"]=="character"}
    task = {k:shot[k] for k in ("description","subject","camera","blocking","geometry","cut","on_screen",
                               "states","state_at_cut","clues","cue","cue_ms","response","reaction_ms","sound","music")}
    task["lines"] = [dict(l,voice=cast[l["speaker"]]) for l in shot["lines"] if l["delivery"]=="native"]
    task["references"] = mapping
    task["palette"] = board["palette"]
    task["soundscape"] = board["soundscape"]
    task["visual_style"] = style
    prompt = ("只拍下述虚构剧情。依照参考图序号、约束和画幅；优先拍清关键动作发生的过程与结果，"
              "保持地标、持物和光照连续。只说 lines 的中文原话，按说话人、顺序和声源演绎；"
              "不说镜头说明、不加旁白、字幕或水印。按 sound 和 music 处理场内声音，不增加未要求的配乐。"
              + ("首帧就是参考图 1 的起始构图和状态；后续动作不可提前。"
                 if first_frame else "")
              + encoded(task))
    mapping_key = "mapping:"+shot["id"]
    payload = {"prompt":prompt,"ratio":ratio,"duration":shot["duration_ms"]//1000,"audio":shot["audio"],
               "refs":[{"path":r["path"],"role":"first_frame" if first_frame else "reference_image",
                        "type":"image"} for r in uses],"deps":[mapping_key]}
    if first_frame:
        review_key = mapping_key+":review"
        asset = uses[0]
        payload["deps"].append(review_key)
        if asset["sha256"] not in ctx.config.get("providers",{}).get("apimart",{}).get("media_refs",{}):
            # Durable input identity holds the image path, version and digest, never a short-lived URL.
            # Context independently verifies these stable references if it needs to
            # initiate a new submission; reading an already approved take is not an upload.
            payload["temporary_first_frame"] = dict(
                node=asset["key"],version=asset["version"],path=asset["path"],sha256=asset["sha256"],
                review=review_key,review_version=ctx.node(review_key)["version"])
            payload["refs"] = []
    return payload


def _target_times(s):
    points = {0,s["duration_ms"]-55}
    events = [s["cue_ms"],s["reaction_ms"]]
    for x in s["clues"]+s["lines"]:
        events.extend([x["start_ms"],(x["start_ms"]+x["end_ms"])//2,x["end_ms"]])
    for t in events:
        points.update(max(0,t+delta) for delta in (-210,-85,0,85,210) if t+delta<s["duration_ms"])
    points.update(range(0,s["duration_ms"],375))
    return sorted(points)


def _audit_take(ctx, key, item, s, prefix, style, refs, interval=None):
    obs = _observe(ctx,prefix+":observe",item,[key],_target_times(s))
    metrics = obs["measurements"]
    insist(not metrics["mock"],"真实拍摄不能使用预演或模拟片。","mock_source")
    insist(metrics["has_audio"] or not s["audio"],"本镜原声缺失，不能仅凭画面通过。","missing_audio")
    if s["audio"]:
        insist(metrics["voice_activity"] and metrics["sound_field"],"未能测得实际声场。","missing_audio")
    start, end = interval or [metrics["video_start_ms"],metrics["video_start_ms"]+metrics["video_duration_ms"]]
    lines = [l for l in s["lines"] if l["delivery"]=="native"]
    spoken = transcribe(ctx,prefix+":observe",obs,lines)
    if any(l["start_ms"]<start or l["end_ms"]>end for l in spoken):
        raise Problem("line_cut","剪点截断对白，需要重新核对该段。")
    data = {"shot":s,"style":style,"interval":[start,end],"observed_lines":spoken,
            "audio_levels":metrics["sound_field"][::4],"image_motion":metrics["frames"]}
    all_frames = _frames(obs["frames"],len(obs["frames"]),start,end)
    cap = 24-len(refs)
    frames = _frames(all_frames,cap)
    # Preserve denser samples near the plot reveal; include both sides of any event.
    if len(all_frames)>cap:
        anchors = set()
        for t in [s["cue_ms"],s["reaction_ms"]]+[c["start_ms"] for c in s["clues"]]:
            for offset in (-100,0,100):
                anchors.add(min(range(len(all_frames)),key=lambda i:abs(all_frames[i]["time_ms"]-t-offset)))
        selected = set(sorted(anchors)[:cap-2])|{0,len(all_frames)-1}
        for row in frames:
            if len(selected)>=cap:
                break
            selected.add(all_frames.index(row))
        frames = [all_frames[i] for i in sorted(selected)]
    checks = [s["question"],"身份、姿态、服装和视角","道具、布局和状态接续","触发、动作变化与可见结果",
              "说话者与听者、构图和切点"]
    if first_frame_for(s):
        checks.append("实际取用的首帧与已审核首帧图的开场构图、状态和揭晓顺序一致")
    if s["clues"]:
        checks.append("逐字抄录关键文字、可读时长和揭晓顺序")
    wrong = _review(ctx,prefix+":review",frames,checks,data,[prefix+":observe"],refs)
    return wrong, start, end, spoken


def _reuse_take(ctx, key, s, payload, refs, style):
    """A replacement view need not force a charge for an already compliant take."""
    current = ctx.node(key)
    if not current:
        return None
    span = ctx.node(key+":span")
    selected = key
    node = current
    if current["status"]=="failed" and span and span["status"]=="passed" and (
            span["result"]["origin"]==current["version"]):
        selected,node = key+":span",span
    evidence = next((r for r in node["evidence"] if r["issue"]=="ok"),None)
    if not evidence or "observed" not in evidence or node["status"] not in ("passed","review"):
        return None
    base = current["inputs"]
    if (base["prompt"].split("\n局部修正：")[0]!=payload["prompt"] or
            any(base[k]!=payload[k] for k in ("ratio","audio","duration"))):
        return None
    item = checked_file(ctx.root,current["result"])
    start, end = evidence["interval_ms"]
    if node["status"]=="review":
        if selected!=key:
            return None
        # Review prior physical bytes against the changed, already checked reference.
        obs = _observe(ctx,key+":retention",item,payload["deps"],_target_times(s))
        checks = ["核对旧素材是否符合新参考的身份和状态","逐镜动作、线索与现用约束"]
        if first_frame_for(s):
            checks.append("原视频实际首帧仍与已审核首帧图开场构图、状态和揭晓顺序一致")
        if _review(ctx,key+":retention:review",_frames(obs["frames"],24-len(refs),start,end),checks,
                   {"shot":s,"style":style,"original":node["version"]},payload["deps"],refs):
            return None
        ctx.retain(key,node["version"],{"reason":"旧素材与新视角参考逐时复核一致；保留原来源。",
                                         "review":ctx.node(key+":retention:review")["version"]})
    elif (base.get("temporary_first_frame")!=payload.get("temporary_first_frame") or
          (base["refs"] != payload["refs"] and current["deps"] != {
              k:ctx.node(k)["version"] for k in payload["deps"]})):
        return None
    return {"id":s["id"],"path":item["path"],"sha256":item["sha256"],"in_ms":start,
            "out_ms":end,"source_key":selected,"version":node["version"],"observed":evidence["observed"],
            "origin":current["version"]}


def _take(ctx, s, registry, ratio, style, board, *, corrective=""):
    key = "shot:"+s["id"]
    payload = _instruction(s,registry,ratio,style,board,ctx=ctx)
    refs = [registry[(r["asset"],r["view"])]["path"] for r in s["uses"]]
    if not corrective:
        kept = _reuse_take(ctx,key,s,payload,refs,style)
        if kept:
            return kept
    fix = corrective
    for _ in range(3):
        current = ctx.node(key)
        if not fix and current and current["status"]=="failed" and current["evidence"]:
            last = current["evidence"][-1]
            if last["issue"]=="take":
                fix = last["reason"]
        item = request_media(ctx,key,"video",payload,fix)
        wrong, start, end, spoken = _audit_take(ctx,key,item,s,key,style,refs)
        if wrong:
            # Do not discard an entire take because of a defective handle. Re-inspect a safe
            # interior in isolation before using it and retain the whole-take failure.
            stamps = [a["at_ms"] for a in wrong]
            left = max([start]+[t+250 for t in stamps if t<start+900])
            right = min([end]+[t-250 for t in stamps if t>end-900])
            salvage = (left>start or right<end) and right-left>=2500 and all(
                not left<=t<right for t in stamps) and all(
                left<=r["start_ms"] and r["end_ms"]<=right for r in spoken+s["clues"])
            fix = encoded(wrong)
            parent_version = mark(ctx,key,issue="take",reason=fix,interval=[0,s["duration_ms"]],
                                  metrics={"violations":len(wrong)},affected=stamps)
            if not salvage:
                continue
            part = key+":span"
            local(ctx,part,dict(path=item["path"],sha256=item["sha256"],origin=parent_version,
                                in_ms=left,out_ms=right),[key])
            wrong, start, end, spoken = _audit_take(ctx,part,item,s,part,style,refs,[left,right])
            if wrong:
                mark(ctx,part,issue="take",reason=encoded(wrong),interval=[left,right])
                continue
            source = part
        else:
            source = key
        version = mark(ctx,source,reason="已核对实际时序画面、引用与台词；组合后仍需整片复查。",
                       interval=[start,end],sha256=item["sha256"],observed=spoken)
        return {"id":s["id"],"path":item["path"],"sha256":item["sha256"],"in_ms":start,
                "out_ms":end,"source_key":source,"version":version,"observed":spoken,
                "origin":ctx.node(key)["version"]}
    raise Problem("shot_quality","本镜的同一问题仍未解决，已保留试拍和检查结果。")


def _produce(ctx,board,ratio,style,registry):
    shots = board["shots"]
    selected = _trials(shots)
    ctx.evidence("trial",{"ids":selected,"risks":{s["id"]:s["risks"] for s in shots}})
    ctx.progress("试拍关键镜头",35)
    result = {}
    for group in [[s for s in shots if s["id"] in selected],[s for s in shots if s["id"] not in selected]]:
        if group:
            result.update((c["id"],c) for c in ctx.parallel(group, lambda s:_take(ctx,s,registry,ratio,style,board)))
        ctx.progress("制作镜头",64)
    fresh = [result[s["id"]] for s in shots]
    master = ctx.node("master")
    if master and master["status"] in ("passed","done"):
        prior = master["inputs"]["clips"]
        if [(c["id"],c["version"]) for c in fresh]==[(c["id"],c["version"]) for c in prior]:
            return prior,selected
    return fresh,selected


def _tracks(ctx, board, clips, sounds):
    elapsed = 0
    bounds, dialogue, extras = {}, [], []
    for s,c in zip(board["shots"],clips):
        end = elapsed+c["out_ms"]-c["in_ms"]
        bounds.setdefault(s["beat"],[elapsed,end])[1] = end
        for n,line in enumerate(s["lines"]):
            if line["delivery"]!="narration":
                continue
            key = f'voice:{s["id"]}:{n}'
            voice = narrator(ctx.config)
            item = checked_file(ctx.root,ctx.call(key,"tts",{"text":line["text"],"voice":voice,
                                                            "deps":["plan:"+s["id"]]}))
            duration = media.probe(ctx.root,item["path"])["duration_ms"]
            a = elapsed+line["start_ms"]-c["in_ms"]
            insist(elapsed<=a and a+duration<=end,"旁白超出了本段画面，请调整停顿。","voice_length")
            extras.append({**item,"kind":"tts","start_ms":a,"end_ms":a+duration})
            dialogue.append({"start_ms":a,"end_ms":a+duration})
        for row in c["observed"]:
            delta = elapsed+c.get("audio_offset_ms",0)-c.get("audio_in_ms",c["in_ms"])
            dialogue.append({"start_ms":delta+row["start_ms"],"end_ms":delta+row["end_ms"]})
        elapsed = end
    for bed,sound in zip(board["beds"],sounds):
        start,end = bounds[bed["from_beat"]][0],bounds[bed["to_beat"]][1]
        music = sound["kind"]=="music"
        if not music:
            end = min(end,start+sound["duration_ms"])
        extras.append({**sound,"start_ms":start,"end_ms":end,"loop":music and end-start>sound["duration_ms"]})
    return extras, sorted(dialogue,key=lambda x:x["start_ms"])


def _render(ctx,board,clips,sounds,ratio):
    tracks,dialogue = _tracks(ctx,board,clips,sounds)
    return ctx.step("master", {"clips":clips,"dialogue":dialogue,"tracks":tracks,"ratio":ratio,
                    "deps":[c["source_key"] for c in clips]},
                    lambda:media.finish(ctx.root,clips,ratio,[],dialogue=dialogue,extras=tracks,mock=False))



EDIT = {"choice":("trim","audio","color","retake","missing"),"reason":str,
        "trim_start_ms":int,"trim_end_ms":int,"audio_offset_ms":int,"gain_db":float,
        "brightness":float,"contrast":float,"saturation":float}


def _edit(ctx, clips, index, problems, s, board, ratio, style, registry, estimate):
    clip = clips[index]
    change = ask(ctx,"recut:"+s["id"],
        "依据该镜头的实测问题和已选范围，优先保留现有素材，以毫秒估计应从起点和终点各裁掉多少；"
        "仅在画外声音可以提前进入或延续且不截词时才整体移动声音。色彩按现场匹配，不改变剧情中的灯光。"
        "确实无法从已有素材恢复时才建议单镜补拍。没有足够证据给出修复时填 missing。"
        "不调整的参数取裁切0、偏移0、增益0、亮度0、对比度和饱和度1。",
        {"shot":s,"issues":problems,"range":[clip["in_ms"],clip["out_ms"]],"spoken":clip["observed"]},
        EDIT,deps=["master"])
    action = change["choice"]
    insist(action!="missing" and change["reason"].strip(),
           "切点出现疑问，缺少足够依据安全重剪。","edit_evidence")
    original = dict(clip)
    if action=="trim":
        a,b = change["trim_start_ms"],change["trim_end_ms"]
        insist(a>=0 and b>=0 and a+b>0,"需重新核对建议裁切范围。","unsafe_edit")
        clip["in_ms"] += a
        clip["out_ms"] -= b
        insist(clip["in_ms"]<clip["out_ms"] and all(
            clip["in_ms"]<=p["start_ms"] and p["end_ms"]<=clip["out_ms"]
            for p in s["clues"]+clip["observed"]), "裁切可能删掉线索或半句台词，已停止。","unsafe_edit")
        _timing(estimate,sum(c["out_ms"]-c["in_ms"] for c in clips),exported=False)
    elif action=="color":
        insist(abs(change["brightness"])<=.18 and all(.7<=change[k]<=1.3 for k in ("contrast","saturation")),
               "建议的调色幅度过大，不能确认剧情用色。","unsafe_edit")
        clip.update({k:change[k] for k in ("brightness","contrast","saturation")})
    elif action=="audio":
        offset = change["audio_offset_ms"]
        insist(abs(change["gain_db"])<=12 and abs(offset)<=1000 and
               (not offset or not any(l["visible"] for l in s["lines"])) and
               (index or offset>=0) and (index<len(clips)-1 or offset<=0),
               "声音调整可能导致错口型或截断，需核对剪点。","unsafe_edit")
        clip.update(gain_db=change["gain_db"],audio_offset_ms=offset)
    elif action=="retake":
        # Only a current, measured, local failure can cause a chargeable retake.
        mark(ctx,clip["source_key"],issue="continuity",reason=encoded(problems),
             interval=[clip["in_ms"],clip["out_ms"]])
        clips[index] = _take(ctx,s,registry,ratio,style,board,corrective=encoded(problems))
    clips[index].setdefault("approved_ms",[clips[index]["in_ms"],clips[index]["out_ms"]])
    insist(original!=clips[index],"既有素材尚不能解决这个切点的问题。","edit_evidence")
    ctx.evidence("recut",{"id":s["id"],"before":original,"after":clips[index],"decision":change})


def _adjust_length(estimate,board,clips,actual):
    """Use only previously accepted source handles; never pad, slow down or cut the ending."""
    low,high = estimate["low_ms"],estimate["high_ms"]
    if low<=actual<=high:
        return None
    revised = deepcopy(clips)
    if actual < low:
        # Restore previously trimmed space, not material outside a checked subspan.
        need = low-actual+42
        for c in revised:
            a,b = c["approved_ms"]
            n = min(max(0,c["in_ms"]-a),need)
            c["in_ms"]-=n
            need-=n
            n = min(max(0,b-c["out_ms"]),need)
            c["out_ms"]+=n
            need-=n
    else:
        need = actual-high+42
        for s,c in zip(board["shots"][:-1],revised[:-1]):
            latest = max([s["reaction_ms"]+650]+[v["end_ms"]+300 for v in c["observed"]+s["lines"]+s["clues"]])
            n = min(350,need,max(0,c["out_ms"]-max(latest,c["in_ms"]+1500)))
            c["out_ms"]-=n
            need-=n
    if need>0 or revised==clips:
        return None
    return revised


def _screen(ctx,board,master,style,obs,key,lines,*,captions=False):
    timeline = master["report"]["timeline"]
    frames = obs["frames"]
    field = obs["measurements"]["sound_field"]
    problems = []
    continuity = []
    for index,(s,cut) in enumerate(zip(board["shots"],timeline)):
        a,b = cut["start_ms"],cut["end_ms"]
        checks = ["与前后镜头的因果、人物位置、持物和方向","身份和整体色光","声源事件与反应次序",s["question"]]
        if s["clues"]:
            checks.append("逐字抄录画面线索、检查原意、遮挡和阅读时长")
        if captions:
            checks.append("字幕内容、阅读时间、安全区和重要信息避让")
        data = {"style":style,"shot":s,"range":[a,b],"previous":continuity[-1:] or None,
                "next":board["shots"][index+1:index+2],"lines":[l for l in lines if a<=l["start_ms"]<b],
                "measurements":[r for r in field if a-500<=r["time_ms"]<b+500][::2]}
        deps = [key]
        refs = []
        if first_frame_for(s):
            mapping = "mapping:"+s["id"]
            selected = ctx.node(mapping)["result"]["references"]
            insist(len(selected)==1,"最终剪辑缺少已审的首帧参考。","reference_conflict")
            refs.append(checked_file(ctx.root,selected[0])["path"])
            deps.append(mapping+":review")
            checks.append("最终剪辑切入的第一帧与已核对首帧图的构图和初始状态一致")
        shown = _frames(frames,24-len(refs),max(0,a-1200),b+1200)
        verdict = key+":cut:"+s["id"]
        bad = _review(ctx,verdict,shown,checks,data,deps,refs)
        if bad:
            problems.append((index,bad))
        continuity.append({"id":s["id"],"scene":s["scene"],"range":[a,b],
                           "answers":ctx.node(verdict)["result"]["findings"]})
    if not problems:
        global_checks = ["故事是否讲到既定停点、没有解释原作留白","跨场身份、服饰、道具与场景状态",
                         "观众得知关键事实的顺序与反应是否连贯","有无漏拍、提前泄露或重复动作"]
        bad = _review(ctx,key+":continuity",_frames(frames,24),global_checks,
                      {"story":board["confirmed_story"],"style":style,"measured":continuity},
                      [key],complex=len(board["scenes"])>1)
        if bad:
            at = bad[0]["at_ms"]
            j = next((i for i,c in enumerate(timeline) if c["start_ms"]<=at<c["end_ms"]),None)
            insist(j is not None,"整片问题未能定位到具体镜头，不能自动重拍。","edit_evidence")
            problems.append((j,bad))
    return problems


def _captions(lines,board,timeline):
    captions = []
    for line in lines:
        blocked = set()
        for s,c in zip(board["shots"],timeline):
            for clue in s["clues"]:
                if line["start_ms"] < c["start_ms"]-c["in_ms"]+clue["end_ms"] and (
                        line["end_ms"] > c["start_ms"]-c["in_ms"]+clue["start_ms"]):
                    blocked.add(clue["area"])
        insist(not {"top","bottom"}.issubset(blocked),"字幕会挡住画面中的关键信息，需调整画面。","subtitle_area")
        captions.append(dict(text=line["text"],start_ms=line["start_ms"],end_ms=line["end_ms"],
                             position="top" if "bottom" in blocked else "bottom"))
    return captions


def _check_sound(ctx,board,obs,lines,master):
    stats = obs["measurements"]
    insist(stats["sound_field"] and stats["voice_activity"],"没有取得最终混音的实测数据。","sound_review")
    evidence = speech_review(ctx,master["video"],lines,"master:observe")
    events = []
    for s,cut in zip(board["shots"],master["report"]["timeline"]):
        a,b = cut["start_ms"],cut["end_ms"]
        field = [r for r in stats["sound_field"] if a<=r["time_ms"]<b]
        insist(field,"没有取得当前镜头的声音观测。","sound_review")
        peak = max(max(r["left_dbfs"],r["right_dbfs"]) for r in field)
        if s["audio"] and s["lines"]:
            insist(peak>-64,"本镜需要原声，却只测到静音。","sound_review")
        events.append({"id":s["id"],"interval_ms":[a,b],"peak_frame_dbfs":peak,
                      "source":cut["sha256"],"audio":s["audio"],"sound":s["sound"]})
    ctx.evidence("sound:checks",{"lines":evidence,"events":events,"mix":master["report"]["loudness"]})
    # Energy is not proof of the identity/direction of a required sound or music.
    # Without independent listening evidence, a silent take may pass but a scene
    # relying on a particular sound to convey information must not.
    for s,event in zip(board["shots"],events):
        if not s["sound_essential"]:
            continue
        a,b = event["interval_ms"]
        target = a+s["cue_ms"]
        verified = [v for v in master["report"].get("extras",[]) if v["kind"]=="sfx" and
                    v["start_ms"]-200<=target<v["end_ms"]+200 and v.get("reviewed") and v.get("sha256")]
        insist(verified and event["peak_frame_dbfs"]>-64,
               "缺少剧情音效对应的授权素材、混音时点或声音证据。","listening_required")
    return evidence


def shoot(estimate, ctx, ratio):
    style = estimate["style"]
    for _ in range(3):
        board = prepare(ctx, estimate, ratio)
        board["confirmed_story"] = estimate["plan"]
        ctx.progress("检查参考与制作条件",12)
        mapped = preflight(ctx,board,ratio,style)
        sounds = collect_sounds(ctx,board["beds"])
        registry = assets(ctx,board,ratio,style,mapped)
        ctx.progress("预演镜序和节奏",24)
        if _rehearse(ctx,board,ratio):
            break
    else:
        raise Problem("preview_timing","预演仍不能清楚展示故事转折，未提交视频制作。")
    clips,trial_ids = _produce(ctx,board,ratio,style,registry)
    for c in clips:
        c.setdefault("approved_ms",[c["in_ms"],c["out_ms"]])
    expected = [l for s in board["shots"] for l in s["lines"]]
    ctx.progress("剪辑和核对实际声音",78)
    for _ in range(3):
        master = _render(ctx,board,clips,sounds,ratio)
        adjusted = _adjust_length(estimate,board,clips,master["duration_ms"])
        if adjusted:
            ctx.evidence("duration:recut",{"actual_ms":master["duration_ms"],"before":clips,"after":adjusted})
            clips = adjusted
            master = _render(ctx,board,clips,sounds,ratio)
        obs = _observe(ctx,"master:observe",master,["master"])
        lines = transcribe(ctx,"master:observe",obs,expected)
        problems = _screen(ctx,board,master,style,obs,"master:observe",lines)
        if not problems:
            break
        index, failures = problems[0]
        _edit(ctx,clips,index,failures,board["shots"][index],board,ratio,style,registry,estimate)
    else:
        raise Problem("rough_cut","粗剪仍有问题，已保留镜头和复核记录。")
    _timing(estimate,master["duration_ms"])
    audio = _check_sound(ctx,board,obs,lines,master)
    mark(ctx,"master",reason="已检查每个切点、全片时序和实际混音。")
    ctx.progress("检查成片",92)
    captions = _captions(lines,board,master["report"]["timeline"])
    if captions:
        item = ctx.step("export",{"master":master["sha256"],"captions":captions,"deps":["master"]},
                          lambda:media.burn(ctx.root,master,captions))
        actual = _observe(ctx,"export:observe",item,["export"])
        from ..storage import private_file, fingerprint
        insist(fingerprint(private_file(ctx.root,actual["audio"]))==fingerprint(private_file(ctx.root,obs["audio"])),
               "烧录字幕后音轨发生变化，原来的时码不能直接沿用。","audio_changed")
        bad = _screen(ctx,board,item,style,actual,"export:observe",lines,captions=True)
        insist(not bad,"最终画面或字幕还有问题，已保留原始混音与时码。","final_screen")
    else:
        item = local(ctx,"export",deepcopy(master),["master"])
    _validate_export(ctx,estimate,item,clips,False,captions)
    item["report"].update(simulation=False,trials=trial_ids,voice_checks=audio,
                          subtitle_source="stable_asr" if captions else "not_applicable")
    mark(ctx,"export",reason="已复核导出的画幅、时长、剪辑来源与适用的字幕。")
    return item

