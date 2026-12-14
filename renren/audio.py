"""Local acoustic measurements and sound edit decisions. No recognition by proxy:
a voiced interval is a *candidate*, never proof of a line, speaker or lip sync.
"""
from __future__ import annotations

from array import array
from math import isfinite, log10, sqrt
from pathlib import Path
import sys
import wave

from .errors import Problem

RATE = 48_000
ASR_RATE = 16_000


def num(value, lo, hi, label):
    if (isinstance(value, bool) or not isinstance(value, (float, int))
            or not lo <= value <= hi or not isfinite(value)):
        raise Problem("media_range", f"{label}不在有效范围内，请核对剪辑参数。")
    return value


def ms(value, label="时间"):
    if type(value) is not int or value < 0:
        raise Problem("media_time", f"{label}必须是非负整数毫秒。")
    return value


def samples(data: bytes):
    values = array('h', data)
    if sys.byteorder != 'little':
        values.byteswap()
    return values


def _db(rms):
    return round(20 * log10(max(1e-6, rms / 32768)), 2)


def analyse(wav: Path, start=0, end=None):
    """20ms mono measurements. Lag correlations summarize the spectral envelope.
    Ignore quiet blocks for the fingerprint, but retain their times in the series.
    """
    features = [0.0] * 10
    active = 0
    events = []
    with wave.open(str(wav), "rb") as fp:
        if (fp.getframerate(), fp.getnchannels(), fp.getsampwidth()) != (ASR_RATE, 1, 2):
            raise Problem("media_wav", "音轨采样格式有误，请重新提取。")
        limit = fp.getnframes() if end is None else min(fp.getnframes(), end * 16)
        pos = start * 16
        if pos < limit:
            fp.setpos(pos)
        while pos < limit:
            a = samples(fp.readframes(min(320, limit - pos)))
            if not a:
                break
            energy = sum(x*x for x in a)
            level = _db(sqrt(energy / len(a)))
            zcr = sum((x >= 0) != (y >= 0) for x, y in zip(a, a[1:])) / len(a)
            # Simple, interpretable activity indicator, not a speech classifier.
            value = min(1., max(0., (level + 52) / 18))
            events.append({"time_ms": pos // 16, "value": round(value, 3),
                           "rms_dbfs": level, "zero_crossing": round(zcr, 4)})
            if value >= .4 and len(a) >= 160:
                active += 1
                for i, lag in enumerate((1, 2, 3, 4, 6, 8, 12, 16, 24, 32)):
                    features[i] += sum(x*y for x, y in zip(a, a[lag:])) / energy
            pos += len(a)
    return events, [round(x / active, 5) for x in features] if active else []


def similarity(a, b):
    if not a or not b:
        return None
    norm = sqrt(sum(x*x for x in a) * sum(x*x for x in b))
    return round(sum(x*y for x, y in zip(a, b)) / norm, 4) if norm else None


def stereo_summary(pcm: Path):
    """Preserve channel differences and mark destructive mono downmix."""
    rows = []
    with pcm.open("rb") as fp:
        pos = 0
        while raw := fp.read(1600 * 4):
            pair = samples(raw)
            l, r = pair[::2], pair[1::2]
            left = _db(sqrt(sum(x*x for x in l) / len(l)))
            right = _db(sqrt(sum(x*x for x in r) / len(r)))
            mono = _db(sqrt(sum((x+y)**2 for x, y in zip(l, r)) / len(l)) / 2)
            rows.append({"time_ms": pos // 16, "left_dbfs": left, "right_dbfs": right,
                         "mono_dbfs": mono, "cancellation": mono < max(left, right)-12 and
                         max(left, right) > -48})
            pos += len(l)
    return rows


def select_asset(manifest, kind, tags):
    """Choose among explicitly reviewed cues; never infer rights from filenames."""
    wanted = set(tags)
    choices = [item for item in manifest if item.get('kind') == kind and
               wanted.intersection(item.get('tags', [])) and licensed(item)]
    if not choices:
        raise Problem("sound_unavailable", "缺少匹配且已审核授权的声音素材。")
    return max(choices, key=lambda x: len(wanted.intersection(x['tags'])))


