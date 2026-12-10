# 运行中发送（steering）

网页 CLI 模式下，一轮还在运行时再发一条消息：「直接插入」把它送进正在运行的这一轮，代理在下一步就能看到，不打断；「排队」则等这一轮结束再作为新一轮执行（以前的唯一做法）。设置在网页「设置」里，只对 CLI 工作区生效。

## 可行性（2026-12-07 在 217 上实测）

实验都在 `/tmp/steer-exp/*` 的空目录里做（`allowed_root` 不收 HOME 以外的目录，所以不会出现在会话列表里），做完按 id 删掉了各自产生的会话文件。提示词都是：「把 `sleep 4` 作为三个独立的命令依次执行，三次之后回一句 "done"」；第一个命令结束后插入：「Also: at the very end of your final reply, add the word BANANA.」。

### Claude Code 2.1.301：可以

`claude -p --input-format stream-json --output-format stream-json --verbose --include-partial-messages --replay-user-messages --model haiku …`，stdin 写 `{"type":"user","message":{"role":"user","content":…},"uuid":…}`，第一条之后不关 stdin。

- 第 1 个工具结果后（6.2 s）写入第二条：回放（`isReplay`）在 11.5 s，即第 2 个工具结果之后被带进下一次请求；最终回答 `done BANANA`，只有 **1 个 `result`**（`num_turns 4`）。
- 不关 stdin 时 `result` 之后进程一直等下一条输入（20 s 无输出），所以收到 `result` 就要关 stdin。
- 在最终回答开始输出时（17.3 s）写入：第一轮照常以 `done` 结束（`result` #1），这时立刻关 stdin，Claude 仍会把已经收到的那条作为新一轮处理（再来一个 `system init`，`result` #2 `done BANANA`），然后退出。所以「收到第一个 `result` 就关 stdin、读到 EOF 为止」不会丢消息。
- 会话文件：被并入当前轮的消息记为 `type: attachment`、`attachment.type: queued_command`（`prompt`、`source_uuid` = 写入时给的 uuid），没有 `user` 行；没赶上而成为新一轮的，记为普通 `user` 行（`uuid` = 写入时给的 uuid）。两种都不会重复。

### Codex（VS Code 扩展里的 codex-cli 0.174.0-alpha.17）：可以

`codex app-server --stdio` 的协议里有 `turn/steer`（`codex app-server generate-ts` 生成的 `v2/TurnSteerParams.ts`）：`{threadId, input: UserInput[], expectedTurnId, clientUserMessageId?}`，返回 `{turnId}`。

- 第 1 个命令结束后发 `turn/steer`：立刻返回同一个 `turnId`，紧接着一个 `userMessage` 条目（`clientId` = 我们给的 id）出现在这一轮里；最终 `done BANANA`，只有 **1 个 `turn/completed`**。
- 在最终回答输出时发：也被接受，这一轮先出 `done`，再出这条 `userMessage`，再出 `done BANANA`，仍是 1 个 `turn/completed`。
- `turn/completed` 之后再发：`{"code":-32600,"message":"no active turn to steer"}`，此时改为排队。
- rollout 文件里它是普通的 `response_item` 用户消息，按时间排在这一轮中间，`codex_rollout` 原样显示。
- 实验会话用 app-server 自己的 `thread/delete` 删除（rollout 文件和 state 库里的行都没了）。

### Gemini（agy 1.5.24）：不可以，改为排队

`agy --input-format stream-json --output-format stream-json --model gemini-4-hydrogen-low …`，第 1 个命令结束后（9.3 s）再写一行 `{"event":"user",…}`：这一轮照常以 `done` 结束（`result` #1，23.4 s），然后 agy 把第二行作为**下一轮**执行（step 8 `user_input`，`result` #2 `done BANANA`）。agy 的更新说明也写明 stream-json 输入是 "runs one turn per message in a single conversation"。没有找到插入当前轮的办法，所以 Gemini 的「直接插入」按排队处理。实验会话用 `agy conversations clean -y <id>` 删除，它留下的 `brain/<id>` 目录另行删除。


## 桥接（services/bridge/claude_bridge.py）

