# Codex Fast 速度选择

在 Codex CLI 工作区，输入框模型名称旁的 ⚡ 按钮打开速度选择：跟随 Codex、标准、Fast。首页普通会话和新建任务也支持。Fast 是原生推理服务的输出速度选项，会增加额度消耗；不改变推理强度设置。

浏览器按服务器和模型保存偏好，刷新后保留。按钮表示下一条消息的选择，不能用来判断已经运行的任务速度。默认跟随 Codex；不会改写机器的全局配置。

## 参数与兼容性

- 原生模型目录的 `service_tiers` / `additional_speed_tiers` 决定模型是否支持 Fast；本机 app-server 的 JSON schema 必须支持 `serviceTierForTurn`，网页才显示入口。探测按二进制修改时间缓存，升级后重新检测。
- 每条任务保存发送时的 `speed`。Fast 在 `turn/start` 映射到模型提供的 `priority` 或 `fast`；标准显式发送 `default`，覆盖机器的全局 Fast；跟随 Codex 时不发送此字段。
- 默认模型在 `thread/start` / `thread/resume` 解析后再次检查，不能开启 Fast 时给出明确错误。
- 运行中切换速度会排队到下一轮；当前轮无法改服务速度。插入消息因停止而重新排队时保留原速度。
- 不支持的模型、旧 CLI / 旧桥接、原桌面桥接隐藏入口，不给其他工具发送速度参数。
- 云端 API 已转发完整任务正文，本次不修改或部署 API。

## 验证

- `test_claude_bridge.py`：111 项通过，含三种速度、实际解析模型、参数校验、速度变化排队和插入重排。
- `test_native_sessions.py`：73 项通过，含旧 schema 不显示能力、不同模型支持范围、探测缓存与二进制更新失效。
- `test_mobile_codex_speed.cjs`：回复、新任务、首页普通会话的实际请求参数；刷新记忆、不同服务器隔离、旧桥接隐藏、键盘焦点；320 / 390 / 1280px 和四套主题的尺寸、溢出检查。
- `test_mobile_model_menu.cjs`、`test_mobile_steer.cjs`、`test_mobile_codex_message_sync.cjs` 通过。浏览器使用 Chromium，未进行 iPhone Safari / 主屏幕应用真机验收，也未测量 Fast 的实际加速倍数。
- 首轮全量脚本测试有 20 个加载错误：原主分支缺少 `machine_names.py` 和 `text_preview.py`。发布前合入主分支刚收到的 `9aff6ec`，其中补齐了服务器命名模块和项目管理代码。合并后全量回归共 266 项，264 项通过；仅 `test_models`、`test_runtime_status` 因原桌面桥接缺少 `text_preview.py` 无法加载。本次不覆盖线上 API 或桌面桥接。
- 218 已有项目管理功能，初始与主分支不同。先以共同基线三方合并，确认对其仅追加 Fast 的 30 行增加 / 6 行删除，两项 Fast 执行测试通过。合入 `9aff6ec` 后，仓库桥接与该保留功能的版本哈希完全一致，两台机器均按最终集成提交暂存。

测试日志及截图位于隔离工作区 `/tmp/workanywhere-codex-fast-20261209/artifacts/codex-fast/`。本次未修改主工作目录原有未提交改动。

## 发布与回滚

网页仅通过受限发布通道更新已提交的 `apps/mobile/index.html`，比对已审核基线哈希，检查登录返回码和 API 哈希不变。

217 / 218 分别暂存 `claude_bridge.py` 与 `native_sessions.py`，通过独立用户服务运行 `deploy_bridge_patch_when_idle.py`。连续两次确认无运行 / 排队任务后才备份并重启。上线前复核原文件哈希，检测到其他发布则停止。健康检查验证原控制能力和 `/models` 的 Fast 能力；失败只回滚代码，保留最新任务状态。

每台机器的暂存目录保留 manifest、实际安装文件、更新脚本和成功后的 `result.json`；备份路径以该结果为准。回滚应在空闲时恢复备份中的两份代码并重启桥接，不使用旧任务状态覆盖新任务。

### 2026-12-09 06:25 发布记录（服务器时间 UTC+8）

- 功能提交 `5a43149`；最终集成版 `2643c74` 已推送 `main` 与 `ship-codex-fast`，保留同时合入的服务器命名与项目管理更新。
- 云端 HTML SHA256：`79cc18e004d29442495f6125fb2984312399f8791e5c1f98106f4c731988b7b4`，发布后再次读取核对一致；API 仍为 `d779c78faa769a94600dd10b727e82c0cdb8d8268d2e286de77f6ab8e326fb94`。登录页发布前后均为 200。
- 云端备份：`/opt/voice-ide-backups/jonty-20261209T062508-f60220/`。
- 218 于 06:25:12 更新成功：31 条会话健康，6 条 Gemini 桌面记录仍可完整导入，8 个 Codex 模型报告 Fast 能力。
- 218 备份：`~/.local/share/workanywhere/backup-20261209-062511-codex-fast-2643c747/`。
- 最终桥接 SHA256：`a5f4336c59c6ff636a0a52f2bc828d6dd494b30538405a5f2695f940b3950284`；原生会话模块：`1ed6089bd52025f131e2a0f1fdea49cf21405e4f32de2f0ae3ba686926170653`。
- 217 此时仍有 2 条运行 / 排队任务，尚未替换代码，Fast 入口暂不显示；独立更新服务正在等待连续两次空闲，最长三小时。若期间其他发布修改了桥接，哈希检查会阻止覆盖。
- 两台机器暂存目录：`~/.local/share/workanywhere/deploy-codex-fast-2643c74/`。更新单元：`workanywhere-codex-fast-2643c74.service`。查看该目录的 `result.json` 或 `journalctl --user -u workanywhere-codex-fast-2643c74.service --no-pager` 可确认后续状态。
