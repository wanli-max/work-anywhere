# 在 217 开发 Work Anywhere

源码目录：`/home/jghuang/work-anywhere`。该目录是当前开发版本的独立 Git 仓库，包含尚未提交到原开发仓库的最新修复。

在手机工作区选择 Codex、Gemini 或 Claude，再打开 `work-anywhere` 项目即可新建开发会话。三个工具操作同一份源码；避免同时修改同一个文件。

主要入口：

- `apps/mobile/index.html`：手机界面。
- `services/api/app.py`：云端 API 和工作区路由。
- `services/bridge/claude_bridge.py`：217 上的多工具桥接。
- `services/bridge/native_sessions.py`：原生会话历史读取。
- `services/bridge/claude_account.py`：Claude 模型和额度同步。

Python 验证使用 `/home/jghuang/anaconda3/bin/python3`：

```sh
python3 scripts/test_claude_bridge.py
python3 scripts/test_native_sessions.py
python3 scripts/test_claude_account.py
```

浏览器测试脚本支持 `PLAYWRIGHT_MODULE` 和 `CHROME_PATH` 环境变量，默认路径来自原 Windows 开发设备；在 Linux 运行前需指向本机安装的 Playwright 和浏览器。

本目录用于开发；修改不会自动覆盖线上服务。当前运行的桥接位于 `~/.local/share/workanywhere/`，独立配置位于 `~/.config/workanywhere/`。云端发布需要由原管理员安排。源码包不包含管理员私钥、生产密码或其他用户的会话记录。

完成修改后提交到本地 Git，记录验证结果及部署要求，便于合并回主开发版本。目前未配置 GitHub 远端。

## 2026-12-04 卡顿排查与修复

确认并修复的原因：

- 原生 Claude/Codex JSONL 历史在每次刷新时完整重读。增加按文件签名失效的解析缓存，最多保留 8 个会话，估算数据总量上限 8 MiB；追加、替换、截断文件后重新读取。SQLite 历史和 Gemini 的桥接消息仍实时读取。
- 历史解析和 HTTP 响应写入原来持有桥接全局状态锁，会阻塞列表、任务状态和执行进度。现在只在锁内复制状态，文件读取与网络写入均在锁外执行。
- 手机端原来依次等待列表、任务、历史刷新。现在分别跟踪三种请求；慢列表或任务请求不会阻止当前会话继续同步，同类请求仍合并。GET 在 15 秒后超时，读取失败后延迟 3 秒重试；恢复 SSE 连接时主动同步。任务提交不自动重试。

实测样本为本机一份 41.4 MB 的 Codex 历史，676 条可见消息：旧服务最近消息接口三次耗时 439.3、389.9、438.2 ms；新代码在隔离的本地 HTTP 服务中缓存命中后五次耗时 34.74、2.35、1.96、2.03、1.96 ms，中位数 2.03 ms，返回内容与旧解析结果一致。首次读取或文件变化仍需完整解析，测试不包含公网链路、手机渲染或模型首字延迟，不能视为整段响应的加速比例。

验证命令：

```sh
/home/jghuang/anaconda3/bin/python3 -m unittest discover -s scripts -p 'test_*.py'
/home/jghuang/anaconda3/bin/python3 -m unittest discover -s services/runner -p 'test_*.py'
node scripts/test_mobile_jobs.cjs
node scripts/test_mobile_sync.cjs
node scripts/test_mobile_markdown.cjs
node scripts/test_mobile_models.cjs
node scripts/test_mobile_providers.cjs
node scripts/test_activity_popup.cjs
git -c core.whitespace=cr-at-eol diff --check
```

浏览器检查需设置 `PLAYWRIGHT_MODULE` 和 `CHROME_PATH`；本次使用 Playwright 1.58.2 和本机 Chromium。新增测试覆盖历史缓存失效、慢历史不阻塞列表、列表和任务同时阻塞时连续同步两次消息、请求合并、读取失败恢复及 GET 超时。Windows 桥接的模型投递测试在 Linux 下模拟 `CREATE_NO_WINDOW`，不修改实际 Windows 进程启动行为。

发布涉及三份运行文件：

- 本机：将 `services/bridge/claude_bridge.py`、`services/bridge/native_sessions.py` 发布到 `~/.local/share/workanywhere/`，在无运行任务时重启 `workanywhere-claude.service`。
- 云端：由管理员将 `apps/mobile/index.html` 发布到 `/opt/voice-ide/apps/mobile/index.html`，再刷新手机页面。云端 API 本次没有改动。

本次仅修改和验证开发仓库，未覆盖运行文件、重启桥接或发布云端。排查会话本身由桥接服务执行，立即重启会中断它。部署前备份上述运行文件；回滚时恢复文件并在无运行任务时重启桥接。

仍存在的延迟来源：设备按顺序执行任务，长任务会推迟后续任务；本机原生会话发现间隔为 4 秒；模型和公网链路延迟未在本次测量中定位。

## 2026-12-04 真流式输出（Gemini / Codex / Claude）

排查确认“回复突然整段窜出来”的 4 层原因：

- **Gemini（`agy`）**：`agy -p ... --output-format stream-json` 本身已逐块输出 `step_update`（`step_type: agent_response`, `text_delta`），但桥接原先只监听 `init` 和最后的 `result`，丢弃了全部中间增量。
- **Codex**：`codex exec --json` 仅在整条消息完成后输出 `item.completed`，不发送 token 增量。改为通过 `codex app-server --stdio`（`initialize` → `thread/start` 或 `thread/resume` → `turn/start`）接收实时 `item/agentMessage/delta`。
- **Claude Code**：原先缺少 `--include-partial-messages`，仅在整段生成后发送 `assistant` 事件。开启后实时解析 `stream_event` 中的 `content_block_delta`（`text_delta`）。
- **传输与前端渲染**：原先每次变化都写盘 `state.json` 后通过 SSE 只发布尔标记 `changes`，前端防抖 120 ms 再发 GET 拉取历史（且原生会话会读取仅含完整消息的磁盘记录），并整块替换气泡 DOM。现改为：
  - 桥接通过现有 `/events?thread=<id>` SSE 直接推送内存中的 `event: stream`（`delta` / `snapshot` / `done` / `clear`），逐 token 不写盘、不触发 HTTP GET 往返，慢客户端自动合并连续增量；同时在 `GET /threads/<id>` 叠加当前进行中的实时片段，避免切屏或刷新丢字。
  - 前端监听 `stream` 事件并按 ~35 ms / 动画帧节流原地更新气泡 Markdown，自动跟随底部但尊重用户上滑阅读；流结束后在历史同步时按 ID 或文本原地对齐（兼容 Codex rollout 历史 ID），无重复气泡。
  - 云端 `services/api/app.py` 的 `/api/codex/events` 已逐行透传并设置 `X-Accel-Buffering: no`，本次无需改动云端 API。

验证结果（全部通过）：

- `/home/jghuang/anaconda3/bin/python3 -m unittest discover -s scripts -p 'test_*.py'`（25 项通过，新增 Gemini/Claude/Codex 流式 SSE、历史叠加、重连 snapshot、跨会话隔离用例）
- `/home/jghuang/anaconda3/bin/python3 -m unittest discover -s services/runner -p 'test_*.py'`（1 项通过）
- Playwright 浏览器测试（7 项通过，新增 `scripts/test_mobile_streaming.cjs` 真实 `EventSource` 端到端验证）
- `git -c core.whitespace=cr-at-eol diff --check` 无告警

部署要求（本次仅提交到开发仓库，未覆盖运行中服务，避免中断当前会话）：

- 本机：将 `services/bridge/claude_bridge.py`（及上次未发布的 `services/bridge/native_sessions.py`）发布到 `~/.local/share/workanywhere/`，在无运行任务时重启 `workanywhere-claude.service`。
- 云端：由管理员将 `apps/mobile/index.html` 发布到 `/opt/voice-ide/apps/mobile/index.html` 后刷新网页。

## 2026-12-04 全仓排查与稳定性/流畅度升级

全仓检查并修复以下问题：

- **原生会话与 SQLite（`services/bridge/native_sessions.py`）**：
  - 修复多处 `with sqlite3.connect(...)` 未显式关闭连接导致的 FD 泄漏（改为 `contextlib.closing`）。
  - 修复 `gemini_history()` 重复发送短消息（如“继续”）时从首次匹配截断中间历史的问题，改为按尾部后缀对齐。
  - 按数据源隔离 `discover()` / `gemini_discover()` 异常，并清理已删除会话的元数据缓存。
- **217 桥接（`services/bridge/claude_bridge.py`）**：
  - 升级为按会话串行、跨会话最多 4 并发执行（`claim_job` + 多 worker），输出 `runtime_phase`（`running` / `waiting` / `idle`），不同工具与会话不再互相阻塞。
  - 修复 Codex `app-server` 收到未预期服务端请求时可能死锁的问题，立即返回 `-32601` 错误响应。
  - 捕获子进程 `stderr` 尾行与 CLI 返回的错误原因，失败提示更明确；自动裁剪超过 200 条的旧已完成任务，防止 `state.json` 无限膨胀；读取原生历史捕获 `sqlite3.Error` 自动降级；HTTP 服务启用 `daemon_threads` 和 `allow_reuse_address`。
- **云端 API / 账号额度 / 桌面桥接 / iOS**：
  - `services/api/app.py`：非 JSON 的桥接 HTTP 错误不再抛 500，`/api/codex/events` 读令牌异常归入 503，`events.jsonl` 容忍半行写入，支持 `VOICEIDE_ALLOWED_ORIGIN` 环境变量并启用 `daemon_threads`。
  - `services/bridge/claude_account.py`：容错异常 `resets_at` 时间戳与缺失凭据字段。
  - `services/bridge/desktop_bridge.py`：启用 `daemon_threads` 和 `allow_reuse_address`。
  - `apps/ios/Working996/WebAppModel.swift`：补齐 `createWebViewWith`，修复 iOS 端点击 `target="_blank"` Markdown 链接无响应问题。
- **网页端（`apps/mobile/index.html`）**：
  - 修复桌面端切换 AI 工具时右侧仍残留旧工具聊天内容和旧 SSE 订阅的问题；SSE 重连后立刻恢复标题栏同步状态。
  - 输入框支持自动换行与多行自增高（最高 132px），支持 `Ctrl/Cmd+Enter` 快捷提交与确认。

## 2026-12-04 续聊误拒、额度同步与 Gemini 提问可见性修复

全仓检查中复现并修复三个问题（仅改动 `services/bridge/claude_bridge.py`、`services/bridge/claude_account.py` 及对应测试）：

- **Claude 刚回复完立即续聊被拒绝**：原生会话发现以“会话文件 12 秒内被修改”判断 Claude 正在本机其他程序中运行，而桥接自己执行的一轮也会写这个文件。结果一轮结束后的约 12 秒内，侧边栏重新显示“运行中”，立即执行和排队执行都返回 409“这条会话正在本机工具中运行”。现在桥接在每轮结束时记录 `bridge_finished_at`，早于该时间的文件改动不再算作外部运行。此规则只用于 Claude 的文件时间推断；Codex 和 Gemini 自身上报的运行状态照常生效，避免与其他客户端同时写同一会话。
- **额度同步线程可能停止或卡死**：后台额度循环没有异常保护，任一来源返回意外格式（如 JSON 数组）就会让线程退出，之后三家额度都不再更新，也不会标注过期。读取 Codex 额度时 15 秒超时只在收到输出时才检查，`app-server` 不输出时会无限等待。现在循环按来源分别捕获异常；三家额度刷新遇到任何异常都保留上次结果并标注过期；Codex 改为后台读取加真正的截止时间，超时立即结束进程；Claude 模型列表格式异常不再跳过随后的额度刷新。
- **Gemini 提问出现在进程命令行**：原先以 `agy -p <提问>` 传入，217 为多人共用机器且 `/proc` 未隐藏其他用户进程，任何本机用户都能用 `ps` 看到完整提问；以 `-` 开头的提问还会被 `agy` 当作参数拒绝。现改为 `--input-format stream-json`，从标准输入发送 `{"event":"user","message":{"role":"user","content":...}}`。已用本机 `agy` 实测新建与 `--conversation` 续聊，输出事件与原来一致。

验证结果：

- `/home/jghuang/anaconda3/bin/python3 -m unittest discover -s scripts -p 'test_*.py'`（44 项通过，新增 10 项：桥接执行结束后的状态、外部运行仍拦截、Codex 显式运行状态不被忽略、Gemini 提问走标准输入、额度循环异常后继续、三家额度异常标注过期、Codex 无响应超时退出并结束进程、模型列表异常不影响额度刷新）。新增测试均先确认在修复前失败。
- `/home/jghuang/anaconda3/bin/python3 -m unittest discover -s services/runner -p 'test_*.py'`（1 项通过）
- `git -c core.whitespace=cr-at-eol diff --check` 无告警
- 本次未改动网页端，浏览器测试沿用上次结果。注意：在 217 上运行浏览器测试需设置 `PLAYWRIGHT_MODULE`（如 `/tmp/workanywhere-browser-check/node_modules/playwright`）和 `CHROME_PATH`（如 `~/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome`），否则默认指向 Windows 路径而无法启动。

部署要求：

- 本机：将 `services/bridge/claude_bridge.py`、`services/bridge/claude_account.py` 发布到 `~/.local/share/workanywhere/`，在无运行或排队任务时重启 `workanywhere-claude.service`（服务为 `KillMode=control-group`，重启会结束桥接启动的全部 AI 进程）。
- 云端：无改动。
- 部署后在手机上发送一条 Gemini 消息确认；开发环境的自动模式不允许带 `--dangerously-skip-permissions` 实测，完整命令尚未在真实 `agy` 上端到端运行。

## 2026-12-04 Claude 额度接口限流后自动放慢

