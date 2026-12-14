"""Real provider adapters behind Studio's durable call boundary.

Single-attempt adapters; only Studio may authorize another attempt. Public
entry points take JSON-compatible data and a private work root.
"""
import hashlib
import copy
import json
from decimal import Decimal
import importlib.util
import os
from pathlib import Path
import re
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from .adapters import io, upload, voice
from .errors import Problem

_MODELS = {
    "sol": "gpt-6.2-sol", "astra": "gpt-6.2-astra",
    "sunburst": "gpt-image-2.6-sunburst", "flare": "gpt-image-2.6-flare",
    "apimart": "seedance-2.0", "ark": "doubao-seedance-2-0-260128",
    "asr": "doubao-streaming-asr-2.0", "tts": "seed-tts-2.0",
}
_ENDPOINT_APIMART = "https://api.apimart.ai"
_ENDPOINT_ARK = "https://" + io.ARK_TASK_HOST
_UPLOAD_KIND = "apimart_image_upload"
_UPLOAD_URL = _ENDPOINT_APIMART + "/v1/uploads/images?retention_days=3"
_UPLOAD_FILE = re.compile(r"provider-results/[a-f0-9]{32}\.upload\.json\Z")
_ARK_TASK = io.ARK_TASK_PATH
_ENDPOINT_OPENAI = "https://api.openai.com"
_HOST_OPENAI = {"api.openai.com"}
_OPENAI_ROUTES = {"sol", "astra", "sunburst", "flare"}
_LOOPBACK_PROXY_ROUTES = _OPENAI_ROUTES | {"ark"}
_IMAGE_CAP = 16 * io.MiB
_VIDEO_CAP = 192 * io.MiB
_RATIOS = {"16:9", "9:16"}
_HOST = re.compile(r"(?=.{1,253}\Z)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}\Z")
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,199}\Z")
_ENV = re.compile(r"[A-Z_][A-Z0-9_]{0,79}\Z")
_HEX = re.compile(r"[a-f0-9]{64}\Z")
# Scope host/path routes at construction; tests may patch transport, never config.
_transport = io.HttpTransport()


def _invalid(message):
    raise Problem("invalid_provider_input", message, 400)


def _blocked(message):
    raise Problem("provider_capability", message, 409)


def _text(value, maximum):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= maximum


def load_config(path_or_none):
    if path_or_none is None:
        return {"mode": "mock", "video_provider": "apimart", "providers": {}}
    try:
        with Path(path_or_none).open("rb") as file:
            data = file.read(io.MiB + 1)
        if len(data) > io.MiB:
            raise ValueError
        config = io.decode_json(data)
    except (OSError, ValueError, UnicodeError) as exc:
        raise Problem("provider_config", "无法读取供应商配置，请检查 JSON 文件。", 400) from exc
    if not isinstance(config, dict) or config.get("mode") not in ("mock", "live"):
        _invalid("配置 mode 必须为 mock 或 live。")
    config.setdefault("video_provider", "apimart")
    config.setdefault("providers", {})
    if config["video_provider"] not in ("apimart", "ark") or not isinstance(config["providers"], dict):
        _invalid("视频供应商或供应商配置格式无效。")
    for name, route in config["providers"].items():
        _check_route_config(name, route)
    return config


def _check_route_config(name, route):
    allowed = {"model", "key_env", "account_label", "evidence", "download_hosts",
               "reference_hosts", "media_refs", "resource_id", "voices"}
    if name == "apimart":
        allowed.update(("temporary_image_upload", "download_http_proxy", "video_http_proxy"))
    if name in _LOOPBACK_PROXY_ROUTES:
        allowed.add("http_proxy")
    if (name not in _MODELS or not isinstance(route, dict)
            or route.get("model") != _MODELS[name] or set(route) - allowed
            or not isinstance(route.get("key_env"), str) or not _ENV.fullmatch(route["key_env"])):
        _invalid("供应商配置包含不支持的型号、字段或密钥变量名。")
    if route.get("http_proxy") is not None:
        try:
            io.loopback_http_proxy_port(route["http_proxy"])
        except ValueError as exc:
            raise Problem("provider_config","供应商本地代理只能填写 http://127.0.0.1:端口。",400) from exc
    for proxy_field in ("download_http_proxy", "video_http_proxy"):
        if route.get(proxy_field) is not None:
            try:
                io.loopback_http_proxy_port(route[proxy_field])
            except ValueError as exc:
                raise Problem("provider_config", "Invalid local video proxy address.", 400) from exc
    if "temporary_image_upload" in route and type(route["temporary_image_upload"]) is not bool:
        _invalid("APIMart 临时图片上传开关须为布尔值。")
    if "account_label" in route and not _text(route["account_label"], 80):
        _invalid("供应商账号标识无效。")
    for group in ("download_hosts", "reference_hosts"):
        items = route.get(group, [])
        if (not isinstance(items, list) or len(items) > 16
                or any(not isinstance(i, str) or not _HOST.fullmatch(i) for i in items)):
            _invalid("供应商文件域名必须是明确列出的 HTTPS 主机名。")
    ev = route.get("evidence", {})
    capsets = ("documented", "contract", "account", "live")
    if not isinstance(ev, dict) or set(ev) - {"configuration_sha256", *capsets}:
        _invalid("供应商证据配置字段无效。")
    for k in capsets:
        vals = ev.get(k, [])
        if (not isinstance(vals, list) or len(vals) > 50
                or any(not isinstance(v, str) or not _ID.fullmatch(v) for v in vals)):
            _invalid("供应商能力证据应为能力标识列表。")
    for setting in ("media_refs", "voices"):
        value = route.get(setting, {} if setting == "media_refs" else [])
        if not isinstance(value, dict if setting == "media_refs" else list):
            _invalid("素材映射或音色列表格式无效。")
        if setting == "voices" and any(not isinstance(v, str) or not _ID.fullmatch(v) for v in value):
            _invalid("音色标识格式无效。")
        if setting == "media_refs":
            for digest, uri in value.items():
                if not _HEX.fullmatch(digest) or not _text(uri, 2048):
                    _invalid("素材映射必须按本地文件的 SHA-256 配对供应商资产。")
                # Config is a non-secret snapshot: don't accept signed URLs/tokens.
                try:
                    p = urlsplit(uri)
                    is_asset = uri.startswith("asset://") and bool(_ID.fullmatch(uri[8:]))
                    is_ref = (p.scheme == "https" and p.hostname in route.get("reference_hosts", [])
                              and p.port in (None, 443) and p.username is None
                              and p.password is None and not p.query and not p.fragment
                              and all(ord(c) > 32 and c != "\\" for c in uri))
                except ValueError:
                    is_asset, is_ref = False, False
                if not (is_asset or is_ref):
                    _invalid("素材需用供应商支持的资产 ID 或明确允许的无凭证 HTTPS 地址。")


def profile(config, kind, payload):
    if kind in ("text", "vision"):
        return "astra" if payload.get("complex") is True else "sol"
    if kind == "image":
        return "flare" if payload.get("fast") is True else "sunburst"
    if kind == _UPLOAD_KIND:
        return "apimart"
    if kind == "video":
        return config.get("video_provider", "apimart")
    return kind


