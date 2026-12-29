---
name: gemini-app-delegate
description: >-
  Delegate heavy research, native multi-wave Deep Research reports, reasoning
  with explicit Model & Thinking level selection (Carbon / Neon / Helium / Auto
  + low / medium / high), long-form docs/copywriting, offline Python/Swift/Node
  batch work, image rendering, and scoped repo drafts from any AI coding agent
  (Claude Code, Codex, Antigravity, Cursor, OpenCode) to macOS native Gemini.app
  (independent Gemini App quota). Supports zero-focus-stealing pure-AX folder
  authorization (folders add / --auto-authorize-folder), 3-layer Fullscreen Video
  & cross-Space zero-interruption dispatch (async all-layer NSMenu scan + parent-mount
  --reuse-conversation + optional CGVirtualDisplay display on|off|status & --virtual-display),
  multi-conversation concurrency safety (default 15 concurrent running tasks),
  Ultra > Pro > Plus > Free workdir-aware routing, live Usage Limits quota checks,
  and silent weak-model downgrade prevention.
---

# Gemini.app Background Delegation (`gemini-app-delegate` v0.4.0)

Offload suitable work to `/Applications/Gemini.app` (**Task Mode**, **Ask Mode**, or **Native Deep Research**), tapping into your **separate Gemini App quota** instead of your coding agent's primary quota — with **pure-AX Connected Folder auto-authorization, multi-conversation concurrency safety, and workdir-aware `Ultra > Pro > Plus > Free` routing**.

## 1. Execution Modes (`--mode`)

| Mode | Composer Target | Folder Mount Required? | `--model` | `--thinking` | `--direct` | Best For |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `task` *(default)* | `chat-input-mode-assign` | Yes (pre-authorized or `--auto-authorize-folder`) | `helium`, `neon`, `carbon`, ... | No (`THINKING_LEVEL_UNSUPPORTED`) | Optional | Repo analysis, scoped multi-file edits, offline `python3`/`swift`/`git`/`node` batch jobs, `google:search` + local file writeback |
| `ask` | `chat-input-mode-ask` | **No** | `auto`, `helium`, `hydrogen`, `neon`, `carbon`, ... | `low`, `medium`, `high` | No (`DIRECT_EDIT_REQUIRES_TASK_MODE`) | Deep architectural reasoning, second-opinion critiques, copywriting, or questions with bounded `--context-file` inlining (up to 48k chars) |
| `deep-research` | `chat-input-mode-ask` + `Deep Research` (`⌘U` -> `More tools`) | **No** | Optional (`neon`, `carbon`, ...) | No (`THINKING_LEVEL_UNSUPPORTED`) | No (`DIRECT_EDIT_REQUIRES_TASK_MODE`) | Multi-wave autonomous web research with cited long-form reports & automatic two-stage **Research Plan** confirmation |

**Recommended Model Choice (Field-Tested)**:
- **Deep web / competitive / market research**: `--mode deep-research --account auto` (optional `--model neon`).
- **Repo audits, UI/design critiques, UX/architecture decision rulings, and multi-file `--direct` edits**: `--mode task --model carbon --account auto` (prefer `carbon` over `neon` for deep judgment and dense multi-step engineering).
- **Lighter local analysis or drafts**: `--mode task --model neon --account auto`.
- **Reasoning without folder mounts**: `--mode ask --model neon --thinking high --account auto` (supports `--thinking low|medium|high` and inlines `--context-file` up to 48k chars).

## 2. Connected Folder Auto-Authorization & Multi-Account Concurrency (v0.4.0)