部署上一项修复时，Claude 额度接口 `/api/oauth/usage` 返回 HTTP 429 约两分钟，之后自行恢复。该接口也被本机 Claude Code 会话自己调用；桥接每分钟查询、重启时立即查询，再加上同账号其他会话的查询，短时间内请求过多会被临时限流。具体限流规则未公开。

`services/bridge/claude_account.py` 的处理：

- 收到 429 后暂停查询 5 分钟；连续 429 时暂停时间翻倍（5、10、20 分钟），最长 30 分钟。
- 响应带有数字形式的 `Retry-After` 且更长时，按其等待（最多 1 小时）。
- 读取成功后恢复每分钟一次，暂停时间重置。
- 其他失败（网络、登录、格式异常）不受影响，仍在一分钟后重试。
- 限流期间保留上次结果并标注过期，错误说明为“Claude 额度接口限流，N 分钟后重试”。

验证：在仅包含本次改动的干净副本（已提交版本 + `claude_account.py` 及其测试）中运行 `/home/jghuang/anaconda3/bin/python3 -m unittest discover -s scripts -p 'test_*.py'`，48 项通过，新增 4 项（429 后暂停 5 分钟、连续限流翻倍且封顶并在成功后重置、遵守更长的 `Retry-After`、其他失败仍一分钟重试）。新增测试先确认在修改前失败；去掉翻倍、成功重置或 `Retry-After` 任一处理都会使测试失败。runner 测试 1 项通过，`git diff --check` 无告警。

部署要求：只需将 `services/bridge/claude_account.py` 发布到 `~/.local/share/workanywhere/`，在无运行或排队任务时重启 `workanywhere-claude.service`。云端无改动。

## 2026-12-04 桥接重启后沿用上次 Claude 额度

上一项部署后，桥接重启时的第一次 Claude 额度查询再次遇到 429（自动暂停 5 分钟后于 23:32:40 恢复）。重启会丢失内存中的额度和查询节奏，新进程立即查询，容易与旧进程刚做过的查询以及本机 Claude Code 的查询撞在一起。

现在 `ClaudeAccount` 每次查询额度后，把上次额度、上次查询时间、限流暂停截止时间和当前暂停时长写入 `~/.config/workanywhere/claude-usage.json`（与 `state.json` 同目录，权限 0600，先写临时文件再替换）。桥接重启时读取该记录：

- 手机立即显示上次的额度数字，保留其“已过期”标记。
- 沿用旧进程的节奏：一分钟内刚查过就不立即查询；处于限流暂停中则继续等待，连续限流的翻倍也接着计算。
- 记录缺失、损坏或格式不符时忽略，按首次启动处理；写入失败不影响查询。

改动：`services/bridge/claude_account.py`（记录读写）；`services/bridge/claude_bridge.py` 仅第 35 行，为 `ClaudeAccount` 传入记录路径。该文件使用 CRLF 换行，提交和部署的版本为上次提交版本加这一行，不包含工作区中其他会话尚未提交的改动。

验证：在干净副本（已提交版本 + 本次改动）中运行 `/home/jghuang/anaconda3/bin/python3 -m unittest discover -s scripts -p 'test_*.py'`，51 项通过，新增 3 项（重启后立即显示上次额度且保持一分钟节奏、重启后继续限流暂停并接着翻倍、记录损坏时忽略）。前两项先确认在修改前失败；只在成功时保存记录、重启时只恢复数字不恢复时间，均会使测试失败。runner 测试 1 项通过，`git diff --check` 无告警。

部署要求：发布 `services/bridge/claude_account.py` 和 `services/bridge/claude_bridge.py`（取已提交版本），在无运行或排队任务时重启 `workanywhere-claude.service`。首次重启时尚无记录，会照常查询一次；之后的重启即可沿用记录。云端无改动。

## 2026-12-05 新 logo：开口轨道

网页侧栏和空白页的字母「W」、iOS 的「WA」换成「开口轨道」：一条右上方开口的圆形轨道，缺口里有一颗卫星圆点，中间是终端提示符 `>_`。第一版「光标星球」（实心星球镂空经线椭圆）上线前被用户否掉，没有发布。设计见 `docs/superpowers/specs/2026-12-05-logo-redesign-design.md`。

- 网页：形状以 SVG data URI 写在 `:root` 的 `--brand-mark`，用 CSS `mask` 裁出形状，再用主题的 `--text-gradient` 填色，所以和「Anywhere」文字同色、换主题自动变色；没有底板。新增随主题切换的标签页图标（`#favicon`，首帧前由 `#themeBoot` 设置，切换时由 `applyTheme` 更新）。不新增服务器文件，发布方式不变。
- iOS：图标源文件是 `apps/ios/AppIcon.svg`（渐变底 + 白色轨道），用 `node scripts/render_app_icon.cjs` 渲染成 `AppIcon.png`；`create_project.py` 不再依赖 Pillow。新图标需要在 Xcode 重新编译安装后才会出现在手机上。
- 测试：新增 `scripts/test_mobile_logo.cjs`、`scripts/test_app_icon.py`。

验证：Python 测试 63 项通过（新增 2 项），16 个浏览器测试全部通过；三套主题 × 1440/390 截图自查，侧栏和空白页元素位置与改动前逐一比对一致；`git diff --check` 无问题。

部署要求：只发布 `apps/mobile/index.html`，bridge 不重启。先合并到 main，再运行无参数的 `scripts/publish_cloud.py`，确认线上与本地只有 `apps/mobile/index.html` 不同，然后在 main 上运行 `scripts/publish_cloud.py --deploy --from-head`，避免把未提交或无关的改动带上线。

## 2026-12-05 删掉的项目和会话不再留在列表里

217 上的 `~/academic_points` 删除后，手机上仍能看到这个项目。原因有两个：桥接把发现过的本机会话记在 `~/.config/workanywhere/state.json` 里，原始会话文件或项目目录删掉后，这条记录从不清理；Codex 自己的会话库里也还有一条指向该目录的会话，每次刷新都会被重新导入。

现在的规则：

- 发现本机会话时（`native_sessions.discover()` 与 `gemini_discover()`），跳过项目目录已不存在的 Claude、Codex、Gemini 会话。Codex 和 Gemini 的原始记录不动，目录重新出现后会再次列出。
- `refresh_native()` 每轮从状态里去掉两类会话：项目目录已不存在的会话；从本机导入、且原始会话文件已删除的会话（例如 Claude Code 按期清理的旧记录），这类会话已无内容可看、无法续聊。
- 只凭“确实不在了”删除：某一轮发现结果缺了某条会话（数据库被锁、读取出错）不算。网页新建的会话自己保存了消息，原始文件没了也保留。有运行中或排队任务的会话等任务结束后再处理。

部署时按当时的状态预演，会去掉 7 条会话：`academic_points` 下 Claude、Codex 各 1 条，以及目录早已删除的 `~/.openclaw`（2 条）、`~/trading`（1 条）、`~/others/MiniTrading`（2 条）下的 Codex 会话。

改动：`services/bridge/native_sessions.py`（新增 `project_root()`，发现时要求目录存在）；`services/bridge/claude_bridge.py`（新增 `thread_gone()`，`refresh_native()` 末尾清理）。两个文件保持 CRLF 换行。

验证：`/home/jghuang/anaconda3/bin/python3 -m unittest discover -s scripts -p 'test_*.py'` 68 项通过，新增 7 项。其中 4 项（Claude/Codex 与 Gemini 跳过已删目录、清理目录已删的会话、清理原始文件已删的导入会话）先确认在修改前失败。另外 3 项保护用例（发现结果缺失但文件仍在、网页新建会话的文件没了、有排队任务）在修改前本就通过，改用变异检验：把规则改成“发现结果里没有就删”、“原始文件没了就删（不分来源）”、“不看任务状态”，分别会使对应用例失败。runner 测试 1 项通过；`git -c core.whitespace=cr-at-eol diff --check` 无告警。

部署要求：发布 `services/bridge/claude_bridge.py` 和 `services/bridge/native_sessions.py` 到 `~/.local/share/workanywhere/`，在无运行或排队任务时重启 `workanywhere-claude.service`。云端无改动。

已部署（2026-12-05）：217 与 218 都已发布并重启，部署前两台机器运行的都是 main 上的版本。217 去掉了上述 7 条会话；218 去掉了 1 条（Codex，`~/Part2_Simulation`，目录已不存在）。两台机器的备份都在 `~/.local/share/workanywhere/backup-*-drop-gone-sessions/`，含部署前的 `state.json`。

## 2026-12-05 终端里正在运行的会话不再显示「排队发送」

会话正在本机终端或编辑器里运行时（桥接判断为 `external_active`：Claude 是会话文件 12 秒内有写入，Codex 是最新一轮未结束），桥接会拒绝网页发来的任何消息，排队也不行（「这条会话正在本机工具中运行，请等待完成后再续聊」）。但列表只告诉网页“运行中”，网页分不出这是网页自己的任务还是终端里的运行，于是照样显示「排队发送」，点了才报错。

现在桥接在会话列表里给这类会话加上 `external_active: true`。CLI 工作区的网页看到它时，在输入框上方显示提示（沿用 `.handoff-note` 样式），发送按钮显示「终端运行中」并禁用，Enter 也不发送，输入框里的内容保留；运行结束后下一次刷新列表即恢复。网页自己的运行中任务不受影响，仍显示「排队发送」。Windows Codex Desktop 页面不变。

改动：`services/bridge/claude_bridge.py`（`snapshot()` 输出 `external_active`）；`apps/mobile/index.html`（`#terminalNote`、`refreshComposerMode()` 设置按钮状态，`submitDirect()` 结束时重新计算按钮状态，避免发送完成后把禁用的按钮重新点亮）。index.html 保持 CRLF 换行。

验证：新增的桥接测试（列表区分本机工具运行与网页任务运行）和 `scripts/test_mobile_cli_send.cjs` 新增段落（按钮禁用、Enter 不发送、运行结束后恢复、切到其他会话恢复）都先确认在修改前失败。Python 测试 71 项、浏览器测试 19 个全部通过。未截图检查外观。

已部署（2026-12-05）：217 与 218 都发布了 `services/bridge/claude_bridge.py` 并在无运行或排队任务时重启，部署前两台运行的都是 main 上一版（14f5610），备份在 `~/.local/share/workanywhere/backup-20261205T170356-terminal-busy/`。重启后 217 的桥接立即把几条正在终端里运行的 Claude 会话标为 `external_active`（会话文件 10 秒内有写入）。云端用 `scripts/publish_cloud.py --deploy --from-head` 在 main（df34df6）上发布，发布前确认线上只有 `apps/mobile/index.html` 与 main 不同；云端备份 `jonty-20261205T170514-498e27`。

## 2026-12-05 CLI 工作区恢复顶部工具切换

「CLI 模式简化」（`dabe0b5`）在 CLI 工作区隐藏了侧栏顶部的 Codex / Gemini / Claude 切换栏，会话列表改为三个工具按文件夹合并。Jonty 要求恢复原样：保留顶部三个按钮，列表只列当前选中工具的会话。

现在 CLI 工作区：

- 侧栏顶部显示工具切换栏，未就绪的工具不可点；选中的工具记在 `localStorage` 的 `workanywhere-provider`，新建会话对话框默认选它。
- 项目分组只列当前工具的项目，仍按文件夹分组（同名文件夹显示上级目录），折叠只数当前工具的文件夹；搜索只搜当前工具。
- 「正在运行」「已结束 · 未读」两个分区和手机返回按钮上的未读数仍覆盖所有工具。
- 刷新、运行摘要按钮和侧栏底部仍隐藏，新建会话仍在一个对话框里选工具、项目和模型。Windows Codex 桌面版工作区不变。

改动：`apps/mobile/index.html`（不再隐藏 `#providerSwitch`；`visibleProjects()` 在 CLI 工作区按当前工具过滤；侧栏按文件夹分组时只用当前工具的项目；侧栏重绘指纹中的折叠集合也按当前工具计算）；`apps/mobile/README.md`。

验证：改写 `scripts/test_mobile_providers.cjs`、`scripts/test_mobile_cli_list.cjs`、`scripts/test_mobile_project_fold.cjs` 的 CLI 部分，三者先确认在修改前失败（切换栏不可见）。折叠测试新增一项：当前工具的折叠集合变化而所有工具合计的折叠集合不变时侧栏要重绘；把指纹改回按所有工具计算会使该项失败。20 个浏览器测试全部通过（Playwright 1.58.2，本机 Chromium），Python 测试 70 项通过；桌面 1280 与手机 390 宽度截图检查切换栏显示正常。

部署要求：只发布 `apps/mobile/index.html`，桥接不重启。

## 2026-12-05 返回列表后发送失败，列表上会提示

手机上发出回复后马上点「‹ 会话」回到列表，如果这次发送失败，错误原来写在已经看不见的输入框上方。再打开那条会话时，`showThread()` 会清空错误和输入框，所以错误看不到，写的内容也丢了。

现在：

- 发送失败时如果没有打开任何会话（手机回到了列表，或电脑上没选会话），侧栏顶部、工具栏上方出现提示「发送失败：原因（会话「X」）。点这里回到这条会话，内容还在。」，点它打开那条会话。
- 发送失败时已经离开原会话的，不管当时在列表还是在别的会话，没发出去的内容都会记下来，再打开原会话时放回输入框，上方显示失败原因。只放回一次。
- 失败时正开着别的会话，照旧在那条会话的输入框上方显示错误并写明是哪条会话，列表上不再重复提示。
- 返回列表后发送成功的，不显示任何提示。

改动：`apps/mobile/index.html`（`#sendFailure` 及 `.compose-error.send-failure` 样式；`failedSends`、`showListFailure()`；`submitDirect()` 失败分支；`showThread()` 打开时放回内容）。保持 CRLF 换行。

验证：新增 `scripts/test_mobile_cli_send_failure.cjs`（手机尺寸：回到列表后失败有提示、点提示或从列表打开都能放回内容、放回只一次、重发正常、成功不提示、失败时开着别的会话），修改前在等待提示处失败。Python 测试 71 项、浏览器测试 20 个全部通过；`git -c core.whitespace=cr-at-eol diff --check` 无告警。三套主题下的手机截图已检查，提示与工具栏、搜索框左右对齐。

