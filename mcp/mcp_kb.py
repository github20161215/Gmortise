#!/usr/bin/env python
# mcp_kb.py —— 学习知识库 MCP Server（薄网关：MCP -> FastAPI 转发）
#
# 设计（按要求：MCP 只留 tool_list / tool_call）：
#   tool_list(token)                   列出可用工具（内置 kb_* 数据操作 + 已授权远程 HTTP 工具）
#   tool_call(token, name, arguments)  执行任意工具
#
# 所有「数据操作」(kb_add/kb_search/kb_list/kb_get/kb_update/kb_delete/kb_stats/kb_classify)
# 与「URL 操作」(远程 HTTP 工具) 全部由后台服务实现：
#   backendToolLists.py（:8000）后台管理 + tools_list + tool_call 分发
#   interface.py       （:8001）用户信息业务接口（/api/kb/*）
# 本进程只做 MCP over stdio <-> HTTP 的协议转发，不再直连数据库。
#
# 协议：MCP over stdio（JSON-RPC 2.0）
# 后端：读同目录 port.txt（backendToolLists.py 启动时写入）或环境变量 TOKEN_SVC_BASE
import os
import sys
import json
import urllib.parse
import urllib.request
import urllib.error

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "agent-ancient-kb"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 本机调用后端：强制直连，绕过可能存在的 HTTP_PROXY（否则 127.0.0.1 会被代理劫持）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api_base():
    """后端地址：环境变量优先，其次读 port.txt，最后默认 8000。"""
    base = (os.environ.get("TOKEN_SVC_BASE") or "").strip()
    if base:
        return base.rstrip("/")
    port = "8000"
    # 代码按业务分目录后，本机同跑时端口文件落在 ../backend/ 下
    for _cand in (os.path.join(BASE_DIR, "port.txt"),
                  os.path.join(BASE_DIR, os.pardir, "backend", "port.txt")):
        try:
            with open(_cand, "r", encoding="utf-8") as f:
                p = f.read().strip()
            if p.isdigit():
                port = p
                break
        except OSError:
            continue
    return "http://127.0.0.1:" + port


def _request(method, path, body=None, timeout=30):
    url = api_base() + path
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"detail": raw}
    except Exception as e:
        raise ValueError(f"无法连接后端 {url}：{e}。请确认 backendToolLists.py 已启动。")


def _call_json(method, path, body=None):
    status, data = _request(method, path, body)
    if status >= 400:
        detail = data.get("detail") if isinstance(data, dict) else data
        raise ValueError(detail or f"HTTP {status}")
    return data


# ----------------------------------------------------------------------------
# 两个通用工具：tool_list / tool_call
# ----------------------------------------------------------------------------
def tool_list(a):
    """列出该 token 可用的全部工具（内置数据操作 + 已授权远程工具）。"""
    token = (a.get("token") or "").strip()
    if not token:
        raise ValueError("缺少 token")
    return _call_json("GET", "/api/remote-tools/catalog?token=" + urllib.parse.quote(token))


def tool_call(a):
    """执行任意工具：全部交给后台 /api/remote-tools/call 分发
    （内置业务接口转发给 interface.py，远程 HTTP 工具直连）。"""
    token = (a.get("token") or "").strip()
    name = (a.get("name") or "").strip()
    if not token:
        raise ValueError("缺少 token")
    if not name:
        raise ValueError("name 不能为空")
    args = a.get("arguments") or {}
    if not isinstance(args, dict):
        raise ValueError("arguments 必须是 JSON 对象（如 {\"title\":\"...\"}）")

    body = {"token": token, "name": name, "arguments": args}
    if a.get("url"):
        body["url"] = a["url"]
    if a.get("body") is not None:
        body["body"] = a["body"]
    elif args.get("body") is not None:
        body["body"] = args["body"]
    return _call_json("POST", "/api/remote-tools/call", body)


# ----------------------------------------------------------------------------
# MCP 工具定义
# ----------------------------------------------------------------------------
TOKEN_SCHEMA = {"type": "string", "description": "61 位 token（决定数据归属与授权范围）"}

TOOLS = {
    "tool_list": {
        "name": "tool_list",
        "description": "列出当前 token 可用的全部工具：8 个内置知识库数据操作"
                       "（kb_add/kb_search/kb_list/kb_get/kb_update/kb_delete/kb_stats/kb_classify）"
                       "以及管理员已授权的外部 HTTP 工具。返回每个工具的用途与参数说明。",
        "inputSchema": {
            "type": "object",
            "properties": {"token": TOKEN_SCHEMA},
            "required": ["token"],
        },
    },
    "tool_call": {
        "name": "tool_call",
        "description": "执行任意工具。name 为 kb_* 时执行知识库数据操作（arguments 传对应参数）；"
                       "name 为外部工具名时执行该 HTTP 工具。建议先用 tool_list 查看可用工具与参数。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": TOKEN_SCHEMA,
                "name": {"type": "string", "description": "工具名，如 kb_add / kb_search / daily_sentence"},
                "arguments": {"type": "object", "description": "该工具的参数对象（token 由网关自动注入，无需重复传）"},
                "url": {"type": "string", "description": "（可选）外部 HTTP 工具临时覆盖 URL"},
                "body": {"type": "string", "description": "（可选）外部 HTTP 工具临时覆盖请求体"},
            },
            "required": ["token", "name"],
        },
    },
}

