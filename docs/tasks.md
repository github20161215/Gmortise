# AgentAncient 项目总结（交接文档）

> 更新时间：2026-10-28 00:15　|　工作目录：`D:\htdocs\AgentAncient`
> 本文档供下一个 WorkBuddy 会话接手，涵盖项目全貌、运行方式、当前状态与待办。

---

## 一、项目定位

「管理控制台 + MCP 服务」体系：管理员在 Web 控制台管理 token / tools / prompts / 素材库，
并通过 MCP 服务对外提供 token 鉴权与授权查询能力（AI 客户端如 WorkBuddy 可接入）。

```
D:\htdocs\AgentAncient\
├── agent.py                      # FastAPI Agent（单文件）：LLM + MCP 工具循环，默认连 token-svc 的 mcp_http.py（HTTP）
├── deploy\ttguoguo\              # 服务器 Docker 部署（mcp / backend / app 三域名）
└── token-svc\                    # ★ 当前主要工作：Token 生成与管理系统
    ├── app.py                    # FastAPI 后端（单文件），MySQL 持久化；含 db()/run_sql() 连接层
    ├── db_config.json            # MySQL 凭据（敏感，勿外发勿入库）
    ├── index.html                # 管理控制台 SPA（登录后访问 /）
    ├── login.html                # 登录页（访问 /login）
    ├── start.bat                 # 双击运行：选 Python → 装依赖 → 起服务 → 开浏览器
    ├── mcp_kb.py                 # ★ 知识库 MCP Server（读写 + tool_call 执法），自带 db()/run_sql()
    ├── uploads\                  # 素材库上传的文件（经 /files/<文件名> 访问）
    ├── port.txt / pid.txt        # 当前端口与进程 PID（start.bat 与排障用）
    └── svc.log                   # 最近一次后台启动的日志
```

## 二、启动方式

- **双击 `token-svc\start.bat`**：自动选 Python、装依赖、起服务、开浏览器；端口被占自动顺延（8000→8100），结果写 port.txt / pid.txt。
- 或命令行：`python app.py`，端口优先取环境变量 `PORT`。
- 登录账号：通过环境变量 `ADMIN_USER` / `ADMIN_PASS` 配置；管理员固定占用 accounts.id=1，源码不提供默认密码。

## 三、token-svc 功能清单（当前已完成）

### 1. 用户管理（Token 管理）
- 生成 **恰好 61 位** `[A-Za-z0-9]` token，绑定 UserId（**全局唯一**），带有效期（默认 30 天）
- 列表 **20 条/页**分页，支持按 UserId 搜索、状态标签（active / expired / revoked）
- 「编辑」弹窗智能修改：UserId / 备注 / 有效期（只传的字段才改）；「撤销」token
- **UserId「1」保留给系统管理员**：API 校验 + DB 触发器双重拦截，业务不可占用

### 2. 登录与会话
- 用户名密码登录，PBKDF2-SHA256 哈希，HttpOnly Cookie 会话（内存 SESSIONS，8 小时 TTL，重启需重新登录）
- `/api/*` 全部由 auth_guard 中间件保护（/api/login 与 OPTIONS 除外）
- 侧栏底部显示当前登录者头像 + 用户名 + ID

### 3. Tools 管理
- 注册自定义远程 HTTP 工具（名称唯一，method/url/headers/body/enabled），支持「测试」真实调用（urllib，零依赖）
- 前端 URL 有 `clean_url()` 清洗：去零宽字符、全角 `：／` 转半角、缺协议自动补 `https://`

### 4. Prompts 管理
- 注册 prompt 模板（`{{变量}}` 占位），支持「预览」渲染（`/render` 返回渲染结果 + 缺失变量）

### 5. 素材库管理
- 上传文件 / 添加网站链接，**自动提取文本入库**：网页抓正文（HTMLParser），文件支持 txt/md/csv/json/html/xml/docx
- 上限：正文 20 万字符、抓取 2MB；支持手动重「抓取」、「内容」弹窗看全文
- 侧栏分组：Tools / Prompts 一组在上，用户管理 / 素材库一组在下

### 6. 管理员授权（★ 最新改动，授权只在后台做）
- **原则：MCP 无任何授权写入能力，授权只能管理员在控制台完成**
- 用户管理每行新增「**授权**」按钮 → 弹窗按 token 勾选接口（内置接口 + 已启用 tools，带标签区分）
- API：`GET /api/interfaces`、`GET /api/tokens/{token}/grants`、`POST /api/tokens/{token}/grants`（`{interface, allow}`，校验接口必须在清单内）
- 存储：`token_grants` 表（token+interface 主键，**有记录=已授权，默认全部拒绝**）

## 四、MCP 服务（mcp_kb.py）

> 历史注记：原有的只读鉴权 MCP `mcp_svc_gmortise_study.py`（verify_token / check_permission /
> list_grants / list_interfaces）因零调用、能力与控制台完全重叠，已于 2026-10-27 移除
> （未留备份；如需恢复，按 mcp_kb.py 的协议骨架重写约 300 行即可）。鉴权查询能力由控制台与
> mcp_kb 的 `auth()` 覆盖。

- 知识库 MCP 详见第九节；**tool_call 是 token_grants 的执法点**（未授权的接口默认拒绝）
- 上一级目录的 `mcp_server.py` 是另一套通用 HTTP 工具 MCP Server，与本项目独立

## 五、数据库（MySQL：mcp_gmortise_study，本机 MySQL84 @3306）

> 2026-10-27 从 SQLite（tokens.db）全量迁移，2026-10-28 完成收尾：**tokens.db 已删除**，
> 共用适配层 `db_common.py` 也已删除。现在 app.py 与 mcp_kb.py **各自直连 pymysql**，
> 各内置两个小函数：`db()` 建连接、`run_sql(conn, sql, params)` 执行并返回游标。
> 注意 pymysql 的 `Cursor.execute()` 返回「受影响行数」而非游标（sqlite3 返回游标），
> 所以取值一律走 `run_sql(...).fetchone()`，不要写成 `conn.cursor().execute(...).fetchall()`。

| 表 | 用途 |
|---|---|
| tokens | token 记录（user_id 唯一键；触发器拦 user_id='1'） |
| tools / prompts | 自定义工具 / 提示词注册表 |
| assets | 素材库（type=file/link，含 content/content_len/fetched_at/fetch_status） |
| accounts | 登录账号（管理员固定 id=1，用户名唯一） |
| token_grants | 授权记录（主键 token+interface；**tool_call 据此执法**） |
| kb_entries | 知识库条目（user_id 归属；kind=knowledge/mistake；含 answer/analysis/mastered/kind_source） |