已部署（2026-12-05）：只发布网页，桥接不重启。发布前线上 `index.html` 是 74a5ee5（另一会话已发布的工具栏改动），其余文件与 main 一致；在 main（af79872）上用 `scripts/publish_cloud.py --deploy --from-head` 发布，发布后线上四个文件都与 af79872 一致。云端备份 `jonty-20261205T171733-cf5af7`。

## 2026-12-05 完成提醒也跟随当前工具

顶部恢复 Codex / Gemini / Claude 切换后，项目和搜索已经按工具筛选，但「正在运行」「已结束 · 未读」、最近会话弹窗与未读数量仍汇总所有工具，导致切到 Codex 仍会看到 Claude 或 Gemini 的完成任务。

现在这些入口统一使用 `visibleThreadEntries()`，与项目列表的 `visibleProjects()` 采用相同范围。手机返回键只统计当前工具的其他未读会话；全局未读记录仍保留，切换工具后可继续查看其他工具的提醒。Windows Codex Desktop 工作区仍显示本工作区全部项目。

改动仅涉及网页筛选逻辑和说明。`scripts/test_mobile_cli_list.cjs` 加入三个工具各自的完成任务、同目录下不同工具的运行任务，覆盖切换、刷新、未读数量、最近会话及跨工具未读保留；修改前确认会混入 Codex 的运行任务而失败。CLI 列表、工具切换、侧栏、最近会话弹窗、项目折叠五组浏览器检查通过，`git -c core.whitespace=cr-at-eol diff --check` 通过。

部署只需发布 `apps/mobile/index.html`，不重启桥接。

已部署（2026-12-05）：在 main（`8a5ccbd`）上通过 `scripts/publish_cloud.py --deploy --from-head` 发布；发布前确认只有 `apps/mobile/index.html` 与线上不同，发布后重新读取线上哈希，四个发布文件均与该提交一致。云端备份 `jonty-20261205T173650-05e859`，217 桥接进程未重启。

## 2026-12-05 发布 217/218 切换

把 `machine-switch` 分支合进 main（`694f6ec`）。合并 main 时，`api()` 与浏览器登录改动冲突，两边都保留：请求仍按机器路由，遇到 401 并带登录页标记时跳转到 `/login`。`machineUrl()` 只给 `/api/codex/` 路径加 `machine` 参数，`/api/auth/*` 不受影响。

验证：Python 测试 81 项（`scripts`）及 `services/api`、`services/runner` 全部通过；21 个浏览器测试通过（需设置 `PLAYWRIGHT_MODULE=/tmp/workanywhere-browser-check/node_modules/playwright` 和 `CHROME_PATH`）；`scripts/test_web_login.py` 用真实 Nginx 和浏览器跑通。

已部署（2026-12-05）：发布前确认线上 7 个文件都与 main（`c23d1a6`）一致、发布基线也是最新的，这次只有 `index.html` 和 `app.py` 变化。在 main（`694f6ec`）上用 `scripts/publish_cloud.py --deploy --from-head` 发布，服务端重启了 API 并通过健康检查，返回的 7 个哈希都与该提交一致。云端备份 `jonty-20261205T191314-75aad4`。main 工作区里另一会话未提交的设置按钮改动没有发布，仍保留在工作区。

新代码兼容单机配置，管理员改 `/etc/voiceide-workspaces.json` 之前页面没有变化。218 接入还差云端隧道、令牌和账号配置，见 `docs/claude-218.md`。

## 2026-12-05 发布项目归档、会话预加载、5 小时额度和设置按钮

三个功能各在自己的分支开发（`project-archive`、`session-preload`、`usage-windows`），设计见 `docs/superpowers/specs/2026-12-05-project-archive-design.md`、`2026-12-05-session-preload-design.md`、`2026-12-05-usage-windows-design.md`。归档和预加载都合入了 main 的多机器切换：归档标识在第一台机器上不变，其他机器加 `<机器 id>:` 前缀；预加载切换机器时清空预取队列，迟到的回答丢弃。另一会话留在 main 工作区的设置按钮改动（移到侧栏底部）按 Jonty 的要求一并提交（`d8b3b40`）。

三个分支在 `integrate` 分支上合并，冲突两处：切换机器时同时清空预取队列和额度区；列表读取成功后启动预取，离线时照样读入归档列表。独立审查找出 6 个问题，均已修复：过期缓存只取最后一页会留下缺口（改为整页替换）；Codex 会话每 4 秒整份提前读（改为文件静止后才读）；原地重写只比对读取位置前 64 字节（加比对文件开头）；已删除的会话文件要等淘汰才关闭（刷新时关闭）；IndexedDB 打开无回应时预取停住（2 秒超时）；大文件首次读取内存峰值约 3 倍（改为分块）。

验证：Python 测试 104 项（`scripts`）及 `services/api`、`services/runner` 全部通过；23 个浏览器测试通过（`test_web_login.cjs` 由 `test_web_login.py` 调用时通过）。217 实测 23–27MB 的 Claude 会话：整份重读 0.5–0.96 秒，文件不变时 0.06 毫秒，追加后 0.4–0.7 毫秒，结果与整份重读一致（本机全部 Claude 会话逐个比对）。

已部署（2026-12-05）：main（`3668a34`）用 `scripts/publish_cloud.py --deploy --from-head` 发布。发布前确认线上文件都来自 main 的历史版本（`index.html` 为 `ee547ef`），发布基线过期，先 `--prepare` 再发布；返回的 8 个哈希都与该提交一致，云端备份 `jonty-20261205T210036-42f412`。218 桥接换上 `claude_bridge.py`、`native_sessions.py` 后重启，备份 `~/.local/share/workanywhere/backup-20261205T210053-session-preload/`。217 桥接由 `~/.local/share/workanywhere/deploy-bridge-when-idle.sh`（经 `systemd-run --user` 启动）在没有运行中任务时备份、替换并重启，日志在同目录的 `deploy-*.log`：网页会话本身是桥接的子进程，不能在会话里直接重启桥接。

## 2026-12-05 命令输出折叠

会话里连续的工具调用（命令、读文件、改文件等）默认合成一行摘要，例如「运行了 5 条命令 · 读了 2 个文件」。点摘要后每项显示一行，点某一项才显示完整命令和输出；会话运行中，最后一组显示「正在运行 · 当前命令」。对所有工具和两种后端都生效。设计见 `docs/superpowers/specs/2026-12-05-command-fold-design.md`，计划见 `docs/superpowers/plans/2026-12-05-command-fold.md`。

改动：只改 `apps/mobile/index.html`。命令气泡仍是 `#messages` 的直接子元素，每组前插入 `.command-group` 按钮，组员用 `data-fold`（`hidden`、`line`、`open`）表示状态；`foldCommands()` 由 `#messages` 上的 `MutationObserver`、`updateBubble()`（命令消息）和 `renderActivity()` 触发。高度变化后自己恢复滚动位置（Safari 没有滚动锚定）：停在底部就滚回底部，否则以顶边在屏幕内的第一条消息为锚点。不以只露出一条边的消息为锚点，因为新摘要行可能正好插在它下面。展开的行用负上边距贴近摘要行；hover 背景只在有鼠标的设备上显示。保持 CRLF 换行。

验证：新增 `scripts/test_mobile_command_fold.cjs`（手机 CLI 工作区与电脑 Windows 工作区：分组与摘要、展开与单项输出、选中文字不收回、键盘、重新渲染保留状态、切换会话收起、运行中提示、停在底部、加载更早消息时视口不动）。去掉恢复滚动的那一行，测试报告位移 640px。`scripts/test_mobile_jobs.cjs` 在 Node vm 里运行页面脚本，补上了 `MutationObserver` 和 `queueMicrotask`。Python 测试、22 个浏览器测试、`test_web_login.py` 全部通过；手机和电脑、浅色和深色主题截图检查过。

main 上原本就有的两个滚动问题，与折叠无关，当时没有改（已在下文「滚动位置修复」中修复）：

- 打开长会话后不在最底部：屏幕外的气泡用 `content-visibility:auto`，按 84px 估算高度，真实高度算出来后底部位置会变。同样 60 条消息的测试会话，main 上离底部 988px，折叠后 71px（大部分命令气泡已隐藏，估算误差变小）。
- 加载到最早一页时，「加载更早的消息」按钮隐藏，视图上移约 52px。

部署只需发布 `apps/mobile/index.html`，桥接不重启。

已部署（2026-12-05 21:48）：在 main（`beec94d`）上用 `scripts/publish_cloud.py --deploy --from-head` 发布，只有 `apps/mobile/index.html` 变化，返回的 8 个哈希都与该提交一致。发布前发现线上 `index.html`（sha256 `ba17c036…`）已不是 21:00 发布的 main 版本，本机所有提交、worktree 和 GitHub `origin` 里都找不到它，其余 7 个文件仍与 main 一致；推测是从这台机器以外发布的。Jonty 要求更新后，用 `--prepare` 接受当时的线上版本再发布，被替换的文件在云端备份 `jonty-20261205T214841-ec32ed` 里，需要时由管理员取回合并。

## 2026-12-05 滚动位置修复

修了两个滚动问题：打开长会话时不在最底部；往上加载到最早一页时画面会跳。查下来有三个原因，各修一处：

- **「停在底部」只滚一次**：页面只在画出消息时滚到底一次，之后内容或可视区域再变高或变矮（输入框上方出现提示、输入框变高、高度晚到），就离开了底部，`stickToBottom` 却仍为 true。现在用 `ResizeObserver` 观察 `#history`、`#messages`、`#live`，只要还处于「停在底部」，大小一变就重新滚到底；用户已往上翻时不动。
- **「加载更早的消息」按钮隐藏太晚**：加载到最早一页时，代码先按新增内容补偿滚动位置，之后才隐藏按钮（32px 加 20px 间距），画面上移 52px。现在先切换按钮，再测量和补偿。
- **`content-visibility:auto`**：屏幕外的气泡按 84px 估算高度，真实高度出来后画面会移动。Chrome 有滚动锚定，能掩盖这一点；Safari 的滚动锚定直到 2025 年仍不可靠。模拟 Safari（关掉锚定）时，加载最早一页画面跳 745px，打开长会话离底部 2449px。所以去掉了这条规则，并在原位置留注释说明原因。代价：200 条带格式的长回复，在 CPU 降速 4 倍时整页重新排版约 60ms（原来约 10ms），只在打开会话、弹出键盘、旋转屏幕时发生；命令折叠已经让大部分命令气泡不参与排版。

验证：新增 `scripts/test_mobile_scroll_position.cjs`（手机和电脑，关掉 Chrome 的滚动锚定以模拟 Safari）：打开长会话停在底部、输入框变高仍在底部、往上翻后不被拉动、加载最早一页时画面不动。三处修复分别撤掉时，测试分别报告差 26px、跳 52px、跳 745px。`scripts/test_mobile_command_fold.cjs` 去掉了原先绕开这两个问题的写法，改按真实配置测试。`scripts/test_mobile_jobs.cjs` 的 vm 环境补上 `ResizeObserver`。Python 104 项、浏览器 25 个、`test_web_login.py` 全部通过。

部署只需发布 `apps/mobile/index.html`，桥接不重启。

已部署（2026-12-05 22:16）：在 main（`cf447b1`）上用 `scripts/publish_cloud.py --deploy --from-head` 发布。发布前线上与发布基线一致，只有 `apps/mobile/index.html` 变化；返回的 8 个哈希都与该提交一致。云端备份 `jonty-20261205T221626-e18d22`。

## 2026-12-05 后台任务通知和上下文压缩摘要显示为一行提示

Jonty 反映发消息时会冒出一大段「终端消息」。原因是 Claude Code 把两类内容以 user 行写进会话文件：后台代理结束时的 `<task-notification>`（行上有 `origin.kind = "task-notification"`，700–3300 字）和自动压缩上下文的摘要（`isCompactSummary`，1.1–2.8 万字）。`native_sessions` 把它们当成用户消息返回，网页显示成用户气泡；通知在上一轮结束后才写入，所以常在下一条消息发出、网页刷新时出现。

`native_sessions.claude_notice()` 统一识别：通知显示为「后台任务已完成：<代理描述>」「后台任务已停止 · N 个」等，压缩摘要显示为「对话较长，已自动压缩上下文」，都是 `role: 'system'`（网页的灰色小字）；`<command-name>`、`<local-command…>`、`<system-reminder>` 开头的行在完整读取中也隐藏（实时追踪原本就隐藏）。完整读取、增量读取、实时追踪和会话标题都用这一规则。

验证：`scripts/test_native_sessions.py` 新增一项（修改前失败），Python 测试 105 项通过，浏览器测试通过；本机 73 个 Claude 会话完整读取与增量读取 0 处不一致，共识别 159 条提示，没有残留的超长注入消息。

已部署（2026-12-05）：main（`0fbd3f8`）。只改了 `native_sessions.py`，网页不变。218 已替换并重启（备份 `backup-20261205T222553-injected-rows`）；217 由 `deploy-bridge-when-idle.sh 0fbd3f8 injected-rows` 在空闲时替换并重启。Codex 会话里也有类似的注入内容（`# AGENTS.md instructions`、`<environment_context>`、IDE 上下文），这次没有处理。

## 2026-12-05 Codex 会话只显示用户真正发送的内容

Codex 和它的 IDE 插件把上下文以 user 消息写进 rollout：`# AGENTS.md instructions`、`<environment_context>`、`<recommended_plugins>`（可装插件列表）、`<external_codex_apps_open_page>`，以及包住真正问题的 `# Context from my IDE setup: … ## My request:`；回答 Codex 提问时写入 `<send_user_message_question_reply>` 加 JSON。217 上 248 个 rollout 只有 1 个带 `event_msg/user_message`，其余都把这些当用户消息显示；52 个会话标题是「# Context from my IDE setup:…」。

