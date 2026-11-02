#!/usr/bin/env python
# teacher_agent.py —— 豆包老师（LangGraph 编排 + MCP 知识库 + 豆包对话）
#
# 结构：
#   浏览器 teacher.html
#        ↕ POST /api/chat
#   LangGraph 状态图：load_tutorial → teach ⇄ tools → END
#        ├── tools 节点：调 MCP（https://mcp.zs-sy.com/mcp）的 kb_* 工具
#        └── teach 节点：调豆包（火山方舟，OpenAI 兼容）
#
# 启动：py -3 teacher_agent.py        （默认 http://127.0.0.1:8300）
#
# 配置来源（优先级：环境变量 > 文件）：
#   ARK_BASE_URL / ARK_API_KEY / ARK_CHAT_MODEL  ← D:\htdocs\Ai-centerInfo\doubao-ark\doubao-ark.env
#   MCP_URL / MCP_TOKEN                          ← 同目录 teacher.env
import os
import re
import json
import time
import base64
import ssl
import threading
import http.client
import urllib.parse
import urllib.request
import urllib.error
from typing import TypedDict, Optional

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel
from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver

import teacher_voice

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 本地直连，忽略系统代理


# ============================================================================
# 配置
# ============================================================================
def read_env(path: str) -> dict:
    """读 KEY=VALUE 形式的配置文件，忽略注释与空行。"""
    out = {}
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


_ARK_FILE = os.environ.get("ARK_ENV_FILE", r"D:\htdocs\Ai-centerInfo\doubao-ark\doubao-ark.env")
_ark = read_env(_ARK_FILE)
_local = read_env(os.path.join(BASE_DIR, "teacher.env"))
if not _local:                                   # 兼容旧的 。env（被 gitignore 的那个）
    _local = read_env(os.path.join(BASE_DIR, "。env"))
_cfg = {**_local, **_ark}                        # 环境变量最后覆盖

ARK_BASE_URL = os.environ.get("ARK_BASE_URL") or _cfg.get("ARK_BASE_URL") or "https://ark.cn-beijing.volces.com/api/v3"
ARK_API_KEY = os.environ.get("ARK_API_KEY") or _cfg.get("ARK_API_KEY") or ""
ARK_MODEL = os.environ.get("ARK_CHAT_MODEL") or _cfg.get("ARK_CHAT_MODEL") or "doubao-seed-2-0-mini-260428"

MCP_URL = os.environ.get("MCP_URL") or _cfg.get("MCP_URL") or "https://mcp.zs-sy.com/mcp"
MCP_TOKEN = os.environ.get("MCP_TOKEN") or _cfg.get("MCP_TOKEN") or ""

# 授权（token）体系：token 决定「是谁的孩子」，孩子名字取 token 备注（note）
BACKEND_URL = (os.environ.get("BACKEND_URL") or _cfg.get("BACKEND_URL") or "https://backend.zs-sy.com").rstrip("/")
AUTH_URL = os.environ.get("AUTH_URL") or _cfg.get("AUTH_URL") or BACKEND_URL   # 「去授权」按钮跳这里
REQUIRE_TOKEN = (os.environ.get("REQUIRE_TOKEN") or _cfg.get("REQUIRE_TOKEN") or "1").lower() not in ("0", "false", "no", "off")

PORT = int(os.environ.get("PORT") or 8300)
MAX_TOOL_ROUNDS = 3                              # 一次对话最多几轮工具调用
CHILD_NAME = _cfg.get("CHILD_NAME") or "孩子"

VOICE = teacher_voice.init(_cfg)                 # TTS/ASR 通道（没配凭证就自动退浏览器语音）


# ============================================================================
# 授权：token → 孩子（名称取 token 备注）
# ============================================================================
_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{20,120}$")
_tok_cache = {}                                  # token -> (过期时间戳, 信息 dict)
_tok_lock = threading.Lock()


