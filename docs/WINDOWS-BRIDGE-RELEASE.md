# Windows mixed bridge deployment

`services/bridge/windows_multi_bridge.py` combines the desktop Codex handler and a single-project Claude CLI handler. Install this entry as `multi_bridge.py` beside the other bridge modules and the existing private `config.json`. Keep configuration, credentials, state and queue files in place.

The existing CBCR-C14 endpoint uses port **19000**. `VOICEIDE_DESKTOP_PORT` can explicitly override it; the same port is used by the private reverse tunnel. `WORKANYWHERE_CONFIG` defaults to the entry directory's `config.json`.

The adapter preserves the Windows SQLite metadata fast path and its current-account/null-owner filter. A configured metadata reader is complete: the desktop snapshot must not append records from a wider index. Owning-desktop status and recorded runtime still determine activity. Existing `quick-chat-roots.json` directory registrations and their plain-chat project identity survive upgrades. Database URI paths encode spaces and `#` correctly.

The launcher provides the existing configured external project root to native discovery. Resolved symlink targets must remain within home or explicitly configured roots. No HTTP parameter becomes a project grant. This mixed Windows configuration advertises only project-management capabilities shared by both handlers.

Quick-chat reads the same 32 MiB encoded-request budget as the handlers. Ordinary files retain the combined 20 MiB decoded budget. Existing-thread, new-thread and quick-chat routing preserve raw attachments and target provider. Model reading is separate from byte-transport validation.

Validation: `python scripts/test_windows_multi_bridge.py` exercises real loopback HTTP and cloud API forwarding, exact 20 MiB byte integrity, Codex queue persistence, provider/error/token validation, metadata-cache immutability, account isolation and registered chat roots. Workers and real models are disabled in these fixtures.

Release procedure: stage source modules and review their hashes; compare the current visible thread set; wait for Claude jobs and desktop delivery claims to be idle; back up code only; replace modules atomically; restart only the bridge and its owned private tunnel; verify listing, capabilities and original queue/config/token preservation. Roll back code on failure, preserving current task state. Do not terminate the owning desktop/model process or restore stale queue snapshots.
