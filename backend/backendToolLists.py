#!/usr/bin/env python
# backendToolLists.py —— 后台管理服务 + 给 MCP 提供 tools_list
#
# 两件事：
#   1) 后台管理（页面 index.html / login.html）：
#      · 登录会话 / 账号
#      · 用户管理：token 生成、有效期、撤销、按 token 授权（token_grants）
#      · Tools 管理：注册远程 HTTP 工具；内置接口（interface.py 注册进来的）在此启停/改描述/验证
#      · Prompts 管理：MCP 提示词模板（MCP 实时拉取，改完即生效）
#      · 素材库管理：上传文件 / 网页链接并抓取正文
#   2) 给 MCP 提供工具清单与调用入口：
#      · GET  /api/remote-tools/catalog   工具清单（内置业务接口 + 已授权远程工具）
#      · POST /api/remote-tools/call      执行工具（内置接口转发给 interface.py；远程工具直连）
#
# 用户信息业务接口（/api/kb/*）在 interface.py（独立服务、独立端口）。
# 两个服务共用同一个 MySQL 库（凭据见同目录 db_config.json）。
# 运行：python backendToolLists.py  ->  http://127.0.0.1:8000（端口写入 port.txt）
import os
import re
import json
import time
import hmac
import shutil
import hashlib
import pymysql
import secrets
import string
import datetime
import urllib.request
import urllib.error
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, File, Form, UploadFile, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ConfigDict, AliasChoices
import uvicorn

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)
TOKEN_LEN = 61
ALPHABET = string.ascii_letters + string.digits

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

# 唯一约束冲突等异常，沿用原 sqlite3.IntegrityError 的捕获语义


# ----------------------------------------------------------------------------
# 豆包（方舟 OpenAI 兼容）：后台「AI 拆知识点」用
# 凭证复用 teacher.env（同一份 bind mount），不额外配一份密钥
# ----------------------------------------------------------------------------
def ark_conf():
    key = (os.environ.get("ARK_API_KEY") or "").strip()
    model = (os.environ.get("ARK_CHAT_MODEL") or "").strip()
    base = (os.environ.get("ARK_BASE_URL") or "").strip()
    if not key:
        for name in ("teacher.env", ".env"):
            path = os.path.join(BASE_DIR, name)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k, v = k.strip(), v.strip().strip('"').strip("'")
                        if k == "ARK_API_KEY" and not key:
                            key = v
                        elif k == "ARK_CHAT_MODEL" and not model:
                            model = v
                        elif k == "ARK_BASE_URL" and not base:
                            base = v
            except OSError:
                continue
    return key, model or "doubao-seed-2-0-mini-260428", \
        (base or "https://ark.cn-beijing.volces.com/api/v3").rstrip("/")