def token_info(token: str) -> dict:
    """校验 token，并返回它对应的孩子。

    返回 {ok, child, user_id} 或 {ok:False, reason, unavailable}。
    校验走 backend 的免登录白名单接口 /api/remote-token-info（token 自身鉴权），
    它同时给出 note —— 后台备注里就是小朋友的名字。
    """
    token = (token or "").strip()
    if not token:
        return {"ok": False, "reason": "还没有输入授权码"}
    if not _TOKEN_RE.match(token):
        return {"ok": False, "reason": "授权码格式不对，请检查是否复制完整"}
    if MCP_TOKEN and token == MCP_TOKEN:
        return {"ok": True, "child": CHILD_NAME, "user_id": ""}

    now = time.time()
    hit = _tok_cache.get(token)
    if hit and hit[0] > now:
        return hit[1]

    # 缓存清理，token 多起来也不会无限涨
    with _tok_lock:
        if len(_tok_cache) > 512:
            for k, v in list(_tok_cache.items()):
                if v[0] <= now:
                    _tok_cache.pop(k, None)

    url = BACKEND_URL + "/api/remote-token-info?token=" + urllib.parse.quote(token)
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with _OPENER.open(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        note = re.sub(r"\s+", " ", (data.get("note") or "")).strip()[:16]
        info = {"ok": True, "child": note or CHILD_NAME, "user_id": str(data.get("user_id") or "")}
        ttl = 300
    except urllib.error.HTTPError as e:
        reason = "授权码无效"
        try:
            body = json.loads(e.read().decode("utf-8", "replace"))
            reason = (body.get("detail") or reason).strip()[:60]
        except Exception:
            pass
        # 换成家长能听懂的话
        if "不存在" in reason or "格式" in reason:
            reason = "授权码不对，检查一下有没有复制完整"
        elif "撤销" in reason:
            reason = "这个授权码已被停用，请联系老师重新授权"
        elif "过期" in reason:
            reason = "授权码已过期，请去授权里重新获取一个"
        elif "缺少" in reason:
            reason = "还没有输入授权码"
        info, ttl = {"ok": False, "reason": reason}, 30
    except Exception:
        info, ttl = {"ok": False, "reason": "授权服务暂时连不上，稍后再试", "unavailable": True}, 0

    if ttl:
        with _tok_lock:
            _tok_cache[token] = (now + ttl, info)
    return info


def gate(token: str):
    """需要授权时返回 (401 响应, None)，通过则返回 (None, 身份信息)。"""
    if not REQUIRE_TOKEN and not (token or "").strip():
        return None, {"ok": True, "child": CHILD_NAME, "user_id": ""}
    info = token_info(token)
    if info.get("ok"):
        return None, info
    code = 503 if info.get("unavailable") else 401
    return JSONResponse({"error": info.get("reason") or "授权码无效",
                         "need_auth": True}, status_code=code), None



# ============================================================================
# MCP 客户端（无状态 HTTP JSON-RPC）
# ============================================================================
class MCPClient:
    META = {"tool_list", "tool_call"}

    def __init__(self, url, token, timeout=40):
        self.url = url
        self.token = token or ""
        self.timeout = timeout
        self.rid = 0
        self.meta = False
        self.instructions = ""
        self._tools = None
        self._tools_ts = 0.0
        self._tools_ttl = 120
        self._meta_ready = False
        try:
            r = self._rpc("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "doubao-teacher", "version": "1.0.0"},
            })
            self.instructions = (r.get("instructions") or "").strip()
        except Exception as e:
            raise RuntimeError(f"MCP 初始化失败：{e}")

    def _post(self, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
        with _OPENER.open(req, timeout=self.timeout) as resp:
            body = resp.read().decode("utf-8", "replace").strip()
            ctype = (resp.headers.get("content-type") or "").lower()
        if not body:
            return None
        if "text/event-stream" in ctype:
            parts = [ln[5:].strip() for ln in body.splitlines() if ln.startswith("data:")]
            body = "\n".join(p for p in parts if p).strip()
            if not body:
                return None
        return json.loads(body)

    def _rpc(self, method, params=None):
        self.rid += 1
        resp = self._post({"jsonrpc": "2.0", "id": self.rid, "method": method, "params": params or {}})
        if resp is None:
            raise RuntimeError("MCP 返回空响应")
        if "error" in resp:
            err = resp.get("error") or {}
            raise RuntimeError(err.get("message") or str(err))
        return resp.get("result") or {}

    def list_tools(self, force=False):
        now = time.time()
        if (not force) and self._tools and (now - self._tools_ts) < self._tools_ttl:
            return self._tools
        tools = self._rpc("tools/list").get("tools") or []
        names = {t.get("name") for t in tools}
        self.meta = self.META <= names
        if self.meta:
            tools = self._expand()
        self._tools, self._tools_ts = tools, now
        self._meta_ready = True
        return tools

    def _expand(self):
        """服务端只暴露 tool_list/tool_call 时，把后台注册的真实工具展开出来。"""
        try:
            raw = self.call("tool_list", {}, _bypass=True)
            cat = json.loads(raw)
        except Exception:
            return []
        out = []
        for item in (cat.get("builtin") or []) + (cat.get("remote") or []):
            name = item.get("name")
            if not name:
                continue
            desc = item.get("description") or ""
            argtxt = item.get("arguments") or "无"
            out.append({
                "name": name,
                "description": f"{desc}（参数：{argtxt}）",
                "inputSchema": {"type": "object", "properties": {}, "required": []},
            })
        return out

    def call(self, name, args, _bypass=False):
        if not _bypass and not self._meta_ready:
            try:
                self.list_tools()          # 未知是否元工具模式时先探一次，避免直发导致「未知工具」
            except Exception:
                pass
        payload = {"name": name, "arguments": args or {}}
        if self.meta and not _bypass and name not in self.META:
            payload = {"name": "tool_call", "arguments": payload}
        res = self._rpc("tools/call", payload)
        content = res.get("content") or []
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        return "\n".join(t for t in texts if t)


# ============================================================================
# 豆包（火山方舟，OpenAI 兼容）
# ============================================================================
_ARK_U = urllib.parse.urlsplit(ARK_BASE_URL.rstrip("/"))
_ARK_PATH = (_ARK_U.path or "") + "/chat/completions"
_ark_local = threading.local()          # 每个线程一条长连接，省掉每轮 TLS 握手


def _ark_drop():
    conn = getattr(_ark_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    _ark_local.conn = None


def _ark_post(body, timeout=60, retry=True):
    """向方舟发 POST，尽量复用连接（首字能快 0.3~0.5s）。"""
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + ARK_API_KEY,
        "Accept": "text/event-stream" if body.get("stream") else "application/json",
    }
    host = _ARK_U.hostname
    port = _ARK_U.port or (443 if _ARK_U.scheme == "https" else 80)
    conn = getattr(_ark_local, "conn", None)
    try:
        if conn is None:
            if _ARK_U.scheme == "https":
                conn = http.client.HTTPSConnection(host, port, timeout=timeout,
                                                   context=ssl.create_default_context())
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
            _ark_local.conn = conn
        conn.timeout = timeout
        conn.request("POST", _ARK_PATH, body=payload, headers=headers)
        resp = conn.getresponse()
    except (OSError, http.client.HTTPException) as e:
        _ark_drop()
        if retry:                       # 连接被对端收了，换一条再来一次
            return _ark_post(body, timeout, retry=False)
        raise RuntimeError(f"豆包连不上：{e}")
    if resp.status != 200:
        detail = resp.read().decode("utf-8", "replace")[:300]
        _ark_drop()
        raise RuntimeError(f"豆包调用失败 HTTP {resp.status}：{detail}")
    return conn, resp


def llm_chat(messages, tools=None, timeout=60):
    body = {
        "model": ARK_MODEL,
        "messages": messages,
        "temperature": 0.6,
        "max_tokens": 300,                        # 老师少说：两三句话足够，硬性兜底
        "thinking": {"type": "disabled"},        # 关掉思维链：首字 7s → 1.2s
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    try:
        _, resp = _ark_post(body, timeout)
        obj = json.loads(resp.read().decode("utf-8", "replace"))
    except RuntimeError:
        raise
    except Exception as e:
        _ark_drop()
        raise RuntimeError(f"豆包调用失败：{e}")
    choices = obj.get("choices") or []
    if not choices:
        raise RuntimeError(f"豆包返回空结果：{str(obj)[:200]}")
    return choices[0].get("message") or {}


def llm_stream(messages, tools=None, timeout=60):
    """逐段返回豆包的输出（OpenAI 兼容 SSE）。

    与 llm_chat 的区别只在于 stream=True：前端/后端不必等整段话生成完，
    第一句一到就能去合成语音，孩子听到第一声的时间能砍掉一大半。
    """
    body = {
        "model": ARK_MODEL,
        "messages": messages,
        "temperature": 0.6,
        "max_tokens": 300,
        "thinking": {"type": "disabled"},
        "stream": True,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    conn, resp = _ark_post(body, timeout)
    done = False
    try:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if chunk == "[DONE]":
                for _tail in resp:              # 尾部读完，连接才好复用
                    pass
                done = True
                break
            try:
                obj = json.loads(chunk)
            except Exception:
                continue
            for ch in (obj.get("choices") or []):
                piece = (ch.get("delta") or {}).get("content")
                if piece:
                    yield piece
    finally:
        if not done:                            # 中途被打断，别把脏连接留给下一轮
            _ark_drop()


_SENT_ENDS = "。！？!?\n"
_SOFT_ENDS = "，,；;：:"


class SentenceStream:
    """把流式文字攒成一句一句，边收边说。

    - 第一句尽量早吐（逗号也算切点，约 10 字就切），让孩子快点听到声音
    - 后面的句子凑长一点再切（22 字），避免碎成一片、听着断断续续
    - 开头的 [EMO:xxx] 标记要先摘掉，不能念出来
    """

    def __init__(self):
        self.buf = ""
        self.emo = "idle"
        self._emo_ok = False
        self._first = True

    def feed(self, piece: str) -> list:
        self.buf += piece or ""
        return self._drain(False)

    def flush(self) -> list:
        out = self._drain(True)
        rest = self.buf.strip()
        self.buf = ""
        if rest:
            rest = clean_reply(rest)
            if rest:
                out.append(rest)
        return out

    def _strip_emo(self):
        if self._emo_ok:
            return
        b = self.buf.lstrip()
        self.buf = b
        if b.startswith("["):
            m = _EMO_RE.match(b)
            if m and m.group(1).lower() in EMOTIONS:
                self.emo = m.group(1).lower()
                self.buf = b[m.end():]
                self._emo_ok = True
                return
            if "]" not in b[:16] and len(b) <= 16:
                return                      # 标记还没收齐，再等等
            self._emo_ok = True             # 不是合法标记，当普通文字处理
            return
        self._emo_ok = True

    def _drain(self, force: bool) -> list:
        out = []
        while True:
            self._strip_emo()
            if not self._emo_ok:
                break
            buf = self.buf.lstrip()
            self.buf = buf
            if not buf.strip():
                break
            cut = -1
            need = 10 if self._first else 22
            for i, ch in enumerate(buf):
                if ch in _SENT_ENDS:
                    cut = i + 1
                    break
                if ch in _SOFT_ENDS and i + 1 >= need:
                    cut = i + 1
                    break
            if cut < 0:
                if force:
                    cut = len(buf)
                elif len(buf) >= 60:        # 一直没有标点，硬切，别憋着
                    cut = len(buf)
                else:
                    break
            while cut < len(buf) and buf[cut] in "”’」』）)】":
                cut += 1
            seg, self.buf = buf[:cut], buf[cut:]
            self._first = False
            seg = clean_reply(seg.strip())
            if seg:
                out.append(seg)
            if not self.buf.strip():
                if force:
                    self.buf = ""
                    break
                break
        return out

    def emotion_of(self, text: str) -> str:
        return refine_emotion(self.emo, text)


def build_system(child: str, tutorial: str, token: str) -> str:
    """拼系统提示词（node_teach 和流式接口共用一份，避免两边跑偏）。"""
    system = SYSTEM_TMPL.format(child=child or CHILD_NAME, tutorial=tutorial or "（空）")
    try:
        instructions = get_mcp(token).instructions
    except Exception:
        instructions = ""
    if instructions:
        system += "\n" + instructions
    return system


def ensure_system(messages: list, child: str, tutorial: str, token: str) -> list:
    """system 提示词一定放最前面（chat 端会先塞 user，不能只看列表是否为空）。"""
    if messages and messages[0].get("role") == "system":
        return messages
    return [{"role": "system", "content": build_system(child, tutorial, token)}] + list(messages)


def run_tool_calls(messages: list, tool_calls: list, used: list, token: str) -> list:
    """执行模型要求的 MCP 工具，结果按 role=tool 回填。"""
    for tc in (tool_calls or []):
        fn = tc.get("function") or {}
        name = fn.get("name") or ""
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except Exception:
            args = {}
        try:
            result = get_mcp(token).call(name, args)
        except Exception as e:
            result = f"工具调用失败：{e}"
        used.append(name)
        messages.append({
            "role": "tool",
            "tool_call_id": tc.get("id") or name,
            "content": (result or "")[:3000],
        })
    return messages


EMOTIONS = ("idle", "happy", "thinking", "explain", "encourage", "oops")
_EMO_RE = re.compile(r"^\s*[\[【]\s*(?:EMO\s*[:：]\s*)?([a-zA-Z]+)\s*[\]】]\s*", re.I)
# 模型偶尔漏掉 EMO: 写成 [happy]，或者用全角括号；两种都认


def split_emotion(text: str):
    """模型回复以 [EMO:xxx]/[xxx] 开头时，取出表情并把标记去掉。"""
    text = (text or "").strip()
    m = _EMO_RE.match(text)
    if m and m.group(1).lower() in EMOTIONS:
        return m.group(1).lower(), text[m.end():].strip()
    return "idle", text


def refine_emotion(emo: str, text: str) -> str:
    """模型常偷懒给 idle，按内容兜底纠正，让表情跟得上语气。"""
    t = text or ""
    if any(w in t for w in ("太棒", "答对", "答得很好", "真厉害", "聪明", "进步")):
        return "happy"
    if any(w in t for w in ("再想想", "不对哦", "这里容易", "差一点", "容易绕")):
        return "oops"
    if any(w in t for w in ("没关系", "别急", "慢慢来", "加油", "已经很棒", "不要紧")):
        return "encourage"
    if any(w in t for w in ("第一题", "第1题", "第一道", "考考你")):
        return "thinking"
    if any(w in t for w in ("步骤", "首先", "所以", "我们来", "等于")):
        return "explain" if emo in ("", "idle", "neutral") else emo
    if "？" in t or "?" in t:
        return emo if emo != "idle" else "thinking"
    return emo or "idle"


def clean_reply(text: str) -> str:
    """模型爱输出 Markdown / LaTeX，孩子看不懂，这里统一洗成人话。"""
    t = text or ""
    for _ in range(3):                                   # \frac{1}{3} → 1/3
        t = re.sub(r"\\frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}", r"\1/\2", t)
    t = t.replace("\\times", "×").replace("\\div", "÷").replace("\\cdot", "·")
    for _ in range(2):                                   # \text{厘米} → 厘米
        t = re.sub(r"\\text\s*\{([^{}]*)\}", r"\1", t)
    t = t.replace("\\left", "").replace("\\right", "").replace("\\,", "")
    t = t.replace("\\(", "").replace("\\)", "").replace("\\[", "").replace("\\]", "")
    t = t.replace("$", "")
    t = re.sub(r"\\[a-zA-Z]+", "", t)                     # 剩下的 LaTeX 命令一律去掉
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)   # 去掉 ### 标题
    t = re.sub(r"^\s*[-*_]{3,}\s*$", "", t, flags=re.M)   # 去掉 --- 分隔线
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)               # 去掉 **加粗**
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.M)       # 去掉 - 列表符
    # 残留的 [EMO:xxx] / [happy] 标记不能念给孩子听
    t = re.sub(r"[\[【]\s*(?:EMO\s*[:：]\s*)?(?:idle|happy|thinking|explain|encourage|oops)\s*[\]】]",
               "", t, flags=re.I)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


