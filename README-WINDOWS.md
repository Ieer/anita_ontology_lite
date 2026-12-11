# Windows 11 使用说明

此包包含 Utopia Lite 源码、前端静态资源、当前主数据库及其挂载 SQLite 数据源的快照、已登记的本地 Markdown 源文件，以及 qwen2.5:1.5b 和 nomic-embed-text 模型。不包含树莓派的 Linux 虚拟环境、Linux Ollama、未登记的文件或配置密钥。数据库可能含业务数据和用户记录，请只交付给授权人员。

## 首次使用

1. 将整个 ZIP 解压到可写的本地目录，例如 `C:\Utopia`。不要在压缩包内直接运行，也不要只复制 `utopia-lite` 子目录。
2. 安装 Windows 64 位 Python 3.12：https://www.python.org/downloads/windows/ 。安装时勾选 Python Launcher 和 Add Python to PATH。不要使用嵌入式 Python 包，它不支持此项目所需的 SQLite 扩展。
3. 安装 Windows 版 Ollama：https://ollama.com/download/windows 。模型已随包提供，不需要重新下载。不安装 Ollama 也能使用图谱、本体和基础检索，但不能使用本地 AI。
4. 双击 `utopia-lite\setup-windows.cmd`。首次安装 Python 依赖需要联网；安装完成后，同一电脑可离线运行。
5. 双击 `utopia-lite\run-windows.cmd`，等待初始化完成，浏览器会自动打开 http://127.0.0.1:18050 。API 文档：http://127.0.0.1:18000/docs 。

保留启动窗口，按 Ctrl+C 停止服务。再次运行不会重置已有演示数据。端口 18000、18050 和本包专用的 Ollama 端口 11435 必须空闲。默认只允许本机访问；不要将未统一鉴权的 API 暴露到互联网。

工作台现在需要管理员登录。快照中已有账号时使用原凭据；登录后在顶部“账号设置”修改用户名/密码或退出。若提示管理员尚未初始化，在 `utopia-lite` 目录的命令提示符执行：

```cmd
set UTOPIA_LITE_DB=data\utopia-lite.db
set UTOPIA_EMBED_BACKEND=hash
.venv\Scripts\python.exe -m app.rbac --username admin
```

按提示输入初始密码，首次登录必须改为至少 12 字符的新密码。初始化命令不会覆盖现有账号。密码仅以哈希保存，源码不内置默认密码；修改后所有旧会话失效。账号随数据库持久保存，重启不会重置；未配置 `UTOPIA_SESSION_SECRET` 时重启后需要重新登录。

当前数据库已经放入 `utopia-lite\data\utopia-lite.db`；挂载库放入 `data\sources`，首次启动自动修正 Linux 挂载路径。保留现有实体、文档、映射和历史记录，不重新生成演示数据。当前 64 维 hash 向量索引保持原配置，本地聊天仍可使用 Ollama。SQLite 快照包含已提交的 WAL 数据，但不同数据库之间不是跨库事务快照；打包期间请避免编辑。迁移后如需移动目录，已有绝对挂载路径需重新配置。

## 数据与排错

- 数据库和本地工作文件保存在 `utopia-lite\data`，运行日志保存在 `utopia-lite\logs`。备份时先停止服务，再复制整个目录。
- 如果 PowerShell 提示无法运行脚本，请确认这是可信压缩包，右键 ZIP 属性，勾选“解除锁定”后重新解压。启动入口仅对当前 PowerShell 进程设置执行策略，不更改系统策略；企业组策略仍可能禁止运行。
- 安装失败时检查联网条件，再运行 `setup-windows.cmd`。启动失败时查看 `logs\*.err.log`。
- 修改端口可在命令提示符中先执行 `set UTOPIA_API_PORT=18001` 和 `set UTOPIA_PORT=18051`，然后运行 `run-windows.cmd`。
- 压缩包根目录的 `MANIFEST.sha256` 是包内文件校验清单；ZIP 旁边的 `.sha256` 文件用于检查拷贝后的 ZIP 是否完整。Windows 可使用 `certutil -hashfile 压缩包文件名.zip SHA256`。

这是“源码 + 模型”迁移包，不是包含 Windows Python、Ollama 安装程序和全部依赖的完全离线安装包。目标电脑第一次配置必须能下载这些 Windows 组件；不能直接使用随树莓派部署的 Linux 程序。