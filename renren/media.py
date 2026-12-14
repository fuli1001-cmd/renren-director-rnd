"""Offline edit suite. FFmpeg operates only on local, validated media.
All public paths are relative to one work's private directory. Outputs become
visible together after successful, verified rendering, never in place.
"""
from __future__ import annotations

from contextlib import contextmanager
from fractions import Fraction
from functools import wraps, lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unicodedata
import uuid

from . import audio
from .audio import ms, num
from .errors import Problem

FPS = 24
SIZES = {"9:16": (720, 1280), "16:9": (1280, 720)}
MOCK = "人人导演 · 模拟演示，不是模型生成的成片"
PREVIEW = "人人导演 · 分镜预演，不是成片"
FORMATS = "mov,wav,mp3,flac,aac,ogg"
X264 = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-threads:v", "2", "-pix_fmt", "yuv420p", "-video_track_timescale", "24000"]
AAC = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]


def _public(fn):
    @wraps(fn)
    def safe(root, *args, **kwargs):
        try:
            if Path(root).is_symlink():
                raise Problem("media_path", "不允许从目录链接读写作品。")
            return fn(Path(root).resolve(strict=True), *args, **kwargs)
        except Problem:
            raise
        except (ValueError, KeyError, TypeError, OverflowError, ZeroDivisionError, IndexError) as e:
            raise Problem("media_invalid", "媒体参数、时间信息或剪辑清单不完整，请核对。") from e
        except OSError as e:
            raise Problem("media_io", "无法读写作品文件，请检查剩余空间、文件完整性和目录权限。") from e
    return safe


def _size(ratio):
    if ratio not in SIZES:
        raise Problem("media_ratio", "仅支持 9:16 和 16:9 两种画幅。")
    return SIZES[ratio]


def _hash(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def _local(root, name, expected=None):
    if (not isinstance(name, str) or not name or ':' in name or '\\' in name
            or any(ord(c) < 32 for c in name) or any(p in ('', '.', '..') for p in name.split('/'))):
        raise Problem("media_path", "媒体必须来自本作品目录。")
    path = root
    for part in name.split('/'):
        path /= part
        if path.is_symlink():
            raise Problem("media_path", "不允许使用符号链接形式的媒体文件。")
    if not path.is_file() or path.stat().st_nlink != 1 or not path.stat().st_size:
        raise Problem("media_missing", "媒体文件缺失、为空或并非独立文件。")
    if expected is not None and (not re.fullmatch("[0-9a-f]{64}", expected)
                                 or _hash(path) != expected):
        raise Problem("media_digest", "媒体文件与审核记录中的摘要不一致，已停止使用。")
    return path


@contextmanager
def _stage(root):
    dest = root / ("media-" + uuid.uuid4().hex)
    with tempfile.TemporaryDirectory(prefix=".working-", dir=root) as tmp:
        tmp = Path(tmp)
        (tmp / "out").mkdir(mode=0o700)
        yield tmp, dest.name + '/'
        (tmp / "out").rename(dest)


def _call(args, cwd, seconds=120):
    env = {k: v for k,v in os.environ.items() if k in
           ('PATH','HOME','LANG','SYSTEMROOT','WINDIR','TMP','TEMP','TMPDIR','LD_LIBRARY_PATH')}
    env.update(LC_ALL="C", AV_LOG_FORCE_NOCOLOR="1")
    try:
        p = subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=seconds, env=env)
    except FileNotFoundError as e:
        raise Problem("media_tools", "缺少 FFmpeg、ffprobe 或 fontconfig，请按安装说明补齐。") from e
    except subprocess.TimeoutExpired as e:
        raise Problem("media_timeout", "本机处理媒体超时，请检查计算资源后再试。") from e
    if p.returncode:
        if b'No space left' in p.stderr:
            raise Problem("media_space", "本地磁盘空间不足，请清理空间后继续。")
        if b'No such filter' in p.stderr or b'Unknown encoder' in p.stderr:
            raise Problem("media_tools", "需要含 libx264、AAC 和 libass 的完整版 FFmpeg。")
        raise Problem("media_process", "媒体处理失败，请检查文件是否可解码、FFmpeg 组件和可用资源。")
    return p


def _ff(tmp, args, info=False, seconds=180):
    return _call(["ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-y", "-xerror",
                  "-loglevel", "info" if info else "error", "-filter_threads", "2",
                  "-filter_complex_threads", "2", *args], tmp, seconds)


def _input(path):
    return ["-threads", "2", "-protocol_whitelist", "file", "-format_whitelist", FORMATS,
            "-max_pixels", "33554432", "-i", str(path)]