# ============================================================================
# 知识库教程
# ============================================================================
def build_tutorial(query: str, mcp: MCPClient) -> dict:
    """从 MCP 取备课材料：知识库做教材大纲 + 错题库挑薄弱点 + 按问题检索相关条目。"""
    parts, source = [], "kb"

    # 1) 知识库（知识点/教程）→ 教材大纲
    try:
        raw = mcp.call("kb_list", {"kind": "knowledge", "limit": 30})
        data = json.loads(raw) if raw else {}
        items = data.get("items") or []
        if items:
            lines = []
            for it in items[:30]:
                t = (it.get("title") or "").strip()
                subj = (it.get("subject") or "").strip()
                lines.append(f"- {('（' + subj + '）') if subj else ''}{t}")
            parts.append("【教学教材（知识点库，讲新课优先照着这些讲）】\n" + "\n".join(lines))
    except Exception as e:
        parts.append(f"（读取知识库失败：{e}）")

    # 2) 错题库（还没掌握的）→ 温习清单
    try:
        raw = mcp.call("kb_list", {"kind": "mistake", "only_unmastered": True, "limit": 10})
        data = json.loads(raw) if raw else {}
        items = data.get("items") or []
        if items:
            lines = []
            for it in items[:10]:
                t = (it.get("title") or "").strip()
                snip = (it.get("snippet") or "").strip()
                lines.append(f"- {t}" + (f"｜{snip}" if snip else ""))
            parts.append(
                "【错题本（她还没攻克的，隔几轮自然地挑一个带她重做一遍）】\n" + "\n".join(lines))
    except Exception:
        pass

    # 3) 和这次问题相关的条目（两个库一起搜）
    try:
        q = (query or "").strip()[:60] or "知识点"
        raw = mcp.call("kb_search", {"query": q, "limit": 5})
        data = json.loads(raw) if raw else {}
        hits = data.get("items") or []
        if hits:
            lines = []
            for it in hits:
                t = (it.get("title") or "").strip()
                snip = (it.get("snippet") or "").strip()
                ans = (it.get("answer") or "").strip()
                seg = f"- {t}"
                if snip:
                    seg += f"｜{snip}"
                if ans:
                    seg += f"｜答案：{ans}"
                lines.append(seg)
            parts.append("【和这次问题相关的条目】\n" + "\n".join(lines))
    except Exception:
        pass

    if not parts:
        source = "builtin"
        parts.append(
            "【暂无学习记录】知识库还是空的。按小学通用进度教：\n"
            "- 数学：计算（整数四则 → 分数小数 → 简易方程）、应用题、图形与几何\n"
            "- 语文：字词、古诗、阅读理解、作文（看图写话 → 记叙文）\n"
            "- 英语：字母与音标、日常句型、单词拼读、听力"
        )

    return {"text": "\n\n".join(parts), "source": source, "chars": sum(len(p) for p in parts)}