def capability_fingerprint(config, route):
    settings = config.get("providers", {}).get(route, {})
    public = {k: v for k, v in settings.items() if k != "evidence"}
    if route == "apimart" and public.get("temporary_image_upload", False) is False:
        public.pop("temporary_image_upload", None)
    if route in _LOOPBACK_PROXY_ROUTES and public.get("http_proxy") is None:
        public.pop("http_proxy", None)
    if route == "apimart":
        for proxy_field in ("download_http_proxy", "video_http_proxy"):
            if public.get(proxy_field) is None:
                public.pop(proxy_field, None)
    canonical = json.dumps({"contract_version": 1, "route": route, "settings": public},
                           sort_keys=True, ensure_ascii=False, allow_nan=False,
                           separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _temporary_enabled(settings):
    if (settings.get("temporary_image_upload") is not True
            or not settings.get("reference_hosts")):
        _blocked("APIMart 临时首帧上传未启用，或尚未核实并填写供应商图片域名。")


def _sole_first_frame(refs):
    return (len(refs) == 1 and isinstance(refs[0], dict)
            and refs[0].get("type") == "image" and refs[0].get("role") == "first_frame")


def _verify_upload_shape(payload):
    sha, version = payload.get("source_sha256"), payload.get("source_version")
    if (not _text(payload.get("path"), 1024) or not isinstance(sha, str)
            or not _HEX.fullmatch(sha) or not isinstance(version, str)
            or not _ID.fullmatch(version)):
        _invalid("首帧上传须绑定本作品已复核的图片文件和来源版本。")


def _has_temporary_ref(payload):
    return any(isinstance(r, dict) and "upload_receipt" in r for r in payload.get("refs", []))


def first_frame_preflight(config, payload):
    """No file reads, no vendor access; check both capabilities before paid image preparation."""
    if config.get("mode") != "live" or config.get("video_provider", "apimart") != "apimart":
        _blocked("临时首帧路线仅用于已启用的 APIMart 正式制作。")
    # The planning sentinel does not reach the submit path.
    p = {**payload, "refs": [{"type":"image", "role":"first_frame", "path":"plan.png",
                              "upload_receipt": {}}]}
    p.pop("temporary_first_frame", None)
    video = _preflight(config, "video", p, trial=False)
    upload = _preflight(config, _UPLOAD_KIND,
               {"path":"plan.png", "source_sha256":"0"*64, "source_version":"plan"}, trial=False)
    return video | upload


def preflight_reference_plan(config, refs):
    """Reject a production phase that can't publish its planned local inputs.

    Call before any paid media preparation. Each prepared external reference
    must state the SHA-256 of the specific local file; newly generated files
    have no SHA yet and require a supported inline or verified upload route.
    """
    if config.get("mode") != "live":
        return
    route = config.get("video_provider", "apimart")
    if not isinstance(refs, list):
        _invalid("参考规划格式有误。")
    settings = config.get("providers", {}).get(route, {})
    if any(isinstance(r, dict) and r.get("temporary_upload") is True for r in refs):
        if route != "apimart" or not _sole_first_frame(refs):
            _blocked("APIMart 临时上传只支持一张明确作为首帧的图片，不替代其他引用。")
        _temporary_enabled(settings)
        return
    mapping = settings.get("media_refs", {})
    for ref in refs:
        if not isinstance(ref, dict) or ref.get("type") not in ("image", "audio", "video"):
            _invalid("参考规划需注明素材类型。")
        if route == "ark" and ref["type"] == "image":
            continue
        digest = ref.get("sha256")
        if not isinstance(digest, str) or not _HEX.fullmatch(digest) or digest not in mapping:
            _blocked("所选视频渠道没有此参考素材的已核验传入方式，未开始媒体制作。 "
                     "请选择支持本地图片输入的渠道，或配置与素材版本一致的供应商资产。")


def _strict_schema_supported(schema, *, root=True, depth=0):
    """Accept only the closed subset we also validate locally (no silent keywords)."""
    if not isinstance(schema, dict) or depth > 10:
        return False
    typ = schema.get("type")
    if typ not in ("object", "array", "string", "boolean", "integer", "number", "null"):
        return False
    if root and typ != "object":
        return False
    allowed = {"type", "description"}
    if "description" in schema and not _text(schema["description"], 1000):
        return False
    if typ == "object":
        allowed.update(("properties", "required", "additionalProperties"))
        props, required = schema.get("properties"), schema.get("required")
        if (not isinstance(props, dict) or not props or len(props) > 256
                or not isinstance(required, list) or len(required) != len(props)
                or any(not isinstance(k, str) for k in required)
                or set(required) != props.keys()
                or schema.get("additionalProperties") is not False):
            return False
        if any(not _text(k, 128) or not _strict_schema_supported(v, root=False, depth=depth+1)
               for k,v in props.items()):
            return False
    elif typ == "array":
        allowed.update(("items", "minItems", "maxItems"))
        minimum, maximum = schema.get("minItems", 0), schema.get("maxItems", 10000)
        if (type(minimum) is not int or type(maximum) is not int
                or not 0 <= minimum <= maximum <= 10000
                or not _strict_schema_supported(schema.get("items"), root=False, depth=depth+1)):
            return False
    elif typ == "string":
        allowed.add("enum")
        if "enum" in schema:
            choices = schema["enum"]
            if (not isinstance(choices,list) or not 1 <= len(choices) <= 256
                    or any(not isinstance(c,str) or len(c) > 1000 for c in choices)
                    or len(set(choices)) != len(choices)):
                return False
    return not (schema.keys() - allowed)


def _payload_caps(route, kind, payload):
    if not isinstance(payload, dict):
        _invalid("供应商输入应为对象。")
    if kind in ("text", "vision", "image"):
        images = payload.get("images", [])
        maximum = 1 if kind == "image" else 24
        if (not isinstance(images, list) or len(images) > maximum
                or any(not _text(p, 1024) for p in images)):
            _invalid("图片引用列表无效或超过适配器上限。")
        if "images_sha256" in payload:
            proven = payload["images_sha256"]
            if (not isinstance(proven,dict) or set(proven) != set(images)
                    or any(not isinstance(v,str) or not _HEX.fullmatch(v) for v in proven.values())):
                _invalid("已有参考图的版本须和请求中的文件逐一对应。")
        if kind == "text" or kind == "vision":
            if not _text(payload.get("instructions"), 100000) or "input" not in payload:
                _invalid("图文请求缺少任务说明或输入。")
            if kind == "vision" and not images:
                _invalid("视觉检查缺少实际画面。")
            caps = {"text"} | ({"vision"} if images else set())
            if "schema" in payload:
                if not _strict_schema_supported(payload["schema"]):
                    _invalid("结构化输出要求非空的严格对象格式：每个字段必填，不允许未声明字段。")
                caps.add("structured_output")
            return caps
        if not _text(payload.get("prompt"), 32000) or payload.get("ratio") not in _RATIOS:
            _invalid("图片请求缺少提示词或画幅错误。")
        return {"image_edit" if images else "image_generation"}
    if kind == _UPLOAD_KIND:
        _verify_upload_shape(payload)
        return {"temporary_image_upload"}
    if kind == "video":
        prompt_max = 4000 if route == "apimart" else 16000
        ratio, duration, audio = payload.get("ratio"), payload.get("duration"), payload.get("audio")
        if (not _text(payload.get("prompt"), prompt_max) or ratio not in _RATIOS
                or type(duration) is not int or not 4 <= duration <= 15
                or type(audio) is not bool):
            _invalid("视频请求需有提示词、横竖画幅、4–15 秒整数时长和明确的声音开关。")
        refs = payload.get("refs", [])
        allowed = {"image": {"reference_image", "first_frame", "last_frame"},
                   "video": {"reference_video"}, "audio": {"reference_audio"}}
        if not isinstance(refs, list) or len(refs) > 15:
            _invalid("视频引用素材列表无效或过多。")
        counts = {k: 0 for k in allowed}
        roles = []
        for ref in refs:
            if not isinstance(ref, dict):
                _invalid("视频引用素材必须注明文件、类型和用途。")
            fmt, role = ref.get("type"), ref.get("role")
            if (not isinstance(fmt, str) or fmt not in allowed
                    or not isinstance(role, str) or role not in allowed[fmt]
                    or not _text(ref.get("path"), 1024)):
                _invalid("视频引用素材类型、用途或路径无效。")
            counts[fmt] += 1
            roles.append(role)
        pairs = {"first_frame", "last_frame"}
        if (counts["image"] > 9 or counts["video"] > 3 or counts["audio"] > 3
                or (counts["audio"] and not (counts["image"] or counts["video"]))
                or (pairs.intersection(roles) and (any(role not in pairs for role in roles)
                    or len(set(roles)) != len(roles) or "first_frame" not in roles))):
            _blocked("引用组合不支持：音频参考需要画面；首尾帧不能与其他参考混用。")
        extra = set()
        if _has_temporary_ref(payload):
            if (route != "apimart" or not _sole_first_frame(refs)
                    or not isinstance(refs[0].get("upload_receipt"), dict)):
                _blocked("只允许 APIMart 的单张正式首帧使用临时图片回执。")
            extra.add("temporary_first_frame")
        return ({"video_720p", "portrait" if ratio == "9:16" else "landscape",
                 "native_audio" if audio else "silent_video"} | set(roles) | extra)
    if kind == "asr":
        if not _text(payload.get("path"), 1024):
            _invalid("识别请求缺少本作品音轨。")
        return {"streaming_asr", "stable_utterances", "timestamps"}
    if kind == "tts":
        if not _text(payload.get("text"), 10240) or not _text(payload.get("voice"), 100):
            _invalid("合成语音需注明文本和已配置音色。")
        return {"tts"}
    _blocked("未配置已验证的对齐服务或此供应商能力。")


def _credential(route):
    value = os.environ.get(route["key_env"], "")
    if not value or any(not 33 <= ord(c) <= 126 for c in value):
        raise Problem("provider_credentials", "该服务尚未配置可用凭据，请在运行程序的环境中设置。", 409)
    return value


def preflight(config, kind, payload):
    if kind == "video" and isinstance(payload, dict) and "temporary_first_frame" in payload:
        if payload.get("refs"):
            _blocked("临时首帧不能与其它参考素材混用。")
        return first_frame_preflight(config, payload)
    return _preflight(config, kind, payload, trial=False)


def _preflight(config, kind, payload, *, trial):
    if not isinstance(payload, dict):
        _invalid("供应商输入应为对象。")
    route = profile(config, kind, payload)
    required = _payload_caps(route, kind, payload)
    if config.get("mode") != "live":
        _blocked("当前为离线模拟，外部供应商未启用。")
    settings = config.get("providers", {}).get(route)
    if settings is None:
        _blocked("当前所选供应商尚未配置。")
    _check_route_config(route, settings)
    if kind == _UPLOAD_KIND or (kind == "video" and _has_temporary_ref(payload)):
        if config.get("video_provider", "apimart") != "apimart":
            _blocked("当前未选择 APIMart，拒绝在其他视频渠道上传图片。")
        _temporary_enabled(settings)
    evidence = settings.get("evidence", {})
    stages = ("documented", "contract") if trial else ("documented", "contract", "account", "live")
    if (not settings.get("account_label")
            or (not trial and capability_fingerprint(config, route) != evidence.get("configuration_sha256"))
            or any(not required.issubset(evidence.get(k, [])) for k in stages)):
        reason = "试验前需具备文档与离线契约证据：" if trial else "所选配置尚未完成这些能力的真实核验："
        _blocked(reason + "、".join(sorted(required)))
    if kind == "video" and not settings.get("download_hosts"):
        _blocked("尚未确认该视频服务的成品下载域名。")
    if kind == "asr":
        if settings.get("resource_id") not in voice.ASR_RESOURCES:
            _blocked("请选用账号已开通的豆包流式识别 2.0 资源。")
        if importlib.util.find_spec("websockets") is None:
            raise Problem("provider_dependency", "流式识别需另安装 requirements-voice.txt。", 503)
    if kind == "tts" and payload["voice"] not in settings.get("voices", []):
        _blocked("所选音色尚未核验。")
    _credential(settings)
    return required


def _done(result, usage=None, request_id=None):
    out = {"status": "done", "result": result, "usage": usage if isinstance(usage, dict) else {}}
    if isinstance(request_id, str) and _ID.fullmatch(request_id):
        out["request_id"] = request_id
    return out


def _identity(headers):
    headers = {k.lower(): v for k, v in headers.items()}
    return headers.get("x-request-id") or headers.get("x-tt-logid") or headers.get("x-tt-log-id")


# Narrow excerpt of the official Ark error codes, not arbitrary text supplied
# by a vendor/gateway. Dynamic parameter-name codes are allowed only for
# previously known Seedance schema fields, never for an echoed field value.
_ARK_DIAGNOSTIC_CODES = frozenset({
    "MissingParameter", "InvalidParameter", "InvalidParameter.TaskTypeConstraint",
    "InvalidParameter.TaskTypeMismatch", "InvalidParameter.UnsupportedParameter",
    "InvalidParameter.TosURLInvalid", "InvalidEndpoint.ClosedEndpoint",
    "InvalidArgumentError", "InvalidArgumentError.InvalidImageDetail",
    "InvalidArgumentError.InvalidPixelLimit", "InvalidImageURL.EmptyURL",
    "InvalidImageURL.InvalidFormat", "AuthenticationError", "InvalidAccountStatus",
    "AccessDenied", "OperationDenied.PermissionDenied", "OperationDenied.ServiceNotOpen",
    "OperationDenied.ServiceOverdue", "OperationDenied.ArkAccessRoleNotFound",
    "OperationDenied.TosAccessDenied", "AccountOverdueError",
    "InvalidEndpointOrModel.NotFound", "InvalidEndpointOrModel.ModelIDAccessDisabled",
    "ModelNotOpen", "Model.InvalidName", "UnsupportedModel", "PathNotFound",
    "RequestTimeout", "RateLimitExceeded", "RateLimitExceeded.EndpointRPMExceeded",
    "RateLimitExceeded.EndpointTPMExceeded", "RateLimitExceeded.EndpointFlexTPMExceeded",
    "ModelAccountRpmRateLimitExceeded", "ModelAccountTpmRateLimitExceeded",
    "ModelAccountConcurrentRequestsLimitExceeded", "APIAccountRpmRateLimitExceeded",
    "AccountRateLimitExceeded", "QuotaExceeded", "AccountQuotaExceeded",
    "SetLimitExceeded", "ServerOverloaded", "RequestBurstTooFast", "QueueFull",
    "InternalServiceError", "ModelLoading", "NoAvailableService",
    "ServiceConnectionRefused", "RequestCanceled", "ContentSecurityDetectionError",
    "SensitiveContentDetected", "SensitiveContentDetected.SevereViolation",
    "SensitiveContentDetected.Violence", "InputTextRiskDetection", "InputImageRiskDetection",
    "OutputTextRiskDetection", "OutputImageRiskDetection",
}) | frozenset(
    f"{family}.{field}"
    for family in ("InvalidParameter", "MissingParameter")
    for field in ("model", "content", "ratio", "resolution", "duration", "generate_audio",
                  "image_url", "video_url", "audio_url", "role", "text", "seed",
                  "watermark", "camera_fixed", "return_last_frame", "service_tier")
) | frozenset(
    f"{side}{medium}SensitiveContentDetected{suffix}"
    for side in ("Input","Output") for medium in ("Text","Image","Video","Audio","File")
    for suffix in ("", ".PolicyViolation", ".PrivacyInformation")
)
_ARK_REQUEST_ID = re.compile(
    r"(?:02[0-9a-fA-F]{51}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\Z"
)


def safe_ark_submit_diagnostic(value):
    """Reduce already-vetted diagnostic data to the only durable public fields."""
    if not isinstance(value,dict):
        return {}
    status = value.get("http_status")
    if type(status) is not int or not 200 <= status <= 599:
        return {}
    diag = {"http_status":status}
    provider_code = value.get("provider_code")
    if isinstance(provider_code,str) and provider_code in _ARK_DIAGNOSTIC_CODES:
        diag["provider_code"] = provider_code
    request_id = value.get("provider_request_id")
    if isinstance(request_id,str) and _ARK_REQUEST_ID.fullmatch(request_id):
        diag["provider_request_id"] = request_id
    return diag


def _ark_submit_diagnostic(status, metadata, raw, request_headers, submitted_body):
    # Never extract anything from error.message, request payload, or URLs.
    # Only the authoritative HTTP response status, a documented code and
    # documented X-Request-Id header are even considered for persistence.
    provider_code = None
    try:
        doc = io.decode_json(raw) if len(raw) <= 64 * 1024 else {}
        if isinstance(doc,dict) and isinstance(doc.get("error"),dict):
            provider_code = doc["error"].get("code")
    except (ValueError, TypeError, RecursionError):
        pass
    request_ids = [v for k,v in metadata.items() if k.lower()=="x-request-id"]
    request_id = request_ids[0] if len(request_ids) == 1 else None
    diag = safe_ark_submit_diagnostic({"http_status":status,"provider_code":provider_code,
                                      "provider_request_id":request_id})
    auth = next((v for k,v in (request_headers or {}).items() if k.lower()=="authorization"),"")
    for name in ("provider_code", "provider_request_id"):
        val = diag.get(name)
        if val and (val in auth or (isinstance(submitted_body,bytes)
                                   and val.encode("ascii") in submitted_body)):
            diag.pop(name)
    return diag


def _request(method, url, hosts, headers=None, body=None, *, mode, before_send=None,
             maximum=16 * io.MiB, exact_status=None, http_proxy=None, return_status=False):
    try:
        proxy = {"http_proxy":http_proxy} if http_proxy is not None else {}
        status, metadata, data = _transport.request(method, url, hosts, headers, body,
                                                   maximum=maximum, before_send=before_send, **proxy)
    except io.ConnectError as exc:
        if mode == "submit":
            message = ("未能通过已配置的本地代理建立供应商 HTTPS 连接，请求未发送。"
                       if http_proxy is not None else "未能建立 HTTPS 连接，请求未发送。")
            error = Problem("provider_connection", message, 503)
        else:
            error = Problem("query_unavailable", "暂时无法连接供应商，已保留原任务编号。", 503)
        error.transient = io.transient_connection(exc)
        raise error from exc
    except io.TransportError as exc:
        if mode == "submit":
            error = Problem("unknown", "未取得可靠的供应商回执，无法确认是否受理。", 502)
        else:
            error = Problem("query_unavailable", "供应商状态或文件暂时无法取得，已保留任务编号。", 503)
        error.transient = True
        raise error from exc
    ark_submit = mode == "submit" and method == "POST" and url == _ENDPOINT_ARK + _ARK_TASK

    def rejection(code, message, outward_status):
        error = Problem(code, message, outward_status)
        error.transient = status in (408, 425, 500, 502, 503, 504)
        if ark_submit:
            error.diagnostic = _ark_submit_diagnostic(status, metadata, data, headers, body)
        return error

    if status in (401, 403):
        raise rejection("provider_auth", "供应商认证失败或账号未开通该能力。", 403)
    if status == 413 and exact_status == 200:
        raise rejection("provider_file_size", "APIMart 拒绝了首帧文件大小，请核对该账号限制。", 413)
    if status == 429:
        if exact_status == 200:
            meaning = "APIMart 上传暂不可用，可能是额度不足或请求过频。"
            try:
                obj = io.decode_json(data)
                key = obj.get("error", {}).get("type")
                if key == "rate_limit_error":
                    meaning = "APIMart 上传过于频繁。"
                elif key == "rate_limit_exceeded" or isinstance(obj.get("overage"),dict):
                    meaning = "APIMart 的免费上传额度不足，或尚未确认超额费用。"
            except (ValueError, TypeError, AttributeError):
                pass
            retry = next((v for k,v in metadata.items() if k.lower() == "retry-after"), "")
            if retry.isascii() and retry.isdigit() and 0 < len(retry) <= 5:
                meaning += f"供应商建议至少等 {int(retry)} 秒再核对。"
            raise rejection("provider_rate_limited", meaning + " 未自动重传。", 429)
        raise rejection("provider_rate_limited", "供应商限流或配额不足。", 429)
    if status == 402:
        raise rejection("provider_quota", "供应商额度或账户余额不足。", 402)
    if (method=="GET" and mode=="query" and url.startswith(_ENDPOINT_OPENAI+"/v1/responses/")
            and status in (404,410)):
        error = rejection("response_lost", "原文字任务的结果已无法取回，未重新提交。请明确授权后再试。", 409)
        error.transient = status==404
        raise error
    if mode == "submit" and (status >= 500 or status in (408, 425) or 300 <= status < 400):
        raise rejection("unknown", "供应商未给出明确的提交结果，未自动重试。", 502)
    if not 200 <= status < 300:
        if mode != "submit":
            raise rejection("query_unavailable", "暂不能核实供应商任务或下载结果，保留原编号。", 503)
        raise rejection("provider_rejected", "供应商拒绝了这次请求，请核对配置和素材。", 502)
    if exact_status is not None and status != exact_status:
        raise rejection("unknown", "上传未返回预期回执，保留现场且不自动重传。", 502)
    return (metadata, data, status) if return_status else (metadata, data)


def _object(raw, mode):
    try:
        data = io.decode_json(raw)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, UnicodeError) as exc:
        if mode == "submit":
            raise Problem("unknown", "供应商回执格式不完整，无法确认是否受理或完成。", 502) from exc
        raise Problem("query_unavailable", "暂不能解读供应商查询结果，已保留任务编号。", 503) from exc


