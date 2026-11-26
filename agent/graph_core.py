#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""图骨架：只做编排（状态 + 节点 + 条件边 + checkpointer）。

职责边界（务必遵守）：
  1. StateGraph 是核心，本文件是唯一的图定义处；
  2. 零外部 I/O：MCP / LLM 一律通过 build_graph(caps) 注入的能力门面调用；
  3. 不 import capabilities / envelope / main——只按鸭子类型用传入的 caps；
  4. 所有入口差异已由上层归一化进 TeachState.request 一个字段。

装配：main.py 造 caps → build_graph(caps) → 拿编译好的图去 invoke / stream。
Studio：studio_entry.py 用离线 caps 调 build_graph(with_checkpointer=False)。
"""
from __future__ import annotations

import json
import os
from typing import TypedDict

from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver

MAX_TOOL_ROUNDS = 3
MAX_HISTORY_MESSAGES = 20   # 发给模型的消息窗口上限（含 system + 本轮 user）
FORCE_REPLY = "老师刚查了好多资料，你先说说你是怎么想的，好吗？"

_MEMORY_CONN = None        # SqliteSaver 的连接须长期持有，否则被回收


def _make_checkpointer():
    """checkpointer 工厂：配了 MEMORY_DB 用 SQLite 持久化，否则内存 MemorySaver。

    桌面端注入 MEMORY_DB（desktop/data/agent_memory.sqlite）实现跨重启记忆；
    服务器未配置时行为不变，也兼容未安装 sqlite 依赖的环境（自动降级）。
    """
    global _MEMORY_CONN
    db = os.environ.get("MEMORY_DB")
    if not db:
        return MemorySaver()
    try:
        import sqlite3
        from langgraph.checkpoint.sqlite import SqliteSaver
        parent = os.path.dirname(os.path.abspath(db))
        os.makedirs(parent, exist_ok=True)
        _MEMORY_CONN = sqlite3.connect(db, check_same_thread=False)
        return SqliteSaver(_MEMORY_CONN)
    except Exception as e:                        # 依赖缺失/磁盘不可写 → 降级不崩
        print(f"[graph] SqliteSaver 不可用，回退内存：{type(e).__name__}: {e}")
        return MemorySaver()


# ============================================================================
# 状态：request 是入口收口；messages 是 OpenAI 格式历史
# ============================================================================
class TeachState(TypedDict, total=False):
    request: dict          # 归一化后的统一入口（text/identity/session/refs/...）
    identity: str
    session_id: str
    user_input: str
    messages: list
    tutorial: str
    tutorial_source: str
    instructions: str
    reply: str
    emotion: str
    tools_used: list
    tool_rounds: int
    use_tools: bool


def _finish_pending_tool_calls(messages: list) -> list:
    """给没结果的 tool_calls 补占位 tool 消息，保证历史合法。"""
    msgs = list(messages)
    if not msgs:
        return msgs
    last = msgs[-1]
    if last.get("role") == "assistant" and last.get("tool_calls"):
        for tc in last["tool_calls"]:
            fn = tc.get("function") or {}
            msgs.append({"role": "tool",
                         "tool_call_id": tc.get("id") or fn.get("name") or "",
                         "content": "（工具调用已达上限，请依据已有资料回答）"})
    return msgs

from log_writer import write_log, wrap
import os
import sys


def _log_path() -> str:
    """调试日志路径：优先用环境变量 LOG_DIR（桌面端注入项目根 logs/，与源码模式共用）；
    源码模式落项目根 logs/；打包后 __file__ 指向临时解压目录（退出即删），
    未注入时兜底落 exe 同目录 logs/。"""
    env = os.environ.get("LOG_DIR")
    if env:
        return os.path.join(env, "graph_core.log")
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "logs", "graph_core.log")


LOG = _log_path()


def _safe_log(text, title):
    """调试日志：自动建 logs/ 目录；写失败打一行提示（不再静默），绝不影响图执行。"""
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)   # logs/ 不存在则自动创建
        write_log(text, path=LOG, title=title, width=80)
    except Exception as e:
        try:                                                # 打包模式 console=False 时进 desktop.log
            print(f"[graph] 调试日志写入失败（不影响对话）：{type(e).__name__}: {e}")
        except Exception:
            pass

#write_log("一段很长的中文……", title="某节点")          # 纯文本，默认宽 100
#write_log("...", path="./agent/graph_core.log", title="某节点", width=80)         # 指定路径和宽度
#write_log({"messages": [...]}, title="teach 节点")      # dict 自动转 JSON 再折行

# ============================================================================
# 动态构图：能力通过闭包注入，节点只编排不改外部依赖
# ============================================================================
def build_graph(caps, *, with_checkpointer: bool = True):
    """构建编译好的图。

    caps      能力门面，需实现 load_tutorial/list_tools/teach/call_tool，
              且 load_tutorial 返回的 dict 可带 instructions 字段；
    with_checkpointer=False 供 Studio（平台自己管持久化）。
    """

    def node_load_tutorial(state: TeachState, config=None) -> dict:
        LogText = state if isinstance(state, str) else json.dumps(
            state, ensure_ascii=False, indent=2, default=str)
        tid = (config or {}).get("configurable", {}).get("thread_id") or ""
        _safe_log(f"thread_id={tid}\n{LogText}", "node_load_tutorial")

        req = state.get("request") or {}
        identity = req.get("identity") or state.get("identity") or ""
        try:
            mat = caps.load_tutorial(req.get("text") or "", identity)
            instr = mat.get("instructions") or ""
        except Exception:
            mat, instr = {}, ""
        # 本轮 user 消息入历史：request 是唯一的入口，nodes 内落到 messages
        # 文档文字(doc_text)只拼进给模型的消息，不进知识库检索词(req["text"])
        messages = list(state.get("messages") or [])

        # ── 维护①（已落地）：窗口截断，掐断 checkpointer 平方级增长 ──────────
        # 每轮 checkpoint 都存完整 messages 快照，不截断则内存≈轮数²。
        # 保住 system 首条，只留最近 MAX_HISTORY_MESSAGES-1 条，本轮 user 随后追加。
        if len(messages) > MAX_HISTORY_MESSAGES - 1:
            head = messages[:1] if messages and messages[0].get("role") == "system" else []
            messages = head + messages[-(MAX_HISTORY_MESSAGES - 1 - len(head)):]

        # ── 维护②③④（未落地，按需升级时看这里）──────────────────────────
        # ② 清旧检查点：invoke 后按 thread 清历史快照，只留最新；需自己管生命周期。
        # ③ 持久化：单进程 MemorySaver→重启丢/multi-worker 不共享；生产换
        #    langgraph.checkpoint.sqlite.SqliteSaver 或 postgres，可配 TTL。
        # ④ 摘要压缩：旧消息滚出窗口前先让模型总结成 system 摘要，不丢早期结论；
        #    与「跨会话记忆 / 向量化存档」是同一件事，届时并入 caps 能力层。
        # ─────────────────────────────────────────────────────────────────

        if req.get("text"):
            user_text = req["text"]
            if req.get("doc_text"):
                user_text = f"{user_text}\n\n{req['doc_text']}"
            messages.append({"role": "user", "content": user_text})
        return {
            "identity": identity,
            "session_id": req.get("session") or "",
            "user_input": req.get("text") or "",
            "messages": messages,
            "tutorial": mat.get("text") or "",
            "tutorial_source": mat.get("source") or "",
            "instructions": instr,
        }

    def node_teach(state: TeachState, config=None) -> dict:
        LogText = state if isinstance(state, str) else json.dumps(
            state, ensure_ascii=False, indent=2, default=str)
        tid = (config or {}).get("configurable", {}).get("thread_id") or ""
        _safe_log(f"thread_id={tid}\n{LogText}", "node_teach")

        messages = list(state.get("messages") or [])
        tutorial = state.get("tutorial") or ""
        instr = state.get("instructions") or ""
        system = f"参考资料：\n{tutorial}" if tutorial else "依据常识回答。"
        if instr:
            system += "\n" + instr
        if not messages or messages[0].get("role") != "system":
            messages = [{"role": "system", "content": system}] + messages
        try:
            tools = caps.list_tools(state.get("identity") or "")
            msg = caps.teach(messages, tools, state.get("identity") or "") or {}
        except Exception as e:
            msg = {"role": "assistant", "content": f"（教学能力暂不可用：{type(e).__name__}）"}
        msg.setdefault("role", "assistant")
        return {
            "messages": messages + [msg],
            "reply": str(msg.get("content") or ""),
            "use_tools": bool(msg.get("tool_calls")),
            "tools_used": list(state.get("tools_used") or []),
        }

    def node_tools(state: TeachState, config=None) -> dict:
        LogText = state if isinstance(state, str) else json.dumps(
            state, ensure_ascii=False, indent=2, default=str)
        tid = (config or {}).get("configurable", {}).get("thread_id") or ""
        _safe_log(f"thread_id={tid}\n{LogText}", "node_tools")

        messages = list(state.get("messages") or [])
        last = messages[-1] if messages else {}
        used = list(state.get("tools_used") or [])
        ident = state.get("identity") or ""
        for tc in (last.get("tool_calls") or []):
            fn = tc.get("function") or {}
            name = fn.get("name") or ""
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            result = caps.call_tool(name, args, ident)
            used.append(name)
            messages.append({"role": "tool",
                             "tool_call_id": tc.get("id") or name,
                             "content": str(result)[:3000]})
        return {"messages": messages, "tools_used": used,
                "tool_rounds": int(state.get("tool_rounds") or 0) + 1}

    def node_force_answer(state: TeachState, config=None) -> dict:
        LogText = state if isinstance(state, str) else json.dumps(
            state, ensure_ascii=False, indent=2, default=str)
        tid = (config or {}).get("configurable", {}).get("thread_id") or ""
        _safe_log(f"thread_id={tid}\n{LogText}", "node_force_answer")

        messages = _finish_pending_tool_calls(state.get("messages") or [])
        messages.append({"role": "assistant", "content": FORCE_REPLY})
        return {"messages": messages, "reply": FORCE_REPLY, "emotion": "idle"}

    def route_after_teach(state: TeachState, config=None) -> str:
        LogText = state if isinstance(state, str) else json.dumps(
            state, ensure_ascii=False, indent=2, default=str)
        tid = (config or {}).get("configurable", {}).get("thread_id") or ""
        _safe_log(f"thread_id={tid}\n{LogText}", "route_after_teach")

        messages = state.get("messages") or []
        last = messages[-1] if messages else {}
        if not last.get("tool_calls"):
            return "end"
        if int(state.get("tool_rounds") or 0) < MAX_TOOL_ROUNDS:
            return "tools"
        return "force_answer"

    g = StateGraph(TeachState)
    g.add_node("load_tutorial", node_load_tutorial)
    g.add_node("teach", node_teach)
    g.add_node("tools", node_tools)
    g.add_node("force_answer", node_force_answer)
    g.set_entry_point("load_tutorial")
    g.add_edge("load_tutorial", "teach")
    g.add_conditional_edges("teach", route_after_teach,
                            {"tools": "tools", "force_answer": "force_answer", "end": END})
    g.add_edge("tools", "teach")
    g.add_edge("force_answer", END)

    return g.compile(checkpointer=_make_checkpointer()) if with_checkpointer else g.compile()


__all__ = ["TeachState", "build_graph"]