def _details(path):
    fields = ("format=start_time,duration:format_tags=comment:"
              "stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,"
              "start_time,duration,nb_frames,channels,sample_rate,pix_fmt")
    result = _call(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                    "-format_whitelist", FORMATS, "-max_pixels", "33554432", "-show_entries", fields, "-of", "json",
                    str(path)], path.parent, 30)
    data = json.loads(result.stdout)
    fmt = data["format"]
    streams = data["streams"]
    v = next((s for s in streams if s["codec_type"] == "video"), {})
    a = next((s for s in streams if s["codec_type"] == "audio"), {})
    length = round(float(fmt["duration"]) * 1000)
    t0 = float(fmt.get("start_time", 0))

    def offset(s):
        return round((float(s.get("start_time", t0)) - t0) * 1000) if s else None

    def duration(s):
        return round(float(s['duration'])*1000) if s.get('duration') else length - (offset(s) or 0)
    fps = v.get('avg_frame_rate')
    if not fps or fps == '0/0':
        fps = v.get('r_frame_rate', '0')
    if length <= 0 or not (a or v) or v.get("width",0)*v.get("height",0) > 33554432:
        raise Problem("media_format", "文件没有有效媒体流，或分辨率超过本机安全解码范围。")
    return {"width":v.get('width',0), "height":v.get('height',0),
            "fps":float(Fraction(fps)), "duration_ms":length,
            "has_audio":bool(a), "audio_start_ms":offset(a), "video_start_ms":offset(v),
            "audio_duration_ms":duration(a) if a else 0, "video_duration_ms":duration(v) if v else 0,
            "video_codec":v.get("codec_name"), "audio_codec":a.get("codec_name"),
            "channels":a.get("channels",0), "sample_rate":int(a.get('sample_rate',0)),
            "frames_count":int(v.get('nb_frames',0)), "pixel_format":v.get("pix_fmt"),
            "mock":fmt.get("tags",{}).get("comment") in (MOCK, PREVIEW)}


@_public
def probe(root, path):
    return _details(_local(root, path))


def _artifact(tmp, prefix, name):
    return {"path":prefix+name, "sha256":_hash(tmp/"out"/name)}


@lru_cache(maxsize=1)
def _font():
    result = _call(["fc-list", ":lang=zh-cn", "family"], Path.cwd())
    families = result.stdout.decode('utf8','replace').splitlines()
    names = sorted(n for n in families if re.fullmatch(r"[\w .-]+", n))
    if not names:
        raise Problem("media_font", "找不到中文字体，请安装 fonts-noto-cjk 后重试。")
    return "Noto Sans CJK SC" if "Noto Sans CJK SC" in names else names[0]


def preflight():
    """No external providers or work files needed."""
    _font()
    for tool in ("ffprobe", "ffmpeg"):
        _call([tool, "-version"], Path.cwd())
    filters = _call(["ffmpeg", "-hide_banner", "-filters"], Path.cwd()).stdout
    encoders = _call(["ffmpeg", "-hide_banner", "-encoders"], Path.cwd()).stdout
    if (any(f not in filters for f in (b' ass ', b' loudnorm ', b' showinfo '))
            or any(e not in encoders for e in (b' libx264 ', b' aac '))):
        raise Problem("media_tools", "请安装含 libass、libx264、AAC、loudnorm 的 FFmpeg。")
    return True


def _clock(t, ass=False):
    n = (t+5)//10 if ass else t
    sec, frac = divmod(n, 100 if ass else 1000)
    minutes, sec = divmod(sec,60)
    hour, minute = divmod(minutes,60)
    return (f"{hour}:{minute:02d}:{sec:02d}.{frac:02d}" if ass else
            f"{hour:02d}:{minute:02d}:{sec:02d},{frac:03d}")


def _text(text):
    # Never allow ASS overrides, line injection or raw markup in a sidecar.
    if not isinstance(text, str):
        raise Problem("caption_text", "字幕或分镜说明不是文本。")
    return ' '.join(''.join(' ' if unicodedata.category(c).startswith('C') else c
                            for c in text).split())


def _ass_text(raw):
    return raw.translate(str.maketrans({"\\":'＼','{':'｛','}':'｝'}))


def _wrap(text, cols):
    """Full-width characters count as one, half-width as half. Prefer punctuation."""
    rows = []
    while text:
        n = fav = 0
        for i,c in enumerate(text):
            n += 2 if unicodedata.east_asian_width(c) in "WF" else 1
            if n > cols * 2:
                i = fav or i
                rows.append(text[:i].strip())
                text = text[i:].lstrip()
                break
            if c in '，。？！…；、,!? ' and n >= cols:
                fav = i+1
        else:
            rows.append(text)
            break
    return rows


def _ass_header(w, h):
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
ScaledBorderAndShadow: yes
WrapStyle: 2
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,{_font()},42,&H00FFFFFF,&H000000FF,&H00161415,&H90101010,0,0,0,0,100,100,0,0,1,2.3,1,2,0,0,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _event(start, stop, value, layer=0):
    return f"Dialogue: {layer},{_clock(start,True)},{_clock(stop,True)},Main,,0,0,0,,{value}\n"