`native_sessions.codex_user_text()` 按段处理（一条消息可能有 2–3 段）：纯上下文段去掉，IDE 包装只留「## My request:」之后的内容，提问回复只显示答案（多个答案分行，列表答案用「、」连接，解析失败显示「已回答问题」）。rollout 完整读取、实时追踪、`thread_history_1.sqlite` 的完整读取和追踪、会话标题都用它。Windows 的 Codex 桌面版走 `desktop_bridge.py`，没有改。

验证：新增一项测试（修改前失败），Python 测试 106 项通过，浏览器测试通过。对 217 全部 248 个 rollout 比对新旧解析：104 条用户消息不变，271 条纯上下文隐藏，416 条去掉包装，没有残留注入内容；助手和系统消息完全一致；82 个 Codex 会话标题都不再以「#」「<」开头。

已部署（2026-12-05）：main（`200c3f2`）。218 已替换 `native_sessions.py` 并重启（备份 `backup-20261205T223359-codex-rows`）；217 原先排队的 `0fbd3f8` 更新任务尚未执行，已停止，改为 `deploy-bridge-when-idle.sh 200c3f2 codex-rows`，空闲时一并更新。

## 2026-12-06 多机器时把连接状态放到机器按钮上

设计见 `docs/superpowers/specs/2026-12-06-machine-status-dots-design.md`。有多台机器时隐藏 logo 下的状态行 `#connection`（文字照常更新，`.status[hidden]` 补了 `display:none`，因为 `.status` 的 `display:flex` 会盖过 `hidden`）。每个机器按钮名字前加 `.machine-dot`：当前机器取 `setConnection()` 最近的状态（`online` 绿、`pending` 灰色闪烁、`offline` 橙），其他机器取后台轮询结果，未知为灰色。离线时文字为「<名> · 离线」；其他机器运行中的「●N」改为「运行 N」。当前机器离线时点它重新读取列表，代替原状态行的「· 重试」。只有一台机器时不变。

验证：`scripts/test_mobile_machines.cjs` 新增断言（状态行隐藏、圆点状态、切换时先 `pending` 后 `online`、「运行 1」、离线文字和点按重试），修改前失败；全部浏览器测试和 Python 测试 106 项通过；亮色、暗色在 390 和 1280 宽度截图检查。

已部署（2026-12-06）：main（`69198fd`）用 `scripts/publish_cloud.py --deploy --from-head` 发布，发布前确认线上文件都与 `8b7f3db` 一致、只有 `index.html` 变化；返回的哈希都与该提交一致，云端备份 `jonty-20261206T010004-bc81b2`。桥接不变。

## 2026-12-06 网页任务不再有 30 分钟上限

`claude_bridge.execute()` 原先给每个任务开一个 1800 秒的 `threading.Timer`，到时对进程组发 SIGTERM，页面只显示「AI 执行未成功」。Jonty 的任务可能跑几小时甚至几天，去掉这个计时器，Claude、Codex、Gemini 都适用。任务结束、出错时照旧清理进程组。

注意：网页和桥接目前都没有「停止任务」的功能；卡住的任务只能在机器上结束进程，或重启桥接（会结束该机器上所有运行中的任务）。默认最多同时 4 个任务（`max_workers`，上限 8），长任务会一直占着名额，其余任务排队。`deploy-bridge-when-idle.sh` 最多等 3 小时空闲，不会打断长任务；直接重启桥接则会。

验证：`scripts/test_claude_bridge.py` 新增一项（修改前失败：任务完成但启动了计时器），Python 测试 107 项通过。

已部署（2026-12-06）：main（`8edfa72`）。218 已替换 `claude_bridge.py` 并重启（备份 `backup-20261206T011059-no-job-timeout`）；217 由 `deploy-bridge-when-idle.sh 8edfa72 no-job-timeout` 在空闲时替换并重启。

## 2026-12-06 Gemini 历史读完整记录

检查 Gemini（Antigravity CLI `agy`）的接入时发现：217 上 9 个 Gemini 会话里有 7 个，页面上看不到任何工具调用和 Gemini 在工具调用之间写的说明，每轮只剩最后一条回复。例如「Work Anywhere 开发会话」原始记录里有 179 次工具调用，页面上一条也没有。原因是历史优先读 Antigravity 的搜索索引（`conversation_summaries.db` 的 `conversations_fts`），索引里每轮只有文字；完整的 `transcript.jsonl` 只用来补索引还没收录的最新几步。

其他方面正常：桌面版会话接续已有专门处理（12-04、12-05 那 3 次 `trajectory not found` 都在处理加上之前）；运行中的实时输出完整；两台机器 `agy usage --json` 都正常；最近 24 小时 bridge 没有 Gemini 报错。

改动（`services/bridge/native_sessions.py`，桥接侧，网页不变）：

- 历史以 `transcript.jsonl` 为准：用户消息、中间说明（commentary）、每轮最后一条回复（final_answer）、工具调用（命令摘要，和 Claude、Codex 历史一样不带输出）、错误。搜索索引只补实时记录开始之前的步骤；两台机器 17 个会话的实时记录都从第 0 步开始，用户消息数与索引一致。
- 步号会重复：后台任务完成后发回的通知，会记在启动该任务的那一步附近，之后的行重新用旧步号（217 上一个会话有 16 处）。两份内容都真实发生过，所以全部按文件顺序保留，消息 id 改为行号 `<会话>:line:<行号>`（与 Codex 一致），实时跟踪终端会话的 `tail_native` 也用同一套 id。
- 截断内容：`transcript.jsonl` 会截断长的用户消息和回复，`transcript_full.jsonl` 与它逐行对应（两台机器 21 个会话都核对过），按行号取全文，每次解析只读一遍。原来只补回复、并且每条截断回复都重读一遍整个文件。
- 桥接自己保存的轮次（带命令输出）仍然替换对应轮次；比对用户消息时忽略空白和零宽字符、只比前 2000 字，避免网页接续桌面版会话时同一轮显示两次。
- 索引里没有标题的会话用第一句话的首行作标题（与 Claude 相同）。

已知遗留：命令记录功能加上之前从网页发起的轮次，桥接存的那份没有命令，仍以它为准，所以「Work Anywhere 开发会话」那 12 轮看不到命令。之后的轮次不受影响。

验证：`scripts/test_native_sessions.py` 新增 5 项（读完整记录与阶段划分、截断回复和用户消息补全、步号重复全部保留、开头缺失时由索引补、无标题会话取首句），实时跟踪的 id 断言改为行号。Python 111 项通过。用 217 和 218 的全部 17 个 Gemini 会话对比新旧解析：无重复 id，用户消息与原来一致（只差零宽空格），最大会话 59ms。

页面缓存：消息 id 变了而会话本身没变，页面会认为浏览器里保存的副本仍然有效，把新 id 的最近几条接在旧内容后面（用浏览器模拟复现过，重新打开后仍然重复）。所以 bridge 在会话列表里给 Gemini 会话加 `history_rev`（`native_sessions.GEMINI_HISTORY_REV = 2`），页面把它和副本一起保存（IndexedDB 记录多一个 `rev` 字段）：
- `cacheFresh()` 要求 `rev` 一致，版本不同的副本会被后台预加载刷新；
- 已打开的会话，如果版本变了，下一次后台同步改为整页加载，不再合并。
以后改变历史的 id 或结构时，提高这个数字即可。新增 `scripts/test_mobile_history_rev.cjs`；去掉 `cacheFresh` 的版本比较或「同步改为整页」任意一处，测试都会失败（各跑 3 次）。`test_mobile_preload.cjs` 的记录字段断言加上 `rev`，`test_claude_bridge.py` 新增列表带 `history_rev` 的检查。

部署顺序：先发布网页（旧 bridge 不带 `history_rev`，页面行为不变），再更新 218 的 bridge，最后用「等空闲」脚本更新 217 的 bridge（Jonty 的对话就跑在 217 的 bridge 下）。

已部署（2026-12-06 01:27）：main（`5fe0129`，含 `8edfa72` 去掉任务时限的改动）。
- 网页：发布前线上与上一版 main 一致，只有 `apps/mobile/index.html` 变化，返回的 8 个哈希与该提交一致，云端备份 `jonty-20261206T012733-64d307`。
- 218：替换 `claude_bridge.py`、`native_sessions.py` 并重启，备份 `backup-20261206T012757-gemini-history`。218 的 `/tmp/__pycache__` 属于别的用户，`py_compile` 在那里写不了缓存，改为在 `~/.cache` 下的私有目录暂存，用 `compile()` 检查语法。
- 217：原来排队的 `workanywhere-deploy-no-timeout`（`8edfa72`）已停止，因为 `5fe0129` 包含它；改为 `systemd-run --user --unit=workanywhere-deploy-gemini-history deploy-bridge-when-idle.sh 5fe0129 gemini-history`，等没有任务在跑时替换并重启。结果看 `~/.local/share/workanywhere/deploy-*.log`。

## 2026-12-06 停止按钮

设计见 `docs/superpowers/specs/2026-12-06-stop-button-design.md`，按官方应用的做法：CLI 工作区里会话有网页任务在跑时，输入框为空则发送按钮为「■ 停止」，有文字则为「排队发送」并在旁边显示小的停止按钮 `#stop`。终端运行中的会话和 Windows（`provider: 'codex'`）工作区没有停止入口。

- 桥接 `POST /threads/<id>/stop`（`stop_thread()`）：等待中的任务标 `cancelled`、`dropped` 并按顺序返回文字；运行中的任务记 `cancel_requested`，Codex 发 `turn/interrupt`（turn id 来自 `turn/start` 的结果，写 stdin 加锁），其他对进程组发 SIGTERM，`STOP_GRACE`（10 秒）后仍在则 SIGKILL。进程登记在 `RUNNING`；`claim_job` 之后、进程启动前收到的停止，在启动后立即执行。结束状态为 `cancelled`，加 `turn_interrupted`「已停止」；会话文件里没有这一行，`/threads` 在最近一次实际运行的任务被停止时把它补在末尾。`prune_jobs` 也清理 `cancelled`。
- 云端 `POST /api/codex/threads/<id>/stop`：与发送消息相同的来源和 JSON 检查，按 `machine` 转发。
- 网页 `stopTask()`：返回的排队文字用空行连接放回输入框（在已输入内容之前）；任务跟踪把 `cancelled` 当作结束状态，移除对应的待发气泡，不提示失败。顺带修复：打开会话清空输入框后按钮状态没有刷新。

验证：桥接新增 4 项、云端新增 1 项，网页新增 `scripts/test_mobile_stop.cjs`，均先确认修改前失败；`test_mobile_cli_send.cjs` 中运行中会话的按钮文字按新行为改为「■ 停止」。Python 测试 118 项、`services/api` 测试、全部浏览器测试通过；亮色、暗色 390 宽度截图检查。

已部署（2026-12-06）：main（`323c1de`）。218 桥接替换 `claude_bridge.py` 并重启（备份 `backup-20261206T020820-stop-button`）；217 由 `deploy-bridge-when-idle.sh 323c1de stop-button` 在空闲时替换。网页和 `app.py` 用 `publish_cloud.py --deploy --from-head` 发布，发布前确认线上文件都与 `bbf26e3` 一致，云端备份 `jonty-20261206T020843-18a58b`。217 桥接更新前，在 217 上点停止会提示「停止失败」。

## 2026-12-06 Gemini 命令显示修正

上线后按 bridge 的调用方式（`agy --input-format stream-json --output-format stream-json --dangerously-skip-permissions`，续接加 `--conversation`）在 217 和 218 上各做了一次端到端测试：新开会话、续接、运行一条 `echo`，都成功，用新解析读回的历史也正确（测试放在 `/tmp` 下，不会出现在侧栏）。测试暴露了三个显示问题，已修正：

- **网页发起的轮次，命令没有内容**：agy 的 `step_update` 把命令放在 `tool_info.parameters`、输出放在 `tool_info.output`，bridge 却按事件最外层取，所以只显示「▶ run_command」「▶ read_file」。现在显示实际命令；shell 命令结束时附上输出（最后 2000 字）。
- **假命令行**：`user_input`、`system_message` 步骤被当成命令，显示为「▶ user_input」「▶ system_message」。现在跳过；bridge 以前存下的这类行在读历史时去掉（217 上 11 条，218 上 4 条）。
- **历史里的命令多一层引号**：`transcript.jsonl` 把每个工具参数存成 JSON 编码的字符串（`"\"echo hi\""`），长参数还会被截断（`truncated_fields` 含 `tool_calls`）。现在先解码；被截断的整行工具调用改取 `transcript_full.jsonl` 同一行，那里的参数是原样、完整的。修正后两台机器上没有再以 `$ "` 开头的命令（之前 217 上 99 条、218 上 114 条）；剩下以引号结尾的都是本来如此的命令。

`GEMINI_HISTORY_REV` 提到 3，页面会重新读取保存的 Gemini 会话。测试：`test_claude_bridge.py` 用 agy 真实事件格式模拟一轮，`test_native_sessions.py` 新增参数解码、截断工具调用、旧假命令行三项。Python 122 项通过。部署只更新两台机器的 bridge。

已部署（2026-12-06 02:45）：main（`9bd2fbc`）。218 替换 `claude_bridge.py`、`native_sessions.py` 并重启（备份 `backup-20261206T024513-gemini-commands`）；217 由 `deploy-bridge-when-idle.sh 9bd2fbc gemini-commands` 在空闲时替换并重启。网页不变。

## 2026-12-06 额度和模型列表改为每小时读取一次

原先 Claude 额度每 60 秒、Codex 和 Gemini 额度每 120 秒、Claude 模型列表每 15 分钟读取一次，全天不停。Jonty 认为没必要这么频繁，改为 `claude_account.USAGE_INTERVAL = 3600`，三家额度和模型列表共用；模型列表读取失败 5 分钟后重试。Claude 的 429 退避逻辑保留（`Retry-After` 超过一小时时仍会遵守）。

