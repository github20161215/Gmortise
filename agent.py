#!/usr/bin/env python
# agent.py —— 单文件 FastAPI Agent 入口（最小可用版：LLM + MCP 工具循环）
# 作为 Agent 的 HTTP 入口；内部以 stdio 方式拉起 mcp_server.py，复用其 tools / prompts 能力。
# /agent/chat：把消息交给豆包（火山方舟，OpenAI 兼容协议），模型要调工具就经 MCP 执行后回填，最多 5 轮。
# 启动：python agent.py  （默认 http://127.0.0.1:8000，可用环境变量 PORT 改端口）
import os
import re
import sys
import json
import subprocess
import urllib.request
import urllib.error
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
import uvicorn

MCP_SERVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_server.py")

# ----------------------------------------------------------------------------
# LLM 配置（火山方舟 Ark，OpenAI 兼容 /chat/completions）
# API key 不写进代码：优先环境变量 ARK_API_KEY，否则从同目录 。env 提取（该文件已 gitignore）。
# ----------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _ark_key():
    k = os.environ.get("ARK_API_KEY", "").strip()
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

SYSTEM_PROMPT = (
    "你是一个简洁的中文助手，可以调用工具完成任务。"
    "需要外部数据时先调用工具拿到结果再回答，不要编造；不需要工具就直接简短回答。"
)


# ----------------------------------------------------------------------------
# 内嵌 MCP 客户端（stdio + JSON-RPC），单文件内复用，无需第三方 MCP 库
# ----------------------------------------------------------------------------
class MCPClient:
    def __init__(self, server_path):
        self.proc = subprocess.Popen(
            [sys.executable, server_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.rid = 0
        self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "fastapi-agent", "version": "1.0.0"},
        })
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
        res = self._request("prompts/get", {"name": name, "arguments": arguments or {}})
        return res.get("messages", [])

    def close(self):
        try:
            self.proc.terminate()
        except Exception:
            pass


mcp = None


@asynccontextmanager
async def lifespan(app):
    global mcp
    mcp = MCPClient(MCP_SERVER)
    try:
        yield
    finally:
        mcp.close()


app = FastAPI(title="Simple Agent", version="1.0.0", lifespan=lifespan)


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
    return {"service": "simple-agent", "mcp": "connected" if mcp else "no"}


@app.get("/tools")
def get_tools():
    return {"tools": mcp.list_tools()}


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
    body = json.dumps({"model": ARK_MODEL, "messages": messages, "tools": tools_spec}).encode()
    req = urllib.request.Request(
        ARK_BASE_URL.rstrip("/") + "/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + ARK_API_KEY},
        method="POST")
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]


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
        {"role": "system", "content": SYSTEM_PROMPT},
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
