# -*- coding: utf-8 -*-
"""
豆豆老师语音层：TTS（文字 → mp3）+ ASR（录音 → 文字）。

两套鉴权，代码自动判断用哪套：
  A. 语音平台 API Key（推荐，新版控制台「API Key 管理」签发）
     环境变量 ARK_SPEECH_KEY=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
     → TTS 走 v3 单向接口（std），ASR 走 v3 流式（资源 volc.seedasr.sauc.duration）
  B. 火山「语音技术」老控制台 AppID + Access Token
     环境变量 VOLC_APPID / VOLC_ACCESS_TOKEN
     → TTS 走 v1 接口，ASR 走 v2

对外接口（teacher_agent.py 只用这几个）：
  init(env) -> status dict
  synthesize(text, emotion) -> mp3 bytes
  transcribe(pcm16k, rate) -> str
  VoiceError

约定：浏览器录的是 16k / 16bit / 单声道 PCM；TTS 返回 mp3，浏览器直接播。
"""
import os
import re
import time
import gzip
import json
import uuid
import base64
import urllib.request
import urllib.error


def _log(msg):
    print(f"[voice] {msg}", flush=True)


# ============================================================================
# 常量
# ============================================================================
TTS_V1_URL = "https://openspeech.bytedance.com/api/v1/tts"
TTS_V3_URL = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
TTS_V3_URL_PLAN = "https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional"

ASR_WS_URL_V2 = "wss://openspeech.bytedance.com/api/v2/asr"
ASR_WS_V3_NOSTREAM = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream"
ASR_WS_V3_ASYNC = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
ASR_WS_V3_PLAN = "wss://openspeech.bytedance.com/api/v3/plan/sauc/bigmodel_nostream"

TTS_RESOURCE = "seed-tts-2.0"

# 二进制协议头
PROTO_VERSION = 0b0001
HEADER_SIZE = 0b0001
MSG_FULL_CLIENT = 0b0001
MSG_AUDIO_ONLY = 0b0010
MSG_FULL_SERVER = 0b1001
MSG_ERROR = 0b1111
FLAG_LAST_AUDIO = 0b0010
SER_JSON = 0b0001
COMP_GZIP = 0b0001

# v1 支持的情绪（只有部分音色认，默认不传）
EMO_MAP = {
    "happy": "happy",
    "sad": "sad",
    "angry": "angry",
    "surprise": "surprised",
    "encourage": "happy",
    "explain": "neutral",
    "thinking": "neutral",
    "oops": "sad",
    "idle": "neutral",
}

# 不走系统代理：本机常挂着梯子，会让语音接口超时
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class VoiceError(RuntimeError):
    pass


# ============================================================================
# 配置
# ============================================================================
class VoiceConfig:
    def __init__(self, env: dict):
        def g(k, d=""):
            return (os.environ.get(k) or env.get(k) or d).strip()

        self.appid = g("VOLC_APPID")
        self.token = g("VOLC_ACCESS_TOKEN")
        self.speech_key = g("ARK_SPEECH_KEY")        # 新版控制台 API Key

        self.tts_cluster = g("VOLC_TTS_CLUSTER")      # 留空 = 自动探测
        self.tts_voice = g("VOLC_TTS_VOICE")
        self.tts_emotion = g("VOLC_TTS_EMOTION")
        self.tts_speed = float(g("VOLC_TTS_SPEED", "1.0") or 1.0)
        self.tts_url = g("VOLC_TTS_URL")

        self.ark_speaker = g("ARK_TTS_SPEAKER", "zh_female_vv_uranus_bigtts")

        self.asr_cluster = g("VOLC_ASR_CLUSTER")
        self.asr_resource = g("VOLC_ASR_RESOURCE")
        self.asr_url = g("VOLC_ASR_URL")

        self.enabled = g("VOICE_ENABLED", "1") not in ("0", "false", "False")

    # --- 走哪条通道 -----------------------------------------------------
    @property
    def tts_mode(self) -> str:
        if not self.enabled:
            return "off"
        if self.speech_key:
            return "key"          # v3
        if self.appid and self.token:
            return "volc"         # v1
        return "browser"

    @property
    def asr_mode(self) -> str:
        if not self.enabled:
            return "off"
        if self.speech_key:
            return "key"          # v3
        if self.appid and self.token:
            return "volc"         # v2
        return "browser"

    def status(self) -> dict:
        m = self.tts_mode
        return {
            "tts": m,
            "asr": self.asr_mode,
            "voice": self.ark_speaker if m == "key" else (self.tts_voice or ""),
            "cluster": self.tts_cluster,
            "appid": bool(self.appid),
            "token": bool(self.token),
            "speech_key": bool(self.speech_key),
        }