## 六、环境注意事项（踩过的坑）

- 本机 `curl` 走代理会拦截 localhost，测试本机服务必须加 `--noproxy '*'`
- 端口占用排障：读 port.txt 拿端口 → `netstat -ano | findstr :端口` 拿 PID → `Stop-Process -Id <pid>`，再重启
- FastAPI/uvicorn/pymysql 装在 WorkBuddy 自带 Python 3.13；用户主 Python 为 3.10，跨解释器需各自装依赖
- Windows 下旧进程残留常导致启动失败（exit 1），先清端口再启动
- 环境变量 `REDIS_URL` 已配置（Memurai，Redis 兼容），当前业务暂未用上，预留
- **MySQL 8.4 踩坑记录**：`stored` 是保留字，SQL 里必须写 `` `stored` ``；`SUM()` 返回 Decimal，
  直接 json.dumps 会炸，要 int() 转换；触发器无 `IF NOT EXISTS`（先查后建，错误 1359 忽略）；
  SQLite 的 `BEFORE UPDATE OF col` 语法 MySQL 不支持，用 `IF NEW.col='1'` 等价改写

## 七、待办 / 下一步建议（接手人从这里开始）

1. **start.bat 双击验证**：改动后未重新走一遍双击启动流程，建议回归验证一次
2. **Redis 集成**：REDIS_URL 已就绪但未接入，可考虑 token 会话 / 授权缓存迁移到 Redis
3. **PDF 素材提取**：当前不支持 PDF，需先转 docx/txt，可后续接 pdf 文本提取
4. ~~**agent.py 与 token-svc 的打通**~~：已完成（2026-10-31）。agent.py 默认 `MCP_MODE=http` 连
   `mcp.zs-sy.com/mcp`，token 决定数据归属，工具自动展开为 kb_*，调用写 `call_logs`。
   原 `mcp_server.py`（stdio 通用 HTTP 工具集）已删除；如需回退用 `MCP_MODE=stdio` 并恢复该文件。
5. **授权粒度细化（可选）**：如需按 token 记录「谁在何时授权」，token_grants 可加操作人字段
6. `.env`（目录下「。env」文件）内容未纳入本文档，接手后自行查看敏感配置
7. **知识库控制台页面**：`kb_entries` 目前只能经 MCP 读写，管理后台没有入口（见第九节「已知限制」）
8. **检索升级（可选）**：关键词检索 → 向量语义检索，可用 `。env` 里的 doubao-embedding

## 八、工作约定（沿袭用户偏好）

- 默认工作目录 `D:\htdocs\AgentAncient`；凭据统一收拢到 `D:\htdocs\Ai-centerInfo\`（每 IP 一个 `*.ssh.md`，私钥不进 git）
- 重大修改先预演/预览，确认后落地；执行后做回归验证与冒烟测试，并清理垃圾文件
- 代码精简、不破坏其他功能、不臆测；界面迭代常以截图 + 「去掉/改成 X」指令进行，改完 Ctrl+F5 硬刷新验证

## 九、知识库 MCP（mcp_kb.py）— 2026-10-27 新增

**定位**：给 WorkBuddy（或其他 AI 客户端）用的「孩子学习记录」服务。孩子上传的内容存进
`kb_entries`，分两类：**知识库 knowledge**（笔记/知识点）与**错题库 mistake**（错题订正）。

**接入方式**：已写入 `C:\Users\40776\.workbuddy\mcp.json`，服务名 `agent-ancient-kb`。
首次需在 WorkBuddy 连接器管理页点「信任」才会生效。

- 启动命令：`C:\Users\40776\.workbuddy\binaries\python\versions\3.13.12\python.exe D:\htdocs\AgentAncient\token-svc\mcp_kb.py`
- 协议：stdio JSON-RPC；存储 MySQL（mcp_gmortise_study，常驻服务），仅依赖 pymysql（连接内联在本文件）

**鉴权与隔离**：kb_* 工具只校验 token 有效（存在/未撤销/未过期），不走 `token_grants`——
因为知识库是「自己的数据」，每次读写都锁定到该 token 的 `user_id`，天然无法越权。
**tool_call 则强制查 `token_grants`**：管理员没勾选的接口一律拒绝，这是授权体系的执法点。

**10 个工具**：`kb_add` / `kb_search` / `kb_list` / `kb_get` / `kb_update` / `kb_delete` / `kb_stats` / `kb_classify` / `tool_list` / `tool_call`

**关键设计**
1. **数据归属用 user_id，不用 token**：换 token 不丢数据；token 只作凭证，同时记在条目里便于溯源。
2. **自动判别可解释**：关键词（错题词/知识词）+ 结构特征（题号、选项括号、`我的答案:`、`正确答案:`、`解析:`）
   打分，输出 `kind / confidence / signals / ambiguous`，不做黑盒猜测。
3. **判错可改**：`kb_update` 传 `kind` 改判，`kind_source` 记 `explicit / auto / corrected`，
   `kb_stats` 能看出「自动判别被人工改判多少次」，据此调规则。
4. **去重**：同 user 同 title 同 content 直接返回原条目，避免孩子连点堆积。
5. prompt `study_kb_assistant`：约束模型「拿不准先问一句再落库」，而不是硬猜。

**已验证（冒烟）**：判别准确（知识 conf 0.8 / 错题 conf 0.95）、新增/去重/检索/改判/掌握标记/统计、
无效 token 与不存在 id 报错、**跨用户隔离**（B 读/删/改 A 的条目全部被拒，搜索命中 0）。测试数据已清理。

**已知限制**
- 检索是关键词 LIKE + 权重打分，**无向量语义检索**；`。env` 里有 doubao-embedding（1024 维）可后续接入
- 控制台暂无知识库页面（只能经 MCP 访问）；需要时补 `/api/kb` 只读接口 + 前端列表

## 十、变更记录

> 说明：本节按时间倒序记录「改动 + 验证 + 回滚」，避免接手人重复踩坑。
> 另注：本文档第一、二节仍写着 `app.py`，实际已拆为 `backendToolLists.py`（:8000 后台+MCP 网关）
> 与 `interface.py`（:8001 业务接口），线上部署在服务器 `/ttguoguo`（见第十一节的入口表）。

### 2026-11-01　豆豆老师加语音：老师会说话，孩子能开口（豆包语音接口）

**做了什么**：新增 `teacher_voice.py`（TTS+ASR 双通道），`teacher_agent.py` 加三个接口，
`teacher.html` 加麦克风、朗读开关、自动对话、嘴型跟声音同步。

**接口**
- `GET /api/voice/status` → 前端据此决定走豆包还是浏览器
- `POST /api/tts {text, emotion}` → `audio/mpeg`；失败 503 + `fallback:"browser"`
- `POST /api/asr {audio: base64 PCM, rate}` → `{text}`

**关键实现**
- 通道自动选择：`VOLC_APPID+VOLC_ACCESS_TOKEN` → 火山语音 v1（推荐）；
  否则 `ARK_SPEECH_KEY` → 方舟 Agent Plan v3；都没有 → 浏览器语音兜底（`speechSynthesis` / `webkitSpeechRecognition`）
- **重要坑**：方舟对话用的 `ark-` Key **调不了语音**，实测
  `POST https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional` 返回
  `code 45000010 acquire failed ... 401 AuthenticationError`。语音必须用「语音技术」控制台的 AppID + Access Token
- TTS v1 鉴权头是 `Authorization: Bearer;{token}`（**分号，不是空格**），成功 `code=3000`，音频在 `data`（base64 mp3）
- ASR 走 `wss://openspeech.bytedance.com/api/v2/asr` 二进制分帧：4 字节头 + 4 字节长度 + gzip payload；
  full client request(0b0001) 发参数 → 整段 PCM 作为「最后一包」(flags=0b0010) 发出 → 解析 full server response
