# gemini-app-delegate

**English** | [简体中文](README.zh-CN.md)

Turn macOS native **Gemini.app** (**Task Mode + Connected Folders**, **Ask Mode with Model & Thinking Level Selection**, and **Native Deep Research**) into a **zero-focus-stealing, multi-conversation concurrency-safe background worker** with **pure-AX Connected Folder auto-authorization** and **workdir-aware `Ultra > Pro > Plus > Free` multi-account failover** for **Claude Code, Codex, Antigravity, Cursor, OpenCode**, or any shell script — via a single **CLI + Stdio MCP Server + Agent Skill**.

No OAuth token extraction. No cookie scraping. No private API reverse engineering. Just standard macOS Accessibility (pure-stdlib Async-AX fast path + `cua-driver` cross-Space fallback + offline Apple Vision OCR) and clean local `result.md` handoff through your own official `/Applications/Gemini.app`.

---

## What's New in v0.4.0 (Wave 3)

- **Zero-Focus-Stealing Programmatic Folder Authorization (`folders add <path>` & `run --auto-authorize-folder`)**:
  - Automates `Gemini.app`'s native macOS `NSOpenPanel` (`AXWindow id="open-panel"`) + second-step consent `AXSheet` (`Allow` / `允许`) via **100% pure Accessibility attributes & actions** (`Sidebar` / `where popup` with home-subdir pivot → `ListView` `AXScrollToVisible` + `AXOpen` / `AXDisclosing` descent → leaf entry → `OKButton` → consent `Allow`) inside a **session-wide `_FocusGuard`** (`NSWorkspace` frontmost tracking + `AXFrontmost` fallback + relative z-order restore + post-close bounce-back settle) — zero `CGEvent` keystrokes, zero clipboard touching, and guaranteed `CancelButton` / `AXSheet` cleanup on errors.
  - Strictly validates paths (`FOLDER_PATH_NOT_FOUND`, `FOLDER_PATH_NOT_DIR`, `ROOT_MOUNT_REFUSED`, `HOME_MOUNT_REFUSED` unless `--allow-home`, `FOLDER_HIDDEN_IN_OPEN_PANEL` for dot/hidden directories), handles localized macOS folder aliases (`Documents`/`文稿`, `Downloads`/`下载`, etc.), short-circuits idempotently when already authorized, and exposes MCP tool `gemini_app_add_folder`.
- **Lazy Layer-1 Quota Checking (Zero Settings Popup on Normal Dispatches)**:
  - Normal `run` dispatches rely on zero-popup main-window **Layer 2 (Model Popover)** + **Layer 3 (Composer Quota Banner)** guards instead of popping open `Settings → Usage limits` every 5 minutes. Settings is opened only for explicit `accounts quota` / `accounts scan` / `run --check-quota` (live reload), high-water (`>= 80%`) refresh, cooldown recovery confirmation, or once upon Layer 2/3 exhaustion to record exact `resets_at` (`accounts config --lazy-quota {on,off}`; non-lazy mode uses adaptive 30m/15m/5m TTLs).
- **Readable Gemini.app Sidebar Titles (`--title` + Automatic Topic Derivation)**:
  - Task Mode automatically derives a concise `[<project>] <topic>` heading from `--workdir` + `--prompt` (or accepts explicit `--title` / MCP `title`) on line 1 of the composer prompt, replacing generic `"Execute task file"` titles with clear per-job summaries across both Gemini.app's sidebar and `gemini-app-delegate jobs`.
