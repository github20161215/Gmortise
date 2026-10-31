#!/usr/bin/env python
# agent.py —— 单文件 FastAPI Agent（LLM + MCP 工具循环）
#
# MCP 传输两种模式（环境变量 MCP_MODE 切换）：
#   http （默认）── POST JSON-RPC 到 MCP_HTTP_URL，即 token-svc 的 mcp_http.py
#                   线上 https://mcp.zs-sy.com/mcp（默认）；本地 http://127.0.0.1:8090/mcp
#   stdio        ── 子进程拉起同目录 mcp_server.py（旧的通用远程 HTTP 工具集）
#
# 身份：MCP_TOKEN（61 位 token），决定数据归属与授权范围。不写死在代码里：
#   优先环境变量 MCP_TOKEN，其次同目录 。env 里的 MCP_TOKEN=...（该文件已 gitignore）
#
# 启动：python agent.py   （默认 http://127.0.0.1:8000，环境变量 PORT 可改）
import os
import re
import sys
import json
import time
import subprocess
import urllib.request
import urllib.error
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
import uvicorn

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MCP_SERVER = os.path.join(BASE_DIR, "mcp_server.py")


# ----------------------------------------------------------------------------
# 配置读取（环境变量 > 同目录 。env 文件 > 默认值）
# ----------------------------------------------------------------------------
def _env_value(key):
    """从同目录 。env 读取 KEY=VALUE（该文件不入库）。"""
    try:
        with open(os.path.join(BASE_DIR, "。env"), "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == key:
                    return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _ark_key():
    k = os.environ.get("ARK_API_KEY", "").strip() or _env_value("ARK_API_KEY")
    if k:
        return k
    try:
        with open(os.path.join(BASE_DIR, "。env"), "r", encoding="utf-8") as f:
            m = re.search(r"ark-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-[0-9a-f]+",
                          f.read())
        return m.group(0) if m else ""
    except OSError:
        return ""


ARK_BASE_URL = os.environ.get("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")
ARK_API_KEY = _ark_key()
ARK_MODEL = os.environ.get("ARK_MODEL", "doubao-seed-2-0-mini-260428")
MAX_TOOL_ROUNDS = 5

MCP_MODE = (os.environ.get("MCP_MODE") or "http").strip().lower()
MCP_HTTP_URL = (os.environ.get("MCP_HTTP_URL")
                or "https://mcp.zs-sy.com/mcp").strip()
MCP_TOKEN = (os.environ.get("MCP_TOKEN") or "").strip() or _env_value("MCP_TOKEN")

SYSTEM_PROMPT = (
    "你是一个简洁的中文助手，可以调用工具完成任务。"
    "需要外部数据时先调用工具拿到结果再回答，不要编造；不需要工具就直接简短回答。"
)

# 强制直连，避免系统 HTTP_PROXY 劫持（本地 127.0.0.1 尤其明显）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ----------------------------------------------------------------------------
# MCP 客户端 A：HTTP 传输（token-svc 的 mcp_http.py）
# ----------------------------------------------------------------------------
class HTTPMCPClient:
    """无状态 MCP over HTTP：一次 POST 一个 JSON-RPC 请求。

    若服务端只暴露 tool_list / tool_call 两个元工具（工具由后台数据库动态注册），
    则自动调 tool_list 展开成真实业务工具给模型看，调用时再经 tool_call 转发，
    让模型一步到位，不必先「查清单」再「执行」。"""

    META = {"tool_list", "tool_call"}

    def __init__(self, url, token="", timeout=60):
        self.url = url
        self.token = token
        self.timeout = timeout
        self.rid = 0
        self.meta = False
        self.instructions = ""
        self._tools_cache = None
        self._tools_ts = 0.0
        self._tools_ttl = 60                    # 工具清单缓存秒数（每轮对话少两次往返）
        r = self._rpc("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "fastapi-agent", "version": "2.0.0"},
        })
        self.instructions = (r.get("instructions") or "").strip()
        self._notify("notifications/initialized", {})

    # -- 协议层 ---------------------------------------------------------------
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
        if "text/event-stream" in ctype:            # 服务端回了 SSE：取 data 行
            parts = [ln[5:].strip() for ln in body.splitlines() if ln.startswith("data:")]
            body = "\n".join(p for p in parts if p).strip()
            if not body:
                return None
        return json.loads(body)

    def _rpc(self, method, params=None):
        self.rid += 1
        resp = self._post({"jsonrpc": "2.0", "id": self.rid,
                           "method": method, "params": params or {}})
        if resp is None:
            raise RuntimeError("MCP 服务返回空响应")
        if "error" in resp:
            err = resp["error"] or {}
            raise RuntimeError(err.get("message") or str(err))
        return resp.get("result") or {}

    def _notify(self, method, params):
        try:
            self._post({"jsonrpc": "2.0", "method": method, "params": params or {}})
        except Exception:
            pass

    # -- 能力 ---------------------------------------------------------------
    def list_tools(self, force=False):
        now = time.time()
        if (not force) and self._tools_cache and (now - self._tools_ts) < self._tools_ttl:
            return self._tools_cache
        tools = self._rpc("tools/list").get("tools") or []
        names = {t.get("name") for t in tools}
        if self.META <= names:
            self.meta = True
            result = self._expand_tools()
        else:
            self.meta = False
            result = tools
        self._tools_cache, self._tools_ts = result, now
        return result

    def _expand_tools(self):
        """把后台注册的真实业务工具展开成 MCP 工具格式。"""
        try:
            cat = json.loads(self.call_tool("tool_list", {}))
        except Exception:
            return [t for t in (self._rpc("tools/list").get("tools") or [])]
        out = []
        for kind in ("builtin", "remote"):
            for it in (cat.get(kind) or []):
                name = (it.get("name") or "").strip()
                if not name:
                    continue
                desc = it.get("description") or ""
                hint = (it.get("arguments") or "").strip()
                if hint and hint not in ("无", "-"):
                    desc += "（参数：" + hint + "；按名称放进 arguments 传）"
                out.append({
                    "name": name,
                    "description": desc,
                    "inputSchema": {"type": "object", "properties": {},
                                    "additionalProperties": True},
                })
        return out or [t for t in (self._rpc("tools/list").get("tools") or [])]

    def call_tool(self, name, arguments):
        args = arguments or {}
        if self.meta and name not in self.META:
            res = self._rpc("tools/call", {"name": "tool_call",
                                           "arguments": {"name": name, "arguments": args}})
        else:
            res = self._rpc("tools/call", {"name": name, "arguments": args})
        return "\n".join(c.get("text", "") for c in res.get("content") or []
                         if c.get("type") == "text")

    def list_prompts(self):
        return self._rpc("prompts/list").get("prompts") or []

    def get_prompt(self, name, arguments=None):
        return self._rpc("prompts/get", {"name": name,
                                         "arguments": arguments or {}}).get("messages") or []

    def close(self):
        pass