- 录音在前端做：`AudioContext` 抓 Float32 → 线性下采样到 16k → Int16 → base64，**不需要 ffmpeg**
- 孩子体验：静音 1.1s 或说满 20s 自动结束；老师说话时可以随时点麦克风插话（打断）
- `speakable()` 把 Markdown/换行洗成口语（`\n` → 停顿、去 `**`/`#`），长文按句切块多次合成，结果按文本哈希缓存 120 条

**验证**：本地假服务端跑通 TTS 解析（多句拼接、缓存命中）与 ASR 分帧收发；
真实凭证未配置时 `/api/tts` 正确返回 503 + fallback，前端自动退回浏览器朗读


### 2026-11-01　豆包语音真机打通（语音平台 API Key）

**结论**：语音必须用「语音平台 → API Key 管理」签发的 **UUID 形态 Key**（填 `ARK_SPEECH_KEY`），
对话用的 `ark-` Key 一律调不动语音。开通「语音合成 2.0」+「流式语音识别 2.0」后即可直接用。

**实测矩阵**
| 接口 | `ark-` Key | API Key（UUID） |
|---|---|---|
| `POST /api/v3/tts/unidirectional` | 401 Invalid X-Api-Key | **200，音频 base64** |
| `POST /api/v3/plan/tts/unidirectional` | 401 AuthenticationError | 401 Invalid X-Api-Key（plan 只认 Ark 专属 Key） |
| `wss://.../api/v3/sauc/bigmodel_nostream` | — | 握手 200（资源 ID 对了才通） |
| `ark.../api/v3/audio/speech` | 404 | 404 |

**识别踩的两个坑（都已在代码里修死）**
1. **资源 ID 换了**：语音识别 2.0 是 `volc.seedasr.sauc.duration`，1.0 才是 `volc.bigasr.sauc.duration`。
   用 1.0 的 ID 打 2.0 模型，WS 握手直接 `HTTP 403 {"error":"[resource_id=...] requested resource not granted"}`，
   看着像「没开通」，其实是资源 ID 不匹配。代码按 2.0 → 1.0 → async → plan 顺探并锁定。
2. **必须分块喂音频**：整段 PCM 一次性当「最后一包」发出去，服务端 VAD 不触发，握手 200 但结果恒为空串。
   改成每包 100ms（3200 字节）连续发送，最后一包 flags=0b0010，才能拿到文本。
3. 响应帧带序列号时结构是 `header(4) + seq(4) + size(4) + payload`，
   少跳 4 字节会把 seq 当长度，解析出空 JSON。

**端到端验证**（TTS 生成 PCM → 直接回喂 ASR）
- 「user，我们来做一道分数题吧。」→ 一字不差，0.98s
- 「老师，这一题我不会。」→ 一致，0.83s
- 「三分之一加六分之一等于多少呢？」→ 「1/3+1/6等于多少呢？」1.2s（ITN 把中文数转成了算式，对数学题反而更好）

**性能优化**
- TTS 原来按句串行请求，250 字要 5～7s；改为 ≤120 字单请求、长文本按句切 180 字段并行（最多 4 线程）后
  拼回 mp3 → 长回复 2.75s，短句 0.51s，缓存命中 0.02s
- `speakable()` 增加算式口语化：`1/3` → `3分之1`、`+` → `加`、`=` → `等于`、`%` → `百分之`，
  同时用前后向断言避开日期 `2026/11/01`
- `clean_reply()` 补上 `\( \) \[ \]`、`\text{}` 和残余 LaTeX 命令的清理（模型爱输出 `\\(1/3 + 1/6\\)`）
- `refine_emotion()` 补「步骤/首先/所以/等于」→ explain，讲解题不再恒为 idle


### 2026-11-01　后台加「知识库管理」，导航改为 知识库 → 素材库 → 用户

**改了什么**
- 侧边栏顺序：Tools / Prompts → **知识库管理** → 素材库管理 → 用户管理（原来的用户管理在素材库上面）
- 新页面 `#kb`：统计卡（总量/知识点/错题/未掌握）+ 四个筛选（关键词、孩子、类型、掌握）+ 表格 + 20 条/页
- 每行操作：查看全文（题目/答案/解析）、编辑（标题/类型/掌握/学科/标签/正文）、删除

**后端新增**（`backendToolLists.py`，同一 MySQL 库 `mcp_gmortise_study.kb_entries`）
| 接口 | 作用 |
|---|---|
| `GET /api/kbadmin/summary?user_id=` | 统计卡数据 |
| `GET /api/kbadmin/children` | 孩子下拉（`tokens.note` + 各自条目数） |
| `GET /api/kbadmin/entries` | 列表：q/user_id/kind/subject/mastered + 分页 |
| `GET /api/kbadmin/entries/{id}` | 详情（含 content/answer/analysis） |
| `PATCH /api/kbadmin/entries/{id}` | 部分更新（`None` = 不动，所以能清空字段） |
| `DELETE /api/kbadmin/entries/{id}` | 删除 |

**要点**
- 后台视角跨孩子：不过 token 门禁，`user_id` 只是筛选项；AI 侧仍走 `kb_*` 工具 + `token_grants` 授权，两条路互不影响
- 孩子名用子查询 `(SELECT note FROM tokens WHERE user_id=k.user_id ORDER BY id DESC LIMIT 1)`，
  避免 join 出重复行（同一 user_id 可能有多条 token 记录）