- **Multi-Conversation Concurrency Safety (`switch.lease` + `in_flight.json` + `accounts init` + `peer-bus`)**:
  - **Restart Lease (`switch.lease`)**: Account switches write a 35s lease around `Gemini.app`'s restart window and perform window lookup inside `dispatch.lock`, so concurrent agents wait cleanly for the new PID instead of failing with `GEMINI_WINDOW_NOT_FOUND`.
  - **Cross-Process In-Flight Registry (`in_flight.json`)**: Tracks every active delegated job across processes (lazily pruned on completion sentinel or after 2h) and merges with UI sidebar checks to block account switches (`ACCOUNT_SWITCH_BLOCKED_BY_ACTIVE_TASK`) even during the gap before `Gemini.app`'s sidebar renders `"in progress"`.
  - **One-Shot Multi-Account Init (`accounts init --scan`)**: Scans all signed-in accounts, classifies badge-free footer pills as `free` (`vision_ocr_no_badge`), enables `auto_switch: true`, and pins discovered tiers in `~/.config/gemini-app-delegate/accounts.json`.
  - **Optional `peer-bus` Broadcasts**: When `peer-bus` is on `PATH` and active in the workspace, broadcasts non-blocking `[FYI|NO_REPLY]` notices on account switches, quota cooldowns, failovers, and job completion sync-back.
- **Layer 2 Automatic Context & Skill Packaging (`--auto-context` / `--no-auto-context` + `--skill <name>`)**:
  - Before writing `task.md` in Task Mode, `--auto-context` (on by default) writes `<job_dir>/context/` inside the git-excluded `.gemini-handoff/<job_id>/` directory: refreshes `~/dev/_agent-context` via `~/.local/bin/sync-gemini-context.sh` if stale (>5 min, 3s fail-open), captures `ai-memory-hub capture recall "<title + repo>" --limit 5` + `~/.ai-memory/BOOTSTRAP.md` (only when `_agent-context` is not mounted in the sandbox, with regex secret redaction) into `context/amh-recall.md`, captures read-only `git status --short` + `peer-bus roster` into `context/workspace-live-state.md`, and indexes them at the top of `task.md`.
  - Repeatable `--skill <name>` (and automatic `skill://<name>` prompt scanning) copies pure `.md` files (`SKILL.md` + `references/*.md`) from `~/.config/organon/skills/<name>/` or `~/.agents/skills/<name>/` into `<job_dir>/context/skills/<name>/` with size and fail-closed secret guards.
- **Layer 3 Idempotent Completion Sync-Back (`wait` / `read`)**:
  - When `wait` or `read` first observes `result.md` with the completion sentinel (`synced_back: true` idempotency guard), it emits a concise `[FYI|NO_REPLY]` `peer-bus broadcast` and parses optional `<!-- AMH_DECISIONS_JSON [...] -->` blocks — recording validated, secret-free facts via `ai-memory-hub record "<fact>" --source gemini --kind workflow|project --project <repo>` (fail-open).
  - **3-Layer Fullscreen Video & Cross-Space Zero-Interruption Dispatch (`display on|off|status` + `--virtual-display off|auto|persistent`)**:
    1. **Layer 1 — All-Layer Popup Scan & Concurrent Async `NSMenu` Polling**: Queries `cua-driver list_windows({"pid": pid})` to capture layer-101 (`NSPopUpMenuWindowLevel`) standalone `NSMenu` popup windows while polling concurrently alongside an async background `AXPress` (reading items immediately without waiting for AppKit `NSEventTrackingRunLoopMode` `-25204` timeout, plus transient `user_busy` backoff retry).
    2. **Layer 2 — Parent-Mount & History-Enriched Zero-Menu Thread Reuse (`--reuse-conversation <cid|auto>`)**: When macOS WindowServer suppresses off-Space `NSMenu` instantiation (`FOLDER_MENU_EMPTY`), automatically matches idle Task threads whose `workdir` or narrowest-first `mounted_folders` already cover `--workdir` (enriched from recent job history with sibling-project title anti-cross-contamination guards).
    3. **Layer 3 — Background Virtual Display Workspace & Rescue (`cua-driver agent_display` / `CGVirtualDisplay`)**: Run `gemini-app-delegate display on` once before fullscreen video (with automatic 180s TTL keepalive, non-mirrored `(0, 0)` safety check, and `display off` window restoration), or opt into `--virtual-display auto|persistent` (`accounts config --virtual-display` / `GEMINI_DELEGATE_VIRTUAL_DISPLAY`, default `off` for strict zero-flicker).