def ark_chat(messages, timeout=90, max_tokens=2400, temperature=0.3):
    key, model, base = ark_conf()
    if not key:
        raise RuntimeError("后台没有豆包 ARK_API_KEY（在 teacher.env 里配一行 ARK_API_KEY=...）")
    body = json.dumps({
        "model": model, "messages": messages,
        "temperature": temperature, "max_tokens": max_tokens,
        "thinking": {"type": "disabled"},
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base + "/chat/completions", data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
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
    """执行 SQL 并返回游标，便于链式取值：run_sql(conn, "...", (x,)).fetchone()。

    pymysql 的 Cursor.execute() 返回的是「受影响行数」（int），
    sqlite3 则返回游标自身；统一走这里，lastrowid / fetchone / fetchall 才可用。
    """
    cur = conn.cursor()
    cur.execute(sql, params)
    return cur


# ----------------------------------------------------------------------------
# 工具函数
# ----------------------------------------------------------------------------
def now_iso():
    return datetime.datetime.now().replace(microsecond=0).isoformat(sep=" ")


def init_db():
    """MySQL 版建表（库 mcp_gmortise_study，连接见本文件 db()）。
    表结构与字段语义与原 SQLite 版完全一致；时间戳沿用 'YYYY-MM-DD HH:MM:SS' 字符串。"""
    conn = db()
    run_sql(conn, """
        CREATE TABLE IF NOT EXISTS tokens (
            id          INT NOT NULL AUTO_INCREMENT,
            user_id     VARCHAR(64) NOT NULL,
            token       VARCHAR(64) NOT NULL,
            created_at  VARCHAR(32) NOT NULL,
            expires_at  VARCHAR(32) NOT NULL,
            status      VARCHAR(16) NOT NULL DEFAULT 'active',
            note        TEXT,
            PRIMARY KEY (id),
            UNIQUE KEY idx_tokens_user_id (user_id),
            UNIQUE KEY uq_tokens_token (token)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    # 去重：每个 user_id 仅保留最新一条（id 最大）。正常情况下唯一键已保证，此处兜底。
    run_sql(conn, """
        DELETE FROM tokens
        WHERE id NOT IN (SELECT max_id FROM (
            SELECT MAX(id) AS max_id FROM tokens GROUP BY user_id
        ) AS keep_rows)
    """)
    # UserId "1" 保留给系统管理员（accounts.id=1），DB 层触发器也拦住
    # （MySQL 触发器不支持 IF NOT EXISTS，已存在则跳过）
    _triggers = [
        ("trg_tokens_reserved_uid_insert", """
        CREATE TRIGGER trg_tokens_reserved_uid_insert
        BEFORE INSERT ON tokens
        FOR EACH ROW BEGIN
            IF NEW.user_id = '1' THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'UserId 1 is reserved for system admin';
            END IF;
        END
    """),
        ("trg_tokens_reserved_uid_update", """
        CREATE TRIGGER trg_tokens_reserved_uid_update
        BEFORE UPDATE ON tokens
        FOR EACH ROW BEGIN
            IF NEW.user_id = '1' THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'UserId 1 is reserved for system admin';
            END IF;
        END
    """),
    ]
    for _tname, _tsql in _triggers:
        try:
            run_sql(conn, _tsql)
        except pymysql.err.OperationalError as e:
            if e.args[0] != 1359:  # 1359 = trigger already exists
                raise
    # 管理：tools / prompts 自定义注册表
    run_sql(conn, """
        CREATE TABLE IF NOT EXISTS tools (
            id          INT NOT NULL AUTO_INCREMENT,
            name        VARCHAR(128) NOT NULL,
            description TEXT,
            method      VARCHAR(10) NOT NULL DEFAULT 'GET',
            url         TEXT NOT NULL,
            headers     MEDIUMTEXT,
            body        MEDIUMTEXT,
            enabled     TINYINT NOT NULL DEFAULT 1,
            created_at  VARCHAR(32) NOT NULL,
            PRIMARY KEY (id),
            UNIQUE KEY uq_tools_name (name)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)

    # 内置接口由 interface.py（用户信息业务服务）启动时注册进本表：
    #   builtin=1  表示内置接口（不可删除、不可改名/URL）
    #   source     来源（interface = 业务服务注册；local = 本文件注册）
    #   args_hint  参数说明（供 MCP tool_list 展示给模型）
    for _col, _ddl in (
        ("builtin", "TINYINT NOT NULL DEFAULT 0"),
        ("source", "VARCHAR(32) NOT NULL DEFAULT 'local'"),
        ("args_hint", "TEXT"),
    ):
        try:
            run_sql(conn, f"ALTER TABLE tools ADD COLUMN {_col} {_ddl}")
            conn.commit()
        except pymysql.err.OperationalError as _e:
            if _e.args[0] != 1060:  # 1060 = Duplicate column name
                raise

    conn.commit()
    run_sql(conn, """
        CREATE TABLE IF NOT EXISTS prompts (
            id          INT NOT NULL AUTO_INCREMENT,
            name        VARCHAR(128) NOT NULL,
            description TEXT,
            template    MEDIUMTEXT NOT NULL,
            created_at  VARCHAR(32) NOT NULL,
            PRIMARY KEY (id),
            UNIQUE KEY uq_prompts_name (name)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    # 内置提示词注册：MCP（mcp_kb.py）的 prompt 也登记进 prompts 表（builtin=1），
    # 可在后台「Prompts 管理」查看/编辑模板；MCP 经 /api/mcp-prompts 实时拉取（改完即生效）。
    try:
        run_sql(conn, "ALTER TABLE prompts ADD COLUMN builtin TINYINT NOT NULL DEFAULT 0")
        conn.commit()
    except pymysql.err.OperationalError as e:
        if e.args[0] != 1060:  # 1060 = Duplicate column name
            raise
    # expose=「暴露给 MCP」开关（后台可勾选，默认关）。
    # 与 builtin 分开：builtin 是代码注册的内置项（保护：不可改名/不可删），
    # expose 是管理员自建的普通 prompt 也能被 MCP prompts/list 看到的开关。
    # MCP 可见条件 = builtin=1 OR expose=1。
    try:
        run_sql(conn, "ALTER TABLE prompts ADD COLUMN expose TINYINT NOT NULL DEFAULT 0")
        conn.commit()
    except pymysql.err.OperationalError as e:
        if e.args[0] != 1060:
            raise
    run_sql(conn, """
        INSERT INTO prompts(name, description, template, created_at, builtin)
        SELECT %s, %s, %s, %s, 1 FROM DUAL
        WHERE NOT EXISTS (SELECT 1 FROM prompts WHERE name=%s)
    """, (MCP_PROMPT_NAME, MCP_PROMPT_DESC, MCP_PROMPT_TEMPLATE, now_iso(), MCP_PROMPT_NAME))
    conn.commit()
    # 素材库：上传文件（type=file）与网站链接（type=link）
    # 注意 stored 是 MySQL 保留字，SQL 里必须写成 `stored`
    run_sql(conn, """
        CREATE TABLE IF NOT EXISTS assets (
            id          INT NOT NULL AUTO_INCREMENT,
            type        VARCHAR(16) NOT NULL,
            name        VARCHAR(512) NOT NULL,
            url         TEXT NOT NULL,
            filename    VARCHAR(512) DEFAULT '',
            `stored`    VARCHAR(512) DEFAULT '',
            size        BIGINT DEFAULT 0,
            mime        VARCHAR(255) DEFAULT '',
            created_at  VARCHAR(32) NOT NULL,
            content     MEDIUMTEXT,
            content_len INT DEFAULT 0,
            fetched_at  VARCHAR(32) DEFAULT '',
            fetch_status VARCHAR(32) DEFAULT '',
            PRIMARY KEY (id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    # 账号表：登录账号独立于业务 token 记录（管理员固定 id=1，用户名唯一）
    run_sql(conn, """
        CREATE TABLE IF NOT EXISTS accounts (
            id          INT NOT NULL AUTO_INCREMENT,
            username    VARCHAR(128) NOT NULL,
            pwd_salt    VARCHAR(128) NOT NULL,
            pwd_hash    VARCHAR(255) NOT NULL,
            role        VARCHAR(32) NOT NULL DEFAULT 'admin',
            created_at  VARCHAR(32) NOT NULL,
            PRIMARY KEY (id),
            UNIQUE KEY idx_accounts_username (username)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    # 授权表：管理员在后台按 token 给接口（tools 注册的工具 + 内置接口）授权
    # 默认全部拒绝；有记录 = 已授权。仅管理后台可写，MCP 的 tool_call 据此执法。
    run_sql(conn, """
        CREATE TABLE IF NOT EXISTS token_grants (
            token       VARCHAR(64) NOT NULL,
            interface   VARCHAR(128) NOT NULL,
            granted_at  VARCHAR(32) NOT NULL,
            PRIMARY KEY (token, interface)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    # 知识库：按 token 归属的学习条目（kind=knowledge 知识库 / mistake 错题库）
    # 由 interface.py（用户信息业务服务）读写；本文件不碰这张表。
    run_sql(conn, """
        CREATE TABLE IF NOT EXISTS kb_entries (
            id          INT NOT NULL AUTO_INCREMENT,
            user_id     VARCHAR(64) NOT NULL,
            token       VARCHAR(64) NOT NULL,
            kind        VARCHAR(16) NOT NULL DEFAULT 'knowledge',
            title       VARCHAR(512) NOT NULL,
            content     MEDIUMTEXT,
            answer      TEXT,
            analysis    TEXT,
            subject     VARCHAR(64) DEFAULT '',
            tags        VARCHAR(512) DEFAULT '',
            mastered    TINYINT NOT NULL DEFAULT 0,
            kind_source VARCHAR(16) NOT NULL DEFAULT 'auto',
            confidence  DOUBLE NOT NULL DEFAULT 0,
            created_at  VARCHAR(32) NOT NULL,
            updated_at  VARCHAR(32) NOT NULL,
            PRIMARY KEY (id),
            INDEX idx_kb_owner (user_id, kind, id DESC)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    # 工具调用日志：每个 token 何时调了什么工具（后台「操作日志」弹窗数据源）。
    # 内置 kb 工具由 interface.py 在 _run_kb_gated 记（恰好一次），
    # 远程 HTTP 工具由本文件 /api/remote-tools/call 记；两边都幂等建表。
    run_sql(conn, """
        CREATE TABLE IF NOT EXISTS call_logs (
            id         BIGINT NOT NULL AUTO_INCREMENT,
            user_id    VARCHAR(64) NOT NULL,
            tool       VARCHAR(64) NOT NULL,
            ok         TINYINT NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (id),
            INDEX idx_uid_id (user_id, id DESC),
            INDEX idx_created (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    # 素材内容入库（网页抓取正文 / 文件提取文本，供 AI 读取）
    _cols = [r[0] for r in run_sql(conn, 
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='assets'"
    ).fetchall()]
    for _col, _ddl in (
        ("content", "MEDIUMTEXT"),
        ("content_len", "INT DEFAULT 0"),
        ("fetched_at", "VARCHAR(32) DEFAULT ''"),
        ("fetch_status", "VARCHAR(32) DEFAULT ''"),
    ):
        if _col not in _cols:
            run_sql(conn, f"ALTER TABLE assets ADD COLUMN {_col} {_ddl}")
    ensure_admin_account(conn)
    conn.commit()
    conn.close()


def hash_password(password, salt=None):
    """返回 (salt, hash)：PBKDF2-SHA256，密码不落明文。"""
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 120000
    ).hex()
    return salt, h


def verify_password(password, salt, expected):
    return hmac.compare_digest(hash_password(password, salt)[1], expected)


def ensure_admin_account(conn):
    """确保管理员账号存在，并固定占用 id=1（用户名唯一）。"""
    if not ADMIN_USER or not ADMIN_PASS:
        if run_sql(conn, "SELECT 1 FROM accounts LIMIT 1").fetchone():
            return
        raise RuntimeError(
            "首次启动必须配置 ADMIN_USER 和 ADMIN_PASS；"
            "请勿在源码中保存默认管理员密码。"
        )
    row = run_sql(conn, "SELECT id FROM accounts WHERE username=%s", (ADMIN_USER,)).fetchone()
    if row:
        # 已有该账号：若 id 不是 1 且 1 未被占用，则迁移到 1
        if row[0] != 1 and not run_sql(conn, "SELECT 1 FROM accounts WHERE id=1").fetchone():
            run_sql(conn, "UPDATE accounts SET id=1 WHERE id=%s", (row[0],))
        return
    salt, pwd_hash = hash_password(ADMIN_PASS)
    if run_sql(conn, "SELECT 1 FROM accounts WHERE id=1").fetchone():
        # id=1 被别的账号占用，则追加一条
        run_sql(conn, 
            "INSERT INTO accounts(username, pwd_salt, pwd_hash, role, created_at) VALUES(%s,%s,%s,%s,%s)",
            (ADMIN_USER, salt, pwd_hash, "admin", now_iso()),
        )
    else:
        run_sql(conn, 
            "INSERT INTO accounts(id, username, pwd_salt, pwd_hash, role, created_at) VALUES(1,%s,%s,%s,%s,%s)",
            (ADMIN_USER, salt, pwd_hash, "admin", now_iso()),
        )


def gen_token():
    """生成恰好 61 位、[A-Za-z0-9] 的随机 token，并保证库内唯一。"""
    while True:
        t = "".join(secrets.choice(ALPHABET) for _ in range(TOKEN_LEN))
        conn = db()
        exists = run_sql(conn, "SELECT 1 FROM tokens WHERE token=%s", (t,)).fetchone()
        conn.close()
        if not exists:
            return t


def compute_status(expires_at, stored_status):
    if stored_status == "revoked":
        return "revoked"
    exp = datetime.datetime.strptime(expires_at, "%Y-%m-%d %H:%M:%S")
    return "expired" if exp < datetime.datetime.now() else "active"


def row_to_dict(r):
    status_now = compute_status(r[4], r[5])
    return {
        "id": r[0], "user_id": r[1], "token": r[2],
        "created_at": r[3], "expires_at": r[4],
        "status": status_now, "note": r[6],
    }


# ----------------------------------------------------------------------------
# 应用
# ----------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app):
    init_db()
    yield


app = FastAPI(title="后台管理 + MCP tools_list", version="2.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)
# 上传的文件通过 /files/<文件名> 直接访问
app.mount("/files", StaticFiles(directory=UPLOAD_DIR), name="files")

# ----------------------------------------------------------------------------
# 登录 / 会话（内存会话表，进程重启后需重新登录）
# ----------------------------------------------------------------------------
ADMIN_USER = os.environ.get("ADMIN_USER", "").strip()
ADMIN_PASS = os.environ.get("ADMIN_PASS", "").strip()
SESSION_COOKIE = "sid"
SESSION_TTL = 8 * 3600          # 8 小时
SESSIONS = {}                   # sid -> {"exp": ts, "id": 账号ID, "username": 用户名, "role": 角色}


def purge_sessions():
    now = time.time()
    for k in [k for k, v in SESSIONS.items() if v["exp"] < now]:
        SESSIONS.pop(k, None)


def current_session(request: Request):
    """返回当前会话信息，未登录返回 None。"""
    sid = request.cookies.get(SESSION_COOKIE)
    if not sid:
        return None
    s = SESSIONS.get(sid)
    if not s or s["exp"] < time.time():
        SESSIONS.pop(sid, None)
        return None
    return s


def is_logged_in(request: Request):
    return current_session(request) is not None


class LoginReq(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def login(req: LoginReq, response: Response):
    username = req.username.strip()
    conn = db()
    row = run_sql(conn, 
        "SELECT id, username, pwd_salt, pwd_hash, role FROM accounts WHERE username=%s",
        (username,),
    ).fetchone()
    conn.close()
    if not row or not verify_password(req.password, row[2], row[3]):
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    purge_sessions()
    sid = secrets.token_urlsafe(32)
    SESSIONS[sid] = {
        "exp": time.time() + SESSION_TTL,
        "id": row[0], "username": row[1], "role": row[4],
    }
    response.set_cookie(
        SESSION_COOKIE, sid, max_age=SESSION_TTL,
        httponly=True, samesite="lax", path="/",
    )
    return {"ok": True, "id": row[0], "username": row[1], "role": row[4], "expires_in": SESSION_TTL}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    sid = request.cookies.get(SESSION_COOKIE)
    if sid:
        SESSIONS.pop(sid, None)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.get("/api/me")
def me(request: Request):
    s = current_session(request)
    if not s:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    return {"id": s["id"], "username": s["username"], "role": s["role"]}


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    """保护所有 /api/* （登录接口、预检请求、以及 token 鉴权的远程工具接口除外）。"""
    path = request.url.path
    # 这些接口走「61 位 token」鉴权（见下方 auth_token），不走后台会话登录
    # /api/mcp-prompts：只读、仅返回内置提示词模板文本，供 mcp_kb.py 拉取（免会话）
    # 注意：/api/kb/* 已迁至 interface.py，本服务不再提供，故不在白名单内
    token_auth_prefixes = ("/api/remote-tools/", "/api/mcp-prompts", "/api/remote-token-info")
    if (
        path.startswith("/api/")
        and path != "/api/login"
        and not path.startswith(token_auth_prefixes)
        and request.method != "OPTIONS"
        and not is_logged_in(request)
    ):
        return JSONResponse(status_code=401, content={"detail": "未登录或登录已过期"})
    return await call_next(request)


class TokenCreate(BaseModel):
    # 兼容老字段名 name（改名过渡期：user_id 与 name 都接受，均映射为 user_id）
    model_config = ConfigDict(populate_by_name=True)
    user_id: str = Field(validation_alias=AliasChoices("user_id", "name"))
    expires_in_days: int = 30
    note: str = ""


RESERVED_USER_IDS = {"1"}       # 预留给系统管理员（accounts.id=1）


def validate_user_id(user_id: str):
    """UserId 不限制取值，但 "1" 保留给系统管理员，不允许业务占用。"""
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id（UserId）不能为空")
    if user_id in RESERVED_USER_IDS:
        raise HTTPException(
            status_code=400,
            detail="UserId「1」已保留给系统管理员，请换一个 UserId",
        )
    return user_id


@app.post("/api/tokens")
def create_token(req: TokenCreate):
    user_id = validate_user_id((req.user_id or "").strip())
    if req.expires_in_days <= 0:
        raise HTTPException(status_code=400, detail="expires_in_days 必须为正整数")

    token = gen_token()
    created = now_iso()
    expires = (datetime.datetime.now() + datetime.timedelta(days=req.expires_in_days)) \
        .replace(microsecond=0).isoformat(sep=" ")

    conn = db()
    try:
        cur = run_sql(conn, 
            "INSERT INTO tokens(user_id, token, created_at, expires_at, status, note) "
            "VALUES(%s,%s,%s,%s,%s,%s)",
            (user_id, token, created, expires, "active", req.note),
        )
        conn.commit()
    except IntegrityError:
        conn.close()
        raise HTTPException(
            status_code=400,
            detail=f"UserId「{user_id}」已存在，请换一个 UserId 或点击「编辑」修改该记录",
        )
    conn.close()
    return {
        "id": cur.lastrowid, "user_id": user_id, "token": token,
        "created_at": created, "expires_at": expires, "status": "active",
    }


@app.get("/api/tokens")
def list_tokens(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user_id: str = "",
    status: str = "",
):
    conn = db()
    wheres, params = [], []
    if user_id:
        wheres.append("user_id LIKE %s")
        params.append(f"%{user_id}%")
    if status:
        wheres.append("status = %s")
        params.append(status)
    where = ("WHERE " + " AND ".join(wheres)) if wheres else ""

    total = run_sql(conn, f"SELECT COUNT(*) FROM tokens {where}", params).fetchone()[0]
    offset = (page - 1) * page_size
    rows = run_sql(conn, 
        f"SELECT id,user_id,token,created_at,expires_at,status,note "
        f"FROM tokens {where} ORDER BY id DESC LIMIT %s OFFSET %s",
        params + [page_size, offset],
    ).fetchall()
    conn.close()

    items = [row_to_dict(r) for r in rows]
    total_pages = (total + page_size - 1) // page_size if total else 0
    return {
        "page": page, "page_size": page_size, "total": total,
        "total_pages": total_pages, "items": items,
    }


@app.get("/api/tokens/{token}")
def get_token(token: str):
    """按 token 查询，返回其对应的 UserId 与有效期。"""
    conn = db()
    r = run_sql(conn, 
        "SELECT id,user_id,token,created_at,expires_at,status,note FROM tokens WHERE token=%s",
        (token,),
    ).fetchone()
    conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="token 不存在")
    return row_to_dict(r)


@app.delete("/api/tokens/{token}")
def revoke_token(token: str):
    conn = db()
    r = run_sql(conn, "UPDATE tokens SET status='revoked' WHERE token=%s", (token,))
    conn.commit()
    conn.close()
    if r.rowcount == 0:
        raise HTTPException(status_code=404, detail="token 不存在")
    return {"ok": True}


class TokenUpdate(BaseModel):
    """部分更新：只改传进来的字段，未传字段保持不变（兼容老字段名 name）。"""
    model_config = ConfigDict(populate_by_name=True)
    user_id: str | None = Field(default=None, validation_alias=AliasChoices("user_id", "name"))
    note: str | None = None
    expires_in_days: int | None = None


@app.patch("/api/tokens/{token}")
def update_token(token: str, req: TokenUpdate):
    """智能修改：可单独改备注(note) / UserId / 有效期(expires_in_days)。"""
    conn = db()
    r = run_sql(conn, 
        "SELECT id,user_id FROM tokens WHERE token=%s", (token,)
    ).fetchone()
    if not r:
        conn.close()
        raise HTTPException(status_code=404, detail="token 不存在")
    cur_id, cur_uid = r[0], r[1]

    updates, params = [], []

    # 修改 UserId（需唯一）
    new_uid = (req.user_id or "").strip() if req.user_id is not None else None
    if new_uid is not None:
        if not new_uid:
            conn.close()
            raise HTTPException(status_code=400, detail="UserId 不能为空")
        if new_uid in RESERVED_USER_IDS:
            conn.close()
            raise HTTPException(
                status_code=400,
                detail="UserId「1」已保留给系统管理员，请换一个 UserId",
            )
        if new_uid != cur_uid:
            exists = run_sql(conn, 
                "SELECT 1 FROM tokens WHERE user_id=%s AND id<>%s", (new_uid, cur_id)
            ).fetchone()
            if exists:
                conn.close()
                raise HTTPException(status_code=400, detail=f"UserId「{new_uid}」已存在")
        updates.append("user_id=%s"); params.append(new_uid)

    # 智能修改备注（允许置空）
    if req.note is not None:
        updates.append("note=%s"); params.append(req.note)

    # 修改有效期（从当前时刻重新计算）
    if req.expires_in_days is not None:
        if req.expires_in_days <= 0:
            conn.close()
            raise HTTPException(status_code=400, detail="expires_in_days 必须为正整数")
        exp = (datetime.datetime.now() + datetime.timedelta(days=req.expires_in_days)) \
            .replace(microsecond=0).isoformat(sep=" ")
        updates.append("expires_at=%s"); params.append(exp)

    if updates:
        run_sql(conn, 
            f"UPDATE tokens SET {','.join(updates)} WHERE token=%s",
            params + [token],
        )
        conn.commit()
    conn.close()
    return get_token(token)


# ----------------------------------------------------------------------------
# 管理：Tools 注册（自定义远程调用，可测试执行）
# ----------------------------------------------------------------------------
def tool_row(r):
    return {
        "id": r[0], "name": r[1], "description": r[2], "method": r[3],
        "url": r[4], "headers": r[5], "body": r[6],
        "enabled": bool(r[7]), "created_at": r[8],
        "builtin": bool(r[9]) if len(r) > 9 else False,
    }


class ToolSave(BaseModel):
    name: str
    description: str = ""
    method: str = "GET"
    url: str
    headers: str = ""   # JSON 字符串，如 {"Authorization":"Bearer xxx"}
    body: str = ""      # POST/PUT/PATCH 的请求体
    enabled: bool = True


def _tool_write(req: ToolSave, tool_id=None):
    name = (req.name or "").strip()
    url = clean_url(req.url)
    method = (req.method or "GET").strip().upper()
    if not name:
        raise HTTPException(status_code=400, detail="工具名称不能为空")
    if req.headers.strip():
        try:
            json.loads(req.headers)
        except Exception:
            raise HTTPException(status_code=400, detail="headers 不是合法 JSON")
    conn = db()
    try:
        if tool_id is None:
            if not url.startswith(("http://", "https://")):
                conn.close()
                raise HTTPException(status_code=400, detail="URL 必须以 http:// 或 https:// 开头")
            cur = run_sql(conn,
                "INSERT INTO tools(name,description,method,url,headers,body,enabled,created_at) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (name, req.description, method, url, req.headers, req.body,
                 1 if req.enabled else 0, now_iso()),
            )
            new_id = cur.lastrowid
        else:
            old = run_sql(conn,
                "SELECT name, method, url, builtin FROM tools WHERE id=%s", (tool_id,)
            ).fetchone()
            if not old:
                conn.close()
                raise HTTPException(status_code=404, detail="tool 不存在")
            if old[3]:  # 内置接口：name/method/url 由代码决定，只允许改描述与启用状态
                # 注意不能用 clean_url 后的值比较——它会给相对路径补 https:// 前缀
                if name != old[0] or method != old[1] or (req.url or "").strip() != old[2]:
                    conn.close()
                    raise HTTPException(
                        status_code=400,
                        detail="内置接口不可修改名称/方法/URL（由代码实现决定），只能修改描述与启用状态",
                    )
                url = old[2]  # 保持原相对路径，不做 clean_url 改写
            elif not url.startswith(("http://", "https://")):
                conn.close()
                raise HTTPException(status_code=400, detail="URL 必须以 http:// 或 https:// 开头")
            run_sql(conn,
                "UPDATE tools SET name=%s,description=%s,method=%s,url=%s,headers=%s,body=%s,enabled=%s "
                "WHERE id=%s",
                (name, req.description, method, url, req.headers, req.body,
                 1 if req.enabled else 0, tool_id),
            )
            new_id = tool_id
        conn.commit()
    except IntegrityError:
        conn.close()
        raise HTTPException(status_code=400, detail=f"工具名称「{name}」已存在")
    conn.close()
    return new_id


@app.post("/api/tools")
def create_tool(req: ToolSave):
    tid = _tool_write(req)
    conn = db()
    r = run_sql(conn,
        "SELECT id,name,description,method,url,headers,body,enabled,created_at,builtin "
        "FROM tools WHERE id=%s", (tid,)).fetchone()
    conn.close()
    return tool_row(r)


@app.get("/api/tools")
def list_tools(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    name: str = "",
):
    conn = db()
    where, params = "", []
    if name:
        where = "WHERE name LIKE %s"
        params.append(f"%{name}%")
    total = run_sql(conn, f"SELECT COUNT(*) FROM tools {where}", params).fetchone()[0]
    rows = run_sql(conn,
        f"SELECT id,name,description,method,url,headers,body,enabled,created_at,builtin "
        f"FROM tools {where} ORDER BY builtin DESC, id DESC LIMIT %s OFFSET %s",
        params + [page_size, (page - 1) * page_size],
    ).fetchall()
    conn.close()
    total_pages = (total + page_size - 1) // page_size if total else 0
    return {"page": page, "page_size": page_size, "total": total,
            "total_pages": total_pages, "items": [tool_row(r) for r in rows]}


@app.get("/api/tools/{tool_id}")
def get_tool(tool_id: int):
    conn = db()
    r = run_sql(conn,
        "SELECT id,name,description,method,url,headers,body,enabled,created_at,builtin "
        "FROM tools WHERE id=%s", (tool_id,)).fetchone()
    conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="tool 不存在")
    return tool_row(r)


@app.patch("/api/tools/{tool_id}")
def update_tool(tool_id: int, req: ToolSave):
    _tool_write(req, tool_id)
    return get_tool(tool_id)


@app.delete("/api/tools/{tool_id}")
def delete_tool(tool_id: int):
    conn = db()
    if run_sql(conn, "SELECT 1 FROM tools WHERE id=%s AND builtin=1", (tool_id,)).fetchone():
        conn.close()
        raise HTTPException(
            status_code=400,
            detail="内置接口不可删除（由代码实现提供）；如需下线请用「编辑」改为禁用",
        )
    r = run_sql(conn, "DELETE FROM tools WHERE id=%s", (tool_id,))
    conn.commit()
    conn.close()
    if r.rowcount == 0:
        raise HTTPException(status_code=404, detail="tool 不存在")
    return {"ok": True}


class ToolTest(BaseModel):
    """测试执行：可用临时参数覆盖注册时的 url / body。"""
    url: str | None = None
    body: str | None = None


def run_tool(method, url, headers_str, body_str, timeout=10):
    headers = {}
    if (headers_str or "").strip():
        headers = json.loads(headers_str)
    data = None
    if method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
        data = (body_str or "").encode("utf-8") or None
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(6000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(6000).decode("utf-8", "replace")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"请求失败: {e}")


@app.post("/api/tools/{tool_id}/test")
def test_tool(tool_id: int, req: ToolTest = ToolTest()):
    t = get_tool(tool_id)
    if not t["enabled"]:
        raise HTTPException(status_code=400, detail="该工具已被禁用，请先在编辑中启用")
    status, text = run_tool(
        t["method"], req.url or t["url"], t["headers"],
        req.body if req.body is not None else t["body"],
    )
    return {"status": status, "body": text}


# ----------------------------------------------------------------------------
# 远程工具调用（token 鉴权版）：原 mcp_kb 的 tool_list / tool_call 已迁移至此
# 通过 FastAPI 暴露；token_grants 在此处执法（默认拒绝，须管理员在后台授权）。
# ----------------------------------------------------------------------------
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


def validate_token(token: str) -> str:
    """只返回 user_id（便捷封装）。"""
    return auth_token(token)["user_id"]


@app.get("/api/remote-token-info")
def remote_token_info(token: str = Query(..., description="61 位 token")):
    """MCP 网关 initialize 用：返回该 token 的归属信息（user_id + 备注里的孩子名称）。
    已加入中间件免会话白名单（token 自身鉴权），供 mcp_http.py 注入称呼指令。"""
    who = auth_token(token)
    return {"user_id": who["user_id"], "note": who.get("note", "")}


@app.get("/api/remote-tools/available")
def tools_available(token: str = Query(..., description="61 位 token")):
    """列出该 token 可用（已启用 且 已授权）的远程工具。等价于原 MCP 的 tool_list。"""
    validate_token(token)
    conn = db()
    rows = run_sql(conn,
        "SELECT t.id, t.name, t.description, t.method, t.url FROM tools t "
        "WHERE t.enabled=1 AND t.name IN "
        "(SELECT interface FROM token_grants WHERE token=%s) ORDER BY t.id",
        (token,),
    ).fetchall()
    conn.close()
    return {
        "tools": [
            {"id": r[0], "name": r[1], "description": r[2] or "",
             "method": r[3], "url": r[4]}
            for r in rows
        ],
        "note": "只列出「已启用 且 管理员已授权」的工具；需要新增授权请联系管理员",
    }

class ToolCallReq(BaseModel):
    """MCP tool_call 的请求体：name + arguments（token 决定归属与授权范围）。"""
    token: str
    name: str
    arguments: dict = {}
    url: str | None = None      # 远程工具：可选，临时覆盖 URL
    body: str | None = None     # 远程工具：可选，临时覆盖请求体


@app.post("/api/remote-tools/call")
def tools_call(req: ToolCallReq):
    """执行任意工具（MCP tool_call 的落点）：
    - 内置业务接口（source=interface）：转发给 interface.py，
      由其实施「token 有效 + 接口启用 + 已授权」门禁；
    - 远程 HTTP 工具：按注册配置直连调用，token_grants 在此执法。"""
    uid = validate_token(req.token)
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name 不能为空")
    conn = db()
    t = run_sql(conn,
        "SELECT name, method, url, headers, body, enabled, builtin, source "
        "FROM tools WHERE name=%s",
        (name,),
    ).fetchone()
    conn.close()
    if not t:
        raise HTTPException(
            status_code=404,
            detail=f"工具「{name}」不存在（注册入口：管理后台 Tools 管理）",
        )
    if not t[5]:
        raise HTTPException(status_code=400, detail=f"工具「{name}」已被管理员禁用")

    if t[6]:  # 内置接口：用户信息业务，全部在 interface.py 里实现
        if t[7] != "interface":
            raise HTTPException(status_code=400,
                                detail=f"「{name}」为本文件本地内置接口，无转发目标")
        args = req.arguments if isinstance(req.arguments, dict) else {}
        payload = dict(args)
        payload["token"] = req.token
        url = t[2] if (t[2] or "").startswith("http") else interface_base() + (t[2] or "")
        status, obj = call_local_json(url, payload)
        if status >= 400:
            detail = obj.get("detail") if isinstance(obj, dict) else str(obj)
            raise HTTPException(
                status_code=status if status in (400, 401, 403, 404) else 502,
                detail=detail,
            )
        return obj

    conn = db()
    granted = run_sql(conn,
        "SELECT 1 FROM token_grants WHERE token=%s AND interface=%s",
        (req.token, name),
    ).fetchone()
    conn.close()
    if not granted:
        raise HTTPException(
            status_code=403,
            detail=f"接口「{name}」未授权（默认全部拒绝），请联系管理员在后台「用户管理 → 授权」勾选",
        )
    url = (req.url or t[2] or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="该工具没有配置 URL")
    method = (t[1] or "GET").upper()
    status, text = run_tool(
        method, url, t[3],
        req.body if req.body is not None else t[4],
    )
    # 远程 HTTP 工具在此记日志（内置 kb 工具由 interface.py 记，避免重复）
    _log_call(uid, name, ok=200 <= status < 400)
    return {"tool": name, "method": method, "url": url, "status": status, "body": text}


def _log_call(user_id, tool, ok=True):
    """记一条远程工具调用日志；日志失败绝不影响业务主流程。
    call_logs 表在 init_db 创建；interface.py 侧也有同样的幂等建表兜底。"""
    try:
        conn = db()
        run_sql(conn,
            "INSERT INTO call_logs(user_id, tool, ok) VALUES(%s,%s,%s)",
            (str(user_id), tool, 1 if ok else 0))
        conn.commit()
        conn.close()
    except Exception:
        pass


@app.get("/api/call-logs")
def list_call_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    user_id: str = "",
):
    """操作日志分页查询（后台「操作日志」弹窗）。按时间倒序，可按 UserId 过滤。"""
    conn = db()
    wheres, params = [], []
    if user_id:
        wheres.append("l.user_id = %s")
        params.append(user_id)
    where = ("WHERE " + " AND ".join(wheres)) if wheres else ""
    total = run_sql(conn,
        f"SELECT COUNT(*) FROM call_logs l {where}", params).fetchone()[0]
    rows = run_sql(conn,
        f"SELECT l.id, l.user_id, l.tool, l.ok, l.created_at, "
        f"(SELECT note FROM tokens WHERE user_id = l.user_id "
        f" ORDER BY created_at DESC LIMIT 1) AS note "
        f"FROM call_logs l {where} "
        f"ORDER BY l.id DESC LIMIT %s OFFSET %s",
        params + [page_size, (page - 1) * page_size]).fetchall()
    conn.close()
    return {
        "total": int(total),
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (int(total) + page_size - 1) // page_size),
        "items": [
            {"id": r[0], "user_id": r[1], "tool": r[2], "ok": bool(r[3]),
             "created_at": str(r[4]), "note": r[5] or ""}
            for r in rows
        ],
    }



# ============================================================================
# 用户信息业务接口（/api/kb/*）已迁至 interface.py（独立服务、独立端口）
# 本文件只负责三件事：
#   1) 后台管理（登录 / 用户 / 授权 / Tools / Prompts / 素材）
#   2) 给 MCP 提供 tools_list（GET /api/remote-tools/catalog）
#   3) tool_call 分发（内置接口转发给 interface.py，远程工具直连）
# ============================================================================
def interface_base():
    """interface.py 服务地址：环境变量优先，其次 interface_port.txt，最后默认 8001。"""
    base = (os.environ.get("INTERFACE_BASE") or "").strip()
    if base:
        return base.rstrip("/")
    port = "8001"
    # 代码按业务分目录后，本机同跑两个服务时端口文件落在 ../interface/ 下
    for _cand in (os.path.join(BASE_DIR, "interface_port.txt"),
                  os.path.join(BASE_DIR, os.pardir, "interface", "interface_port.txt")):
        try:
            with open(_cand, "r", encoding="utf-8") as f:
                p = f.read().strip()
            if p.isdigit():
                port = p
                break
        except OSError:
            continue
    return "http://127.0.0.1:" + port


# 调用本机另一个服务：强制直连，绕过系统 HTTP_PROXY（否则 127.0.0.1 会被代理劫持）
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call_local_json(url, payload, timeout=30):
    """POST JSON 到本机业务服务，返回 (status, dict)。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with _LOCAL_OPENER.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"detail": raw}
    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail=f"业务服务不可达（请确认 interface.py 已启动）: {e}",
        )


def call_local_get(url, timeout=10):
    """GET 本机业务服务，返回 (status, dict)。"""
    req = urllib.request.Request(url, method="GET")
    try:
        with _LOCAL_OPENER.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"detail": raw}
    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail=f"业务服务不可达（请确认 interface.py 已启动）: {e}",
        )

# ----------------------------------------------------------------------------
# MCP 提示词（唯一真源）：注册进 prompts 表（builtin=1），后台 Prompts 管理可编辑，
# MCP（mcp_kb.py）经 GET /api/mcp-prompts 实时拉取，改完即生效、无需重启 MCP。
# ----------------------------------------------------------------------------
MCP_PROMPT_NAME = "study_kb_assistant"
MCP_PROMPT_DESC = "把对话转为「孩子学习记录助手」：用 tool_list 发现操作、用 tool_call 执行知识库读写与外部工具。"
MCP_PROMPT_TEMPLATE = (
    "你是孩子的学习记录助手。本 MCP 只提供两个通用工具：tool_list 与 tool_call。\n"
    "工作方式：\n"
    "1) 先调 tool_list(token) 查看可用操作与参数说明；\n"
    "2) 再调 tool_call(token, name, arguments) 执行，例如：\n"
    "   - 新增：name=\"kb_add\", arguments={\"title\":..., \"content\":..., \"kind\":\"auto\"}\n"
    "   - 检索：name=\"kb_search\", arguments={\"query\":\"分数 通分\"}\n"
    "   - 读全文：name=\"kb_get\", arguments={\"id\":123}\n"
    "   - 改判/标记：name=\"kb_update\", arguments={\"id\":123, \"kind\":\"mistake\"} 或 {\"id\":123,\"mastered\":true}\n"
    "   - 删除：name=\"kb_delete\", arguments={\"id\":123}\n"
    "   - 统计：name=\"kb_stats\", arguments={}\n"
    "   - 只判别不落库：name=\"kb_classify\", arguments={\"title\":..., \"content\":...}\n"
    "数据按 token 隔离，只能读写该 token 对应孩子的条目。\n"
    "分类规则：\n"
    "1) 孩子明确说「这是错题 / 我错了 / 订正」→ kb_add 时 kind=\"mistake\"，尽量补 answer 与 analysis；\n"
    "2) 孩子说「记个笔记 / 知识点 / 帮我总结」→ kind=\"knowledge\"；\n"
    "3) 不明确时先 kb_classify 看 confidence；ambiguous=true 或 confidence<0.5 时先用一句话跟孩子确认；\n"
    "4) 判错不要删了重建，用 kb_update 传 kind 改判，便于统计自动判别准确率。\n"
    "复习：kb_search(arguments={\"only_unmastered\":true,\"kind\":\"mistake\"})；答对后 kb_update(mastered=true)。\n"
    "写库前先 kb_add（重复内容会自动去重）；回答时告诉孩子存到了知识库还是错题库。"
)

@app.get("/api/remote-tools/catalog")
def tools_catalog(token: str = Query(..., description="61 位 token")):
    """MCP tool_list 的数据源（本文件核心职责之一）：
    - builtin：interface.py 注册的用户信息业务接口（按后台启停过滤，附参数说明）
    - remote ：该 token 已授权且启用的远程 HTTP 工具"""
    validate_token(token)
    conn = db()
    brows = run_sql(conn,
        "SELECT name, description, args_hint, method, url FROM tools "
        "WHERE builtin=1 AND enabled=1 ORDER BY id").fetchall()
    rows = run_sql(conn,
        "SELECT t.id, t.name, t.description, t.method, t.url FROM tools t "
        "WHERE t.enabled=1 AND t.builtin=0 AND t.name IN "
        "(SELECT interface FROM token_grants WHERE token=%s) ORDER BY t.id",
        (token,)).fetchall()
    conn.close()
    return {
        "builtin": [
            {"name": b[0], "description": b[1] or "", "arguments": b[2] or "",
             "method": b[3], "url": b[4]}
            for b in brows
        ],
        "remote": [
            {"id": r[0], "name": r[1], "description": r[2] or "",
             "method": r[3], "url": r[4]}
            for r in rows
        ],
        "note": "用 tool_call(name, arguments) 执行；内置接口由 interface.py 提供，"
                "远程工具为管理员在后台注册的 HTTP 接口。",
    }

# ----------------------------------------------------------------------------
# 接口验证：结构检查（注册 / 启用 / 服务可达）+ 样例真实调用
#   内置接口跑在 interface.py 里，这里通过 HTTP 真调业务服务（附返回内容）；
#   写链路 kb_add→kb_get→kb_update→kb_delete 用临时条目，最后自动删除。
# ----------------------------------------------------------------------------
@app.post("/api/tools/{tool_id}/verify")
def verify_tool(tool_id: int):
    """验证接口：
    - 内置业务接口（source=interface）：「已注册 / 启用 / 业务服务可达」+ HTTP 真实调用；
    - 远程工具：真实 HTTP 调用（等价于列表里的「测试」）。"""
    t = get_tool(tool_id)
    checks = []
    RESP_LIMIT = 2000  # 单项返回内容截断长度，防止超大响应撑爆页面

    def fmt_resp(v):
        if v is None:
            return None
        try:
            s = json.dumps(v, ensure_ascii=False, indent=2)
        except Exception:
            s = str(v)
        return s[:RESP_LIMIT]

    def add_check(name, ok, detail="", response=None):
        item = {"name": name, "ok": bool(ok), "detail": str(detail)}
        r = fmt_resp(response)
        if r is not None:
            item["response"] = r
        checks.append(item)

    def done(kind="builtin", summary=None):
        ok = all(c["ok"] for c in checks)
        return {"kind": kind, "ok": ok, "checks": checks,
                "summary": summary or ("验证通过" if ok else "存在未通过项")}

    if not t.get("builtin"):  # 远程工具：真实 HTTP 调用
        status, text = run_tool(t["method"], t["url"], t["headers"], t["body"])
        add_check("HTTP 调用", 200 <= status < 400, f"HTTP {status}",
                  response=text[:RESP_LIMIT])
        return {"kind": "remote", "ok": all(c["ok"] for c in checks),
                "checks": checks, "summary": f"HTTP {status}", "body": text[:600]}

    # 内置接口：由 interface.py（用户信息业务服务）提供
    conn = db()
    src = run_sql(conn, "SELECT source FROM tools WHERE id=%s", (tool_id,)).fetchone()
    conn.close()
    source = (src[0] if src else "") or "local"
    add_check("接口已注册", True, t["url"])
    add_check("启用状态", t["enabled"], "已启用" if t["enabled"] else "已被禁用（后台可改）")
    if source != "interface":
        add_check("来源识别", False, f"未知来源：{source}")
        return done(summary="来源未知")

    base = interface_base()
    try:
        st, health = call_local_get(base + "/health")
        alive = st == 200 and bool(health.get("ok"))
        add_check("业务服务可达", alive, f"{base}/health -> HTTP {st}", response=health)
    except HTTPException as e:
        add_check("业务服务可达", False, str(e.detail)[:150])
        alive = False
    if not (t["enabled"] and alive):
        return done(summary="结构验证未全部通过")

    # 取一个可用 token 供真实调用（无则跳过并注明，不影响结构验证结论）
    conn = db()
    row = run_sql(conn,
        "SELECT token FROM tokens WHERE status='active' ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    tok = row[0] if row else None

    url = t["url"] if (t["url"] or "").startswith("http") else base + (t["url"] or "")
    kb_base = url.split("/api/kb/")[0] + "/api/kb/"
    name = t["name"]

    def post(path, payload):
        return call_local_json(kb_base + path, payload)

    if name == "kb_classify":  # 只判别不落库；门禁仍要求 token
        if not tok:
            add_check("真实调用", True, "无可用 token，已跳过（结构验证通过）")
        else:
            st, v = post("classify", {
                "token": tok,
                "title": "数学 第3题 分数通分",
                "content": "正确答案：2/3 我的答案：1/3 解析：先通分",
            })
            ok_call = st == 200
            add_check("真实调用", ok_call,
                      f"判别={v.get('kind')} 置信度={v.get('confidence')}" if ok_call else str(v)[:120],
                      response=v)
    elif name in ("kb_stats", "kb_list", "kb_search"):
        if not tok:
            add_check("真实调用", True, "无可用 token，已跳过（结构验证通过）")
        else:
            payload = {"token": tok}
            if name == "kb_list":
                payload["limit"] = 1
            if name == "kb_search":
                payload["query"] = "验证"
            st, r = post(name.split("_", 1)[1], payload)
            ok_call = st == 200
            if not ok_call:
                extra = str(r)[:120]
            elif name == "kb_stats":
                extra = f"total={r.get('total')}"
            elif name == "kb_list":
                extra = f"返回={len(r.get('items', []))} 条"
            else:
                extra = f"命中={r.get('total_hit')}"
            add_check("真实调用", ok_call, extra, response=r)
    else:  # 写链路：add → get → update → delete，临时条目自动清理
        if not tok:
            add_check("写链路调用", True, "无可用 token，已跳过（结构验证通过）")
        else:
            st, d = post("add", {"token": tok, "title": f"__verify__ 接口验证 {now_iso()}",
                                 "content": "接口验证临时条目，验证后自动删除。",
                                 "kind": "knowledge"})
            eid = d.get("id") if st == 200 else None
            add_check("写链路 kb_add", st == 200 and bool(eid),
                      f"id={eid}（临时，验证后自动删除）", response=d)
            if eid:
                st2, g = post("get", {"token": tok, "id": eid})
                add_check("写链路 kb_get", st2 == 200 and g.get("id") == eid, response=g)
                st3, u = post("update", {"token": tok, "id": eid, "mastered": True})
                add_check("写链路 kb_update", st3 == 200 and u.get("mastered") is True,
                          response=u)
                st4, dl = post("delete", {"token": tok, "id": eid})
                add_check("写链路 kb_delete（清理）", st4 == 200 and bool(dl.get("ok")),
                          response=dl)

    return done()


# ----------------------------------------------------------------------------
# 管理：Prompts 注册（模板 + 变量渲染）
# ----------------------------------------------------------------------------
def prompt_row(r):
    return {"id": r[0], "name": r[1], "description": r[2],
            "template": r[3], "created_at": r[4],
            "builtin": bool(r[5]) if len(r) > 5 else False,
            "expose": bool(r[6]) if len(r) > 6 else False,
            # MCP 实际能否看到：内置项始终可见，其余看 expose 开关
            "mcp_visible": bool((len(r) > 5 and r[5]) or (len(r) > 6 and r[6]))}


class PromptSave(BaseModel):
    name: str
    description: str = ""
    template: str
    # 「暴露给 MCP」：POST 不传 = 不暴露；PATCH 不传(None) = 保持原值，
    # 这样老客户端只改模板时不会把暴露状态冲掉。
    expose: Optional[bool] = None


@app.post("/api/prompts")
def create_prompt(req: PromptSave):
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Prompt 名称不能为空")
    if not (req.template or "").strip():
        raise HTTPException(status_code=400, detail="模板内容不能为空")
    conn = db()
    try:
        cur = run_sql(conn, 
            "INSERT INTO prompts(name,description,template,created_at,expose) VALUES(%s,%s,%s,%s,%s)",
            (name, req.description, req.template, now_iso(), 1 if req.expose else 0),
        )
        conn.commit()
    except IntegrityError:
        conn.close()
        raise HTTPException(status_code=400, detail=f"Prompt 名称「{name}」已存在")
    new_id = cur.lastrowid
    conn.close()
    return get_prompt(new_id)


@app.get("/api/prompts")
def list_prompts(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    name: str = "",
):
    conn = db()
    where, params = "", []
    if name:
        where = "WHERE name LIKE %s"
        params.append(f"%{name}%")
    total = run_sql(conn, f"SELECT COUNT(*) FROM prompts {where}", params).fetchone()[0]
    rows = run_sql(conn,
        f"SELECT id,name,description,template,created_at,builtin,expose FROM prompts {where} "
        f"ORDER BY builtin DESC, id DESC LIMIT %s OFFSET %s",
        params + [page_size, (page - 1) * page_size],
    ).fetchall()
    conn.close()
    total_pages = (total + page_size - 1) // page_size if total else 0
    return {"page": page, "page_size": page_size, "total": total,
            "total_pages": total_pages, "items": [prompt_row(r) for r in rows]}


@app.get("/api/prompts/{prompt_id}")
def get_prompt(prompt_id: int):
    conn = db()
    r = run_sql(conn,
        "SELECT id,name,description,template,created_at,builtin,expose FROM prompts WHERE id=%s",
        (prompt_id,)).fetchone()
    conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="prompt 不存在")
    return prompt_row(r)


@app.patch("/api/prompts/{prompt_id}")
def update_prompt(prompt_id: int, req: PromptSave):
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Prompt 名称不能为空")
    if not (req.template or "").strip():
        raise HTTPException(status_code=400, detail="模板内容不能为空")
    conn = db()
    old = run_sql(conn,
        "SELECT name, builtin FROM prompts WHERE id=%s", (prompt_id,)
    ).fetchone()
    if not old:
        conn.close()
        raise HTTPException(status_code=404, detail="prompt 不存在")
    if old[1] and name != old[0]:
        conn.close()
        raise HTTPException(
            status_code=400,
            detail="内置提示词不可改名（MCP 按名称拉取），模板与描述可以修改",
        )
    try:
        if req.expose is None:
            # 老客户端没传 expose：保持原值，避免编辑模板时把 MCP 暴露状态冲掉
            run_sql(conn,
                "UPDATE prompts SET name=%s,description=%s,template=%s WHERE id=%s",
                (name, req.description, req.template, prompt_id),
            )
        else:
            run_sql(conn,
                "UPDATE prompts SET name=%s,description=%s,template=%s,expose=%s WHERE id=%s",
                (name, req.description, req.template, 1 if req.expose else 0, prompt_id),
            )
        conn.commit()
    except IntegrityError:
        conn.close()
        raise HTTPException(status_code=400, detail=f"Prompt 名称「{name}」已存在")
    conn.close()
    return get_prompt(prompt_id)


@app.delete("/api/prompts/{prompt_id}")
def delete_prompt(prompt_id: int):
    conn = db()
    if run_sql(conn, "SELECT 1 FROM prompts WHERE id=%s AND builtin=1", (prompt_id,)).fetchone():
        conn.close()
        raise HTTPException(
            status_code=400,
            detail="内置提示词不可删除（MCP prompts 依赖它）；如需调整请直接编辑模板",
        )
    r = run_sql(conn, "DELETE FROM prompts WHERE id=%s", (prompt_id,))
    conn.commit()
    conn.close()
    if r.rowcount == 0:
        raise HTTPException(status_code=404, detail="prompt 不存在")
    return {"ok": True}


@app.get("/api/mcp-prompts")
def mcp_prompts():
    """MCP 提示词注册表（只读）：mcp_kb.py 的 prompts/list、prompts/get 从这里实时拉取。
    可见条件：builtin=1（代码注册的内置项）或 expose=1（后台勾了「暴露给 MCP」）。
    只暴露模板文本（非敏感指令），已在中间件免会话白名单中。"""
    conn = db()
    rows = run_sql(conn,
        "SELECT name, description, template FROM prompts "
        "WHERE builtin=1 OR expose=1 ORDER BY id"
    ).fetchall()
    conn.close()
    return {"prompts": [
        {"name": r[0], "description": r[1] or "", "template": r[2] or ""}
        for r in rows
    ]}


class PromptRender(BaseModel):
    vars: dict = {}


@app.post("/api/prompts/{prompt_id}/render")
def render_prompt(prompt_id: int, req: PromptRender):
    """把 {{变量}} 替换为传入值，返回渲染结果与模板中检测到的变量列表。"""
    p = get_prompt(prompt_id)
    variables = sorted(set(re.findall(r"\{\{\s*(\w+)\s*\}\}", p["template"])))
    missing = [v for v in variables if v not in req.vars]
    out = re.sub(
        r"\{\{\s*(\w+)\s*\}\}",
        lambda m: str(req.vars.get(m.group(1), f"{{{{{m.group(1)}}}}}")),
        p["template"],
    )
    return {"rendered": out, "variables": variables, "missing": missing}


# ----------------------------------------------------------------------------
# 管理：知识库（后台视角 = 看/改所有孩子的条目；AI 侧仍是 kb_* 工具）
# 表 kb_entries 由 interface.py 维护，这里直连同一库读取
# ----------------------------------------------------------------------------
KB_LIST_FIELDS = (
    "k.id,k.user_id,"
    "(SELECT t.note FROM tokens t WHERE t.user_id=k.user_id ORDER BY t.id DESC LIMIT 1),"
    "k.kind,k.title,k.subject,k.tags,k.mastered,k.created_at,k.updated_at,"
    "CHAR_LENGTH(COALESCE(k.content,'')),k.kind_source,k.confidence"
)


def kb_admin_row(r):
    return {
        "id": r[0], "user_id": r[1], "child": r[2] or "",
        "kind": r[3] or "", "title": r[4] or "", "subject": r[5] or "",
        "tags": r[6] or "", "mastered": 1 if r[7] else 0,
        "created_at": r[8], "updated_at": r[9],
        "content_len": int(r[10] or 0), "kind_source": r[11] or "",
        "confidence": r[12],
    }


class KbAdminEdit(BaseModel):
    """只更新显式传过来的字段（None = 不动），所以后台可以清空某个字段。"""
    title: Optional[str] = None
    content: Optional[str] = None
    kind: Optional[str] = None
    subject: Optional[str] = None
    tags: Optional[str] = None
    answer: Optional[str] = None
    analysis: Optional[str] = None
    mastered: Optional[int] = None


@app.get("/api/kbadmin/children")
def kb_admin_children():
    """下拉用：每个孩子（token 备注）+ 其条目数。"""
    conn = db()
    rows = run_sql(conn,
        "SELECT t.user_id, COALESCE(t.note,''), "
        "(SELECT COUNT(*) FROM kb_entries k WHERE k.user_id=t.user_id) "
        "FROM tokens t WHERE t.status='active' ORDER BY t.id DESC").fetchall()
    conn.close()
    seen, out = set(), []
    for r in rows:
        if r[0] in seen:
            continue
        seen.add(r[0])
        out.append({"user_id": r[0], "note": r[1], "count": int(r[2] or 0)})
    return {"items": out}


@app.get("/api/kbadmin/summary")
def kb_admin_summary(user_id: str = ""):
    """统计卡片：总量 / 知识点 / 错题 / 未掌握（再细分两个库各自的掌握情况）。"""
    conn = db()
    where, params = "", []
    if user_id:
        where, params = " WHERE user_id=%s", [user_id]
    r = run_sql(conn,
        "SELECT COUNT(*), "
        "SUM(kind='knowledge'), SUM(kind='mistake'), SUM(mastered=0), "
        "SUM(kind='knowledge' AND mastered=1), SUM(kind='knowledge' AND mastered=0), "
        "SUM(kind='mistake' AND mastered=1), SUM(kind='mistake' AND mastered=0), "
        "COUNT(DISTINCT NULLIF(subject,'')) "
        f"FROM kb_entries{where}", params).fetchone()
    conn.close()
    return {
        "total": int(r[0] or 0),
        "knowledge": int(r[1] or 0),
        "mistake": int(r[2] or 0),
        "unmastered": int(r[3] or 0),
        # 知识库：已掌握 / 未掌握
        "knowledge_mastered": int(r[4] or 0),
        "knowledge_unmastered": int(r[5] or 0),
        # 错题库：已攻克 / 待攻克
        "mistake_mastered": int(r[6] or 0),
        "mistake_unmastered": int(r[7] or 0),
        "subjects": int(r[8] or 0),
    }


@app.get("/api/kbadmin/subjects")
def kb_admin_subjects(kind: str = "", user_id: str = ""):
    """筛选下拉用：当前库里出现过的学科 + 条数。"""
    wheres, params = ["subject IS NOT NULL", "subject<>''"], []
    if kind in ("knowledge", "mistake"):
        wheres.append("kind=%s")
        params.append(kind)
    if user_id:
        wheres.append("user_id=%s")
        params.append(user_id)
    conn = db()
    try:
        rows = run_sql(conn,
            "SELECT subject, COUNT(*) FROM kb_entries WHERE " + " AND ".join(wheres) +
            " GROUP BY subject ORDER BY COUNT(*) DESC", params).fetchall()
    except Exception:
        rows = []
    conn.close()
    return {"items": [{"subject": r[0], "count": int(r[1])} for r in rows]}


@app.get("/api/kbadmin/entries")
def kb_admin_list(
    q: str = Query("", description="关键词：标题/正文/标签/答案/解析"),
    user_id: str = Query("", description="按孩子过滤"),
    kind: str = Query("", description="knowledge | mistake"),
    subject: str = "",
    mastered: str = Query("", description="1=已掌握 0=未掌握"),
    order: str = Query("", description="weak=未掌握优先"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    wheres, params = [], []
    if user_id:
        wheres.append("k.user_id=%s")
        params.append(user_id)
    if kind in ("knowledge", "mistake"):
        wheres.append("k.kind=%s")
        params.append(kind)
    if subject:
        wheres.append("k.subject LIKE %s")
        params.append(f"%{subject}%")
    if mastered in ("0", "1"):
        wheres.append("k.mastered=%s")
        params.append(int(mastered))
    for t in [x for x in q.split() if x][:6]:
        wheres.append("(k.title LIKE %s OR k.content LIKE %s OR k.tags LIKE %s "
                      "OR k.answer LIKE %s OR k.analysis LIKE %s)")
        params += [f"%{t}%"] * 5
    where = ("WHERE " + " AND ".join(wheres)) if wheres else ""

    conn = db()
    try:
        total = run_sql(conn, f"SELECT COUNT(*) FROM kb_entries k {where}", params).fetchone()[0]
        # 错题库默认「还没攻克的排前面」，方便家长一眼看到要盯哪些
        order_by = "k.mastered ASC, k.id DESC" if order == "weak" else "k.id DESC"
        rows = run_sql(conn,
            f"SELECT {KB_LIST_FIELDS} FROM kb_entries k {where} "
            f"ORDER BY {order_by} LIMIT %s OFFSET %s",
            params + [page_size, (page - 1) * page_size]).fetchall()
    except Exception as e:
        conn.close()
        # 库里还没有 kb_entries（没任何孩子记过错题）时，页面照样要能打开
        return {"page": page, "page_size": page_size, "total": 0,
                "total_pages": 0, "items": [], "notice": f"知识库表暂不可读：{e}"}
    conn.close()
    return {
        "page": page, "page_size": page_size, "total": total,
        "total_pages": (total + page_size - 1) // page_size if total else 0,
        "items": [kb_admin_row(r) for r in rows],
    }


@app.get("/api/kbadmin/entries/{entry_id}")
def kb_admin_get(entry_id: int):
    conn = db()
    r = run_sql(conn,
        "SELECT k.id,k.user_id,"
        "(SELECT t.note FROM tokens t WHERE t.user_id=k.user_id ORDER BY t.id DESC LIMIT 1),"
        "k.kind,k.title,k.subject,k.tags,k.mastered,k.created_at,k.updated_at,"
        "k.content,k.answer,k.analysis,k.kind_source,k.confidence "
        "FROM kb_entries k WHERE k.id=%s", (entry_id,)).fetchone()
    conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="条目不存在")
    content = r[10] or ""
    return {
        "id": r[0], "user_id": r[1], "child": r[2] or "",
        "kind": r[3] or "", "title": r[4] or "", "subject": r[5] or "",
        "tags": r[6] or "", "mastered": 1 if r[7] else 0,
        "created_at": r[8], "updated_at": r[9],
        "content": content, "answer": r[11] or "", "analysis": r[12] or "",
        "content_len": len(content),
        "kind_source": r[13] or "", "confidence": r[14],
    }


class KbAdminNew(BaseModel):
    """后台手动新增一条知识/错题（家长填充教材、录错题用）。"""
    user_id: str = ""
    token: str = ""
    kind: str = "knowledge"
    title: str
    content: str = ""
    answer: str = ""
    analysis: str = ""
    subject: str = ""
    tags: str = ""
    mastered: int = 0


class KbImportItem(BaseModel):
    title: str
    content: str = ""
    answer: str = ""
    analysis: str = ""
    subject: str = ""
    tags: str = ""


class KbImportAIReq(BaseModel):
    text: str
    subject: str = ""
    max_items: int = 20


class KbImportBulkReq(BaseModel):
    user_id: str = ""
    token: str = ""
    kind: str = "knowledge"
    mastered: int = 0
    items: list[KbImportItem] = []


def resolve_owner(conn, user_id: str, token: str = ""):
    """后台只让孩子选人，token 这里反查（一个 user_id 只有一个有效 token）。"""
    user_id = (user_id or "").strip()
    token = (token or "").strip()
    if user_id and not token:
        row = run_sql(conn,
            "SELECT token FROM tokens WHERE user_id=%s AND status='active' "
            "ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
        token = row[0] if row else ""
    if token and not user_id:
        row = run_sql(conn, "SELECT user_id FROM tokens WHERE token=%s LIMIT 1", (token,)).fetchone()
        user_id = row[0] if row else ""
    return user_id, token


@app.post("/api/kbadmin/entries")
def kb_admin_create(req: KbAdminNew):
    """新增条目：token 归属按 user_id 反查（后台不让孩子手输 token）。"""
    title = (req.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="标题不能为空")
    kind = req.kind if req.kind in ("knowledge", "mistake") else "knowledge"

    conn = db()
    user_id, token = resolve_owner(conn, req.user_id, req.token)
    if not user_id or not token:
        conn.close()
        raise HTTPException(status_code=400, detail="要先选一个孩子（该孩子得已有可用 token）")

    ts = now_iso()
    try:
        cur = run_sql(conn,
            "INSERT INTO kb_entries (user_id,token,kind,title,content,answer,analysis,"
            "subject,tags,mastered,kind_source,confidence,created_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'manual',1,%s,%s)",
            (user_id, token, kind, title, req.content or "", req.answer or "",
             req.analysis or "", (req.subject or "").strip(), (req.tags or "").strip(),
             1 if req.mastered else 0, ts, ts))
        conn.commit()
        new_id = cur.lastrowid
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"写入失败：{e}"[:200])
    conn.close()
    return {"ok": True, "id": new_id}


SPLIT_SYSTEM = """你是小学教材整理助手。用户会给你一段教材/讲义原文，请把它拆成一条条可以单独讲授和练习的知识点。

要求：
1. 每条只讲一个小知识点（例：「同分母分数相加」「be 动词 am/is/are 的用法」）
2. 字段：title（知识点名称，12 字以内，不加书名号）、content（讲解正文，200 字以内，讲清「是什么、怎么做、为什么」，带一个小例子）、answer（该知识点的核心结论/公式，一句话，没有就空串）、analysis（易错点，一句话，没有就空串）、subject（学科）、tags（2~4 个逗号分隔的标签）
3. 原文没提到的内容不要编；原文是题目就按「题目+答案+解析」拆
4. 最多拆 {n} 条，宁少不滥，重复的合并
5. **只输出 JSON 数组**，不要 Markdown 代码块，不要任何解释文字。格式：
[{"title":"...","content":"...","answer":"...","analysis":"...","subject":"...","tags":"..."}]"""


def parse_items(raw: str, subject: str, limit: int):
    """把模型输出解析成条目列表：容忍 ```json 包裹、前后废话、字段缺失。"""
    s = (raw or "").strip()
    if "[" in s and "]" in s:
        s = s[s.index("["): s.rindex("]") + 1]
    try:
        arr = json.loads(s)
    except Exception:
        return []
    if not isinstance(arr, list):
        return []
    out = []
    for it in arr[:limit]:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()[:120]
        if not title:
            continue
        out.append({
            "title": title,
            "content": str(it.get("content") or "").strip()[:4000],
            "answer": str(it.get("answer") or "").strip()[:2000],
            "analysis": str(it.get("analysis") or "").strip()[:2000],
            "subject": str(it.get("subject") or subject or "").strip()[:60],
            "tags": str(it.get("tags") or "").strip()[:200],
        })
    return out


@app.post("/api/kbadmin/import/ai")
def kb_admin_import_ai(req: KbImportAIReq):
    """把一段教材原文交给豆包，拆成结构化知识点（结果只做预览，确认后才入库）。"""
    text = (req.text or "").strip()
    if len(text) < 20:
        raise HTTPException(status_code=400, detail="文本太短了，至少贴 20 个字")
    if len(text) > 20000:
        text = text[:20000]
    n = max(1, min(int(req.max_items or 20), 40))
    msgs = [
        {"role": "system", "content": SPLIT_SYSTEM.replace("{n}", str(n))},
        {"role": "user", "content": (f"学科：{req.subject}\n" if req.subject else "") + "原文如下：\n" + text},
    ]
    try:
        raw = ark_chat(msgs)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"AI 拆解失败：{e}"[:200])
    items = parse_items(raw, req.subject, n)
    if not items:
        raise HTTPException(status_code=502, detail="AI 没拆出条目，换「规则切分」或再试一次")
    return {"items": items, "count": len(items)}


@app.post("/api/kbadmin/import/bulk")
def kb_admin_import_bulk(req: KbImportBulkReq):
    """批量入库（预览确认后的那一批）。"""
    if not req.items:
        raise HTTPException(status_code=400, detail="没有要导入的条目")
    kind = req.kind if req.kind in ("knowledge", "mistake") else "knowledge"
    conn = db()
    user_id, token = resolve_owner(conn, req.user_id, req.token)
    if not user_id or not token:
        conn.close()
        raise HTTPException(status_code=400, detail="要先选一个孩子（该孩子得已有可用 token）")
    ts = now_iso()
    rows = []
    for it in req.items[:200]:
        title = (it.title or "").strip()
        if not title:
            continue
        rows.append((user_id, token, kind, title[:512], (it.content or "")[:60000],
                     (it.answer or "")[:5000], (it.analysis or "")[:5000],
                     (it.subject or "").strip()[:64], (it.tags or "").strip()[:512],
                     1 if req.mastered else 0, ts, ts))
    if not rows:
        conn.close()
        raise HTTPException(status_code=400, detail="条目都缺标题，没法入库")
    try:
        cur = conn.cursor()
        cur.executemany(
            "INSERT INTO kb_entries (user_id,token,kind,title,content,answer,analysis,"
            "subject,tags,mastered,kind_source,confidence,created_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'import',1,%s,%s)", rows)
        conn.commit()
        inserted = cur.rowcount
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"批量入库失败：{e}"[:200])
    conn.close()
    return {"ok": True, "inserted": inserted}


@app.patch("/api/kbadmin/entries/{entry_id}")
def kb_admin_update(entry_id: int, req: KbAdminEdit):
    sets, params = [], []
    for field in ("title", "content", "kind", "subject", "tags", "answer", "analysis"):
        val = getattr(req, field)
        if val is not None:
            if field == "kind" and val not in ("knowledge", "mistake"):
                raise HTTPException(status_code=400, detail="kind 只能是 knowledge 或 mistake")
            sets.append(f"{field}=%s")
            params.append(val)
    if req.mastered is not None:
        sets.append("mastered=%s")
        params.append(1 if req.mastered else 0)
    if not sets:
        raise HTTPException(status_code=400, detail="没有要修改的字段")
    sets.append("updated_at=%s")
    params.append(now_iso())
    conn = db()
    cur = run_sql(conn, f"UPDATE kb_entries SET {', '.join(sets)} WHERE id=%s", params + [entry_id])
    conn.commit()
    changed = cur.rowcount
    conn.close()
    if not changed:
        raise HTTPException(status_code=404, detail="条目不存在")
    return {"ok": True, "id": entry_id}


@app.delete("/api/kbadmin/entries/{entry_id}")
def kb_admin_delete(entry_id: int):
    conn = db()
    cur = run_sql(conn, "DELETE FROM kb_entries WHERE id=%s", (entry_id,))
    conn.commit()
    n = cur.rowcount
    conn.close()
    if not n:
        raise HTTPException(status_code=404, detail="条目不存在")
    return {"ok": True, "id": entry_id}


# ----------------------------------------------------------------------------
# 管理：素材库（上传文件 + 网站链接）
# ----------------------------------------------------------------------------
def asset_row(r):
    return {
        "id": r[0], "type": r[1], "name": r[2], "url": r[3],
        "filename": r[4], "size": r[6], "mime": r[7], "created_at": r[8],
        "content_len": r[9], "fetch_status": r[10], "fetched_at": r[11],
    }


def human_size(n):
    n = int(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0


# ---- 素材内容抓取 / 提取（供 AI 读取的知识文本） ----
ASSET_TEXT_LIMIT = 200_000        # 单条素材正文最大保留字符数
ASSET_FETCH_BYTES = 2 * 1024 * 1024

from html.parser import HTMLParser


class _HtmlText(HTMLParser):
    """标准库 HTML -> 纯文本（跳过 script/style，块级标签转换行）。"""
    SKIP = {"script", "style", "noscript"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
             "section", "article", "table", "ul", "ol", "pre"}

    def __init__(self):
        super().__init__()
        self.parts, self._skip, self._title = [], 0, (False, "")

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag == "title":
            self._title = (True, self._title[1])
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag == "title":
            self._title = (False, self._title[1])

    def handle_data(self, data):
        if self._title[0]:
            self._title = (True, self._title[1] + data)
        elif not self._skip:
            self.parts.append(data)

    @property
    def title(self):
        return self._title[1].strip()


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8", "gbk", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


def html_to_text(raw: bytes):
    """返回 (title, text)。"""
    parser = _HtmlText()
    parser.feed(_decode_bytes(raw))
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\r\f\v\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return parser.title, text.strip()[:ASSET_TEXT_LIMIT]


def fetch_url_text(url: str):
    """抓取网页，返回 (title, text, content_type)。非网页/文本类型返回空文本。"""
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (token-svc asset fetcher)"}
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read(ASSET_FETCH_BYTES)
        ctype = (resp.headers.get("Content-Type") or "").lower()
    if ctype and not any(k in ctype for k in ("html", "text", "xml", "json")):
        return "", "", ctype
    title, text = html_to_text(raw)
    return title, text, ctype


FILE_TEXT_EXTS = {".txt", ".md", ".csv", ".json", ".log", ".xml",
                  ".py", ".js", ".html", ".htm"}


def extract_file_text(path: str, filename: str) -> str:
    """从上传文件提取文本；不支持类型返回空串。"""
    ext = os.path.splitext(filename)[1].lower()
    try:
        if ext == ".docx":
            import zipfile
            import html as _html
            with zipfile.ZipFile(path) as z:
                xml = z.read("word/document.xml").decode("utf-8", "ignore")
            xml = re.sub(r"</w:p>", "\n", xml)
            xml = re.sub(r"<[^>]+>", "", xml)
            return _html.unescape(xml).strip()[:ASSET_TEXT_LIMIT]
        if ext in FILE_TEXT_EXTS:
            with open(path, "rb") as f:
                raw = f.read(ASSET_FETCH_BYTES)
            if ext in (".html", ".htm"):
                return html_to_text(raw)[1]
            return _decode_bytes(raw).strip()[:ASSET_TEXT_LIMIT]
        return ""
    except Exception:
        return ""


def clean_url(u):
    """清洗 URL：去首尾空白与零宽字符，全角冒号/斜杠转半角，缺协议头自动补 https://。"""
    u = (u or "").strip()
    for ch in ("\u200b", "\u200c", "\u200d", "\ufeff", "\u00a0", "\u3000"):
        u = u.replace(ch, "")
    u = u.replace("\uff1a", ":").replace("\uff0f", "/")  # 全角 ： ／
    if u and "://" not in u:
        u = "https://" + u
    return u


@app.post("/api/assets/upload")
def upload_asset(file: UploadFile = File(...), name: str = Form("")):
    """上传文件到上传目录，并把元信息记入素材库。"""
    original = file.filename or "unnamed"
    ext = os.path.splitext(original)[1][:20]
    stored = secrets.token_hex(16) + ext
    dest = os.path.join(UPLOAD_DIR, stored)
    size = 0
    try:
        with open(dest, "wb") as f:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                f.write(chunk)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"保存文件失败: {e}")
    finally:
        file.file.close()

    display_name = (name or "").strip() or original
    conn = db()
    cur = run_sql(conn, 
        "INSERT INTO assets(type,name,url,filename,`stored`,size,mime,created_at) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
        ("file", display_name, f"/files/{stored}", original, stored,
         size, file.content_type or "", now_iso()),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    # 自动提取文件文本入库（支持的类型）
    try:
        fetch_asset(new_id)
    except HTTPException:
        pass
    return get_asset(new_id)


class LinkCreate(BaseModel):
    name: str = ""
    url: str


@app.post("/api/assets/link")
def add_link(req: LinkCreate):
    url = clean_url(req.url)
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="链接必须以 http:// 或 https:// 开头")
    name = (req.name or "").strip() or url
    conn = db()
    cur = run_sql(conn, 
        "INSERT INTO assets(type,name,url,filename,`stored`,size,mime,created_at) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
        ("link", name, url, "", "", 0, "", now_iso()),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    # 自动抓取网页内容入库
    try:
        fetch_asset(new_id)
    except HTTPException:
        pass
    return get_asset(new_id)


@app.get("/api/assets")
def list_assets(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    name: str = "",
    type: str = "",
):
    conn = db()
    wheres, params = [], []
    if name:
        wheres.append("(name LIKE %s OR filename LIKE %s)")
        params += [f"%{name}%", f"%{name}%"]
    if type in ("file", "link"):
        wheres.append("type = %s")
        params.append(type)
    where = ("WHERE " + " AND ".join(wheres)) if wheres else ""
    total = run_sql(conn, f"SELECT COUNT(*) FROM assets {where}", params).fetchone()[0]
    rows = run_sql(conn, 
        f"SELECT id,type,name,url,filename,`stored`,size,mime,created_at,"
        f"content_len,fetch_status,fetched_at FROM assets {where} "
        f"ORDER BY id DESC LIMIT %s OFFSET %s",
        params + [page_size, (page - 1) * page_size],
    ).fetchall()
    conn.close()
    items = []
    for r in rows:
        d = asset_row(r)
        d["size_text"] = human_size(d["size"])
        d["size"] = d["size"]
        items.append(d)
    total_pages = (total + page_size - 1) // page_size if total else 0
    return {"page": page, "page_size": page_size, "total": total,
            "total_pages": total_pages, "items": items}


@app.get("/api/assets/{asset_id}")
def get_asset(asset_id: int):
    conn = db()
    r = run_sql(conn, 
        "SELECT id,type,name,url,filename,`stored`,size,mime,created_at,"
        "content_len,fetch_status,fetched_at FROM assets WHERE id=%s",
        (asset_id,)).fetchone()
    conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="素材不存在")
    d = asset_row(r)
    d["size_text"] = human_size(d["size"])
    return d


def _save_asset_content(asset_id, content, status):
    conn = db()
    run_sql(conn, 
        "UPDATE assets SET content=%s, content_len=%s, fetch_status=%s, fetched_at=%s WHERE id=%s",
        (content, len(content), status, now_iso(), asset_id),
    )
    conn.commit()
    conn.close()


@app.post("/api/assets/{asset_id}/fetch")
def fetch_asset(asset_id: int):
    """抓取网页正文（link）或提取文件文本（file），写入 content 供 AI 读取。"""
    conn = db()
    r = run_sql(conn, 
        "SELECT type,url,`stored`,filename FROM assets WHERE id=%s", (asset_id,)
    ).fetchone()
    conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="素材不存在")
    typ, url, stored, filename = r
    try:
        if typ == "link":
            title, text, ctype = fetch_url_text(url)
            if not text:
                _save_asset_content(asset_id, "", f"failed: 内容类型 {ctype or '未知'} 非网页/文本")
                raise HTTPException(
                    status_code=400,
                    detail=f"该地址返回的内容类型（{ctype or '未知'}）不是网页/文本，无法提取正文",
                )
            if title:
                text = f"【标题】{title}\n\n" + text
        else:
            text = extract_file_text(os.path.join(UPLOAD_DIR, stored), filename)
            if not text:
                _save_asset_content(asset_id, "", "failed: 文件类型暂不支持提取")
                raise HTTPException(
                    status_code=400,
                    detail="该文件类型暂不支持提取（支持 txt/md/csv/json/html/xml/docx；PDF 请先转 docx 或 txt）",
                )
        _save_asset_content(asset_id, text, "ok")
        return {"ok": True, "content_len": len(text), "preview": text[:300]}
    except HTTPException:
        raise
    except Exception as e:
        _save_asset_content(asset_id, "", f"failed: {e}")
        raise HTTPException(status_code=400, detail=f"抓取失败: {e}")


@app.get("/api/assets/{asset_id}/content")
def asset_content(asset_id: int):
    """AI / 前端读取素材全文（content）。"""
    conn = db()
    r = run_sql(conn, 
        "SELECT content, content_len, fetch_status, fetched_at FROM assets WHERE id=%s",
        (asset_id,),
    ).fetchone()
    conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="素材不存在")
    return {
        "id": asset_id, "content": r[0], "content_len": r[1],
        "fetch_status": r[2], "fetched_at": r[3],
    }


@app.delete("/api/assets/{asset_id}")
def delete_asset(asset_id: int):
    conn = db()
    r = run_sql(conn, "SELECT `stored` FROM assets WHERE id=%s", (asset_id,)).fetchone()
    if not r:
        conn.close()
        raise HTTPException(status_code=404, detail="素材不存在")
    run_sql(conn, "DELETE FROM assets WHERE id=%s", (asset_id,))
    conn.commit()
    conn.close()
    # 同步删除磁盘文件（仅上传类型有 stored）
    if r[0]:
        p = os.path.join(UPLOAD_DIR, r[0])
        try:
            if os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass
    return {"ok": True}


# ----------------------------------------------------------------------------
# 管理员授权：按 token 给接口（tools 注册的工具 + 内置接口）授权
# 默认全部拒绝；token_grants 有记录 = 已授权（当前为记账数据，尚未有 MCP 侧执法点）。
# ----------------------------------------------------------------------------
BUILTIN_INTERFACES = [
    "verify_token",        # 验证 token
    "check_permission",    # 查询某 token 对某接口的权限
    "asset_content",       # 读取素材库内容
]


@app.get("/api/interfaces")
def list_interfaces():
    """可授权接口清单 = 内置接口 + tools 注册表中启用的工具。"""
    conn = db()
    rows = run_sql(conn, "SELECT name FROM tools WHERE enabled=1 ORDER BY id").fetchall()
    conn.close()
    return {"builtin": BUILTIN_INTERFACES, "tools": [r[0] for r in rows]}


@app.get("/api/tokens/{token}/grants")
def get_grants(token: str):
    """查看某 token 的授权情况（全部可授权接口 + 是否已授权）。"""
    conn = db()
    t = run_sql(conn, 
        "SELECT user_id FROM tokens WHERE token=%s", (token,)
    ).fetchone()
    if not t:
        conn.close()
        raise HTTPException(status_code=404, detail="token 不存在")
    granted = {
        r[0]: r[1]
        for r in run_sql(conn, 
            "SELECT interface, granted_at FROM token_grants WHERE token=%s", (token,)
        ).fetchall()
    }
    tool_names = [r[0] for r in run_sql(conn, 
        "SELECT name FROM tools WHERE enabled=1 ORDER BY id").fetchall()]
    conn.close()
    interfaces = []
    for name in BUILTIN_INTERFACES + tool_names:
        interfaces.append({
            "name": name,
            "builtin": name in BUILTIN_INTERFACES,
            "granted": name in granted,
            "granted_at": granted.get(name, ""),
        })
    return {"token": token, "user_id": t[0], "interfaces": interfaces}


class GrantReq(BaseModel):
    interface: str
    allow: bool


@app.post("/api/tokens/{token}/grants")
def set_grant(token: str, req: GrantReq):
    """管理员授权 / 取消授权：allow=true 授权，false 取消授权。"""
    interface = (req.interface or "").strip()
    if not interface:
        raise HTTPException(status_code=400, detail="interface 不能为空")
    conn = db()
    if not run_sql(conn, "SELECT 1 FROM tokens WHERE token=%s", (token,)).fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="token 不存在")
    tool_names = {r[0] for r in run_sql(conn, 
        "SELECT name FROM tools WHERE enabled=1").fetchall()}
    if interface not in set(BUILTIN_INTERFACES) | tool_names:
        conn.close()
        raise HTTPException(
            status_code=400,
            detail=f"接口「{interface}」不在可授权清单中（内置接口或已启用的 tools）",
        )
    if req.allow:
        run_sql(conn, 
            "REPLACE INTO token_grants(token, interface, granted_at) VALUES(%s,%s,%s)",
            (token, interface, now_iso()),
        )
    else:
        run_sql(conn, 
            "DELETE FROM token_grants WHERE token=%s AND interface=%s",
            (token, interface),
        )
    conn.commit()
    conn.close()
    return {"ok": True, "token": token, "interface": interface, "allow": req.allow}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not is_logged_in(request):
        return RedirectResponse("/login")
    with open(os.path.join(BASE_DIR, "index.html"), encoding="utf-8") as f:
        return f.read()


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if is_logged_in(request):
        return RedirectResponse("/")
    with open(os.path.join(BASE_DIR, "login.html"), encoding="utf-8") as f:
        return f.read()


def pick_free_port(start=8000, end=8100):
    """从 start 顺延到 end，返回第一个真正空闲的端口。
    Windows 允许重复 bind 已占用端口（缺 SO_EXCLUSIVEADDRUSE 时），
    故 bind 成功后还要 connect 探测：连得上说明已有服务在听，跳过。"""
    import socket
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
    # 优先用环境变量 PORT；未指定则自动顺延找一个空闲端口（避开被占用）
    PORT = int(os.environ.get("PORT") or pick_free_port())
    # 记录端口与进程 PID，便于 start.bat 自动打开浏览器 / 一键停止
    with open(os.path.join(BASE_DIR, "port.txt"), "w", encoding="utf-8") as f:
        f.write(str(PORT))
    with open(os.path.join(BASE_DIR, "pid.txt"), "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    print(f"[token-svc] listening on http://127.0.0.1:{PORT}/  (PORT env={os.environ.get('PORT', 'auto')})")
    uvicorn.run(app, host="0.0.0.0", port=PORT)
