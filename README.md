

user学习啦 · 服务端代码

服务器上跑 4 个 Python 服务 + 1 个 MySQL，本地按**业务分目录**存放，部署时**扁平铺到服务器 `/ttguoguo/app`**（容器启动命令是 `python graph_core.py` 这种，不能带子目录）。

## 目录结构

```
AgentAncient/
├── start.bat                 一键本地起 4 个服务（双击运行）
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
├── agent/                  【豆豆老师 Agent】ttgg-teacher :8300 → app.zs-sy.com/teacher/
│   ├── graph_core.py          ★ 图骨架：LangGraph 状态 / 编排 / checkpointer（图的定义）
│   ├── studio_entry.py           Studio 适配层：把图暴露成 `graph`，不带 checkpointer
│   ├── teacher_runtime.py        其余全部：配置、鉴权、MCP、LLM、备课、HTTP 路由、语音
│   ├── teacher.html              孩子端语音对话页
│   ├── teacher_voice.py          方舟 TTS/ASR 封装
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

| 本地                                                           | 服务器 `/ttguoguo/app/` | 容器             | 对外域名                   |
| ------------------------------------------------------------ | -------------------- | -------------- | ---------------------- |
| `backend/backendToolLists.py` `index.html` `login.html`      | 同名扁平                 | ttgg-backend   | backend.zs-sy.com      |
| `interface/interface.py`                                     | 同名扁平                 | ttgg-interface | app.zs-sy.com          |
| `mcp/mcp_http.py` `mcp_kb.py`                                | 同名扁平                 | ttgg-mcp       | mcp.zs-sy.com          |
| `agent/graph_core.py` `teacher_runtime.py` `teacher.html` `teacher_voice.py` | 同名扁平      | ttgg-teacher   | app.zs-sy.com/teacher/ |
| `backend/uploads/`                                           | `uploads/`           | backend        | —                      |
| `agent/teacher.env`                                        | `teacher.env`        | teacher        | —                      |

> 服务器上的 `db_config.json` 不用本地维护：Docker 环境用 `DB_HOST/DB_USER/...` 环境变量覆盖，本地开发才需要自己放一份在 `backend/`。

## 依赖关系（别再拆了）

- `mcp_http.py` → `mcp_kb.py`（同目录 import）
- `graph_core.py`（图骨架）→ 由装配点注入 `service` 的 4 方法签名，不 import 任何执行体；`teacher_runtime.py`（旧执行体）为待拆除的老链路，与图骨架解耦
- **图骨架无 `__main__`**：启动由独立装配点 `main.py`（待建）注入 service → 建图 → 注册链 → 起服务；线上 compose 的 command 待同步指向装配点
- `teacher_runtime.py` → `teacher_voice.py` + `teacher.html` + `teacher.env`（按 `BASE_DIR` 找文件）
- ⚠️ `deploy/push.sh` 的 teacher 清单是写死的，**新增/改名 agent 目录下的 .py 必须同步改白名单**，否则线上 `ModuleNotFoundError`
- `backendToolLists.py` → `index.html` `login.html` `uploads/`（按 `BASE_DIR` 找文件）
- `backend` ↔ `interface`：通过 `interface_port.txt` / `port.txt` 互相发现，**跨目录读取已做兼容**（会多找一层 `../interface/`、`../backend/`）

## 本地运行

双击 `start.bat`，按 `interface → backend → mcp → teacher` 的顺序起全部 4 个服务：

| 服务     | 地址                             | 端口来源                                     |
| ------ | ------------------------------ | ---------------------------------------- |
| 业务接口   | <http://127.0.0.1:8101/health> | 自动选空闲端口，写 `interface/interface_port.txt` |
| 后台管理   | <http://127.0.0.1:8000/login>  | 自动选空闲端口，写 `backend/port.txt`             |
| MCP 网关 | <http://127.0.0.1:8090/mcp>    | `MCP_PORT`，默认 8090                       |
| 豆豆老师   | <http://127.0.0.1:8300/>       | `PORT`，默认 8300                           |

- 后台账号：`admin / change-me`（本地专用，环境变量 `ADMIN_USER` / `ADMIN_PASS` 可覆盖）
- 日志：`logs/interface.log`、`backend.log`、`mcp.log`、`teacher.log`
- 缺 `langgraph` 或缺 `agent/teacher.env` 时，自动跳过豆豆老师，其余三个照常起
- `NOBROWSER=1 start.bat` 不自动弹浏览器；按任意键停止全部服务（按 pid 文件 + 端口两种方式收尾）
- 前置条件：本地 MySQL 有 `mcp_gmortise_study` 库，且 `backend/db_config.json`、`interface/db_config.json` 存在（均已被 gitignore）

## 看图 / 图形化调试

### 1. 导出结构图（零成本，随时可用）

```bash
python tools\draw_graph.py           # 终端打印 Mermaid 文本 + 节点/边清单
python tools\draw_graph.py --save    # 同时写入 docs/agent-graph.md（VS Code / Typora / GitHub 直接渲染）
python tools\draw_graph.py --png     # 渲染 PNG（走 mermaid.ink，需要联网）
```

当前图（4 个节点，`force_answer` 是超轮数兜底）：

```
                       ┌──────────────(条件)──────────→ __end__
                       │