- **Workdir-Aware Routing, Cooldown-Free Folder Failover & Atomic Dual-Ledger Sync**:
  - Within the same subscription tier, `rank_accounts()` prefers accounts that already authorize `--workdir` (`True > unknown > False`) and prepares handoff artifacts inside `dispatch.lock` using the selected target account's folder cache.
  - When a Task Mode account lacks `--workdir`: `--auto-authorize-folder` authorizes it in place and retries on the highest-tier account; otherwise `dispatch_task` fails over to the next eligible account **without** falsely putting the skipped account into quota cooldown.
  - Every folder read or authorization atomically updates both `folders_cache.json` and `accounts_state.json` (`authorized_folders_count`, `folders_updated_at`).

*(Includes all v0.2.0 & v0.3.0 capabilities: `--mode {task,ask,deep-research}`, `--model`, `--thinking {low,medium,high}`, live `Settings → Usage limits` quota checks, 3-layer silent weak-model downgrade guard, Deep Research plan auto-confirmation, and lossless `PasteboardGuard` clipboard restoration.)*

---

## Why?

If you subscribe to **Google AI Pro / Ultra** (or keep multiple Google accounts signed into `Gemini.app`), your **Gemini App** quota pools are **separate** from coding-agent quotas (Antigravity, Claude Code, Codex, etc.).

macOS native `Gemini.app` packs four high-leverage capabilities in one desktop app:
1. **Multi-Account Quota Pools (`Ultra > Pro > Plus > Free`)** with live Usage Limits visibility and multi-conversation safe failover.
2. **Task Mode + Connected Folders** (now programmatically authorizable via `folders add <path>` or `--auto-authorize-folder`) for local repo analysis, scoped multi-file drafts, and offline batch scripts.
3. **Dedicated Reasoning & Coding Models** (`Neon`, `Carbon`, `Helium`, `Auto`) with configurable **Thinking levels** (`Low`, `Medium`, `High`).
4. **Native Deep Research** for multi-wave autonomous web research and cited synthesis reports.

```mermaid
flowchart LR
    A["Host Agents (Concurrent)\n(Claude Code / Codex /\nAntigravity / Cursor)"] -->|"1. CLI or MCP Dispatch\n(dispatch.lock + switch.lease +\nin_flight.json)"| R["Workdir-Aware Priority Router &\n3-Layer Silent-Downgrade Guard\n(Ultra > Pro > Plus > Free)"]
    R -->|"2. Pure-AX NSOpenPanel Folder Auth\n+ Zero-focus-steal dispatch"| G["macOS Gemini.app\n(Separate Per-Account Quota Pools)"]
    G -->|"3. Task writeback or lossless\nAsk / Deep Research extraction"| FS["Local Handoff\n(result.md + completion sentinel)"]
    FS -->|"4. Sentinel detected\nRead result.md & verify/compile/commit"| A
```

---

## Execution Modes Comparison