- 表不存在时（新库还没人记过错题）列表接口返回空 + `notice`，页面不报错

**验证**
- 本地无 `db_config.json`（16:38 目录被清空后丢失），改用 SSH 隧道连服务器 MySQL，参数蒙 `is_logged_in` 后跑 TestClient：
  summary / children / entries（含 kind、mastered、q 过滤）/ 详情 / 404 / PATCH / DELETE 全部通过；
  临时条目 id=22 改完删除，库里无残留
- 前端交叉校验：95 个 `getElementById` 引用全部存在，导航顺序与视图 DOM 顺序正确
- 已部署：`/ttguoguo/app/{backendToolLists.py,index.html}`（备份 `.bak-kb-20261101181243`）→
  `docker compose restart backend` → `docker exec cr-nginx nginx -s reload`；线上 `/openapi.json` 已见 4 条 kbadmin 路由

### 2026-11-01　豆豆老师：LangGraph 编排 + MCP 知识库的网页老师

**做了什么**：`teacher.html`（前端）+ `teacher_agent.py`（后端），一个会做表情的小学老师网页。
架构：浏览器 ↔ FastAPI(:8300) ↔ LangGraph 状态图（load_tutorial → teach ⇄ tools）↔ 豆包 + MCP 知识库。

**关键实现**
- LangGraph：`StateGraph` + `MemorySaver`，`thread_id` = 前端 session，实现多轮记忆；条件边按 `tool_calls` 是否残留 + `tool_rounds` 决定走 tools 还是结束
- MCP：只暴露 `tool_list`/`tool_call` 两个元工具，业务工具要经 `tool_call` 转发。踩坑：未先拉清单时 `meta=False`，直发业务工具名会得到「未知工具」
- **按需挂工具**：只有消息命中「记过/以前/错题/复习/学过」等词才把 `kb_search`/`kb_list`/`kb_stats` 交给模型；出题、讲解不挂 —— 否则模型会去查库存然后说「知识库没有」而拒绝教学
- 表情：模型输出 `[EMO:xxx]` 前缀（happy/thinking/explain/encourage/oops/idle），后端 `refine_emotion` 按内容兜底纠正（模型偷懒总给 idle）
- 格式：`clean_reply` 强制清洗 Markdown（#、---、**）与 LaTeX（`\frac{1}{3}` → `1/3`），小模型不守 prompt 时的兜底
- 豆包：`thinking:{"type":"disabled"}`，首字 7s → 1.2s，整轮 2~4s
- 配置：`ARK_*` 读 `D:\htdocs\Ai-centerInfo\doubao-ark\doubao-ark.env`；`MCP_TOKEN` 读 `teacher.env`（已 gitignore）

**验证**：`/api/health` MCP 9 工具；「出三道题」→ 3.6s、无工具、格式干净、表情 thinking；「我之前记过什么错题」→ 2.1s、调 `kb_list`、如实回答

**回滚**：删 `teacher.html` / `teacher_agent.py` / `teacher.env*` 即可，不影响既有 agent.py 与 token-svc。

### 2026-10-31　agent.py 改连 token-svc 的 MCP（HTTP 传输 + 多 token 身份）

> 背景：agent.py 原来用 stdio 拉起 `mcp_server.py`（只有 get_json / call_remote_api 两个通用 HTTP 工具），
> 跟user知识库无关。改连 `token-svc/mcp_http.py` 后，agent 直接拥有 kb_* 全部能力 + 调用审计 + token 级数据隔离。

**改动 1：`token-svc/mcp_http.py` 网关支持多 token**
- 原来只认单一 `MCP_HTTP_AUTH`，别的 token 一律 401。现改为 `_resolve_token()`：
  头部 Bearer token 优先作为**身份**；等于静态 AUTH 或经 backend `/api/remote-token-info`
  校验通过即放行（结果缓存 60 秒），无效/缺失回 401。
- `_tools_for_client()` 里「token 参数可选」的判定由 `AUTH_AS_TOKEN` 改为 `AUTH`（有鉴权即由头承担）。
- 效果：每个孩子/使用者用自己的 token 就能连，数据归属由 token 自身决定，不必共用一把主 token。

**改动 2：`agent.py` 传输层重写**
- `MCP_MODE=http|stdio`（默认 http）；`HTTPMCPClient` 走无状态 POST JSON-RPC，兼容 SSE 回包。
- `initialize` 的 `instructions` 注入 system prompt（孩子称呼等个性化信息由此生效）。
- **元工具展开**：服务端只暴露 tool_list / tool_call 时，自动拉 catalog 把 kb_* 展开成真实工具
  交给模型，调用时经 tool_call 转发——模型一步到位，不用先查清单再执行。
- token 不硬编码：`MCP_TOKEN` 环境变量 > 同目录 `。env`（已 gitignore）。
- 工具清单 60 秒缓存 + 启动预热；旧 stdio 客户端保留为 `StdioMCPClient`。

**数据变更**：给新 token（user_id=3，备注「Agent测试」）复制了主 token 的 12 项授权（`token_grants`）。
注意 user_id=3 与user（user_id=12）数据隔离，用这个 token 的 agent 看不到user的条目。

**验证**（本地 agent :8000 → 线上 mcp.zs-sy.com）：
- 三身份鉴权：新 token → instructions 认「Agent测试」；主 token → 「user」；无效 token → 401
- `/tools` 展开出 kb_add / kb_search / kb_list / kb_get / kb_update / kb_delete / kb_stats / kb_classify
- 「统计并记一道分数错题」→ `used_tools:[kb_stats, kb_add]`，库内 mistake=1、subject=数学
- 「搜刚才的错题」→ `[kb_search, kb_get]`，正确复述题干与答案
- `kb_stats` 返回 `user_id=3 / child_name=Agent测试`
- 线上 `call_logs` 记录到 user_id=3 的 4 次调用（ok=1）；缓存后单轮对话 ~3.2s

**回滚**：`cp /ttguoguo/app/mcp_http.py.bak-20261031223439 /ttguoguo/app/mcp_http.py`
+ `docker compose restart mcp` + `docker exec cr-nginx nginx -s reload`；
agent 回 stdio：`MCP_MODE=stdio python agent.py`。

### 2026-10-31　agent.py 升级为最小可用 Agent（LLM + MCP 工具循环）