def _captions(tmp, subtitles, total, w, h):
    end = 0
    events = [_ass_header(w,h)]
    rows = []
    for line in subtitles:
        start, stop = ms(line["start_ms"]), ms(line["end_ms"])
        body = _text(line['text'])
        pos = line.get("position", "bottom")
        if not body or not (end <= start < stop <= total) or pos not in ("top","bottom"):
            raise Problem("caption_bounds", "字幕为空、重叠或超出成片范围，请核对时间戳和位置。")
        end = stop
        size = 44 if w > h else 40
        parts = _wrap(body, int(.81*w/size))
        groups = [parts[i:i+2] for i in range(0,len(parts),2)]
        lengths = [sum(map(len,p)) for p in groups]
        n = 0
        for lines, length in zip(groups,lengths):
            a = start + round((stop-start)*n/sum(lengths))
            n += length
            b = start + round((stop-start)*n/sum(lengths))
            if b-a < 42:
                raise Problem("caption_short","字幕短于一帧，请核对断句和时间。")
            block = '\n'.join(lines)
            rows.append(f"{len(rows)+1}\n{_clock(a)} --> {_clock(b)}\n{block}\n\n")
            align, y = (2,round(h*.89)) if pos=="bottom" else (8,round(h*.13))
            tag = fr"{{\an{align}\pos({w//2},{y})\fs{size}}}"
            events.append(_event(a,b,tag+r'\N'.join(map(_ass_text,lines)),5))
    if rows:
        (tmp/"caption.ass").write_text(''.join(events),encoding="utf8")
        (tmp/"out"/"film.srt").write_text(''.join(rows),encoding="utf8")
    return len(rows)


def _grid(milliseconds):
    return (milliseconds * FPS + 500) // 1000