验证：`scripts/test_claude_account.py` 新增一项（间隔改回 60 秒时失败）；原有退避和重启测试在测试里把间隔设为 60 秒，继续检查退避机制。Python 测试 123 项通过。

部署脚本 `~/.local/share/workanywhere/deploy-bridge-when-idle.sh` 的文件列表补上 `claude_account.py`（桥接导入的全部本地模块）。2026-12-04 23:37 桥接曾因只换了 `claude_bridge.py`、没换 `claude_account.py` 而连续 6 次启动失败。

已部署（2026-12-06）：main（`fd399e0`）。218 替换 `claude_account.py` 并重启（备份 `backup-20261206T050720-hourly-usage`）；217 由 `deploy-bridge-when-idle.sh fd399e0 hourly-usage` 在空闲时替换。

## 2026-12-06 Claude 接口检查与第一批修复

两个只读审查代理检查了 Claude 的执行路径和会话读取。此前两次「AI 执行未成功」（12-05 01:06、19:06）都是原 30 分钟上限把任务停掉的（运行 30.0 分钟），上限已在 `8edfa72` 去掉。这一批修复：

- 压缩上下文后历史中断：`system/compact_boundary` 行的 `parentUuid` 为空，历史从最新一条往回走到这里就停了。现在接 `logicalParentUuid`，文件里没有那一行时接边界之前最后一条用户或回复。217 上全部 Claude 会话能显示的消息从 2218 条增加到 4913 条（`bdeaf0f7` 从 2 条到 370 条）；79 个会话完整读取与增量读取 0 处不一致。
- `claude_text()`：去掉 VS Code 插件单独加的 `<ide_opened_file>`/`<ide_selection>` 段（消息和标题），隐藏 `--resume` 插入的 `<synthetic>`「No response requested.」回复（保留其他 synthetic 行，例如 API 错误）。
- 失败原因：Claude 把原因放在 `result` 事件的 `result`（`is_error`）或 `errors` 里，以前只读 `error`，所以总显示笼统提示。`/threads` 现在像「已停止」一样，在最近一次失败的轮次末尾补上原因（`turn_failed`）。任务记 `started_at`；运行后才失败的任务，网页不再显示「指令发送失败」也不把内容放回输入框。
- Claude 用 `--resume` 还是 `--session-id` 改为看会话文件是否存在：`init` 先于文件写出，刚开始就停止会留下无法续接的会话；文件已存在时 `--session-id` 会报「already in use」。
- 跳过带 `parent_tool_use_id` 的事件：子代理的消息曾被存成主会话回复（会话 f42f123e 中 122 条），还可能提前结束正在输出的气泡并多出一条 `:final`。

未做：`external_active`（12 秒写文件判断）对本机终端/VS Code 会话的漏判和误判（应改用 `~/.claude/sessions/<pid>.json`）；重新载入后 Claude 会话的命令记录消失；`/rename` 的 `custom-title`；`<pasted_content>` 标题；会话移到 worktree 后的 cwd。后台代理让 `claude -p` 在回答后最多再等约 10 分钟（Claude Code 自身行为），Jonty 决定保持现状。

验证：Python 测试 128 项、全部浏览器测试（新增 `scripts/test_mobile_job_failure.cjs`）通过，新增测试均先确认修改前失败。

已部署（2026-12-06）：main（`fd9268c`）。218 替换三个桥接文件并重启（备份 `backup-20261206T051710-claude-fixes`）；217 原先排队的 `fd399e0` 任务尚未执行，已停止，改为 `deploy-bridge-when-idle.sh fd9268c claude-fixes`。网页用 `publish_cloud.py --deploy --from-head` 发布，发布前确认线上文件都与 `64d33e8` 一致，云端备份 `jonty-20261206T051734-580e54`。

## 2026-12-06 会话标题用 /rename 的名字，目录跟随 worktree

`claude_metadata()` 改为增量读取会话文件（记住读到的位置，只读新增部分；找到首个目录和问题之后，只解析含 `"custom-title"` 或 `"relocated"` 的行），因为这两种行可能出现在文件任何位置。标题优先用 `/rename` 写入的 `customTitle`；目录优先用最后一次 `relocated` 的 `relocatedCwd`，那个 worktree 已删除时退回最初的目录（否则会话会因目录不存在从列表消失）。标题去掉 `<pasted_content>` 包装。此前移进 worktree 的会话，网页续聊会在主目录里运行 `claude --resume`，改的是主目录的文件。

217 上：`ca96b193` 的目录改为 `.worktrees/machine-switch`，3 个会话用上自定义标题，1 个 `<pasted_content>` 标题改为正文首行；会话数量不变。桥接启动后首次读取全部会话约 5.7 秒（在后台线程），之后每次约 0.05 秒。

验证：新增一项测试（修改前失败），Python 测试 129 项通过。

已部署（2026-12-06）：main（`d05eed9`）。218 替换 `native_sessions.py` 并重启（备份 `backup-20261206T053648-claude-meta`）；217 由 `deploy-bridge-when-idle.sh d05eed9 claude-meta` 在空闲时替换。

## 2026-12-06 Claude 历史带命令记录、网页对话不再因分叉消失、按 Claude Code 登记判断电脑上的会话

- 命令记录：会话历史为每次工具调用生成一条命令消息（Bash 和失败的调用附上输出，`native_sessions.command_text()`，实时运行共用），编号统一为 `tool:<工具调用 id>`；桥接实时显示、实时追踪和历史都用这个编号，刷新后命令不再消失也不会重复。217 上补回 9002 条。
- 分叉：电脑上开着却没重新打开的窗口会从它记得的位置接着写，网页写的几轮落到旁支。拼历史时把旁支上 `entrypoint: sdk-cli`（网页的 `claude -p`）且能接回主线的行按时间插回；本地写的旁支（主动撤回）仍不显示。217 上 3 个会话找回内容：`bdeaf0f7` 27 条，本会话 4 条（正是此前显示成「No response requested.」的那几轮总结）。
- 完整读取 `_read_history()` 改为整份读取后走同一套逐行规则（`_claude_ingest`、`_claude_messages`），对照测试改为检验增量读取本身（偏移、半行、改写检测）。
- 电脑上的会话：`native_sessions.local_claude_sessions()` 读 Claude Code 的登记 `~/.claude/sessions/<pid>.json`，只认活着、启动时间对得上、且父进程不是本桥接的进程。开着为 `local_open`；开着且登记为 busy 或 12 秒内写过文件才是 `external_active`（禁止发送）。没有登记目录时退回旧的 12 秒判断。网页对 `local_open` 的会话在输入框上方提示回到电脑后重新打开。217 上识别出 VS Code 开着的 `bdeaf0f7`、`3241b7f6`，桥接自己的运行被排除。

验证：新增 4 项 Python 测试和浏览器检查，均先确认修改前失败；Python 测试 132 项、全部浏览器测试通过；79 个会话增量读取与整份读取 0 处不一致，最大 27MB 会话首次读取约 0.5 秒（与之前相同）。

已部署（2026-12-06）：main（`d5fd7b5`）。218 替换 `claude_bridge.py`、`native_sessions.py` 并重启（备份 `backup-20261206T061547-history-sync`）；217 由 `deploy-bridge-when-idle.sh d5fd7b5 history-sync` 在空闲时替换。网页发布前确认线上文件都与 `9a5f52a` 一致，云端备份 `jonty-20261206T061609-a2e445`。

## 2026-12-06 Codex 接入检查与第一批修复

全面检查：217、218 的桥接和云端文件都与 main（`0fc8c47`）一致，重启后无错误日志；用线上代码读取 217 的 156 个会话、218 的 18 个会话均无报错。审查代理用真实的 Codex 0.174.0-alpha.17 在隔离的 Codex 目录里复现了以下问题（脚本在 `/tmp/codexreview/`）。

本批修复（main `7a00b98`）：

- 子代理：app-server 在同一连接上发子代理的事件（带子代理自己的 `threadId`），第一个子代理的 `turn/completed` 会让网页任务提前结束、主代理被关掉，子代理的回复变成最终答案。现在只处理本会话线程的事件，`turn/completed` 还要对上 `turn/start` 返回的 turn id。
- 命令记录：Codex 历史和实时追踪从 rollout 的 `event_msg/item_completed`（`CommandExecution`、`FileChange`）生成命令消息，编号 `cmd:<条目 id>`，与网页实时运行时一致（以前是 `<任务>:cmd:<条目>`），文字由 `native_sessions.codex_command()` 统一生成。217 上 61 个会话补回 3659 条；没有 `item_completed` 的旧格式会话（21 个）仍无命令。
- 已归档的线程：续聊前先发 `thread/unarchive`。
- VS Code 开着的线程：Codex 打开线程时持有 `~/.codex/thread-writer-locks/<id>.lock`。有锁且不是本桥接的任务时标 `local_open`，网页提示需先在电脑上关掉；`submit()` 直接拒绝并说明原因；运行中遇到 `active writer` 错误也显示同样的中文说明。
- IDE 包装的「## My request for Codex:」写法。

验证：新增 2 项 native、3 项桥接测试和一项浏览器检查，均先确认修改前失败；Python 测试 137 项、浏览器测试通过。`scripts/test_mobile_scroll_position.cjs` 在机器高负载（load 43）时偶发失败（差 26px），在未改动的 main 上同样 3 次失败 1 次，与本次无关。

已部署（2026-12-06）：218 替换 `claude_bridge.py`、`native_sessions.py` 并重启（备份 `backup-20261206T072718-codex-fixes`）；217 由 `deploy-bridge-when-idle.sh 7a00b98 codex-fixes` 在空闲时替换。网页发布前确认线上文件都与 `0fc8c47` 一致，云端备份 `jonty-20261206T072741-042afa`。

第二批待做：子代理汇报（`agent_message`，无 role）显示为最终回复；旧会话最终回复带 `<oai-mem-citation>` 显示两遍；线程在 rollout 写出前就标为可续接；标题不用 `name`、可跨多行；停止的轮次无「已中断」、`<turn_aborted>` 显示为用户消息；网页任务刚结束约 4 秒误显示为电脑上运行中。

## 2026-12-06 工具切换按钮上显示各工具的新回复和运行中

CLI 工作区的工具切换（Codex / Gemini / Claude Code）每个按钮右上角显示角标：蓝色数字是这台机器上该工具有新回复、尚未查看的会话数，绿色闪烁圆点表示该工具有任务在运行；规则与「已结束 · 未读」「正在运行」分区相同（`completionUnread`、`isRunning`），当前工具也显示。悬停和读屏文字如「Claude Code · 1 条新回复 · 1 个运行中」。`renderToolBadges()` 在每次 `renderSidebar()` 末尾更新；角标绝对定位在按钮角上，不挤占工具名（第一版放在文字后面，1280 宽度下工具名被截成「C…」，改为角标）。其他机器的情况仍在机器按钮上。

验证：新增 `scripts/test_mobile_tool_badges.cjs`（修改前失败），全部浏览器测试和 Python 测试 137 项通过；亮色、暗色 390 与 1280 宽度截图检查。`scripts/test_mobile_scroll_position.cjs` 在高负载下偶发失败（差 26px），改动前的 `3acb712` 跑 4 次全过、改动后 4 次失败 1 次，与此前在 `0fc8c47` 上看到的同一失败一致，本改动不涉及聊天区滚动。

已部署（2026-12-06）：main（`f2fd6ea`）用 `publish_cloud.py --deploy --from-head` 发布，发布前确认线上文件都与 `3acb712` 一致，云端备份 `jonty-20261206T073907-1f620b`。只改网页，桥接不变。

## 2026-12-06 Codex 第二批修复

- 子代理消息：rollout 里 Codex 与子代理之间的 `agent_message`（无 role，内容以「Message Type: NEW_TASK / FINAL_ANSWER Task name: …」开头）以前显示为助手回复，现在显示为「派出子代理：<名字>」「子代理完成：<名字>」一行提示（217 上 707 条）；完整读取和实时追踪规则相同。
- 旧版 Codex 在回复末尾附的 `<oai-mem-citation>` 块去掉（298 条）。审查中说的「显示两遍」在真实数据里没有出现，实际问题只是回复末尾多出这段标记。
- 中断的轮次：`event_msg/turn_aborted` 显示「本轮已中断」（10 条）；`<turn_aborted>` 说明加入 `CODEX_CONTEXT_TAGS` 隐藏。
- 标题：`threads` 表有 `name` 列（VS Code 侧栏名称）时优先用它，且只取第一行、100 字以内（33 个标题变化，多行标题清零）。
- 续接：线程在 `turn/start` 成功后才标为可续接（Codex 此时才写 rollout）；`thread/resume` 报「no rollout found」时改为新开线程。
- `refresh_native()` 记录扫描开始时间，扫描期间结束的网页任务不会被这次扫描标为「电脑上运行中」；之后的扫描仍按 Codex 报告的状态判断（另一个客户端在运行时照样显示）。

验证：新增 2 项 native、2 项桥接测试，均先确认修改前失败；Python 测试 141 项通过；对 217 全部 Codex 会话比对新旧读取，无重复编号。

已部署（2026-12-06）：main（`a77c30b`）。218 替换 `claude_bridge.py`、`native_sessions.py` 并重启（备份 `backup-20261206T074646-codex-fixes-2`）；217 上 07:27 排队的 `7a00b98` 任务因 217 一直有任务在跑尚未执行，已停止，改为 `deploy-bridge-when-idle.sh a77c30b codex-fixes-2`（包含前一批）。网页不变。

## 2026-12-06 Gemini 系统检查后的第一批修复

用 4 个子代理只读检查了 Gemini 接入（任务执行与实时输出、历史与会话发现、模型额度与登录、网页交互），找到的问题按「内容正确性」和「体验」分两批，这里是第一批。改完后又让一个新子代理独立审查，它发现的一个回退问题（下面第 1 条的「没有回复的轮次」）也一并修了。