- **Zero-Focus-Stealing Folder Authorization (`folders add <path>` & `run --auto-authorize-folder`)**:
  - Programmatically navigates `Gemini.app`'s native `NSOpenPanel` (`AXWindow id="open-panel"`) + second-step access consent `AXSheet` (`允许` / `Allow`) via 100% pure macOS Accessibility (`Sidebar` / `where popup` with home-subdir pivot → `ListView` `AXScrollToVisible` + `AXOpen` / `AXDisclosing` → leaf entry → `OKButton` → consent `Allow`) under a session-wide `_FocusGuard` — immediately returning focus to your active app as soon as panels open, with zero `CGEvent` keystrokes, zero clipboard usage, and guaranteed `CancelButton` / `AXSheet` cleanup on errors.
  - Idempotent (`already_authorized: true` when already present), supports localized macOS folder aliases (`Documents`/`文稿`, `Downloads`/`下载`, etc.), refuses `/` (`ROOT_MOUNT_REFUSED`) and `$HOME` (`HOME_MOUNT_REFUSED` unless `--allow-home`), detects hidden dot-directories (`FOLDER_HIDDEN_IN_OPEN_PANEL`), and atomically syncs both `folders_cache.json` and `accounts_state.json`.
- **One-Command Multi-Account Onboarding (`accounts init --scan`)**:
  - Scans all signed-in accounts (`ultra > pro > plus > free`, including Vision OCR no-badge `Free` classification), enables `auto_switch: true`, and pins discovered tiers into `~/.config/gemini-app-delegate/accounts.json` so concurrent agent conversations share a deterministic tier table without redundant switching.
- **Workdir-Aware Routing & Cooldown-Free Folder Failover**:
  - Within the same tier, `rank_accounts()` prefers accounts where `--workdir` is already authorized (`True > unknown > False`).
  - If an account lacks `--workdir` in `--mode task`: with `--auto-authorize-folder` (or `auto_authorize_folders: true`), authorizes the folder in place and retries on the highest-tier account; otherwise fails over to the next eligible account **without** placing the skipped account into quota cooldown.