def _stamp(frames):
    return (frames * 1000 + FPS//2) // FPS


def _boards(events,shot,start,stop,w,h):
    """Preview cue/reaction order, stage directions and speech on a common clock.

    These are labelled placeholders, not independently observed actions.
    """
    scale = min(w,h)/720

    def cards(a,b,y,size,text,rows=2):
        parts = _wrap(_text(text),int(.84*w/(size*scale)))
        pages = [parts[i:i+rows] for i in range(0,len(parts),rows)]
        for i, page in enumerate(pages):
            t = a + round((b-a)*i/len(pages))
            end = a + round((b-a)*(i+1)/len(pages))
            tag = fr"{{\an5\pos({w//2},{round(y*h)})\fs{round(size*scale)}\bord1\shad0}}"
            events.append(_event(start+t,start+end,tag+r'\N'.join(map(_ass_text,page)),9))

    d = stop-start
    subject = shot.get('subject') or '分镜占位'
    cast = ' / '.join(_text(c) for c in shot.get("on_screen",[]))
    cards(0,d,.18,29,' · '.join(filter(None,[subject,cast])))
    cue = ms(shot.get("cue_ms",0))
    react = ms(shot.get("reaction_ms",d))
    if not cue <= react <= d:
        raise Problem("media_cue","预演中触发与反应时间不匹配，请先核对分镜。")
    desc = shot.get("description") or str(shot["id"])
    for a,b,text in ((0,cue,shot.get("blocking") or desc),
                     (cue,react,("触发："+shot['cue']) if shot.get("cue") else desc),
                     (react,d,("反应："+shot['response']) if shot.get("response") else desc)):
        if b > a:
            cards(a,b,.43,38,text,3)
    for clue in shot.get('clues',[]):
        a,b = ms(clue["start_ms"]),ms(clue["end_ms"])
        if not a < b <= d:
            raise Problem("media_cue","画面线索超出了分镜区间。")
        cards(a,b,.59,28,"画面文字："+clue['value'])
    key = ' · '.join(x for x in (shot.get('camera'),shot.get('cut')) if x)
    cards(0,d,.705,25,key or desc)
    for line in shot.get("lines",[]):
        a,b = ms(line['start_ms']),ms(line['end_ms'])
        if not a < b <= d:
            raise Problem("media_line", "分镜预演台词超出当前镜头时长。")
        cards(a,b,.87,33,line.get("speaker","")+"："+line["text"])


def _paint(shots, w, h, preview):
    """Moving paper-cut landscapes for offline demonstrations, not generated footage."""
    events = [_ass_header(w,h)]
    scale = min(w,h) / 720
    start = 0
    for i,shot in enumerate(shots):
        stop = start + ms(shot['duration_ms'])
        if stop - start < 42:
            raise Problem("media_shot", "预演镜头短于一帧。")
        seed = int(hashlib.sha256(str(shot['id']).encode()).hexdigest()[:6],16)
        colors = [
            ("13293E","255276","41758D","FDCA91","B1D4E7"),
            ("16343B","295858","65988A","F7D99E","CFDED6"),
            ("302039","703F53","B86467","FFE097","E5CBBD"),
            ("19233F","393676","6865A5","FFE6A6","A5B5E0"),
        ][seed%4]

        def emit(cmd, layer):
            events.append(_event(start,stop,cmd,layer))

        def shape(path, color, layer, x=0,y=0,dx=0,dy=0,alpha=0):
            coords = f"{int(x)},{int(y)},{int(x+dx)},{int(y+dy)}"
            bgr = bytes.fromhex(color)[::-1].hex()
            emit(fr"{{\an7\move({coords})\bord0\shad0\1c&H{bgr}&\1a&H{alpha:02X}&\p1}}"+path,layer)

        def circle(x,y,r,layer,color,dx=0,dy=0,alpha=0):
            r = max(1,round(r))
            k = round(r*.5523)
            p = (f"m {r} 0 b {r+k} 0 {r*2} {r-k} {r*2} {r} "
                 f"b {r*2} {r+k} {r+k} {r*2} {r} {r*2} "
                 f"b {r-k} {r*2} 0 {r+k} 0 {r} b 0 {r-k} {r-k} 0 {r} 0")
            shape(p, color, layer, x-r, y-r, dx, dy, alpha)

        def label(x,y,pt,text,anchor=5):
            emit(fr"{{\an{anchor}\pos({int(x)},{int(y)})\fs{round(pt*scale)}\bord0\shad0}}"+text,8)

        shape(f'm 0 0 l {w} 0 {w} {h} 0 {h}', colors[0],0)
        if preview:
            label(w*.065,h*.065,27,_ass_text(PREVIEW),4)
            label(w*.935,h*.065,25,f"{i+1:02}  /  {len(shots):02}",6)
            # Moving playhead over the shot timeline. Mark planned trigger/reaction.
            rail = int(.84*w)
            shape(f"m 0 0 l {rail} 0 {rail} 2 0 2",colors[2],1,w*.08,h*.285)
            for k in ('cue_ms','reaction_ms'):
                if k in shot:
                    x = w*.08+rail*ms(shot[k])/(stop-start)
                    circle(x,h*.285,3,2,colors[4])
            circle(w*.08,h*.285,5,3,colors[3],rail)
            _boards(events,shot,start,stop,w,h)
            start = stop
            continue
        for j in range(20):
            circle((seed*17+j*89)%w, (seed+j*317)%int(h*.47), scale*(1+j%2),
                   1,colors[4],10+j%7,-7,110)
        x = w*(.31+(seed%38)/100)
        for radius,alpha in ((125,236),(100,220),(77,0)):
            circle(x,h*.357,scale*radius,2,colors[3],w*.063,-h*.075,alpha)
        for layer in range(3):
            y = int(h*(.54+layer*.047))
            pts = ' '.join(f"{int(w*j/9)} {int(y - h*(.06+.095*math.sin(j*1.71+seed+layer*4)))}"
                           for j in range(15))
            shape(f"m 0 {h} l {pts} {int(1.6*w)} {h}", colors[(2-layer)], 3+layer,
                  -w*.11,0,-w*(layer+1)*.044,0)
        side = round(68*scale)
        shape(f"m 0 {side//3} l {side} 0 {side//2} {side//2} {side//2} {side//4}",
              "FFF3E3",6,w*.08,h*.36,w*.71,-h*.17)
        shape(f"m {side//2} {side//4} l {side} 0 {side//2} {side//2}",
              colors[4],6,w*.08,h*.36,w*.71,-h*.17)
        label(w*.065,h*.065,27,_ass_text(MOCK),4)
        label(w*.935,h*.065,25,f"{(stop-start)/1000:g} s",6)
        raw = _text(shot.get('description') or str(shot['id']))
        parts = _wrap(raw,int(.80*w/(36*scale)))
        pages = [parts[k:k+3] for k in range(0,len(parts),3)]
        # Keep the end of long story beats visible, not just the first three lines.
        for j,page in enumerate(pages):
            a = start + round((stop-start)*j/len(pages))
            b = start + round((stop-start)*(j+1)/len(pages))
            tag = fr"{{\an5\pos({w//2},{int(h*.693)})\fs{round(36*scale)}\bord0\shad0}}"
            events.append(_event(a,b,tag+r"\N".join(map(_ass_text,page)),8))
        start = stop
    return ''.join(events), _grid(start)


def _simulate(root, shots, ratio, preview):
    w,h = _size(ratio)
    if preview:
        w,h = w//2,h//2
    if not shots:
        raise Problem("media_plan","分镜为空，无法制作预演。")
    with _stage(root) as (tmp,prefix):
        script, count = _paint(shots,w,h,preview)
        (tmp/'scene.ass').write_text(script,encoding='utf8')
        name = "preview.mp4" if preview else "mock.mp4"
        duration = f"{count/FPS:.8f}"
        # Soft metronome-like musical cue, deliberately not an imitation of speech.
        freq = 196 + 11*(sum(str(shots[0]["id"]).encode())%5)
        sound = (f"aevalsrc=0.06*(sin(2*PI*{freq}*t)+0.5*sin(3*PI*{freq}*t))"
                 f"*exp(-3*mod(t\\,1.25))*min(1\\,mod(t\\,1.25)*45):s=48000:d={duration}")
        _ff(tmp,["-f","lavfi","-i",f"color=c=0x112233:s={w}x{h}:r=24:d={duration}",
                 "-f","lavfi","-i",sound,"-vf","ass=scene.ass",
                 "-af",f"afade=t=out:st={max(count/FPS-.15,0)}:d=0.15",
                 "-metadata","comment="+(PREVIEW if preview else MOCK),
                 "-t",duration,*X264,*AAC,"-movflags","+faststart",f"out/{name}"],
            seconds=max(90, count/FPS*6))
        return {**_artifact(tmp,prefix,name), "mock":True, "duration_ms":_stamp(count)}


@_public
def synthetic(root, shot, ratio):
    return _simulate(root, [shot], ratio, False)


@_public
def animatic(root, shots, ratio):
    return _simulate(root, shots, ratio, True)


def _wave(tmp, path, dest, start=0, end=None, field=False):
    seek = ["-ss",str((start-1000)/1000)] if start > 1000 else []
    # Shift in seconds before resampling: first_pts uses *input* samples, and
    # provider recordings may be 44.1/48 kHz rather than the 16 kHz ASR rate.
    af = f"asetpts=PTS-{start}/1000/TB,aresample=16000:async=1:first_pts=0,atrim=start_sample=0"
    if end is not None:
        af += f":end_sample={(end-start)*16}"
    af += ",asetpts=N/SR/TB"
    # Do not copy source tags, signed links or provider notes into a voice reference.
    out = ["-map","0:a:0","-map_metadata","-1","-bitexact","-af",af,"-ac","1",
           "-c:a","pcm_s16le",str(dest)]
    if field:
        out += ["-map","0:a:0","-af",af,"-ac","2","-f","s16le","stereo.pcm"]
    _ff(tmp, ["-copyts","-start_at_zero",*seek,*_input(path),*out])


@_public
def excerpt(root, path, start_ms, end_ms):
    source = _local(root,path)
    details = _details(source)
    if (not details['has_audio'] or not ms(start_ms) < ms(end_ms) <= details['duration_ms']):
        raise Problem("voice_excerpt", "参考声音区间无效或音轨不存在。")
    with _stage(root) as (tmp,prefix):
        ref = tmp / 'out' / 'voice.wav'
        _wave(tmp,source,ref,start_ms,end_ms)
        if not audio.analyse(ref)[1]:
            raise Problem("voice_excerpt", "选取的参考声音区间没有足够的可听声音。")
        return _artifact(tmp,prefix,'voice.wav')


def _times(proc):
    return [round(float(m)*1000) for m in
            re.findall(rb'\bpts_time:\s*(-?[\d.eE+-]+)',proc.stderr)]


def _differences(tmp, source, details, wanted):
    if not details["width"]:
        return [],[]
    end = details['video_duration_ms'] + details['video_start_ms']
    seek, limit = [], ""
    if wanted is None:
        select = f"isnan(prev_selected_t)+gte(t-prev_selected_t,0.33)+gte(t,{(end-45)/1000})"
    else:
        targets = sorted(set(ms(t) for t in wanted if ms(t) < end))
        if not targets:
            return [],[]
        # Bound decoding to this time window; -copyts retains presentation timestamps.
        if targets[0] > 1000:
            seek = ["-ss",str((targets[0]-1000)/1000)]
        limit = f"trim=end={(targets[-1]+1000)/1000},"
        # A target picks the first actual displayed frame on/after that time.
        select = "+".join(f"gte(t,{t/1000})*(isnan(prev_selected_t)+lt(prev_selected_t,{t/1000}))"
                          for t in targets)
    graph = (f"[0:v:0]{limit}select='{select}',showinfo,split[p][s];"
             "[p]scale='min(960,iw)':'min(960,ih)':force_original_aspect_ratio=decrease[pic];"
             "[s]scale=32:18,format=gray[small]")
    (tmp/'observe.txt').write_text(graph,encoding='ascii')
    proc = _ff(tmp, ["-copyts","-start_at_zero",*seek,*_input(source),
                     "-filter_complex_script","observe.txt","-map","[pic]","-q:v","2",
                     "-threads","1","-vsync","0","out/f%07d.jpg",
                     "-map","[small]","-threads","1","-f","rawvideo","motion.raw"],True,
               seconds=max(90,end/100))
    frames = []
    prev = None
    stats = []
    with (tmp/"motion.raw").open("rb") as fp:
        for n,t in enumerate(_times(proc),1):
            pix = fp.read(32*18)
            name = f"f{n:07d}.jpg"
            if len(pix)!=576 or not (tmp/"out"/name).is_file():
                raise Problem("media_observation","提取的画面与时间戳不一致。")
            delta = sum(abs(a-b) for a,b in zip(pix,prev)) / (255*len(pix)) if prev else None
            stats.append({"time_ms":t, "luma":round(sum(pix)/len(pix),2),
                          "change":round(delta,6) if prev else None})
            frames.append({"path":name, "time_ms":t})
            prev = pix
    if not frames and wanted is None:
        raise Problem("media_observation","未能提取有效画面，请检查源视频。")
    return frames,stats


@_public
def observe(root, path, *, times_ms=None, picture_only=False):
    source = _local(root,path)
    details = _details(source)
    with _stage(root) as (tmp,prefix):
        frames,stats = _differences(tmp,source,details,times_ms)
        for frame in frames:
            frame['path'] = prefix + frame['path']
        field, activity, features = [],[],[]
        if details["has_audio"] and not picture_only:
            sound = tmp/'out'/'sound.wav'
            _wave(tmp,source,sound,end=details["duration_ms"],field=True)
            activity,features = audio.analyse(sound)
            field = audio.stereo_summary(tmp/'stereo.pcm')
        return {"frames":frames,"audio":prefix+"sound.wav" if details["has_audio"] and not picture_only else None,
                "measurements":{**details,"voice_activity":activity,"sound_field":field,
                                "frames":stats,"features":features}}


def _mouth(tmp, source, start, end, regions):
    """Frame-to-frame mouth patch differences after compensating for position.
    These are observations, not a face detector or a lip-sync judgement.
    """
    def valid_region(r):
        if type(r.get("time_ms")) is not int:
            return False
        x,y,w,h = (r[k] for k in ("x","y","w","h"))
        return 0 <= x < x+w <= 1 and 0 <= y < y+h <= 1
    try:
        boxes = sorted((r for r in regions if valid_region(r)), key=lambda r:r['time_ms'])
    except (TypeError,ValueError,KeyError,AttributeError):
        return []
    if not boxes:
        return []
    width = height = 320
    vf = (f"trim=start={start/1000}:end={end/1000},"
          f"scale={width}:{height},format=gray,showinfo")
    seek = ["-ss",str((start-1000)/1000)] if start > 1000 else []
    proc = _ff(tmp,["-copyts","-start_at_zero",*seek,*_input(source),
                    "-map","0:v:0","-vf",vf,"-vsync","0","-threads","1",
                    "-f","rawvideo","mouth.raw"],True)
    result, prev = [], None
    with (tmp/"mouth.raw").open("rb") as fp:
        for t in _times(proc):
            pix = fp.read(width*height)
            box = min(boxes,key=lambda b: abs(b['time_ms']-t))
            if (abs(box['time_ms']-t)>120 or len(pix)!=width*height or
                    min(box['w']*width,box['h']*height) < 3):
                prev = None
                continue
            xs = [int((box["x"]+(i+.5)*box['w']/16)*width) for i in range(16)]
            ys = [int((box["y"]+(i+.5)*box['h']/8)*height) for i in range(8)]
            patch = [pix[y*width+x] for y in ys for x in xs]
            if prev is not None:
                v = sum(abs(a-b) for a,b in zip(patch,prev))/(255*len(patch))
                result.append({"time_ms":t,"value":round(v,5)})
            prev = patch
    return result


@_public
def speech_evidence(root,path,windows):
    source = _local(root,path)
    details = _details(source)
    with tempfile.TemporaryDirectory(prefix=".working-", dir=root) as work:
        tmp = Path(work)
        wav = tmp/'track.wav'
        if details['has_audio'] and windows:
            first = min(ms(r['start_ms']) for r in windows)
            limit = max(ms(r['end_ms']) for r in windows)
            if not first < limit <= details["duration_ms"]:
                raise Problem('voice_window','语音核对区间超出了实际媒体时长。')
            _wave(tmp,source,wav,start=first,end=limit)
        result = []
        for row in windows:
            start, end = ms(row['start_ms']), ms(row['end_ms'])
            if not start < end <= details['duration_ms']:
                raise Problem('voice_window','语音核对区间超出了实际媒体时长。')
            missing = []
            activity, vector = audio.analyse(wav,start-first,end-first) if wav.exists() else ([],[])
            for event in activity:
                event['time_ms'] += first
            if not vector:
                missing.append("voice_activity")
            similarity = None
            if row.get("reference"):
                ref = _local(root,row["reference"])
                ref_file = tmp/"reference.wav"
                _wave(tmp,ref,ref_file)
                similarity = audio.similarity(vector, audio.analyse(ref_file)[1])
            if similarity is None:
                missing.append("reference")
            motions = []
            if row.get('visible') is True and details['width']:
                motions = _mouth(tmp,source,start,end,row.get('regions',[]))
                times = [start]+[x['time_ms'] for x in motions]+[end]
                if len(motions)<2 or any(b-a > 160 for a,b in zip(times,times[1:])):
                    missing.append("mouth_motion")
            elif row.get('visible') is not False:
                missing.append("visibility")
            result.append({"start_ms":start,"end_ms":end,"speaker":row['speaker'],
                           "voice_activity":activity,"mouth_motion":motions,
                           "timbre":{"features":vector,"similarity":similarity,
                                     "method":"normalized waveform autocorrelation, 20ms"},
                           "missing":missing})
        return result


def _source(root, item):
    if not item.get("sha256"):
        raise Problem("media_digest","缺少已审核媒体的摘要，不能直接使用。")
    p = _local(root,item["path"],item["sha256"])
    return p, _details(p)


def _timeline(root, clips, ratio, mock):
    w,h = _size(ratio)
    elapsed, frames = 0,0
    cuts,sources,tracks = [],[],[]
    for c in clips:
        p,d = _source(root,c)
        if d["mock"] and mock is False:
            raise Problem("media_mock","模拟视频不得用于真实作品。")
        if not d["video_duration_ms"]:
            raise Problem("video_missing","所选镜头不含有效画面。")
        a,b = ms(c["in_ms"]), ms(c["out_ms"])
        video_end = d['video_start_ms'] + d["video_duration_ms"]
        if b == d["duration_ms"] and 0 < b-video_end <= 125:
            b = video_end  # container audio tail isn't extra picture
        if not d['video_start_ms'] <= a < b <= video_end:
            raise Problem("media_cut","所选区间超出实际画面，请核对镜头入出点。")
        elapsed += b-a
        next_frame = _grid(elapsed)
        if next_frame <= frames:
            raise Problem("media_cut","剪辑区间不足一帧，无法导出。")
        start, stop = _stamp(frames), _stamp(next_frame)
        color = {k:num(c.get(k,default),lo,hi,"调色参数") for k,default,lo,hi in
                 (("brightness",0,-1,1),("saturation",1,0,3),("contrast",1,.1,3))}
        gain = num(c.get('gain_db',0),-90,18,"原声音量")
        proc = {**color,"gain_db":gain,"source_size":[d['width'],d['height']],
                "fit":"contain","upscaled":min(w/d["width"],h/d["height"])>1,
                "first_frame":frames,"frames":next_frame-frames}
        row = {"id":c['id'],"path":c['path'],"sha256":c["sha256"],
               "version":c.get("version",c["sha256"]),
               "in_ms":a,"out_ms":b,"start_ms":start,"end_ms":stop,
               "audio_start_ms":None,"audio_end_ms":None,"processing":proc}
        if d["has_audio"]:
            sound_in = ms(c.get("audio_in_ms",a))
            sound_out = ms(c.get("audio_out_ms",b))
            offset = c.get("audio_offset_ms",0)
            audio_end = d['audio_start_ms']+d["audio_duration_ms"]
            if (type(offset) is not int or sound_in>=sound_out or
                    sound_out>audio_end+(0 if 'audio_out_ms' in c else 85)
                    or sound_in>=audio_end or start+offset<0):
                raise Problem("audio_cut","原声区间超出素材或成片范围，请核对提前和延续时间。")
            # Snap a default audio span to its actual output picture length. Explicit
            # handles are not constrained to that cut, so J/L cuts remain intact.
            sound_start = start+offset
            length = sound_out-sound_in if any(k in c for k in
                ("audio_in_ms","audio_out_ms")) else stop-start
            row.update(audio_in_ms=sound_in,audio_out_ms=sound_out,
                       audio_start_ms=sound_start,audio_end_ms=sound_start+length)
            tracks.append((p,dict(kind="native", in_ms=sound_in,out_ms=sound_out,
                                  start_ms=sound_start,end_ms=sound_start+length,gain_db=gain)))
        elif any(k in c for k in ("audio_in_ms","audio_out_ms","audio_offset_ms")):
            raise Problem("audio_missing","指定了声音剪点，但该镜头没有音轨。")
        cuts.append(row)
        sources.append((p,d))
        frames = next_frame
    if not frames or any(t["end_ms"]>_stamp(frames) for p,t in tracks):
        raise Problem("media_length","时间线为空，或声音超出了成片终点。")
    return cuts,sources,tracks,frames


def _picture(tmp,cuts,sources,w,h):
    listing = []
    for i, (row,(path,details)) in enumerate(zip(cuts,sources)):
        proc = row["processing"]
        a,b = row['in_ms'],row['out_ms']
        count = proc['frames']
        name = f'cut{i:06}.mp4'
        color = ':'.join(f"{k}={proc[k]}" for k in ('contrast','saturation','brightness'))
        if (details["mock"] and not a and b == details['video_duration_ms'] and
                details['frames_count']==count and details['width']==w and details['height']==h
                and proc['contrast']==proc['saturation']==1 and proc['brightness']==0):
            # Already frame-locked local mock. Drop AAC stream so it cannot move the next cut.
            opts = ["-c:v","copy","-video_track_timescale","24000"]
        else:
            graph = (f"trim=start={a/1000}:end={b/1000},setpts=PTS-STARTPTS,"
                     f"fps=fps=24:round=near,tpad=stop_mode=clone:stop=1,trim=end_frame={count},"
                     f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                     f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,eq={color},format=yuv420p")
            opts = ["-vf",graph,*X264]
        _ff(tmp,["-copyts","-start_at_zero",*_input(path),"-map","0:v:0",
                 *opts,"-map_metadata","-1",name],seconds=max(90,(b-a)/100))
        if _details(tmp/name)["frames_count"] != count:
            raise Problem("media_frames","实际帧数与剪辑入出点不一致，请核对源视频。")
        listing.append(f"file '{name}'\nduration {count/FPS:.9f}\n")
    (tmp/"cuts.txt").write_text(''.join(listing),encoding="ascii")


def _levels(tmp,path,seconds):
    result = _ff(tmp,[*_input(path),"-map","0:a:0","-af",
                      "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
                      "-f","null","-"],True,seconds=max(90,seconds*3))
    pairs = dict(re.findall(rb'"(input_[a-z]+)"\s*:\s*"([^"]+)"',result.stderr))
    def figure(key):
        value = float(pairs[key])
        return value if math.isfinite(value) else None
    return {"integrated_lufs":figure(b"input_i"), "true_peak_dbtp":figure(b"input_tp")}


def _mix(tmp,tracks,frames,dialogue):
    count = frames * (audio.RATE//FPS)
    args = ["-copyts","-start_at_zero"]
    filters = []
    channels = []
    for i,(path,item) in enumerate(tracks):
        args += _input(path)
        filters.append(f"[{i}:a:0]"+audio.filters(item,dialogue)+f"[a{i}]")
        channels.append(f"[a{i}]")
    if channels:
        mix = ''.join(channels)+f"amix=inputs={len(channels)}:duration=longest:normalize=0"
    else:
        mix = "anullsrc=r=48000:cl=stereo"
    filters.append(f"{mix},apad=whole_len={count},atrim=end_sample={count},asetpts=N/SR/TB[mix]")
    (tmp/"mix.txt").write_text(";\n".join(filters),encoding="ascii")
    _ff(tmp,[*args,"-filter_complex_script","mix.txt","-map","[mix]","-c:a","pcm_f32le",
             "-rf64","auto","mix.wav"],seconds=max(90,frames/FPS*4))
    initial = _levels(tmp,tmp/"mix.wav",frames/FPS)
    loud, peak = initial['integrated_lufs'], initial['true_peak_dbtp']
    # Uniform gain preserves background dynamics and silence. Keep headroom for AAC.
    gain = -16-loud if loud is not None else 0
    if peak is not None:
        gain = min(gain,-2-peak)
    return {"target_lufs":-16,"ceiling_dbtp":-1,"before":initial,"gain_db":round(gain,3),
            "method":"integrated R128, constant gain, AAC headroom"}


def _publish(tmp,prefix,report,w,h,count,subs):
    path = tmp/"out"/"film.mp4"
    metrics = _details(path)
    if (metrics['width']!=w or metrics['height']!=h or not metrics["has_audio"]
            or metrics["audio_codec"]!="aac" or metrics["video_codec"]!="h264"
            or metrics["pixel_format"]!='yuv420p' or abs(metrics['fps']-FPS)>.01
            or metrics["frames_count"]!=count or abs(metrics["duration_ms"]-_stamp(count))>42
            or abs(metrics['audio_duration_ms']-_stamp(count))>42):
        raise Problem("media_export","成片的画幅、音轨或完整时长与剪辑结果不符，未交付。")
    timeout = max(120,count/FPS*6)
    _ff(tmp,[*_input(path),"-map","0:v:0","-map","0:a:0","-f","null","-"],
        seconds=timeout)
    _ff(tmp,["-ss",str(min(.75,count/FPS/2)),*_input(path),"-map","0:v:0",
             "-frames:v","1","-vf","scale=640:640:force_original_aspect_ratio=decrease",
             "-threads","1","-q:v","2","-update","1","out/thumb.jpg"])
    thumb = tmp/"out"/"thumb.jpg"
    if not thumb.is_file() or thumb.stat().st_size<50:
        raise Problem("media_cover","未提取到可用封面。")
    final = _levels(tmp,path,count/FPS)
    report = {**report,"format":metrics,"decoded":True,"caption_count":subs,
              "loudness":{**report["loudness"],"after":final},
              "needs_listening":True,"sha256":_hash(path),"bytes":path.stat().st_size,
              "thumb_sha256":_hash(thumb),
              "srt_sha256":_hash(tmp/"out"/"film.srt") if subs else None}
    return {"video":prefix+"film.mp4","thumb":prefix+"thumb.jpg",
            "srt":prefix+"film.srt" if subs else None,"duration_ms":metrics["duration_ms"],
            "sha256":report["sha256"],"report":report}


@_public
def finish(root, clips, ratio, subtitles, *, extras=(), dialogue=None, mock=None):
    """Compile a timeline once. Durations are source presentation intervals in ms.
    Audio offsets on clips are relative to their cut, extra tracks use absolute marks.
    Supply mock=False on live paths to reject all known mock or animatic sources.
    """
    w,h = _size(ratio)
    cuts,sources,tracks,count = _timeline(root,clips,ratio,mock)
    total = _stamp(count)
    simulated = any(d['mock'] for p,d in sources)
    if mock is True and not simulated:
        raise Problem("media_mock","模拟分支没有带标记的模拟素材。")
    additional = []
    for entry in extras:
        p,d = _source(root,entry)
        if not d["has_audio"]:
            raise Problem("sound_missing","外加素材没有音轨。")
        cue = audio.cue(entry,d["duration_ms"],total)
        additional.append(cue)
        tracks.append((p,cue))
    with _stage(root) as (tmp,prefix):
        subs = _captions(tmp,subtitles,total,w,h)
        _picture(tmp,cuts,sources,w,h)
        levels = _mix(tmp,tracks,count,subtitles if dialogue is None else dialogue)
        edit = ["-vf","ass=caption.ass","-r:v","24","-vsync","cfr",*X264] if subs else ["-c:v","copy"]
        _ff(tmp,["-protocol_whitelist","file","-f","concat","-safe","1","-i","cuts.txt",
                 *_input(tmp/"mix.wav"),"-map","0:v:0","-map","1:a:0",
                 "-map_metadata","-1","-metadata","comment="+(MOCK if simulated else ""),
                 *edit,"-af",f"volume={levels['gain_db']}dB",*AAC,"-movflags","+faststart",
                 "out/film.mp4"],seconds=max(120,total/100))
        report = {"timeline":cuts,"extras":additional,"loudness":levels,"mock":simulated,
                  "fps":FPS,"frame_count":count,"ratio":ratio,
                  "native_audio_tracks":len(tracks)-len(additional)}
        return _publish(tmp,prefix,report,w,h,count,subs)


@_public
def burn(root, master, subtitles):
    """Apply captions after alignment without modifying a single encoded AAC packet."""
    if not subtitles:
        raise Problem("caption_empty","缺少可用于烧录的字幕。")
    report = master["report"]
    path = _local(root,master["video"],master.get("sha256") or "")
    if report.get("caption_count"):
        raise Problem("caption_duplicate","母版已经有字幕，请选择未烧录的版本。")
    w,h = _size(report["ratio"])
    count = report['frame_count']
    with _stage(root) as (tmp,prefix):
        subs = _captions(tmp,subtitles,_stamp(count),w,h)
        _ff(tmp,[*_input(path),"-map","0:v:0","-map","0:a:0","-vf","ass=caption.ass",
                 *X264,"-c:a","copy","-movflags","+faststart","out/film.mp4"],
            seconds=max(120,count/FPS*10))
        return _publish(tmp,prefix,{**report,"master_sha256":master["sha256"]},w,h,count,subs)

