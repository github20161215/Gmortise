#!/usr/bin/env python
# interface.py —— 用户信息（学习知识库）业务接口服务
#
# 职责（与 backendToolLists.py 完全解耦，独立进程、独立端口）：
#   1) 提供 /api/kb/* 8 个数据操作接口：新增 / 检索 / 列表 / 读取 / 更新 / 删除 / 统计 / 判别
#   2) 数据按 token 归属隔离（user_id 级），并执行「token 有效 + 接口启用 + 已授权」门禁
#   3) 启动时把自身接口注册进后台 tools 表（builtin=1, source='interface'），
#      后台「Tools 管理」可见 / 可启停/ 可编辑描述，「用户管理 → 授权」可按 token 授权
#
# 两个服务共用同一个 MySQL 库（凭据见同目录 db_config.json）：
#   backendToolLists.py :8000  后台管理 + 给 MCP 提供 tools_list + tool_call 分发
#   interface.py        :8001  用户信息业务接口（本文件）
#
# 运行：python interface.py  ->  http://127.0.0.1:8001（端口写入 interface_port.txt）
import os
import re
import json
import time
import socket
import datetime
import pymysql
import uvicorn

from fastapi import FastAPI, HTTPException

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# MySQL 连接配置：默认读同目录 db_config.json（本地开发），
# 部署环境（Docker）用环境变量 DB_HOST/DB_PORT/DB_USER/DB_PASSWORD/DB_NAME 覆盖。
try:
    with open(os.path.join(BASE_DIR, "db_config.json"), "r", encoding="utf-8") as _f:
        DB_CONF = json.load(_f)
except OSError:
    DB_CONF = {}
for _k, _env in (("host", "DB_HOST"), ("port", "DB_PORT"), ("user", "DB_USER"),
                 ("password", "DB_PASSWORD"), ("database", "DB_NAME"),
                 ("charset", "DB_CHARSET")):
    if (os.environ.get(_env) or "").strip():
        DB_CONF[_k] = os.environ[_env].strip()

IntegrityError = pymysql.err.IntegrityError


def db():
    """新开一个 MySQL 连接（元组游标；事务手动 commit，调用方负责 close）。"""
    return pymysql.connect(
        host=DB_CONF.get("host", "127.0.0.1"),
        port=int(DB_CONF.get("port", 3306)),
        user=DB_CONF.get("user", "root"),
        password=DB_CONF.get("password", ""),
        database=DB_CONF.get("database"),
        charset=DB_CONF.get("charset", "utf8mb4"),
        autocommit=False,
    )


def run_sql(conn, sql, params=()):
    """执行 SQL 并返回游标，便于链式取值（pymysql 的 execute 只返回行数）。"""
    cur = conn.cursor()
    cur.execute(sql, params)
    return cur


def now_iso():
    return datetime.datetime.now().replace(microsecond=0).isoformat(sep=" ")


