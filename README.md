# Utopia Lite — 教学版知识底座 Demo

从 [Utopia](https://github.com/deeplethe/utopia) 提炼的**最小可运行骨架**，用轻量栈重构五个核心概念：

| Utopia 原版 | 本 Demo |
|---|---|
| Postgres + pgvector | SQLite + sqlite-vec |
| Tantivy 全文检索 | SQLite FTS5 |
| Rust (axum) 后端 | Python FastAPI |
| React + sigma.js 前端 | Python Dash + Cytoscape |
| utopia-reason 推理 | reason.py 前向链推导 |

保留五个可讲透的概念：**知识图谱**、**双时态（bitemporal）**、**混合检索 RRF**、**推理（传递+公理违反）**、**冲突处置**；另支持流式问答与文档摄入。

## 目录结构

```
utopia-lite/
├── schema.sql        # 数据表设计（核心交付物，注释详尽）
├── app/
│   ├── db.py         # SQLite + sqlite-vec 初始化
│   ├── embeddings.py # 可插拔嵌入（hash/openai/sentence）
│   ├── search.py     # FTS5 + 向量 + RRF 融合
│   ├── graph.py      # 实体/事实 CRUD + 双时态 + 边属性
│   ├── reason.py     # 推理：传递推导 + 级联撤销 + 公理违反
│   ├── conflict.py   # 冲突检测与处置（close/keep/reject）
│   ├── ontology.py   # 本体：类型层级 + 类型推断
│   ├── resolution.py # 实体消解：三阶段去重 + 可撤销合并
│   ├── rbac.py       # 多用户 RBAC（owner/admin/editor/viewer）
│   ├── ontosql.py    # Ontology2SQL（挂载库 + 表映射 + NL→SQL 读写）
│   ├── llm.py        # 流式问答 + 行内引用
│   ├── ingest.py     # 文档摄入（txt/md/html/csv/json）
│   └── api.py        # FastAPI 路由
├── seed.py           # 演示数据
├── dash_app.py       # Dash 多页 POC：实例图工作台 + 本体目录/设计器/学习/分享
├── ui/               # Dash 页面与回调
├── mcp_server.py     # MCP 服务器（查询和受控写入，供外部 Agent 接入）
├── run.sh            # 一键启动
└── requirements.txt
```

## 数据表设计（详见 schema.sql）

- **entities** —— 图节点，`type` 是轻量本体
- **facts** —— 图边，含**双时态** + 推导追踪：
  - `valid_from` / `valid_to`：真实世界时间线（事实在现实里何时成立）
  - `asserted_at` / `recorded_to`：系统认知时间线（系统何时开始/停止相信该版本）
  - `superseded_by` / `status`：纠错不覆盖，链接新旧版本
  - `derived` / `derived_from` / `retracted_because`：推导事实的来源与撤销追踪
- **conflicts** —— 冲突登记：断言事实矛盾的检测与处置审计（decision ledger）
- **axiom_violations** —— 公理违反登记（自环/反对称/传递环）的处置审计
- **fact_attributes** —— 边物化：边（事实）携带自身属性（如 since/confidence/role）
- **documents / chunks** —— RAG 的文档与分块
- **ontology_documents / ontology_versions** —— 保存本体草稿与不可变版本；接受版本会把类型名称同步到运行时 `types`，并约束同名关系的主体/客体类型与基数。多个本体并存时，只有匹配已发布关系名的数据受约束；未建模的旧词汇仍可共存。`subclass_of` 仍是独立维护的运行时层级。
- **chunks_fts**（FTS5 虚拟表）—— 全文索引
- **chunk_vectors**（vec0 虚拟表）—— 向量索引

## 快速开始

```bash
cd utopia-lite
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 首次部署：交互输入初始管理员密码（不回显；已有用户时拒绝覆盖）
.venv/bin/python -m app.rbac --username admin

# 方式一：一键（起 FastAPI + Dash 两个进程）
./run.sh

# 方式二：手动分两个终端
.venv/bin/python seed.py                      # 新库初始化；已有数据时安全跳过
.venv/bin/python -m uvicorn app.api:app --port 18000   # FastAPI
.venv/bin/python dash_app.py                  # Dash → http://127.0.0.1:18050

# 如需显式删除当前库并重建演示数据
.venv/bin/python seed.py --reset
```

打开 http://127.0.0.1:18050 登录后查看图谱；API 文档在 http://127.0.0.1:18000/docs。
工作台页面：`/` 图谱、`/catalogue` 本地目录、`/designer` 本体设计器、`/data` 本地数据工作台、`/learn` 学习路径；图谱页支持冲突 close/keep/reject 与公理 retract/accept/relax 审计处置。设计器支持结构化编辑、50 步撤销/重做、JSON 校验/保存、RDF/XML 导入导出及压缩 URL 分享；模式预览支持力导向/环形/层级布局、缩小、放大、适配画布和 PNG 导出。
图谱首页采用单屏工作台：左侧设置时间与类型过滤，中间始终保留图谱，右侧在详情、录入、处置、本体、映射、检索六个页签间切换。本体工具再分为“类型维护、层级关系、命名与校验”三个操作组。工作流侧栏可折叠以扩大图谱区域，折叠状态保存在当前浏览器会话；录入分为新增实体、新增事实和历史纠错，处置分为事实冲突和公理违反。收起工作流或切换页签会保留未提交输入；刷新或离开页面不会保留表单内容。
本体操作组将添加/删除类型、添加/删除继承关系及重命名/等价/环检测分别归类，切换分组不清空已填写内容；窄屏表单改为单列。
图谱工具栏用二维网格/三维立方体图标切换渲染模式，悬停可查看模式名称；图例可在画布右下角折叠/展开，不再占据左侧筛选区。图谱支持二维力导向、环形、层级，以及可旋转的三维力导向和球面总览；缩放、适配、PNG 导出和实体/关系检查随当前视图工作。三维视图提供实体搜索定位、智能避让标签和邻域聚焦，点击实体即可查看其直接关系，双击可将其移至视图中心；这些操作也会同步到右侧检查面板。球面总览适合观察整体分布，但关系可能因前后遮挡而难以阅读，密集关系分析仍建议使用二维布局。选中实体后点击“填入主体”可直接打开事实录入并带入主体 ID。统计随当前可见图谱更新，冲突、公理和本体操作后自动刷新图谱。桌面和平板的长表单在作业面板内滚动；手机按过滤、图谱、作业面板纵向排列，不压缩成不可操作的单屏。
二维图谱与三维视图采用一致的蓝绿关系空间配色，保留不同实体类型的形状区分，节点大小反映当前筛选范围内的关联实体数量。画布上方提供实体搜索（名称、类型、ID）、邻域聚焦、智能标签和全图视角；搜索支持方向键与回车定位，双击节点可放大定位，点击空白处或“全图视角”清除选择。智能标签优先显示选中实体及邻域，避开重叠文字和节点；放大或悬停可查看更多关系，关闭智能标签则显示全部标签。长名称在画布上截短，详情面板和完整 PNG 导出保留全名；PNG 导出不会因邻域淡化或标签隐藏而遗漏实体及关系，导出后恢复当前视图。二维、三维之间的实体/关系选择保持同步，筛选移除所选对象时自动清空详情。
“本体”工作流中的类型层级图支持层级/力导向/环形布局、缩放、适配和放大预览，可查看类型与子类关系数量；展开预览后可在大画布中浏览，再还原继续编辑类型。

`/data` 本地数据工作台可从受限目录挂载 SQLite 或上传只读副本，浏览表结构、通过表格筛选或折叠 SQL 专家模式查询；查询只允许只读操作。字段映射支持显示名称、稳定源键、属性和关系。物化前先预览行数/异常，再用预览返回的 source/mapping 哈希确认；导入形成带来源批次的本地图谱快照，不做后台同步，重复确认同一快照幂等。
Markdown 本体说明存放在 `UTOPIA_DATA_ROOT/markdown/`，可关联本体 JSON 文档、编辑/导入并更新本地 FTS 检索索引。JSON 本体仍是结构化 schema 的唯一真源；Markdown 是说明文件源，FTS/chunks 是可重建索引。front matter 使用 JSON 语法（属于 YAML 兼容子集）；正文留在本地，不建立向量索引。索引删除与源文件删除是两个独立操作。

### 登录与账号设置

- `/login` 提供独立登录页面；未登录不能读取 Dash 布局、页面数据或执行回调，本机访问同样需要登录。工作台包含管理功能，因此仅允许 `admin` / `owner` 角色进入；只读/编辑角色仍按既有 API 权限访问。分享页也纳入登录保护。
- 使用上述初始化命令创建首个管理员，密码只保存为加盐 scrypt 哈希。初始密码至少 8 字符，首次登录必须改为至少 12 字符的新密码；普通用户创建仍要求 12 字符。可通过部署环境 `UTOPIA_INITIAL_ADMIN_PASSWORD` 非交互提供初始密码，执行后移除该变量；源码不内置默认密码。已存在账号不会被初始化命令或服务重启覆盖。
- 顶部“账号设置”进入 `/account`，可修改自己的用户名和密码（仅修改用户名可留空新密码），需验证当前密码。保存后所有浏览器/API 旧会话失效，必须重新登录；也可在此退出登录。忘记密码需由部署管理员处理，没有匿名重置入口。
- 完成首次改密后，管理员可在“账号设置 → MCP 只读令牌”创建专用 Viewer，或为现有 Viewer 签发、轮换和撤销令牌。每个 Viewer 同时只有一个专用令牌，有效期 12 小时；轮换立即使旧令牌失效。明文仅在签发响应中显示，数据库只保存哈希。将它设为 OpenClaw 的 `ONTOLOGY_HUB_TOKEN`，不要写入技能或日志。专用令牌只用于 Ontology Hub 只读 MCP，不能登录 Dash 或调用普通 API 或完整 MCP。它可以查询整个所连知识库，不提供目录级隔离。已有的 Viewer API 会话仍兼容只读 MCP，需通过原 API 撤销；UI 仅管理专用令牌。
- 浏览器使用 `HttpOnly`、`SameSite=Lax` Cookie，不将密码或会话令牌放入 localStorage。会话最长 12 小时；表单验证 CSRF，Dash 写回调要求同源 JSON 请求。浏览器和 API 共享登录失败计数，同一用户名 15 分钟内达到 5 次失败后暂时拒绝登录。
- 建议通过服务环境设置随机且至少 32 字符的 `UTOPIA_SESSION_SECRET`（不要提交到仓库）；未配置时每次启动生成临时签名密钥，重启 UI 后需重新登录，但账号和密码不会重置。多进程部署须使用相同签名密钥。通过 HTTPS 部署时设置 `UTOPIA_COOKIE_SECURE=1`，可信代理需向 WSGI 正确传递原始协议和 Host，保留浏览器 Origin。
- 既有数据库用户自动迁移，保留原账号、密码和角色。升级后重启 Dash 和 API，使两端同时启用首次改密限制与登录次数限制。带初始密码的账号只能先登录并改密，不能通过 API 绕过。

### AI 辅助本体初稿

设计器的“AI 初稿”可选择已挂载的 SQLite 数据源和已摄入文档（txt/md/html/csv/json），使用本地模型或管理员预置的外部 OpenAI 兼容聊天服务生成待校核 JSON。只读取表结构，不发送数据行；被选中的文档会发送完整正文。一次最多 5 个数据源、10 篇文档，总输入超过 60000 字符会拒绝生成，不会静默截断。生成请求最多返回 4096 个令牌；若输出不足以形成有效 JSON，本次生成失败，不会保存半成品。新增数据源或文档后刷新设计器以更新选项。

使用外部服务（如 DeepSeek）前，管理员需在服务器环境中配置 `UTOPIA_ONTOLOGY_REMOTE_BASE_URL`（服务的 HTTPS `/v1` 地址）、`UTOPIA_ONTOLOGY_REMOTE_MODEL`、`UTOPIA_ONTOLOGY_REMOTE_API_KEY` 和 `UTOPIA_LOCAL_ADMIN_TOKEN`。不要把密钥写入仓库或浏览器；部署脚本只打包运行文件白名单，不包含本地 `.env`、数据库或用户上传的原始文件。操作人每次在设计器选择外部服务与材料，输入管理员令牌并勾选外发确认；API 调用需通过 `x-utopia-local-token` 请求头提供相同令牌。局域网访问设计器的生成回调还需由可信代理提供该请求头，与本地数据操作的远程访问规则一致。未配置外部服务时仍可使用本地模型；模型不可用时继续手工建模。

模型建议只填入编辑器，不自动保存或发布。`sourceEvidence` 保存每项建议的来源定位；带来源的 Candidate 会在评估和接受前核对当前表列/文档原文，失效时不能接受。来源存在只表示可以核对，不证明业务语义正确；移除来源元数据会失去这层核验。专家应校核、修订并保存草稿，再创建、评估和接受 Candidate。设计器中的“导出所选已批准版”或 `/api/ontology-documents/{id}/versions/{version_id}/rdf` 导出批准快照；原“导出 RDF/XML”仍导出当前编辑草稿。生成的 JSON 保存模型、提示词版本与输入 SHA-256；远程请求审计另记服务类型、所选来源 ID、模型版本、输入哈希与发起时间，不记录密钥或外发正文。模型切换仅作用于本体初稿，既有问答与 NL→SQL 配置保持独立。初始 owner 用户创建后，用户管理和本体发布由 API 角色权限保护；用户名记录不能替代专家身份审计。

图谱主页的独立视觉样式位于 `assets/studio.css`，不覆盖本体设计器等其他页面。三维图谱使用本地打包的 `3d-force-graph` 1.80.0（MIT，许可证位于 `assets/vendor/3d-force-graph-MIT.txt`），运行不依赖 CDN；三维视图需要浏览器支持 WebGL，不支持时会切回二维。Lucide 0.468.0 图标及许可证保存在 `assets/icons/`，无 CDN 运行依赖。
目录、设计器、学习和分享页统一使用 `assets/pages.css` 与品牌导航；设计器优先显示文档编辑和预览，结构化建模工具按需展开。各页面保留现有数据与操作流程。
页面右上角的太阳/月亮按钮可在浅色与深色主题间切换；选择保存在当前浏览器本地，并同步应用于图谱、目录、设计器、数据和学习页面。

> `seed.py --reset` 会删除 `UTOPIA_LITE_DB` 指向的 SQLite 数据库及 WAL 文件，并重建旁边的 `sample_hr.db`；不要对含用户数据的默认库执行，POC 验证建议使用临时数据库。

> RDF/XML 导入会保留原始文件和导入快照：本体未修改时导出原 XML；编辑后更新受支持的类/属性/关系三元组，同时保留未知注解、公理和匿名节点。编辑后的 XML 命名空间/格式可能重排；文件最大 2MB。原生本体 JSON 是设计器字段的完整保真格式。

> **本地与网络访问**：`run.sh` 和直接启动默认监听 `127.0.0.1`。除登录与首次引导外，API（包括本机回环访问）均要求 `Authorization: Bearer <token>`；首次 owner 可从本机引导创建，远程引导还必须配置并提供 `UTOPIA_LOCAL_ADMIN_TOKEN`。用 `/api/users/auth` 登录可取得 12 小时会话令牌，GET 需要 viewer，普通写操作需要 editor，用户管理、挂载数据写入、实体合并和本体发布需要 admin。Dash 直接访问数据库，所有工作台请求均需管理员浏览器会话；远程 Dash 还必须经由已认证的可信反向代理，并由代理向所有请求注入 `x-utopia-local-token`，未配置令牌时远程访问会被拒绝。使用反向代理时，必须由代理覆盖而非原样转发 `X-Forwarded-For`，以使 API 正确识别远程访问；该头存在时，Dash 也会要求管理员令牌。不要把本机管理令牌交给不可信代理或浏览器。设置 `UTOPIA_HOST=0.0.0.0` 前应先完成代理/防火墙配置。端口可用 `UTOPIA_API_PORT`（默认 18000）和 `UTOPIA_PORT`（默认 18050）覆盖。

本地数据目录设置：`UTOPIA_DATA_ROOT`（默认 `~/.local/share/utopia-lite`，源码目录外）、`UTOPIA_SQLITE_ROOT`（上传副本目录）、`UTOPIA_SQLITE_ALLOWED_ROOTS`（额外允许挂载目录，按系统路径分隔符分隔）、`UTOPIA_MARKDOWN_ROOT`（Markdown 源目录，默认 `$UTOPIA_DATA_ROOT/markdown`）、`UTOPIA_LOCAL_UPLOAD_MAX_BYTES`（默认 256 MiB）、`UTOPIA_LOCAL_QUERY_MAX_BYTES`（默认 5 MiB）、`UTOPIA_MATERIALIZE_MAX_ROWS`（默认 10000）。挂载路径必须在允许根目录内；挂载库写入和 NL 写入默认关闭，需显式设置 `UTOPIA_ENABLE_MOUNT_WRITES=1` 才启用。

### 长期局域网访问

本机部署使用 [Caddy 网关](deploy/lan/Caddyfile) 和 [用户级 systemd 服务](deploy/lan/utopia-lan.service)。Dash 管理入口保持 HTTPS：`https://192.168.1.3:18443`；Ontology Hub 只读 MCP 使用独立的纯 HTTP 入口：`http://192.168.1.3:18444/mcp`（免除跨平台 MCP 客户端的私有 CA 导入与 Windows 证书吊销检查限制，仅限可信内网使用）。两个入口都仅接受网关看到的来源地址属于 `192.168.1.0/24` 的请求。Dash、API 和 MCP 后端仅监听回环；网关不发布 API 或常规 MCP。路由器上建议为主机保留此 DHCP 地址，不要配置公网端口转发。

1. 访问 Dash（`:18443`）的浏览器所在设备，通过可信渠道取得服务器的公开根证书 `~/.local/share/utopia-lan/caddy/pki/authorities/local/root.crt`。在服务器运行 `openssl x509 -in ~/.local/share/utopia-lan/caddy/pki/authorities/local/root.crt -noout -fingerprint -sha256`，核对副本指纹后再导入客户端受信任根证书（仅调用 `http://192.168.1.3:18444/mcp` 的 MCP 客户端无需导入证书）。不要复制任何私钥。
2. 打开 HTTPS 入口，直接进入 Dash 登录页，使用原有管理员账号登录。网关不再弹出额外的密码框；未登录不能读取工作台数据。后端令牌仅由代理注入，不交给浏览器。
3. 用 `systemctl --user status utopia-lan.service --no-pager` 和 `journalctl --user -u utopia-lan.service -n 50 --no-pager` 检查服务。LAN 地址或网段变化时修改服务器私有的 `proxy.env` 并重启网关。停用入口用 `systemctl --user disable --now utopia-lan.service`，保留回环后端限制。

配置模板安装到 `~/.config/utopia-lan/` 后使用。`backend.env` 由网关与 [Utopia 后端覆盖配置](deploy/lan/lan-backend.conf) 共享，包含部署专用令牌和会话密钥；`proxy.env` 只需要设置 IP 和 CIDR。私有配置和 Caddy 本地 CA 私钥不得进版本库，文件应仅部署用户可读。`UTOPIA_DASH_TRUST_PROXY_PROTO=1` 只用于回环后端且代理覆盖转发协议头的部署；它不会信任客户端 IP，也不会放宽登录检查。

## MCP 语义工具

本机可用 [systemd 覆盖配置](deploy/lan/ontology-hub-mcp.conf) 随已启用的 `utopia-lite.service` 启动 Ontology Hub 只读 MCP。将其安装到 `~/.config/systemd/user/utopia-lite.service.d/`，执行 `systemctl --user daemon-reload` 和 `systemctl --user restart utopia-lite.service`。无人登录也要开机启动时，部署用户需启用 linger。该实例共享 `run.sh` 为 Dash 和 API 选定的数据库与嵌入配置，入口为 `http://127.0.0.1:18062/mcp`，仅接受 `viewer` 令牌。不要再手动启动同一端口，也不要将 Dash HTTPS 地址用作 MCP 地址。要停用此实例，移除该覆盖配置并重新加载、重启服务。

外部 Agent 可通过 stdio 启动 MCP 服务：

```bash
cd utopia-lite
.venv/bin/python mcp_server.py
```

MCP SDK 2.x 支持新版协议和旧版客户端。也可在本机启动 Streamable HTTP（`/mcp`）或旧客户端兼容 SSE（`/sse`）：

```bash
.venv/bin/python mcp_server.py --transport streamable-http --port 18060
.venv/bin/python mcp_server.py --transport sse --port 18061
```

HTTP 服务只绑定 `127.0.0.1`，使用 `/api/users/auth` 签发的 Bearer 会话令牌，令牌过期或撤销后请求会被拒绝。令牌有效期为 12 小时；请通过客户端的安全配置保存，不要写入仓库。stdio 由客户端作为子进程启动，查询权限取决于其操作系统用户；不要把启动权限授予不可信用户。stdio 写入还需通过进程环境提供 `UTOPIA_MCP_STDIO_TOKEN`，HTTP 写入使用当前 Bearer 令牌。

多个 Agent 应分别使用独立用户和令牌，以便按用户隔离幂等键与审计；同一用户的同一键只能用于同一请求。`list_users` 和 `create_user` 需要 admin，创建 owner 需要 owner。创建用户的密码通过 MCP 工具参数传输：仅使用可信客户端和加密链路，并禁用客户端对参数的日志记录。服务不在操作摘要中保存明文密码或其直接摘要；密码改变后，旧建用户请求的重试会被拒绝。

反向代理必须终止 HTTPS 并限制后端访问。默认仅允许本机 Host；代理保留外部 Host 时，显式使用 `--allowed-host` 配置精确允许值，并按需用 `--allowed-origin` 限制浏览器来源。配置后用 `openclaw mcp doctor <name> --probe` 检查。MCP 进程的 `UTOPIA_LITE_DB` 和嵌入模型环境变量必须与现有服务一致：不同嵌入配置可能触发向量索引重建。

除文档检索、实体和图谱查询外，语义工具支持按需 grounding：

- `query_entities(cursor, limit)`、`query_facts(cursor, limit, entity_id, as_of, believed_at)`：按 ID 分页查询实体和双时态事实，每页最多 100 条；`next_cursor` 为空时结束。大图谱优先使用分页工具，而不是一次读取全部实体或图谱。
- `browse_semantics(query, kind, limit, task_id)`：搜索设计器术语/关系、运行时类型、表/列映射和运行时公理；`kind` 可选 `term`、`mapping`、`relation`、`constraint`、`all`，最多返回 6 项。可选 `task_id` 关联脱敏轨迹。
- `resolve_semantics(mentions, context, as_of, believed_at, task_id)`：解析最多 5 个提及；结果区分 `resolved`、`ambiguous` 和 `not_found`，同分候选不会被自动猜选。成功结果附有限的关联映射/关系/约束、Evidence 状态和图谱事实样例。可选 `task_id` 关联脱敏轨迹。

接受的本体版本会同步类型名称到运行时类型表，并在事实写入、冲突处置、推理和数据物化时校验其已声明关系的端点类型与基数；本体修订若会使已使用的类型或关系失效，评估阶段会阻止发布。关系名未被任何已发布本体定义时仍视为未建模扩展。SQLite 字段映射仍是显式独立模型；语义响应注明 `representation` 和 `source`，不暗示映射已自动创建。语义浏览仅读取 Utopia Lite 主库中的 schema/映射元数据，不打开挂载数据库文件；输入、扫描记录和返回条数均有上限。

Agent 轨迹默认不自动创建。通过 `POST /api/agent-tasks` 或 MCP `create_agent_task` 显式开始任务后，将返回的任务 ID 作为 `task_id` 传给语义工具；MCP 的 `list_agent_tasks`、`get_agent_task`、`complete_agent_task` 和 `delete_agent_task` 可查询、完成和删除任务。MCP 任务工具及记录轨迹需要 editor 或以上权限；任务是共享的，具有该权限的用户可查看和操作其他用户的任务。只记录工具名、状态、语义对象 ID、Evidence ID 和结果数，不记录提问原文或数据行。可选配置 `UTOPIA_TRAJECTORY_HMAC_KEY` 为输入生成 HMAC 指纹；不配置时不存任何输入指纹。删除任务时其事件一并删除，MCP 操作审计仍保留任务 ID 和操作状态。

MCP 写入工具目前包括 `create_entity`、`create_fact`、`correct_fact`、`ingest_document`、`add_evidence`、`resolve_conflict`、`create_ontology_document`、`save_ontology_draft`、`create_ontology_candidate`、`evaluate_ontology_candidate`、`publish_ontology_candidate` 和 `activate_ontology_version`。发布和激活需要 admin 或 owner，其余需要 editor 或以上权限；写入必须提供调用者独立的 `idempotency_key`。相同请求重试返回原结果，不同请求复用同一键会报错。成功写入与操作摘要在同一事务提交；摘要保存调用用户、操作名、输入哈希和结果，不保存输入正文。文档导入接受 text、markdown、html、csv 和 json，内容上限为 256,000 字节。`detect_conflicts` 可预览冲突；`resolve_conflict` 在同一事务中进行本体校验，关闭旧事实时撤销依赖推导。

**业务 API 完整接入：**现有 80 个 `/api/` 业务端点还各自注册了独立的 `api_*` MCP 工具，名称与 `app/api.py` 的函数名一致，例如 `api_reason_transitive`、`api_axiom_resolve`、`api_add_alias`、`api_merge`、`api_undo`、`api_local_markdown_sync`。参数由端点的类型定义生成，并通过进程内 ASGI 请求执行，复用 API 的 Bearer 校验、角色、开关和业务规则；不是允许任意 URL、HTTP 方法或 Python 调用的代理。JSON 请求模型放在 `body` 参数中，路径及查询参数保持原名。上传文件使用 `file={filename,content_base64,content_type}`。结果统一为 `{status_code,content_type,body,encoding}`；RDF 和聚合后的 SSE 返回文本，其他二进制响应返回 base64。端点覆盖和代表性的上传、流式响应、权限及业务流程有回归测试。

`api_*` **保留原 API 的事务、并发和重试语义，不额外保证幂等或回滚**；需要这些保证时优先使用专用 MCP 写入工具。请求上限 12 MiB，响应上限 2 MiB，异步等待期限 60 秒；同步业务可能在取消后继续完成。超时或响应超限不代表写入失败，必须先查状态，不能盲目重试。所有业务工具需要有效会话，只有原本公开的 `api_auth` 和提供引导令牌的初始建用户流程例外（HTTP MCP 本身仍需认证）。`api_create_user` 和 `api_generate_ontology_suggestion` 的可选 `local_admin_token` 对应原 API 的 `x-utopia-local-token`；不得记录这个参数。远程模型建议仍要求原 API 的显式确认及配置，不会自动启用。

挂载业务可通过 `list_mounted`、`mount_database`、`get_mounted_schema`、`query_mounted_sql`、`map_mounted_table`、`map_mounted_column`、`preview_mounted_materialization` 和 `materialize_mounted` 使用。写映射、物化和 SQL 查询需要 admin；物化必须提交预览返回的两个 SHA-256 并显式确认。`write_mounted_sql` 还要求设置 `UTOPIA_ENABLE_MOUNT_WRITES=1`，接受单条 INSERT、REPLACE、UPDATE、DELETE、CREATE、ALTER、DROP，以及 WITH 引导的 DML。不允许事务控制、ATTACH、用户 PRAGMA、临时对象、创建触发器、返回行的语句或直接修改 SQLite 内部计数/统计表。既有业务触发器仍可执行。挂载写入日志需要 Python 3.11+、SQLite 3.37+。

挂载写入先在主库持久化意图，再把业务语句、去重账本、变更日志和写入集合一起提交到外部 SQLite，最后完成主库审计；因此中断后必须用**相同用户、参数和幂等键**重试。失败或中断的操作可能显示为 `pending`，不能用新键盲目重试。主库和外部库并非一个跨库原子事务；外部库会新增 `_utopia_mcp_write_ledger`、`_utopia_mcp_sql_journal`、`_utopia_mcp_sql_touches` 及相关索引。`_utopia_mcp_` 前缀保留给服务，禁止人工或其他程序更改、删除。日志包含变更前后的业务值，与原数据一样需要访问控制和备份保护；不会自动清理旧日志，需要监控磁盘用量。其他程序直接修改外部库、恢复不同时间的备份、替换数据库文件或破坏账本，可能使重试或恢复无法自动判断，必须先停写并人工核对。不要向不可信 Agent 开放挂载写入。

原有挂载 SQL/NL 写入 API 同样经过变更日志和写入集合记录，所以也参与后续 MCP 回滚的冲突检查；它们不因此获得自动重试或专用 MCP 操作审计。所有入口均保护保留表，业务触发器也不得访问这些表。

本体草稿可通过 `list_ontology_documents`、`get_ontology_document` 和 `ontology://document/{id}` 读取。专用 MCP 草稿写入要求每个本体元素有可核验的 `sourceEvidence`，更新需提供当前草稿版本。`publish_ontology_candidate` 会在**没有人工审批的情况下**重新评估并发布通过检查的 Candidate；它检查来源、结构、运行时兼容性及父版本，但不证明业务语义正确。仅将管理员令牌交给被授权自动发布的 Agent。`activate_ontology_version` 可在核对当前版本后重新激活已接受的历史版本，但不会回滚图谱数据。

#### 有界维护和数据恢复

管理员可按需调用 `create_database_snapshot(idempotency_key)` 生成主库在线一致性快照，调用 `create_mounted_snapshot(mount_name, idempotency_key)` 单独备份挂载的 SQLite，或调用 `check_database_integrity(idempotency_key)` 执行主库 SQLite `quick_check`；`get_maintenance_job(job_id)` 查看持久任务状态。快照保存在 `UTOPIA_DATA_ROOT/backups/`，文件权限为 `0600`，完成结果包含 `snapshot_id` 和 SHA-256。主库快照包含账号和令牌哈希等敏感数据，需按备份安全策略保护。主库快照**不包含**挂载的外部数据库、Markdown 文件、模型或配置；不同数据库的快照不是跨库一致快照。

恢复必须由操作员在停止相关服务后执行；先恢复到不存在的新文件，核对结果，再调整服务的 `UTOPIA_LITE_DB`：

```bash
.venv/bin/python -m app.mcp_maintenance SNAPSHOT_ID /安全位置/restored.db \
  --sha256 快照任务返回的SHA256 --confirm-new-file
```

此命令拒绝覆盖已有文件并核验来源摘要和 SQLite 完整性，也可用于挂载库快照。切换数据库会丢失快照之后的变更；主库恢复还会恢复快照时的账号与会话状态。需要协调恢复主库和外部库时，应先停止所有写入，分别备份和核对，再人工切换并检查未完成的跨库意图；不可直接覆盖运行中的文件。快照创建采用同步任务，进程中断时任务可能保留 `running`，需检查备份文件并使用新幂等键重新执行；不会自动重试。

`list_write_operations` 可供管理员查看 MCP 写入摘要（含未完成的挂载写入）。管理员可用 `rollback_created_fact`、`rollback_fact_correction` 补偿事实，用 `rollback_created_entity`、`rollback_ingested_document` 删除未修改且无依赖的 MCP 新建实体或文档，或用 `rollback_mounted_mapping` 恢复没有后续更改和物化的映射。事实保留时态历史，实体和文档会删除但操作摘要保留；实体对应的类型注册不会自动删除。

#### 挂载 SQL 操作级回滚

`rollback_mounted_sql(original_actor_id, original_key, idempotency_key)` 使用原写入的用户 ID 和幂等键定位变更，要求 admin 和挂载写入开关。先用 `list_write_operations` 找到原操作。回滚与其外部去重记录在同一 SQLite 事务提交；外部提交后主库审计中断时，用同一回滚键重试即可完成审计，不会再次撤销。原写入键在回滚后重试仍返回历史执行结果，不会重新写入。

- 普通表按 rowid 或 WITHOUT ROWID 主键记录前后值，同时用仅存在于当前连接的观察触发器记录写入集合，包括未改变值的 UPDATE。其他 Agent 对**未涉及行**的后续写入保留；重叠写入、改回原值的 ABA、当前值不匹配均拒绝回滚。
- DDL 恢复受影响的表、索引、视图及触发器；没有可访问行标识的表使用整表冲突范围。其他表的后续数据写入保留，但任何后续 schema 变更均保守视为冲突。回滚不会覆盖整个数据库文件。
- 触发器副作用也包含在前后像中；恢复时暂时移除业务触发器，在同一事务内恢复，避免副作用执行两次。FTS4/FTS5、RTree 的影子表在虚表事务刷新后捕获；虚表写入使用更保守的影子表冲突范围，不在影子表上安装观察触发器。
- 恢复后必须通过 SQLite 完整性和外键检查，失败则整次回滚操作撤销，保留当前数据。AUTOINCREMENT 高水位不向下回退；SQLite 分配器和查询统计不是历史恢复对象。不会自动撤销之后的主库物化、文件变更或其他程序的业务决策。
- 单值和单操作日志限 8 MiB，每次前/后像扫描限 256 MiB；中间数据落入私有临时 SQLite 文件。包含日志的数据库总页大小在提交前受 `UTOPIA_LOCAL_UPLOAD_MAX_BYTES` 限制，避免日志增长使数据库超过后续访问上限。SQL/回滚设有进度中断，捕获设有 30 秒预算；超限或无法捕获的语句明确失败，不提交无法恢复的业务变更。这是**受控单库 SQL**的回滚，不是允许任意 SQLite 扩展、外部副作用或无限资源的执行器。
- 升级前没有日志的操作不能追溯回滚。要保证多 Agent 的 ABA 冲突检测，必须将该数据库文件写权限限制给服务账号，让所有写入经过上述接口。绕过服务直接改文件时只能校验当前值，无法证明中间未发生改写；不支持这种部署下的完整历史保证。

#### CPU、内存和并发验证

请求结束（包括流式响应结束）后会关闭 API 创建的 SQLite 连接；挂载验证和 schema 读取也确定性关闭只读连接，不再依赖 GC。实体消解复用每个向量的范数；普通 DML 预编译出可能写入的表，仅捕获这些表，并验证实际写入没有超出捕获范围。DDL 和含虚表的库采用保守捕获。向量初始化没有被不安全地缓存。

运行隔离基准，不会读取或修改实际业务库：

```bash
UTOPIA_EMBED_BACKEND=hash .venv/bin/python -m tests.benchmark_mcp
```

基准分别在新进程和临时目录比较 API 连接生命周期、向量范数复用、全库/目标表捕获，并验证 1/4/8 个独立 Agent 的 20 次写入和 5 次冲突无关回滚。输出 wall、CPU、Python 分配峰值、文件描述符增长和 Linux 进程峰值 RSS；Python 分配峰值不包括 SQLite 原生缓存，RSS 包含解释器和依赖。开启 tracemalloc 会影响时间，数字只代表这个可复现负载，不是生产容量保证。确定性释放连接有 CPU 开销；SQLite 写入仍然串行，增加 Agent 数量不保证提高写吞吐。部署后应结合实际数据量、日志增长、磁盘和读写比例复测。

## API 速览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/graph?as_of=2023-06-01` | 节点+边（可选双时态过滤） |
| GET | `/api/entities` | 实体列表 |
| POST | `/api/entities` | 新增实体 |
| POST | `/api/facts` | 新增事实 |
| POST | `/api/facts/{id}/correct` | **双时态纠错** |
| POST | `/api/reason/transitive` | **传递性推导**（返回新推导数） |
| POST | `/api/conflicts/detect` | **冲突检测**（返回矛盾事实） |
| POST | `/api/conflicts/resolve` | **冲突处置**（close/keep/reject） |
| GET | `/api/conflicts` | 冲突处置账本 |
| GET | `/api/search?q=...` | 全文+向量 RRF 融合检索 |
| POST | `/api/chat` | **流式问答**（SSE；无 LLM 降级检索） |
| POST | `/api/documents` | 摄入文本/markdown/html/csv/json |
| POST | `/api/documents/upload` | 上传文件摄入 |
| GET | `/api/axioms` | 本体公理注册表 |
| POST | `/api/axioms/violations` | **公理违反检测**（自环/反对称/传递环） |
| POST | `/api/axioms/violations/resolve` | 处置（retract/accept/relax） |
| POST | `/api/facts/{id}/attributes` | 设置边属性（reified edge） |
| GET | `/api/facts/{id}/attributes` | 查看边属性 |
| GET | `/api/ontology` | 本体：类型 + subClassOf 层级 |
| POST | `/api/ontology/types` | 注册类型 |
| POST | `/api/ontology/subclass` | 声明 subClassOf |
| GET | `/api/ontology-documents` | 本体设计器文档列表 |
| POST | `/api/ontology-documents` | 保存本体 JSON 草稿 |
| POST | `/api/ontology-documents/validate` | 校验本体结构与引用 |
| GET/PUT/DELETE | `/api/ontology-documents/{id}` | 读取、更新、删除本体文档 |
| POST | `/api/ontology-documents/import-rdf` | 导入 RDF/XML 子集并返回校验/警告 |
| GET | `/api/ontology-documents/{id}/rdf` | 导出 RDF/XML 子集 |
| GET | `/api/entities/{id}/types` | 实体类型 + 推断超类 |
| GET | `/api/resolution/duplicates` | 三阶段重复实体检测 |
| POST | `/api/entities/{id}/aliases` | 加别名 |
| POST | `/api/resolution/merge` | 合并实体（可撤销） |
| POST | `/api/resolution/undo/{merge_id}` | 撤销合并 |
| POST | `/api/users` | 首次创建 owner；之后仅管理员可创建用户 |
| GET | `/api/users` | 用户列表（admin） |
| POST | `/api/users/auth` | 登录并取得 Bearer 会话令牌 |
| POST | `/api/users/logout` | 撤销当前会话令牌 |
| GET | `/api/mounted` | 已挂载数据库 |
| POST | `/api/mounted` | 从本地受限目录挂载 SQLite |
| POST | `/api/mounted/upload` | 上传 SQLite 只读副本 |
| GET | `/api/mounted/{name}/schema` | 浏览表、列、类型和主键 |
| POST | `/api/mounted/query/table` | 参数化表格筛选查询 |
| POST | `/api/mounted/map` | 表→本体映射 |
| POST | `/api/mounted/map/column` | 列→属性/关系映射 |
| POST | `/api/mounted/query` | 只读查询挂载库 |
| GET | `/api/mounted/{name}/materialize-preview` | 预览快照行数、实体和关系 |
| POST | `/api/mounted/materialize` | 以预览哈希显式确认快照物化 |
| POST | `/api/mounted/write` | 显式开启时才允许写挂载库（默认 403） |
| POST | `/api/mounted/nl/query` | **NL→SQL 只读查询** |
| POST | `/api/mounted/nl/write` | 显式开启时才允许 NL 写入（默认 403） |
| GET/POST | `/api/local-markdown` | 列出/保存本地 Markdown 说明和索引 |
| POST | `/api/local-markdown/upload` | 导入 Markdown 源文件 |
| POST | `/api/local-markdown/{id}/sync` | 从源文件重建全文索引 |
| DELETE | `/api/local-markdown/{id}/index` | 仅删除索引，保留源文件 |
| DELETE | `/api/local-markdown/{id}` | 删除源文件及对应索引 |
| POST | `/api/evidence` | 为语义对象添加事实/文档/Markdown/物化批次引用（仅存引用和 hash） |
| GET | `/api/evidence/{semantic_object_id}` | 列出引用并检查 current/stale/missing 状态 |
| POST | `/api/ontology-documents/{id}/versions` | 创建不可变 Candidate 快照 |
| GET | `/api/ontology-documents/{id}/versions` | 查看候选/accepted/rejected 版本 |
| POST | `/api/ontology-versions/{id}/evaluate` | 结构校验和 Parent/Candidate 语义差异报告 |
| POST | `/api/ontology-versions/{id}/decision` | 人工接受或拒绝 Candidate |
| POST | `/api/ontology-documents/{id}/versions/{version_id}/activate` | 激活历史 accepted 版本 |
| POST | `/api/agent-tasks` | 显式开始一条 Agent 任务轨迹 |
| GET | `/api/agent-tasks` | 列出任务摘要 |
| GET | `/api/agent-tasks/{task_id}` | 查看任务与语义工具事件 |
| POST | `/api/agent-tasks/{task_id}/complete` | 停止记录该任务 |
| DELETE | `/api/agent-tasks/{task_id}` | 删除任务及其全部事件 |

## 双时态怎么演示

在 Dash 工作台左侧的「真实世界时间」输入不同日期，观察中间图谱中的边随 `valid_from/valid_to` 出现/消失。右侧提供混合检索与对象检查器；点击实体或关系可查看类型、属性和时间信息：

- 输入 `2019-06-01`：Bob 在 DeepLethe（他 2019 入职）
- 输入 `2023-06-01`：Bob 的边消失（他 2023-06-30 离职），Carol 出现
- 输入 `2024-01-01`：Utopia 的 status 边指向 `released`（已被纠错，不再是 beta）

纠错后旧事实进入 `superseded` 状态、`recorded_to` 关闭其系统认知区间，`superseded_by` 指向新事实；新旧事实保留相同的真实世界有效区间。传入 `believed_at` 可以还原指定认知时点所知的版本，单独传 `as_of` 则只过滤真实世界时间。

## 推理怎么演示（传递性推导）

种子数据里放了地理位置层级（`located_in` 是传递关系）：

- 上海 `located_in` 中国
- 中国 `located_in` 亚洲

点击 Dash 的「运行传递性推导」按钮（或 `POST /api/reason/transitive`），前向链推理会物化一条**虚线推导边**：

    上海 located_in 中国 ∧ 中国 located_in 亚洲  ⇒  上海 located_in 亚洲

推导事实写入 `facts` 表，`derived=1`、`derived_from` 记录两条前提事实的 id，
对应 Utopia「推导事实标记来源、推导默认关闭」的设计。前向链会迭代到不动点，多跳链也能推导；
自环与重复会被跳过。

**级联撤销**：若某条前提事实被纠错（`POST /api/facts/{id}/correct`），所有依赖它的
推导事实会被级联撤回（`status='retracted'`，`retracted_because` 记录原因），
对应 Utopia「断言事实优先，依赖它的推导随之撤回」。

## 冲突怎么演示（断言事实矛盾的三选一）

种子数据里 `中国 capital_of 北京`（`capital_of` 是函数型关系：一国只能有一个首都）。

尝试新增 `中国 capital_of 上海`，先检测：

    POST /api/conflicts/detect  → 返回矛盾的「中国 capital_of 北京」

再按三种处置（Utopia 原话：close the old / keep both / reject the new）：

- **close**：resolution=`close` → 北京被关闭（superseded），上海生效
- **keep**：resolution=`keep` → 北京、上海都保留，冲突登记在案
- **reject**：resolution=`reject` → 上海不写入，北京保持不变

每次处置都写入 `conflicts` 表（`GET /api/conflicts` 可查），形成可审计的「决策账本」。

## 公理违反与边物化（P2）

**公理违反检测**（对应 Utopia 冲突检测第二类「data breaks an axiom」）：

`located_in` / `part_of` / `reports_to` 注册了三条公理（`GET /api/axioms`）：传递、反对称、非自反。

    POST /api/axioms/violations          → 检测自环 / 反对称冲突 / 传递环
    POST /api/axioms/violations/resolve  → retract（撤回事实）/ accept（接受并存）/ relax（放宽公理）

**边物化（reified edges）**：边可携带自身属性，对应 Utopia「edges carry attributes of their own」。
`POST /api/facts/{id}/attributes` 给边加 `since` / `confidence` / `role` 等键值对。

## 嵌入后端与中文分词（P1）

**嵌入后端**（环境变量 `UTOPIA_EMBED_BACKEND`，默认 `hash`）：
- `hash`：零依赖字符三元组哈希，64 维（开箱即用）
- `openai`：任意 OpenAI 兼容 API，设 `EMBEDDING_BASE_URL` + `EMBEDDING_MODEL`（可选 `EMBEDDING_API_KEY`）
  - 例（Ollama）：`EMBEDDING_BASE_URL=http://localhost:11434/v1 EMBEDDING_MODEL=nomic-embed-text`
- `sentence`：本地 sentence-transformers（`pip install sentence-transformers`），默认 `all-MiniLM-L6-v2`（384 维）

维度和嵌入模型指纹由后端决定；变更时 `db.py` 会在事务中重建 vec0 表并为已有向量分块重新嵌入。仅全文索引的 Markdown 分块不会被加入向量索引；重建失败会中止初始化并保留旧索引。配置缺失或探测失败自动回退 hash。

**中文分词**：FTS5 用 `trigram`（字符三元组子串匹配，内置零依赖）；<3 字符查询由 `search.py` 自动退回 LIKE 子串扫描。

## 扩展点（教学留白）

1. **向量距离**：当前用 L2（向量已归一化，等价余弦）；sqlite-vec 也支持 cosine。
2. **NL→SQL 精度**：当前 NL→SQL 靠 LLM 生成 SQL（读+写已实现）；原版 Ontology2SQL 的 SOTA 精度（BIRD 基准）属研究级扩展。

## 环境注意

- sqlite-vec 是原生扩展，需 Python 能 `load_extension`。若报 `enable_load_extension` 相关错误，用 venv（python.org 构建）而非系统 Python；macOS 系统 Python 常见此坑。
- SQLite 需 3.41+ 才支持部分新特性，本 Demo 用到的是 3.40 兼容的写法。