1. **历史整段重复**：原来只有当 bridge 存的网页轮次正好是记录最后几轮时才替换；一旦有一轮没进 agy 的记录（发送失败、刚发就停、失败后重发），或同一会话在终端和网页间交替，整段就会显示两遍。现在 `_merge_bridge_turns` 从最新往前逐轮配对：
   - 有回复的网页轮次，配同一提示的最近一轮；
   - 没有回复、还在运行的，配最新一轮；
   - 没有回复、已结束（失败或停止）的，只配同样没有回复的记录轮次，不会顶掉终端里同一提示、已经有回复的那一轮；
   - 配不上的放在前后网页轮次旁边；桌面版会话（网页本来就跑不了）里配不上的失败尝试不显示。
   - 实测：217 上「Creating MATARIA-GYM」底部那 3 次失败的网页尝试不再显示。
2. **多段回复多出拼接气泡**：agy 的 `result.response` 是本轮所有回复拼在一起。现在只要它以最后一条流式回复结尾，就不再追加 `:final`，最后一条回复标为最终回答。读历史时，以前存下的、恰好等于同轮回复拼接的 `:final` 会被去掉（217 上「gym 环境搭建」1 条）；单独存在的 `:final`（早期 agy 不流式输出回复）保留。
3. **接续说明当成用户消息**：显示时只取 `HANDOFF_SEPARATOR` 之后用户打的字（`_visible_prompt` / `visible_messages`），配对仍用完整文本；停止排队中的接续任务，以及排队中的任务列表，都用 `draft_text`。实测 218「接续：开放世界扩容校准」那条从 6489 字变为 26 字。
4. **停止后的残留**：
   - bridge 在停止或出错时，把还没结束的那一步（回复或命令）按流里的 id 存下；
   - 页面收到 `clear` 时也把缓存里仍标着 streaming 的条目收尾；
   - 重新打开会话时，只有会话还在运行，缓存里的流式内容才画成「进行中」。
   - 新增 `scripts/test_mobile_stream_leftovers.cjs`，两处页面改动各自撤掉，测试都会失败。
5. **Gemini 提问**：`ask_question` 显示为一条说明「Gemini 提问：…」加选项列表，注明网页上无法作答。实时流里它是没有名字的 `unknown` 步骤，bridge 到本轮记录里找这次的 `ask_question`（`gemini_pending_question`，只看当前轮）。查找失败不影响这一轮。
6. **重试报错**：后面还有回复或命令的 `ERROR_MESSAGE` 改为普通提示，只有一轮最后的报错才画成失败分隔线。217 上 4 条 API 503 重试受影响。

另外：历史接口解析出错时，不再一直报错，而是退回 bridge 自己的记录；`GEMINI_HISTORY_REV` 提到 4。

验证：
- 测试：`test_native_sessions.py`、`test_claude_bridge.py` 新增 15 项；Python 154 项、浏览器 30 个、`test_web_login.py` 通过。
- 真实数据：两台机器 17 个会话新旧对比，只有上面预期的变化，没有重复 id，内部 `prompt` 字段不外泄，最大会话 81ms。
- `test_mobile_scroll_position.cjs` 时过时不过（约一半，差 26px，就是模型提示条那一行）：查明是测试的问题，不是页面的。无头 Chromium 只在需要时出帧，ResizeObserver 回调随帧执行；整个测试约 600ms，`settle()` 只隔 50ms 读两次距离，读数可能早于回调。失败时 `stickToBottom` 仍为 true、页面没有重新加载，手动触发一次尺寸变化，回调立即执行并滚到底。现在 `settle()` 每次读数前先等两帧：连续 10 次通过；去掉页面里的 `bottomPin.observe` 后，仍然 3 次都失败。真实浏览器持续出帧，没有这个问题。

第二批（体验）未做：登录过期和额度的提示、额度刷新频率、后台通知显示成一行提示、工具行补充参数、页面上的小问题、模型列表从 `agy models` 读取。

已部署（2026-12-06 07:50）：main（`a60e95d`，同时包含另一会话的 Codex 第二批修复 `a77c30b`）。
- 网页：发布前线上与上一版 main（`0ff3df3`）一致，只有 `apps/mobile/index.html` 变化，返回的 8 个哈希与该提交一致，云端备份 `jonty-20261206T074947-5dec33`。
- 218：替换 `claude_bridge.py`、`native_sessions.py` 并重启，备份 `backup-20261206T074957-gemini-batch1`。
- 217：另一会话排着的 `workanywhere-deploy-codex-fixes-2`（`a77c30b`）已停止，因为 `a60e95d` 包含它，并在它的 `deploy-20261206-074658.log` 里写明；改为 `deploy-bridge-when-idle.sh a60e95d gemini-batch1`，空闲时替换并重启。

## 模型菜单总是显示「5 小时额度」（2026-12-06，`9083b59`）

Jonty 发现模型菜单里只有周额度。原因：Codex 的 `account/rateLimits/read` 只返回一个周窗口（`windowDurationMins: 10080`），没有 5 小时窗口；Claude 的 5 小时窗口刚重置时 `utilization` 为 null，也被跳过。
- 网页：只要这个工具有任一额度窗口，两行都显示；没有的那一行写「无此限制」（灰色，无进度条）。完全读不到额度时仍隐藏。
- 桥接 `claude_account.py`：`five_hour`/`seven_day`（及 `session`/`weekly_all`）的 null 记为 0%。
- 测试：`test_mobile_usage.cjs`、`test_claude_account.py` 各补一项；Python 159 项、API、浏览器（除单独运行必失败的 `test_web_login.cjs`）通过。

部署：
- 218：替换 `claude_account.py` 并重启，备份 `backup-20261206-221723-usage-5h`。
- 217：`deploy-bridge-when-idle.sh 9083b59 usage-5h`，用 `at` 任务（不受用户 systemd 重启影响），22:18 空闲时替换并重启，备份 `backup-20261206-221734-usage-5h`。
- 网页未发布：线上 `index.html`（`8ff26df5…`）和 `app.py`（`c4edb3d2…`）与上次发布的 main（`ed9e9aa`）不同，也不在任何本地提交或工作区里，应是别处发布的，先问 Jonty 再覆盖。Jonty 说是管理员发布的，可以覆盖；但查下来他发布的是网页登录：线上 Nginx 是他自己的配置（`/` 返回 302 而不是 303，`/api/health` 未登录返回 nginx 的 HTML 401，`/_workanywhere_session` 不是 internal，登录 realm 为 "Work Anywhere login"），与 `deploy/996.nginx` 不同；`/login` 页面与 `login_page.py` 一致。发布闸门只能看哈希、读不到文件，且部署时会把 Nginx 换回模板，覆盖可能让两位用户都登录不了，所以暂不发布，等管理员把改动提交过来再合并。

## 2026-12-07 Gemini 第二批修复（体验）

Jonty 2026-12-06 确认的 15 项全部完成。由 4 个后台进程分组做（额度/登录/模型、历史、页面、执行），合并后再由一个独立审查进程检查；它找到的 4 个问题（下面标「审查」）也修了。

1. **登录与额度**（`claude_account.py`、bridge、页面）：
   - 读额度失败时保留 agy 的原因，并区分未登录（`signedOut`）。页面在额度区显示一行原因；有旧数字时保留数字，加「（未能刷新）」。
   - 未登录时 Gemini 列为 `ready: false, status: 'signed_out'`，工具按钮显示「· 待登录」（未配置仍是「· 未接入」）。页面暂用别的工具，Gemini 恢复后切回去。审查：只在页面自己离开时切回；用户换过工具、正打开着会话、或另一个标签页改了选择，都不会切回。点一下当前高亮的工具，就把它存成选择。
   - 运行时没登录：显示「Gemini 未登录，请在这台电脑上运行 agy 登录后重试」。审查：只看 agy 自己的 `error`，以及 stderr 里的「Run 'agy' to log in」「Please sign in」；不看模型回复，避免把 git push 认证失败当成未登录。
   - 刷新频率：Gemini 额度每 5 分钟读一次，每个 Gemini 任务结束后再读，失败 5 分钟后重试；Claude/Codex 仍每小时。重置时间已过的窗口显示「待更新」。
   - agy 日志：每次运行 agy 都会在 `~/.gemini/antigravity-cli/log` 留一个约 13KB 的日志，所以读额度和读模型都用 `--log-file` 写到临时文件（审查）。
   - 额度分组按名字取，Gemini 组在前。「Claude and GPT models」组用过时（重置时间不是 1970 占位），显示「Claude/GPT 5 小时额度」和「Claude/GPT 周额度」。
   - 模型列表从 `agy models` 读，每小时一次，失败退回配置的 `gemini_models`。共 20 个（含 6 个 Claude），顺序和名字与 agy 相同；Claude 的 id 原样传给 `agy --model`。`agy models` 要 5–9 秒，在账号线程里跑。
   - 默认模型显示为「Gemini 默认 · Gemini 4 Neon (High)」，取自 agy 日志里 `Propagating selected model override to backend: label="…"` 这一行。这是 agy 的内部日志，以后版本可能没有；取不到或不在列表里，就只显示「Gemini 默认」。
2. **历史**（`native_sessions.py`，`GEMINI_HISTORY_REV` 提到 5）：
   - 通知显示成一行提示：后台任务完成、失败、取消、仍在运行，定时检查，子代理消息，服务重启，空闲通知。后台任务用启动它的命令来称呼。压缩显示「对话较长，已自动压缩上下文」。
   - 一条通知开始新的一段，通知之后的回复算这一段的最终回答。
   - agy 自己的工具（`manage_task`、`schedule`、`invoke_subagent`、`manage_subagents`、`send_message`）写成中文说明，如「▶ 后台任务 · 查看状态 · task-89」。`update_focus`、`update_steps` 在历史、实时流和 bridge 存档里都隐藏；实时流的说明是合并后补的。
   - 2026-12-06 前的网页轮次里只有工具名的命令行，用记录里同一轮的命令补全，id 不变。
   - 网页运行的轮次（审查）：bridge 存的副本会替换记录里的那一轮，原来跳过了 `system_message` 步骤，所以通知不显示。现在每个这样的步骤存一个占位（`<job>:note:<step>`），历史用记录里的通知填上，数量对不上时不显示。真实记录里 351 条 SYSTEM_MESSAGE 都是带 `[Message]` 头的通知，其中 28 条紧跟在用户消息后（空闲时到的通知，下一轮开头才交给模型）。网页轮次里的压缩提示仍不显示（217 上 3 次，218 上 5 次）。
   - 桌面或终端会话记录超过 2 小时没变化（同 `CODEX_TURN_SILENCE_LIMIT`），就不再显示为运行中。实际轮次中最长的停顿是 48 分钟。
   - 真实数据对比，新旧版本逐条比较：
     - 217（10 个会话）：用户消息不变，无重复 id；补全 463 条只有工具名的行，新增 259 条提示；最慢 98ms。
     - 218（8 个会话）：用户消息不变，无重复 id；补全 555 条，新增 194 条提示；最慢 64ms。
3. **页面与接续**：
   - 新建对话框里换了工具再取消，不再改变当前工具。
   - 桌面版会话在列表里带「桌面版」标签。
   - 已经在网页接续过的桌面版会话，提供「打开接续的会话」，也可以「另开接续」；bridge 在新会话上记 `continued_from`。
   - 桌面端正在运行时，「在网页继续」变灰并写明原因；bridge 也拒绝这种 `continue_from`。
4. **执行**：
   - 续接前确认 `~/.gemini/antigravity-cli/conversations/<id>.db` 存在；不存在就开新会话，并提示「原 Gemini 会话记录已不存在，已开新会话继续」。
   - 强制停止时，先对任务进程下的所有子孙进程（按 `/proc/*/stat` 的父进程）发 SIGKILL，再杀进程组。agy 把命令放在独立的 session 里，原来杀不到。
   - 停止请求在 CLI 启动前到达时，不再启动。

**事故：一个测试让整个账号的进程被结束了 6 次。**
- 时间：2026-12-06 的 08:07、08:10、08:21、19:01、20:00、21:58。jghuang 的所有进程都收到 SIGTERM：用户 systemd 管理器、bridge、网页里的会话、`at` 任务，还有其他项目。
- 原因：一个测试用裸 `MagicMock` 替换 `Popen`，并让 `execute()` 去停止它。MagicMock 当整数用是 1，而 `os.killpg(1, sig)` 就是 `kill(-1, sig)`。每次都发生在后台进程跑这个测试的同一秒。
- 修复：`interrupt_job` 和 `execute()` 的 `finally` 只对大于 1 的整数 pid 发信号，有测试覆盖。测试里的假进程改用 `2 ** 22 + 1`（本机 pid_max 是 2**22，这个 pid 不可能存在）。可能发信号的 Python 测试，改在 `unshare -Ufp --map-root-user --mount-proc` 里跑，即使误发 `kill(-1)` 也只影响隔离环境内的进程；全部测试在里面都能通过。
- 波及：127.0.0.1:5433 上 StockSummarizer 的 Postgres（`stockdb`）08:07 后没再起来，`stock-analysis-x` 和 Victor research 定时任务因此报错。不属于本项目，未处理，已告诉 Jonty。
- 后台进程从此用 `at now` 启动，加 `--no-session-persistence`（不出现在网页的会话列表里），过程写进 `~/.cache/wa-b2/<组>.jsonl`。

验证：
- 测试：Python 190 项、API 17 项、runner 1 项都在隔离环境里通过；页面测试 34 个通过（`test_web_login.cjs` 照例单独跑）。
- 审查进程的两个复现脚本（两个标签页互相拉扯、Gemini 恢复时打开着 Codex 会话）在修复后都不再出现问题。
- 两台机器实测读额度和模型：都读到 Gemini 组，模型 20 个，默认是 Gemini 4 Neon (High)。

