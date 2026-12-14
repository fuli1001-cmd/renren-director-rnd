"""Only request views actually shot. Never send model-supplied paths or unverified media."""
from __future__ import annotations
import json
from pathlib import Path
import shutil
from uuid import uuid4
from .. import audio, providers, media
from ..errors import Problem
from ..storage import private_file, fingerprint
from .contract import checked_file, local, mark, encoded
from .board import first_frame_for, inspect, insist


FIRST_FRAME_CHECKS = ("首帧构图、起始状态和揭晓时点",
                      "仅有应用生成的虚构画面，不含真人肖像、第三方素材、用户照片、商标或水印")


def _asset_spec(card, view, ratio, style):
    return {"identity":{k:v for k,v in card.items() if k!="views"},"view":view,"style":style,"ratio":ratio}


def _mapped_assets(ctx, board, ratio, style):
    """Only a current, approved version with a real SHA can use the old asset route."""
    configured = ctx.config.get("providers",{}).get("apimart",{}).get("media_refs",{})
    if not configured or ctx.config.get("video_provider","apimart") != "apimart":
        return {}
    wanted = {(r["asset"],r["view"]) for s in board["shots"] for r in s["uses"]}
    matched = {}
    for i, card in enumerate(board["assets"]):
        for j, view in enumerate(card["views"]):
            pair = card["name"],view["view"]
            if pair not in wanted:
                continue
            key = f"asset:{i}:{j}"
            brief, source = ctx.node(key+":brief"),ctx.node(key)
            if (brief and brief["result"]==_asset_spec(card,view,ratio,style) and
                    source and source["status"]=="passed" and
                    source["deps"].get(key+":brief")==brief["version"] and
                    source["result"].get("sha256") in configured):
                item = checked_file(ctx.root,source["result"])
                matched[pair] = dict(item,key=key,version=source["version"])
    return matched


def _exact_passed_opening(ctx, shot):
    """A closed transport path must not prevent reading a shot already made with it."""
    key = "shot:"+shot["id"]
    take = ctx.node(key)
    plan, mapping = "plan:"+shot["id"],"mapping:"+shot["id"]
    review = mapping+":review"
    if not take or take["status"]!="passed":
        return None
    proof = take["inputs"].get("temporary_first_frame")
    if not proof or proof["review"]!=review:
        return None
    plan_node, map_node, review_node, image = (ctx.node(n) for n in (plan,mapping,review,proof["node"]))
    if (not all([plan_node,map_node,review_node,image]) or
            plan_node["result"]["shot"] != shot or
            map_node["status"]!="passed" or
            map_node["deps"].get(plan)!=plan_node["version"] or
            review_node["status"]!="passed" or review_node["version"]!=proof["review_version"] or
            review_node["deps"].get(mapping)!=map_node["version"] or
            image["status"]!="passed" or image["version"]!=proof["version"] or
            proof["sha256"]!=image["result"].get("sha256") or
            take["deps"]!={mapping:map_node["version"],review:review_node["version"]}):
        return None
    checked_file(ctx.root,image["result"])
    checked_file(ctx.root,take["result"])
    return key


