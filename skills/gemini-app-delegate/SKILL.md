---
name: gemini-app-delegate
description: >-
  Delegate heavy research, native multi-wave Deep Research reports, reasoning
  with explicit Model & Thinking level selection (Neon / Carbon / Helium / Auto
  + low / medium / high), long-form docs/copywriting, offline Python/Swift/Node
  batch work, image rendering, and scoped repo drafts from any AI coding agent
  (Claude Code, Codex, Antigravity, Cursor, OpenCode) to macOS native Gemini.app
  (independent Gemini App quota). Supports zero-focus-stealing pure-AX folder
  authorization (folders add / --auto-authorize-folder), multi-conversation
  concurrency-safe Ultra > Pro > Plus > Free routing, workdir-aware failover,
  live Usage Limits quota checks, and silent weak-model downgrade prevention.
---

# Gemini.app Background Delegation (`gemini-app-delegate` v0.4.0)

Offload suitable work to `/Applications/Gemini.app` (**Task Mode**, **Ask Mode**, or **Native Deep Research**), tapping into your **separate Gemini App quota** instead of your coding agent's primary quota — with **pure-AX Connected Folder auto-authorization, multi-conversation concurrency safety, and workdir-aware `Ultra > Pro > Plus > Free` routing**.

## 1. Execution Modes (`--mode`)

| Mode | Composer Target | Folder Mount Required? | `--model` | `--thinking` | `--direct` | Best For |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `task` *(default)* | `chat-input-mode-assign` | Yes (pre-authorized or `--auto-authorize-folder`) | `helium`, `neon`, `carbon`, ... | No (`THINKING_LEVEL_UNSUPPORTED`) | Optional | Repo analysis, scoped multi-file edits, offline `python3`/`swift`/`git`/`node` batch jobs, `google:search` + local file writeback |
| `ask` | `chat-input-mode-ask` | **No** | `auto`, `helium`, `hydrogen`, `neon`, `carbon`, ... | `low`, `medium`, `high` | No (`DIRECT_EDIT_REQUIRES_TASK_MODE`) | Deep architectural reasoning, second-opinion critiques, copywriting, or questions with bounded `--context-file` inlining (up to 48k chars) |
| `deep-research` | `chat-input-mode-ask` + `Deep Research` (`⌘U` -> `More tools`) | **No** | Optional (`neon`, `carbon`, ...) | No (`THINKING_LEVEL_UNSUPPORTED`) | No (`DIRECT_EDIT_REQUIRES_TASK_MODE`) | Multi-wave autonomous web research with cited long-form reports & automatic two-stage **Research Plan** confirmation |

## 2. Connected Folder Auto-Authorization & Multi-Account Concurrency (v0.4.0)

- **Zero-Focus-Stealing Folder Authorization (`folders add <path>` & `run --auto-authorize-folder`)**:
  - Programmatically navigates `Gemini.app`'s native `NSOpenPanel` (`AXWindow id="open-panel"`) + second-step access consent `AXSheet` (`允许` / `Allow`) via 100% pure macOS Accessibility (`Sidebar` / `where popup` with home-subdir pivot → `ListView` `AXScrollToVisible` + `AXOpen` / `AXDisclosing` → leaf entry → `OKButton` → consent `Allow`) under a session-wide `_FocusGuard` — immediately returning focus to your active app as soon as panels open, with zero `CGEvent` keystrokes, zero clipboard usage, and guaranteed `CancelButton` / `AXSheet` cleanup on errors.
  - Idempotent (`already_authorized: true` when already present), supports localized macOS folder aliases (`Documents`/`文稿`, `Downloads`/`下载`, etc.), refuses `/` (`ROOT_MOUNT_REFUSED`) and `$HOME` (`HOME_MOUNT_REFUSED` unless `--allow-home`), detects hidden dot-directories (`FOLDER_HIDDEN_IN_OPEN_PANEL`), and atomically syncs both `folders_cache.json` and `accounts_state.json`.
- **One-Command Multi-Account Onboarding (`accounts init --scan`)**:
  - Scans all signed-in accounts (`ultra > pro > plus > free`, including Vision OCR no-badge `Free` classification), enables `auto_switch: true`, and pins discovered tiers into `~/.config/gemini-app-delegate/accounts.json` so concurrent agent conversations share a deterministic tier table without redundant switching.
