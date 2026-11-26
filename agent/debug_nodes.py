# -*- coding: utf-8 -*-
"""节点调试器：查看图每个节点（或指定节点）的输出。

用法：
  py -3 agent/debug_nodes.py --q "1+1等于几"
  py -3 agent/debug_nodes.py --q "1+1等于几" --node teach
  py -3 agent/debug_nodes.py --q "查一下" --identity u001 --session s1

纯新增文件，不改现有链路；复用 main.GRAPH，配置照常从 .env 读。
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from main import GRAPH                      # 唯一复用点：装配好的图
from envelope import normalize, thread_id   # 归一化走真实路径，保证 thread 一致


def main() -> None:
    ap = argparse.ArgumentParser(description="查看图的节点输出")
    ap.add_argument("--q", required=True, help="要问的问题")
    ap.add_argument("--node", default="", help="只看某个节点，如 teach；不填看全部")
    ap.add_argument("--identity", default="debug")
    ap.add_argument("--session", default="cli")
    args = ap.parse_args()

    req = normalize({"message": args.q, "identity": args.identity,
                     "session": args.session}, source="debug")
    cfg = {"configurable": {"thread_id": thread_id(req)}}

    for event in GRAPH.stream({"request": req}, cfg, stream_mode="updates"):
        for node, patch in event.items():
            if args.node and node != args.node:     # 指定节点就过滤
                continue
            print(f"\n{'=' * 56}\n[{node}]")
            for k, v in patch.items():
                s = str(v)
                print(f"  {k}: {s[:300]}{' ...' if len(s) > 300 else ''}")


if __name__ == "__main__":
    main()
