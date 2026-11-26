# -*- coding: utf-8 -*-
"""能力层：唯一的 I/O 出口（MCP 远程 + 方舟 LLM）。

职责边界（务必遵守）：
  1. 纯标准库 + 环境变量配置，零项目内 import；
  2. 所有 HTTP / JSON-RPC / 鉴权 / 缓存 / 降级都关在本文件，对上只暴露方法；
  3. 不 import 图、不碰 state、不读 Envelope——上层传什么就处理什么；
  4. 零配置可加载：没网络、没 key 时自动降级，图仍能跑完（返回空/提示）。

配置优先级：进程环境变量 > .env（脚本同目录或上级根目录）> 代码默认值
  模型套件：LLM_PROFILE=套件名，读 LLM_<套件名>_BASE_URL/_API_KEY/_CHAT_MODEL；
  未配 LLM_PROFILE 或键不全时回落旧变量 ARK_BASE_URL / ARK_API_KEY / ARK_CHAT_MODEL
  MCP_URL / MCP_TOKEN
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
from urllib.parse import urlsplit

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 本地直连，忽略系统代理


def _usage_log_path() -> str:
    """token 用量日志路径：与 graph_core._log_path 同口径。
    优先 LOG_DIR（桌面端注入项目根 logs/）；源码模式落项目根 logs/；
    打包后 __file__ 指向临时解压目录，兜底落 exe 同目录 logs/。"""
    env = os.environ.get("LOG_DIR")
    if env:
        return os.path.join(env, "token_usage.log")
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "logs", "token_usage.log")


def _log_usage(usage: dict, model: str, identity: str = "") -> None:
    """token 消耗独立落盘：追加一行 JSON 到 token_usage.log。

    与节点调试日志（graph_core.log）分开，统计脚本 evals/usage_stats.py 读它；
    identity 是用户身份 token（envelope 归一化后的 identity），区分是谁消耗的；
    ARK 未返回 usage 时跳过，写盘失败也不影响对话。
    """
    if not usage:
        return
    try:
        path = _usage_log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        line = json.dumps({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "identity": (identity or "").strip(),                 # 用户身份 token
            "model": model,
            "prompt_tokens": usage.get("prompt_tokens"),          # 输入 token
            "completion_tokens": usage.get("completion_tokens"),  # 输出 token
            "total_tokens": usage.get("total_tokens"),            # 合计
        }, ensure_ascii=False)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass                                                      # 写不了就跳过，不崩


# ---------------------------------------------------------------------------
# 配置（模块加载时读一次；无需配置文件也能 import）
# ---------------------------------------------------------------------------
def _env(name: str, default: str = "") -> str:
    return os.environ.get(name) or default


def _load_env_file() -> None:
    """把 .env 的 KEY=VALUE 注入进程环境变量；已有非空值优先。

    兼容两种部署位置：脚本同目录（扁平 scp）与上级项目根目录（本地）。
    纯标准库、零项目内 import；文件不存在或读失败都静默跳过。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, ".env"),
                 os.path.join(os.path.dirname(here), ".env")):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip().strip('"').strip("'")
                    if k and not os.environ.get(k):
                        os.environ[k] = v
        except OSError:
            pass
        break


_load_env_file()


MCP_URL = _env("MCP_URL", "https://mcp.zs-sy.com/mcp")
MCP_TOKEN = _env("MCP_TOKEN")


def _llm_config() -> tuple[str, str, str]:
    """按 LLM_PROFILE 选一套模型配置，返回 (base_url, api_key, model)。

    .env 里每套模型用前缀区分：LLM_<PROFILE>_BASE_URL / _API_KEY / _CHAT_MODEL，
    例如 LLM_PROFILE=deepseek 时读 LLM_DEEPSEEK_*。规则：
      1. 有 LLM_PROFILE 且对应键齐全 → 用该套（运行中改环境变量即热切换）；
      2. 否则回落旧 ARK_* 变量（服务器/老配置零改动，行为不变）。
    """
    p = _env("LLM_PROFILE").strip()
    if p:
        pre = "LLM_" + p.upper() + "_"
        if (pre + "API_KEY") in os.environ:      # 套件已在 .env 登记 → 以它为准
            return (_env(pre + "BASE_URL").rstrip("/"),
                    _env(pre + "API_KEY"),
                    _env(pre + "CHAT_MODEL"))
        # profile 指向的套件没有登记 → 回落旧配置，保证不空跑
    # 回落：旧配置（ARK_*），保持既有部署不变
    return (_env("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3").rstrip("/"),
            _env("ARK_API_KEY"),
            _env("ARK_CHAT_MODEL", "doubao-seed-2-0-mini-260428"))