**改动**（`agent.py`）：
- `/agent/chat` 从「正则匹配 URL」假 Agent 换成真实实现：消息交给火山方舟豆包
  （`doubao-seed-2-0-mini-260428`，OpenAI 兼容 `/chat/completions`），MCP tools/list 转
  OpenAI function 格式；模型返回 tool_calls 就经 MCP 执行、结果以 role=tool 回填，循环最多 5 轮。
- 新增 `ark_chat()`（标准库 urllib，零新依赖）；ARK_BASE_URL / ARK_API_KEY / ARK_MODEL
  可用同名环境变量覆盖（默认值取自项目 `。env`；**方舟 key 是 ark- 开头那个**，sk- 开头那个不是方舟的）。
- 启动端口支持 `PORT` 环境变量（默认仍 8000）；删除无用的 `import re`。

**验证**（PORT=8200 本地实测）：
- 「用 get_json 请求 httpbin.org/get 告诉我 origin」→ `{"reply":"39.157.106.54","used_tools":["get_json"]}` ✅
- 无工具直答 → 正常回复、used_tools 为空 ✅

### 2026-10-30　后台新增「操作日志」：每个 token 何时调了什么工具（带分页）

**需求**：用户管理每行加「日志」按钮，弹窗分页展示该 UserId 的工具调用记录（时间 / 工具 / 结果）。

**改动**（本地 `token-svc/`，已同步服务器 `/ttguoguo/app/`）：
- `interface.py`：新增 `call_logs` 表（懒建表 `_ensure_call_logs`，幂等）+ `_log_call()`；`_run_kb_gated` 汇聚点记录所有内置 kb 工具调用（MCP 转发的与直连的都恰好记一次，ok 标记成败；日志失败不影响业务）。
- `backendToolLists.py`：`init_db` 幂等建 `call_logs`；`/api/remote-tools/call` 的**远程 HTTP 工具**分支记日志（内置的由 interface 记，避免重复）；新增会话保护接口 `GET /api/call-logs?user_id=&page=&page_size=`（按 id 倒序，LEFT JOIN tokens 取备注/孩子名，返回 total/total_pages/items）。
- `index.html`：用户管理每行操作列新增「日志」按钮 → `logsModal` 弹窗（时间/UserId/备注/工具/成功失败 5 列，10 条/页上一页/下一页）。

**验证**：
- 本地：MCP(8090) 调 kb_stats → call_logs 落库 → 测试管理员登录 → `/api/call-logs` 返回分页数据 → 无会话 401。
- 线上：真实 MCP 调用后 `call_logs` 出现记录（user_id=12, kb_stats, ok=1）；管理员登录 `/api/call-logs` 返回含 note「user」的 JSON；无会话 401；页面含 openLogs。

**回滚**：`cp /ttguoguo/app/{interface.py,backendToolLists.py,index.html}{.bak-20261030223615,}` + 重启 ttgg-backend/ttgg-interface + `docker exec cr-nginx nginx -s reload`。

### 2026-10-30　token 备注里的孩子名称透传给 AI（称呼个性化）

**需求**：「用户管理」token 的备注字段存孩子名称，把名称反馈给 AI，让 AI 按名字称呼孩子。

**改动**（三处 + skill）：
- `backendToolLists.py`：`auth_token` SELECT 增加 `note` 列；新增白名单接口
  `GET /api/remote-token-info?token=...`（返回 `{user_id, note}`），
  `token_auth_prefixes` 加入 `/api/remote-token-info`。
- `mcp_http.py`：新增 `_child_name(token)`（调 backend 拿 note，失败返回空串）；
  `initialize` 的 `instructions` 注入「孩子名叫『X』，请全程用『X』称呼」；
  `_handle_rpc` 改为 `eff_token = AUTH_AS_TOKEN or 请求头 Bearer`——没配静态 AUTH 也能按各客户端 token 个性化。
  踩坑：`mcp_kb._call_json` 成功时**直接返回 dict**（失败抛 ValueError），不是 `(status, json)` 元组。
- `interface.py`：`auth_token` 同样带出 `note`；`kb_stats` 返回新增 `child_name`（兜底通道，
  工具结果必然进模型上下文，即使客户端不读 MCP instructions 也能拿到名字）。
- skill `gmortise-study/SKILL.md`：语言规范首条改为「称呼以 token 备注为准（instructions 或 kb_stats.child_name），没有才默认user」；`references/kb-api.md` 补 `child_name` 字段。

**顺带修复（本地端口问题）**：`pick_free_port`（backend + interface）原只 bind 探测，
Windows 允许重复 bind 已占用端口导致双绑（8000 被 geo_cms_api 长期占用，请求被旧进程接走返回 404）。
改为 bind 后再 connect 探测二次确认；interface 默认起点改 8101（与 backend 段错开避免同时启动竞态；
服务器 compose 已有 `INTERFACE_PORT: "8001"` 钉死，不受影响）。

**发布与验证**：3 个 py 上传 `/ttguoguo/app/`（备份 `.bak-1030155xxx`），`docker compose restart backend interface mcp`，
随后 **必须 `docker exec cr-nginx nginx -s reload`**（容器重启 IP 变，nginx 缓存旧上游 502——每次重启容器后都要做）。
验证：`/api/remote-token-info` 返回 `{"user_id":"12","note":"user"}`（线上备注已是user）；
线上 MCP initialize instructions 已带「本助手服务的孩子名叫「user」…」。

**兜底强化（第二轮，回应「新会话 AI 不知道称呼」）**：WorkBuddy 等客户端不一定把 MCP instructions
传给模型（客户端实现不一），且旧连接不会重拉。故把识别信号放进**工具描述**（必然进模型上下文）：
`kb_stats` 的 description（interface.py 注册信息 + 本地/服务器 tools 表各 UPDATE 一次）改为
「返回 child_name（本 token 对应孩子的名称）……对话开始时请先调用它确认如何称呼孩子」；
skill 增加「新会话首次记录/复习前先调 kb_stats 拿 child_name」。已验证线上 tool_list 返回新描述。

**回滚**：`cp /ttguoguo/app/{文件}.bak-1030155xxx /ttguoguo/app/{文件}` + restart 三容器 + reload nginx。

### 2026-10-30　用户管理列表 token 点击即复制

**改动**：`index.html` 用户管理列表的 token 列（原只显示前 16 位截断值，仅生成弹窗有「复制」按钮）
改为可点击：`onclick="copy('${it.token}')"` 复制**完整** 61 位 token，新增 `.copyable` 样式
（`cursor:pointer` + hover 变蓝下划线），`title="点击复制完整 token"` 提示。