- **Multi-Conversation Concurrency Safety (`switch.lease` + `in_flight.json` + `--reuse-conversation` + optional `peer-bus`)**:
  - `switch.lease` (`35s` TTL) ensures concurrent callers wait smoothly across `Gemini.app` account-switch restarts instead of failing with `GEMINI_WINDOW_NOT_FOUND`.
  - Preflight concurrency guard defaults to `15` in-progress conversations (matching Google Gemini Tasks' official concurrent running limit across plans; override via `--max-concurrent`, `GEMINI_DELEGATE_MAX_CONCURRENT`, or `accounts.json` `max_concurrent_tasks`; `0` disables). Reaching the configured limit raises `CONCURRENCY_LIMIT_REACHED`; real `SEND_BTN_MISSING` errors remain preserved whenever active count is below the configured limit.
  - **3-Layer Fullscreen Video & Cross-Space Dispatch (`--reuse-conversation <cid|auto>`, `display on|off|status`, `--virtual-display off|auto|persistent`)**:
    1. **Layer 1 (Async All-Layer `NSMenu` Scan)**: `cua-driver` queries `list_windows({"pid": pid})` to scan layer-101 (`NSPopUpMenuWindowLevel`) popup windows first while polling concurrently alongside an async background `AXPress` (with transient `user_busy` retry).
    2. **Layer 2 (Parent-Mount & History-Enriched Zero-Menu Thread Reuse)**: Reusing an idle Task thread skips opening Connected Folders `NSMenu` and enforces three hard checks before typing: idle state (`CONVERSATION_BUSY`), mounted target/ancestor folder chip (`REUSE_FOLDER_NOT_MOUNTED` / `REUSE_FOLDER_MISMATCH`), and non-conflicting window/row title (`REUSE_TITLE_PROJECT_MISMATCH`). When macOS WindowServer suppresses off-Space `NSMenu` instantiation (`FOLDER_MENU_EMPTY`), `_find_reuse_candidates` enriches folder metadata from recent job history and matches exact `workdir` first, then narrowest-first covering `mounted_folders` (`reuse_reason: "folder_menu_empty_fallback"`).
    3. **Layer 3 (Background `CGVirtualDisplay` Workspace & Rescue)**: Run `gemini-app-delegate display on` once before Fullscreen Video (spawns a 180s TTL keepalive, guards against `(0, 0)` main-display mirroring, and parks `Gemini.app` on an independent active Space; `display off` restores original window bounds), or opt into `--virtual-display auto|persistent` (`accounts config --virtual-display` / `GEMINI_DELEGATE_VIRTUAL_DISPLAY`; default `off` guarantees zero display-reconfiguration flicker, and same-Space `on_current_space=true` dispatches never touch virtual displays).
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

# Optional policy tuning & Fullscreen Video background virtual display
gemini-app-delegate accounts switch user-a@example.com
gemini-app-delegate accounts set-tier user-a@example.com ultra --priority 1
gemini-app-delegate accounts config --quota-threshold 95 --auto-switch on --auto-authorize-folders off --lazy-quota on --virtual-display off
gemini-app-delegate display on
gemini-app-delegate display status
gemini-app-delegate display off

# 1. Task Mode + auto multi-account routing + readable sidebar title + on-demand pure-AX folder authorization
#    For multi-line or code-bearing prompts, prefer --prompt-file or a single-quoted heredoc (--prompt -).
gemini-app-delegate run \
  --account auto \
  --mode task \
  --model carbon \
  --title "Architecture audit & refactor plan" \
  --workdir ~/projects/my-app \
  --auto-authorize-folder \
  --context-file ~/projects/my-app/README.md \
  --prompt-file /tmp/audit-prompt.md \
  --no-wait

# 1b. Reuse a verified idle same-workdir Task thread (avoids opening Connected Folders NSMenu; handy off-Space)
gemini-app-delegate run \
  --mode task \
  --model carbon \
  --workdir ~/projects/my-app \
  --reuse-conversation auto \
  --max-concurrent 15 \
  --prompt - \
  --no-wait <<'EOF'
Follow up on the audit and update docs/refactor-plan.md with concrete milestones.
EOF

# 2. Ask Mode + Model + Thinking level (NO Connected Folder mount required; inlines --context-file)
gemini-app-delegate run \
  --account auto \
  --mode ask \
  --model neon \
  --thinking high \
  --check-quota \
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

# Poll / wait / respond to paused `needs_attention` cards (wait exits 3) / read results
gemini-app-delegate status <job_id> --check-ui
gemini-app-delegate wait <job_id> --timeout 900
gemini-app-delegate respond <job_id> --action continue --wait   # or --action stop / --button "<label>"
gemini-app-delegate read <job_id>
gemini-app-delegate jobs

# Overnight unattended dark-screen guard & silent unlock waiter (never runs `caffeinate -u`)
gemini-app-delegate night on --dim --json
gemini-app-delegate night status --json
gemini-app-delegate night off --json
gemini-app-delegate wait-unlock --poll-interval 5 --ensure-night --json
gemini-app-delegate display on --night-mode [--dim]
gemini-app-delegate run --night-mode ...
```

## 4. MCP Tools (`gemini-app-delegate --mcp` — 13 Tools)
- `gemini_app_doctor` — verify `cua-driver`, `Gemini.app` window, native AX trust, accounts state, virtual display policy, and folder cache
- `gemini_app_folders` — list pre-authorized Connected Folders & match a `workdir`
- `gemini_app_add_folder` — programmatically authorize a local directory in `Gemini.app` Connected Folders via pure-AX `NSOpenPanel` (`path`, `allow_home`, `account`)
- `gemini_app_models` — inspect live models (`auto`, `helium`, `neon`, `carbon`, ...) with `enabled` & `quota_reached` flags and Thinking level support
- `gemini_app_accounts` — multi-account `list`, `quota`, `scan`, `init`, `set_tier`, and `config` (including `virtual_display_mode`)
- `gemini_app_display` — manage a persistent background `CGVirtualDisplay` workspace (`action`: `"on"` | `"status"` | `"off"`, `width`, `height`, `name`) for zero-interruption Fullscreen Video dispatch
- `gemini_app_switch_account` — safely switch active `Gemini.app` account (guarded by `in_flight.json` + UI Active-Task Safety Lock)
- `gemini_app_delegate` — dispatch a background `task`, `ask`, or `deep-research` job (`mode`, `model`, `thinking`, `title`, `account`, `quota_threshold`, `force_switch`, `failover`, `auto_authorize_folder`, `auto_context`, `skills`, `reuse_conversation`, `max_concurrent`, `virtual_display`, `auto_confirm`, `plan_confirm_timeout`, `wait: false` by default)
- `gemini_app_status` / `gemini_app_wait` / `gemini_app_respond` (`action`: `continue` | `stop` | `allow` | `always_allow` | `deny` | `cancel` | `approve` | `confirm` | `skip`, or `button`, `wait`) / `gemini_app_read_result` / `gemini_app_jobs`

## 5. Field-Tested Dispatch & Recovery Practices

- **Hybrid Host vs. `Gemini.app` Split**:
  - Delegate web research, long-form PRDs/docs/copywriting, repo audits, offline `python3`/`swift`/`git`/`node` batch jobs, and scoped `--direct` edits to `Gemini.app`.
  - Keep logged-in browser automation, full compilers/simulators/signing pipelines, unattended network CLIs (`curl`, `git push`, `pip`/`npm install`), shared manifest merges (`Package.swift`, `project.yml`, localization files), and git commits on the host agent.
- **Silent Cold-Start**: If `doctor` returns `GEMINI_WINDOW_NOT_FOUND`, start in the background without stealing focus: `open -g -a /Applications/Gemini.app && sleep 4 && gemini-app-delegate doctor` (never foreground `open -a`).
- **Shell Quoting Safety**: Never put backticks or `$` inside double-quoted `--prompt "..."` (shell substitution silently strips identifiers). Always use `--prompt-file <path>` or `gemini-app-delegate run --prompt - --no-wait <<'EOF' ... EOF`.
- **Stage External Attachments Inside `--workdir`**: Files outside narrow Connected Folders cannot be read in Task Mode. Copy them into `<workdir>/.gemini-handoff/shared-inputs/` (git-excluded via `.git/info/exclude`) before referencing them via `--context-file`.
- **Authorized-Folder Worktrees for Parallel `--direct` Edits**: When isolating delegated edits in a `git worktree`, create the worktree inside a pre-authorized Connected Folder (e.g. `~/projects/<repo>-<slug>-wt`), **never** `/tmp` (fails with `FOLDER_NOT_AUTHORIZED`). Partition parallel waves into strictly disjoint `Owned Files`, run read-only jobs (omit `--direct`) during release freezes, and chain `run --wait --timeout 1200` with host build/test gates in one command when conserving host turns.
- **Don't Downgrade Tiers Over a Missing Folder**: If a healthy `Ultra` account returns `FOLDER_NOT_AUTHORIZED`, authorize the folder via `folders add <path>` or `--auto-authorize-folder` instead of letting work drop onto an `unknown`/`Free`/`Pro` account.
- **Handle `needs_attention` Prompts in the Initiating Conversation (`wait` exit code `3`)**: During Task/Ask/Deep Research execution, `Gemini.app` can pause on inline confirmation cards (sidebar badge `需要注意` / `Needs attention` / `需要處理` — e.g. `Backup can’t be completed` when a broad folder like `~/dev` exceeds the 100,000-file backup limit, or network/permission/command approvals). `wait` immediately returns `status: "needs_attention"` (CLI exit code `3`) with structured `attention_prompt` (`kind`, `title`, `message`, `buttons`), `guidance`, and `suggested_commands` while keeping the job protected in `in_flight.json`. As the initiating agent:
  - For `backup_limit`: either continue without Gemini backup when files are already git-tracked (`gemini-app-delegate respond <job_id> --action continue --wait`), or stop (`--action stop`), authorize a narrower subfolder (`folders add <smaller-workdir>`), and re-dispatch.
  - For network/command/permission prompts: inspect `attention_prompt.message`, respond via `respond <job_id> --action <action> --wait` (or MCP `gemini_app_respond`) only if clearly safe within task scope, or ask the user before approving sensitive actions.
- **Check Disk & UI Before Retrying After `--wait` Timeout**: VM cold-starts or large multi-file edits can exceed 600–900s while still writing files. Check `gemini-app-delegate status <job_id> --check-ui`, `git diff --stat`, and recent file mtimes before re-dispatching; extend `wait` if files are advancing. If neither active status nor recent mtimes appear, inspect `Gemini.app` read-only for transient unexpected-end abort banners before retrying, and split oversized 10+ file prompts into 2 focused 4–6 file sub-waves.
- **Deep Research `researching` / `copy-button` Stub Recovery**: If another caller switches the active thread as Deep Research finishes, `wait` may remain at `status: researching` and `copy-button` may return only a short completion banner. Confirm sidebar readiness, reselect the exact `conversation_id`, and fall back to reading the longest non-composer `AXTextArea` (`len > 500`) under `_FocusGuard` when `copy-button` returns `< 1000` chars.
- **Spot-Check External Claims & Live Deploys on Host**: Independently verify 3–5 load-bearing URLs, prices, or licenses from delegated research. Never trust `google:browse` for live production deploy parity or unindexed routes (it can read stale cache or fail on unindexed paths) — verify directly with host `curl`.
- **Always Run Post-Handoff Gates & Actual `wait`**: After `--direct` UI edits, run static checks, localization sync, accessibility identifier checks, and unit/UI tests before declaring done. Whenever reporting background monitoring for a `--no-wait` job, actually launch `gemini-app-delegate wait <job_id>` in that turn; if `cua-driver` daemon is down, inspect state read-only instead of blindly re-dispatching.

## 6. Safety Guardrails
- **100% Backwards-Compatible**: Omitting v0.2.0–v0.4.0 flags runs earlier workflows identically; automatic folder authorization is strictly opt-in (`--auto-authorize-folder` or `auto_authorize_folders: true`).
- **No Silent Weak-Model Fallback**: If all signed-in accounts are exhausted or in cooldown, raises `ALL_ACCOUNTS_EXHAUSTED` with earliest `next_reset_at` rather than silently running on a downgraded model.
- **Screen-Lock Safety (`SCREEN_LOCKED` / `night` / `wait-unlock`)**: When macOS reports `CGSSessionScreenIsLocked=1` (e.g., `pmset displaysleepnow` under immediate screen lock), all UI routes fail fast with `code: "SCREEN_LOCKED"` instead of misleading `UI_ELEMENT_MISSING`. `night on [--dim]` holds `caffeinate -d -i` (never `-u`, refuses if locked), snapshots/restores `DisplayServices` brightness on `night off`, and auto-enables `--wake-on-input` (watches `IOHIDSystem/HIDIdleTime`, immune to agent `AXPress`, so real mouse/trackpad/keyboard input restores brightness immediately after a 30s walk-away grace period; opt out via `--no-wake-on-input`). `wait-unlock --ensure-night` polls silently until unlocked without waking any display. External DDC monitors may still emit faint glow at `0%` (use the monitor power button for pitch black).
- **Atomic Dual-Ledger & Per-Account Folder Isolation**: Every folder read/add atomically updates both `folders_cache.json` (`by_account[email]`) and `accounts_state.json` (`authorized_folders_count`, `folders_updated_at`).
- **Clipboard, Panel & Focus Safe**: `_FocusGuard` preserves your active app and window z-order; `NSOpenPanel` cleanup always presses `CancelButton` on errors; `PasteboardGuard` restores all `NSPasteboard` item types losslessly.
- **Git Cleanliness**: `.gemini-handoff/` is added only to `.git/info/exclude`, never tracked `.gitignore`.
