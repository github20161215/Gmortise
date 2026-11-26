# -*- coding: utf-8 -*-
"""自动换行写入日志：纯标准库，零项目内 import，可直接平铺部署。

两种"自动换行"都覆盖：
  1. 长文本按显示宽度折行（中文按 2 格算，不会一行撑爆）；
  2. 每次写入自动另起一段并带时间戳，多条记录不粘连。

用法：
  from log_writer import write_log
  write_log("一段很长的中文……", title="某节点", width=100)
  write_log({"messages": [...]}, title="teach 节点")   # dict/list 自动转 JSON
"""
from __future__ import annotations

import json
import os
import unicodedata
from datetime import datetime

DEFAULT_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug.log")


def _char_width(ch: str) -> int:
    """中日韩全角字符占 2 格，其余占 1 格。"""
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _text_width(s: str) -> int:
    return sum(_char_width(c) for c in s)


def wrap(text: str, width: int = 100) -> str:
    """按显示宽度折行，保留原有换行；半角按 width、中文按 width/2 折。"""
    out = []
    for line in str(text).splitlines() or [""]:
        if _text_width(line) <= width:
            out.append(line)
            continue
        buf, w = "", 0
        for ch in line:
            cw = _char_width(ch)
            if buf and w + cw > width:
                out.append(buf)
                buf, w = "", 0
            buf += ch
            w += cw
        if buf:
            out.append(buf)
    return "\n".join(out)


def write_log(content, path: str = DEFAULT_LOG, width: int = 100, title: str = "") -> str:
    """把内容自动折行、追加写入日志，返回日志文件路径。"""
    text = content if isinstance(content, str) else json.dumps(
        content, ensure_ascii=False, indent=2, default=str)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    head = f"\n===== {ts}" + (f" {title}" if title else "") + " ====="
    body = wrap(text, width)
    block = head + "\n" + "\n".join("  " + ln for ln in body.splitlines()) + "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(block)
    return path


__all__ = ["wrap", "write_log", "DEFAULT_LOG"]