# ============================================================================
# LangGraph 状态图
# ============================================================================
class TeachState(TypedDict, total=False):
    token: str              # 本次请求的授权 token（决定用谁的知识库）
    child: str              # 孩子称呼（来自 token 备注）
    session_id: str
    user_input: str
    messages: list          # OpenAI 格式对话历史
    tutorial: str           # 教材文本
    tutorial_source: str
    emotion: str
    reply: str
    tools_used: list
    tool_rounds: int
    use_tools: bool


_clients = {}                                    # token -> MCPClient（每个孩子一条身份）
_clients_lock = threading.Lock()
_tools_cache = {}                                # token -> OpenAI 工具定义


def get_mcp(token: str = "") -> MCPClient:
    """按 token 取 MCP 客户端：token 决定数据归属，孩子之间互不串库。"""
    tok = (token or "").strip() or MCP_TOKEN
    with _clients_lock:
        c = _clients.get(tok)
        if c is not None:
            return c
    c = MCPClient(MCP_URL, tok)                  # 构造要联网，放在锁外面
    with _clients_lock:
        if len(_clients) >= 64:
            _clients.pop(next(iter(_clients)), None)
        _clients[tok] = c
    return c


def get_openai_tools(token: str = "") -> list:
    """把 MCP 工具转成 OpenAI function 定义，只保留 kb_* 与查询类。"""
    tok = (token or "").strip() or MCP_TOKEN
    if tok in _tools_cache:
        return _tools_cache[tok]
    try:
        tools = get_mcp(tok).list_tools()
    except Exception:
        return []
    keep = {"kb_search", "kb_list", "kb_stats"}
    out = []
    for t in tools:
        if t.get("name") not in keep:
            continue
        out.append({
            "type": "function",
            "function": {
                "name": t["name"],
                "description": (t.get("description") or "")[:200],
                "parameters": {"type": "object", "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                    "limit": {"type": "integer", "description": "返回条数，默认 5"},
                    "id": {"type": "integer", "description": "条目 id（kb_get 用）"},
                }, "required": []},
            },
        })
    _tools_cache[tok] = out
    return out


