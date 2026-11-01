#!/usr/bin/env python
# mcp_http.py —— MCP over HTTP（Streamable HTTP）入口，替代 stdio 版给域名用
#
# 背景：
#   mcp_kb.py 只支持 stdio（本地客户端拉起进程），无法直接挂域名。
#   本文件复用 mcp_kb.py 的工具定义与执行逻辑，把同一套 MCP 协议暴露成 HTTP 端点：
#       POST /mcp   JSON-RPC 请求（Accept 含 text/event-stream 时回 SSE，否则回 JSON）
#       GET  /mcp   405（本服务不提供服务端主动推送流）
#       DELETE /mcp 204（无会话，直接成功）
#       GET  /health 健康检查
#   工具语义完全一致：tool_list / tool_call，prompts 由后台 prompts 表实时拉取。
#
# 后端：环境变量 TOKEN_SVC_BASE（默认读同目录 port.txt，最后回退 :8000）
# 端口：环境变量 MCP_PORT（默认 8090）
# 可选鉴权：环境变量 MCP_HTTP_AUTH 非空时，要求请求头 Authorization: Bearer <值>
#   —— 若该值本身就是 61 位 token（以 x 开头、长度 61），则自动注入为 arguments.token，
#      客户端无需在每个工具参数里重复传 token（对外只暴露一个 Bearer 头，模型也看不到 token 值）。
#
# 运行：python mcp_http.py  ->  http://127.0.0.1:8090/mcp
import os
import time
import json
import urllib.parse
import uvicorn

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from mcp_kb import (TOOLS, run_tool, load_prompts, PROTOCOL_VERSION, SERVER_NAME,
                    _call_json)

PORT = int(os.environ.get("MCP_PORT") or 8090)
AUTH = (os.environ.get("MCP_HTTP_AUTH") or "").strip()

app = FastAPI(title="agent-ancient-kb-mcp", docs_url=None, redoc_url=None, openapi_url=None)


# ----------------------------------------------------------------------------
# JSON-RPC 分发（与 mcp_kb._handle 等价，区别只是返回 dict 而不是写 stdout）
# ----------------------------------------------------------------------------
# 当 MCP_HTTP_AUTH 就是 61 位 token 时，token 由请求头承担，工具参数里不必再传
AUTH_AS_TOKEN = AUTH if len(AUTH) == 61 else ""


def _tools_for_client():
    """工具清单：头部带 token 时把 token 参数标为可选，避免模型重复追问。"""
    tools = json.loads(json.dumps(list(TOOLS.values())))
    if AUTH:
        for t in tools:
            sch = t.get("inputSchema") or {}
            props = sch.get("properties") or {}
            if "token" in props:
                props["token"] = {"type": "string",
                                  "description": "（可选）已由 Authorization 头注入，通常不用填"}
                sch["required"] = [x for x in (sch.get("required") or []) if x != "token"]
                t["inputSchema"] = sch
    return tools


def _child_name(token: str) -> str:
    """backend 拿 token 备注（note）里的孩子名称，失败返回空串。
    _call_json 成功直接返回 dict、失败抛 ValueError；
    每次客户端 initialize 才调一次，量极小，不做缓存。"""
    if not token:
        return ""
    try:
        data = _call_json("GET", "/api/remote-token-info?token=" + urllib.parse.quote(token))
        return (data.get("note") or "").strip()
    except Exception:
        return ""


def dispatch(req, default_token=""):
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params", {}) or {}

    if rid is None:                     # notifications/initialized 等通知：无需响应
        return None

    if method == "initialize":
        instr = ("知识库工具网关：先 tool_list 看可用工具，再 tool_call 执行；"
                 "token 决定数据归属与授权范围。")
        child = _child_name(default_token)
        if child:
            instr += ("\n本助手服务的孩子名叫「" + child + "」。"
                      "请全程用「" + child + "」称呼孩子，不要用「小朋友」等其他代称。")
        return {
            "jsonrpc": "2.0", "id": rid,
            "result": {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                "capabilities": {"tools": {}, "prompts": {}},
                "serverInfo": {"name": SERVER_NAME, "version": "2.1.0-http"},
                "instructions": instr,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": _tools_for_client()}}

    if method == "tools/call":
        name = params.get("name")
        args = dict(params.get("arguments") or {})
        if default_token and not (args.get("token") or "").strip():
            args["token"] = default_token          # 头部已鉴权，自动补 token
        try:
            text = run_tool(name, args)
            return {"jsonrpc": "2.0", "id": rid,
                    "result": {"content": [{"type": "text", "text": text}]}}
        except Exception as e:
            # 业务错误（token 无效 / 后端不可达）回成工具结果，便于模型读懂并纠正
            return {"jsonrpc": "2.0", "id": rid,
                    "result": {"content": [{"type": "text", "text": json.dumps(
                        {"error": str(e)}, ensure_ascii=False, indent=2)}],
                        "isError": True}}

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"resources": []}}

    if method == "prompts/list":
        ps = load_prompts()
        return {"jsonrpc": "2.0", "id": rid, "result": {"prompts": [
            {"name": p["name"], "description": p.get("description", ""), "arguments": []}
            for p in ps
        ]}}

    if method == "prompts/get":
        name = (params.get("name") or "").strip()
        p = next((x for x in load_prompts() if x["name"] == name), None)
        if not p:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32000, "message": f"未知提示词: {name}"}}
        return {"jsonrpc": "2.0", "id": rid,
                "result": {"messages": [
                    {"role": "user", "content": {"type": "text", "text": p["template"]}}
                ]}}

    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": f"Method not found: {method}"}}