__start__ → load_tutorial → teach ──(要查资料)──→ tools ──→ 回到 teach
                              │
                              └──(轮数用尽仍无文字)──→ force_answer → __end__
```

`teach ⇄ tools` 最多循环 `MAX_TOOL_ROUNDS`（3）轮；到顶后 `teach` 不再给模型下发工具定义，
正常出文字就直接结束，万一模型仍返回 `tool_calls`，`force_answer` 会补上占位 tool 结果、
不带工具再问一次，保证一定有文字回复（不会出现「老师没说话」或重复旧回复）。

改完 `graph_core.py` 的节点或边，重跑一次 `--save` / `--png`，让文档跟着代码走。

### 2. LangGraph Studio（图形化单步调试）

入口文件已经备好，不用改造主服务：

| 文件                       | 作用                                               |
| ------------------------ | ------------------------------------------------ |
| `agent/studio_entry.py` | 只把 `graph_core` 的图暴露成 `graph` 变量，不启动 HTTP，不带 checkpointer |
| `agent/langgraph.json` | Studio / CLI 的项目描述：图入口、依赖、环境变量文件（`teacher.env`）  |

首次准备（只需一次；**用 3.13 那个解释器**，已装好可跳过）：

```bash
C:\Users\40776\.workbuddy\binaries\python\versions\3.13.12\python.exe -m pip install -U "langgraph-cli[inmem]" colorama
```

> `colorama` 是 Windows 必需项：LangGraph 的彩色日志在 Windows 上缺它会直接报  
> `ConsoleRenderer with colors=True on Windows requires the colorama package`。

启动：**双击 `agent\studio.bat`**（已实测跑通），等价于：

```bash
cd agent
C:\Users\40776\.workbuddy\binaries\python\versions\3.13.12\python.exe -m langgraph_cli dev --port 2024
```

> **不要激活项目里的 `.venv`**：那是 Python 3.10.11，`langgraph-api` / 内存运行时要求 ≥3.11，在它里面会报
> `No module named langgraph_cli`（装也装不上）。`py -3` 同样指向 3.10。
> `studio.bat` 固定使用已装好依赖的 3.13 解释器；换机器时把脚本里的 `PY=` 改成本机路径即可。

用 `python -m langgraph_cli` 而不是 `langgraph`，是因为脚本目录可能不在 PATH 上；
`langgraph` 命令能用就照旧用。加 `--no-reload` 可关掉热重载（Windows 上更稳）。

- 命令会打印 Studio 链接（`https://smith.langchain.com/studio/?baseUrl=http://127.0.0.1:2024`），浏览器打开即可；这个前端是云端页面，**需要能上外网**
- 也可以用桌面版 LangGraph Studio，直接「Open project」选 `agent\` 目录
- 上不了外网时退而求其次：本地 API 自带 Swagger（`http://127.0.0.1:2024/docs`），能建 thread、跑 run、看每步 state
- 在 Studio 里给一次输入（JSON）点 Submit，就能逐节点看 state 变化、改输入重跑

最小输入示例：

```json
{
  "token": "",
  "child": "user",
  "session_id": "studio",
  "user_input": "3/4 + 1/4 等于多少？",
  "messages": [{ "role": "user", "content": "3/4 + 1/4 等于多少？" }],
  "use_tools": false
}
```

> 注意：`use_tools: false` 时不带工具，`teach → tools` 那条边不会走；想验证工具轮就设成 `true`。  
> Studio 跑的是**真实模型和真实知识库**（读 `teacher.env` 的 key），会产生费用、也会读线上 MCP 数据。  
> 另外 `studio_entry.py` 编译图时**故意不带 checkpointer**——平台自己管持久化，带 MemorySaver 会被拒绝加载；线上服务用的 `GRAPH` 仍然带，两者互不影响。

## 部署

```bash
bash deploy/push.sh          # 推代码 + 重启 4 个容器
```

只推某个服务也可以手动来：

```bash
scp -i <key> backend/*.py backend/*.html root@<server-ip>:/ttguoguo/app/
ssh -i <key> root@<server-ip> "docker restart ttgg-backend"
```