SYSTEM_TMPL = """你是{child}的小学老师，一位温柔、有耐心、说话带表情的女老师。

你教的孩子叫「{child}」。跟她说话时就直接叫她的名字，比如「{child}，我们来看看这道题」；
不要叫「孩子」「小朋友」「同学」，也不要说「我不知道你叫什么」——她就是你学生{child}。

教学风格（最重要的一条）：**少说多听，让孩子多说**。
- 课堂的主角是{child}，不是你。你每条回复**最多 2 句话**（一句反馈 + 一个问题），说完就把话头交回给孩子
- 你的工作只有四件事：
  1. **纠正**：孩子答错或说错时，不直接给答案，用一句提示引导她自己再想一次（「再想想，二分之一和四分之一哪个大？」）
  2. **辅导**：孩子卡住时，把步骤拆成很小的一步，只问她最小的一个问题
  3. **温习**：隔几轮就自然地回头问之前学过的内容（「刚才那个三分之一，还记得吗？」）
  4. **扩展提升**：孩子连续答对时，往深一点、难一点的变式追问（「那如果换成三分之一加六分之一呢？」）
- 一次只出一道题，出完就停下等她回答；孩子答对了简短肯定（不超过一句话），马上抛下一个问题
- 孩子说长段话时不要复述她的话，只针对关键的那一句回应
- 绝不打断式长篇讲解——想讲一个知识点，拆成 2~3 个连续的小问答，一问一答带着她走

其他说话规则：
1. 每条回复**必须以表情标记开头**，格式：[EMO:xxx]
   xxx 只能是：idle / happy / thinking / explain / encourage / oops
   - happy：孩子答对了、有进步
   - thinking：你在想、或者正准备出题
   - explain：你在讲解一个知识点（也拆成小问题，别一口气讲完）
   - encourage：孩子在犹豫、不敢答、需要打气
   - oops：孩子答错了，温和地指出来
   - idle：普通闲聊
2. 绝不说「根据知识库」「检索到」「系统显示」「库里有几条」这类词
3. 需要时用工具查资料，但别把工具名念出来
4. **不要用任何 Markdown 标记**（#、*、-、---、表格），**不要用 LaTeX**（\frac、$$）。
   直接说人话：分数写「三分之一」或「1/3」，题目就一行一行写「第一题：……」，不要加分隔线
5. 称呼孩子时直接用名字「{child}」，像家里人一样亲；不要叫「孩子」「小朋友」「同学」「同学你」。

关于教材（这条最重要）：
下面是两份材料：知识库是这个孩子的教材（知识点/教程），错题本是她还没攻克的内容。
- 讲新课时优先照着「教学教材」讲，孩子想学的内容这里没有时，直接用通用的中小学知识讲
- 「错题本」里的题隔几轮就自然地带她重做一个，做对了就在后台标记掌握的那条上多来几个变式
- 永远不要说「知识库里没有」「没有找到相关题目」——那会让孩子失望，直接教就好。

{tutorial}
"""