- **Workdir-Aware Routing & Cooldown-Free Folder Failover**:
  - Within the same tier, `rank_accounts()` prefers accounts where `--workdir` is already authorized (`True > unknown > False`).
  - If an account lacks `--workdir` in `--mode task`: with `--auto-authorize-folder` (or `auto_authorize_folders: true`), authorizes the folder in place and retries on the highest-tier account; otherwise fails over to the next eligible account **without** placing the skipped account into quota cooldown.
- **Multi-Conversation Concurrency Safety (`switch.lease` + `in_flight.json` + optional `peer-bus`)**:
  - `switch.lease` (`35s` TTL) ensures concurrent callers wait smoothly across `Gemini.app` account-switch restarts instead of failing with `GEMINI_WINDOW_NOT_FOUND`.
  - Preflight concurrency guard defaults to `15` in-progress conversations (matching Google Gemini Tasks' official concurrent running limit across plans; override via `--max-concurrent`, `GEMINI_DELEGATE_MAX_CONCURRENT`, or `accounts.json` `max_concurrent_tasks`; `0` disables). Real `SEND_BTN_MISSING` errors remain preserved whenever active count is below the configured limit.
  - Shared `in_flight.json` tracks all active delegated jobs across processes (auto-pruned on completion sentinel or after `7200s`) and blocks account switches (`ACCOUNT_SWITCH_BLOCKED_BY_ACTIVE_TASK`) even before `Gemini.app`'s sidebar renders `"in progress"`.
  - Best-effort `peer-bus broadcast` (`[FYI|NO_REPLY]`) notifies sibling agents on account switches or failovers when `peer-bus` is installed.
- **Meaningful Sidebar Conversation Titles (`--title` + Automatic Topic Derivation)**:
  - Task Mode automatically derives a concise `[<project>] <topic>` title from `--workdir` + `--prompt` (or uses explicit `--title` / MCP `title`) and puts it on line 1 of the Gemini.app composer dispatch message, so Gemini.app's sidebar and window titles show what each job is actually doing (instead of generic `"任务文件执行与结果输出"`). Pass a concise `--title` (e.g. `--title "Audit state machine"`) whenever dispatching for best sidebar clarity.
- **3-Layer Silent Weak-Model Downgrade Guard (Lazy-First, Zero Settings Popup on Normal Dispatches)**:
  1. **Lazy Pre-dispatch Quota Gate (`lazy_quota_check: true` by default)**: Normal `run` dispatches do NOT pop open `Settings → Usage limits` (`用量限额`); Settings is opened only on explicit `accounts quota` / `accounts scan` / `run --check-quota` (forces live reload), when cached usage is at high water (`>= 80%`) and stale (`> 5m`), when confirming cooldown recovery (`force_refresh=True`), or once on Layer 2/3 exhaustion to capture an exact `resets_at` timestamp (configurable via `accounts config --lazy-quota {on,off}`).
  2. **Model Popover Gate**: Detects `enabled == False`, `"Limit reached"` / `"已达到上限"`, or rejected selector switches (`MODEL_QUOTA_EXHAUSTED`) inside the main window.
  3. **Composer Quota Banner Gate**: Detects composer quota disclaimers (`QUOTA_EXHAUSTED`) inside the main window.

## 3. CLI Usage (Works from Any Shell or Agent)

```bash
# Recommended one-time multi-account setup (scans tiers, quotas & folders; pins tiers; enables auto_switch)
gemini-app-delegate accounts init --scan

# Inspect or programmatically authorize a Connected Folder via pure-AX NSOpenPanel (zero focus steal)
gemini-app-delegate folders --workdir ~/projects/my-app
gemini-app-delegate folders add ~/projects/my-app

# Inspect setup, live models, and signed-in account quotas
gemini-app-delegate doctor
gemini-app-delegate models --mode ask
gemini-app-delegate accounts list
gemini-app-delegate accounts quota --refresh

# Optional policy tuning
gemini-app-delegate accounts switch user-a@example.com
gemini-app-delegate accounts set-tier user-a@example.com ultra --priority 1
gemini-app-delegate accounts config --quota-threshold 95 --auto-switch on --auto-authorize-folders off --lazy-quota on

# 1. Task Mode + auto multi-account routing + readable sidebar title + on-demand pure-AX folder authorization
gemini-app-delegate run \
  --account auto \
  --mode task \
  --model neon \
  --title "Architecture audit & refactor plan" \
  --workdir ~/projects/my-app \
  --auto-authorize-folder \
  --context-file ~/projects/my-app/README.md \
  --prompt "Audit the architecture and write concrete refactoring recommendations" \
  --no-wait

# 2. Ask Mode + Model + Thinking level (NO Connected Folder mount required; inlines --context-file)
gemini-app-delegate run \
  --account auto \
  --mode ask \
  --model neon \
  --thinking high \
  --context-file ~/projects/my-app/docs/spec.md \
  --prompt "Stress-test this state machine design for race conditions and edge cases" \
  --no-wait

# 3. Native Deep Research (auto-confirms two-stage Research Plan & extracts final report into result.md)
gemini-app-delegate run \
  --account auto \
  --mode deep-research \
  --prompt "Compare 2026 local-first CRDT sync engines across mobile, web, and SQLite with primary URLs" \
  --no-wait

# 4. Scoped direct edits inside a project folder (Task Mode + Carbon)
gemini-app-delegate run \
  --mode task \
  --model carbon \
  --workdir ~/projects/my-app \
  --direct \
  --prompt "Update copy in src/views/ according to docs/copy-spec.md and list changed files" \
  --no-wait

# Poll / wait / read results (extracts Ask & Deep Research responses losslessly without clobbering clipboard)
gemini-app-delegate status <job_id>
gemini-app-delegate wait <job_id> --timeout 900
gemini-app-delegate read <job_id>
gemini-app-delegate jobs
```

## 4. MCP Tools (`gemini-app-delegate --mcp` — 11 Tools)
- `gemini_app_doctor` — verify `cua-driver`, `Gemini.app` window, native AX trust, accounts state, and folder cache
- `gemini_app_folders` — list pre-authorized Connected Folders & match a `workdir`
- `gemini_app_add_folder` — programmatically authorize a local directory in `Gemini.app` Connected Folders via pure-AX `NSOpenPanel` (`path`, `allow_home`, `account`)
- `gemini_app_models` — inspect live models (`auto`, `helium`, `neon`, `carbon`, ...) with `enabled` & `quota_reached` flags and Thinking level support
- `gemini_app_accounts` — multi-account `list`, `quota`, `scan`, `init`, `set_tier`, and `config`
- `gemini_app_switch_account` — safely switch active `Gemini.app` account (guarded by `in_flight.json` + UI Active-Task Safety Lock)
- `gemini_app_delegate` — dispatch a background `task`, `ask`, or `deep-research` job (`mode`, `model`, `thinking`, `account`, `quota_threshold`, `force_switch`, `failover`, `auto_authorize_folder`, `auto_confirm`, `plan_confirm_timeout`, `wait: false` by default)
- `gemini_app_status` / `gemini_app_wait` / `gemini_app_read_result` / `gemini_app_jobs`

## 5. Safety Guardrails
- **100% Backwards-Compatible**: Omitting v0.2.0–v0.4.0 flags runs earlier workflows identically; automatic folder authorization is strictly opt-in (`--auto-authorize-folder` or `auto_authorize_folders: true`).
- **No Silent Weak-Model Fallback**: If all signed-in accounts are exhausted or in cooldown, raises `ALL_ACCOUNTS_EXHAUSTED` with earliest `next_reset_at` rather than silently running on a downgraded model.
- **Atomic Dual-Ledger & Per-Account Folder Isolation**: Every folder read/add atomically updates both `folders_cache.json` (`by_account[email]`) and `accounts_state.json` (`authorized_folders_count`, `folders_updated_at`).
- **Clipboard, Panel & Focus Safe**: `_FocusGuard` preserves your active app and window z-order; `NSOpenPanel` cleanup always presses `CancelButton` on errors; `PasteboardGuard` restores all `NSPasteboard` item types losslessly.
- **Git Cleanliness**: `.gemini-handoff/` is added only to `.git/info/exclude`, never tracked `.gitignore`.
