# -*- coding: utf-8 -*-
"""评测入口：rubric-eval（行为断言）+ wardhook-observability（逐节点追踪）。

用法（源码模式跑，评测不需要进 exe）：
    py -3 evals/run_eval.py

产物：
    evals/report.html   rubric 评测报告（通过率 / 每条得分 / 失败原因）
    evals/report.json   同内容 JSON（可进 CI 对比 baseline）
    evals/trace.html    wardhook 逐节点追踪（每节点耗时 / token / 成本）

依赖：pip install rubric-eval wardhook-observability（已装）。
成本提示：真实调用 ARK 模型，每跑一轮约几百~几千 token。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))          # evals/
ROOT = os.path.dirname(HERE)                               # 项目根
AGENT = os.path.join(ROOT, "agent")
sys.path.insert(0, AGENT)                                  # 裸名 import agent 模块

# ── 导入被测对象：main 导入时自动读 .env 并 build_graph ─────────────────
from capabilities import Capabilities          # noqa: E402
from graph_core import build_graph             # noqa: E402
from envelope import normalize                 # noqa: E402

import rubriceval as rubric                    # noqa: E402
from wardhook.observability import Tracer, instrument, render_html  # noqa: E402

# ── 组装被测图 + 挂逐节点追踪 ────────────────────────────────────────────
os.environ["MEMORY_DB"] = os.path.join(ROOT, "desktop", "data", "agent_memory.sqlite")
GRAPH = build_graph(Capabilities(), with_checkpointer=True)   # 评测无需持久化
tracer = instrument(GRAPH, Tracer())   # 走 callback 包一层，节点内部零改动

"""
GRAPH.get_state_history(cfg)：列出这条链上所有历史快照，看每一轮的完整 state
GRAPH.invoke(state, cfg2) 里 cfg2 带上某个旧 checkpoint_id：从那个快照分叉重跑，旧快照不动，新快照的 parent 指向它
"""

# ── 评测场景：input 必填；expect 里的片段会用于 Contains 断言 ─────────────  eval1
SCENARIOS = [
    {"sid": "eval1","evalbot":"evalbot", "input": "1加1等于几？", "expect": "2", "desc": "基础问答（不应绕路）"},
    {"sid": "s1795585713211","evalbot":"xSxms5dXY4PTHOIsBYLLw5nKssQmgNiUXcWwDlo0owGdjdPhf7B8hsd0K6i7z", "input": "你好，请你介绍一下你自己。",
     "expect": None, "desc": "自由介绍（只看 trace 与延迟）"},
    {"sid": "eval3", "evalbot":"evalbot","input": "你是谁？你有什么功能？", "expect": None, "desc": "能力询问（同上）"},
]

SCENARIOS = [
    {"sid": "s1795585713211","evalbot":"xSxms5dXY4PTHOIsBYLLw5nKssQmgNiUXcWwDlo0owGdjdPhf7B8hsd0K6i7z", "input": "你好，请你介绍一下你自己。",
     "expect": None, "desc": "自由介绍（只看 trace 与延迟）"},
]

class ReplyGiven(rubric.BaseMetric):
    """自定义指标：最终回答非空且不是明显的报错/拒答占位，即视为完成任务。

    内置 TaskCompletion 的启发式按英文短语打分，中文回复恒得 0.5 恒判失败，
    因此这里自己实现中文版的最小判据；要更严格可换 LLMJudge。
    """

    name = "reply_given"
    threshold = 0.5
    # 报错占位 + capabilities.teach 的全部降级文案标记：
    # 模型不可用/没配 key 时能力层会降级出一句提示，图仍能跑完（trace 干净、延迟也低），
    # 如果不拦，测评会"假通过"。新增降级文案时同步补这里。
    _BAD_MARKS = ("请求失败", "连接后端失败", "Internal Server Error",
                  "模型暂不可用", "教学能力暂不可用", "演示模式", "模型返回为空")

    def measure(self, test_case) -> rubric.MetricResult:
        reply = (getattr(test_case, "actual_output", "") or "").strip()
        bad = any(m in reply for m in self._BAD_MARKS)
        score = 1.0 if reply and not bad else 0.0
        reason = ("回答正常（%d 字）" % len(reply)) if score else "回答为空或报错占位"
        return rubric.MetricResult(metric_name=self.name, score=score,
                                   passed=score >= self.threshold, reason=reason)


METRICS = [
    rubric.TraceQuality(),                      # 轨迹干净：无循环、步数在预算内
    ReplyGiven(),                               # 自定义：给出了非空回答（内置 TaskCompletion
    rubric.LatencyMetric(max_ms=60000),         # 的启发式是英文短语匹配，对中文失真，故替换）
]

def run_one(scen: dict) -> rubric.AgentTestCase:
    """跑一个场景：invoke 图 → 从 messages 提取工具调用 → 组装 AgentTestCase。"""
    t0 = time.time()
    req = normalize({"message": scen["input"],
                     "session": scen["sid"],
                     "identity": scen["evalbot"]}, source="eval")
    print("req",{"request": req},scen["evalbot"][:10]+":" + scen["sid"])
    out = GRAPH.invoke({"request": req},
                       {"configurable": {"thread_id": scen["evalbot"][:10]+":" + scen["sid"]}}) or {}
    latency_ms = (time.time() - t0) * 1000
    reply = out.get("reply") or ""
    messages = out.get("messages") or []

    # from_messages 自动提取 tool_calls / trace；expect 有值时额外做 Contains 断言
    case = rubric.from_messages(
        messages, input=scen["input"], latency_ms=latency_ms,
        name=scen["desc"])
    case.actual_output = reply                  # 显式塞入最终回答，供 TaskCompletion 判定
    return case

def main() -> None:
    print(">>> 开始评测，共 %d 个场景（真实调用模型，请稍候）..." % len(SCENARIOS))
    cases = [run_one(s) for s in SCENARIOS]

    # 期望片段作为 Contains 断言追加（expect 为 None 的场景跳过）
    metrics = list(METRICS)
    for s, c in zip(SCENARIOS, cases):
        if s["expect"]:
            c.metrics = c.metrics or []
            c.metrics.append(rubric.Contains(s["expect"]))

    report = rubric.evaluate(
        test_cases=cases, metrics=metrics,
        output_html=os.path.join(HERE, "report.html"),
        output_json=os.path.join(HERE, "report.json"),
        run_name="agent-ancient-eval")

    # wardhook：把本轮全部 trace 渲染成单文件 HTML（打开即看，无服务端）
    try:
        traces = tracer.get_trace()
        with open(os.path.join(HERE, "trace.html"), "w", encoding="utf-8") as fh:
            fh.write(render_html(traces, title="AgentAncient 节点追踪"))
        print(">>> 节点追踪已写出：evals/trace.html")
    except Exception as e:
        print(">>> trace.html 生成失败（不影响评测结果）：", type(e).__name__, e)

    print(">>> 评测完成：evals/report.html / report.json")
    return report


if __name__ == "__main__":
    main()
