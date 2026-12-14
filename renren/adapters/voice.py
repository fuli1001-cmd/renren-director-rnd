"""Doubao 2.0 audio framing. No API call is replayed internally."""
import gzip
from contextlib import contextmanager
from inspect import signature
import io
import struct
from time import monotonic
from uuid import uuid4

from ..errors import Problem
from .io import MiB, TransportError, b64_bytes, decode_json, encode_json, secure_socket, send_scope

ASR_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
TTS_URL = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
ASR_HOST = "openspeech.bytedance.com"
ASR_RESOURCES = {"volc.seedasr.sauc.duration", "volc.seedasr.sauc.concurrent"}


def headers(key, resource):
    return {"X-Api-Key": key, "X-Api-Resource-Id": resource,
            "X-Api-Request-Id": str(uuid4())}


def _packet(head, data):
    compressed = gzip.compress(data, mtime=0)
    return head + struct.pack(">I", len(compressed)) + compressed


def asr_packets(pcm):
    body = {
        "audio": {"format": "pcm", "rate": 16000, "bits": 16, "channel": 1},
        "request": {"model_name": "bigmodel", "show_utterances": True,
                    "enable_nonstream": True, "enable_speaker_info": True},
    }
    yield _packet(bytes.fromhex("11 10 11 00"), encode_json(body))
    for i in range(0, len(pcm), 6400):
        final = i + 6400 >= len(pcm)
        yield _packet(bytes.fromhex("11 22 01 00" if final else "11 20 01 00"),
                      pcm[i:i + 6400])