| Feature | `--mode task` *(default)* | `--mode ask` | `--mode deep-research` |
| :--- | :--- | :--- | :--- |
| **Gemini.app Surface** | Task Mode (`chat-input-mode-assign`) | Ask / Chat Mode (`chat-input-mode-ask`) | Ask Mode + `Deep Research` tool (`⌘U`) |
| **Connected Folder Required?** | Yes (auto-mounts narrowest authorized folder, or auto-adds via `--auto-authorize-folder`) | **No** | **No** |
| **Model Selection (`--model`)** | ✅ `helium`, `neon`, `carbon`, ... | ✅ `auto`, `helium`, `hydrogen`, `neon`, `carbon`, ... | ✅ Optional (`neon`, `carbon`, ...) |
| **Thinking Level (`--thinking`)** | ❌ Not exposed in Task UI | ✅ `low`, `medium`, `high` | ❌ Not exposed while Deep Research active |
| **Direct Repo Edits (`--direct`)** | ✅ Optional | ❌ Rejected (`DIRECT_EDIT_REQUIRES_TASK_MODE`) | ❌ Rejected (`DIRECT_EDIT_REQUIRES_TASK_MODE`) |
| **`--context-file` Handling** | File paths referenced in `task.md` | Inlined into prompt (up to 48k chars budget) | Inlined into prompt (up to 48k chars budget) |
| **Result Delivery** | Written directly by Gemini Task agent to `result.md` | Auto-extracted via lossless clipboard/AX into `result.md` | Auto-confirms plan + extracts finished Canvas/thread report into `result.md` |

---

## What Works vs. What Doesn't in Task Mode

| Capability in `Gemini.app` Task Mode | Status | Details |
| :--- | :---: | :--- |
| Read/write files inside Connected Folders | ✅ Supported | Built-in file tools + `bash`; 24h temporary backups |
| Programmatic folder authorization (`folders add <path>`) | ✅ Supported | Pure-AX `NSOpenPanel` navigation with `_FocusGuard` (requires `Gemini.app` on current Space) |
| Offline `bash`, `python3`, `git`, `swift`, Homebrew `node` | ✅ Supported | Commands >10s auto-background without being killed |
| Built-in web search (`google:search`, `google:browse`) & Workspace | ✅ Approval-free | No confirmation prompt; great for deep research |
| Parallel sub-research fan-out | ✅ Supported | Internal subagent support inside Task Mode |
| Terminal networking (`curl`, `git push`, `pip`/`npm install`) | ❌ Blocked / prompts | Default offline sandbox; enabling network pops a blocking UI approval card |
| Logged-in browser automation / host private `~/.local/bin` CLIs | ❌ Sandboxed | `$HOME` is isolated inside Gemini's sandbox directory |
| Full `xcodebuild` / iOS Simulator / keychain signing | ❌ Limited | CommandLineTools/sandbox restrictions prevent full Xcode pipelines |

---

## Prerequisites