# ============================================================================
# 文本预处理：念出来要顺口
# ============================================================================
_MATH_SAY = [
    (r"\\frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}", r"\2分之\1"),    # \frac{1}{3} → 3分之1
    (r"\\[a-zA-Z]+", ""),                                      # 其余 LaTeX 命令直接去
    (r"\\[()\[\]]", ""),
    (r"(?<![\d./])(\d+)\s*/\s*(\d+)(?![\d./])", r"\2分之\1"),   # 1/3 → 3分之1（不动日期）
    (r"\s*\+\s*", "加"),
    (r"\s*[=＝]\s*", "等于"),
    (r"\s*[×*]\s*(?=\d)", "乘"),
    (r"\s*÷\s*", "除以"),
    (r"(\d)\s*%", r"百分之\1"),
    (r"(?<=\d)\s*[-－]\s*(?=\d)", "减"),
    (r"[~≈<>≤≥⊙△□◇→←]", " "),
]

_SPEAK_FIX = [
    (r"\s*\n+\s*", "，"),
    (r"[*#`>_~]+", ""),
    (r"\((.*?)\)", r"\1"),
    (r"[\[\]]", ""),
    (r"…+", "，"),
    (r"[—–-]{2,}", "，"),
    (r"\s{2,}", "，"),
]


def speakable(text: str, max_len: int = 400) -> str:
    """去掉 Markdown / 符号，算式翻成人话，超长截断。"""
    t = (text or "").strip()
    for pat, rep in _MATH_SAY:
        t = re.sub(pat, rep, t)
    for pat, rep in _SPEAK_FIX:
        t = re.sub(pat, rep, t)
    t = re.sub(r"，{2,}", "，", t)
    t = re.sub(r"[，。！？、]{2,}", lambda m: m.group(0)[0], t)
    if len(t) > max_len:
        cut = t[:max_len]
        for sep in ("。", "！", "？", "，"):
            i = cut.rfind(sep)
            if i > max_len * 0.5:
                cut = cut[:i + 1]
                break
        t = cut
    return t.strip("，。 ")


def split_sentences(text: str, limit: int = 160):
    """单次请求的文本别太长，按句切块。"""
    out, buf = [], ""
    for ch in text:
        buf += ch
        if ch in "。！？；;!?\n" and len(buf) >= 40:
            out.append(buf.strip())
            buf = ""
        elif len(buf) >= limit:
            out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return [s for s in out if s] or ([text] if text else [])


# ============================================================================
# 缓存：开场白、鼓励语这类固定句子不重复烧钱
# ============================================================================
_cache: dict = {}
_CACHE_MAX = 160


def _cache_get(k):
    v = _cache.get(k)
    if v:
        _cache[k] = (v[0], time.time())
    return v[0] if v else None


def _cache_put(k, v):
    if len(_cache) >= _CACHE_MAX:
        oldest = sorted(_cache.items(), key=lambda kv: kv[1][1])[:20]
        for kk, _ in oldest:
            _cache.pop(kk, None)
    _cache[k] = (v, time.time())