def parse_asr_packet(packet):
    if not isinstance(packet, bytes) or len(packet) < 8:
        raise ValueError("invalid ASR binary header")
    version, offset = packet[0] >> 4, 4 * (packet[0] & 0xF)
    msg, flags = packet[1] >> 4, packet[1] & 0xF
    serial, compress = packet[2] >> 4, packet[2] & 0xF
    if version != 1 or offset < 4 or flags not in (0, 1, 2, 3):
        raise ValueError("unsupported ASR frame")
    if msg == 0xF:
        if len(packet) < offset + 8:
            raise ValueError("truncated ASR error")
        raise Problem("provider_failed", "豆包语音识别服务拒绝了本次请求。", 502)
    if msg != 9 or serial != 1 or compress not in (0, 1):
        raise ValueError("unsupported ASR payload")
    if flags & 1:
        offset += 4
    if len(packet) < offset + 4:
        raise ValueError("truncated ASR payload")
    length, = struct.unpack_from(">I", packet, offset)
    raw = packet[offset + 4:]
    if length != len(raw) or length > MiB:
        raise ValueError("invalid ASR payload size")
    if compress:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f:
            raw = f.read(MiB + 1)
        if len(raw) > MiB:
            raise ValueError("expanded ASR payload too large")
    data = decode_json(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid ASR response")
    return bool(flags & 2), data


class Utterances:
    def __init__(self, duration_ms):
        self.duration_ms = duration_ms
        self.values = {}
        self.had_unaligned_text = False

    def update(self, data):
        result = data.get("result")
        if result is None:
            return
        if isinstance(result, dict):
            result = [result]
        if not isinstance(result, list):
            raise ValueError("invalid ASR utterances")
        for r in result:
            if not isinstance(r, dict):
                raise ValueError("invalid ASR result")
            saw_utterances = False
            for u in r.get("utterances", []):
                if not isinstance(u, dict) or u.get("definite") is not True:
                    continue
                start, end = u.get("start_time"), u.get("end_time")
                text = u.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
                if type(start) is not int or type(end) is not int or not 0 <= start < end <= self.duration_ms:
                    raise Problem("provider_evidence_missing", "语音识别没有给出可核对的稳定时码。", 502)
                record = {"start_ms": start, "end_ms": end, "text": text}
                extra = u.get("additions")
                sid = extra.get("speaker_id") if isinstance(extra, dict) else None
                if isinstance(sid, (int, str)) and not isinstance(sid, bool) and str(sid):
                    record["speaker"] = str(sid)[:100]
                confidence = u.get("confidence")
                if type(confidence) in (int, float) and 0 <= confidence <= 1:
                    record["confidence"] = confidence
                self.values[start, end] = record
                saw_utterances = True
            self.had_unaligned_text = (self.had_unaligned_text or
                                       (not saw_utterances and bool(r.get("text"))))

    def output(self):
        if not self.values and self.had_unaligned_text:
            raise Problem("provider_evidence_missing", "语音服务只返回了临时文字或缺少分句时码。", 502)
        return [self.values[k] for k in sorted(self.values)]


def _connect_ws(request_headers, before_send=None):
    try:
        from websockets.sync.client import ClientConnection, connect
        from websockets.protocol import State
    except ImportError as exc:
        raise Problem("provider_dependency", "流式识别需另安装 requirements-voice.txt。", 503) from exc
    handshake_gate = before_send if before_send and "handshake" in signature(before_send).parameters else None

    class CheckedConnection(ClientConnection):
        @contextmanager
        def send_context(self, *, expected_state=State.OPEN):
            # Parent send_context transmits bytes on exit. Cover its entire
            # network write, but never the wait for the upgrade response.
            gate = handshake_gate if expected_state is State.CONNECTING else None
            with send_scope(gate, handshake=True):
                with super().send_context(expected_state=expected_state):
                    yield

    _, sock = secure_socket(ASR_URL.replace("wss:", "https:", 1), {ASR_HOST}, 15)
    try:
        return connect(ASR_URL, sock=sock, additional_headers=request_headers,
                       proxy=None, compression=None, open_timeout=15, close_timeout=2,
                       create_connection=CheckedConnection,
                       max_size=MiB, max_queue=64)
    except BaseException:
        sock.close()
        raise


def stream_asr(pcm, request_headers, before_send=None):
    utterances = Utterances(len(pcm) // 32)
    try:
        stream = _connect_ws(request_headers, before_send)
        deadline = monotonic() + min(420, len(pcm) / 32000 + 45)
        with stream as ws:
            for index, packet in enumerate(asr_packets(pcm)):
                if monotonic() >= deadline:
                    raise TimeoutError
                with send_scope(before_send if index == 0 else None):
                    ws.send(packet)
                try:
                    reply = ws.recv(timeout=0)
                except TimeoutError:
                    continue
                final, data = parse_asr_packet(reply)
                utterances.update(data)
                if final:
                    if packet[1] != 0x22:
                        raise ValueError("ASR ended before input finished")
                    break
            else:
                while monotonic() < deadline:
                    final, data = parse_asr_packet(ws.recv(timeout=max(0, deadline - monotonic())))
                    utterances.update(data)
                    if final:
                        break
                else:
                    raise TimeoutError
        return utterances.output()
    except Problem:
        raise
    except (TransportError, OSError, ValueError, EOFError) as exc:
        raise Problem("unknown", "语音识别请求结果不明，未自动重试。", 502) from exc
    except Exception as exc:
        # Optional websocket library has several transport exceptions.
        raise Problem("unknown", "语音识别连接中断，未自动重试。", 502) from exc


def parse_tts(body):
    chunks = []
    size = 0
    end = False
    for raw in body.splitlines():
        if not raw.strip():
            continue
        data = decode_json(raw)
        if not isinstance(data, dict) or end:
            raise ValueError("invalid TTS response sequence")
        code = data.get("code")
        if code == 20000000:
            end = True
        elif code == 0 and not isinstance(code, bool):
            if data.get("data") is not None:
                part = b64_bytes(data["data"], 8 * MiB)
                size += len(part)
                if size > 16 * MiB:
                    raise ValueError("audio exceeds result cap")
                chunks.append(part)
        elif type(code) is int:
            raise Problem("provider_failed", "豆包语音合成服务未完成请求。", 502)
        else:
            raise ValueError("missing TTS code")
    if not end or not chunks:
        raise ValueError("incomplete TTS response")
    return b"".join(chunks)