1. **Apple Silicon Mac** running **macOS 15+** with native **`/Applications/Gemini.app`** installed and signed in (one or more accounts).
2. **Install [`cua-driver`](https://github.com/trycua/cua)** and grant Accessibility permission:
   ```bash
   brew install --cask cuadriver
   # or: curl -fsSL https://cua.ai/driver/install.sh | bash
   cua-driver permissions grant
   ```
3. *(For `--mode task`)* Authorize your workspace parent directory (e.g. `~/dev`) once via CLI (`gemini-app-delegate folders add ~/dev`), on-demand via `run --auto-authorize-folder`, or manually in `Gemini.app`. (`--mode ask` and `--mode deep-research` require zero Connected Folders.)

---

## Installation

```bash
# With uv (recommended)
uv tool install git+https://github.com/monkey-sking/gemini-app-delegate.git

# Or with pipx
pipx install git+https://github.com/monkey-sking/gemini-app-delegate.git

# Or from a local clone
git clone https://github.com/monkey-sking/gemini-app-delegate.git
cd gemini-app-delegate
uv tool install --editable .
```

Verify your setup, models, and signed-in accounts:
```bash
gemini-app-delegate doctor
gemini-app-delegate accounts list
gemini-app-delegate accounts quota --refresh
gemini-app-delegate folders --refresh
gemini-app-delegate models --mode ask
```

**Multi-account users (recommended 1-command one-time setup, zero manual email config):**
```bash
gemini-app-delegate accounts init --scan
```
This scans every signed-in account when idle (`Ultra` / `Pro` / `Plus` / `Free` tier + live quota + Connected Folders), pins discovered tiers in `~/.config/gemini-app-delegate/accounts.json`, enables `auto_switch: true`, and returns `Gemini.app` to your highest-tier account.

---

## CLI Quick Start

```bash
# 0. One-shot multi-account setup, pure-AX folder auth & optional Fullscreen Video virtual display
gemini-app-delegate accounts init --scan
gemini-app-delegate folders add ~/dev/my-app
gemini-app-delegate accounts switch user-a@example.com
gemini-app-delegate accounts set-tier user-a@example.com ultra --priority 1
gemini-app-delegate accounts config --quota-threshold 95 --auto-switch on --auto-authorize-folders off --lazy-quota on --virtual-display off

# Optional: park Gemini.app on a persistent background virtual display before watching Fullscreen Video
gemini-app-delegate display on
gemini-app-delegate display status
# Restore Gemini.app to your main display when done:
gemini-app-delegate display off

# 1. Task Mode + workdir-aware Ultra > Pro > Plus > Free routing + readable sidebar title + auto folder auth + auto-context & skills
gemini-app-delegate run \
  --account auto \
  --mode task \
  --model neon \
  --title "Architecture audit & refactor plan" \
  --workdir ~/dev/my-app \
  --auto-authorize-folder \
  --skill architecture-review \
  --context-file ~/dev/my-app/README.md \
  --prompt "Audit the architecture and propose a minimal refactor plan" \
  --no-wait

# Pass --no-auto-context to skip Layer 2A workspace/AMH context bundling when needed:
gemini-app-delegate run --mode task --workdir ~/dev/my-app --no-auto-context --prompt "Quick check" --no-wait

# 2. Ask Mode + Model + Thinking level (no Connected Folder needed; blocks silent model downgrade)
gemini-app-delegate run \
  --account auto \
  --mode ask \
  --model neon \
  --thinking high \
  --context-file ~/dev/my-app/docs/architecture.md \
  --prompt "Find concurrency hazards and propose a lock-ordering invariant" \
  --no-wait

# 3. Native Deep Research (auto-confirms Research Plan & extracts final report to result.md)
gemini-app-delegate run \
  --account auto \
  --mode deep-research \
  --prompt "Compare the top 5 local-first sync engines in 2026 with primary-source URLs" \
  --no-wait

# 4. Task Mode with direct repo edits (Carbon model)
gemini-app-delegate run \
  --mode task \
  --model carbon \
  --workdir ~/dev/my-app \
  --direct \
  --prompt "Refactor docs/ according to the new API spec and list all changed files" \
  --no-wait

# 5. Check status, wait (exits 3 on `needs_attention` prompts), respond, or read result.md
gemini-app-delegate status <job_id> --check-ui
gemini-app-delegate wait <job_id> --timeout 900
gemini-app-delegate respond <job_id> --action continue --wait   # or --action stop / --button "<label>"
gemini-app-delegate read <job_id>
gemini-app-delegate jobs
```

---

## MCP Integration (Claude Code / Codex / Antigravity / Cursor)

`gemini-app-delegate --mcp` exposes **13 MCP tools**:
- `gemini_app_doctor` — diagnose `cua-driver`, `Gemini.app` window, native AX fast path, accounts state, virtual display mode, and folder cache
- `gemini_app_folders` — list pre-authorized Connected Folders and match a `workdir`
- `gemini_app_add_folder` — programmatically authorize a local directory in `Gemini.app` Connected Folders via pure-AX `NSOpenPanel` (`path`, `allow_home`, `account`)
- `gemini_app_models` — inspect available models (`enabled`, `quota_reached`) and Thinking level support (`mode`: `"ask"` | `"task"`)
- `gemini_app_accounts` — `list`, `quota`, `scan`, `init`, `set_tier`, and `config` across signed-in accounts (including `virtual_display_mode`)
- `gemini_app_display` — manage a persistent background `CGVirtualDisplay` workspace (`action`: `"on"` | `"status"` | `"off"`, `width`, `height`, `name`) so `Gemini.app` stays `on_current_space: true` during Fullscreen Video
- `gemini_app_switch_account` — safely switch active `Gemini.app` account (guarded by `in_flight.json` + UI Active-Task Safety Lock)
- `gemini_app_delegate` — dispatch `task`, `ask`, or `deep-research` jobs (`mode`, `model`, `thinking`, `title`, `account`, `quota_threshold`, `force_switch`, `failover`, `auto_authorize_folder`, `auto_context`, `skills`, `reuse_conversation`, `max_concurrent`, `virtual_display`, `auto_confirm`, `plan_confirm_timeout`)
- `gemini_app_status`, `gemini_app_wait`, `gemini_app_respond` (detect & programmatically handle paused `needs_attention` prompts like 100,000-file backup warnings or approval cards), `gemini_app_read_result`, `gemini_app_jobs`

Add to your MCP config (`claude_desktop_config.json`, `.mcp.json`, `~/.codex/config.toml`, Cursor MCP settings, or Antigravity `mcp_config.json`):

```json
{
  "mcpServers": {
    "gemini-app-delegate": {
      "command": "gemini-app-delegate",
      "args": ["--mcp"]
    }
  }
}
```

You can also install the bundled Agent Skill from [`skills/gemini-app-delegate/SKILL.md`](skills/gemini-app-delegate/SKILL.md) so your agents automatically pick the right mode (`task` vs `ask` vs `deep-research`), folder authorization strategy, model, and multi-account failover policy.

---

## Caveats & Responsible Use

- **Single-window & concurrency-safe account switching**: `Gemini.app` has one main window, and switching Google accounts restarts `Gemini.app`. `gemini-app-delegate` coordinates concurrent callers via `dispatch.lock`, `switch.lease` (35s restart grace window), and `in_flight.json` + sidebar `"in progress"` checks — refusing to interrupt active work (`ACCOUNT_SWITCH_BLOCKED_BY_ACTIVE_TASK`) unless `--force` / `--force-switch` is explicitly passed. Its preflight concurrency guard defaults to `15` (matching Google Gemini Tasks' official concurrent running task limit across plans; override via `--max-concurrent`, `GEMINI_DELEGATE_MAX_CONCURRENT`, or `accounts.json` `max_concurrent_tasks`; `0` disables).
- **Current-Space requirement for `NSOpenPanel`**: Adding a brand-new folder (`folders add <path>` or `--auto-authorize-folder`) requires `Gemini.app` to reside on the current macOS Space (`OPEN_PANEL_REQUIRES_CURRENT_SPACE` if on another Space); normal Task/Ask/Deep Research dispatches continue working across Spaces via `cua-driver`.
- **Local-only config & state**: User overrides live in `~/.config/gemini-app-delegate/accounts.json` and runtime quota/folder/in-flight state lives in `~/.cache/gemini-app-delegate/` (never inside your git repositories).
- **Disclaimer**: This is an unofficial local macOS Accessibility bridge intended for personal single-user productivity with your own installed `Gemini.app`. It never extracts OAuth tokens, scrapes cookies, or bypasses sandboxes. Please respect Google's Terms of Service and avoid abusive high-frequency automation.

## Built by ProcessZero

Open-source development is funded by our local-first, one-time-purchase macOS & iOS apps at [ProcessZero Studio](https://www.7caifei.com/?utm_source=github&utm_medium=readme&utm_campaign=gemini_app_delegate):
- **[Aether](https://aether.7caifei.com/?utm_source=github&utm_medium=readme&utm_campaign=gemini_app_delegate)** — 100% offline macOS voice dictation, spoken app shortcuts & AirPods head-tracked cursor.
- **[Aion](https://aion.7caifei.com/?utm_source=github&utm_medium=readme&utm_campaign=gemini_app_delegate)** — Context-aware macOS auto-quit manager that protects active downloads, calls & local AI agents.

## License

[MIT](LICENSE)