def _bearer(key, content_type="application/json"):
    return {"Authorization": "Bearer " + key, "Content-Type": content_type,
            "Accept": "application/json"}


def _image_input(root, path, payload):
    if "images_sha256" not in payload:
        return io.read_private(root, path, _IMAGE_CAP)
    data = upload.read_owned(root, path, _IMAGE_CAP)
    if hashlib.sha256(data).hexdigest() != payload["images_sha256"][path]:
        _blocked("读取的参考图与已登记版本不同，未发送。")
    return data


def _submit_text(settings, payload, root, before_send, *, trial=False, background_id=None):
    raw_input = payload["input"]
    if not isinstance(raw_input, str):
        raw_input = io.encode_json(raw_input).decode("utf-8")
    content = [{"type": "input_text", "text": raw_input}]
    image_total = 0
    for p in payload.get("images", []):
        data = _image_input(root, p, payload)
        image_total += len(data)
        if image_total > 32 * io.MiB:
            _invalid("图文请求中的图片总大小超过本地安全限制。")
        try:
            content.append({"type": "input_image", "image_url": io.image_url(data)})
        except ValueError:
            _invalid("图文输入图片须为 PNG、JPEG 或 WebP。")
    body = {
        "model": settings["model"], "store": False,
        "instructions": payload["instructions"] + "\n返回一个 JSON 对象。",
        "input": [{"role": "user", "content": content}],
        "text": {"format": {"type": "json_object"}},
    }
    if trial:
        body["max_output_tokens"] = 1200
    if background_id:
        if not isinstance(background_id,str) or not re.fullmatch("[0-9a-f]{32}",background_id):
            _invalid("文字请求缺少有效的本地流水号。")
        body["background"] = True
    if "schema" in payload:
        body["text"]["format"] = {"type": "json_schema", "name": "renren_result", "strict": True,
                                  "schema": payload["schema"]}
    headers = _bearer(_credential(settings))
    if background_id:
        # Support correlation only. This is not a lookup key or an idempotency guarantee.
        headers["X-Client-Request-Id"] = background_id
    meta, raw = _request("POST", _ENDPOINT_OPENAI + "/v1/responses", _HOST_OPENAI,
                         headers, io.encode_json(body), mode="submit",
                         before_send=before_send, http_proxy=settings.get("http_proxy"))
    response = _object(raw, "submit")
    task = response.get("id")
    valid = isinstance(task, str) and io.OPENAI_RESPONSE_ID.fullmatch(task)
    if background_id:
        terminal = response.get("status") in ("completed", "incomplete", "failed", "cancelled")
        if valid:
            # Persist the lookup ID before parsing even an inline terminal result.
            # Inline data is transient only: a restart can use the same GET.
            receipt = {"status":"pending", "task_id":task}
            request = _identity(meta)
            if isinstance(request,str) and _ID.fullmatch(request):
                receipt["request_id"] = request
            if terminal:
                receipt["inline"] = response
            return receipt
        if not terminal:
            error = Problem("unknown", "文字服务未返回可查询的任务编号。", 502)
            error.transient = not task and response.get("status") in ("queued", "in_progress")
            raise error
    return _text_result(response, payload, meta)