# ----------------------------------------------------------------------------
# MCP 客户端 B：stdio 传输（本地 mcp_server.py 子进程）
# ----------------------------------------------------------------------------
class StdioMCPClient:
    def __init__(self, server_path):
        self.proc = subprocess.Popen(
            [sys.executable, server_path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
        self.rid = 0
        self.meta = False
        self.instructions = ""
        r = self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "fastapi-agent", "version": "1.0.0"},
        })
        self.instructions = (r.get("instructions") or "").strip()
        self._notify("notifications/initialized", {})

    def _send(self, obj):
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method, params=None):
        self.rid += 1
        rid = self.rid
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("MCP server 已退出")
            line = line.strip()
            if not line:
                continue
            resp = json.loads(line)
            if "id" not in resp:          # 通知，跳过
                continue
            if resp["id"] == rid:
                if "error" in resp:
                    raise RuntimeError(resp["error"]["message"])
                return resp["result"]

    def list_tools(self):
        return self._request("tools/list")["tools"]

    def call_tool(self, name, arguments):
        res = self._request("tools/call", {"name": name, "arguments": arguments})
        return "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")

    def list_prompts(self):
        return self._request("prompts/list")["prompts"]

    def get_prompt(self, name, arguments=None):
        return self._request("prompts/get", {"name": name, "arguments": arguments or {}}).get("messages", [])

    def close(self):
        try:
            self.proc.terminate()
        except Exception:
            pass


def make_client():
    if MCP_MODE == "stdio":
        if not os.path.exists(MCP_SERVER):
            raise RuntimeError(
                "MCP_MODE=stdio 需要同目录 mcp_server.py，但文件不存在。"
                "请改用 MCP_MODE=http（默认，连 token-svc 的 mcp_http.py），或先恢复该文件。")
        return StdioMCPClient(MCP_SERVER)
    return HTTPMCPClient(MCP_HTTP_URL, MCP_TOKEN)


mcp = None


