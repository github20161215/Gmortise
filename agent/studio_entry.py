"""LangGraph Studio 入口（平台适配层）。

`langgraph.json` 通过本模块拿到编译好的图：
    {"graphs": {"teacher": "./studio_entry.py:graph"}}

只做一件事——用离线能力门面造一张不带 checkpointer 的图暴露成 `graph`。
零配置可加载：Capabilities 不联网也能构造，Studio 本地无需密钥。

注意：这里 compile 不带 checkpointer，LangGraph API / Studio 自己管持久化；
线上 HTTP 服务用的是 main.py 里 build_graph(CAPS) 那张（带 MemorySaver）。
"""
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from capabilities import Capabilities  # noqa: E402
from graph_core import build_graph     # noqa: E402

graph = build_graph(Capabilities(), with_checkpointer=False)

__all__ = ["graph"]
