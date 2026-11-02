# user学习啦 · 服务端代码

服务器上跑 4 个 Python 服务 + 1 个 MySQL，本地按**业务分目录**存放，部署时**扁平铺到服务器 `/ttguoguo/app`**（容器启动命令是 `python teacher_agent.py` 这种，不能带子目录）。

## 目录结构

```
AgentAncient/
├── start.bat                 一键本地起 backend + interface（双击运行）
├── backend/                  【后台】ttgg-backend :8000 → backend.zs-sy.com
│   ├── backendToolLists.py       后台 API：登录、token 管理、tools 管理、知识库后台、tool_call 分发
│   ├── index.html                后台管理界面（知识库/错题库/导入/用户/Tools）
│   ├── login.html                后台登录页
│   └── uploads/                  素材库上传文件（运行时写入，不入库）
├── interface/                【业务接口】ttgg-interface :8001 → app.zs-sy.com
│   └── interface.py              /api/kb/* 8 个数据接口，真正的落库与 token 隔离
├── mcp/                      【MCP 网关】ttgg-mcp :8090 → mcp.zs-sy.com
│   ├── mcp_http.py               MCP over HTTP（线上，POST /mcp，SSE）
│   └── mcp_kb.py                 MCP 协议实现 + 工具定义（mcp_http 依赖它）
├── teacher/                  【豆豆老师 Agent】ttgg-teacher :8300 → app.zs-sy.com/teacher/
│   ├── teacher_agent.py          LangGraph 对话、备课、流式 SSE、TTS 调度
│   ├── teacher.html              孩子端语音对话页
│   ├── teacher_voice.py          方舟 TTS/ASR 封装（teacher_agent 依赖它）
│   ├── teacher.env               本地密钥（不入库）
│   └── teacher.env.example       配置模板（入库）
├── client/                   【本地 CLI 客户端】不在服务器上跑
│   └── agent.py                  命令行版 agent，走 MCP 读写某个孩子的数据
├── deploy/                   【部署配置】
│   ├── ttguoguo/                 docker-compose / Dockerfile / nginx / requirements
│   └── push.sh                   一键推送：本地分目录 → 服务器扁平 app/
├── docs/
│   ├── tasks.md                  需求与改动记录
│   └── screenshots/              界面截图
└── tools/
    └── _export.py                数据导出小工具
```

## 目录 → 服务器映射

| 本地 | 服务器 `/ttguoguo/app/` | 容器 | 对外域名 |
|---|---|---|---|
| `backend/backendToolLists.py` `index.html` `login.html` | 同名扁平 | ttgg-backend | backend.zs-sy.com |
| `interface/interface.py` | 同名扁平 | ttgg-interface | app.zs-sy.com |
| `mcp/mcp_http.py` `mcp_kb.py` | 同名扁平 | ttgg-mcp | mcp.zs-sy.com |
| `teacher/teacher_agent.py` `teacher.html` `teacher_voice.py` | 同名扁平 | ttgg-teacher | app.zs-sy.com/teacher/ |
| `backend/uploads/` | `uploads/` | backend | — |
| `teacher/teacher.env` | `teacher.env` | teacher | — |

> 服务器上的 `db_config.json` 不用本地维护：Docker 环境用 `DB_HOST/DB_USER/...` 环境变量覆盖，本地开发才需要自己放一份在 `backend/`。

## 依赖关系（别再拆了）

- `mcp_http.py` → `mcp_kb.py`（同目录 import）
- `teacher_agent.py` → `teacher_voice.py` + `teacher.html` + `teacher.env`（按 `BASE_DIR` 找文件）
- `backendToolLists.py` → `index.html` `login.html` `uploads/`（按 `BASE_DIR` 找文件）
- `backend` ↔ `interface`：通过 `interface_port.txt` / `port.txt` 互相发现，**跨目录读取已做兼容**（会多找一层 `../interface/`、`../backend/`）

## 部署

```bash
bash deploy/push.sh          # 推代码 + 重启 4 个容器
```

只推某个服务也可以手动来：

```bash
scp -i <key> backend/*.py backend/*.html root@<server-ip>:/ttguoguo/app/
ssh -i <key> root@<server-ip> "docker restart ttgg-backend"
```