def auth_token(token: str) -> dict:
    """校验 61 位 token：存在 + 未撤销 + 未过期；返回 {token, user_id, expires_at, note}，否则 401。"""
    token = (token or "").strip()
    if not token:
        raise HTTPException(status_code=401, detail="缺少 token")
    conn = db()
    r = run_sql(conn,
        "SELECT user_id, expires_at, status, note FROM tokens WHERE token=%s", (token,)
    ).fetchone()
    conn.close()
    if not r:
        raise HTTPException(status_code=401, detail="token 不存在")
    user_id, expires_at, status, note = r
    if status == "revoked":
        raise HTTPException(status_code=401, detail="token 已撤销")
    try:
        exp = datetime.datetime.strptime(expires_at, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise HTTPException(status_code=500, detail=f"有效期格式异常: {expires_at}")
    if exp < datetime.datetime.now():
        raise HTTPException(status_code=401, detail=f"token 已过期（{expires_at}）")
    return {"token": token, "user_id": user_id, "expires_at": expires_at, "note": note or ""}


# ----------------------------------------------------------------------------
# 应用
# ----------------------------------------------------------------------------
app = FastAPI(title="用户信息业务接口（知识库）", version="1.0.0")

# ============================================================================
# 知识库数据操作（FastAPI 实现）
# 原 mcp_kb.py 的 kb_* 逻辑全部迁到这里；MCP 只保留 tool_list / tool_call 转发。
# 所有操作经 token 鉴权，并锁定到该 token 的 user_id，天然隔离。
# ============================================================================
KINDS = ("knowledge", "mistake")
KIND_CN = {"knowledge": "知识库", "mistake": "错题库"}
CONTENT_LIMIT = 100_000

MISTAKE_WORDS = {
    "错题": 3, "做错": 3, "答错": 3, "改错": 3, "纠错": 3, "订正": 3,
    "错因": 3, "我的答案": 3, "孩子答案": 3, "学生答案": 3,
    "正确答案": 3, "参考答案": 2, "标准答案": 2, "出错": 2, "错了": 2,
    "解析": 2, "更正": 2, "不会做": 2, "失误": 2, "易错": 2, "粗心": 2,
    "重做": 2, "我选": 2, "我写": 1, "陷阱": 1, "答案": 1,
}
KNOWLEDGE_WORDS = {
    "定义": 3, "概念": 3, "公式": 3, "定理": 3, "原理": 3, "定律": 3,
    "知识点": 3, "笔记": 3, "思维导图": 3, "总结": 2, "归纳": 2,
    "要点": 2, "背诵": 2, "口诀": 2, "规律": 2, "性质": 2, "推论": 2,
    "用法": 1, "方法": 1, "理解": 1, "记住": 1,
}
MISTAKE_PATTERNS = [
    (r"(第\s*\d+\s*题|\d+\s*[\.、．]\s*\S)", 1, "题号结构"),
    (r"[（(]\s*[A-Da-dＡ-Ｄ]\s*[）)]", 2, "选项括号"),
    (r"^\s*[A-DＡ-Ｄ]\s*[\.、．]", 1, "行首选项"),
    (r"[×✗✘√✓]", 2, "对错标记"),
    (r"(正确答案|参考答案|标准答案)\s*[:：]", 3, "答案字段"),
    (r"(解析|分析)\s*[:：]", 2, "解析字段"),
    (r"(我的答案|孩子答案|学生答案)\s*[:：]", 3, "作答字段"),
    (r"(选择题|判断题|填空题|计算题|问答题|应用题)", 2, "题型词"),
]
KNOWLEDGE_PATTERNS = [
    (r"(是指|定义为|称为|叫做|指的是)", 2, "定义句式"),
    (r"(即|也就是说|换句话说)", 1, "解释句式"),
    (r"^\s*[一二三四五六七八九十]+[、\.]", 1, "大纲编号"),
]
SUBJECT_WORDS = {
    "数学": ["数学", "方程", "函数", "几何", "分数", "小数", "除法", "乘法", "加法",
             "减法", "面积", "周长", "三角形", "因式", "不等式", "概率", "整数", "余数"],
    "语文": ["语文", "古诗", "课文", "作文", "修辞", "拼音", "成语", "文言文", "汉字",
             "段落", "阅读题", "描写", "作者"],
    "英语": ["英语", "单词", "语法", "时态", "英译", "例句", "音标", "grammar", "word",
             "reading", "过去式", "复数"],
    "物理": ["物理", "速度", "电路", "电压", "电阻", "浮力", "密度", "牛顿", "光的", "杠杆"],
    "化学": ["化学", "元素", "分子", "原子", "化合物", "溶液", "酸碱", "化学式"],
    "生物": ["生物", "细胞", "光合", "遗传", "生态", "器官"],
    "历史": ["历史", "朝代", "皇帝", "革命", "战争", "公元"],
    "地理": ["地理", "气候", "地形", "经纬", "洋流", "季风"],
    "政治": ["政治", "道德", "法律", "宪法", "权利", "义务"],
}


def _scan(text, table, hits, bucket):
    """在同一段文本里逐词计数，命中即记一次（避免重复堆分）。"""
    for word, weight in table.items():
        if word in text and word not in bucket:
            bucket[word] = weight
            hits.append(word)


def classify(title="", content="", subject=""):
    """返回 {kind, confidence, signals, ambiguous, subject}。"""
    text = f"{title}\n{content}"
    m_hits, k_hits, struct_hits = [], [], []
    _scan(text, MISTAKE_WORDS, m_hits, {})
    _scan(text, KNOWLEDGE_WORDS, k_hits, {})
    m_score = sum(MISTAKE_WORDS[w] for w in m_hits)
    k_score = sum(KNOWLEDGE_WORDS[w] for w in k_hits)
    for pattern, weight, label in MISTAKE_PATTERNS:
        if re.search(pattern, text, re.MULTILINE):
            m_score += weight
            struct_hits.append(label)
    for pattern, weight, label in KNOWLEDGE_PATTERNS:
        if re.search(pattern, text, re.MULTILINE):
            k_score += weight
            struct_hits.append(label)
    delta = m_score - k_score
    signals = []
    if m_hits:
        signals.append("错题词：" + "、".join(m_hits[:6]))
    if k_hits:
        signals.append("知识词：" + "、".join(k_hits[:6]))
    if struct_hits:
        signals.append("结构：" + "、".join(dict.fromkeys(struct_hits)))
    if m_score >= 4 and delta >= 2:
        kind = "mistake"
        confidence = round(min(0.95, 0.55 + delta * 0.05), 2)
        ambiguous = False
    elif k_score >= 4 and -delta >= 2:
        kind = "knowledge"
        confidence = round(min(0.95, 0.55 + (-delta) * 0.05), 2)
        ambiguous = False
    else:
        kind = "knowledge" if m_score < 4 else "mistake"
        confidence = 0.35
        ambiguous = True
        signals.append("两类特征都不强烈，建议确认")
    guessed = (subject or "").strip() or detect_subject(text)
    return {
        "kind": kind,
        "kind_cn": KIND_CN[kind],
        "confidence": confidence if not ambiguous else 0.35,
        "ambiguous": ambiguous,
        "signals": signals,
        "mistake_score": m_score,
        "knowledge_score": k_score,
        "subject": guessed,
    }


def detect_subject(text):
    """按学科词命中数猜学科，最高分且 >=2 才认。"""
    best, best_n = "", 0
    for name, words in SUBJECT_WORDS.items():
        n = sum(1 for w in words if w in text)
        if n > best_n:
            best, best_n = name, n
    return best if best_n >= 2 else ""


DEFAULT_FIELDS = "id,kind,title,content,answer,analysis,subject,tags,mastered,kind_source,confidence,created_at,updated_at"


def kb_row_to_dict(r, with_content=True):
    d = {
        "id": r[0], "kind": r[1], "kind_cn": KIND_CN.get(r[1], r[1]),
        "title": r[2], "subject": r[6] or "", "tags": r[7] or "",
        "mastered": bool(r[8]), "kind_source": r[9],
        "confidence": r[10], "created_at": r[11], "updated_at": r[12],
    }
    if with_content:
        d["content"] = r[3]
        d["answer"] = r[4] or ""
        d["analysis"] = r[5] or ""
    else:
        d["content_len"] = len(r[3] or "")
    return d


def clean_kind(kind):
    k = (kind or "").strip().lower()
    if k in ("", "auto"):
        return ""
    if k in ("knowledge", "知识库", "笔记", "note", "kb"):
        return "knowledge"
    if k in ("mistake", "错题", "错题库", "wrong", "error"):
        return "mistake"
    raise ValueError("kind 只能是 knowledge（知识库）或 mistake（错题库），留空则自动判别")


def get_owned(conn, entry_id, user_id):
    r = run_sql(conn,
        f"SELECT {DEFAULT_FIELDS} FROM kb_entries WHERE id=%s AND user_id=%s",
        (entry_id, user_id),
    ).fetchone()
    if not r:
        raise ValueError(f"条目 {entry_id} 不存在，或不属于当前 token")
    return r


def kb_add(a):
    who = auth_token(a.get("token"))
    title = (a.get("title") or "").strip()
    content = (a.get("content") or "").strip()
    if not title:
        raise ValueError("title 不能为空")
    if not content:
        raise ValueError("content 不能为空")
    if len(content) > CONTENT_LIMIT:
        content = content[:CONTENT_LIMIT]
    explicit = clean_kind(a.get("kind"))
    verdict = classify(title, content, a.get("subject") or "")
    kind = explicit or verdict["kind"]
    conf = 1.0 if explicit else verdict["confidence"]
    source = "explicit" if explicit else "auto"
    conn = db()
    dup = run_sql(conn,
        "SELECT id FROM kb_entries WHERE user_id=%s AND title=%s AND content=%s",
        (who["user_id"], title, content),
    ).fetchone()
    if dup:
        row = get_owned(conn, dup[0], who["user_id"])
        conn.close()
        out = kb_row_to_dict(row)
        out["duplicated"] = True
        out["message"] = "内容已存在，未重复新增"
        return out
    ts = now_iso()
    cur = run_sql(conn,
        "INSERT INTO kb_entries(user_id,token,kind,title,content,answer,analysis,subject,"
        "tags,mastered,kind_source,confidence,created_at,updated_at) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (who["user_id"], who["token"], kind, title, content,
         (a.get("answer") or "").strip(), (a.get("analysis") or "").strip(),
         (a.get("subject") or verdict["subject"] or "").strip(),
         (a.get("tags") or "").strip(),
         1 if a.get("mastered") else 0, source, conf, ts, ts),
    )
    conn.commit()
    new_id = cur.lastrowid
    row = get_owned(conn, new_id, who["user_id"])
    conn.close()
    out = kb_row_to_dict(row)
    out["duplicated"] = False
    if not explicit:
        out["classification"] = {
            "auto_kind": verdict["kind_cn"],
            "confidence": verdict["confidence"],
            "ambiguous": verdict["ambiguous"],
            "signals": verdict["signals"],
            "note": "自动判定仅供参考；若是错的，用 kb_update 传 kind 改判即可",
        }
    return out