- `POST /threads/<id>/turns` 新增 `mode: "steer"`（`immediate`、`queue` 不变，旧页面不受影响）。这条会话有正在运行、能接收的任务时，消息送进这一轮，返回 `202 {"status":"steered","job_id":<运行中的任务>,"message_id":…}`；送不进去（Gemini；任务还没开始或正在停止；Claude 已经给出这一轮的 `result`；Codex 还没拿到 turn id 或回答 `no active turn to steer`）就按 `queue` 排队，返回 `{"status":"waiting","steer":"queued","job_id":<新排队任务>}`。会话空闲时 `steer` 和 `immediate` 一样直接开始。
- 写入：`POST` 在全局锁 `LOCK` 下只记下这条消息（加进 `messages` 和任务的 `steers`，标 `writing`），放开锁后才写进代理的 stdin（`post_turn`）。代理不读 stdin、管道写满时，阻塞的只是这一个请求，别的请求和任务照常。写失败（这一轮已经关了输入、管道断了）就改为排队，返回 `queued`。写的过程中任务结束了，由写的一方按任务的结果处理这条（`steer_written`），任务结束时跳过标着 `writing` 的。
- Claude：命令行改为 `--input-format stream-json --replay-user-messages`，第一条和之后插入的消息都以 stream-json 行写进 stdin，插入的带上 `uuid`。收到第一个 `result` 就关 stdin（和插入共用一把锁，关了之后的插入一律排队），然后读到进程退出，以最后一个 `result` 为准。Claude 回放（`isReplay`）某条消息即表示这一轮收下了它。
- Codex：拿到 `turn/start` 的 turn id 后才接收插入，发 `turn/steer`（请求 id 从 100 起）。`POST` 在锁外最多等 5 秒（`STEER_CONFIRM_WAIT`）等 Codex 回答：成功就回答 `steered`；报错就把这条改成排队任务，返回 `queued`。成功只表示 Codex 接受了：这一轮出现 `clientId` 等于这条消息 id 的 `userMessage` 条目（`item/started` 或 `item/completed`，可能早于 `turn/steer` 的回答）时才算收下；在那之前它和 Claude 还没回放的一样，历史里显示桥接的副本，停止时放回输入框，这一轮结束（失败或完成）时还没出现就改为排队。`turn/completed` 时如果还有 `turn/steer` 没回答，继续读，最多再等 3 秒（`STEER_ANSWER_WAIT`；app-server 这时不会自己退出，所以它的输出在单独的线程里读），到时还没回答就结束任务，这些消息改为排队。
- 记录：插入的消息立即以 `{"id": message_id, "role": "user"}` 加进会话的 `messages`（页面马上能看到，位置就是发送时），同时记在任务的 `steers` 里（`delivered` / `dropped` / `queued_as`）。历史来自会话文件时，这一轮还没收下的插入消息补在最后；收下以后只出现在会话文件里它被收下的位置（Claude 用同一个 id，见上；Codex 在 rollout 里是普通用户消息）。
- 结束：Claude 正常结束时它读到的都已处理；失败的任务里没被收下的插入消息改为排队任务（和排队消息一样在下一轮执行）；Codex 的任务不论成败，没回答的、接受了但没出现在这一轮的也一样。桥接重启时被标为失败的任务也一样（`fail_interrupted_jobs`），按发送顺序排队。停止时没被收下的插入消息和排队消息一起按发送顺序放回 `cancelled`（页面会放回输入框），它们的 id 列在 `withdrawn` 里，页面据此去掉对应的气泡。

## 页面（apps/mobile/index.html）

- 设置里新增「运行中发送：直接插入 / 排队」，只在 CLI 工作区显示（`.cli-only`），存在 `localStorage['workanywhere-running-send']`（`steer` 为直接插入，其它为排队，默认排队），和配色一样退出登录也保留。桌面工作区（管理员的页面）不变，`scripts/test_desktop_matches_admin.cjs` 不用改。
- 直接插入：会话在运行（或有排队任务）且输入框有字时按钮是「发送」（不是「排队发送」），Enter 立即发送 `mode: "steer"`；桥接回答 `steered` 就把消息作为已发送的用户消息立刻显示（`local:steer:<message_id>`，历史里有了以后按文字对上，换成桥接的 id），不显示「任务已收到，等待执行」；回答 `waiting`（`steer: "queued"`）就和以前排队一样显示。空输入框时仍是「■ 停止」。Claude 即使在列表中显示空闲也会发送 `steer`，由桥接按收到消息时的状态决定：会话空闲就开始新一轮，正在运行且可接收就插入。确认模式沿用设置中的选择，也可为单条消息改选「排队执行」。
- Gemini 会话做不到插入，所以运行中仍显示「排队发送」、发 `queue`。
- 选择「排队发送」时，网页发送 `queue`。Codex 会话把待执行的指令按顺序列在输入框上方，开始执行后显示在对话里。
- 旧桥接不认识 `steer`，会以 400「无效模型或执行模式」拒绝且不收下消息；页面这时自动改用 `queue` 再发一次。
- 测试：`scripts/test_mobile_steer.cjs`；`test_mobile_stop.cjs`、`test_mobile_rewrite.cjs`、`test_mobile_quota_chip.cjs` 固定为「排队」（它们测的是排队和最宽的「排队发送」按钮），`test_mobile_cli_send.cjs` 运行中的那次发送改为 `steer`。
