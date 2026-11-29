# Gmortise · 企业级 Agent 平台

分层可组装的 Agent 运行时：LangGraph 图核心 + 能力装配层 + 独立 MCP 网关 + 后台管控台，附桌面端。

## 架构

```
┌─────────────┐   MCP over HTTP (JSON-RPC)   ┌──────────────────┐   HTTP   ┌─────────────────────┐
│  agent/     │ ───────────────────────────→ │ backend/         │ ───────→ │ 远程工具（任意 HTTP）│
│  图核心      │                              │ mcp_service.py   │          └─────────────────────┘
│  能力装配    │ ←─────────────────────────── │ :8090  协议网关   │
└─────────────┘                              └──────────────────┘
       │                                               │ 转发
       │ LLM                                          ↓
       ↓                                     ┌─────────────────────┐
  ARK / OpenAI 兼容 API                       │ backendToolLists.py │
                                             │ :8000 后台 + 分发    │
                                             └──────────┬──────────┘
                                                        ↓
                                                PostgreSQL（业务库）
```

- **agent/**：LangGraph 图骨架（`graph_core.py`）、能力装配（`capabilities.py`）、信封与日志、评测（`evals/`）、桌面端（`desktop/`）
- **backend/mcp_service.py**：MCP 协议层，只做 JSON-RPC 分发与转发，不连数据库
- **backend/backendToolLists.py**：后台管理 API + 内置工具实现 + 远程工具分发 + 调用审计
- **数据归属**：一切由 token 决定，调用方传入的身份参数会被 token 解析结果覆盖

## 目录

```
backend/
├── backendToolLists.py   后台 API（账号/令牌/授权/工具/提示词/素材/知识库/日志）
├── mcp_service.py        MCP 网关（tools/list、tools/call、prompts）
├── index.html            后台管理界面
├── login.html            登录页
├── tools/smoke_kb.py     全链路冒烟脚本
├── bak/                  带日期的回滚备份
└── .env                  本地配置（不入库）

agent/
├── graph_core.py         图骨架：状态、编排、checkpointer
├── capabilities.py       能力门面：MCP 客户端 + LLM 调用
├── envelope.py           请求信封与 trace
├── log_writer.py         统一日志
├── main.py               装配入口：建图 → 注入 service → 起 HTTP
├── studio_entry.py       LangGraph Studio 适配
├── evals/                评测与用量统计
├── desktop/              桌面端（pywebview + PyInstaller 打包）
└── .env                  本地密钥（不入库）

docs/                     设计文档
deploy/                   部署配置存档（服务器已下线）
```

## 快速开始

前置：Python 3.10、PostgreSQL（库名自定义，写进 `backend/.env`）。

```bash
# 1. 后台配置（复制模板后填值）
cp backend/.env.example backend/.env      # BACKEND_DB / ADMIN_USER / ADMIN_PASS / ARK_*
cp agent/.env.example   agent/.env        # MCP_URL / MCP_TOKEN / ARK_API_KEY

# 2. 起两个服务（各开一个终端）
python backend/backendToolLists.py        # :8000 启动时幂等建表 + 播种管理员与内置工具
python backend/mcp_service.py             # :8090

# 3. 健康检查
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8090/health

# 4. 全链路冒烟（33 项：登录→令牌→授权→MCP 调用→落库回读→清理）
python backend/tools/smoke_kb.py
```

后台入口 <http://127.0.0.1:8000/login>，账号取 `backend/.env` 的 `ADMIN_USER` / `ADMIN_PASS`（仅在账号表为空时播种）。

## MCP 接入

客户端连 `http://127.0.0.1:8090/mcp`，请求头带 `Authorization: Bearer <token>`；token 在后台「用户管理」生成、在「授权」里按工具勾选。

网关只对模型暴露 2 个工具：

- `tool_list` —— 返回该 token **已授权**的工具目录（内置 kb_* + 已注册远程工具）
- `tool_call` —— `{"name": "<工具名>", "arguments": {...}}`，由后台鉴权后分发

内置工具（8 个）：`kb_add` `kb_search` `kb_list` `kb_get` `kb_update` `kb_delete` `kb_stats` `kb_classify`。远程工具在后台「Tools 管理」注册（名称、URL、方法、请求头/体），支持直接测试与启用停用。

## 工具的三道关

| 关卡 | 位置 | 判什么 |
|---|---|---|
| 令牌准入 | `mcp_service` | token 是否有效（60 秒缓存） |
| 工具启用 | `backendToolLists` | 工具是否存在且启用 |
| 工具授权 | `backendToolLists` | 该 token 是否被授权调用（默认拒绝） |

每次调用落 `call_logs`（调用方、工具、耗时、成功与否、错误），后台可查。

## 桌面端

```bash
python agent/desktop/build.py     # → agent/desktop/dist/智能体桌面端.exe
```

打包会把 `agent/.env` 与界面一起内嵌，**产物含密钥，不要外发**。

## 配置与安全

- 所有密钥走 `.env` 或环境变量，代码里只有开发态兜底默认值，密钥类无默认值（缺失即功能降级）
- `.env`、`db_config.json`、上传文件、日志、打包产物均已 `.gitignore`
- 生产部署请务必覆盖 `ADMIN_PASS` 与数据库口令，不要沿用开发默认值
