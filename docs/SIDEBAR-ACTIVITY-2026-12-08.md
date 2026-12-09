# 首页运行与未读合并

2026-12-08，基于 `34baa5e`，独立工作区 `/tmp/workanywhere-sidebar-activity-20261208`，分支 `unify-sidebar-activity`。

## 行为

- 左侧「运行中」「未读消息」合成「运行与未读 · N」，N 为该栏目中的会话数。
- 正在运行的会话排在前面，未读结果接在后面，按会话 ID 去重。保留运行、等待执行、待回答、等你批准和未读标记。
- 打开未读结果后沿用原来的已读规则；仍在运行或等待批准的会话继续留在栏目中。没有运行或未读会话时显示计数 0。
- 沿用当前机器、当前工具的筛选规则。近期会话、项目分组、搜索、站内转发和普通聊天入口保持原有行为。
- 手机、电脑网页和桌面桥接工作区使用相同的合并规则，复用现有四套主题的列表样式；保留 `runningTasks` 容器 ID，移除独立的 `completedTasks` 渲染。

## 验证

通过的浏览器回归：

- `test_mobile_sidebar.cjs`：合并顺序、数量、同时运行与未读只显示一次、已读移出、任务结束和项目展开状态。
- `test_mobile_cli_list.cjs`：Claude / Codex / Gemini 筛选、未读保留、搜索和会话跳转。
- `test_mobile_machines.cjs`：机器切换、跨机器未读、待回答提示。
- `test_mobile_tool_badges.cjs`：各工具运行和未读计数。
- `test_mobile_approvals.cjs`：批准请求和状态显示。
- 合入线上同步修复后，侧栏、工具列表、机器切换、工具角标再次通过；`test_mobile_codex_message_sync.cjs` 和 `test_desktop_enter_send.cjs` 也通过。

另外用 Chromium 检查 320 / 390 / 1280px × CLI / 桌面工作区 × 四套主题，共 24 种组合；栏目无横向溢出，行高至少 44px。示例截图和布局记录位于 `artifacts/sidebar-activity/`。未进行 iPhone Safari 真机验收。

两项历史综合测试仍有既存失败：`test_desktop_matches_admin.cjs` 仍要求不存在「近期会话」，`test_mobile_cli_admin_features.cjs` 也有旧的近期会话断言，越过该旧断言后还会等待已改版的 `#quota .quota-item`。已在修改前的 `34baa5e` 复现；本次只更新其中与合并栏目相关的断言和定位器，不改变产品以迎合旧界面基准。

## 发布

只发布 `apps/mobile/index.html`。主工作目录的既有未提交内容未纳入本次变更；API、桥接和任务执行服务不在本次修改范围。

发布前发现线上 HTML 已更新为 `74d6d2c`（Codex 消息保留和实时同步修复），已合入该提交。相对于已发布的 `74d6d2c`，HTML 差异只有本次栏目合并。使用受限发布通道的预期哈希检查避免覆盖其他发布。

2026-12-08 21:36（Asia/Singapore）发布完成：

- 功能提交 `108699f`，合入线上同步修复后的发布提交 `5c18c95`，已推送 `main` 和 `unify-sidebar-activity`。
- 线上 HTML SHA256：`8616d27d8f77c746efa14a894921b1ab892f2da0c012d0597e459438ea24ed40`，发布后再次读取与提交文件一致。
- API 文件哈希前后相同；登录页发布前后均为 HTTP 200。
- 云端回滚备份：`/opt/voice-ide-backups/jonty-20261208T213650-ddec6c/`。如需回滚，只通过发布通道恢复其中的 `apps/mobile/index.html`。
- 发布输出及前后哈希保存在 `artifacts/sidebar-activity/deployment.log`、`online-before.json`、`online-after.json`。
