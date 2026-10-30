#!/usr/bin/env python
# mcp_server.py —— 单文件 MCP Server
# 能力：调用远程 HTTP 接口（tools）+ 提示词模板（prompts）
# 协议：MCP over stdio（JSON-RPC 2.0），不依赖第三方 MCP 库，仅用标准库 + httpx
import sys
import json
import httpx

PROTOCOL_VERSION = "2024-11-05"


# ----------------------------------------------------------------------------
# 工具定义（tools）
# ----------------------------------------------------------------------------
TOOLS = {
    "call_remote_api": {
        "name": "call_remote_api",
        "description": "调用任意远程 HTTP 接口。支持 GET/POST/PUT/DELETE 等方法，可传 headers、query 参数与 JSON body，"
                       "返回状态码、响应头摘要与响应体（自动截断到 4000 字符）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "description": "HTTP 方法，如 GET/POST/PUT/DELETE，默认 GET"},
                "url": {"type": "string", "description": "完整请求 URL，例如 https://api.github.com/repos/fastapi/fastapi"},
                "headers": {"type": "object", "description": "请求头，如 {'Authorization': 'Bearer xxx'}",
                            "additionalProperties": {"type": "string"}},
                "params": {"type": "object", "description": "URL query 参数"},
                "body": {"description": "请求体，POST/PUT 时作为 JSON 发送"},
                "timeout": {"type": "number", "description": "超时秒数，默认 10"}
            },
            "required": ["url"]
        }
    },
    "get_json": {
        "name": "get_json",
        "description": "便捷工具：以 GET 请求远程接口并直接返回解析后的 JSON 字符串。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "目标 JSON 接口 URL"},
                "headers": {"type": "object", "description": "请求头"},
                "timeout": {"type": "number", "description": "超时秒数，默认 10"}
            },
            "required": ["url"]
        }
    }
}


# ----------------------------------------------------------------------------
# 提示词定义（prompts）
# ----------------------------------------------------------------------------
PROMPTS = {
    "remote_api_assistant": {
        "name": "remote_api_assistant",
        "description": "将对话转为「远程接口调用助手」的系统提示词，指导如何使用 call_remote_api 工具。",
        "arguments": [],
        "template": (
            "你是远程接口调用助手。用户描述需求后，使用 call_remote_api 工具发起 HTTP 请求：\n"
            "1) 先确认方法、URL、headers、body 是否齐全，缺什么先向用户确认；\n"
            "2) 调用工具后，把状态码与响应体要点提炼成中文简报；\n"
            "3) 请求失败时给出可能原因（网络、鉴权、参数）与修正建议。\n"
            "全程使用中文，简洁直接。"
        )
    },
    "summarize_response": {
        "name": "summarize_response",
        "description": "把一段接口返回或长文本总结成要点简报。",
        "arguments": [],
        "template": (
            "请把用户提供的接口返回或长文本总结为要点：\n"
            "- 一句话结论在前；\n"
            "- 3~5 条关键要点（数据、状态、异常）；\n"
            "- 如有错误信息，原样保留关键字段。"
        )
    }
}


# ----------------------------------------------------------------------------
# 工具执行
# ----------------------------------------------------------------------------
def run_tool(name, arguments):
    info = TOOLS.get(name)
    if not info:
        raise ValueError(f"未知工具: {name}")
    a = arguments or {}
    method = (a.get("method") or "GET").upper()
    url = a["url"]
    headers = a.get("headers") or {}
    timeout = float(a.get("timeout") or 10)
    req = httpx.Request(method, url, headers=headers,
                        json=a["body"] if a.get("body") is not None else None,
                        params=a.get("params"))
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.send(req)
        body = resp.text[:4000]
        head = "; ".join(f"{k}: {v}" for k, v in list(resp.headers.items())[:8])
        return f"HTTP {resp.status_code}\n{head}\n\n{body}"
    except httpx.HTTPError as e:
        return f"请求失败: {type(e).__name__}: {e}"


def tool_result_text(text):
    return {"content": [{"type": "text", "text": text}]}


def dispatch(msg):
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}

    # 通知：无 id，不回包
    if rid is None:
        return None

    if method == "initialize":
        result = {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
            "capabilities": {"tools": {}, "prompts": {}},
            "serverInfo": {"name": "ancient-mcp-server", "version": "1.0.0"},
            "instructions": "通用远程接口调用工具集：call_remote_api / get_json。",
        }
    elif method == "tools/list":
        result = {"tools": list(TOOLS.values())}
    elif method == "tools/call":
        try:
            result = tool_result_text(run_tool(params.get("name"), params.get("arguments")))
        except Exception as e:
            result = {"content": [{"type": "text", "text": f"工具执行失败: {e}"}],
                      "isError": True}
    elif method == "prompts/list":
        result = {"prompts": [
            {"name": p["name"], "description": p["description"], "arguments": p["arguments"]}
            for p in PROMPTS.values()
        ]}
    elif method == "prompts/get":
        p = PROMPTS.get(params.get("name") or "")
        if not p:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32602, "message": f"未知 prompt: {params.get('name')}"}}
        result = {"description": p["description"],
                  "messages": [{"role": "user",
                                "content": {"type": "text", "text": p["template"]}}]}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": f"未知方法: {method}"}}

    return {"jsonrpc": "2.0", "id": rid, "result": result}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = dispatch(msg) if isinstance(msg, dict) else None
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