def poll_text(config, route, task, payload, *, inline=None):
    """Retrieve only the saved response. A request/trace ID is never a task ID."""
    if (config.get("mode") != "live" or route not in ("sol", "astra")
            or profile(config, "text", payload) != route or payload.get("images")
            or not isinstance(task, str) or not io.OPENAI_RESPONSE_ID.fullmatch(task)):
        _invalid("原文字任务的编号或配置无效。")
    settings = config.get("providers", {}).get(route)
    _check_route_config(route, settings)
    if inline is None:
        meta, raw = _request("GET", _ENDPOINT_OPENAI + "/v1/responses/" + task, _HOST_OPENAI,
                             _bearer(_credential(settings)), mode="query",
                             http_proxy=settings.get("http_proxy"))
        response = _object(raw, "query")
    else:
        meta, response = {}, inline
    if response.get("id") != task:
        raise Problem("query_unavailable", "文字结果与原编号不符，已保留原任务。", 503)
    status = response.get("status")
    if status in ("queued", "in_progress"):
        return {"status":"pending", "task_id":task}
    if status not in ("completed", "incomplete", "failed", "cancelled"):
        raise Problem("query_unavailable", "暂时无法核实文字任务状态，已保留原编号。", 503)
    return _text_result(response, payload, meta)


