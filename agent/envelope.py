# -*- coding: utf-8 -*-
"""归一化层：把任意通道的 payload 收成统一的 request dict。

职责边界（务必遵守）：
  1. 标准库为主，文档解析用可选第三方包（缺包静默降级）；零项目内 import；
  2. 只做「原始输入 → request」，不路由、不调能力、不碰 StateGraph；
  3. 附件字节先落盘（按日期目录 + TTL），state 里只留路径/元数据，绝不落字节；
  4. 文档文字解析成 doc_text，随 request 走；图和能力层无需改动；
  5. 所有入口差异压进 TeachState.request 这一个字段。
"""
from __future__ import annotations

import base64
import datetime
import os
import re
import shutil
import sys
import time
import uuid
from typing import Any

# 落盘根目录：优先环境变量 UPLOAD_DIR（桌面端注入 desktop/uploads），
# 否则脚本同目录的 uploads/，扁平 scp 时自动跟到服务器，无配置依赖
def _base_dir() -> str:
    """附件根目录的基准：打包后 __file__ 指向临时解压目录（退出即删），
    故 frozen 模式落 exe 同目录，源码模式落 agent/ 下。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


UPLOAD_DIR = os.environ.get("UPLOAD_DIR") or os.path.join(_base_dir(), "uploads")
DOC_MAX_CHARS = 4000          # 单份 request 里文档文字上限，防止撑爆 state
DEFAULT_TTL_DAYS = 30


def normalize(payload: Any, *, source: str = "api", trigger: str = "human") -> dict:
    """str / dict → 统一 request dict。

    request 字段（收进 TeachState.request）：
      text       给 LLM / 知识库检索的纯文本
      doc_text   附件解析出的文字（只进模型消息，不进检索词）
      identity   身份（决定用谁的知识库 / 凭证）
      session    会话键
      refs       附件引用元数据（含落盘 path，无字节）
      source     来源通道
      trigger    触发方式
      trace_id   链路追踪
      ts         时间戳
    """
    if isinstance(payload, str):
        data = {"message": payload}
    elif isinstance(payload, dict):
        data = dict(payload)
    else:
        raise ValueError(f"payload 须为 str 或 dict，收到 {type(payload).__name__}")

    text = str(data.get("message") or data.get("text") or data.get("question") or "").strip()
    identity = str(data.get("identity") or data.get("token") or "").strip()
    session = str(data.get("session") or data.get("session_id") or "").strip()

    refs = _refs(data)
    refs, doc_text = _store_attachments(data, refs)

    return {
        "text": text,
        "doc_text": doc_text,
        "identity": identity,
        "session": session,
        "refs": refs,
        "source": str(data.get("source") or source),
        "trigger": str(data.get("trigger") or trigger),
        "trace_id": str(data.get("trace_id") or uuid.uuid4().hex[:16]),
        "ts": float(data.get("ts") or time.time()),
    }


def _refs(data: dict) -> list[dict]:
    """图片 / 文件 → 引用元数据；只描述，不存字节。"""
    out: list[dict] = []
    for key, kind in (("files", "file"), ("file", "file"),
                      ("images", "image"), ("image", "image")):
        raw = data.get(key)
        if not raw:
            continue
        items = raw if isinstance(raw, (list, tuple)) else [raw]
        for item in items:
            if isinstance(item, dict):
                out.append({
                    "kind": kind,
                    "name": str(item.get("name") or item.get("filename") or ""),
                    "mime": str(item.get("mime") or item.get("type") or ""),
                    "size": int(item.get("size") or 0),
                })
            elif isinstance(item, str):
                # data: URI 只留前缀描述，原文不落 state
                head = item.split(",", 1)[0] if item.startswith("data:") else item
                out.append({"kind": kind, "name": head[:80], "mime": "", "size": 0})
    return out


def _ttl_days() -> int:
    """调用时读 TTL：envelope 的 import 早于 capabilities 加载 .env。"""
    try:
        return max(1, int(os.environ.get("UPLOAD_TTL_DAYS") or DEFAULT_TTL_DAYS))
    except (TypeError, ValueError):
        return DEFAULT_TTL_DAYS


def _cleanup_if_due() -> None:
    """每小时最多扫一次，删掉超过 TTL 的日期目录（幂等，失败静默）。"""
    try:
        stamp = os.path.join(UPLOAD_DIR, ".last_cleanup")
        if os.path.isfile(stamp) and time.time() - os.path.getmtime(stamp) < 3600:
            return
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        cutoff = (datetime.date.today() - datetime.timedelta(days=_ttl_days())).isoformat()
        for name in os.listdir(UPLOAD_DIR):
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", name) and name < cutoff:
                shutil.rmtree(os.path.join(UPLOAD_DIR, name), ignore_errors=True)
        with open(stamp, "w"):
            pass
    except OSError:
        pass


def _find_blob(data: dict, name: str) -> str:
    """从原始 payload 里找出该附件的 base64（不落进 request）。认三种传法：
       ① content_base64 / base64 字段；② 字段里的 data URI；③ 整串 data URI。
    """
    for key in ("files", "file", "images", "image"):
        raw = data.get(key)
        if not raw:
            continue
        items = raw if isinstance(raw, (list, tuple)) else [raw]
        for item in items:
            if isinstance(item, str):
                if item.startswith("data:") and "," in item:
                    return item.split(",", 1)[1]
                continue
            if not isinstance(item, dict):
                continue
            iname = str(item.get("name") or item.get("filename") or "")
            if name and iname and iname != name:
                continue
            for field in ("content_base64", "base64"):
                val = item.get(field)
                if isinstance(val, str) and val.strip():
                    v = val.strip()
                    if v.startswith("data:") and "," in v:   # 字段里也可能是完整 data URI
                        v = v.split(",", 1)[1]
                    return v
            for field in ("content", "data"):
                val = item.get(field)
                if isinstance(val, str) and val.startswith("data:") and "," in val:
                    return val.split(",", 1)[1]
    return ""


def _extract_text(path: str, mime: str) -> str:
    """文档 → 文字。解析包缺失或读取失败都静默返回空，不阻断对话。"""
    try:
        low = (mime or "").lower()
        if "word" in low or path.endswith(".docx"):
            from docx import Document
            return "\n".join(p.text for p in Document(path).paragraphs if p.text.strip())
        if "excel" in low or "spreadsheet" in low or path.endswith(".xlsx"):
            from openpyxl import load_workbook
            wb = load_workbook(path, read_only=True, data_only=True)
            return "\n".join(
                " | ".join(str(c) for c in row if c is not None)
                for ws in wb for row in ws.iter_rows(values_only=True)
            )
        if "pdf" in low or path.endswith(".pdf"):
            from pypdf import PdfReader
            return "\n".join(p.extract_text() or "" for p in PdfReader(path).pages)
        if path.endswith((".txt", ".md", ".csv")):
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read()
    except ImportError:
        return ""
    except Exception:
        return ""
    return ""


def _store_attachments(data: dict, refs: list[dict]) -> tuple[list[dict], str]:
    """附件落盘（文件 + 图片都存，只留 path）+ 抽取文档文字；返回 (新 refs, doc_text)。"""
    _cleanup_if_due()
    out: list[dict] = []
    chunks: list[str] = []
    for ref in refs:
        if ref.get("kind") not in ("file", "image"):
            out.append(ref)
            continue
        blob = _find_blob(data, ref.get("name") or "")
        if not blob:
            out.append(ref)
            continue
        try:
            raw = base64.b64decode(blob)
        except Exception:
            out.append(ref)
            continue
        day = datetime.date.today().isoformat()
        folder = os.path.join(UPLOAD_DIR, day)
        os.makedirs(folder, exist_ok=True)
        ext = os.path.splitext(ref.get("name") or "")[1].lower()[:10] or ".bin"
        path = os.path.join(folder, uuid.uuid4().hex + ext)
        try:
            with open(path, "wb") as fh:
                fh.write(raw)
        except OSError:
            out.append(ref)
            continue
        out.append(dict(ref, path=path, stored=True))   # 路径进 refs，字节不进 state
        if ref.get("kind") == "file":                    # 图片不抽文字，只存档
            txt = _extract_text(path, ref.get("mime") or "")
            if txt:
                chunks.append(txt[:DOC_MAX_CHARS])
    return out, "\n\n".join(chunks)[:DOC_MAX_CHARS]


def to_llm_messages(request: dict, history: list | None = None) -> list[dict]:
    """本轮给 LLM 的消息（含附件描述），临时用完即弃。"""
    msgs = [dict(m) for m in (history or [])]
    text = request.get("text") or ""
    refs = request.get("refs") or []
    if refs:
        note = "；".join(f"[{r.get('kind')}:{r.get('name')}]" for r in refs)
        text = f"{text}\n（用户附带：{note}）".strip()
    if text:
        msgs.append({"role": "user", "content": text})
    return msgs


def thread_id(request: dict) -> str:
    """与旧执行体同口径：who:session。"""
    who = (request.get("identity") or "anon")[:10]
    return f"{who}:{request.get('session') or 'default'}"


__all__ = ["normalize", "to_llm_messages", "thread_id"]
