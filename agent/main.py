#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""唯一入口与装配点：归一化 → 造能力 → 造图 → HTTP / CLI 服务。

职责边界（务必遵守）：
  1. 本文件是唯一 import capabilities / graph_core / envelope 的地方（装配点）；
  2. 一条数据流：payload → normalize → graph.invoke/stream → reply，无注册表；
  3. 网关只收协议转换后的 payload，所有决策都在图和能力层；
  4. 零配置可起：没 key / 没网时能力层自动降级，服务照常返回。

启动：python agent/main.py [--port 8300] [--q "一次性提问"]

    python agent/main.py  --port 8300   --q "一次性提问"
"""
from __future__ import annotations

import argparse
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict
import uvicorn

from envelope import normalize, thread_id
from capabilities import Capabilities
from graph_core import build_graph


CAPS = Capabilities()
GRAPH = build_graph(CAPS)


class ChatReq(BaseModel):
    model_config = ConfigDict(extra="allow")
    message: str = ""
    identity: str = ""
    session: str = ""


_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def handle(payload, *, stream: bool = False, source: str = "api"):
    """统一收口：归一化 → 执行图 → 返回。

    payload : str 或 dict（入口差异全在这里，归一到 request 一个字段）
    返回    : dict（同步）或事件生成器（stream=True）
    """
    try:
        req = normalize(payload, source=source)
    except ValueError as e:
        err = {"ok": False, "error": str(e)}
        return err if not stream else iter([{"type": "error", "error": str(e)}])

    if not req["text"]:
        err = {"ok": False, "error": "无有效输入", "trace_id": req["trace_id"]}
        return err if not stream else iter([{"type": "error", "error": "无有效输入"}])

    cfg = {"configurable": {"thread_id": thread_id(req)}}
    state = {"request": req}
    #print( "state: " , state )
    if not stream:
        out = GRAPH.invoke(state, cfg) or {}
        return {"ok": True, "reply": out.get("reply") or "",
                "thread_id": cfg["configurable"]["thread_id"],
                "trace_id": req["trace_id"], "source": req["source"]}

    def gen():
        yield {"type": "meta", "trace_id": req["trace_id"],
               "thread_id": cfg["configurable"]["thread_id"]}
        reply = ""
        try:
            for event in GRAPH.stream(state, cfg, stream_mode="updates"):
                for _node, patch in (event or {}).items():
                    text = str((patch or {}).get("reply") or "")
                    if text and text != reply:
                        reply = text
                        yield {"type": "s", "text": text}
                    yield {"type": "node", "node": _node}
            yield {"type": "done", "reply": reply}
        except Exception as e:
            yield {"type": "error", "error": f"{type(e).__name__}: {e}"[:300]}

    return gen()


def create_app() -> FastAPI:
    app = FastAPI(title="agent")
    # 桌面端 index.html 以 file:// 打开，属跨域；放行本地桌面壳的请求。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
    )

    @app.get("/api/health")
    def health():
        info = CAPS.ready()
        return {"ok": True, "graph": True, **info}

    @app.post("/api/chat")
    def chat(body: ChatReq):
        out = handle(body.model_dump(), source="web")
        if not out.get("ok"):
            return JSONResponse(out, status_code=400)
        return out

    @app.post("/api/chat_stream")
    def chat_stream(body: ChatReq):
        out = handle(body.model_dump(), source="web", stream=True)
        if isinstance(out, dict):
            return JSONResponse(out, status_code=400)
        return StreamingResponse((_sse(ev) for ev in out),
                                 media_type="text/event-stream",
                                 headers=_SSE_HEADERS)

    return app


def main() -> None:
    ap = argparse.ArgumentParser(description="agent entry")
    ap.add_argument("--q", default="", help="CLI 一次性提问")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8300))
    args = ap.parse_args()

    if args.q:
        print(json.dumps(handle(args.q, source="cli"),
                         ensure_ascii=False, indent=2))
        return

    print(f"[agent] ready on http://127.0.0.1:{args.port}/  "
          f"llm={CAPS.ready()['llm_configured']}", flush=True)
    uvicorn.run(create_app(), host="0.0.0.0", port=args.port,
                log_level="warning")                      # 单进程：MemorySaver 不共享


if __name__ == "__main__":
    main()