def _llm_profiles() -> list[str]:
    """扫描环境变量里配了 API_KEY 的模型套件名，供桌面端下拉框展示（空 key 不列出）。"""
    names = set()
    for k, v in os.environ.items():
        if k.startswith("LLM_") and k.endswith("_API_KEY") and v.strip():
            mid = k[len("LLM_"):-len("_API_KEY")]
            if mid and mid != "_":
                names.add(mid.lower())
    return sorted(names)


TIMEOUT = 40


# ---------------------------------------------------------------------------
# MCP 客户端：HTTP JSON-RPC，无状态，带工具缓存与降级
# ---------------------------------------------------------------------------
class MCPClient:
    """一个 identity 一个实例；token 决定数据归属，孩子之间不串库。"""

    def __init__(self, url: str, token: str, timeout: int = TIMEOUT):
        self.url, self.token, self.timeout = url, token or "", timeout
        self.rid = 0
        self._tools: list | None = None
        self._tools_ts = 0.0
        self._tools_ttl = 120
        self.instructions = ""

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        self.rid += 1
        body = json.dumps({"jsonrpc": "2.0", "id": self.rid,
                           "method": method, "params": params or {}},
                          ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        with _OPENER.open(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8", "replace").strip()
        # 兼容 text/event-stream 返回
        if raw.startswith("data:"):
            raw = "\n".join(l[5:].strip() for l in raw.splitlines()
                            if l.startswith("data:") and l[5:].strip())
        obj = json.loads(raw) if raw else {}
        if "error" in obj:
            raise RuntimeError(str((obj.get("error") or {}).get("message") or obj["error"]))
        return obj.get("result") or {}

    def initialize(self) -> None:
        """取系统说明；失败不致命，instructions 留空。"""
        try:
            r = self._rpc("initialize", {"protocolVersion": "2024-11-05",
                                          "capabilities": {},
                                          "clientInfo": {"name": "agent", "version": "1.0"}})
            self.instructions = str(r.get("instructions") or "").strip()
        except Exception:
            self.instructions = ""

    def list_tools(self) -> list[dict]:
        """工具声明：120s 缓存；不可达返回 []（降级，不打断对话）。"""
        now = time.time()
        if self._tools is not None and (now - self._tools_ts) < self._tools_ttl:
            return self._tools
        try:
            self._tools = self._rpc("tools/list").get("tools") or []
        except Exception:
            self._tools = []
        self._tools_ts = now
        return self._tools

    def call(self, name: str, args: dict | None = None) -> str:
        """执行工具，返回文本结果；失败返回错误串交给模型兜底。"""
        try:
            res = self._rpc("tools/call", {"name": name, "arguments": args or {}})
            parts = [c.get("text", "") for c in (res.get("content") or [])
                     if isinstance(c, dict) and c.get("type") == "text"]
            return "\n".join(t for t in parts if t)
        except Exception as e:
            return f"工具调用失败（{type(e).__name__}）：{e}"


# ---------------------------------------------------------------------------
# 能力门面：对图暴露的四个方法 + 按 identity 的客户端缓存
# ---------------------------------------------------------------------------
class Capabilities:
    """MCP + LLM 的统一门面。进程级单例，按 identity 隔离客户端。"""

    _KEEP_TOOLS = {"kb_search", "kb_list", "kb_stats"}

    def __init__(self):
        self._clients: dict[str, MCPClient] = {}
        self._tools_cache: dict[str, list] = {}
        self._lock = threading.Lock()

    # ---- 内部：按 identity 取客户端 ---------------------------------------
    def client(self, identity: str = "") -> MCPClient:
        key = (identity or "").strip() or MCP_TOKEN or "default"
        with self._lock:
            hit = self._clients.get(key)
        if hit is not None:
            return hit
        c = MCPClient(MCP_URL, key)                 # 构造不联网，放锁外
        c.initialize()                              # 仅取 instructions，失败降级
        with self._lock:
            self._clients[key] = c
        return c

    # ---- 契约四方法 --------------------------------------------------------
    def load_tutorial(self, query: str, identity: str = "") -> dict:
        """备课：知识库大纲 + 错题 + 相关条目；每段独立降级。"""
        c = self.client(identity)
        parts: list[str] = []
        checks = (
            ("kb_list", {"kind": "knowledge", "limit": 30}, "【教材大纲】"),
            ("kb_list", {"kind": "mistake", "only_unmastered": True, "limit": 10}, "【错题本】"),
            ("kb_search", {"query": (query or "知识点")[:60], "limit": 5}, "【相关条目】"),
        )
        for name, args, title in checks:
            try:
                raw = c.call(name, args)
                data = json.loads(raw) if raw else {}
                items = data.get("items") or []
                if not items:
                    continue
                lines = []
                for it in items[:30]:
                    t = str(it.get("title") or "").strip()
                    snip = str(it.get("snippet") or "").strip()
                    seg = "- " + t
                    if snip:
                        seg += f"｜{snip}"
                    lines.append(seg)
                parts.append(title + "\n" + "\n".join(lines))
            except Exception:
                continue                            # 单段失败不影响其余
        return {"text": "\n\n".join(parts), "source": "kb",
                "chars": sum(len(p) for p in parts),
                "instructions": c.instructions}

    def list_tools(self, identity: str = "") -> list[dict]:
        """OpenAI function 定义；按 identity 缓存，只留查询类工具。"""
        key = (identity or "").strip() or MCP_TOKEN or "default"
        with self._lock:
            hit = self._tools_cache.get(key)
        if hit is not None:
            return hit
        raw = self.client(key).list_tools()
        out = []
        for t in raw:
            if t.get("name") not in self._KEEP_TOOLS:
                continue
            out.append({
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": str(t.get("description") or "")[:200],
                    "parameters": {"type": "object", "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer"},
                        "id": {"type": "integer"},
                    }, "required": []},
                },
            })
        with self._lock:
            self._tools_cache[key] = out
        return out

    def call_tool(self, name: str, args: dict, identity: str = "") -> str:
        return self.client(identity).call(name, args)

    # ---- LLM ---------------------------------------------------------------
    def teach(self, messages: list, tools: list | None = None, identity: str = "") -> dict:
        """调 LLM 返回 assistant message；无 key / 失败时降级为提示。

        模型按 LLM_PROFILE 动态选取（每次调用都读，改环境变量即热切换）。
        thinking 参数是方舟（豆包）专属，其他厂商（如 DeepSeek）不认识，按 base 判断。
        identity 只用于 token 用量记账，不进模型请求。
        """
        base, key, model = _llm_config()
        if not key:
            return {"role": "assistant", "content": "（演示模式：未配置模型 API_KEY，能力层已降级）"}
        body = {
            "model": model,
            "messages": messages,
            "temperature": 0.6,
            "max_tokens": 300,
        }
        if "volces.com" in base:                       # 方舟专属参数，别家不收
            body["thinking"] = {"type": "disabled"}
        if tools:
            body["tools"], body["tool_choice"] = tools, "auto"
        url = base + "/chat/completions"
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json",
                   "Authorization": "Bearer " + key}
        try:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with _OPENER.open(req, timeout=TIMEOUT) as resp:
                obj = json.loads(resp.read().decode("utf-8", "replace"))
            _log_usage(obj.get("usage") or {}, model, identity)   # token 消耗落调试日志（方案A）
            choices = obj.get("choices") or []
            return (choices[0].get("message") or {}) if choices else {
                "role": "assistant", "content": "（模型返回为空）"}
        except Exception as e:
            return {"role": "assistant",
                    "content": f"（模型暂不可用：{type(e).__name__}，请稍后再试）"}

    def ready(self) -> dict:
        """健康检查给装配层用，不参与对话。"""
        _, key, model = _llm_config()
        return {
            "mcp_url": MCP_URL,
            "ark_model": model,                        # 字段名沿用，前端无需改动
            "profile": _env("LLM_PROFILE").strip(),
            "profiles": _llm_profiles(),
            "llm_configured": bool(key),
            "mcp_token": bool(MCP_TOKEN),
        }


__all__ = ["Capabilities", "MCPClient"]
