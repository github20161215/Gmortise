"""打印豆豆老师那张 LangGraph 图（Mermaid 文本）。

用法（任选）：
    python tools\\draw_graph.py                # 只打印到终端
    python tools\\draw_graph.py --save         # 追加/更新 docs\\agent-graph.md
    python tools\\draw_graph.py --png          # 渲染成 PNG（需联网，走 mermaid.ink）

图结构改了之后重跑一次，把 docs\\agent-graph.md 一起提交，比翻代码直观。
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))

from graph_core import GRAPH  # noqa: E402


def mermaid_text() -> str:
    return GRAPH.get_graph().draw_mermaid()


def node_summary() -> str:
    g = GRAPH.get_graph()
    lines = ["节点："]
    for n in g.nodes:
        lines.append(f"  - {n}")
    lines.append("边：")
    for e in g.edges:
        cond = "  (条件)" if getattr(e, "conditional", False) else ""
        lines.append(f"  - {e.source} -> {e.target}{cond}")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="导出豆豆老师的 LangGraph 结构图")
    ap.add_argument("--save", action="store_true", help="写入 docs/agent-graph.md")
    ap.add_argument("--png", action="store_true", help="渲染 PNG 到 docs/agent-graph.png（需联网）")
    args = ap.parse_args()

    code = mermaid_text()
    print(node_summary())
    print("\n```mermaid")
    print(code)
    print("```")

    if args.save:
        out = os.path.join(ROOT, "docs", "agent-graph.md")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        body = (
            "# 豆豆老师 · LangGraph 结构图\n\n"
            "> 由 `python tools/draw_graph.py --save` 生成，改图后重跑即可。\n\n"
            "```mermaid\n" + code + "```\n\n"
            "## 节点职责\n\n"
            "| 节点 | 作用 |\n|---|---|\n"
            "| `load_tutorial` | 按 `user_input` 查知识库，拼出【教学教材】【错题本】；同一会话只加载一次 |\n"
            "| `teach` | 调豆包出回复（可能要求调工具），解析情绪标记、清洗回复；轮数用尽后不再下发工具定义 |\n"
            "| `tools` | 执行模型要求的 MCP 工具调用（kb_search/kb_list/kb_stats），结果回填并把 `tool_rounds` +1 |\n"
            "| `force_answer` | 安全网：轮数用尽却仍没有文字回复时，补齐占位 tool 结果、不带工具再问一次，强制产出 `reply` |\n\n"
            "`teach → tools → teach` 最多循环 `MAX_TOOL_ROUNDS`（3）轮；到顶后 `teach` 不再给工具定义，\n"
            "模型正常出文字就走 `end`，万一仍返回 `tool_calls` 则走 `force_answer` 兜底后结束。\n"
        )
        with open(out, "w", encoding="utf-8") as f:
            f.write(body)
        print(f"\n[已写入] {out}")

    if args.png:
        out = os.path.join(ROOT, "docs", "agent-graph.png")
        try:
            data = GRAPH.get_graph().draw_mermaid_png()
            with open(out, "wb") as f:
                f.write(data)
            print(f"[已写入] {out}")
        except Exception as e:
            print(f"[PNG 失败] {e}；改用 --save 出 Markdown 让编辑器渲染")


if __name__ == "__main__":
    main()