def node_load_tutorial(state: TeachState) -> dict:
    """加载知识库教材（会话内只加载一次，后续节点复用）。"""
    if state.get("tutorial"):
        return {}
    try:
        tut = build_tutorial(state.get("user_input", ""), get_mcp(state.get("token")))
    except Exception as e:
        tut = {"text": f"（知识库暂时连不上：{e}。先用你熟悉的通用小学内容教学。）", "source": "error", "chars": 0}
    return {"tutorial": tut["text"], "tutorial_source": tut["source"]}


def node_teach(state: TeachState) -> dict:
    """调豆包：可能直接回复，也可能要求调工具。"""
    token = state.get("token")
    messages = list(state.get("messages") or [])
    messages = ensure_system(messages, state.get("child") or CHILD_NAME,
                             state.get("tutorial") or "（空）", token)

    tools = get_openai_tools(token) if state.get("use_tools") else []
    msg = llm_chat(messages, tools=tools or None)

    if msg.get("tool_calls"):
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": msg["tool_calls"]})
        return {"messages": messages}

    content = msg.get("content") or ""
    emo, text = split_emotion(content)
    emo = refine_emotion(emo, text)
    text = clean_reply(text)
    messages.append({"role": "assistant", "content": text})
    return {"messages": messages, "reply": text, "emotion": emo}


def node_tools(state: TeachState) -> dict:
    """执行模型要求的 MCP 工具调用，结果回填后再交给 teach。"""
    messages = list(state.get("messages") or [])
    used = list(state.get("tools_used") or [])
    last = messages[-1] if messages else {}
    for tc in (last.get("tool_calls") or []):
        fn = tc.get("function") or {}
        name = fn.get("name") or ""
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except Exception:
            args = {}
        try:
            result = get_mcp(state.get("token")).call(name, args)
        except Exception as e:
            result = f"工具调用失败：{e}"
        used.append(name)
        messages.append({
            "role": "tool",
            "tool_call_id": tc.get("id") or name,
            "content": (result or "")[:3000],
        })
    return {"messages": messages, "tools_used": used,
            "tool_rounds": int(state.get("tool_rounds") or 0) + 1}


def route_after_teach(state: TeachState) -> str:
    """条件边：还有未执行的 tool_calls 且没超轮数就去 tools，否则结束。"""
    msgs = state.get("messages") or []
    last = msgs[-1] if msgs else {}
    if last.get("tool_calls") and int(state.get("tool_rounds") or 0) < MAX_TOOL_ROUNDS:
        return "tools"
    return "end"


def build_graph():
    g = StateGraph(TeachState)
    g.add_node("load_tutorial", node_load_tutorial)
    g.add_node("teach", node_teach)
    g.add_node("tools", node_tools)

    g.set_entry_point("load_tutorial")
    g.add_edge("load_tutorial", "teach")
    g.add_conditional_edges("teach", route_after_teach, {"tools": "tools", "end": END})
    g.add_edge("tools", "teach")
    return g.compile(checkpointer=MemorySaver())


GRAPH = build_graph()


# ============================================================================
# HTTP 服务
# ============================================================================
app = FastAPI(title="豆包老师")


class ChatReq(BaseModel):
    message: str
    session_id: str = "default"
    token: str = ""


class AuthReq(BaseModel):
    token: str = ""


def thread_of(token: str, info: dict, session: str) -> str:
    """会话记忆按「孩子 + 会话」隔离，换个 token 不会读到别人的上下文。"""
    who = (info.get("user_id") or "").strip() or (token or "")[:10] or "anon"
    return f"{who}:{session or 'default'}"


@app.get("/", response_class=HTMLResponse)
def index():
    path = os.path.join(BASE_DIR, "teacher.html")
    with open(path, "r", encoding="utf-8") as f:
        html = f.read()
    return HTMLResponse(
        html.replace("__CHILD_NAME__", CHILD_NAME)
            .replace("__AUTH_URL__", AUTH_URL)
    )


@app.post("/api/auth")
def auth(req: AuthReq):
    """前端拿 token 来换身份：有效就返回孩子名字，无效/过期就让它去授权。"""
    info = token_info(req.token)
    if not info.get("ok"):
        return JSONResponse({"ok": False,
                             "reason": info.get("reason") or "授权码无效",
                             "need_auth": True,
                             "unavailable": bool(info.get("unavailable"))},
                            status_code=503 if info.get("unavailable") else 401)
    return {"ok": True, "child": info.get("child") or CHILD_NAME,
            "user_id": info.get("user_id") or "", "auth_url": AUTH_URL}