def _text_result(response, payload, meta):
    s = response.get("status")
    if s not in ("completed", "incomplete", "failed", "cancelled"):
        raise Problem("unknown", "OpenAI 未返回可确认的图文处理状态。", 502)
    if s != "completed" or response.get("error"):
        raise Problem("provider_failed", "图文服务未完成这次处理。", 502)
    try:
        output = []
        for item in response["output"]:
            if item.get("type") != "message":
                continue
            for part in item["content"]:
                if part.get("type") == "refusal":
                    raise Problem("provider_refused", "图文服务拒绝处理这份内容。", 422)
                if part.get("type") == "output_text":
                    output.append(part["text"])
        result = io.decode_json("".join(output).encode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError
        if "schema" in payload:
            _validate_json_shape(result, payload["schema"])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise Problem("provider_output", "图文服务已返回结果，但其格式不符合制作要求。", 502) from exc
    usage = _usage(response.get("usage"), response.get("model"))
    return _done(result, usage, _identity(meta) or response.get("id"))


def _validate_json_shape(data, schema):
    # Check the elementary structured-output subset and let the director check
    # story semantics; OpenAI strictly enforces the actual requested schema.
    if "const" in schema and schema["const"] != data:
        raise ValueError
    if "enum" in schema and data not in schema["enum"]:
        raise ValueError
    typ = schema.get("type")
    valid_type = {
        "object": isinstance(data, dict), "array": isinstance(data, list),
        "string": isinstance(data, str), "integer": type(data) is int,
        "number": type(data) in (float, int), "boolean": type(data) is bool,
        "null": data is None,
    }
    if typ and not any(valid_type.get(t) for t in (typ if isinstance(typ, list) else [typ])):
        raise ValueError
    if isinstance(data, dict):
        props = schema.get("properties", {})
        if set(schema.get("required", [])) - set(data):
            raise ValueError
        if schema.get("additionalProperties") is False and set(data) - set(props):
            raise ValueError
        for key in set(data) & set(props):
            _validate_json_shape(data[key], props[key])
    if isinstance(data, list) and isinstance(schema.get("items"), dict):
        if not schema.get("minItems", 0) <= len(data) <= schema.get("maxItems", len(data)):
            raise ValueError
        for item in data:
            _validate_json_shape(item, schema["items"])


def _usage(data, model=None):
    if not isinstance(data, dict):
        data = {}
    result = {k: data[k] for k in ("input_tokens", "output_tokens", "total_tokens",
                                  "completion_tokens", "prompt_tokens", "credits")
              if type(data.get(k)) in (int, float) and data[k] >= 0}
    if isinstance(model, str) and _ID.fullmatch(model):
        result["model"] = model
    return result


def _submit_image(settings, payload, root, before_send):
    files = payload.get("images", [])
    key = _credential(settings)
    size = "1536x864" if payload["ratio"] == "16:9" else "864x1536"
    if files:
        data = _image_input(root, files[0], payload)
        try:
            mime, body = io.image_multipart(settings["model"], payload["prompt"], size, data)
        except ValueError:
            _invalid("编辑图片须为 PNG、JPEG 或 WebP。")
        path = "/v1/images/edits"
    else:
        mime = "application/json"
        body = io.encode_json({"model": settings["model"], "prompt": payload["prompt"], "size": size, "n": 1})
        path = "/v1/images/generations"
    meta, raw = _request("POST", _ENDPOINT_OPENAI + path, _HOST_OPENAI, _bearer(key, mime), body,
                         mode="submit", maximum=32 * io.MiB, before_send=before_send,
                         http_proxy=settings.get("http_proxy"))
    obj = _object(raw, "submit")
    if obj.get("error"):
        raise Problem("provider_failed", "图片服务未完成本次生成或编辑。", 502)
    try:
        data = io.b64_bytes(obj["data"][0]["b64_json"], _IMAGE_CAP)
        result = io.save_image(root, data)
    except (KeyError, ValueError, IndexError, TypeError) as exc:
        raise Problem("provider_output", "图片服务已回执，但图片内容无效或不可解码。", 502) from exc
    return _done(result, _usage(obj.get("usage"), obj.get("model")), _identity(meta))


def _check_upload_url(url, hosts):
    return upload.public_url(url, hosts)


def _start_upload(config, settings, payload, root, before_send):
    image = upload.read_owned(root, payload["path"], upload.UPLOAD_MIB)
    if hashlib.sha256(image).hexdigest() != payload["source_sha256"]:
        _blocked("首帧和已复核的图片版本不一致，未上传。")
    mime, body, content_type, filename = upload.image_part(image)
    _, raw = _request("POST", _UPLOAD_URL, {"api.apimart.ai"},
                         _bearer(_credential(settings), mime), body, mode="submit",
                         before_send=before_send, maximum=64*1024, exact_status=200)
    obj = _object(raw, "submit")
    try:
        url,expires,usage = upload.safe_receipt(obj, image=image, filename=filename,
            content_type=content_type, hosts=settings["reference_hosts"])
    except (KeyError, TypeError, ValueError):
        # Do not chain exceptions from a returned URL, which may be signed.
        raise Problem("unknown", "首帧上传可能已受理，但回执无法核对，未重传。", 502) from None
    source = {k:payload[k] for k in ("source_sha256","source_version")}
    secret = io.encode_json({**source, "expires_at":expires,
        "configuration_sha256":capability_fingerprint(config,"apimart"), "url":url,
        "charged":usage["charged"]})
    result = upload.store_receipt(root, secret)
    result.update(source, expires_at=expires, charged=usage["charged"])
    return _done(result, usage)


def _upload_url(config, root, ref, *, check_address=True):
    receipt = ref["upload_receipt"]
    path = receipt.get("path")
    if not isinstance(path,str) or not _UPLOAD_FILE.fullmatch(path):
        _blocked("缺少该作品私有的上传回执。")
    _verify_upload_shape({"path":ref.get("path"),"source_sha256":receipt.get("source_sha256"),
                          "source_version":receipt.get("source_version")})
    charged = receipt.get("charged")
    if type(charged) is not bool or (charged and ref.get("charge_verified") is not True):
        _blocked("这次首帧上传费用需要核对，未提交视频。")
    expires = receipt.get("expires_at")
    if type(expires) is not int or expires <= int(time.time()) + upload.MIN_VALIDITY:
        _blocked("首帧链接已过期或剩余时间不足，未重传或提交新视频。")
    secret = upload.read_owned(root, path, upload.RECEIPT_LIMIT)
    if hashlib.sha256(secret).hexdigest() != receipt.get("sha256"):
        _blocked("本机首帧上传回执已改变，未提交视频。")
    try:
        decoded = io.decode_json(secret)
        if (not isinstance(decoded,dict)
                or any(decoded.get(k) != receipt.get(k)
                    for k in ("expires_at","source_sha256","source_version","charged"))
                or decoded.get("configuration_sha256") != capability_fingerprint(config,"apimart")):
            raise ValueError
        url = decoded.get("url")
        if check_address:
            url = _check_upload_url(url, config["providers"]["apimart"]["reference_hosts"])
    except (KeyError, TypeError, ValueError):
        _blocked("无法核对该首帧的归属或上传地址，未提交新视频。")
    image = upload.read_owned(root, ref["path"], upload.UPLOAD_MIB)
    if hashlib.sha256(image).hexdigest() != receipt["source_sha256"]:
        _blocked("首帧文件已不是当时上传的版本，未提交视频。")
    return url


def validate_upload_receipt(config, root, ref):
    """Recheck private receipt and source under Studio's send lease, without DNS/network."""
    _upload_url(config, root, ref, check_address=False)


def _video_refs(route, settings, payload, root):
    resolved = []
    total_image = 0
    durations = {"audio": Decimal(0), "video": Decimal(0)}
    refs = payload.get("refs", [])
    for ref in refs:
        fmt = ref["type"]
        data = io.read_private(root, ref["path"], _IMAGE_CAP if fmt == "image" else _VIDEO_CAP)
        sha = hashlib.sha256(data).hexdigest()
        addr = settings.get("media_refs", {}).get(sha)
        if not addr and route == "ark" and fmt == "image":
            total_image += len(data)
            if total_image > 32 * io.MiB:
                _blocked("本片参考图片总大小超出安全传输上限。")
            try:
                addr = io.image_url(data)
            except ValueError:
                _invalid("视频参考图必须为 PNG、JPEG 或 WebP。")
        if not addr:
            _blocked("没有与当前素材版本匹配、该视频服务可以读取的已核验资产。")
        if route == "apimart" and fmt in durations:
            try:
                duration, w, h = io.reference_duration(data, fmt)
                if fmt == "video" and (type(w) is not int or type(h) is not int
                                       or not 480 <= min(w, h) <= 720 or max(w, h) > 1280):
                    raise ValueError
            except (ValueError, KeyError, TypeError) as exc:
                raise Problem("provider_capability",
                              "APIMart 参考媒体无法核实规格，或视频超出 480p–720p 安全范围。", 409) from exc
            durations[fmt] += duration
        resolved.append((fmt, ref["role"], addr))
    if route == "apimart":
        if any(r["type"] == "video" for r in refs) and not Decimal("1.8") <= durations["video"] <= Decimal("15.2"):
            _blocked("APIMart 视频参考的总时长须在 1.8–15.2 秒内。")
        if durations["audio"] > 15:
            _blocked("APIMart 音频参考的总时长不能超过 15 秒。")
    return resolved


def _video_endpoint(route):
    return ((_ENDPOINT_APIMART, {"api.apimart.ai"}, "/v1/videos/generations", "/v1/tasks/")
            if route == "apimart" else (_ENDPOINT_ARK, {io.ARK_TASK_HOST}, _ARK_TASK, _ARK_TASK + "/"))


def _start_video(config, route, settings, payload, root, before_send):
    temporary = _has_temporary_ref(payload)
    upload_link = _upload_url(config,root,payload["refs"][0]) if temporary else None
    refs = [] if temporary else _video_refs(route, settings, payload, root)
    send = before_send
    if temporary:
        @contextmanager
        def send():
            if payload["refs"][0]["upload_receipt"]["expires_at"] <= int(time.time()) + upload.MIN_VALIDITY:
                _blocked("首帧链接剩余时间不足，未提交视频。")
            with io.send_scope(before_send):
                yield
    body = {"model": settings["model"], "duration": payload["duration"],
            "resolution": "720p", "generate_audio": payload["audio"]}
    if route == "apimart":
        body.update(prompt=payload["prompt"], size=payload["ratio"])
        if temporary:
            body["image_urls"] = [upload_link]
        elif any(r in {"first_frame", "last_frame"} for _, r, _ in refs):
            body["image_with_roles"] = [{"url": a, "role": r} for _, r, a in refs]
        else:
            for fmt, _, addr in refs:
                body.setdefault(fmt + "_urls", []).append(addr)
    else:
        body["ratio"] = payload["ratio"]
        body["content"] = [{"type": "text", "text": payload["prompt"]}]
        for fmt, role, addr in refs:
            key = fmt + "_url"
            body["content"].append({"type": key, key: {"url": addr}, "role": role})
    base, hosts, post, _ = _video_endpoint(route)
    submitted, headers = io.encode_json(body), _bearer(_credential(settings))
    meta, data, http_status = _request("POST", base + post, hosts,
                          headers, submitted, mode="submit", before_send=send,
                          http_proxy=settings.get("http_proxy" if route == "ark" else "video_http_proxy"),
                          return_status=True)
    try:
        obj = _object(data, "submit")
        pid = obj["data"][0]["task_id"] if route == "apimart" else obj["id"]
        if not isinstance(pid, str) or not _ID.fullmatch(pid):
            raise ValueError
    except (Problem, KeyError, ValueError, IndexError, TypeError, RecursionError):
        error = Problem("unknown", "未收到可靠的供应商任务编号，未自动再次提交。", 502)
        if route == "ark":
            error.diagnostic = _ark_submit_diagnostic(http_status, meta, data, headers, submitted)
        raise error from None
    out = {"status": "pending", "task_id": pid}
    request_id = _identity(meta)
    if isinstance(request_id, str) and _ID.fullmatch(request_id):
        out["request_id"] = request_id
    return out


def submit(config, kind, payload, root, *, before_send=None, background_id=None):
    if kind == "video" and isinstance(payload,dict) and "temporary_first_frame" in payload:
        _blocked("临时首帧须先取得已记录的私有上传回执，未提交视频。")
    preflight(config, kind, payload)
    return _submit_authorized(config, kind, payload, root, before_send, trial=False,
                              background_id=background_id)


def is_strict_sol(config, kind, payload):
    """Only the plain-text capability exercised by a successful estimate."""
    return (kind == "text" and isinstance(payload, dict) and not payload.get("complex")
            and profile(config, kind, payload) == "sol" and not payload.get("images")
            and "images_sha256" not in payload and "refs" not in payload
            and _strict_schema_supported(payload.get("schema")))


def preflight_estimate(config, kind, payload):
    """For intake or its verified same-work capability only; always check the new schema."""
    if not is_strict_sol(config, kind, payload):
        _invalid("只能提交符合格式的纯文字请求。")
    _preflight(config, kind, payload, trial=True)


def submit_estimate(config, kind, payload, root, *, before_send=None, background_id=None):
    preflight_estimate(config, kind, payload)
    return _submit_authorized(config, kind, payload, root, before_send, trial=False,
                              background_id=background_id)


def _submit_authorized(config, kind, payload, root, before_send, *, trial, background_id=None):
    name = profile(config, kind, payload)
    settings = config["providers"][name]
    if kind in ("text", "vision"):
        return _submit_text(settings, payload, root, before_send, trial=trial,
                            background_id=background_id if kind=="text" and not payload.get("images") and not trial else None)
    if kind == "image":
        return _submit_image(settings, payload, root, before_send)
    if kind == _UPLOAD_KIND:
        return _start_upload(config, settings, payload, root, before_send)
    if kind == "video":
        return _start_video(config, name, settings, payload, root, before_send)
    if kind == "asr":
        try:
            pcm = io.pcm16_mono(io.read_private(root, payload["path"], 64 * io.MiB))
        except ValueError:
            _invalid("本片音轨无法解码，或长度超过安全上限。")
        if trial and len(pcm) > 10 * 32000:
            _blocked("能力试验的识别音频最多 10 秒。")
        headers = voice.headers(_credential(settings), settings["resource_id"])
        return _done({"segments": voice.stream_asr(pcm, headers, before_send)},
                     request_id=headers["X-Api-Request-Id"])
    if kind == "tts":
        headers = voice.headers(_credential(settings), settings["model"])
        headers["Content-Type"] = "application/json"
        body = {"user": {"uid": "renren-director"},
                "req_params": {"text": payload["text"], "speaker": payload["voice"],
                               "audio_params": {"format": "mp3", "sample_rate": 24000}}}
        meta, data = _request("POST", voice.TTS_URL, {voice.ASR_HOST}, headers,
                              io.encode_json(body), mode="submit", maximum=24 * io.MiB,
                              before_send=before_send)
        try:
            result = io.save_tts(root, voice.parse_tts(data))
        except (ValueError, TypeError, UnicodeError) as exc:
            raise Problem("unknown", "语音合成回执中断或音频不可用，未自动重试。", 502) from exc
        return _done(result, request_id=_identity(meta) or headers["X-Api-Request-Id"])
    _blocked("没有此能力的可用适配器。")


def poll(config, kind, task_id, root):
    if (config.get("mode") != "live" or kind != "video" or not isinstance(task_id, str)
            or not _ID.fullmatch(task_id)):
        _invalid("异步任务查询参数无效。")
    route = config.get("video_provider")
    settings = config.get("providers", {}).get(route)
    if route not in ("apimart", "ark") or not settings:
        _blocked("原任务对应的视频供应商未配置。")
    _check_route_config(route, settings)
    base, hosts, _, get = _video_endpoint(route)
    proxy = settings.get("http_proxy") if route == "ark" else None
    api_proxy = proxy if route == "ark" else settings.get("video_http_proxy")
    meta, data = _request("GET", base + get + task_id, hosts,
                          _bearer(_credential(settings)), mode="query", http_proxy=api_proxy)
    obj = _object(data, "query")
    try:
        content = obj["data"] if route == "apimart" else obj
        if not isinstance(content, dict):
            raise ValueError
        returned_id = content.get("id") if route == "ark" else content.get("task_id", content.get("id"))
        if returned_id is not None and returned_id != task_id:
            raise ValueError
        state = content["status"]
        if state in ("failed", "expired", "cancelled", "canceled"):
            raise Problem("provider_failed", "视频供应商已结束该任务，未生成可用影片。", 502)
        if state in ("queued", "running", "pending", "processing", "submitted"):
            return {"status": "pending", "task_id": task_id}
        if state != ("completed" if route == "apimart" else "succeeded"):
            raise ValueError
        url = (content["result"]["videos"][0]["url"][0]
               if route == "apimart" else content["content"]["video_url"])
        if not isinstance(url, str) or not url:
            raise ValueError
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise Problem("query_unavailable", "无法核实该任务状态或视频地址，保留原编号。", 503) from exc
    download_hosts = set(settings.get("download_hosts", []))
    download_proxy = proxy
    if proxy is not None:
        download_hosts &= io.ARK_RESULT_HOSTS
    if route == "apimart" and settings.get("download_http_proxy") is not None:
        download_proxy = settings["download_http_proxy"]
        download_hosts &= io.APIMART_RESULT_HOSTS
    _, raw = _request("GET", url, download_hosts, mode="query",
                      maximum=_VIDEO_CAP, http_proxy=download_proxy)
    try:
        result = io.save_video(root, raw)
    except (ValueError, KeyError, TypeError) as exc:
        raise Problem("query_unavailable", "视频文件无法验证，保留原编号，不重新生成。", 503) from exc
    return _done(result, _usage(content.get("usage"), content.get("model")), _identity(meta) or task_id)


def cancel(config, kind, task_id):
    # There is no verified common safe cancellation contract. The application
    # may cancel local intent regardless; a remote job may continue billing.
    return False



def _trial_object(config, kind, payload, files_sha256=None):
    if (not isinstance(payload, dict) or kind not in
            ("text","vision","image","video","asr","tts",_UPLOAD_KIND)
            or (kind == "video" and "temporary_first_frame" in payload)):
        _invalid("试验请求类型或数据格式无效。")
    route = profile(config, kind, payload)
    _payload_caps(route, kind, payload)
    files = files_sha256 if files_sha256 is not None else {}
    if not isinstance(files, dict):
        _invalid("试验文件版本表格式无效。")
    paths = list(payload.get("images", [])) if kind in ("text","vision","image") else []
    if kind == "video":
        paths = [r["path"] for r in payload.get("refs",[])]
        if _has_temporary_ref(payload):
            r = payload["refs"][0]["upload_receipt"]
            if not isinstance(r.get("path"),str) or not _UPLOAD_FILE.fullmatch(r["path"]):
                _invalid("临时首帧试拍缺少可信的本地私有回执记录。")
            paths.append(r["path"])
    if kind in ("asr",_UPLOAD_KIND):
        paths = [payload["path"]]
    if set(paths) != set(files) or any(not isinstance(v,str) or not _HEX.fullmatch(v)
                                       for v in files.values()):
        _invalid("试验授权必须绑定每一个输入文件的 SHA-256。")
    if (len(io.encode_json(payload)) > 20000 or len(paths) > 2
            or (kind == "video" and payload["duration"] > 5)
            or (kind == "tts" and len(payload["text"]) > 200)):
        _blocked("单次试验须使用小样本：最多两个文件、5 秒成片或 200 字合成语音。")
    return {"revision":1, "route":route, "configuration_sha256":capability_fingerprint(config,route),
            "kind":kind, "payload":payload, "files":files}


def trial_fingerprint(config, kind, payload, files_sha256=None):
    """Compute what to authorize; this never reads credentials or calls a service."""
    exact = _trial_object(config, kind, payload, files_sha256)
    return hashlib.sha256(json.dumps(exact, sort_keys=True, allow_nan=False,
                                     ensure_ascii=False, separators=(",",":")).encode()).hexdigest()


class _TrialAdapter:
    """One-off adapter for Studio's separate trial ledger. Do not use in normal work."""
    def __init__(self, config, kind, payload, approved_sha256, files_sha256,
                 *, trusted_temporary=False):
        if (kind == _UPLOAD_KIND or (kind == "video" and _has_temporary_ref(payload))) and not trusted_temporary:
            _blocked("临时首帧试验只能绑定本机已审核来源或已核对上传回执。")
        self.approval = approved_sha256
        self.files = copy.deepcopy(files_sha256 or {})
        self.kind = kind
        self.payload = copy.deepcopy(payload)
        self.validate(config, kind, payload)
        self._submitting = threading.Lock()
        self._used = False

    def validate(self, config, kind, payload):
        if trial_fingerprint(config, kind, payload, self.files) != self.approval:
            _blocked("试验的实际请求、素材或配置与此次批准不一致。")
        _preflight(config, kind, payload, trial=True)

    def preflight(self, config, kind, payload):
        self.validate(config, kind, payload)

    def profile(self, config, kind, payload):
        return profile(config, kind, payload)

    def submit(self, config, kind, payload, root, *, before_send=None):
        self.validate(config, kind, payload)
        refs = {r["path"]: r["type"] for r in payload.get("refs", [])} if kind == "video" else {}
        ref_seconds = Decimal(0)
        for path, expected in self.files.items():
            data = io.read_private(root, path, 4 * io.MiB)
            if hashlib.sha256(data).hexdigest() != expected:
                _blocked("试验时的输入文件与批准版本不一致。")
            if refs.get(path) in ("video", "audio"):
                try:
                    duration, _, _ = io.reference_duration(data, refs[path])
                    ref_seconds += duration
                except (ValueError, TypeError, KeyError) as exc:
                    raise Problem("provider_capability","无法核实试验参考素材时长。",409) from exc
        if ref_seconds > 5:
            _blocked("一次试验中的视频和音频参考合计不得超过 5 秒。")
        # State keeps a durable grant/use checkpoint across process restarts.
        # This extra guard prevents inserting a second paid call in one session.
        with self._submitting:
            if self._used:
                _blocked("这次单次试验已经尝试，不能自动重发。")
            self._used = True
        return _submit_authorized(config, kind, payload, root, before_send, trial=True)

    def poll(self, config, kind, task_id, root):
        self.validate(config, kind, self.payload)
        return poll(config, kind, task_id, root)

    def cancel(self, config, kind, task_id):
        return False


def trial_adapter(config, kind, payload, approved_sha256, files_sha256=None, *,
                  trusted_temporary=False):
    """Isolate one exact trial. Only Studio's trusted provenance bridge may grant temp access."""
    return _TrialAdapter(config, kind, payload, approved_sha256, files_sha256,
                         trusted_temporary=trusted_temporary)


def trial_evidence(config, kind, payload, result, root, *, files_sha256=None):
    """Return a credentials-free receipt. Never create or set production evidence."""
    obj = _trial_object(config, kind, payload, files_sha256)
    exercised = sorted(_payload_caps(obj["route"], kind, payload))
    checks = {}
    manual = []
    if kind in ("text", "vision"):
        checks["structured_object"] = isinstance(result,dict)
        if "schema" in payload:
            try:
                _validate_json_shape(result, payload["schema"])
            except (ValueError, TypeError, KeyError):
                checks["matches_schema"] = False
            else:
                checks["matches_schema"] = True
        manual.append("核对内容是否理解到了关键事实；结构正确不等于结论正确。")
    elif kind == _UPLOAD_KIND:
        if (not isinstance(result,dict) or result.get("source_sha256") != payload["source_sha256"]
                or result.get("source_version") != payload["source_version"]):
            _blocked("试验缺少可核对的首帧上传结果或版本不匹配。")
        receipt_path = result.get("path")
        if not isinstance(receipt_path,str) or not _UPLOAD_FILE.fullmatch(receipt_path):
            _blocked("试验没有作品私有的首帧上传回执。")
        saved = upload.read_owned(root, receipt_path, upload.RECEIPT_LIMIT)
        if hashlib.sha256(saved).hexdigest() != result.get("sha256"):
            _blocked("首帧上传回执已改变。")
        checks["upload_receipt_verified"] = True
        checks["not_charged"] = result.get("charged") is False
        checks["expires_at"] = result.get("expires_at")
        manual.append("请核对供应商实际上传记录和费用；上传成功不证明 Seedance 已采用首帧。")
    elif kind in ("image","video","tts"):
        if not isinstance(result,dict):
            _blocked("试验没有形成可核验的本地媒体。")
        path = result.get("path")
        data = io.read_private(root, path, _VIDEO_CAP if kind == "video" else _IMAGE_CAP)
        checks["media_sha256"] = hashlib.sha256(data).hexdigest()
        checks["origin_digest_matches"] = checks["media_sha256"] == result.get("sha256")
        if not checks["origin_digest_matches"]:
            _blocked("试验媒体文件不再与回执版本一致。")
        if kind == "video":
            try:
                duration,w,h=io.reference_duration(data,"video")
                meta=io.video_metadata(data)
            except (ValueError, TypeError, KeyError) as exc:
                raise Problem("provider_output","试验视频的实际规格无法核验。",502) from exc
            expected = (1280,720) if payload["ratio"] == "16:9" else (720,1280)
            checks.update(width=w,height=h,duration_ms=round(duration*1000),
                          has_audio=any(x.get("codec_type")=="audio" for x in meta))
            checks["matches_dimensions"]=(w,h)==expected
            checks["matches_duration"]=abs(duration-Decimal(payload["duration"]))<=Decimal("0.1")
            checks["matches_audio"]=checks["has_audio"]==payload["audio"]
            manual.append("请实际视听并检查参考素材、画面、声音和时长。音轨存在不证明对白或口型正确。")
        elif kind == "image":
            try:
                w,h=io.picture_dimensions(data)
            except (ValueError, TypeError, KeyError) as exc:
                raise Problem("provider_output","试验图片的实际规格无法核验。",502) from exc
            checks.update(width=w,height=h)
            checks["matches_dimensions"]=(w,h)==((1536,864) if payload["ratio"]=="16:9" else (864,1536))
            manual.append("核对实际构图、角色和编辑内容，不把图片可解码当成内容合格。")
        else:
            manual.append("请实际听审正确文本和音色。不得凭听感臆造时码。")
    else:
        checks["has_stable_utterances"] = isinstance(result,dict) and bool(result.get("segments"))
        manual.append("请将稳定分句、时码和说话人标签对照原音后再判定。")
    # Observations such as has_audio=False aren't failures; compare the
    # requested mode via matches_audio and use only explicit verdict fields.
    verdict_fields = ("structured_object", "matches_schema", "origin_digest_matches", "matches_dimensions",
                      "matches_duration", "matches_audio", "has_stable_utterances",
                      "upload_receipt_verified", "not_charged")
    if any(checks.get(name) is False for name in verdict_fields):
        state = "output_mismatch"
    else:
        state = "awaiting_review"
    return {"route":obj["route"],"configuration_sha256":obj["configuration_sha256"],
            "trial_sha256":trial_fingerprint(config,kind,payload,files_sha256),
            "exercised":exercised,"protocol_checks":checks,"manual_review":manual,"status":state}