**验证**：paramiko（带口令私钥 `id_<server-ip>`，口令见 Ai-centerInfo 的 ssh.md）上传
`/ttguoguo/app/index.html`（先备份 `.bak-103015xxxx`），容器挂载 `/ttguoguo/app -> /app` 即时生效；
admin 登录后 `curl / | grep -c copyable` = 3，线上确认。
注意：验证入口是 `/`（登录后），`/index.html` 路由不存在（404），`/` 未登录 307 → `/login`。

**回滚**：服务器 `cp /ttguoguo/app/index.html.bak-103015xxxx /ttguoguo/app/index.html` 即可。

### 2026-10-30　Prompts 增加「暴露给 MCP」开关（expose 列）

**问题**：后台「Prompts 管理」新建的 prompt 一律 `builtin=0`（`create_prompt` 的 INSERT 里没有这一列），
而 MCP 的 `/api/mcp-prompts` 只返回 `WHERE builtin=1`，所以**从后台新建的 prompt 在 MCP 里永远看不到**。
唯一能看见的那条 `study_kb_assistant` 是 `init_db` 单独回填的。

**为什么新增 `expose` 列而不是复用 `builtin`**：`builtin=1` 同时承载「不可改名 / 不可删除」的保护
（`update_prompt` 拦改名、`delete_prompt` 拦删除）。若把用户自建的暴露项也置 `builtin=1`，
用户就再也删不掉自己建的 prompt 了。故拆成两列：

| 列 | 含义 | 谁写 |
|---|---|---|
| `builtin` | 代码注册的内置项，恒暴露、不可改名、不可删 | 只有 `init_db` |
| `expose` | 「暴露给 MCP」开关，默认 0 | 后台表单 |

MCP 可见条件改为 **`builtin=1 OR expose=1`**。

**改动文件**（本地 `D:\htdocs\AgentAncient\token-svc`，线上 `/ttguoguo/app`，均为 bind mount）

- `backendToolLists.py`
  - `init_db`：`ALTER TABLE prompts ADD COLUMN expose TINYINT NOT NULL DEFAULT 0`（容错 1060 重复列）
  - `prompt_row`：多返回 `expose` 与 `mcp_visible`（=builtin or expose）
  - `PromptSave`：加 `expose: Optional[bool] = None`；**None 与 False 必须区分**——
    PATCH 不传时保持原值，否则老客户端只改模板会把暴露状态冲掉
  - `create_prompt`：INSERT 带上 `expose`
  - `update_prompt`：`expose is None` 走原语句，否则多更新一列
  - `mcp_prompts`：`WHERE builtin=1 OR expose=1`
- `index.html`
  - 表单加勾选框 `#p_expose` + 说明文案 `#exposeHint`（`syncExposeHint()` 按状态切换）
  - 列表新增「MCP」列（`可见` / `仅后台`），表头与空态 `colspan` 由 5 改 6
  - 编辑内置项时勾选框 `disabled` 并提示「始终暴露，不可关闭」

**验证**（脚本临时生成、跑完即删，未入库）

- 本地 23 项全过：新建暴露 → MCP 列表出现；不传 expose → 只后台可见；
  PATCH 只改模板 → expose 保持；PATCH expose=false → 立刻从 MCP 消失；内置项删除/改名仍被拒
- 线上 11 项全过（`https://backend.zs-sy.com` + `https://mcp.zs-sy.com/mcp` 端到端），
  含「关开关后 MCP 立刻拉不到」——`load_prompts()` 每次请求实时拉取，无需重启任何服务
- 测试数据已清理，线上 `prompts` 仍为 1 条（`study_kb_assistant`）

**部署 / 回滚**

```
scp backendToolLists.py index.html root@<server-ip>:/ttguoguo/app/
docker compose restart backend        # 代码有挂载，重启即生效；init_db 会自动补 expose 列
```

回滚用服务器同目录的 `backendToolLists.py.bak-10300008` / `index.html.bak-10300008`；
`expose` 列留着无害（旧代码不读它）。

**仍未解决（下一步候选）**

1. `prompts/get` 不支持参数：`mcp_http.py` 里 `arguments` 恒为 `[]`，模板原样返回，
   写了 `{{变量}}` 客户端看到的就是字面 `{{变量}}`（后台 `/render` 才有替换）。要用变量得改协议层
2. `/api/mcp-prompts` 无分页，`load_prompts()` 每次全量拉取；条数到几百时会拖慢 `prompts/list`

## 十一、线上部署（服务器 <server-ip>）

> `ttguoguo.com` **未备案**，阿里云在 80/443 按 Host 拦截（`Server: Beaver`），HTTPS 也签不下来。
> 现用已备案的 `zs-sy.com` 子域顶上；备案后把 nginx 的 `server_name` 换回即可（模板见
> `deploy/ttguoguo/nginx/ttguoguo.conf.ssl`，换回约 5 分钟）。

| 角色 | 现用域名 | 容器 | 端口 |
|---|---|---|---|
| MCP（HTTP/SSE） | `https://mcp.zs-sy.com/mcp` | `ttgg-mcp` | 8090 |
| 管理后台 | `https://backend.zs-sy.com/` | `ttgg-backend` | 8000 |
| 业务接口 | `https://app.zs-sy.com/` | `ttgg-interface` | 8001 |
| MySQL | 仅内网 | `ttgg-mysql` | 3306 |

- 部署目录 `/ttguoguo`：`app/`（代码，bind mount 进容器）、`data/mysql`、`data/uploads`、
  `init/01-data.sql`（迁移数据）、`.env`（MySQL root 口令 + 后台账号 `admin`）
- 改代码后：`cd /ttguoguo && docker compose restart <服务>`（**不用 rebuild**）
- **`cr-nginx` 的 `conf.d` 是打进镜像的**（无 bind mount）：配置改动要
  `docker cp <conf> cr-nginx:/etc/nginx/conf.d/ && docker exec cr-nginx nginx -s reload`；
  宿主机副本在 `/opt/cashregister/deploy/docker/nginx/conf.d/`，容器 recreate 会丢，`build nginx` 才带进镜像
- 容器重建后 IP 变，nginx 缓存旧解析会 502 → `docker exec cr-nginx nginx -s reload`
- 证书在 `/opt/cashregister/deploy/docker/certs`（`mcp.zs-sy.com` 单域、`backend.zs-sy.com` 含 SAN `app`），
  已有 cron 每月 1 日 3:00 走 `renew-ssl.sh` 自动续
- 签证书顺序：**先 `certonly --dry-run` 验 HTTP-01，再打生产**。`app/backend` 曾因 DNS 残留旧 IP
  失败 5 次，触发 Let's Encrypt「每域名每小时 5 次失败」限流（dry-run 不占配额）