def _match_score(row_fields, terms):
    """三档权重：标题/标签 3，正文 2，答案与解析 1。"""
    title, content, tags, answer, analysis = row_fields
    score = 0
    for t in terms:
        if t in title:
            score += 3
        if t in tags:
            score += 3
        if t in content:
            score += 2
        if t in answer or t in analysis:
            score += 1
    return score


def _snippet(text, terms, width=120):
    for t in terms:
        i = text.find(t)
        if i >= 0:
            s = max(0, i - width // 3)
            return ("…" if s else "") + text[s:s + width] + ("…" if s + width < len(text) else "")
    return text[:width] + ("…" if len(text) > width else "")


def kb_search(a):
    who = auth_token(a.get("token"))
    query = (a.get("query") or "").strip()
    if not query:
        raise ValueError("query 不能为空")
    terms = [t for t in re.split(r"\s+", query) if t][:8]
    limit = max(1, min(int(a.get("limit") or 10), 50))
    kind = clean_kind(a.get("kind"))
    wheres = ["user_id=%s"]
    params = [who["user_id"]]
    if kind:
        wheres.append("kind=%s")
        params.append(kind)
    if a.get("subject"):
        wheres.append("subject=%s")
        params.append(a["subject"].strip())
    if a.get("only_unmastered"):
        wheres.append("mastered=0")
    for t in terms:
        wheres.append(
            "(title LIKE %s OR content LIKE %s OR tags LIKE %s OR answer LIKE %s OR analysis LIKE %s)"
        )
        params += [f"%{t}%"] * 5
    conn = db()
    rows = run_sql(conn,
        f"SELECT {DEFAULT_FIELDS} FROM kb_entries WHERE {' AND '.join(wheres)} "
        f"ORDER BY id DESC LIMIT 300",
        params,
    ).fetchall()
    conn.close()
    scored = []
    for r in rows:
        s = _match_score((r[2], r[3], r[7], r[4], r[5]), terms)
        if s > 0:
            scored.append((s, r))
    scored.sort(key=lambda x: (-x[0], -x[1][0]))
    items = []
    for s, r in scored[:limit]:
        d = kb_row_to_dict(r, with_content=False)
        d["score"] = s
        d["snippet"] = _snippet(r[3] or "", terms)
        items.append(d)
    return {"query": query, "terms": terms, "total_hit": len(scored), "items": items}


def kb_list(a):
    who = auth_token(a.get("token"))
    limit = max(1, min(int(a.get("limit") or 20), 100))
    offset = max(0, int(a.get("offset") or 0))
    wheres = ["user_id=%s"]
    params = [who["user_id"]]
    kind = clean_kind(a.get("kind"))
    if kind:
        wheres.append("kind=%s")
        params.append(kind)
    if a.get("subject"):
        wheres.append("subject=%s")
        params.append(a["subject"].strip())
    if a.get("only_unmastered"):
        wheres.append("mastered=0")
    where = " AND ".join(wheres)
    conn = db()
    total = run_sql(conn, f"SELECT COUNT(*) FROM kb_entries WHERE {where}", params).fetchone()[0]
    rows = run_sql(conn,
        f"SELECT {DEFAULT_FIELDS} FROM kb_entries WHERE {where} ORDER BY id DESC LIMIT %s OFFSET %s",
        params + [limit, offset],
    ).fetchall()
    conn.close()
    return {
        "total": total, "limit": limit, "offset": offset,
        "items": [kb_row_to_dict(r, with_content=False) for r in rows],
    }


def kb_get(a):
    who = auth_token(a.get("token"))
    if not a.get("id"):
        raise ValueError("id 不能为空")
    conn = db()
    row = get_owned(conn, int(a["id"]), who["user_id"])
    conn.close()
    return kb_row_to_dict(row)


def kb_update(a):
    who = auth_token(a.get("token"))
    if not a.get("id"):
        raise ValueError("id 不能为空")
    entry_id = int(a["id"])
    conn = db()
    cur_row = get_owned(conn, entry_id, who["user_id"])
    updates, params = [], []
    for field in ("title", "content", "answer", "analysis", "subject", "tags"):
        if a.get(field) is not None:
            val = (a[field] or "").strip()
            if field == "title" and not val:
                raise ValueError("title 不能为空")
            if field == "content" and not val:
                raise ValueError("content 不能为空")
            updates.append(f"{field}=%s")
            params.append(val[:CONTENT_LIMIT] if field == "content" else val)
    if a.get("kind") is not None:
        new_kind = clean_kind(a["kind"])
        if not new_kind:
            raise ValueError("kind 不能为空（knowledge 或 mistake）")
        updates += ["kind=%s", "kind_source=%s", "confidence=%s"]
        params += [new_kind, "corrected", 1.0]
    if a.get("mastered") is not None:
        updates.append("mastered=%s")
        params.append(1 if a["mastered"] else 0)
    if not updates:
        conn.close()
        raise ValueError("没有要修改的字段")
    updates.append("updated_at=%s")
    params += [now_iso(), entry_id]
    run_sql(conn, f"UPDATE kb_entries SET {', '.join(updates)} WHERE id=%s", params)
    conn.commit()
    row = get_owned(conn, entry_id, who["user_id"])
    conn.close()
    out = kb_row_to_dict(row)
    out["previous_kind"] = cur_row[1]
    return out


def kb_delete(a):
    who = auth_token(a.get("token"))
    if not a.get("id"):
        raise ValueError("id 不能为空")
    entry_id = int(a["id"])
    conn = db()
    get_owned(conn, entry_id, who["user_id"])
    run_sql(conn, "DELETE FROM kb_entries WHERE id=%s AND user_id=%s", (entry_id, who["user_id"]))
    conn.commit()
    conn.close()
    return {"ok": True, "id": entry_id, "deleted": True}


def kb_stats(a):
    who = auth_token(a.get("token"))
    conn = db()
    uid = who["user_id"]
    total = run_sql(conn, "SELECT COUNT(*) FROM kb_entries WHERE user_id=%s", (uid,)).fetchone()[0]
    by_kind = dict(run_sql(conn,
        "SELECT kind, COUNT(*) FROM kb_entries WHERE user_id=%s GROUP BY kind", (uid,)
    ).fetchall())
    by_subject = dict(run_sql(conn,
        "SELECT subject, COUNT(*) FROM kb_entries WHERE user_id=%s AND subject<>'' GROUP BY subject",
        (uid,),
    ).fetchall())
    unmastered = run_sql(conn,
        "SELECT COUNT(*) FROM kb_entries WHERE user_id=%s AND kind='mistake' AND mastered=0", (uid,)
    ).fetchone()[0]
    auto_n, corrected_n = run_sql(conn,
        "SELECT SUM(kind_source='auto'), SUM(kind_source='corrected') FROM kb_entries WHERE user_id=%s",
        (uid,),
    ).fetchone()
    conn.close()
    return {
        "user_id": uid,
        "child_name": (who.get("note") or "").strip(),
        "total": int(total),
        "knowledge": int(by_kind.get("knowledge", 0)),
        "mistake": int(by_kind.get("mistake", 0)),
        "mistake_unmastered": int(unmastered),
        "by_subject": {k: int(v) for k, v in by_subject.items()},
        "classification": {
            "auto": int(auto_n or 0),
            "corrected": int(corrected_n or 0),
            "note": "corrected 越多说明自动判别被人工改判越多，可据此调整规则",
        },
    }


def kb_classify(a):
    """只判别不落库：AI 可以先问一句「这是错题还是笔记」再决定怎么写。"""
    title = (a.get("title") or "").strip()
    content = (a.get("content") or "").strip()
    if not title and not content:
        raise ValueError("title 与 content 至少给一个")
    v = classify(title, content, a.get("subject") or "")
    v["suggestion"] = (
        f"建议按「{v['kind_cn']}」录入"
        + ("（把握不大，建议跟孩子确认一下）" if v["ambiguous"] else "")
    )
    return v

def _run_kb(handler, payload):
    """把 kb 业务错误（ValueError）转成 HTTP 400；401 等 HTTPException 原样抛出。"""
    try:
        return handler(payload or {})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _kb_gate(name: str, payload: dict) -> dict:
    """本服务接口的执法点：与远程工具共用同一套治理——
    token 有效（401）+ 接口已启用（400）+ 已授权（403，token_grants 默认全拒）。
    后台「Tools 管理」的启用/禁用 与「用户管理 → 授权」在此生效。"""
    who = auth_token((payload or {}).get("token"))
    conn = db()
    r = run_sql(conn,
        "SELECT enabled FROM tools WHERE name=%s AND builtin=1 AND source='interface'",
        (name,)).fetchone()
    conn.close()
    if not r:
        raise HTTPException(status_code=404, detail=f"接口「{name}」未注册（请重启 interface.py 自动注册）")
    if not r[0]:
        raise HTTPException(status_code=400, detail=f"接口「{name}」已被管理员禁用（后台 Tools 管理）")
    conn = db()
    g = run_sql(conn,
        "SELECT 1 FROM token_grants WHERE token=%s AND interface=%s",
        (who["token"], name),
    ).fetchone()
    conn.close()
    if not g:
        raise HTTPException(
            status_code=403,
            detail=f"接口「{name}」未授权（默认全部拒绝），请联系管理员在后台「用户管理 → 授权」勾选",
        )
    return who


def _run_kb_gated(name: str, handler, payload):
    who = _kb_gate(name, payload)
    try:
        out = _run_kb(handler, payload)
    except HTTPException:
        _log_call(who["user_id"], name, ok=False)
        raise
    _log_call(who["user_id"], name, ok=True)
    return out


# ----------------------------------------------------------------------------
# 调用日志：每个 token 何时调了什么工具（后台「操作日志」弹窗数据源）。
# 经 MCP 网关转发的与直连本服务的调用都在 _run_kb_gated 汇聚，恰好记一次、
# 不重复；远程 HTTP 工具的调用由 backend 的 /api/remote-tools/call 负责记。
# ----------------------------------------------------------------------------
_LOG_TABLE_READY = False


def _ensure_call_logs():
    """懒建表：首次写日志时创建 call_logs（CREATE IF NOT EXISTS，幂等）。"""
    global _LOG_TABLE_READY
    if _LOG_TABLE_READY:
        return
    conn = db()
    run_sql(conn,
        "CREATE TABLE IF NOT EXISTS call_logs ("
        " id BIGINT AUTO_INCREMENT PRIMARY KEY,"
        " user_id VARCHAR(64) NOT NULL,"
        " tool VARCHAR(64) NOT NULL,"
        " ok TINYINT NOT NULL DEFAULT 1,"
        " created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,"
        " KEY idx_uid_id (user_id, id),"
        " KEY idx_created (created_at)"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    conn.commit()
    conn.close()
    _LOG_TABLE_READY = True


def _log_call(user_id, tool, ok=True):
    """记一条工具调用日志；日志失败绝不影响业务主流程。"""
    try:
        _ensure_call_logs()
        conn = db()
        run_sql(conn,
            "INSERT INTO call_logs(user_id, tool, ok) VALUES(%s,%s,%s)",
            (str(user_id), tool, 1 if ok else 0))
        conn.commit()
        conn.close()
    except Exception:
        pass

# 内置数据操作的目录信息（供 MCP tool_list 展示）
KB_TOOL_INFO = [
    {"name": "kb_add", "path": "/api/kb/add",
     "description": "新增学习条目；kind 留空/auto 时自动判别知识库或错题库，并返回判别依据",
     "arguments": "title(必填), content(必填), kind?=knowledge|mistake|auto, answer?, analysis?, subject?, tags?, mastered?"},
    {"name": "kb_search", "path": "/api/kb/search",
     "description": "按关键词检索自己的条目（多词空格分隔，全部命中；标题/标签权重更高）",
     "arguments": "query(必填), kind?, subject?, only_unmastered?, limit?"},
    {"name": "kb_list", "path": "/api/kb/list",
     "description": "分页列出条目，可按分类/学科/未掌握过滤（只返回摘要）",
     "arguments": "kind?, subject?, only_unmastered?, limit?, offset?"},
    {"name": "kb_get", "path": "/api/kb/get",
     "description": "读取单条全文（含题目、答案、解析）",
     "arguments": "id(必填)"},
    {"name": "kb_update", "path": "/api/kb/update",
     "description": "部分更新：改判分类、标记已掌握、补充答案解析",
     "arguments": "id(必填), title?, content?, kind?, answer?, analysis?, subject?, tags?, mastered?"},
    {"name": "kb_delete", "path": "/api/kb/delete",
     "description": "删除一条记录（只能删自己的）",
     "arguments": "id(必填)"},
    {"name": "kb_stats", "path": "/api/kb/stats",
     "description": "统计快照：总条数、知识库/错题库、未掌握错题、按学科分布。返回 child_name（本 token 对应孩子的名称，来自后台备注）。对话开始时请先调用它确认如何称呼孩子",
     "arguments": "无"},
    {"name": "kb_classify", "path": "/api/kb/classify",
     "description": "只判别不写库：返回分数、证据、置信度，便于先跟孩子确认",
     "arguments": "title?, content?, subject?（title 与 content 至少一个）"},
]

@app.post("/api/kb/add")
def api_kb_add(payload: dict):
    return _run_kb_gated("kb_add", kb_add, payload)


@app.post("/api/kb/search")
def api_kb_search(payload: dict):
    return _run_kb_gated("kb_search", kb_search, payload)


@app.post("/api/kb/list")
def api_kb_list(payload: dict):
    return _run_kb_gated("kb_list", kb_list, payload)


@app.post("/api/kb/get")
def api_kb_get(payload: dict):
    return _run_kb_gated("kb_get", kb_get, payload)


@app.post("/api/kb/update")
def api_kb_update(payload: dict):
    return _run_kb_gated("kb_update", kb_update, payload)


@app.post("/api/kb/delete")
def api_kb_delete(payload: dict):
    return _run_kb_gated("kb_delete", kb_delete, payload)


@app.post("/api/kb/stats")
def api_kb_stats(payload: dict):
    return _run_kb_gated("kb_stats", kb_stats, payload)


@app.post("/api/kb/classify")
def api_kb_classify(payload: dict):
    return _run_kb_gated("kb_classify", kb_classify, payload)

# ----------------------------------------------------------------------------
# 健康检查与注册
# ----------------------------------------------------------------------------
@app.get("/health")
def health():
    """健康检查：后台「验证接口」与运维探活使用。"""
    conn = db()
    n = run_sql(conn, "SELECT COUNT(*) FROM kb_entries").fetchone()[0]
    reg = run_sql(conn, "SELECT COUNT(*) FROM tools WHERE source='interface'").fetchone()[0]
    conn.close()
    return {"ok": True, "service": "interface", "kb_entries": int(n),
            "registered_tools": int(reg)}


# ----------------------------------------------------------------------------
# 注册进后台 tools 表（后台即可见 / 可启停 / 可授权）
# ----------------------------------------------------------------------------
def ensure_columns():
    conn = db()
    cols = [r[0] for r in run_sql(conn,
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='tools'").fetchall()]
    for col, ddl in (("builtin", "TINYINT NOT NULL DEFAULT 0"),
                     ("source", "VARCHAR(32) NOT NULL DEFAULT 'local'"),
                     ("args_hint", "TEXT")):
        if cols and col not in cols:
            run_sql(conn, f"ALTER TABLE tools ADD COLUMN {col} {ddl}")
    conn.commit()
    conn.close()


def wait_for_tools(timeout=20):
    """等待 backendToolLists.py 建表（两个服务可任意顺序启动）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            conn = db()
            run_sql(conn, "SELECT 1 FROM tools LIMIT 1").fetchall()
            conn.close()
            return True
        except Exception:
            time.sleep(1)
    return False


def register_tools():
    """把本服务接口登记进 tools 表：builtin=1 + source='interface'。
    已存在则只同步 url / args_hint，保留管理员改过的描述与启停状态。"""
    conn = db()
    created = []
    for info in KB_TOOL_INFO:
        row = run_sql(conn, "SELECT 1 FROM tools WHERE name=%s", (info["name"],)).fetchone()
        if row:
            run_sql(conn,
                "UPDATE tools SET builtin=1, source='interface', url=%s, args_hint=%s "
                "WHERE name=%s",
                (info["path"], info["arguments"], info["name"]))
        else:
            run_sql(conn,
                "INSERT INTO tools(name, description, method, url, headers, body, enabled, "
                "created_at, builtin, source, args_hint) "
                "VALUES(%s,%s,'POST',%s,NULL,NULL,1,%s,1,'interface',%s)",
                (info["name"], info["description"], info["path"], now_iso(), info["arguments"]))
            created.append(info["name"])
    # 首次注册：给存量 token 补授权，保证升级不中断（之后由管理员按需收紧）
    if created:
        run_sql(conn,
            "INSERT IGNORE INTO token_grants(token, interface, granted_at) "
            "SELECT tk.token, t.name, %s FROM tokens tk CROSS JOIN tools t "
            "WHERE t.builtin=1 AND t.source='interface'", (now_iso(),))
    conn.commit()
    conn.close()
    return created


def pick_free_port(start=8101, end=8200):
    """从 start 顺延到 end，返回第一个真正空闲的端口。
    起点默认 8101：与 backend（8000-8100 段）错开，避免同时启动时的绑定竞态；
    服务器容器内 8001 空闲不受影响，本地被占则自动顺延。
    Windows 允许重复 bind 已占用端口（缺 SO_EXCLUSIVEADDRUSE 时），
    故 bind 成功后还要 connect 探测：连得上说明已有服务在听，跳过。"""
    for p in range(start, end + 1):
        with socket.socket() as s:
            try:
                s.bind(("0.0.0.0", p))
            except OSError:
                continue
        with socket.socket() as t:
            t.settimeout(0.3)
            if t.connect_ex(("127.0.0.1", p)) == 0:   # 已有服务在听
                continue
        return p
    return start


if __name__ == "__main__":
    PORT = int(os.environ.get("INTERFACE_PORT") or pick_free_port())
    with open(os.path.join(BASE_DIR, "interface_port.txt"), "w", encoding="utf-8") as f:
        f.write(str(PORT))
    with open(os.path.join(BASE_DIR, "interface_pid.txt"), "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    if wait_for_tools():
        ensure_columns()
        made = register_tools()
        print(f"[interface] 已注册接口 {len(KB_TOOL_INFO)} 个（新建 {len(made)}）: "
              + ", ".join(t["name"] for t in KB_TOOL_INFO))
    else:
        print("[interface] 警告：tools 表不可用，请先启动 backendToolLists.py")
    print(f"[interface] listening on http://127.0.0.1:{PORT}/")
    uvicorn.run(app, host="0.0.0.0", port=PORT)