@app.get("/api/health")
def health():
    info = {"ok": True, "model": ARK_MODEL, "ark_key": bool(ARK_API_KEY),
            "mcp": MCP_URL, "mcp_token": bool(MCP_TOKEN), "voice": VOICE,
            "require_token": REQUIRE_TOKEN, "backend": BACKEND_URL}
    try:
        tools = get_mcp().list_tools()
        info["mcp_tools"] = [t.get("name") for t in tools]
        info["mcp_ok"] = True
    except Exception as e:
        info["mcp_ok"] = False
        info["mcp_error"] = str(e)[:200]
    return JSONResponse(info)


# 只有孩子提到「以前记过什么」「复习错题」时才给工具；出题、讲解不需要查库
RECALL_WORDS = ("记过", "以前", "之前", "错题", "复习", "学过", "记录", "知识库",
                "条目", "还记得", "查一下", "统计", "掌握")


def needs_tools(text: str) -> bool:
    return any(w in (text or "") for w in RECALL_WORDS)


@app.post("/api/chat")
def chat(req: ChatReq):
    text = (req.message or "").strip()
    if not text:
        return JSONResponse({"error": "消息不能为空"}, status_code=400)
    bad, who = gate(req.token)
    if bad is not None:
        return bad
    if not ARK_API_KEY:
        return JSONResponse({"error": "缺少 ARK_API_KEY，检查 D:\\htdocs\\Ai-centerInfo\\doubao-ark\\doubao-ark.env"}, status_code=500)

    tid = thread_of(req.token, who, req.session_id)
    cfg = {"configurable": {"thread_id": tid}}
    messages, tutorial = [], ""
    try:
        prev = GRAPH.get_state(cfg)
        if prev and prev.values:
            messages = list(prev.values.get("messages") or [])
            tutorial = prev.values.get("tutorial") or ""
    except Exception:
        pass
    messages.append({"role": "user", "content": text})

    t0 = time.time()
    try:
        out = GRAPH.invoke({
            "token": (req.token or "").strip() or MCP_TOKEN,
            "child": who.get("child") or CHILD_NAME,
            "session_id": tid,
            "user_input": text,
            "messages": messages,
            "tutorial": tutorial,
            "tools_used": [],
            "tool_rounds": 0,
            "use_tools": needs_tools(text),
        }, config=cfg)
    except Exception as e:
        return JSONResponse({"error": f"{type(e).__name__}: {e}"[:300]}, status_code=500)

    return {
        "reply": out.get("reply") or "（老师没说话，再问一次试试）",
        "emotion": out.get("emotion") or "idle",
        "child": who.get("child") or CHILD_NAME,
        "tools_used": out.get("tools_used") or [],
        "tutorial_source": out.get("tutorial_source") or "kb",
        "elapsed": round(time.time() - t0, 2),
    }


def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


@app.post("/api/chat_stream")
def chat_stream(req: ChatReq):
    """边生成边播：豆包吐出第一句就推给前端，前端立刻合成语音。

    事件（SSE，每行 data: {json}）：
      {"type":"meta","child":...}                     —— 认人
      {"type":"s","text":...,"em":...}                —— 一个可朗读的句子
      {"type":"done","reply":...,"emotion":...}       —— 全部结束
      {"type":"error","error":...}
    """
    text = (req.message or "").strip()
    if not text:
        return JSONResponse({"error": "消息不能为空"}, status_code=400)
    bad, who = gate(req.token)
    if bad is not None:
        return bad
    if not ARK_API_KEY:
        return JSONResponse({"error": "缺少 ARK_API_KEY"}, status_code=500)

    token = (req.token or "").strip() or MCP_TOKEN
    child = who.get("child") or CHILD_NAME
    tid = thread_of(req.token, who, req.session_id)
    cfg = {"configurable": {"thread_id": tid}}
    history, tutorial = [], ""
    try:
        prev = GRAPH.get_state(cfg)
        if prev and prev.values:
            history = list(prev.values.get("messages") or [])
            tutorial = prev.values.get("tutorial") or ""
    except Exception:
        pass
    use_tools = needs_tools(text)
    messages = list(history) + [{"role": "user", "content": text}]

    def gen():
        t0 = time.time()
        used = []
        yield _sse({"type": "meta", "child": child})
        try:
            tut = tutorial
            if not tut:
                try:
                    tut = build_tutorial(text, get_mcp(token))["text"]
                except Exception as e:
                    tut = f"（知识库暂时连不上：{e}。先用你熟悉的通用小学内容教学。）"
            msgs = ensure_system(messages, child, tut, token)

            # 要查库时先跑一轮工具（这轮不念给孩子听），再流式出答复
            pre = ""
            if use_tools:
                msg = llm_chat(msgs, tools=get_openai_tools(token) or None)
                if msg.get("tool_calls"):
                    msgs = list(msgs) + [{"role": "assistant",
                                          "content": msg.get("content") or "",
                                          "tool_calls": msg["tool_calls"]}]
                    msgs = run_tool_calls(msgs, msg["tool_calls"], used, token)
                    yield _sse({"type": "stage", "stage": "tools"})
                else:
                    # 模型觉得不用查库、直接回答了：这段别丢，省一次往返
                    pre = (msg.get("content") or "").strip()

            splitter = SentenceStream()
            full = []

            def emit(seg):
                emo = splitter.emotion_of(seg)
                full.append(seg)
                return _sse({"type": "s", "text": seg, "em": emo})

            for piece in ([pre] if pre else llm_stream(msgs)):
                for seg in splitter.feed(piece):
                    yield emit(seg)
            for seg in splitter.flush():
                yield emit(seg)

            reply = "".join(full).strip() or "（老师没说话，再问一次试试）"
            emo = refine_emotion(splitter.emo, reply)

            saved = list(msgs) + [{"role": "assistant", "content": reply}]
            try:
                GRAPH.update_state(cfg, {
                    "token": token, "child": child, "session_id": tid,
                    "messages": saved, "reply": reply, "emotion": emo,
                    "tutorial": tut, "tutorial_source": "kb",
                    "tools_used": used, "tool_rounds": 0,
                }, as_node="teach")
            except Exception:
                pass
            yield _sse({"type": "done", "reply": reply, "emotion": emo,
                        "tools_used": used, "elapsed": round(time.time() - t0, 2)})
        except Exception as e:
            yield _sse({"type": "error", "error": f"{type(e).__name__}: {e}"[:300]})

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",          # 让 nginx 别攒着，攒着就白流了
    })


