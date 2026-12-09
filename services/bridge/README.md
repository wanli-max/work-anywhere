# Windows Codex 会话桥接

`desktop_bridge.py` 在当前登录的 Windows 账号下读取 Codex 左侧的项目、会话及历史。它只监听 `127.0.0.1:18997`，并用专用 SSH 密钥创建到云端回环地址的反向隧道。浏览器只访问 996 的 API；本机源码和完整会话文件不复制到云服务器。

通过 `scripts/install_desktop_bridge.ps1` 注册当前用户登录时自动启动的 Windows 计划任务。需要本机保持开机、登录且能连接云服务器。Codex Desktop 更新后若桥接无法启动，重新运行安装脚本以刷新 CLI 路径。

查看会话使用 Codex app-server 的 `thread/list`、`thread/turns/list`。确认后的新任务通过桌面 `create_thread` 创建在所选项目的本地目录中，续接通过 `send_message_to_thread` 投递；两者均通过 `desktop_send.py` 使用桌面工具管道。新任务不再启动独立的 `codex exec --worktree`，以确保桌面侧边栏可见。

手机端在后台跟踪投递，不阻止切换会话。桥接重启后失效的任务记录会被清除并提示用户先查看会话结果；网络暂时不可用时保留跟踪。运行 `node scripts/test_mobile_jobs.cjs` 与 `python scripts/test_desktop_create.py` 检查相关回归。

附件的原始字节和线程绑定保存在当前用户的 `~/.config/voice-ide/attachments`，用户正文与内部模型输入分开。桌面工具当前只接收字符串 prompt；图片通过文件工具提供，草稿和历史会明确显示此方式。它不等于 CLI 原生 image/base64 输入。只有可信的同线程投递回执与已登记提示指纹完全匹配，或桌面确认创建的目标线程初始消息匹配，才恢复原话与附件；不会从任意正文猜路径读取图片。附件资源需桥接令牌及可见线程，网页通过登录 API 访问。