def preflight(ctx, board, ratio, style):
    provider = getattr(getattr(ctx, "studio", None), "providers", providers)
    cfg = ctx.config
    mapped = _mapped_assets(ctx,board,ratio,style)
    for shot in board["shots"]:
        if shot["sound_essential"] and not any(
                b["kind"]=="sfx" and b["from_beat"]<=shot["beat"]<=b["to_beat"] for b in board["beds"]):
            raise Problem("listening_required","这段故事依赖特定声音才能理解。现有工具不能听辨该原生音效，已在生成素材前停止。")
        frame = first_frame_for(shot)
        refs = []
        for use in shot["uses"]:
            keep = mapped.get((use["asset"],use["view"]))
            ref = {"type":"image","role":"first_frame" if frame else "reference_image"}
            if keep:
                ref["sha256"] = keep["sha256"]
            elif frame:
                ref["temporary_upload"] = True
            refs.append(ref)
        provider.preflight_reference_plan(cfg, refs)
        video = {"duration":shot["duration_ms"]//1000, "ratio":ratio, "audio":shot["audio"],
                 "refs":[dict(r,path="provider-results/dry.png") for r in refs],"prompt":shot["description"]}
        if frame:
            reuse = _exact_passed_opening(ctx,shot) if refs[0].get("temporary_upload") else None
            ctx.preflight("video",video,**({"reuse_key":reuse} if reuse else {}))
        else:
            provider.preflight(cfg,"video",video)
        for line in shot["lines"]:
            if line["delivery"] == "narration":
                provider.preflight(cfg,"tts",{"text":line["text"], "voice":narrator(cfg)})
        if shot["audio"] or shot["lines"]:
            provider.preflight(cfg,"asr",{"path":"planned.wav"})
    visual = {"instructions":"检查画面","images":["planned"],"input":"检查"}
    provider.preflight(cfg,"vision",visual)
    if len(board["scenes"]) > 1:
        # Final cross-scene review examines actual frames, unlike the earlier text-only board review.
        provider.preflight(cfg,"vision",dict(visual,complex=True))
    wanted = {(r["asset"],r["view"]) for s in board["shots"] for r in s["uses"]}
    need_generate = need_edit = False
    for card in board["assets"]:
        ordered = [(card["name"],v["view"]) for v in card["views"]
                   if (card["name"],v["view"]) in wanted]
        if ordered:
            need_generate |= ordered[0] not in mapped
            need_edit |= any(pair not in mapped for pair in ordered[1:])
    if need_generate:
        provider.preflight(cfg,"image",{"prompt":"视角","ratio":ratio})
    if need_edit:
        provider.preflight(cfg,"image",{"prompt":"补充视角","images":["planned"],"ratio":ratio})
    return mapped


def narrator(cfg):
    voices = cfg.get("providers",{}).get("tts",{}).get("voices",[])
    insist(voices,"本片需要单独旁白，请先配置核验过的旁白音色。","missing_voice")
    return voices[0]


def collect_sounds(ctx, plan):
    if not plan:
        return []
    try:
        manifest = Path(ctx.config.get("sound_library") or "")
        insist(manifest.is_absolute() and manifest.is_file() and not manifest.is_symlink(),
               "这部作品需要外加音效或配乐，请配置已审核的本地素材清单。","sound_library")
        base = manifest.parent.resolve(strict=True)
        rows = json.loads(manifest.read_text("utf-8-sig"))
        result = []
        for i, bed in enumerate(plan):
            item = audio.select_asset(rows, bed["kind"], bed["tags"])
            src = private_file(base,item["path"])
            insist(fingerprint(src)==item["sha256"],"声音素材的版本已改变，请核对清单。","sound_digest")
            # Copy only the selected, verified bytes. No shared file is renamed or deleted.
            def copy():
                name = "sound-"+uuid4().hex+".audio"
                with src.open("rb") as stream, (ctx.root/name).open("xb") as out:
                    shutil.copyfileobj(stream,out)
                clip = checked_file(ctx.root, dict(item,path=name))
                details = media.probe(ctx.root,name)
                insist(details["has_audio"] and abs(details["duration_ms"]-item["duration_ms"])<=50,
                       "声音素材的实测时长与清单不一致。","sound_digest")
                return clip
            result.append(ctx.step(f"bed:{i}", {"id":item["id"],"version":item["version"],
                          "sha256":item["sha256"],"license":item["license"],"selection":bed}, copy))
        return result
    except (TypeError,ValueError,OSError,AttributeError,KeyError):
        raise Problem("sound_library","外加音效或配乐清单、许可或文件无效，请核对。") from None


