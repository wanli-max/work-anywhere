# Main release workflow

Product changes must be reviewed, committed and integrated into remote `main` before publication. Keep other live features: compare current online source/assets/dependencies against current main, review semantic differences and run relevant regressions. Do not replace a live tree with an old snapshot or resolve conflicts mechanically with ours/theirs.

1. Fetch main and inspect a clean checkout. `scripts/publish_cloud.py --deploy` now requires `--from-head`; the checked-out commit must equal the result of a fresh `git ls-remote origin refs/heads/main`. A checkout on another branch is usable only when it identifies that exact main commit; unpublished branch changes and dirty working files are rejected.
2. Before any live write, save a private, traceable product backup and SHA256 inventory through an existing read-only channel. Cover mobile source/static resources, API/runner modules and present dependency manifests. Check that files did not change while copying. Keep the existing publisher's server-side rollback backup as well. Never put backups, secrets, configuration, user data or account screenshots in Git.
3. A local verified manifest contains `path` (the private ZIP's absolute path) and `sha256` (ZIP digest). The ZIP contains product files under their repository-relative names and `BACKUP-MANIFEST.json` with `files: {relative_path: {sha256, bytes}}`. The client checks ZIP and member digests and requires every selected deployment path to match its reviewed online baseline. Missing or unreadable necessary files must be reported; a product backup is not a whole-server/configuration/data backup.
4. Review the online inventory before `python scripts/publish_cloud.py --prepare`. Prepare is an explicit baseline acceptance, not a merge. Then run `python scripts/publish_cloud.py --deploy --from-head --backup-manifest <private-manifest.json>`. `--only` may restrict an explicitly reviewed release; other live files are retained.
5. The existing server gate performs per-file expected-hash checks, automatic code/Nginx backup, service health checks and rollback. If online state changes, stop and retrieve/review the new baseline; never blindly re-prepare or retry over it. The client publishes blobs from the verified main commit, validates returned hashes and independently reads them back. Save source commit, file hashes and server backup reference. Also verify unmanaged-but-required resources against main without overwriting them unnecessarily.
6. Verify health and authentication remain correct. Test the actual signed-in site twice, including refresh/history/recovery and desktop/mobile layout. Keep distinct screenshots and failures; an unchanged hash or HTTP 200 is not UI acceptance. Do not send real messages, install plugins or spend model budget without the applicable authorization.

Configuration and runtime data have separate ownership and backup rules; they are not required to match source bytes. Generated artifacts should match their documented build provenance, not necessarily an input source file. Preserve queues and unique attachment originals.

Current mechanism limits: the restricted server gate accepts only the mobile entry/vendor JS/CSS and API/runner Python paths, with at most 30 files. It cannot deploy arbitrary static assets/templates or enforce main provenance for other clients; unchanged already-live resources can be inventoried and retained. New/changed unsupported paths require the existing authorized administrator process, not privilege escalation or editing the server publisher. The main/backup checks above are enforced by this repository client. No server publisher or permissions are changed by this workflow.

## Runtime boundaries to preserve

Bridge-owned Goal controls reuse the same native stdio owner. The owner still lives in the bridge process: do not restart the bridge while it owns a live or paused native session. Metadata pause/clear must not terminate the current turn. A desktop-owned stdio session without a supported control endpoint remains read-only from Work Anywhere; this release does not provide desktop hot takeover.

The integrated live service worker caches static assets, but does not cache authenticated application documents. Offline navigation shows a bounded connection-error page; reconnecting loads the latest document. Local attachment drafts remain in their scoped persistent store. Do not describe this as a complete offline application shell or delete draft data while updating the service worker.

## Historical deployment notes

The following records describe earlier topology; inspect current authentication/routing before using them.

# 996 私人测试版部署

- 源码：`/opt/voice-ide`，运行账号 `voiceide`。
- 工作台：`voiceide.service`，仅监听 `127.0.0.1:18996`。
- 公网入口：`996.oridock.com`，由 Nginx 终止 HTTPS 并做 Basic Auth。
- 访问账号：`lipengwan267`。密码只在运行检查时经标准输入传递；服务器的 `/etc/nginx/voiceide.htpasswd` 只保存哈希，不提交到 Git。
- 项目白名单：`/var/lib/voiceide/registry.json`；当前仅有 `voice-ide`。
- 任务与事件：`/var/lib/voiceide/runtime`，不放在公开静态目录。
- Codex：`/var/lib/voiceide/bin/codex`，凭据在独立 `CODEX_HOME`。单任务容器限额 700 MB、1 CPU、128 个进程。
- 本机 Codex 会话：Windows 上 `desktop_bridge.py` 只监听 `127.0.0.1:18997`，使用受限 SSH 用户 `voiceidebridge` 建立到云端同端口的反向隧道。云端 API 使用 `/etc/voiceide-bridge-token` 调用本机桥接服务；电脑离线时返回 503。
- 输入和回复均为文字；语音转文字由手机输入法完成，996 服务不接收录音。

`check_site.py` 检查页面、只读接口和确认门槛，密码从标准输入读取；`check_task.py` 是旧云端任务执行检查，不用于当前手机界面。运行检查时不要向终端输出密码。

这是单用户测试环境。公开给更多用户前，需要用户身份与项目授权、独立计费凭据、执行机器以及取消与审批界面。

## Workspace routing

The shared API now requires X-WorkAnywhere-User, overwritten by Nginx after Basic Auth. Keep the API bound to loopback. /etc/voiceide-workspaces.json maps authenticated names to a workspace; unknown/missing identities fail closed. Each connected workspace needs its own bridge_port and bridge_token_file. An account without a bridge gets a waiting-for-device page and no access to projects, sessions, jobs or events. Legacy cloud runner and download routes are owner-only. Never reuse the owner bridge or token for another account. The current schema supports one bridge per account; multi-device routing is not implemented yet. Password hashes remain in the server htpasswd file, not Git.
