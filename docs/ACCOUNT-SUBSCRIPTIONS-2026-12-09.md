# 账号与订阅（实验）

打开「设置 → 账号与订阅」，选择机器，查看 Codex、Claude Code、Gemini 的默认登录账号和订阅级别。查看另一台机器不会切换正在使用的会话。手机、主屏幕网页和桌面浏览器共用入口。

## 信息来源与边界

- Codex：通过本机 app-server 的 `account/read` 读取邮箱和 `planType`，不启动会话或模型任务，不主动刷新令牌。已知套餐显示友好名称；例如本机返回的 `sci` 保留原标识，不推断为 Pro。
- Claude Code：通过 `claude auth status --json` 读取邮箱和 `subscriptionType`。Max 只在工具明确提供 `planTier` 时显示倍率，不按额度推测 5x / 20x。
- Gemini 当前接入 Antigravity：只提取本机登录记录的 `id_token_email`。现有 `agy usage --json` 提供额度，不提供订阅级别，因此显示「订阅未知」。不将 consumer / enterprise 登录方式或可用模型推断为 Google AI Pro / Ultra。
- API 按量计费、订阅、未登录、未接入、读取失败、旧桥接尚不支持分别显示。项目单独配置的 API 凭据可能与机器默认账号不同。
- 仅已升级的 CLI 桥接报告这些信息；旧桌面桥接显示「暂不支持」和升级提示，不把缺失信息当作未登录。Windows 原桌面桥接本次未部署。

官方接口参考：[Codex account/read](https://learn.chatgpt.com/docs/app-server#auth-endpoints)、[Claude Code auth status](https://code.claude.com/docs/en/cli-reference)、[Antigravity usage](https://antigravity.google/docs/cli/commands/usage/)。

## 实现

`account_details.py` 为三个工具分别执行有超时的后台读取，最多每分钟一次。同一个工具的并发读取合并，GET `/usage` 只返回缓存和 loading 状态；账号读取不阻塞任务锁或任务执行队列，不更改原额度刷新和限流退避策略。

响应只包含允许的账号展示字段，不返回令牌、Cookie、密钥、凭据对象、命令 stderr 或异常原文。新账号信息不写入磁盘缓存、任务状态或浏览器持久存储；失败时清除上一次账号，避免把旧账号当作当前账号。云端 API 已透传 `/usage` 的 JSON，本次只部署网页和机器桥接。

界面使用现有主题、原生 dialog / select 和至少 44px 的按钮；机器切换以请求序号隔离迟到响应，关闭面板后停止轮询。加载中、离线和旧桥接均有独立说明，账号文本通过 textContent 渲染。

## 验证与发布

- `test_account_details.py`：真实协议形状、订阅/API/退出登录区分、未知套餐、Gemini 不猜测级别、凭据过滤、缓存并发、失败清除和 Codex 超时终止。
- `test_mobile_accounts.cjs`：三工具、切换机器不改变会话、乱序响应、读取中、离线、未接入、旧桥接、API、未登录、安全文本、浏览器存储、Esc 焦点恢复；320 / 390 / 1280px、四套主题。Chromium 验证，未做 iPhone 真机验收。
- 桥接 HTTP 测试确认账号字段附加到原额度响应、任务状态不变。部署测试确认新增模块可安装，健康检查失败会恢复旧代码并删除新增模块，保留最新任务状态。
- 发布前保留 217/218 已部署但尚未合入主分支的桥接修复，基线来自 `2ffaefe`；这两台机器的实际桥接相同，本次相对线上只增加账号导入、缓存对象和 `/usage` 字段。对应既有测试一并保留。

验收结果：账号模块 7 项、桥接 123 项及新增模块安装/回滚测试通过。全量脚本回归 284 项中 282 项通过，原桌面桥接因仓库缺少 `text_preview.py` 而导致的 `test_models`、`test_runtime_status` 加载错误仍存在。账号页面、主题设置、机器切换、额度展示和 Codex Fast 浏览器测试通过；同时修正原主题测试过期的颜色期望和额度测试未区分首页/会话入口的定位器。

真实只读核验：217 / 218 的 Codex 均返回 `sci`；Claude Code 分别返回 Max / Team；Antigravity 均能读取邮箱，但未提供订阅级别。测试输出仅记录是否有邮箱，不打印真实账号或凭据。

隔离工作区：`/tmp/workanywhere-account-subscriptions-20261209`。截图、测试日志与发布记录位于 `artifacts/accounts/`。本次未修改主工作目录原有未提交内容。

桥接通过独立用户服务等待连续两次无运行/排队任务后更新；比对实时文件哈希，先备份、再安装，验证原 Fast 能力及三个账号读取状态。错误只回滚代码，不回滚任务数据。云端只通过受限发布通道更新已提交 HTML，记录备份并检查登录和 API 哈希。

### 2026-12-09 09:47 上线记录（UTC+8）

- 功能提交 `97c5454`；合入最新会话恢复修复的集成版本 `4f8634d`；验收记录 `4f47e7a`。已推送 `main` 和 `feature/account-subscriptions`。
- 网页 HTML SHA256：`230cdbfcd817a58da8a61e0b3f9adb806b443ab9c1401bd3a421fd0f8815cb0a`，上线后再次核对一致；API 保持 `d779c78faa769a94600dd10b727e82c0cdb8d8268d2e286de77f6ab8e326fb94`，登录页前后均为 200。
- 云端备份：`/opt/voice-ide-backups/jonty-20261209T094718-5dd312/`。
- 218 已于 09:47:25 更新成功：31 条会话正常、6 条 Gemini 原生导入能力保留、8 个 Codex Fast 模型保留，三个账号读取器均 ready。ready 表示读取成功，Gemini 的订阅级别仍未知。
- 218 备份：`~/.local/share/workanywhere/backup-20261209-094722-accounts-4f8634d7/`。
- 217 此时仍有 2 条运行/排队任务，尚未安装；独立服务 `workanywhere-accounts-4f8634d.service` 正在等待空闲，最多三小时。期间原桥接若有其他变更，会停止覆盖。更新完成前页面显示尚不支持。
- 两台机器的暂存目录：`~/.local/share/workanywhere/deploy-accounts-4f8634d/`，成功后写入 `result.json`；用 `journalctl --user -u workanywhere-accounts-4f8634d.service --no-pager` 查看后续状态。
- 部署桥接 SHA256：`48ab8fdd6815af99f5eb51461a9c8fdf699392e6a9b854a67407df84f3ecc478`；新增账号模块：`cdd4e1d32642aec8ab9bca6f8ecc6148651ebdeb362afc46d6e11fe388c5df1a`。
- 回滚时在空闲状态恢复备份中的 `claude_bridge.py`，删除本次新增的 `account_details.py` 并重启桥接；不覆盖当前任务状态。网页通过受限发布通道恢复上述云端备份中的 HTML。