部署：main（`b8a021f`）。
- 218：替换 `claude_bridge.py`、`native_sessions.py`、`claude_account.py` 并重启，备份 `backup-20261207-023654-gemini-batch2`。
- 217：`deploy-bridge-when-idle.sh`，用 `at` 任务，空闲时替换并重启。
- 网页未发布：原因同上一节，线上是管理员单独发布的网页登录版本。以下页面改动等管理员把他的修改提交过来、合并后再发布：额度区的原因和「待更新」、Claude/GPT 额度行、「待登录」、桌面版标签、打开接续、禁用在网页继续、新建对话框取消。新 bridge 只增加字段，和现在的线上网页兼容；模型列表、历史里的提示和命令说明、登录失败的中文原因，都由 bridge 提供，不用等网页。

## 只发布网页，管理员的登录配置被发布闸门换回旧版（2026-12-07 08:49）

Jonty 要求直接发布。为了不动管理员的 `app.py`，只发布了 `apps/mobile/index.html`（main `b254ffa`：5 小时额度行、Gemini 第二批的页面部分，以及任何 401 都回到 `/login`，兼容管理员 Nginx 的 HTML 401）。返回哈希 `43dce218…` 与 `b254ffa` 一致，`app.py` 仍是管理员的 `c4edb3d2…`，云端备份 `jonty-20261207T084930-809e0e`。

但发布闸门每次部署都会在线上 Nginx 与模板 `/usr/local/share/workanywhere-publisher/996.nginx` 不同时用模板覆盖线上配置。管理员只改了线上配置，模板还是旧的 Basic 版，于是网站回到 `Basic realm="996 private preview"`（`/login` 也是 401）。他的配置在备份里的 `nginx.conf`。恢复（root）：

    B=/opt/voice-ide-backups/jonty-20261207T084930-809e0e
    cp $B/nginx.conf /etc/nginx/sites-available/voiceide-996
    cp $B/nginx.conf /usr/local/share/workanywhere-publisher/996.nginx   # 以后发布不会再被换回
    nginx -t && systemctl reload nginx

他原来的网页在同一备份的 `apps/mobile/index.html`。`publish-baseline.json` 未更新，下次整套 `--deploy` 会因 `app.py` 不同而拒绝，需先合并管理员的 `app.py`。

## 以后的发布方式（2026-12-07）

`scripts/publish_cloud.py` 新增 `--only PATH ...`：只发布列出的文件，其余线上文件不动，基线只更新发布的那几个；发布前后各读一次 `/login`（匿名），登录方式变了就报警并给出云端备份名。

- 只改网页：`publish_cloud.py --deploy --from-head --only apps/mobile/index.html`。
- 线上 `services/api/app.py` 是管理员的版本（`c4edb3d2…`，不在 git 里），`publish-baseline.json` 里的 `app.py` 故意保持旧值，所以不带 `--only` 的整套发布会被拒绝；改后端前先拿到并合并他的 `app.py`，再 `--prepare` 后整套发布。
- 管理员把他的 Nginx 同时放进 `/usr/local/share/workanywhere-publisher/996.nginx` 之前，任何发布都会把线上 Nginx 换回模板；脚本会在发布后报警。
- 基线里的 `apps/mobile/index.html` 已改为线上 `b254ffa` 的哈希（`43dce218…`）。

## 输入框里的额度（2026-12-07，`853cb59`）

设计见 `docs/superpowers/specs/2026-12-07-quota-chip-design.md`。模型按钮右边显示「5h 15% · 周 70%」，≥80% 的一项变橙色，点它打开模型菜单；行内放不下时先去掉标签、再隐藏，模型名不截断。去掉模型按钮上的额度橙点。新增 `test_mobile_quota_chip.cjs`，浏览器测试全部通过（除单独运行必失败的 `test_web_login.cjs`）。

已部署（2026-12-07 09:31）：管理员此前已恢复他的 Nginx 和网页（线上 `index.html` 又是 `8ff26df5…`）。Jonty 要求直接发布，`publish_cloud.py --deploy --from-head --only apps/mobile/index.html`，返回哈希 `a0955043…` 与 `853cb59` 一致，云端备份 `jonty-20261207T093155-5cee9e`（含管理员的网页）。发布后 `/login` 仍为 200、`/` 仍 302，说明管理员已把配置放进发布模板，Nginx 没有被换回。发布脚本的登录检查原来用 HEAD，API 对 HEAD 返回 501，改为 GET。

## 2026-12-07 会话「待继续」判定（jev，云端功能，未部署）

Jonty 要求：一轮跑完后，用 hop-base 的 jev 模型判断会话是否还需要他接着处理。需要的会话即使看过也留在列表顶部，并且做成整个平台的功能，放在云端。设计见 `docs/superpowers/specs/2026-12-07-followup-judge-design.md`。

- jev 不是对话接口。它用 `POST /v1/systemone`，请求体只有 `model`、`state`、`questions`；这里用 `choice` 题，分 5 类：question / confirm / blocked / unfinished / done。
- 云端 `services/api/followup.py`：
  - 列表请求时，把 7 天内、已经停下的会话排进后台队列，单线程逐个判定。
  - 从 bridge 取这一轮的用户消息和最后回复。失败的轮次直接算「出错了」，用户停掉的算完成，这两种都不调用模型。
  - 判定结果和「完成」都存在 `/var/lib/voiceide/followups/`，「完成」按登录用户存。
  - rev 用这一轮内容的哈希，不用 `updated_at`，因为会话改名也会改变 `updated_at`。
  - 没有 `/etc/voiceide-judge.json` 就整个功能关闭。
- app.py 接入是单独一个提交（`1b4e442`），以后要手工合到管理员的 app.py 上。
- 页面：
  - 顶部分组顺序：正在运行 → 已结束 · 未读 → 待继续 · N → 各项目。
  - 待继续里的行带标签：等你回答 / 等你确认 / 出错了 / 还没做完。
  - 「完成」先在页面上移走，接口失败就恢复。
- 测试：Python scripts 193 项、api 60 项（新增 43 项）、runner 1 项，页面测试全部通过（新增 `test_mobile_followup.cjs`；`test_mobile_jobs.cjs` 补了 `querySelector`，它在 853cb59 后就坏了）。
- 真实数据：217 和 218 最近 7 天 83 个会话。jev 判了 80 个，每个 1.2–2.5 秒；明显判错 3 个，有争议 7 个。约 40% 会进待继续（217 上 23/58，218 上 11/25）。
- 未部署：需要管理员先把他线上的 app.py 和 index.html 提交进仓库，并在云端建 `/etc/voiceide-judge.json`（Jonty 的 key，权限 600）。217 上的 `~/.config/workanywhere/judge.json` 只用于测试，上线后删除。

## 2026-12-07 合并管理员的线上版本；「待继续」接口上线

- 管理员推送了 `admin-web-login`（a687759，他的线上 app.py 和网页，基于 12-05 的 f2fa7a1）和 `codex/resummarize-input`（ac922ec，整理表达）；`/etc/voiceide-judge.json` 由他配好（voiceide，600）。
- 在 ac922ec 上合并 main（dfc183d），保留他的布局、主题、登录、会议、整理表达。按 Jonty 的决定又改了三处：
  - 会话里直接发送，不弹确认框（307905b）；
  - 整理表达挪进输入框，可撤销（4f4cacb）；
  - 模型旁边放 5 小时和每周两个额度圆环（13700e2）。
  主题、一直显示的「运行中」用他的。顺带修了他页面上的两个问题：排队后按钮状态不更新；Safari 加载更早消息时画面跳动。
- 测试：Python 257 项，页面 38 个通过。
- main 快进到 13700e2，已推送到 GitHub（推送前扫描过密钥）。
- 发布（13:24）：只发了 `services/api/app.py` 和 `services/api/followup.py`，云端备份 `jonty-20261207T132456-011d19`；登录页仍是 200，`/` 是 302。
- 网页未发布：线上 index.html 是 `902116aa…`。他 11:00 以后又在线上改过两次，没有提交，覆盖会丢失这些改动，先问 Jonty 或请管理员提交。

## 2026-12-07 两个页面分开：管理员 index.html，CLI 用 cli.html

Jonty 决定：只改他这一端（CLI），管理员用的桌面端不动。
- app.py（3d6c67d）：`/` 给 CLI 工作区发 `apps/mobile/cli.html`（文件存在时），给管理员（`OWNER_USER`）发 `index.html`；工作区配置可用 `"page": "index"|"cli"` 指定。「待继续」只判定 CLI 工作区。
- bb42448：
  - 我们的页面（直接发送、输入框里的整理、两个额度圆环、待继续）改名为 `cli.html`；`index.html` 恢复为管理员提交的 ac922ec 版本，之后由他自己维护和发布。
  - `publish_cloud.py` 只发布 `cli.html`，不再发布 `index.html`；页面测试都改测 `cli.html`。
  - `deploy/publish_server.py` 允许 `cli.html`，这一改动需要管理员装到云端。
- 测试：Python 262 项、页面测试全部通过。main 已推送到 GitHub（bb42448）。
- 发布（14:06）：app.py，备份 `jonty-20261207T140631-0cb5ab`；登录页 200，`/` 302。云端还没有 `cli.html`，所以大家暂时仍拿到 index.html。
- 发布 `cli.html` 时被云端拒绝（Path outside Work Anywhere deployment scope），要等管理员更新发布程序后再发。

## 2026-12-07 撤回拆分：一个页面，按桌面端 / CLI 模式区分

Jonty：「不用分两个事情，只需要识别桌面端还是 CLI 版」。
- 拆分已撤回（4ed9aa5、7531cf3），仍然只有一个 `index.html`。
- CLI 模式（`cliMode()`，bridge 返回 `provider: 'multi'`）用 Jonty 的做法：直接发送、输入框里的整理、两个额度圆环、额度详情放在模型菜单里、待继续。
- 桌面模式和管理员的 ac922ec 一致（e34b874、8a351d8）：确认框加整理表达、他的周额度圆环和提醒规则、没有待继续。只保留几处他的页面也需要的修复：
  - 任何 401 都回登录页；
  - Safari 加载更早消息时画面不跳；
  - 确认发送后输入框状态及时刷新；
  - 发送失败退回的草稿高度正确。
- `scripts/test_desktop_matches_admin.cjs` 把桌面模式和 ac922ec 的页面在 390/1280 两种宽度、7 个状态下逐项对比。
- app.py（b541dbd）只给 `provider == 'multi'` 的列表做「待继续」判定；14:48 已发布，备份 `jonty-20261207T144820-d7ce53`。
- 测试：Python 258 项、页面 39 个通过；main 已推送（d2256f2）。
- index.html 未发布：线上又变了（902116aa → a27cf912），管理员一直在线上直接改、不提交。发布会覆盖他这些改动，等 Jonty 决定。

## 2026-12-07 「24 小时内」代替 jev 的「待继续」（`e561870`）

Jonty 决定不接 jev：最近 24 小时有活动的会话默认放在顶部。设计见 `docs/superpowers/specs/2026-12-07-recent-24h-design.md`。
- 页面：CLI 工作区顶部依次为 运行中 → 已结束 · 未读 → 24 小时内 · N → 各项目；按 `updated_at` 判断，新到旧，不在项目里重复，过 24 小时回到项目。桌面工作区不变。
- 去掉 jev：待继续分组、标签、「完成」，`app.py` 的判定钩子和 `/followup` 接口，`followup.py` 及其测试。217 上测试用的 key 文件 `~/.config/workanywhere/judge.json` 已删除。
- 测试：Python 与 API 测试通过（在 `unshare` 里跑），浏览器测试除单独运行必失败的 `test_web_login.cjs` 外全部通过。
- 发布（18:01）：只发 `apps/mobile/index.html`，返回哈希 `69984aec…` 与 `e561870` 一致，云端备份 `jonty-20261207T180139-1d6242`（内含被覆盖的管理员线上网页 `3a474c56…`，Jonty 同意覆盖）；`/login` 前后都是 200，`/` 仍 302。
- 后端未发布：线上 `app.py` 是管理员的 `f74576ff…`（不在 git 里），可能仍带 jev 判定并用 Jonty 的 key 调用。请管理员删除云端 `/etc/voiceide-judge.json`，判定即关闭；下次合并他的 `app.py` 时去掉钩子。

## 2026-12-07 运行中发送：直接输入（steer）

Jonty 要和官方 CLI 一样：运行中按回车，消息直接进入正在跑的这一轮，不打断；设置里可选「运行中发送：直接输入（默认）/ 排队」，只在 CLI 模式。实测和设计见 `docs/STEERING.md`。
- Claude 可以：一律用 `--input-format stream-json`，stdin 保持打开到第一个 `result`。217 的 2.1.301 和 218 的 2.1.337 都实测过。
- Codex 可以：app-server 的 `turn/steer`，等这一轮里出现 clientId 对应的 userMessage，才算送达。
- Gemini 不行（agy 一条消息跑一轮），自动排队。
- bridge 新增 `mode: "steer"`；旧 bridge 回 400 时，页面改用排队重发。
- 审查发现的问题已修：
  - Claude 自己写入的 `queued_command`（子代理交回、跨会话消息）不再显示成用户消息；
  - 写 stdin 不再持有全局锁；
  - Codex 一轮结束后，等 steer 应答最多 3 秒；
  - bridge 重启时，没送达的消息重新排队。
- 合并到 main（3d10fed，在「24 小时内」之后）。测试：Python 234 项、页面全部通过。
- 部署：218 bridge 18:31，备份 `backup-20261207-183100-steer`。217 等 Jonty 在 218 上确认后再部署；网页要等下次发布才有这个设置。
- 默认改为「排队」，选项改名为「直接插入」（9a27372）。
- 218 端到端验证（19:00）：在 218 上加载线上的 bridge 代码，用临时的状态文件和项目目录、真实的 claude（haiku）跑一轮。普通发送正常；在第一条命令后用 steer 发消息，返回 `steered`，最终回答「done BANANA」，只有一个任务，17 秒完成。测试生成的会话目录已删除。
- 217：`deploy-bridge-when-idle.sh 9a27372 steer` 用 `at` 排上，空闲时替换并重启。