@asynccontextmanager
async def lifespan(app):
    global mcp
    mcp = make_client()
    try:
        mcp.list_tools()          # 预热：启动即拉一次工具清单，顺带确认 MCP 与授权可达
    except Exception as e:
        print("[agent] 工具清单预热失败:", e)
    try:
        yield
    finally:
        mcp.close()


app = FastAPI(title="Simple Agent", version="2.0.0", lifespan=lifespan)


# ----------------------------------------------------------------------------
# 请求模型
# ----------------------------------------------------------------------------
class ChatReq(BaseModel):
    message: str


class ToolReq(BaseModel):
    name: str
    arguments: dict = {}


class PromptReq(BaseModel):
    name: str
    arguments: dict = {}


# ----------------------------------------------------------------------------
# 端点
# ----------------------------------------------------------------------------
@app.get("/")
def root():
    return {
        "service": "simple-agent",
        "mcp": "connected" if mcp else "no",
        "mode": MCP_MODE,
        "endpoint": MCP_HTTP_URL if MCP_MODE != "stdio" else MCP_SERVER,
        "token": "set" if MCP_TOKEN else "missing",
        "meta_tools": bool(getattr(mcp, "meta", False)),
        "instructions": getattr(mcp, "instructions", ""),
    }


@app.get("/tools")
def get_tools():
    return {"tools": mcp.list_tools(), "mode": MCP_MODE,
            "expanded": bool(getattr(mcp, "meta", False))}


@app.get("/prompts")
def get_prompts():
    return {"prompts": mcp.list_prompts()}


@app.post("/agent/call_tool")
def call_tool(req: ToolReq):
    try:
        return {"result": mcp.call_tool(req.name, req.arguments)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/agent/get_prompt")
def get_prompt(req: PromptReq):
    try:
        return {"messages": mcp.get_prompt(req.name, req.arguments)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def ark_chat(messages, tools_spec):
    """调用火山方舟（OpenAI 兼容协议），返回 choices[0].message 字典。"""
    payload = {"model": ARK_MODEL, "messages": messages}
    if tools_spec:
        payload["tools"] = tools_spec
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        ARK_BASE_URL.rstrip("/") + "/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + ARK_API_KEY},
        method="POST")
    with _OPENER.open(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]


def build_system_prompt():
    """基础提示 + MCP 服务端 instructions（含孩子称呼等个性化信息）。"""
    sp = SYSTEM_PROMPT
    instr = (getattr(mcp, "instructions", "") or "").strip()
    if instr:
        sp += "\n\n【本服务端说明】\n" + instr
    if getattr(mcp, "meta", False):
        sp += ("\n\n【工具使用】工具即知识库的真实能力（kb_add 记录、kb_search 搜索、"
               "kb_stats 统计等）。需要数据时直接调用，不要凭空编造。")
    return sp


@app.post("/agent/chat")
def chat(req: ChatReq):
    """最小可用 Agent：LLM 决策 -> MCP 执行工具 -> 结果回填 -> 循环，直到给出最终回答。
    最多 MAX_TOOL_ROUNDS 轮工具调用，防止死循环。"""
    if not (req.message or "").strip():
        raise HTTPException(status_code=400, detail="message 不能为空")

    # MCP 工具清单转 OpenAI function 格式（inputSchema 与 parameters 同构）
    tools_spec = [
        {"type": "function", "function": {
            "name": t["name"],
            "description": t.get("description", ""),
            "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
        }}
        for t in mcp.list_tools()
    ]
    messages = [
        {"role": "system", "content": build_system_prompt()},
        {"role": "user", "content": req.message},
    ]
    used = []
    try:
        for _ in range(MAX_TOOL_ROUNDS + 1):
            msg = ark_chat(messages, tools_spec)
            calls = msg.get("tool_calls") or []
            if not calls:
                return {"reply": msg.get("content") or "", "used_tools": used}
            messages.append(msg)                      # 原样回填 assistant(tool_calls)
            for c in calls:
                fn = c.get("function", {})
                name = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                    result = mcp.call_tool(name, args)
                except Exception as e:
                    result = "工具执行失败: " + str(e)
                used.append(name)
                messages.append({"role": "tool", "tool_call_id": c.get("id", ""),
                                 "content": (result or "")[:4000]})
        return {"reply": "（已达工具调用轮次上限，停止执行）", "used_tools": used}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise HTTPException(status_code=502, detail=f"LLM 调用失败 {e.code}: {detail}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