def request_media(ctx, key, kind, payload, correction=""):
    """Resume from the last targeted instruction, not an older failed prompt."""
    head = ctx.node(key)
    prefix = payload["prompt"]+"\n局部修正："
    if correction:
        payload = dict(payload,prompt=prefix+correction)
    elif head and head["status"] != "review":
        old = head["inputs"].get("prompt","")
        if old.startswith(prefix):
            payload = dict(payload,prompt=old)
    return checked_file(ctx.root,ctx.call(key,kind,payload))


def assets(ctx, board, ratio, style, mapped):
    wanted = {(r["asset"],r["view"]) for s in board["shots"] for r in s["uses"]}
    openings = {(frame["asset"],frame["view"]) for s in board["shots"]
                if (frame:=first_frame_for(s))}

    def build(pair):
        idx, card = pair
        family = {}
        base = None
        for j, view in enumerate(card["views"]):
            idxview = (card["name"],view["view"])
            if idxview not in wanted:
                continue
            key = f"asset:{idx}:{j}"
            spec = _asset_spec(card,view,ratio,style)
            local(ctx,key+":brief",spec)
            deps = [key+":brief"]
            payload = {"prompt":"同一虚构世界的规范参考图。场景画空景，空间方向不颠倒；保留既有细节，只改变指定视角。"
                       + encoded(spec), "ratio":ratio, "deps":deps}
            if idxview in openings:
                payload["prompt"] += ("这也是指定镜头的实际起始画面：把视角说明中的构图、景别、光照和初态画在图中，"
                                      "不得提前出现随后才发生的内容。只画虚构空景，不加人像、品牌、第三方作品或水印。")
            if base:
                deps.append(base["key"])
                payload["images"] = [base["path"]]
            fix = ""
            for _ in range(3):
                keep = mapped.get(idxview)
                if keep:
                    state = ctx.node(key)
                    insist(state and state["status"]=="passed" and state["version"]==keep["version"],
                           "已核验参考图的版本发生改变，不能继续提交。","source_digest")
                    item = checked_file(ctx.root,state["result"])
                else:
                    item = request_media(ctx,key,"image",payload,fix)
                checks = ["身份、轮廓、材质及视角细节","空间、光照和可变状态约束","核对原图与新视角" if base else "参考能否清楚辨认"]
                wrong = inspect(ctx,key+":review",spec,checks,deps=[key],
                                images=payload.get("images",[])+[item["path"]])
                if not wrong:
                    version = mark(ctx,key,reason="规范参考已与本片设定及所需视角核对。",sha256=item["sha256"])
                    family[idxview] = dict(item,version=version,key=key)
                    base = base or family[idxview]
                    break
                if keep:
                    raise Problem("asset_review","已配置的同版本参考图不符合当前构图，未更换资产或提交视频。")
                mark(ctx,key,issue="identity",reason=encoded(wrong),metrics={"violations":len(wrong)})
                fix = encoded(wrong)
            else:
                raise Problem("asset_review","参考素材仍存在明显矛盾，尚未拍摄相关镜头。")
        return family

    registry = {}
    for row in ctx.parallel(list(enumerate(board["assets"])),build):
        registry.update(row)
    for shot in board["shots"]:
        chosen = [dict(**r,**registry[(r["asset"],r["view"])]) for r in shot["uses"]]
        key = "mapping:"+shot["id"]
        local(ctx,key,{"references":chosen}, ["plan:"+shot["id"]]+[r["key"] for r in chosen])
        checks = ["各参考用途与可变项","地标、走位和剧情当前状态","道具与角色多角度能否共存"]
        deps = [key]
        if first_frame_for(shot):
            checks.extend(FIRST_FRAME_CHECKS)
            deps.extend(r["key"] for r in chosen)
        problems = inspect(ctx,key+":review",{"shot":shot, "style":style},checks,
                           images=[r["path"] for r in chosen],deps=deps)
        if problems:
            mark(ctx,key,issue="reference_conflict",reason=encoded(problems))
            raise Problem("reference_conflict","镜头参考之间存在冲突，请先核对对应视角；未生成视频。")
        mark(ctx,key,reason="本镜引用清单已逐项核对。")
    return registry

