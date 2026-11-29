# -*- coding: utf-8 -*-
"""token 用量统计：读 token_usage.log（每行一条 JSON），按天/模型汇总。

用法（在项目根下）：
    py -3 evals/usage_stats.py                 # 统计 logs/token_usage.log
    py -3 evals/usage_stats.py 其他日志路径    # 统计指定文件

数据来源：capabilities.py 每次成功调模型后写入的一行 JSON，形如：
    {"ts": "2026-11-25 15:12:00", "identity": "...", "model": "...",
     "prompt_tokens": 43, ...}
兼容历史：若 token_usage.log 不存在，回落读 graph_core.log 里的 [usage] 前缀行。
只做本地汇总，不联网、不花钱。费用请看各模型官方控制台（单价以官方为准）。
"""
import json
import os
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
USAGE_LOG = os.path.join(ROOT, "logs", "token_usage.log")
LEGACY_LOG = os.path.join(ROOT, "logs", "graph_core.log")   # 旧版混写位置
DEFAULT_LOG = USAGE_LOG if os.path.isfile(USAGE_LOG) else LEGACY_LOG


def load(path: str) -> list[dict]:
    """解析 usage 记录：token_usage.log 为纯 JSON 行；graph_core.log 带 [usage] 前缀。"""
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("[usage]"):
                    line = line[len("[usage]"):].strip()      # 兼容旧格式
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue                                  # 写了一半的行，跳过
                if "prompt_tokens" in obj or "total_tokens" in obj:
                    rows.append(obj)
    except OSError as e:
        sys.exit("读不到日志文件：%s（%s）" % (path, e))
    return rows


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_LOG
    rows = load(path)
    if not rows:
        print("没有 token 用量记录：%s" % path)
        print("提示：记录由模型调用产生，先聊几轮天再统计。")
        return

    # 按 (日期, 模型, 用户) 聚合；identity 是用户身份 token
    agg: dict[tuple, list[int]] = defaultdict(lambda: [0, 0, 0, 0])  # 次数/输入/输出/合计
    for r in rows:
        key = (str(r.get("ts", ""))[:10], str(r.get("model", "?")),
               str(r.get("identity") or "-"))
        a = agg[key]
        a[0] += 1
        a[1] += int(r.get("prompt_tokens") or 0)
        a[2] += int(r.get("completion_tokens") or 0)
        a[3] += int(r.get("total_tokens") or 0)

    print("token 用量统计（来源：%s）\n" % path)
    print("%-12s %-28s %-18s %6s %10s %10s %10s"
          % ("日期", "模型", "用户", "次数", "输入", "输出", "合计"))
    print("-" * 92)
    grand = 0
    for (day, model, who), (n, p, c, t) in sorted(agg.items()):
        print("%-12s %-28s %-18s %6d %10d %10d %10d" % (day, model, who, n, p, c, t))
        grand += t
    print("-" * 92)
    print("合计调用 %d 次，总 token：%d" % (len(rows), grand))


if __name__ == "__main__":
    main()