- 容器命名坑：`ttgg-mcp` 原先漏了 `volumes: ./app:/app`（代码烤进镜像），已在 compose 补上


### 2026-11-01　豆豆老师改版：变幻光球 + 一键语音对话（H5）

**界面**：整页重做成豆包通话式布局——深色渐变背景 + 居中「变幻光球」+ 大字字幕 + 底部「对话开始」按钮 + ⌨ 打字抽屉。原卡通老师/消息流界面弃用。

- **光球**：4 个 blur 色块（青/紫/粉/白）`mix-blend-mode:screen` 在球内漂移，状态切换靠 `hue-rotate` 过渡（idle 暖、listening 青绿、thinking 紫粉、speaking 暖橙）；豆包 TTS 音频接 `AnalyserNode`，RMS 实时驱动球体脉动（`--amp`）；listening 时外圈双层涟漪扩散
- **一键对话**：点「对话开始」→ 同步调用链内解锁 AudioContext（iOS 必须在手势里，`decodeAudioData` 播 mp3 不受限）+ 预请求麦克风 → 老师问候朗读 → 说完自动听（1.1s 静音判停）→ ASR → 回答 → 朗读 → 循环；按钮变「结束对话」；**点球可打断**（说话时打断去听，听时结束本轮）
- **H5 适配**：`viewport-fit=cover` + `env(safe-area-inset-*)` + `100dvh` 布局、`dvh`/横屏 media query、touch 预热、`visibilitychange` 后台自动停录停播、打字抽屉兜底（无麦克风也能聊）
- **修 bug**：脚本 IIFE 化后内联 `onclick` 全部失效（函数不在全局），改为事件委托绑定（chips 用 `data-q`）

**验证**：playwright + 假麦克风跑通全链路 speaking→listening→speaking；问候语正确带「user」；打字提问回复正常；桌面/手机截图无布局问题；pageerror 0。

### 2026-11-01　豆豆老师上线 app.zs-sy.com/teacher

- 字幕区按需求改为**纯状态词**：聆听中…（孩子说）/ 思考中…（AI 取知识库）/ 表达中…（AI 说），
  不再显示对话原文；「你：」行删除，说话人由 whoName 区分
- **部署**：新容器 `ttgg-teacher`（Dockerfile.teacher = ttguoguo-app + langgraph/langchain-core/websockets），
  compose 加 teacher 服务挂同一 ./app；teacher.env 放 /ttguoguo/app/（含 ARK_API_KEY，600 权限）
- **路由**：app.zs-sy.com 原本指向 ttgg-interface:8001；nginx 加
  `location = /teacher → 301 /teacher/`、`location /teacher/ → ttgg-teacher:8300/`（剥前缀）。
  前端 fetch 改相对路径 `api/...`，本地 8300 与线上 /teacher/ 双兼容
- **nginx 配置真身**：cr-nginx 的 conf.d 未挂载，源在宿主机
  `/opt/cashregister/deploy/docker/nginx/conf.d/`，改完必须 `docker cp` 进容器再 reload，否则重启丢失
- sed 多行插入 compose 会静默失败 → 用 python3 字符串替换
- 线上验证：health/chat/tts 全 200，chat 2.8s 调 kb_list；playwright 状态流转
  speaking→listening→thinking→speaking 全对，pageerror 0

### 2026-11-01　豆豆老师接入 token 授权 + 光球 iOS 方角修复

**token 门禁（后端 teacher_agent.py）**
- 页面必须持 token 才能用：新增 `POST /api/auth`（token → `{ok, child, user_id, auth_url}`）；
  chat/tts/asr/reset 全部带 token 校验（`gate()`），未输入/错误/过期一律 401 + `need_auth`
- 校验走 backend 免登录白名单接口 `GET /api/remote-token-info`（token 自身鉴权），
  **孩子称呼 = token 的备注 note**；结果缓存（成功 300s / 失败 30s），token 不存在/
  已撤销/已过期翻译成家长能懂的提示
- MCP 客户端按 token 分实例（`_clients` dict，最多 64 个），会话记忆线程号改成
  `{user_id}:{session}`，孩子之间不串上下文；工具清单缓存也按 token 分
- 保险丝：token == 环境 MCP_TOKEN 直接放行（后端连不上时不至于全挂）；
  `REQUIRE_TOKEN=0` 可整体关闭门禁（调试用）；`AUTH_URL` 可配「去授权」跳转地址
- **顺带修了个大 bug**：`node_teach` 只在 `messages` 为空时建 system 提示词，
  但 chat 端先塞了 user 消息 → system 从来没生效过（模型一直按裸豆包人设回答、
  [EMO] 标记全靠关键词兜底）。改为检测 `messages[0].role != "system"` 就补插；
  system 里明确「孩子叫「{child}」，直接叫名字，别叫小朋友/同学」

**前端 teacher.html**
- 新增授权门全屏浮层（gate-orb 呼吸小球 + 标题 + 输入框 + 进入课堂 + 去授权链接）：
  无 token / token 失效 / 任何接口 401 都会停掉会话并弹门；localStorage 记住 token，
  支持 `?token=xxx` 直链（进页即验并从地址栏抹掉，避免截图中泄露）
- 所有请求统一走 `post()` 包装：自动带 token，`need_auth` 时弹门并中止朗读/录音
- 孩子称呼全链路跟随 token：标题「陪user学习」、字幕、问候语、AI 回复里的名字
  （后端每条 chat 回 `child` 字段，前端 setChild 同步）

**iOS 光球四角修复**
- 现象：iPhone Safari 上球体外圈有一个可见的方形亮边（四角）——
  `filter: hue-rotate` + `border-radius` 圆角裁剪在 WebKit 合成层上漏出元素矩形
- 修法：① 球体加 `mask-image: radial-gradient(circle closest-side,…)` 圆形遮罩兜底；
  ② 外发光 box-shadow 从球体挪到 `.orb-shell::before`（避免被遮罩削掉）；
  ③ `isolation: isolate` 把 mix-blend 限制在球内；`--amp` 改写到 body 上，
  球和外发光两层同步脉动。Chromium 视觉无差异，pageerror 0

**部署/验证**：scp 三件套到 /ttguoguo/app/（./app 是 bind mount，restart 即生效）。
线上验证：无 token → 门；错码 →「授权码不对，检查一下有没有复制完整」；
对码 → 标题/字幕变「user」；`?token=` 直链自动进入；chat 回复「你叫user呀」；
出题回复正常（thinking + 叫名字）；pageerror 0。
**给家长发课链接用**：`https://app.zs-sy.com/teacher/?token=<61位token>`