def licensed(item):
    return (item.get('reviewed') is True and item.get('kind') in ('music', 'sfx')
            and all(isinstance(item.get(k), str) and item[k].strip()
                    for k in ('id', 'version', 'path', 'sha256', 'source', 'license'))
            and type(item.get('duration_ms')) is int and item['duration_ms'] > 0
            and isinstance(item.get('tags'), list) and item['tags']
            and all(isinstance(x, str) and x.strip() for x in item['tags']))


def cue(item, actual, total):
    """Resolve a separately timed, audited sound against its measured source."""
    kind = item.get("kind")
    if kind != "tts" and not licensed(item):
        raise Problem("sound_rights", "外加声音的清单、审核或许可信息不完整，不能使用。")
    if kind != "tts" and abs(item["duration_ms"] - actual) > 50:
        raise Problem("sound_duration", "声音素材时长与清单不符，请重新核对素材版本。")
    begin = ms(item["start_ms"])
    stop = ms(item["end_ms"])
    src = ms(item.get("in_ms", 0))
    end = ms(item.get("out_ms", actual))
    if not (begin < stop <= total and src < end <= actual):
        raise Problem("sound_bounds", "外加声音超出了源片段或成片范围。")
    length = stop - begin
    loop = item.get("loop", False)
    if type(loop) is not bool or (loop and kind != "music"):
        raise Problem("sound_loop", "只允许循环使用明确指定的配乐片段。")
    if length > end - src and not loop:
        raise Problem("sound_short", "声音素材短于指定区间，请调整入出点。")
    if loop and end - src > 2**31 // 48:
        raise Problem("sound_loop", "循环段超出音频处理器单段容量，请缩短循环区间。")
    fade = ms(item.get('fade_ms', min(350, length // 3) if kind == 'music' else 0))
    if fade * 2 > length:
        raise Problem("sound_fade", "淡入淡出时间超过了声音片段长度。")
    return {**{k:item[k] for k in ('id','version','path','sha256','source','license',
                                   'reviewed','tags','duration_ms') if k in item},
            'kind':kind, 'start_ms':begin, 'end_ms':stop,
            'in_ms':src, 'out_ms':end if loop else src+length,
            'gain_db':num(item.get('gain_db', -12 if kind == "music" else 0), -90, 18, '音量'),
            'loop':loop, 'fade_ms':fade}


def filters(row, dialogue):
    """Audio graph local to one segment. Input starts at the file presentation origin."""
    src = row["in_ms"]
    size = row["out_ms"] - src
    start = row["start_ms"]
    length = row["end_ms"] - start
    fx = ['aresample=48000:async=1:first_pts=0', 'aformat=sample_fmts=fltp:channel_layouts=stereo',
          f'atrim=start_sample={src*48}:end_sample={(src+size)*48}', 'asetpts=N/SR/TB']
    if row.get('loop'):
        fx.append(f'aloop=loop=-1:size={size*48}')
    fx += [f'apad=whole_len={length*48}', f'atrim=end_sample={length*48}',
           f'volume={row["gain_db"]}dB']
    if fade := row.get('fade_ms'):
        fx += [f'afade=t=in:ns={fade*48}', f'afade=t=out:ss={(length-fade)*48}:ns={fade*48}']
    if row.get('kind') == 'music':
        # Smooth 90ms attack and release around actual speech (not whole native mix).
        spans = []
        for line in sorted(dialogue, key=lambda x: x['start_ms']):
            a, b = (ms(line[k])-start for k in ('start_ms', 'end_ms'))
            if b <= 0 or a >= length:
                continue
            if spans and a <= spans[-1][1] + 180:
                spans[-1][1] = max(b, spans[-1][1])
            else:
                spans.append([a,b])
        row["ducking_ms"] = [[max(start,a+start),min(start+length,b+start)] for a,b in spans]
        if spans:
            fx.append('asetnsamples=n=480:p=0')
            for a,b in spans:
                fx.append(f"volume='1-0.75*clip(min((t*1000-{a}+90)/90,({b}+90-t*1000)/90),0,1)':eval=frame:enable='between(t,{(a-90)/1000},{(b+90)/1000})'")
    if start:
        fx.append(f'adelay={start*48}S:all=1')
    return ','.join(fx)