HANDLERS = {
    "tool_list": tool_list,
    "tool_call": tool_call,
}


# ----------------------------------------------------------------------------
# 提示词：从后台「Prompts 管理」实时拉取（唯一真源是 backendToolLists.py 的 prompts 表，改完即生效）
# 后端不可达时使用兜底文案，保证 MCP 进程不崩溃。
# ----------------------------------------------------------------------------
_FALLBACK_PROMPTS = [{
    "name": "study_kb_assistant",
    "description": "（后端未连接，使用兜底提示词；启动 backendToolLists.py 后自动改为后台维护的版本）",
    "template": (
        "你是孩子的学习记录助手。后端服务暂未连接，无法加载完整提示词。\n"
        "请先启动 token-svc 的 backendToolLists.py；服务恢复后，本提示词由后台 Prompts 管理统一维护。"
    ),
}]


def load_prompts():
    """内置提示词清单（含模板文本），每次实时拉取，保证后台编辑即时生效。"""
    try:
        ps = _call_json("GET", "/api/mcp-prompts").get("prompts") or []
        if ps:
            return ps
    except Exception:
        pass
    return _FALLBACK_PROMPTS


# ----------------------------------------------------------------------------
# 工具执行
# ----------------------------------------------------------------------------
def run_tool(name, arguments):
    fn = HANDLERS.get(name)
    if not fn:
        raise ValueError(f"未知工具: {name}")
    return json.dumps(fn(arguments or {}), ensure_ascii=False, indent=2)


# ----------------------------------------------------------------------------
# JSON-RPC / MCP 协议处理（stdio）
# ----------------------------------------------------------------------------
def _send(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _handle(request):
    method = request.get("method")
    rid = request.get("id")
    params = request.get("params", {}) or {}

    if rid is None:            # notifications/initialized 等通知，无需响应
        return

    if method == "initialize":
        _send({
            "jsonrpc": "2.0", "id": rid,
            "result": {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                "capabilities": {"tools": {}, "prompts": {}},
                "serverInfo": {"name": SERVER_NAME, "version": "2.0.0"},
            },
        })
        return

    if method == "ping":
        _send({"jsonrpc": "2.0", "id": rid, "result": {}})
        return

    if method == "tools/list":
        _send({"jsonrpc": "2.0", "id": rid, "result": {"tools": list(TOOLS.values())}})
        return

    if method == "tools/call":
        name = params.get("name")
        try:
            text = run_tool(name, params.get("arguments", {}))
            _send({"jsonrpc": "2.0", "id": rid,
                   "result": {"content": [{"type": "text", "text": text}]}})
        except Exception as e:
            # 业务错误（token 无效 / 后端未启动等）回成工具结果，便于模型读懂并纠正
            _send({"jsonrpc": "2.0", "id": rid,
                   "result": {"content": [{"type": "text", "text": json.dumps(
                       {"error": str(e)}, ensure_ascii=False, indent=2)}],
                       "isError": True}})
        return

    if method == "prompts/list":
        ps = load_prompts()
        _send({"jsonrpc": "2.0", "id": rid, "result": {"prompts": [
            {"name": p["name"], "description": p.get("description", ""), "arguments": []}
            for p in ps
        ]}})
        return

    if method == "prompts/get":
        name = (params.get("name") or "").strip()
        p = next((x for x in load_prompts() if x["name"] == name), None)
        if not p:
            _send({"jsonrpc": "2.0", "id": rid,
                   "error": {"code": -32000, "message": f"未知提示词: {name}"}})
            return
        _send({"jsonrpc": "2.0", "id": rid,
               "result": {"messages": [
                   {"role": "user", "content": {"type": "text", "text": p["template"]}}
               ]}})
        return

    _send({"jsonrpc": "2.0", "id": rid,
           "error": {"code": -32601, "message": f"Method not found: {method}"}})


def main():
    # Windows 下 stdio 默认可能是 GBK，中文会写坏；强制 UTF-8
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            _handle(json.loads(line))
        except Exception as e:
            _send({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": f"Parse error: {e}"}})


if __name__ == "__main__":
    main()