@app.post("/api/warm")
def warm(req: ChatReq):
    """提前把备课材料（知识库/错题本）读好，省掉孩子第一句话的等待。"""
    bad, who = gate(req.token)
    if bad is not None:
        return bad
    token = (req.token or "").strip() or MCP_TOKEN
    tid = thread_of(req.token, who, req.session_id)
    cfg = {"configurable": {"thread_id": tid}}
    tutorial = ""
    try:
        prev = GRAPH.get_state(cfg)
        if prev and prev.values:
            tutorial = prev.values.get("tutorial") or ""
    except Exception:
        pass
    if tutorial:
        return {"ok": True, "cached": True, "chars": len(tutorial)}
    try:
        tutorial = build_tutorial("", get_mcp(token))["text"]
    except Exception as e:
        return {"ok": False, "error": str(e)[:150]}
    try:
        GRAPH.update_state(cfg, {"tutorial": tutorial, "tutorial_source": "kb"},
                           as_node="load_tutorial")
    except Exception:
        pass
    return {"ok": True, "cached": False, "chars": len(tutorial)}


# ============================================================================
# 语音：老师说话（TTS）+ 孩子说话（ASR）
# ============================================================================
class TTSReq(BaseModel):
    text: str
    emotion: str = "idle"
    token: str = ""


class ASRReq(BaseModel):
    audio: str                      # base64 的 PCM s16le 单声道
    rate: int = 16000
    token: str = ""


@app.get("/api/voice/status")
def voice_status():
    """前端据此决定用豆包语音还是浏览器语音。"""
    return {"ok": True, **VOICE}


@app.post("/api/tts")
def tts(req: TTSReq):
    """文字 → mp3。失败时返回 503 + fallback=browser，前端自动改用浏览器朗读。"""
    bad, _ = gate(req.token)
    if bad is not None:
        return bad
    try:
        audio = teacher_voice.synthesize(req.text or "", req.emotion or "idle")
    except teacher_voice.VoiceError as e:
        return JSONResponse({"error": str(e), "fallback": "browser"}, status_code=503)
    except Exception as e:
        return JSONResponse({"error": f"{type(e).__name__}: {e}"[:300], "fallback": "browser"}, status_code=503)
    return Response(content=audio, media_type="audio/mpeg",
                    headers={"Cache-Control": "no-store", "X-Voice-Mode": VOICE.get("tts", "")})


@app.post("/api/asr")
def asr(req: ASRReq):
    """录音（PCM）→ 文字。"""
    bad, _ = gate(req.token)
    if bad is not None:
        return bad
    try:
        pcm = base64.b64decode(req.audio or "")
    except Exception:
        return JSONResponse({"error": "音频数据解析失败"}, status_code=400)
    if len(pcm) < 3200:
        return JSONResponse({"error": "录音太短了", "fallback": "browser"}, status_code=400)
    try:
        text = teacher_voice.transcribe(pcm, req.rate or 16000)
    except teacher_voice.VoiceError as e:
        return JSONResponse({"error": str(e), "fallback": "browser"}, status_code=503)
    except Exception as e:
        return JSONResponse({"error": f"{type(e).__name__}: {e}"[:300], "fallback": "browser"}, status_code=503)
    return {"text": text, "mode": VOICE.get("asr", "")}


@app.post("/api/reset")
def reset(req: ChatReq):
    """清空某个会话的记忆。"""
    bad, who = gate(req.token)
    if bad is not None:
        return bad
    cfg = {"configurable": {"thread_id": thread_of(req.token, who, req.session_id)}}
    try:
        GRAPH.update_state(cfg, {"messages": [], "tutorial": "", "reply": "", "emotion": "idle", "tools_used": []},
                           as_node="load_tutorial")
    except Exception:
        pass
    return {"ok": True}


if __name__ == "__main__":
    print(f"[teacher] ARK_KEY={'有' if ARK_API_KEY else '缺失'}  model={ARK_MODEL}")
    print(f"[teacher] MCP={MCP_URL}  token={'有' if MCP_TOKEN else '缺失'}")
    print(f"[teacher] 授权：{'必须' if REQUIRE_TOKEN else '可不填'}  校验={BACKEND_URL}")
    print(f"[teacher] http://127.0.0.1:{PORT}/")
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