# ============================================================================
# TTS
# ============================================================================
def _tts_v1(cfg: VoiceConfig, text: str, emotion: str = "", cluster: str = "", voice: str = "") -> bytes:
    """老控制台 AppID + Token：v1 整段合成，返回 mp3。"""
    cluster = cluster or cfg.tts_cluster or "volcano_tts"
    voice = voice or cfg.tts_voice or "zh_female_qingxin"
    audio_cfg = {
        "voice_type": voice,
        "encoding": "mp3",
        "speed_ratio": cfg.tts_speed,
        "volume_ratio": 1.0,
        "pitch_ratio": 1.0,
    }
    emo = EMO_MAP.get(emotion, "") if emotion else ""
    if cfg.tts_emotion:
        audio_cfg["emotion"] = cfg.tts_emotion
    elif emo and emo != "neutral":
        audio_cfg["emotion"] = emo

    body = {
        "app": {"appid": cfg.appid, "token": cfg.token, "cluster": cluster},
        "user": {"uid": "doubao-teacher"},
        "audio": audio_cfg,
        "request": {
            "reqid": str(uuid.uuid4()),
            "text": text,
            "text_type": "plain",
            "operation": "query",
            "with_frontend": 1,
            "frontend_type": "unitTson",
        },
    }
    # 注意：Bearer 与 token 之间是分号，不是空格
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer;{cfg.token}"}
    req = urllib.request.Request(cfg.tts_url or TTS_V1_URL,
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with _OPENER.open(req, timeout=30) as resp:
            obj = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise VoiceError(f"TTS HTTP {e.code}：{e.read().decode('utf-8', 'replace')[:300]}")
    except Exception as e:
        raise VoiceError(f"TTS 网络异常：{type(e).__name__} {e}")

    if obj.get("code") != 3000:
        raise VoiceError(f"TTS 失败 code={obj.get('code')} message={obj.get('message')}")
    data = obj.get("data")
    if not data:
        raise VoiceError("TTS 返回空音频")
    return base64.b64decode(data)


def _tts_v3(cfg: VoiceConfig, text: str, url: str = "") -> bytes:
    """语音平台 API Key：v3 单向接口，响应是分块 JSON 行，音频 base64 在 data。"""
    rid = str(uuid.uuid4())
    body = {
        "user": {"uid": "doubao-teacher"},
        "req_params": {
            "text": text,
            "speaker": cfg.ark_speaker,
            "audio_params": {"format": "mp3", "sample_rate": 24000},
        },
    }
    headers = {
        "Content-Type": "application/json",
        "X-Api-Key": cfg.speech_key,
        "X-Api-Resource-Id": TTS_RESOURCE,
        "X-Api-Request-Id": rid,
        "X-Api-Connect-Id": rid,
        "X-Control-Require-Usage-Tokens-Return": "*",
    }
    req = urllib.request.Request(url or TTS_V3_URL,
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with _OPENER.open(req, timeout=40) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise VoiceError(f"TTS(v3) HTTP {e.code}：{e.read().decode('utf-8', 'replace')[:300]}")
    except Exception as e:
        raise VoiceError(f"TTS(v3) 网络异常：{type(e).__name__} {e}")

    buf = bytearray()
    err = None
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        code = obj.get("code") or 0
        if code == 0 and obj.get("data"):
            buf.extend(base64.b64decode(obj["data"]))
        elif code == 20000000:            # 结束标记
            break
        elif code > 0:
            err = f"code={code} message={obj.get('message')}"
            break
    if err:
        raise VoiceError(f"TTS(v3) 失败 {err}")
    if not buf:
        raise VoiceError("TTS(v3) 返回空音频")
    return bytes(buf)


# v1 音色组合：小模型 ↔ 大模型；留空就自动探测，成功一次即锁定
_TTS_PRESETS = [
    ("volcano_tts", "zh_female_qingxin"),
    ("volc.service_type.10029", "zh_female_shuangkuaisisi_moon_bigtts"),
]
_tts_pick = None
_tts3_pick = None


def _tts_combos(cfg: VoiceConfig):
    if cfg.tts_cluster and cfg.tts_voice:
        return [(cfg.tts_cluster, cfg.tts_voice)]
    if cfg.tts_cluster:
        return [(cfg.tts_cluster, v) for _, v in _TTS_PRESETS]
    if cfg.tts_voice:
        return [(c, cfg.tts_voice) for c, _ in _TTS_PRESETS]
    return list(_TTS_PRESETS)


def synthesize(text: str, emotion: str = "") -> bytes:
    """文字 → mp3。命中缓存直接返回；通道失败自动换下一条。"""
    global _tts_pick, _tts3_pick
    cfg = CONFIG
    mode = cfg.tts_mode
    if mode == "off":
        raise VoiceError("语音已关闭（VOICE_ENABLED=0）")
    if mode == "browser":
        raise VoiceError("未配置语音凭证，请用浏览器朗读")

    spoken = speakable(text)
    if not spoken:
        raise VoiceError("没有可朗读的内容")

    key = f"{mode}|{cfg.ark_speaker if mode == 'key' else cfg.tts_voice}|{emotion}|{spoken}"
    hit = _cache_get(key)
    if hit:
        return hit

    t0 = time.time()

    if mode == "key":
        urls = [("std", TTS_V3_URL), ("plan", TTS_V3_URL_PLAN)]
        order = ([_tts3_pick] if _tts3_pick is not None else []) \
                + [i for i in range(len(urls)) if i != _tts3_pick]
        last = None
        for idx in order:
            tag, url = urls[idx]
            try:
                # 长回复按句切开并行合成，再按原顺序拼回 mp3（mp3 帧可直接拼接）
                segs = [spoken] if len(spoken) <= 120 else split_sentences(spoken, 180)
                if len(segs) > 1:
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(max_workers=min(4, len(segs))) as ex:
                        parts = list(ex.map(lambda sg: _tts_v3(cfg, sg, url), segs))
                    audio = b"".join(parts)
                else:
                    audio = _tts_v3(cfg, spoken, url)
                if _tts3_pick != idx:
                    _tts3_pick = idx
                    _log(f"TTS 锁定 {tag}")
                _cache_put(key, audio)
                _log(f"tts {len(spoken)}字 → {len(audio)//1024}KB {time.time()-t0:.2f}s")
                return audio
            except VoiceError as e:
                last = e
                _log(f"TTS({tag}) 不可用：{e}")
        raise last or VoiceError("TTS 全部通道失败")

    combos = _tts_combos(cfg)
    order = ([_tts_pick] if _tts_pick is not None and _tts_pick < len(combos) else []) \
            + [i for i in range(len(combos)) if i != _tts_pick]
    last = None
    for idx in order:
        cluster, voice = combos[idx]
        try:
            out = bytearray()
            for seg in split_sentences(spoken):
                out.extend(_tts_v1(cfg, seg, emotion, cluster, voice))
            audio = bytes(out)
            if _tts_pick != idx:
                _tts_pick = idx
                _log(f"TTS 锁定 cluster={cluster} voice={voice}")
            _cache_put(key, audio)
            _log(f"tts {len(spoken)}字 → {len(audio)//1024}KB {time.time()-t0:.2f}s")
            return audio
        except VoiceError as e:
            last = e
            _log(f"TTS 组合 {cluster}/{voice} 不可用：{e}")
    raise last or VoiceError("TTS 所有音色组合都失败")


# ============================================================================
# ASR（WebSocket 二进制协议）
# ============================================================================
def _pack(msg_type: int, payload: bytes, flags: int = 0, gz: bool = True) -> bytes:
    body = gzip.compress(payload) if gz else payload
    hdr = bytes([(PROTO_VERSION << 4) | HEADER_SIZE,
                 (msg_type << 4) | flags,
                 (SER_JSON << 4) | (COMP_GZIP if gz else 0),
                 0x00])
    return hdr + len(body).to_bytes(4, "big") + body


def _unpack(msg: bytes):
    """返回 (payload_dict, is_last)。

    响应帧带序列号时结构是 header(4) + seq(4) + size(4) + payload，
    flags 低 4 位为 0b0001/0b0011 即表示含序列号。
    """
    if len(msg) < 8:
        return None, False
    msg_type = msg[1] >> 4
    flags = msg[1] & 0x0F
    comp = msg[2] & 0x0F
    pos = 8 if flags in (0b0001, 0b0011) else 4
    if len(msg) < pos + 4:
        return None, False
    size = int.from_bytes(msg[pos:pos + 4], "big")
    payload = msg[pos + 4:pos + 4 + size]
    if comp == COMP_GZIP:
        try:
            payload = gzip.decompress(payload)
        except Exception:
            pass
    if msg_type == MSG_ERROR:
        raise VoiceError(f"ASR 服务端错误：{payload[:300]!r}")
    try:
        data = json.loads(payload.decode("utf-8", "replace"))
    except Exception:
        return None, False
    is_last = msg_type == MSG_FULL_SERVER and flags in (0b0010, 0b0011)
    return data, is_last


def _result_text(data: dict) -> str:
    """result 可能是 list[{text}] 也可能是 {text}，两种都接住。"""
    res = data.get("result")
    if isinstance(res, dict):
        return (res.get("text") or "").strip()
    if isinstance(res, list):
        out = ""
        for r in res:
            if isinstance(r, dict) and r.get("text"):
                out = r["text"].strip()
        return out
    return ""


# v3 识别通道：(标签, 地址, 资源ID)
#   豆包流式语音识别 2.0 → volc.seedasr.sauc.duration（新账号开的是这个）
#   豆包流式语音识别 1.0 → volc.bigasr.sauc.duration
_ASR_V3_COMBOS = [
    ("2.0", ASR_WS_V3_NOSTREAM, "volc.seedasr.sauc.duration"),
    ("1.0", ASR_WS_V3_NOSTREAM, "volc.bigasr.sauc.duration"),
    ("2.0-async", ASR_WS_V3_ASYNC, "volc.seedasr.sauc.duration"),
    ("2.0-plan", ASR_WS_V3_PLAN, "volc.seedasr.sauc.duration"),
]
_asr3_pick = None
_asr_pick = None
_AUDIO_CHUNK_MS = 100          # 每包 100ms：一次灌整段，服务端 VAD 不触发，拿不到结果


def _asr_v3_combos(cfg: VoiceConfig):
    if cfg.asr_url or cfg.asr_resource:
        return [("custom", cfg.asr_url or ASR_WS_V3_NOSTREAM,
                 cfg.asr_resource or "volc.seedasr.sauc.duration")]
    return list(_ASR_V3_COMBOS)


def _asr_ws(cfg: VoiceConfig, pcm: bytes, rate: int, url: str, resource: str) -> str:
    """v3 一句话识别：建连 → 下发配置 → 分块喂音频 → 收最终结果。"""
    try:
        from websockets.sync.client import connect
    except Exception as e:                                   # pragma: no cover
        raise VoiceError(f"缺少 websockets 依赖：{e}")

    rid = str(uuid.uuid4())
    headers = {
        # 新版控制台只认 X-Api-Key；老控制台用 App-Key + Access-Key
        **({"X-Api-Key": cfg.speech_key} if cfg.speech_key
           else {"X-Api-App-Key": cfg.appid, "X-Api-Access-Key": cfg.token}),
        "X-Api-Resource-Id": resource,
        "X-Api-Request-Id": rid,
        "X-Api-Connect-Id": rid,
        "X-Api-Sequence": "-1",
    }
    cfg_json = {
        "user": {"uid": "doubao-teacher"},
        "audio": {"format": "pcm", "codec": "raw", "rate": rate, "bits": 16, "channel": 1},
        "request": {"model_name": "bigmodel", "enable_itn": True, "enable_punc": True,
                    "enable_ddc": True, "show_utterances": True, "enable_nonstream": True},
    }

    try:
        with connect(url, additional_headers=headers, open_timeout=10, close_timeout=5,
                     max_size=8 * 1024 * 1024) as ws:
            ws.send(_pack(MSG_FULL_CLIENT, json.dumps(cfg_json, ensure_ascii=False).encode("utf-8"), gz=False))

            try:
                ack, _ = _unpack(ws.recv(timeout=10))
                if ack and ack.get("code") not in (0, 1000, 20000000, None):
                    raise VoiceError(f"ASR 拒绝 code={ack.get('code')} {ack.get('message')}")
            except VoiceError:
                raise
            except Exception:
                pass

            step = max(1600, int(rate * 2 * _AUDIO_CHUNK_MS / 1000))
            for i in range(0, len(pcm), step):
                last = i + step >= len(pcm)
                ws.send(_pack(MSG_AUDIO_ONLY, pcm[i:i + step],
                              flags=FLAG_LAST_AUDIO if last else 0, gz=False))

            text, deadline = "", time.time() + 30
            while time.time() < deadline:
                try:
                    msg = ws.recv(timeout=20)
                except Exception:
                    break
                if isinstance(msg, str):
                    msg = msg.encode()
                data, is_last = _unpack(msg)
                if not data:
                    continue
                code = data.get("code")
                if code not in (0, 1000, 20000000, None):
                    raise VoiceError(f"ASR 失败 code={code} message={data.get('message')}")
                t = _result_text(data)
                if t:
                    text = t
                if is_last:
                    break
            return text
    except VoiceError:
        raise
    except Exception as e:
        raise VoiceError(f"ASR 连接失败：{type(e).__name__} {e}")


def _asr_v2(cfg: VoiceConfig, pcm: bytes, rate: int, cluster: str = "") -> str:
    """老控制台 AppID + Token 的 v2 流式识别。"""
    try:
        from websockets.sync.client import connect
    except Exception as e:                                   # pragma: no cover
        raise VoiceError(f"缺少 websockets 依赖：{e}")

    rid = str(uuid.uuid4())
    headers = {
        "Authorization": f"Bearer;{cfg.token}",
        "X-Api-App-Key": cfg.appid,
        "X-Api-Access-Key": cfg.token,
        "X-Api-Resource-Id": cfg.asr_resource or "volc.bigasr.sauc.duration",
    }
    cfg_json = {
        "app": {"appid": cfg.appid, "token": cfg.token,
                "cluster": cluster or cfg.asr_cluster or "volcengine_input_common"},
        "user": {"uid": "doubao-teacher"},
        "audio": {"format": "raw", "codec": "raw", "rate": rate, "bits": 16, "channel": 1, "language": "zh-CN"},
        "request": {"reqid": rid, "sequence": 1, "nbest": 1,
                    "workflow": "audio_in,resample,partition,vad,fe,decode", "show_utterances": True},
    }
    try:
        with connect(cfg.asr_url or ASR_WS_URL_V2, additional_headers=headers,
                     open_timeout=10, close_timeout=5, max_size=8 * 1024 * 1024) as ws:
            ws.send(_pack(MSG_FULL_CLIENT, json.dumps(cfg_json, ensure_ascii=False).encode("utf-8")))
            ack, _ = _unpack(ws.recv(timeout=10))
            if ack and ack.get("code") not in (0, 1000, 20000000, None):
                raise VoiceError(f"ASR 拒绝 code={ack.get('code')} {ack.get('message')}")

            step = max(1600, int(rate * 2 * _AUDIO_CHUNK_MS / 1000))
            for i in range(0, len(pcm), step):
                last = i + step >= len(pcm)
                ws.send(_pack(MSG_AUDIO_ONLY, pcm[i:i + step],
                              flags=FLAG_LAST_AUDIO if last else 0))

            text, deadline = "", time.time() + 30
            while time.time() < deadline:
                try:
                    msg = ws.recv(timeout=20)
                except Exception:
                    break
                data, is_last = _unpack(msg)
                if not data:
                    continue
                code = data.get("code")
                if code not in (0, 1000, 20000000, None):
                    raise VoiceError(f"ASR 失败 code={code} message={data.get('message')}")
                t = _result_text(data)
                if t:
                    text = t
                if is_last:
                    break
            return text
    except VoiceError:
        raise
    except Exception as e:
        raise VoiceError(f"ASR 连接失败：{type(e).__name__} {e}")


def transcribe(pcm: bytes, rate: int = 16000) -> str:
    """录音（16k PCM）→ 文字。"""
    global _asr3_pick, _asr_pick
    cfg = CONFIG
    mode = cfg.asr_mode
    if mode == "browser":
        raise VoiceError("未配置语音凭证，请用浏览器识别")
    if mode == "off":
        raise VoiceError("语音已关闭")
    if len(pcm) < rate // 8:                       # < 0.25 秒，基本没声音
        raise VoiceError("录音太短了")

    t0 = time.time()
    if mode == "key":
        combos = _asr_v3_combos(cfg)
        order = ([_asr3_pick] if _asr3_pick is not None and _asr3_pick < len(combos) else []) \
                + [i for i in range(len(combos)) if i != _asr3_pick]
        last = None
        for idx in order:
            tag, url, resource = combos[idx]
            try:
                text = _asr_ws(cfg, pcm, rate, url, resource)
                if not text:
                    raise VoiceError("没识别出内容")
                if _asr3_pick != idx:
                    _asr3_pick = idx
                    _log(f"ASR 锁定 {tag}（{resource}）")
                _log(f"asr {tag} {len(pcm)//1024}KB → {len(text)}字 {time.time()-t0:.2f}s")
                return text
            except VoiceError as e:
                last = e
                _log(f"ASR({tag}) 不可用：{e}")
        raise last or VoiceError("ASR 全部通道失败")

    try:
        text = _asr_v2(cfg, pcm, rate)
        if not text:
            raise VoiceError("没识别出内容")
        _log(f"asr v2 {len(pcm)//1024}KB → {len(text)}字 {time.time()-t0:.2f}s")
        return text
    except VoiceError:
        raise


# ============================================================================
# 初始化
# ============================================================================
CONFIG = VoiceConfig({})


def init(env: dict):
    global CONFIG
    CONFIG = VoiceConfig(env)
    st = CONFIG.status()
    _log(f"TTS={st['tts']} ASR={st['asr']} voice={st['voice']}")
    return st