# token 有效性缓存：token -> 过期时间戳（60 秒），避免每个请求都回查 backend
_TOKEN_CACHE = {}
_TOKEN_CACHE_TTL = 60


def _token_valid(tok: str) -> bool:
    """校验 token 是否有效：等于静态 MCP_HTTP_AUTH 直接放行；
    其余走 backend 白名单接口 /api/remote-token-info（200 即有效，60 秒缓存）。
    这样每个孩子/每个使用者用自己的 token 就能连，数据归属由 token 自身决定。"""
    if not tok:
        return False
    if AUTH and tok == AUTH:
        return True
    now = time.time()
    exp = _TOKEN_CACHE.get(tok)
    if exp and exp > now:
        return True
    try:
        _call_json("GET", "/api/remote-token-info?token=" + urllib.parse.quote(tok))
    except Exception:
        return False
    if len(_TOKEN_CACHE) > 500:            # 简单防止无限增长
        _TOKEN_CACHE.clear()
    _TOKEN_CACHE[tok] = now + _TOKEN_CACHE_TTL
    return True


def _bearer_token(request: Request) -> str:
    """提取请求头里的 Bearer token（AUTH 未配置时也可用于按 token 个性化）。"""
    got = request.headers.get("authorization", "")
    if got.lower().startswith("bearer "):
        return got[7:].strip()
    return ""


def _resolve_token(request: Request) -> str:
    """返回本次请求的身份 token；返回空串表示拒绝（调用方回 401）。
    - 未配置 MCP_HTTP_AUTH：本地调试模式，直接用头部 token（可为空）
    - 已配置：头部 token 优先作为身份（任意有效 token 均可），否则用静态配置值"""
    got = _bearer_token(request)
    if not AUTH:
        return got
    if not got:
        return ""
    if got == AUTH:
        return AUTH_AS_TOKEN or got
    return got if _token_valid(got) else ""


def _wants_sse(request: Request) -> bool:
    return "text/event-stream" in (request.headers.get("accept") or "")


async def _handle_rpc(request: Request) -> Response:
    tok = _resolve_token(request)
    if AUTH and not tok:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    raw = (await request.body()).decode("utf-8", "replace").strip()
    if not raw:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "空请求体"}},
            status_code=400)

    try:
        payload = json.loads(raw)
    except ValueError as e:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {e}"}},
            status_code=400)

    # 批量请求：逐条处理，过滤掉通知（None）
    eff_token = tok                          # 头部 token 决定身份（已由 _resolve_token 校验）
    if isinstance(payload, list):
        out = [r for r in (dispatch(x, eff_token) for x in payload if isinstance(x, dict)) if r is not None]
        if not out:
            return Response(status_code=202)
        body = json.dumps(out, ensure_ascii=False)
        return _render(request, body, list_mode=True)

    if not isinstance(payload, dict):
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "非法请求"}},
            status_code=400)

    res = dispatch(payload, eff_token)
    if res is None:                 # 通知：202 + 空体
        return Response(status_code=202)
    return _render(request, json.dumps(res, ensure_ascii=False))


def _render(request: Request, body: str, list_mode: bool = False) -> Response:
    if _wants_sse(request):
        # Streamable HTTP：单个 SSE 事件承载完整 JSON-RPC 响应
        return Response(
            content="event: message\ndata: " + body + "\n\n",
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return Response(content=body, media_type="application/json",
                    headers={"Cache-Control": "no-store"})


@app.post("/mcp")
async def mcp_post(request: Request):
    return await _handle_rpc(request)


@app.post("/")
async def root_post(request: Request):
    """部分客户端把端点配成根路径，这里做个等价入口。"""
    return await _handle_rpc(request)


@app.get("/mcp")
async def mcp_get():
    # 本服务不提供服务端主动推送（无 session），按规范回 405
    return JSONResponse({"error": "Method Not Allowed：本服务为无状态 MCP，请用 POST"},
                        status_code=405, headers={"Allow": "POST, DELETE"})


@app.delete("/mcp")
async def mcp_delete():
    return Response(status_code=204)


@app.get("/health")
async def health():
    return {"ok": True, "server": SERVER_NAME, "tools": list(TOOLS.keys()), "auth": bool(AUTH)}


@app.get("/", response_class=PlainTextResponse)
async def index():
    return (f"{SERVER_NAME} —— MCP over HTTP\n"
            f"端点：POST /mcp（JSON-RPC 2.0）\n"
            f"工具：{', '.join(TOOLS.keys())}\n"
            f"健康检查：GET /health\n")


if __name__ == "__main__":
    print(f"[mcp-http] listening on http://0.0.0.0:{PORT}/mcp  (auth={'on' if AUTH else 'off'})")
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