## 2026-12-07 设置里的「内网设备」（main `e487514`）

Jonty 的内网机器（130）只有 217 能连到。他不想每次找管理员，要求在设置里自己配置中转。设计见 `docs/superpowers/specs/2026-12-07-relay-devices-design.md`。
- 桥接新增 `relays.py`：中转电脑保存设备和令牌（`relays.json`，0600），保持 SSH 转发并转发 `/relay/<id>/...`（含实时事件）。**以后部署桥接必须带上 `relays.py`**，`deploy-bridge-when-idle.sh` 的 FILES 已加上。
- 云端 `app.py`：机器 id 可为 `<电脑>/<设备>`；设备进机器列表；`/api/codex/relays` 增删查。
- 网页：设置 →「内网设备」（仅 CLI 工作区）。
- 测试：Python 225 项、API、浏览器（除单独运行必失败的 `test_web_login.cjs`）全部通过。
- 部署：218（备份 `backup-20261207-221925-relays`）、130 已更新并重启；217 用 `deploy-bridge-when-idle.sh e487514 relays` 排队（at 任务）。`app.py` 和网页未发布：线上是管理员最新版，另一会话（work-anywhere-c1）的 merge-live 正在合并，已请它合并 main 后一起发布。

## 2026-12-07 合并管理员最新线上版本并上线（22:26，main 538c168）

管理员推送了 `sync/live-20261207`（104b1c6）：他线上的 index.html（a6878dd4）和 app.py（f74576ff），LF 换行，在 ac922ec 基础上开发，不含我们的 CLI 功能。Jonty：「合并管理员最新版本，直接上线」。
- 合并（560ed56 及后续提交）：以 ac922ec 为基准三方合并 index.html，三份都先转成 LF，合完转回 CRLF。
  - 桌面模式和他的线上页面一致，新增 `cliBridge()` = `cliMode()` 且不是 `desktop_ui`；他的 Windows bridge 也可能报 `multi` + `desktop_ui`，这种情况仍按桌面模式处理。
  - CLI 模式保留我们的全部功能，再加上他的「未读消息」「待回答」、新建任务里的「清空」、对话框样式。
  - 他的「重命名/分叉」和队列条（取消排队/立即执行）在 CLI 模式隐藏，因为我们的 bridge 没有这些接口。
  - app.py：main 的版本加上他的 fork/rename、jobs cancel/run 路由，不带 jev 钩子。
- `test_desktop_matches_admin.cjs` 改为对比他的线上版本 104b1c6，覆盖两种 bridge 形态；新增 `test_mobile_cli_admin_features.cjs`、`services/api/test_thread_actions.py`。
- 又合进 work-anywhere-78 的「内网设备」（c7fd61d、b9c18d0、e487514）：
  - app.py 两边的新路由都保留；
  - 设置对话框保留他的 `tabindex` 和 focus、「清空」按钮，并加上 `#relaySettings`；
  - 打开设置时既 focus，也调用 `relayStatus('')`、`loadRelays()`。
- 测试：Python 252 项、页面测试全部通过。
- 发布：22:26 发 index.html（71da2400…）和 app.py（0ad3bade…），备份 `jonty-20261207T222601-0f9c4f`；登录页前后都是 200，`/` 302，未登录 `/api` 401。已推送 GitHub。
- 事故：22:20 快进 main 失败（78 的提交刚进 main），发布脚本按 main 当时的 HEAD e487514 发了出去，于是没有管理员新功能的版本在线上停留了约 6 分钟，22:26 被 538c168 替换。教训：快进和发布要放在同一条 `&&` 命令里，并先确认 HEAD 是要发的那个提交。
- 未处理：
  - 云端 `/etc/voiceide-judge.json` 仍在，但 app.py 已不再调用 jev；
  - 管理员以后同步时，文件仍可能是 LF，需要同样先统一换行再合并。

## 2026-12-08 同步管理员凌晨的提交（`1c726df`）

管理员直接在 GitHub main 上提交了 13 个桌面端改动（近期会话、周/5H 两个圆环和模型菜单里的额度明细、快速/确认发送模式等），并已自己发布：线上网页 `5c9719b2…`、`app.py` `0ad3bade…` 与 `1c726df` 一致，「内网设备」等 CLI 功能都在线上。本地 main 快进到 `1c726df`。
- 他的改动只动 `index.html`，CLI 模式的测试全部通过；6 个描述旧桌面行为的测试已按他的新行为更新（`81517ce`），桌面端逐画面比对改为对照 `1c726df`。浏览器测试除单独运行必失败的 `test_web_login.cjs` 外全部通过，已推送到 GitHub。
- 以后：管理员改桌面端后，把 `test_desktop_matches_admin.cjs` 的 `ADMIN_LIVE` 改成他的新提交。

## 2026-12-08 会话右上角的「最近」（`d2ae5cb`）

设计见 `docs/superpowers/specs/2026-12-08-recent-button-design.md`。两种界面的标题栏右上角都显示「最近」（运行中时加「· 运行 N」，新消息数为角标），点开「近期会话」列出新消息、待回答、运行中和最近 10 条，当前会话高亮，点一条直接跳过去。
- 测试：浏览器测试除单独运行必失败的 `test_web_login.cjs` 外全部通过；与管理员 1c726df 的逐画面比对把这个按钮列为有意差别。
- 发布（07:00）：发布前线上网页、`app.py` 与 GitHub main（`44937e3`）一致；只发 `index.html`，返回哈希 `0eff4edb…` 与 `d2ae5cb` 一致，云端备份 `jonty-20261208T070037-5c8f5a`；登录页前后都是 200。

## 2026-12-08 去掉列表里的「24 小时内」/「近期会话」（`90bcea6`）

有了右上角的「最近」，Jonty 要求去掉列表顶部按 24 小时放会话的分组：CLI 的「24 小时内」和管理员桌面页的「近期会话」（他 12-08 凌晨加的，44d21b7）都去掉，今天的会话回到各自项目里。顶部只剩「运行中」「未读消息」。
- 测试：删除 `test_mobile_recent.cjs`；列表相关测试恢复为没有这个分组；与管理员 1c726df 逐画面比对时，把他的这个分组和项目名列为有意差别。浏览器测试除单独运行必失败的 `test_web_login.cjs` 外全部通过。
- 发布（07:34）：发布前线上与 main `4931e1e` 一致；只发 `index.html`，哈希 `c0cf7ea2…` 与 `90bcea6` 一致，云端备份 `jonty-20261208T073407-860689`；登录页前后 200。

## 2026-12-08 网页端向手机端看齐（CLI 工作区，08:06 上线，main 9a239ab）

Jonty：「以手机端为主，优化一下网页端」。先做了只读核对，结论是手机上的功能电脑上都有，差别在排版和操作方式，另外顺带找到几个问题。以下改动都只在 CLI 工作区生效，`test_desktop_matches_admin.cjs` 不用改：
1. 电脑上的侧栏从固定 300px 改为 `clamp(300px, 160px + 18vw, 400px)`，1280 宽时 390px，和手机一样宽。
2. 项目行在鼠标悬停或键盘聚焦时显示「归档/取消归档」，手机上仍是左滑。
3. 工具不可用时，按钮上直接写「待登录/未接入」；模型菜单里直接显示额度未能刷新的原因，不再只放在悬停提示里。
4. 「↓ 回到最新」放在输入框（含上方提示）上沿往上 12px 处，不再挡住多行草稿。
5. 悬停样式只在能悬停的设备上生效，触屏点过后不再一直高亮。
6. 额度第一次就读取失败时，显示「额度读取失败」；打开模型菜单时立即重试。
7. 手机横屏（`pointer:coarse` 且高度不超过 500）也用手机布局。
8. 触屏平板的提示改为「Ctrl/⌘+Enter 发送，Enter 换行。」：触屏上回车仍是换行，因为网页分不清是外接键盘还是屏幕键盘。
9. 会话标题栏最多显示两行，再长用「…」结尾。
10. 删除了两边都用不到的 CSS。

合并另一会话当天早上的「最近」按钮、删除「24 小时内」时，取它那边的写法。标题两行的测试改用一个能放在「最近」按钮旁边的标题。测试：Python 252 项、页面测试全部通过（新增 `test_mobile_cli_desktop_polish.cjs`）。只发布了 index.html，备份 `jonty-20261208T080642-f43b65`，登录正常。

## 2026-12-08 输入框旁的额度不再空白，跟随机器和工具（08:43 上线，main 3dcb195）

Jonty 问：有的界面输入框旁显示额度百分比，有的不显示，是不是 bug。查下来有 3 个真 bug（新测试在旧页面上失败）：
- 一台机器读取失败后，切到别的机器，仍显示「额度读取失败」，直到新机器回答（最长 15 秒）；
- 额度只保存一份，切回原来的机器时是空白；
- 别的机器「额度快满」的提醒点会被带过来。

另外有 3 种情况是故意留空的：工具没有数字（如 130 上 Gemini 未登录）、第一次回答之前、窄屏运行中且输入框有字时圆环整个让位。

修改（仅 CLI 工作区）：
- 没有数字时显示灰色占位加原因：读取中 / Gemini 未登录 / 额度读取失败 / 暂无额度数据。占位仍可点开模型菜单；没有数字时，打开菜单会立即重读。
- 每台机器单独保存上次的额度和失败状态，切换机器时立即显示对应机器的，并重新读取。
- 窄屏时先缩小圆环、再竖排，最后才去掉圆环。

经 217 中转的 130 也能读到额度。桌面工作区不变。测试：新增 `test_mobile_quota_always.cjs`；Python 252 项、页面测试全部通过。只发布了 index.html，备份 `jonty-20261208T084256-8fbcf1`，登录正常。

## 2026-12-08 权限模式与网页批准（`3628324`）

设计见 `docs/superpowers/specs/2026-12-08-permission-modes-design.md`。模型菜单新增「权限」：完全放权 / 自动审核 / 自动接受改文件 / 每步需批准（Claude、Codex；Gemini 只能完全放权）。AI 需要批准时会话里出现卡片「允许 / 本会话都允许 / 拒绝」，列表显示「等你批准」。
- 218 实测：Claude 写文件允许→已写、命令拒绝→未执行并说明；Codex 命令允许→已执行；自动审核下常规命令不问。
- 合并：线上当时是另一会话整合的 `6919e1d`（不在 main，含 a6df022 和 Gemini 续接 b80d610），已合入（`3628324`），冲突两处已保留双方。本地 main 检出目录有别的会话未提交的改动（4 个文件），没有动它，本地 main 仍在 a6df022。
- 部署：218、130 直接替换重启（218 先装过一次不含 6919e1d 的版本，约 10 分钟后用合并版覆盖）；217 用 `deploy-bridge-when-idle.sh 3628324 approvals` 排队。云端发布 `index.html`、`app.py`（发布前线上 = 6919e1d），返回哈希与 `3628324` 一致，备份 `jonty-20261208T110546-ccc7fa`，登录页前后 200。

## 2026-12-08 手机通知（`bcdd2ce`）

设计见 `docs/superpowers/specs/2026-12-08-phone-notifications-design.md`。设置 →「手机通知」开启后，AI 等你批准或任务结束时推送到这台设备，点通知打开那条会话。iPhone 需先「添加到主屏幕」并从主屏幕打开（主屏幕应用的登录与 Safari 分开，要再登录一次）。
- 测试：Python、API、浏览器（除单独运行必失败的 `test_web_login.cjs`）全部通过。真实推送要用户在手机上开启后才能验证。
- 发布（12:29）：发布前线上与 GitHub main（`ff3bb20`）一致；发 `index.html`、`app.py`、新文件 `push.py`，返回哈希与 `bcdd2ce` 一致，备份 `jonty-20261208T122922-11d83a`，登录页前后 200。桥接无改动。

## 2026-12-09 收尾：61 的修复、新建会话只填名称、CLI 单选（12:38 上线，main 70fb631）

上午 07:00 前后，work-anywhere-61 和我的后台进程都撞上了额度上限。fix-latest（51 个提交，fix2-tests、fix2-page、fix2-bridge 都已合入）和 new-session-title（5 个提交）都没有合并，也没有部署。之后由本会话接手：
- land-all：在 origin/main 上合入 fix-latest 和 new-session-title。冲突两边都保留；过时的测试按后来的设计更新。缺少 `text_preview.py`（管理员 Windows 端的模块，不在 git 里）的两组测试改为跳过。
- 管理员 11:23 的 190ee17 把工具、设备切换改成多选，并去掉了未登录时自动换工具的逻辑。Jonty 决定：**CLI 模式保持单选**，保留自动换工具、默认用上次的工具、旧的会话行样式，也不读取多选保存的列表；多选只在桌面模式。他的团队共享（4f2d1e8、5c8ad10）和图片全部保留。新增 `test_mobile_cli_single_select.cjs`；桌面对比测试固定到 ada3b8b。
- 新建会话（CLI）：「会话名称」可不填。创建时只建一个空会话、不启动 AI，第一条消息才启动 CLI；名称不会被覆盖，没填时用第一条消息的第一行。
- 测试：Python 338 项（跳过 2）、页面 62 个全部通过。
- 发布 12:38：index.html、app.py、push.py，备份 `jonty-20261209T123814-e44643`；发布前确认线上三个文件就是 origin/main 的版本（app.py 只有换行符不同）。登录页 200、`/` 302、未登录 `/api` 401。
- 桥接：每次部署都要带上 7 个模块：claude_bridge、native_sessions、codex_native（新）、gemini_import、claude_account、relays、account_details。
  - 218 于 12:38 更新，备份 `backup-20261209-123838-land-all`。
  - 130 于 12:38 用 restart-bridge.sh 更新，备份 `backup-20261209-123852-land-all`。
  - 217 用 `deploy-bridge-when-idle.sh 70fb631 land-all` 在空闲时替换；该脚本的 FILES 已加上 codex_native.py 和 account_details.py。
