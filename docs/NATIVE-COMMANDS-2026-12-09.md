# Claude 原生快捷指令

在已升级的 CLI 工作区打开 Claude 会话，输入 `/` 选择当前机器实际支持的指令；手机也可通过输入框的「… → 原生快捷指令」打开。选择后填入输入框，按发送执行，可追加参数，例如 `/compact 保留目标、关键修改和待办`、`/effort medium`。菜单沿用现有主题、输入框和 Codex 指令入口，支持键盘选择、中文输入法和移动端换行。

## 行为

- 通过 Claude `initialize` 控制请求读取项目目录内的指令和别名，包括本机、项目及插件提供的命令。发现过程不发送用户提示；仅在打开菜单时按需读取，后台最多两路，缓存五分钟，失败冷却三十秒。
- 发送时在执行该任务的同一个 Claude 进程中再次读取指令列表并校验，之后才写入用户消息。拼错、不支持或不兼容的指令不会降级为普通模型请求。初始化二十秒未返回会结束该任务。
- 原生指令始终在轮次之间执行。用户选择运行中插入时，指令排队，避免压缩或设置操作被混入另一个正在执行的任务。原有权限请求和停止操作仍有效。
- `/compact` 沿用原生 session ID。显示压缩中和完成状态，只在收到 `compact_boundary` 时报告完成；原生没有报告压缩后 token 数时不估算、不展示虚构的节省比例。空会话返回成功但未发生压缩的情况显示失败原因。
- `/context`、`/usage` 等原生命令的输出进入历史；兼容 Claude 在 JSONL 中使用 `system/local_command` 保存结果的形状，后续轮次和刷新不会把这些输出隐藏。模型和重命名命令执行后同步网页会话元数据。
- `/clear`、`/reset`、`/new` 提示使用网页「新建会话」，保留旧会话；`/resume` 提示从侧栏选择；会改变进程或会话身份的 `/fork`、`/branch` 等暂不直接执行。其他需要终端交互、没有出现在当前非交互指令列表中的命令会明确提示。原生设置命令的作用范围沿用 Claude，自定义技能可能启动模型任务并使用额度。
- 本次接通 Claude CLI 工作区。原桌面桥接和其他工具不会被冒充为支持 Claude 指令；Codex 已有 `/goal`、`/plugins` 入口保留。

## 验证

模块测试覆盖缓存合并、项目隔离、失败脱敏、命令校验、别名和文件路径不误判。桥接测试覆盖先校验后发送、命令排队、压缩完成事件和空压缩失败。历史测试使用真实 CLI 观察到的 `command-name` 与 `system/local_command` 格式。云端测试覆盖命令发现查询转发、机器选择和未登录拒绝。

浏览器测试 `scripts/test_mobile_native_commands.cjs` 覆盖菜单、参数、未知命令、不可用命令、别名、异步读取、离线、旧桥接、切换会话后迟到响应、键盘与输入法边界，检查 320 / 390 / 1280px 及四套主题。截图位于 `artifacts/native-commands/`。

真实本机 CLI 验证了 `/context` 的桥接执行、未知 `/compcat` 的发送前拦截，以及空会话 `/compact` 没有压缩时的失败状态。测试没有压缩用户的长会话；实际长会话压缩和 iPhone 真机尚未执行。压缩完成分支使用官方协议事件做自动化验证。

参考：[Claude SDK 指令与压缩事件](https://code.claude.com/docs/en/agent-sdk/skills#commands-in-agent-sdk-sessions)。

## 发布

开发位于独立工作区 `/tmp/workanywhere-native-commands-20261209`，没有修改主工作目录原有未提交内容。发布范围为网页 HTML、云端 API 的命令查询转发，以及 217/218 的 `claude_bridge.py`、`native_sessions.py`、新增 `claude_commands.py`。桥接等待任务空闲后安装，先校验原文件哈希并备份，失败仅回滚代码，保留最新会话状态。


### 2026-12-09 14:10 发布记录（UTC+8）

- 功能提交 `541113d`；与同期主题、商务模式更新合并并推送 main，线上集成版本 `98e1ee5`。网页已由同期发布包含本次指令入口，随后通过受限发布通道补上 API 查询转发。
- 线上 HTML SHA256：`28ecb9b5594ba1c23569230e970187980c0b1338c347a91d53239faf82cd9771`；API SHA256：`8d60e3de81dcc68ecb42bf5fb06e31960258f614c69f4051d513d09c67f49fa4`，核验均与集成版本一致。登录页发布前后都是 200。
- 云端 API 回滚备份：`/opt/voice-ide-backups/jonty-20261209T141016-6b311d/services/api/app.py`。网页回滚应仅撤销 `541113d` 的 HTML 差异，保留同时发布的主题改动。
- 218 桥接已于 14:09:07 更新，备份为 `~/.local/share/workanywhere/backup-20261209-140907-native-commands-02958b25/`。真实 HTTP 命令发现返回 ready，Claude 2.1.337 提供 69 条命令，包含 compact/context/usage/effort/model/rename。
- 217 在 14:10 仍有一条运行或排队任务，尚未更新。独立用户服务 `workanywhere-native-commands-02958b25.service` 等待连续两次空闲后自动安装；期间源码变化会停止覆盖。暂存目录为 `~/.local/share/workanywhere/deploy-native-commands-02958b25/`，完成后写入 `result.json`。可用 `journalctl --user -u workanywhere-native-commands-02958b25.service` 查看结果。
- 两台机器发布的桥接版本均为 `02958b25`：只更新 `claude_bridge.py`、`native_sessions.py`、`claude_commands.py`，依赖哈希与现网一致。回滚应在空闲时恢复备份的前两份模块、删除新增模块，保留当前状态文件。
- 脚本全量回归在初版运行 311 项（通过，跳过 2 项）；最后增量回归桥接 134 项、原生历史 74 项、API 35 项全部通过。原生指令菜单、工具切换、发送失败恢复浏览器测试通过；最终主题合并后重跑指令菜单通过。