### 2026-11-01　交互修补：打断不再重头开始 + 隐藏工具调用提示（已上线）
- **打断即聆听**：老师说话时按钮变「停止说话」，点按钮或点球 → 只停朗读、立刻进入
  聆听，不再结束会话/重新问候。根因是 stopSpeak 时播放 promise 永不 resolve，
  ask 的收尾 `.then` 等不到 → `S.busy` 卡死，后续 startListen 全被挡掉；
  修复：stopSpeak 触发 `A.cancelPlay` 释放挂起 promise，interrupt() 里同步复位 busy
- 按钮文案随状态：表达中→「停止说话」（点了打断），其它→「结束对话」
- **隐藏工具调用**：底部 tip 不再显示「查了知识库：kb_xxx」，孩子看不到后台细节

### 2026-11-01　教学风格改造：老师少说、孩子多说（已上线）
- SYSTEM_TMPL 重写教学规则：每条回复最多 2 句（一句反馈 + 一个问题）；老师只做
  纠正（不直接给答案、一句提示引导重想）/ 辅导（步骤拆到最小、只问最小问题）/
  温习（隔几轮回头问旧知识）/ 扩展提升（连续答对就往深变式追问）
- 一次只出一道题；不复述孩子长段话；讲解也拆成 2~3 个连续小问答
- llm_chat 加 max_tokens=300 硬性兜底；前端问候语缩短（「今天想学点什么？跟我说说吧」）
- 线上实测：开场 32 字、出题 35 字、答对→追问变式 25~26 字，一问一答节奏正常

### 2026-11-02　后台「知识库 / 错题库」并列拆分 + 手动新增（已上线）
- **后台 index.html**：导航拆成「知识库管理 / 错题库管理」并列（素材库、用户管理顺序不变）；
  两个视图由同一套 JS 工厂渲染（KB_TABS 配置：kb=knowledge / mistakes=mistake），
  各自独立统计卡（总数/已掌握/未掌握/涉及学科）、筛选（孩子/学科/掌握/关键词）、分页
- 错题库特性：默认只看「未掌握」、order=weak 未掌握排前、行内一键「标记掌握」；
  知识库表头列名随库切换（标题 vs 题目）
- **新增条目**：后台此前只能改/删不能加（新增只能走 MCP /api/kb/add）——
  新增 `POST /api/kbadmin/entries`（选孩子→自动反查该 user_id 的 active token），
  两个库都有「+ 新增」按钮和共用弹窗；PATCH 现在会同步 updated_at
- 新接口：`GET /api/kbadmin/subjects?kind=&user_id=`（学科下拉）、summary 扩展
  knowledge/mistake 各自 mastered/unmastered
- **老师备课拆分（teacher_agent.py build_tutorial）**：
  ① kb_list kind=knowledge →【教学教材】；② kb_list kind=mistake&only_unmastered →【错题本】；
  ③ kb_search 两库一起检索。SYSTEM_TMPL 明确：讲新课文照教材，隔几轮从错题本挑一题带她重做
- 踩坑：user_id 映射——xSx 主 token 是 user_id=12（user），4 是「user1」，3 是 Agent测试；
  条目建错孩子老师就读不到（按 token 隔离属正确行为）
- 验证：接口全链（建/列/排序/标记/删除）200；界面 playwright 无报错；
  线上实测「复习错题」→ 老师精准引用「3/4加1/4算成了多少」（错题 #25，已留给user做种子数据）

### 2026-11-02　知识库批量导入：规则切分 + AI 拆知识点（已上线）
- 背景：错题可由对话自动 kb_add，知识点是外部资料，需要「灌」进去的通道
- **后端 backendToolLists.py**：
  · ark_conf()/ark_chat()：后台复用 teacher.env 的 ARK_API_KEY（同一 bind mount，不另配密钥）
  · POST /api/kbadmin/import/ai：教材原文 → 豆包拆成 {title,content,answer,analysis,subject,tags}
    （SPLIT_SYSTEM 提示词：每条一个小知识点、只输出 JSON 数组、宁少不滥；parse_items 容忍 ```json 包裹）
  · POST /api/kbadmin/import/bulk：预览确认后批量入库（executemany，kind_source='import'，上限 200 条）
  · 抽出 resolve_owner()：create/bulk 共用的 user_id↔token 反查
- **前端 index.html**：两个库的工具栏都加「批量导入」；弹窗 = 选孩子/类型/学科/标签 + 贴原文（2 万字上限）
  + 四种切分（空行 / 编号 1.2. / 章节第X课 / AI）→ 预览表格逐格可改、可删行 → 确认入库
- 验证：AI 拆「分数加减法」段落 → 2 条（同分母/异分母，各带讲解+结论+易错点）质量很好；
  bulk inserted=2（已入user知识库做种子）；UI 两路径 playwright 无报错，预览排版正常

### 2026-11-02　边生成边说：对话全链路流式化（已上线）
- 需求：AI 别等整段文字再说话，孩子等太久
- **后端 teacher_agent.py**：
  · 新增 POST /api/chat_stream（SSE）：meta(认人) → s(一句) → done；豆包 stream=true 逐字收，
    SentenceStream 边收边切句（第一句 10 字就切、之后 22 字、无标点 60 字硬切），一句一个事件；
    [EMO:xxx]/[happy]/全角括号都认（模型爱漏 EMO:，顺带修了标记会被念出来的 bug，clean_reply 再兜底）
  · 查库问题先跑一轮工具再流式答复；模型若判断不用查库直接回答，那轮内容直接当结果用（省一次往返）
  · 新增 POST /api/warm：进课堂就预读知识库/错题本，第一句话不用等备课
  · 方舟调用改 http.client 长连接复用（_ark_post，每线程一条），首字快 0.3~0.5s；
    中断/出错时 _ark_drop 防脏连接
- **前端 teacher.html**：
  · ask() 改走 chat_stream，收到一句就 speechPush 进朗读队列；下一句的语音请求在上一句
    还在播时就先发出（预取），播完无缝接上（实测两句间 0 间隔）
  · speak() 拆成 speakOne/speechStart/speechPush/speechEnd/pumpQueue；finishSpeak 收尾
  · 流式不可用自动退回 /api/chat 整段模式
  · **修 bug**：老师说话时 startListen 的提前定时器会把状态抢回「聆听中」（还抢麦克风），
    startListen 加 A.speaking 守卫
- 实测：备课已缓存时首句 0.6~1.4s 就到（原来整段 2~3s + TTS 0.5~2.8s）；打断、查库、
  兜底链路全通，pageerror 0
