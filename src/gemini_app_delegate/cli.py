#!/usr/bin/env python3
"""
gemini-app-delegate — Universal cross-harness bridge to macOS native Gemini.app
(Task Mode, Ask Mode with Model + Thinking Level Selection, Native Deep Research,
and Wave 2 Zero-Config Multi-Account Auto-Discovery, Live Quota Check & Safe Auto-Failover).

Works from any AI coding agent or shell (Claude Code, Codex, Antigravity, Cursor,
OpenCode, shell scripts) via either:
  1. Standalone CLI:  gemini-app-delegate <doctor|folders|models|accounts|run|status|wait|read|jobs> ...
  2. Stdio MCP mode:  gemini-app-delegate --mcp

Key guarantees:
  - Primary pure-stdlib macOS Async-AX fast path (`native_ax`) with `_FocusGuard`
    zero-focus-stealing restoration + transparent `cua-driver` background AX fallback
    (`delivery_mode="background"`, works across macOS Spaces).
  - Zero-config multi-account discovery (`账号和设置` / `Account and settings`), tier
    auto-detection (`ultra > pro > plus > free > unknown` via AX + background screenshot
    Vision OCR + upgrade banner + optional `accounts.json` override), live usage quota
    reading (`Settings → 用量限额` / `Usage limits`), 3-layer silent weak-model downgrade
    prevention, active-task safety lock before app-restarting account switches, and
    per-account `folders_cache.json`.
  - Exclusive `flock` lock ONLY around short UI dispatch / sync windows; released
    immediately during Deep Research plan waiting and generation, allowing concurrent
    background Gemini.app jobs across multiple agents.
  - Lossless clipboard preservation (`NSPasteboard` full multi-type snapshot & restore)
    when extracting finished Ask / Deep Research responses into `result.md`.
  - Least-privilege folder resolution in Task Mode: matches the deepest pre-authorized
    Connected Folder in Gemini.app; refuses mounting `~` unless `--allow-home` is passed.
  - Git hygiene: when placing `.gemini-handoff/` inside a git repo, appends `.gemini-handoff/`
    only to `.git/info/exclude` (never mutates tracked `.gitignore`).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import json
import os
import queue
import atexit
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from . import __version__, native_ax

CACHE_DIR = Path.home() / ".cache" / "gemini-app-delegate"
CONFIG_DIR = Path(
    os.environ.get("GEMINI_DELEGATE_CONFIG_DIR", str(Path.home() / ".config" / "gemini-app-delegate"))
)
ACCOUNTS_CONFIG_FILE = CONFIG_DIR / "accounts.json"
ACCOUNTS_STATE_FILE = CACHE_DIR / "accounts_state.json"
JOBS_DIR = CACHE_DIR / "jobs"
LOCK_FILE = CACHE_DIR / "dispatch.lock"
FOLDERS_CACHE_FILE = CACHE_DIR / "folders_cache.json"
SWITCH_LEASE_FILE = CACHE_DIR / "switch.lease"
SWITCH_LEASE_TTL_SEC = 35.0
IN_FLIGHT_FILE = CACHE_DIR / "in_flight.json"
IN_FLIGHT_STALE_SEC = 7200
VIRTUAL_DISPLAY_STATE_FILE = CACHE_DIR / "virtual_display.json"
NIGHT_MODE_STATE_FILE = CACHE_DIR / "night_mode.json"
CAFFEINATE_BIN = "/usr/bin/caffeinate"
NIGHT_WAKE_GRACE_SEC = 30.0
NIGHT_WAKE_IDLE_ARM_SEC = 5.0
NIGHT_WAKE_IDLE_TRIGGER_SEC = 1.5
NIGHT_WAKE_POLL_INTERVAL_SEC = 0.5
FOLDERS_CACHE_TTL_SEC = 600
QUOTA_CACHE_TTL_SEC = 300
QUOTA_MID_WATER_TTL_SEC = 900
QUOTA_LOW_WATER_TTL_SEC = 1800
QUOTA_LOW_WATER_PCT = 50
QUOTA_HIGH_WATER_REFRESH_PCT = 80
DEFAULT_QUOTA_THRESHOLD = 95
DEFAULT_MAX_CONCURRENT_TASKS = 15  # Google Help: up to 15 concurrent running Gemini Tasks across plans.
DEFAULT_COOLDOWN_FALLBACK_SEC = 3600
MENU_READ_MAX_ELEMENTS = 1500
MENU_READ_FALLBACK_MAX_ELEMENTS = 2000
SIDEBAR_READ_MAX_ELEMENTS = 1600
SIDEBAR_READ_FALLBACK_MAX_ELEMENTS = 2400
REUSE_HISTORY_SCAN_LIMIT = 80
CUA_USER_BUSY_MAX_RETRIES = 2
CUA_USER_BUSY_RETRY_DELAY_SEC = 0.35
DEFAULT_AGENT_DISPLAY_SESSION = "gemini-agent-display"
DEFAULT_AGENT_DISPLAY_WIDTH = 1440
DEFAULT_AGENT_DISPLAY_HEIGHT = 900
DEFAULT_AGENT_DISPLAY_NAME = "Gemini Agent Display"
AGENT_DISPLAY_KEEPALIVE_INTERVAL_SEC = 180.0
VALID_VIRTUAL_DISPLAY_MODES = ("off", "auto", "persistent")
DEFAULT_VIRTUAL_DISPLAY_MODE = "off"
EXIT_NEEDS_ATTENTION = 3
VALID_RESPOND_ACTIONS = (
    "continue",
    "stop",
    "allow",
    "always_allow",
    "deny",
    "cancel",
    "approve",
    "confirm",
    "skip",
)
INLINE_CONTEXT_BUDGET_CHARS = 48_000
SYNC_GEMINI_CONTEXT_SCRIPT = Path.home() / ".local" / "bin" / "sync-gemini-context.sh"
AGENT_CONTEXT_DIR = Path.home() / "dev" / "_agent-context"
AGENT_CONTEXT_STALE_SEC = 300.0
AMH_BOOTSTRAP_FILE = Path.home() / ".ai-memory" / "BOOTSTRAP.md"
ORGANON_SKILLS_DIR = Path.home() / ".config" / "organon" / "skills"
AGENTS_SKILLS_DIR = Path.home() / ".agents" / "skills"
SKILL_MAX_FILE_BYTES = 512_000
SKILL_MAX_TOTAL_BYTES = 1_500_000
AMH_DECISIONS_MAX_ITEMS = 10
GEMINI_APP_BUNDLE = Path("/Applications/Gemini.app")
GEMINI_APP_BUNDLE_ID = "com.google.GeminiMacOS"
APP_LEASE_SOCKET_ENV = "GEMINI_DELEGATE_APP_LEASE_SOCKET"
APP_LEASE_DEFAULT_REL_PARTS = ("Library", "Application Support", "Aion", "ipc", "ai-protection.sock")
APP_LEASE_DEFAULT_SECONDS = 1800
APP_LEASE_RENEW_INTERVAL_SEC = 900.0
APP_LEASE_SOCKET_TIMEOUT_SEC = 0.5
SENTINEL_PREFIX = "<!-- GEMINI_DELEGATE_DONE:"
SENTINEL_SUFFIX = " -->"

_DEFAULT_CACHE_DIR = CACHE_DIR
_DEFAULT_CONFIG_DIR = CONFIG_DIR
_DEFAULT_ACCOUNTS_CONFIG_FILE = ACCOUNTS_CONFIG_FILE
_DEFAULT_ACCOUNTS_STATE_FILE = ACCOUNTS_STATE_FILE
_DEFAULT_JOBS_DIR = JOBS_DIR
_DEFAULT_LOCK_FILE = LOCK_FILE
_DEFAULT_FOLDERS_CACHE_FILE = FOLDERS_CACHE_FILE
_DEFAULT_SWITCH_LEASE_FILE = SWITCH_LEASE_FILE
_DEFAULT_IN_FLIGHT_FILE = IN_FLIGHT_FILE
_DEFAULT_VIRTUAL_DISPLAY_STATE_FILE = VIRTUAL_DISPLAY_STATE_FILE
_DEFAULT_NIGHT_MODE_STATE_FILE = NIGHT_MODE_STATE_FILE


def _resolve_accounts_config_file() -> Path:
    if ACCOUNTS_CONFIG_FILE != _DEFAULT_ACCOUNTS_CONFIG_FILE:
        return ACCOUNTS_CONFIG_FILE
    if CONFIG_DIR != _DEFAULT_CONFIG_DIR:
        return CONFIG_DIR / "accounts.json"
    return ACCOUNTS_CONFIG_FILE


def _resolve_accounts_state_file() -> Path:
    if ACCOUNTS_STATE_FILE != _DEFAULT_ACCOUNTS_STATE_FILE:
        return ACCOUNTS_STATE_FILE
    if CACHE_DIR != _DEFAULT_CACHE_DIR:
        return CACHE_DIR / "accounts_state.json"
    return ACCOUNTS_STATE_FILE


def _resolve_jobs_dir() -> Path:
    if JOBS_DIR != _DEFAULT_JOBS_DIR:
        return JOBS_DIR
    if CACHE_DIR != _DEFAULT_CACHE_DIR:
        return CACHE_DIR / "jobs"
    return JOBS_DIR


def _resolve_lock_file() -> Path:
    if LOCK_FILE != _DEFAULT_LOCK_FILE:
        return LOCK_FILE
    if CACHE_DIR != _DEFAULT_CACHE_DIR:
        return CACHE_DIR / "dispatch.lock"
    return LOCK_FILE


def _resolve_folders_cache_file() -> Path:
    if FOLDERS_CACHE_FILE != _DEFAULT_FOLDERS_CACHE_FILE:
        return FOLDERS_CACHE_FILE
    if CACHE_DIR != _DEFAULT_CACHE_DIR:
        return CACHE_DIR / "folders_cache.json"
    return FOLDERS_CACHE_FILE


def _resolve_switch_lease_file() -> Path:
    if SWITCH_LEASE_FILE != _DEFAULT_SWITCH_LEASE_FILE:
        return SWITCH_LEASE_FILE
    if CACHE_DIR != _DEFAULT_CACHE_DIR:
        return CACHE_DIR / "switch.lease"
    return SWITCH_LEASE_FILE


def _resolve_in_flight_file() -> Path:
    if IN_FLIGHT_FILE != _DEFAULT_IN_FLIGHT_FILE:
        return IN_FLIGHT_FILE
    if CACHE_DIR != _DEFAULT_CACHE_DIR:
        return CACHE_DIR / "in_flight.json"
    return IN_FLIGHT_FILE


def _resolve_virtual_display_state_file() -> Path:
    if VIRTUAL_DISPLAY_STATE_FILE != _DEFAULT_VIRTUAL_DISPLAY_STATE_FILE:
        return VIRTUAL_DISPLAY_STATE_FILE
    if CACHE_DIR != _DEFAULT_CACHE_DIR:
        return CACHE_DIR / "virtual_display.json"
    return VIRTUAL_DISPLAY_STATE_FILE


def _resolve_night_mode_state_file() -> Path:
    if NIGHT_MODE_STATE_FILE != _DEFAULT_NIGHT_MODE_STATE_FILE:
        return NIGHT_MODE_STATE_FILE
    if CACHE_DIR != _DEFAULT_CACHE_DIR:
        return CACHE_DIR / "night_mode.json"
    return NIGHT_MODE_STATE_FILE


def _maybe_emit_peer_bus_event(summary: str, *, workdir: Optional[Path] = None) -> bool:
    """
    Best-effort non-waking `peer-bus broadcast` notification for cross-session visibility.
    Silently degrades to a no-op if `peer-bus` is not installed or disabled via
    `GEMINI_DELEGATE_PEER_BUS_SYNC=0`.
    """
    if os.environ.get("GEMINI_DELEGATE_PEER_BUS_SYNC", "1").strip().lower() in ("0", "false", "no"):
        return False
    peer_bus_bin = shutil.which("peer-bus")
    if not peer_bus_bin:
        return False
    msg = f"[FYI|NO_REPLY] gemini-app-delegate: {summary.strip()}"
    cwd_str: Optional[str] = None
    if workdir is not None:
        try:
            if workdir.is_dir():
                cwd_str = str(workdir)
        except Exception:
            cwd_str = None
    try:
        proc = subprocess.run(
            [peer_bus_bin, "broadcast", msg],
            cwd=cwd_str,
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        return proc.returncode == 0
    except Exception:
        return False

VALID_MODES = ("task", "ask", "deep-research")
VALID_THINKING_LEVELS = ("low", "medium", "high")
VALID_USER_TIERS = ("ultra", "pro", "plus", "free")
TIER_RANKS: Dict[str, int] = {
    "ultra": 0,
    "pro": 1,
    "plus": 2,
    "free": 3,
    "unknown": 4,
}
DEFAULT_USER_PRIORITY = 100

# UI element identifiers and multilingual labels (zh-Hans & en) for macOS Gemini.app
SIDEBAR_TOGGLE_IDS = ("sidebar_toggle",)
SIDEBAR_TOGGLE_LABELS = ("打开/关闭边栏", "Toggle Sidebar", "Show Sidebar", "Hide Sidebar")
NEW_CHAT_LABELS = ("发起新对话", "New chat", "New Chat")
TASK_MODE_IDS = ("chat-input-mode-assign",)
TASK_MODE_LABELS = ("任务", "Task", "Tasks")
ASK_MODE_IDS = ("chat-input-mode-ask",)
ASK_MODE_LABELS = ("对话", "Ask", "Chat")
FOLDER_BTN_LABELS = ("文件夹", "Folders", "Connected folders", "Folder")
SEND_BTN_IDS = ("send_button",)
SEND_BTN_LABELS = ("提交", "发送", "Submit", "Send")
STOP_BTN_IDS = ("stop_button",)
STOP_BTN_LABELS = ("停止回答", "Stop", "Stop responding")
REMOVE_BTN_LABELS = ("移除", "Remove")

MODEL_SELECTOR_IDS = native_ax.MODEL_SELECTOR_IDS
THINKING_BTN_LABELS = native_ax.THINKING_BTN_LABELS
ATTACH_BTN_LABELS = native_ax.ATTACH_BTN_LABELS
MORE_TOOLS_LABELS = native_ax.MORE_TOOLS_LABELS
DEEP_RESEARCH_MENU_TITLES = native_ax.DEEP_RESEARCH_MENU_TITLES
REMOVE_TOOL_LABELS = native_ax.REMOVE_TOOL_LABELS
DEEP_RESEARCH_PLACEHOLDERS = native_ax.DEEP_RESEARCH_PLACEHOLDERS
START_RESEARCH_LABELS = native_ax.START_RESEARCH_LABELS
COPY_RESPONSE_IDS = native_ax.COPY_RESPONSE_IDS
COPY_RESPONSE_LABELS = native_ax.COPY_RESPONSE_LABELS
ARTIFACT_OPEN_IDS = native_ax.ARTIFACT_OPEN_IDS
ARTIFACT_OPEN_LABELS = native_ax.ARTIFACT_OPEN_LABELS
CLOSE_CANVAS_LABELS = native_ax.CLOSE_CANVAS_LABELS
SIDEBAR_CONV_PREFIX = native_ax.SIDEBAR_CONV_PREFIX
ACCOUNT_MENU_BTN_LABELS = native_ax.ACCOUNT_MENU_BTN_LABELS
SETTINGS_MENU_TITLES = native_ax.SETTINGS_MENU_TITLES
SWITCH_CONFIRM_LABELS = native_ax.SWITCH_CONFIRM_LABELS

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


class DelegateError(RuntimeError):
    """Structured operational error with machine-readable code and optional details."""

    def __init__(self, message: str, *, code: str = "DELEGATE_ERROR", details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def is_cua_state_screen_locked(state: Any) -> bool:
    """Return True when a `cua-driver get_window_state` payload indicates a locked macOS session."""
    if not isinstance(state, dict):
        return False
    if str(state.get("status") or "").strip().lower() == "screen_locked":
        return True
    bg = state.get("background_input")
    if isinstance(bg, dict):
        exact = bg.get("exact_window")
        if isinstance(exact, dict) and str(exact.get("status") or "").strip().lower() == "screen_locked":
            return True
        ax_enum = state.get("ax_enumeration")
        ax_zero = isinstance(ax_enum, dict) and ax_enum.get("ax_window_count") == 0
        routes = bg.get("routes")
        if ax_zero and isinstance(routes, list):
            for r in routes:
                if isinstance(r, dict) and str(r.get("reason") or "").strip().lower() == "screen_locked":
                    return True
    return False


def build_screen_locked_error(
    lock_state: Optional[Dict[str, Any]] = None,
    *,
    cua_state: Optional[Dict[str, Any]] = None,
) -> DelegateError:
    """Construct a structured `SCREEN_LOCKED` error with accurate diagnostics and safe remediation."""
    ls = dict(lock_state or {})
    when = f" since {ls['locked_at_iso']}" if ls.get("locked_at_iso") else ""
    hint = (
        "Unlock macOS normally before retrying (do not bypass password lock). "
        "For overnight unattended runs, run `gemini-app-delegate night on` (holds `caffeinate -d -i`, never `-u`) "
        "before stepping away instead of `pmset displaysleepnow`, or wait silently via "
        "`gemini-app-delegate wait-unlock --ensure-night`."
    )
    details: Dict[str, Any] = {
        "locked": True,
        "locked_at_ts": ls.get("locked_at_ts"),
        "locked_at_iso": ls.get("locked_at_iso"),
        "secure_input_pid": ls.get("secure_input_pid"),
        "hint": hint,
    }
    if isinstance(cua_state, dict):
        ax_enum = cua_state.get("ax_enumeration")
        if isinstance(ax_enum, dict) and "ax_window_count" in ax_enum:
            details["ax_window_count"] = ax_enum.get("ax_window_count")
        bg = cua_state.get("background_input")
        if isinstance(bg, dict) and isinstance(bg.get("exact_window"), dict):
            details["cua_exact_window_status"] = bg["exact_window"].get("status")
    return DelegateError(
        f"macOS screen is locked{when} (CGSSessionScreenIsLocked=1); "
        f"WindowServer hides AXWindows and refuses accessibility/input routes. {hint}",
        code="SCREEN_LOCKED",
        details=details,
    )


# ---------------------------------------------------------------------------
# Validation, Environment discovery & pure path/folder helpers
# ---------------------------------------------------------------------------


def validate_quota_threshold(quota_threshold: Optional[int]) -> int:
    if quota_threshold is None:
        return DEFAULT_QUOTA_THRESHOLD
    val = int(quota_threshold)
    if not (1 <= val <= 100):
        raise DelegateError(
            f"Invalid --quota-threshold '{quota_threshold}'. Must be an integer between 1 and 100.",
            code="INVALID_QUOTA_THRESHOLD",
            details={"quota_threshold": quota_threshold},
        )
    return val


def validate_virtual_display_mode(mode: Optional[str]) -> str:
    if mode is None:
        return DEFAULT_VIRTUAL_DISPLAY_MODE
    norm = str(mode).strip().lower()
    if norm not in VALID_VIRTUAL_DISPLAY_MODES:
        raise DelegateError(
            f"Invalid virtual display mode '{mode}'. Choose from: {', '.join(VALID_VIRTUAL_DISPLAY_MODES)}.",
            code="INVALID_VIRTUAL_DISPLAY_MODE",
            details={"virtual_display_mode": mode, "valid_modes": list(VALID_VIRTUAL_DISPLAY_MODES)},
        )
    return norm


def _resolve_virtual_display_mode(explicit: Optional[str], config: Dict[str, Any]) -> str:
    if explicit is not None:
        return validate_virtual_display_mode(explicit)
    env_raw = os.environ.get("GEMINI_DELEGATE_VIRTUAL_DISPLAY", "").strip()
    if env_raw:
        return validate_virtual_display_mode(env_raw)
    cfg_raw = config.get("virtual_display_mode")
    if cfg_raw is not None:
        return validate_virtual_display_mode(str(cfg_raw))
    return DEFAULT_VIRTUAL_DISPLAY_MODE


def validate_mode_options(
    *,
    mode: str,
    direct_edit: bool = False,
    thinking: Optional[str] = None,
    quota_threshold: Optional[int] = None,
    virtual_display: Optional[str] = None,
) -> None:
    """Fail fast on unsupported mode/option combinations before touching Gemini.app UI."""
    if mode not in VALID_MODES:
        raise DelegateError(
            f"Invalid mode '{mode}'. Choose from: {', '.join(VALID_MODES)}.",
            code="INVALID_MODE",
            details={"mode": mode, "valid_modes": list(VALID_MODES)},
        )
    if direct_edit and mode != "task":
        raise DelegateError(
            f"--direct requires --mode task (got --mode {mode}). "
            "Ask and Deep Research modes do not mount Connected Folders for direct file editing.",
            code="DIRECT_EDIT_REQUIRES_TASK_MODE",
            details={"mode": mode},
        )
    if thinking is not None:
        norm_t = thinking.strip().lower()
        if norm_t not in VALID_THINKING_LEVELS:
            raise DelegateError(
                f"Invalid thinking level '{thinking}'. Choose from: {', '.join(VALID_THINKING_LEVELS)}.",
                code="INVALID_THINKING_LEVEL",
                details={"thinking": thinking, "valid_levels": list(VALID_THINKING_LEVELS)},
            )
        if mode in ("task", "deep-research"):
            raise DelegateError(
                f"Thinking level ('{norm_t}') is only supported in --mode ask. "
                f"Gemini.app does not expose Thinking level in '{mode}' mode.",
                code="THINKING_LEVEL_UNSUPPORTED",
                details={"mode": mode, "thinking": norm_t},
            )
    if quota_threshold is not None:
        validate_quota_threshold(quota_threshold)
    if virtual_display is not None:
        validate_virtual_display_mode(virtual_display)


def validate_max_concurrent(max_concurrent: Optional[int]) -> int:
    if max_concurrent is None:
        return DEFAULT_MAX_CONCURRENT_TASKS
    val = int(max_concurrent)
    if val < 0:
        raise DelegateError(
            f"Invalid --max-concurrent '{max_concurrent}'. Must be >= 0 (0 disables concurrency preflight).",
            code="INVALID_MAX_CONCURRENT",
            details={"max_concurrent": max_concurrent},
        )
    return val


def _resolve_max_concurrent(explicit: Optional[int], config: Dict[str, Any]) -> int:
    if explicit is not None:
        return validate_max_concurrent(explicit)
    env_raw = os.environ.get("GEMINI_DELEGATE_MAX_CONCURRENT", "").strip()
    if env_raw:
        try:
            return validate_max_concurrent(int(env_raw))
        except ValueError as exc:
            raise DelegateError(
                f"Invalid GEMINI_DELEGATE_MAX_CONCURRENT='{env_raw}'. Must be an integer >= 0.",
                code="INVALID_MAX_CONCURRENT",
                details={"max_concurrent": env_raw},
            ) from exc
    if "max_concurrent_tasks" in config and config["max_concurrent_tasks"] is not None:
        return validate_max_concurrent(int(config["max_concurrent_tasks"]))
    return DEFAULT_MAX_CONCURRENT_TASKS


def _safe_path_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def resolve_cua_driver_bin(explicit: Optional[str] = None) -> Optional[str]:
    """Locate the `cua-driver` binary without hardcoding any username."""
    candidates: List[Optional[str]] = [
        explicit,
        os.environ.get("CUA_DRIVER_BIN"),
        shutil.which("cua-driver"),
        "/Applications/CuaDriver.app/Contents/MacOS/cua-driver",
        str(Path.home() / ".local" / "bin" / "cua-driver"),
        "/opt/homebrew/bin/cua-driver",
        "/usr/local/bin/cua-driver",
    ]
    for cand in candidates:
        if not cand:
            continue
        try:
            if Path(cand).is_file() and os.access(cand, os.X_OK):
                return str(Path(cand))
        except OSError:
            continue
    return None


def expand_real_path(raw: str) -> Path:
    return Path(os.path.expanduser(raw)).resolve()


def is_subpath(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def choose_default_handoff_root(authorized_folders: Optional[List[Dict[str, str]]] = None) -> Path:
    """
    Determine a zero-config default handoff directory:
      1. `$GEMINI_DELEGATE_HANDOFF_DIR` if explicitly configured
      2. First matching pre-authorized safe root in priority order:
         `~/dev`, `~/Documents`, `~/Downloads`, `~/Desktop`, or any non-home folder under `$HOME`
      3. Fallback: `~/Downloads/gemini-handoff`
    """
    env_dir = os.environ.get("GEMINI_DELEGATE_HANDOFF_DIR")
    if env_dir:
        return expand_real_path(env_dir)

    home = Path.home().resolve()
    folders = authorized_folders or []
    resolved_set = {
        expand_real_path(item["path"])
        for item in folders
        if item.get("path") and expand_real_path(item["path"]) != home
    }

    for preferred in (home / "dev", home / "Documents", home / "Downloads", home / "Desktop"):
        if preferred.resolve() in resolved_set:
            return preferred.resolve() / "gemini-handoff"

    for folder_path in sorted(resolved_set, key=lambda p: len(p.parts)):
        if is_subpath(folder_path, home):
            return folder_path / "gemini-handoff"

    return (home / "Downloads" / "gemini-handoff").resolve()


def resolve_authorized_folder(
    target_path: Path,
    authorized_folders: List[Dict[str, str]],
    *,
    allow_home: bool = False,
) -> Dict[str, str]:
    """
    Pick the deepest (most specific / least-privilege) pre-authorized Connected Folder
    that contains `target_path`.

    Refuses matching the entire home directory (`~`) unless `allow_home=True`.
    """
    target = target_path.resolve()
    home = Path.home().resolve()
    candidates: List[Tuple[int, Dict[str, str]]] = []
    home_candidate: Optional[Dict[str, str]] = None

    for item in authorized_folders:
        raw_path = item.get("path") or ""
        if not raw_path:
            continue
        folder_path = expand_real_path(raw_path)
        if is_subpath(target, folder_path):
            if folder_path == home:
                home_candidate = item
            else:
                candidates.append((len(folder_path.parts), item))

    if candidates:
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        return candidates[0][1]

    if home_candidate is not None:
        if allow_home:
            return home_candidate
        raise DelegateError(
            f"Target path '{target}' only falls under home directory '~'. "
            "Refusing to mount the entire home directory by default. "
            "Place the workdir under a narrower pre-authorized folder (e.g. ~/Downloads or ~/Documents), "
            "add this folder once in Gemini.app (Task -> Folders -> Add new folder...), or pass --allow-home explicitly.",
            code="HOME_MOUNT_REFUSED",
            details={
                "target": str(target),
                "authorized_folders": [f["path"] for f in authorized_folders],
            },
        )

    raise DelegateError(
        f"Target path '{target}' is not inside any pre-authorized Connected Folder in Gemini.app. "
        f"Authorize it via `gemini-app-delegate folders add {target}`, pass `--auto-authorize-folder`, "
        "or add it in Gemini.app (Task -> Folders -> Add new folder...).",
        code="FOLDER_NOT_AUTHORIZED",
        details={
            "target": str(target),
            "authorized_folders": [f["path"] for f in authorized_folders],
        },
    )


def ensure_git_local_exclude(workdir: Path, pattern: str = ".gemini-handoff/") -> bool:
    """
    If `workdir` is inside a git repository, ensure `pattern` is present in
    `.git/info/exclude` (never modifies tracked `.gitignore`).
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return False

    if proc.returncode != 0:
        return False

    git_dir_raw = proc.stdout.strip()
    if not git_dir_raw:
        return False
    git_dir = Path(git_dir_raw)
    if not git_dir.is_absolute():
        git_dir = (workdir / git_dir).resolve()
    exclude_file = git_dir / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
    lines = [line.strip() for line in existing.splitlines()]
    if pattern.strip() in lines or pattern.rstrip("/") in lines:
        return False
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    with exclude_file.open("a", encoding="utf-8") as fh:
        fh.write(f"{prefix}{pattern}\n")
    return True


def make_job_id() -> str:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"gem-{ts}-{secrets.token_hex(3)}"


def make_sentinel(job_id: str) -> str:
    return f"{SENTINEL_PREFIX}{job_id}{SENTINEL_SUFFIX}"


def has_sentinel(text: str, job_id: str) -> bool:
    return make_sentinel(job_id) in text


def strip_sentinel(text: str, job_id: str) -> str:
    return text.replace(make_sentinel(job_id), "").rstrip() + "\n"


def atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(target)


def detect_caller(explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    for env_key, name in (
        ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
        ("CODEX_THREAD_ID", "codex"),
        ("CLAUDECODE", "claude-code"),
        ("CURSOR_AGENT", "cursor"),
        ("OPENCODE", "opencode"),
    ):
        if os.environ.get(env_key):
            return name
    return "cli"


def detect_prompt_lang(prompt: str, lang: str = "auto") -> str:
    if lang in ("en", "zh"):
        return lang
    return "zh" if _CJK_RE.search(prompt) else "en"


def build_inline_prompt_with_context(
    prompt: str,
    context_files: Sequence[str],
    *,
    workdir: Optional[Path] = None,
    budget_chars: int = INLINE_CONTEXT_BUDGET_CHARS,
    lang: str = "auto",
) -> Tuple[str, Dict[str, Any]]:
    """
    Build a direct composer prompt for `ask` / `deep-research` mode, embedding `--context-file`
    contents inside fenced blocks up to `budget_chars` total.
    Raises `DelegateError(code="CONTEXT_FILE_NOT_FOUND")` if any requested file does not exist.
    """
    base = prompt.strip()
    if not context_files:
        return base, {"inlined_files": [], "truncated": False, "context_chars": 0}

    resolved_paths: List[Tuple[str, Path]] = []
    for raw in context_files:
        expanded = Path(os.path.expanduser(raw))
        if not expanded.is_absolute() and workdir is not None:
            cand = (workdir / expanded).resolve()
        else:
            cand = expanded.resolve()
        if not cand.is_file():
            raise DelegateError(
                f"Context file not found: {raw}",
                code="CONTEXT_FILE_NOT_FOUND",
                details={"context_file": raw, "resolved_path": str(cand)},
            )
        label = raw
        if workdir is not None and is_subpath(cand, workdir.resolve()):
            try:
                label = str(cand.relative_to(workdir.resolve()))
            except ValueError:
                label = cand.name
        resolved_paths.append((label, cand))

    resolved_lang = detect_prompt_lang(base, lang)
    remaining = max(0, int(budget_chars))
    blocks: List[str] = []
    inlined_meta: List[Dict[str, Any]] = []
    any_truncated = False
    used_chars = 0

    for idx, (label, path) in enumerate(resolved_paths):
        raw_text = path.read_text(encoding="utf-8", errors="replace")
        orig_len = len(raw_text)
        files_left = len(resolved_paths) - idx
        if remaining <= 0:
            any_truncated = True
            notice = (
                f"[已截断：超出内联上下文总预算 {budget_chars} 字符，省略剩余 {orig_len} 字符]"
                if resolved_lang == "zh"
                else f"[TRUNCATED: inline context budget of {budget_chars} chars exhausted; {orig_len} chars omitted]"
            )
            snippet = notice
            included_len = 0
            file_trunc = True
        else:
            per_file_cap = remaining if files_left == 1 else max(remaining // files_left, min(orig_len, remaining))
            cap = min(remaining, per_file_cap)
            if orig_len > cap:
                any_truncated = True
                file_trunc = True
                omitted = orig_len - cap
                notice = (
                    f"\n\n... [已截断：受 {budget_chars} 字符内联预算限制，省略末尾 {omitted} 字符] ..."
                    if resolved_lang == "zh"
                    else f"\n\n... [TRUNCATED: {omitted} chars omitted due to {budget_chars}-char inline context budget] ..."
                )
                snippet = raw_text[:cap] + notice
                included_len = cap
            else:
                file_trunc = False
                snippet = raw_text
                included_len = orig_len

        remaining = max(0, remaining - included_len)
        used_chars += included_len
        ext = path.suffix.lstrip(".")
        blocks.append(f"### Context File: `{label}`\n````{ext}\n{snippet}\n````")
        inlined_meta.append(
            {
                "label": label,
                "path": str(path),
                "original_chars": orig_len,
                "included_chars": included_len,
                "truncated": file_trunc,
            }
        )

    header = "## 附加参考上下文" if resolved_lang == "zh" else "## Attached Context Files"
    full_prompt = f"{base}\n\n{header}\n\n" + "\n\n".join(blocks)
    return full_prompt, {
        "inlined_files": inlined_meta,
        "truncated": any_truncated,
        "context_chars": used_chars,
    }


_SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"
            r"|-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"
            r"|\bBEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY\b"
        ),
    ),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("sk_api_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b")),
)
_SKILL_URI_RE = re.compile(r"skill://([A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*)")
_VALID_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_AMH_DECISIONS_BLOCK_RE = re.compile(r"<!--\s*AMH_DECISIONS_JSON\s*(.*?)\s*-->", re.DOTALL)


def _find_secret_match(text: str) -> Optional[str]:
    """Return the first matching secret category label if `text` contains a secret-like pattern."""
    if not text:
        return None
    for label, pat in _SECRET_PATTERNS:
        if pat.search(text):
            return label
    return None


def _redact_secrets(text: str) -> str:
    """Replace any secret-like tokens or private key blocks in `text` with `[REDACTED:<kind>]`."""
    if not text:
        return text
    out = text
    for label, pat in _SECRET_PATTERNS:
        out = pat.sub(f"[REDACTED:{label}]", out)
    return out


def extract_prompt_skill_names(prompt: str) -> List[str]:
    """Extract unique `skill://<name>` identifiers from `prompt` in first-seen order."""
    seen: set[str] = set()
    ordered: List[str] = []
    for m in _SKILL_URI_RE.finditer(prompt or ""):
        name = m.group(1).strip()
        if name and name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def _validate_skill_name(name: str) -> str:
    clean = str(name or "").strip()
    if not clean or ".." in clean or "/" in clean or "\\" in clean or not _VALID_SKILL_NAME_RE.match(clean):
        raise DelegateError(
            f"Invalid skill name '{name}'.",
            code="INVALID_SKILL_NAME",
            details={"skill": name},
        )
    return clean


def resolve_skill_payloads(
    explicit_skills: Sequence[str],
    prompt: str,
    *,
    scan_prompt: bool = True,
) -> List[Dict[str, Any]]:
    """
    Resolve and validate pure-Markdown skill files (`SKILL.md` + `references/*.md`) from
    `ORGANON_SKILLS_DIR` / `AGENTS_SKILLS_DIR` before dispatching, failing closed on missing
    explicit skills, size limits, or secret-like content.
    """
    explicit_ordered: List[str] = []
    explicit_set: set[str] = set()
    for raw in explicit_skills:
        nm = _validate_skill_name(raw)
        if nm not in explicit_set:
            explicit_set.add(nm)
            explicit_ordered.append(nm)

    ordered = list(explicit_ordered)
    if scan_prompt:
        for nm in extract_prompt_skill_names(prompt):
            if nm not in explicit_set and nm not in ordered:
                ordered.append(_validate_skill_name(nm))

    if not ordered:
        return []

    total_bytes = 0
    resolved_payloads: List[Dict[str, Any]] = []
    for name in ordered:
        src_dir: Optional[Path] = None
        for root in (ORGANON_SKILLS_DIR, AGENTS_SKILLS_DIR):
            cand = root / name
            if cand.is_dir():
                src_dir = cand
                break
        if src_dir is None:
            if name in explicit_set:
                raise DelegateError(
                    f"Skill '{name}' not found in {ORGANON_SKILLS_DIR} or {AGENTS_SKILLS_DIR}.",
                    code="SKILL_NOT_FOUND",
                    details={"skill": name},
                )
            continue

        src_root_resolved = src_dir.resolve()
        candidate_files: List[Tuple[str, Path]] = []
        skill_md = src_dir / "SKILL.md"
        if skill_md.is_file():
            candidate_files.append(("SKILL.md", skill_md))
        refs_dir = src_dir / "references"
        if refs_dir.is_dir():
            for rf in sorted(refs_dir.glob("*.md")):
                if rf.is_file():
                    candidate_files.append((f"references/{rf.name}", rf))

        if not candidate_files:
            if name in explicit_set:
                raise DelegateError(
                    f"Skill '{name}' in {src_dir} has no SKILL.md or references/*.md files.",
                    code="SKILL_NOT_FOUND",
                    details={"skill": name, "source_dir": str(src_dir)},
                )
            continue

        entries: List[Dict[str, str]] = []
        for rel_path, src_file in candidate_files:
            resolved_file = src_file.resolve()
            if not is_subpath(resolved_file, src_root_resolved):
                raise DelegateError(
                    f"Refusing symlink escape in skill '{name}': {rel_path}",
                    code="SKILL_UNSAFE_PATH",
                    details={"skill": name, "file": rel_path},
                )
            fsize = resolved_file.stat().st_size
            if fsize > SKILL_MAX_FILE_BYTES:
                raise DelegateError(
                    f"Skill file '{name}/{rel_path}' exceeds per-file limit ({fsize} > {SKILL_MAX_FILE_BYTES} bytes).",
                    code="SKILL_SIZE_LIMIT_EXCEEDED",
                    details={"skill": name, "file": rel_path, "bytes": fsize, "limit": SKILL_MAX_FILE_BYTES},
                )
            total_bytes += fsize
            if total_bytes > SKILL_MAX_TOTAL_BYTES:
                raise DelegateError(
                    f"Packaged skills exceed total size limit ({total_bytes} > {SKILL_MAX_TOTAL_BYTES} bytes).",
                    code="SKILL_SIZE_LIMIT_EXCEEDED",
                    details={"skill": name, "file": rel_path, "total_bytes": total_bytes, "limit": SKILL_MAX_TOTAL_BYTES},
                )
            content = resolved_file.read_text(encoding="utf-8", errors="replace")
            secret_kind = _find_secret_match(content)
            if secret_kind is not None:
                raise DelegateError(
                    f"Secret-like pattern ({secret_kind}) detected in skill '{name}/{rel_path}'; refusing to package.",
                    code="SKILL_SECRET_DETECTED",
                    details={"skill": name, "file": rel_path, "pattern": secret_kind},
                )
            entries.append({"rel_path": rel_path, "content": content})

        resolved_payloads.append(
            {
                "name": name,
                "source_dir": str(src_dir),
                "entries": entries,
            }
        )
    return resolved_payloads


def _maybe_refresh_agent_context_mirror() -> Dict[str, Any]:
    """
    Silently refresh `~/dev/_agent-context/` via `~/.local/bin/sync-gemini-context.sh` if present
    and `README.md` is missing or older than `AGENT_CONTEXT_STALE_SEC` (fail-open, 3s timeout).
    """
    script = SYNC_GEMINI_CONTEXT_SCRIPT
    if not script.is_file():
        return {"refreshed": False, "reason": "script_missing"}
    readme = AGENT_CONTEXT_DIR / "README.md"
    try:
        if readme.is_file():
            age = time.time() - readme.stat().st_mtime
            if age <= AGENT_CONTEXT_STALE_SEC:
                return {"refreshed": False, "reason": "fresh", "age_sec": round(age, 1)}
    except Exception:
        pass
    cmd = [str(script)] if os.access(script, os.X_OK) else ["bash", str(script)]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=3.0,
            stdin=subprocess.DEVNULL,
        )
        return {"refreshed": proc.returncode == 0, "returncode": proc.returncode}
    except Exception as exc:
        return {"refreshed": False, "reason": f"error:{type(exc).__name__}"}


def _is_agent_context_mounted_in_sandbox(
    mounted_roots: Sequence[Path],
) -> bool:
    """Return True if `AGENT_CONTEXT_DIR/BOOTSTRAP.md` is accessible inside one of `mounted_roots`."""
    ctx_bootstrap = AGENT_CONTEXT_DIR / "BOOTSTRAP.md"
    if not ctx_bootstrap.is_file():
        return False
    try:
        ctx_resolved = AGENT_CONTEXT_DIR.resolve()
    except Exception:
        return False
    for root in mounted_roots:
        try:
            if is_subpath(ctx_resolved, root.resolve()):
                return True
        except Exception:
            continue
    return False


def _collect_auto_context_snapshots(
    *,
    workdir: Path,
    title: str,
    agent_context_mounted: bool,
) -> Dict[str, str]:
    """
    Collect Layer 2A context snapshots (`amh-recall.md` and `workspace-live-state.md`) fail-open
    with strict timeouts and regex secret redaction.
    """
    repo_name = workdir.name.strip()
    recall_query = (
        title
        if (repo_name and repo_name.lower() in title.lower())
        else f"{title} {repo_name}".strip()
    )

    recall_output = ""
    amh_bin = shutil.which("ai-memory-hub")
    if amh_bin and recall_query:
        try:
            proc = subprocess.run(
                [amh_bin, "capture", "recall", recall_query, "--limit", "5"],
                capture_output=True,
                text=True,
                timeout=3.0,
                stdin=subprocess.DEVNULL,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                recall_output = proc.stdout.strip()
        except Exception:
            recall_output = ""

    bootstrap_section = ""
    ctx_bootstrap = AGENT_CONTEXT_DIR / "BOOTSTRAP.md"
    if agent_context_mounted and ctx_bootstrap.is_file():
        bootstrap_section = (
            "## AMH Durable Snapshot (BOOTSTRAP.md)\n\n"
            f"Mounted via shared `_agent-context`: `{ctx_bootstrap}`\n"
        )
    elif AMH_BOOTSTRAP_FILE.is_file():
        try:
            boot_text = AMH_BOOTSTRAP_FILE.read_text(encoding="utf-8", errors="replace").strip()
            if boot_text:
                bootstrap_section = f"## AMH Durable Snapshot (BOOTSTRAP.md)\n\n{boot_text}\n"
        except Exception:
            bootstrap_section = ""

    amh_parts = [
        "# AMH Context Recall & Durable Snapshot",
        "",
        f"- **Query**: `{recall_query}`",
        f"- **Generated At**: `{datetime.now(timezone.utc).isoformat()}`",
        "",
        "## Relevant Memory Recall (`ai-memory-hub capture recall --limit 5`)",
        "",
        recall_output if recall_output else "_(No AMH recall entries matched or `ai-memory-hub` unavailable.)_",
    ]
    if bootstrap_section:
        amh_parts.extend(["", bootstrap_section.rstrip()])
    amh_md = _redact_secrets("\n".join(amh_parts).rstrip() + "\n")

    git_status_text = ""
    try:
        gproc = subprocess.run(
            ["git", "-C", str(workdir), "status", "--short"],
            capture_output=True,
            text=True,
            timeout=2.0,
            stdin=subprocess.DEVNULL,
        )
        if gproc.returncode == 0:
            git_status_text = gproc.stdout.strip() or "(clean working tree)"
        else:
            git_status_text = "(not a git repository or git status unavailable)"
    except Exception:
        git_status_text = "(git status timed out or unavailable)"

    roster_text = ""
    peer_bus_bin = shutil.which("peer-bus")
    if peer_bus_bin:
        try:
            pproc = subprocess.run(
                [peer_bus_bin, "roster"],
                cwd=str(workdir) if workdir.is_dir() else None,
                capture_output=True,
                text=True,
                timeout=2.0,
                stdin=subprocess.DEVNULL,
            )
            if pproc.returncode == 0 and pproc.stdout.strip():
                roster_text = pproc.stdout.strip()
        except Exception:
            roster_text = ""

    live_parts = [
        "# Workspace Live State & Concurrency Boundaries",
        "",
        f"- **Workdir**: `{workdir}`",
        f"- **Captured At**: `{datetime.now(timezone.utc).isoformat()}`",
        "",
        "> **Concurrency Guardrail**: Respect dirty files in `git status --short` and active sibling "
        "conversations in `peer-bus roster`. Do not revert unrelated changes or edit files owned by an active peer.",
        "",
        "## Git Working Tree Status (`git status --short`)",
        "",
        "```text",
        git_status_text,
        "```",
        "",
        "## Active Peer Conversations (`peer-bus roster`)",
        "",
        "```text",
        roster_text if roster_text else "(no peer-bus roster output or peer-bus unavailable)",
        "```",
    ]
    live_md = _redact_secrets("\n".join(live_parts).rstrip() + "\n")
    return {
        "amh_recall_md": amh_md,
        "workspace_live_state_md": live_md,
    }


def _materialize_job_context_bundle(
    job_dir: Path,
    *,
    auto_context_snapshots: Optional[Dict[str, str]],
    skill_payloads: Sequence[Dict[str, Any]],
    agent_context_mounted: bool = False,
) -> Optional[Dict[str, Any]]:
    """Write packaged Layer 2A/2B markdown files under `<job_dir>/context/` and return an index dict."""
    if not auto_context_snapshots and not skill_payloads:
        return None
    context_dir = job_dir / "context"
    context_dir.mkdir(parents=True, exist_ok=True)
    info: Dict[str, Any] = {
        "context_dir": str(context_dir),
        "agent_context_mounted": agent_context_mounted,
        "files": [],
        "skills": [],
    }
    if auto_context_snapshots:
        live_path = context_dir / "workspace-live-state.md"
        amh_path = context_dir / "amh-recall.md"
        atomic_write_text(live_path, auto_context_snapshots["workspace_live_state_md"])
        atomic_write_text(amh_path, auto_context_snapshots["amh_recall_md"])
        info["workspace_live_state_file"] = str(live_path)
        info["amh_recall_file"] = str(amh_path)
        info["files"].extend([str(live_path), str(amh_path)])
    if agent_context_mounted and (AGENT_CONTEXT_DIR / "README.md").is_file():
        info["agent_context_readme"] = str(AGENT_CONTEXT_DIR / "README.md")
    for sp in skill_payloads:
        sk_name = sp["name"]
        sk_dir = context_dir / "skills" / sk_name
        written_files: List[str] = []
        for entry in sp["entries"]:
            dest = sk_dir / entry["rel_path"]
            atomic_write_text(dest, entry["content"])
            written_files.append(str(dest))
        info["skills"].append({"name": sk_name, "files": written_files})
    return info


def build_task_markdown(
    *,
    job_id: str,
    prompt: str,
    workdir: Path,
    result_file: Path,
    context_files: List[str],
    direct_edit: bool,
    caller: str,
    lang: str = "auto",
    mode: str = "task",
    model: Optional[str] = None,
    thinking: Optional[str] = None,
    auto_context_info: Optional[Dict[str, Any]] = None,
) -> str:
    sentinel = make_sentinel(job_id)
    resolved_lang = detect_prompt_lang(prompt, lang)
    model_meta = f"\n- **Mode**: `{mode}`"
    if model:
        model_meta += f"\n- **Requested Model**: `{model}`"
    if thinking:
        model_meta += f"\n- **Requested Thinking Level**: `{thinking}`"

    if mode != "task":
        ctx_block = ""
        if context_files:
            lines = "\n".join(f"- `{p}`" for p in context_files)
            heading = "## 内联上下文文件" if resolved_lang == "zh" else "## Inline Context Files"
            ctx_block = f"\n{heading}\n{lines}\n"
        obj_heading = "## 提问 / 研究主题" if resolved_lang == "zh" else "## Prompt / Research Query"
        return f"""# Delegated {mode.title()} Job ({job_id})

- **Job ID**: `{job_id}`
- **Caller**: `{caller}`{model_meta}
- **Workdir**: `{workdir}`
- **Result File**: `{result_file}`
{ctx_block}
{obj_heading}

{prompt.strip()}
"""

    if resolved_lang == "zh":
        ctx_block = ""
        if context_files:
            lines = "\n".join(f"- `{p}`" for p in context_files)
            ctx_block = f"\n## 参考上下文文件\n{lines}\n"
        auto_ctx_block = ""
        if auto_context_info:
            ac_lines: List[str] = []
            if auto_context_info.get("workspace_live_state_file"):
                ac_lines.append(
                    f"- **并发态与工作区实时状态（必读）**: `{auto_context_info['workspace_live_state_file']}` "
                    "（含只读 `git status --short` 与 `peer-bus roster` 兄弟会话边界）"
                )
            if auto_context_info.get("amh_recall_file"):
                ac_lines.append(
                    f"- **AMH 记忆召回与持久化摘要**: `{auto_context_info['amh_recall_file']}`"
                )
            if auto_context_info.get("agent_context_readme"):
                ac_lines.append(
                    f"- **共享规则与技能镜像索引**: `{auto_context_info['agent_context_readme']}`"
                )
            for sk in auto_context_info.get("skills") or []:
                sk_files = ", ".join(f"`{fp}`" for fp in sk.get("files") or [])
                ac_lines.append(f"- **已打包技能 `{sk['name']}`**: {sk_files}")
            if ac_lines:
                auto_ctx_block = "\n## 自动注入上下文索引（开工前必读）\n" + "\n".join(ac_lines) + "\n"
        edit_policy = (
            f"- **允许直接修改工作目录 `{workdir}` 内的目标文件**（仅限任务明确要求修改的范围，禁止修改无关文件或运行破坏性 git 命令），"
            f"并在 `{result_file}` 中汇总改了哪些文件、核心变更与验证结果。"
            if direct_edit
            else f"- **只读分析工作目录 `{workdir}`**，将全部产出直接写入 `{result_file}`（或任务明确指定的输出路径），不要修改项目既有源码。"
        )
        return f"""# Delegated Task ({job_id})

- **Job ID**: `{job_id}`
- **Caller**: `{caller}`{model_meta}
- **Workdir**: `{workdir}`
- **Result File**: `{result_file}`
{auto_ctx_block}{ctx_block}
## 任务目标

{prompt.strip()}

## 执行约束（务必严格遵守）

{edit_policy}
- **禁止停下来反问澄清**：若存在非关键细节不确定，请采用最合理的默认方案直接完成，并在报告末尾列出假设。
- **善用内置免审批能力**：可直接读写已授权目录内的本地文件，使用离线 `bash`/`python3`/`swift`/`git`（以及 Homebrew 二进制），并可直接调用内置免审批的 `google:search` / `google:browse` 联网检索。
- **禁止触发终端联网审批阻塞**：不要在终端里发起会弹人工确认卡片的 `RequiresNetworkAccess: true` 网络请求（如 `curl`/`pip install`/`npm install`/`git push`）。如果某一步必须依赖宿主浏览器登录态、完整 `xcodebuild`/Simulator、或终端出网，请把所需步骤清楚写在报告的 `## Host Agent Follow-ups` 小节中，然后立即写回结果文件。
- **可选跨会话决策回流**：若本次产出了可复用的跨会话工作流/项目事实（不含任何密钥或私人信息），可在结尾完成标记之前附加一行 `<!-- AMH_DECISIONS_JSON [{{"fact":"...","kind":"project","project":"{workdir.name}"}}] -->`。
- **完成标记（必须包含）**：在全部工作完成并写完 `{result_file}` 后，请确保 `{result_file}` 的**最后一行**严格包含以下标记：

{sentinel}
"""

    ctx_block = ""
    if context_files:
        lines = "\n".join(f"- `{p}`" for p in context_files)
        ctx_block = f"\n## Context Files\n{lines}\n"
    auto_ctx_block = ""
    if auto_context_info:
        ac_lines = []
        if auto_context_info.get("workspace_live_state_file"):
            ac_lines.append(
                f"- **Workspace Live State & Concurrency Boundaries (read first)**: "
                f"`{auto_context_info['workspace_live_state_file']}` "
                "(live `git status --short` + `peer-bus roster` active sibling sessions)"
            )
        if auto_context_info.get("amh_recall_file"):
            ac_lines.append(
                f"- **AMH Memory Recall & Snapshot**: `{auto_context_info['amh_recall_file']}`"
            )
        if auto_context_info.get("agent_context_readme"):
            ac_lines.append(
                f"- **Shared Rules & Skills Mirror Index**: `{auto_context_info['agent_context_readme']}`"
            )
        for sk in auto_context_info.get("skills") or []:
            sk_files = ", ".join(f"`{fp}`" for fp in sk.get("files") or [])
            ac_lines.append(f"- **Packaged Skill `{sk['name']}`**: {sk_files}")
        if ac_lines:
            auto_ctx_block = "\n## Auto-Injected Context Index (Read Before Starting)\n" + "\n".join(ac_lines) + "\n"
    edit_policy = (
        f"- **Direct edits permitted inside `{workdir}`**: edit only files strictly required by the task "
        f"(never run destructive git commands or touch unrelated files), and summarize all changed files in `{result_file}`."
        if direct_edit
        else f"- **Read-only analysis of `{workdir}`**: write all deliverables to `{result_file}` "
        "(or explicitly requested output paths) without modifying existing source files."
    )
    return f"""# Delegated Task ({job_id})

- **Job ID**: `{job_id}`
- **Caller**: `{caller}`{model_meta}
- **Workdir**: `{workdir}`
- **Result File**: `{result_file}`
{auto_ctx_block}{ctx_block}
## Task Objective

{prompt.strip()}

## Execution Constraints

{edit_policy}
- **Do not pause to ask clarifying questions**: pick sensible defaults, document any assumptions at the end of the report, and complete the task end-to-end.
- **Use approval-free capabilities**: read/write local files in the connected folder(s), run offline `bash`/`python3`/`swift`/`git` (and Homebrew tools in `/opt/homebrew/bin`), and use built-in approval-free `google:search` / `google:browse` when web research is needed.
- **Avoid terminal network approval prompts**: do not run commands that require `RequiresNetworkAccess: true` (such as `curl`, `pip install`, `npm install`, or `git push`), because interactive approval cards block unattended execution. If a step requires host browser login, full `xcodebuild`/Simulator, or terminal networking, list the exact handoff steps under `## Host Agent Follow-ups` and finish writing the result file.
- **Optional durable memory sync-back**: if you establish durable cross-session workflow/project facts (no secrets or PII), you may append `<!-- AMH_DECISIONS_JSON [{{"fact":"...","kind":"project","project":"{workdir.name}"}}] -->` right before the completion marker.
- **Completion sentinel (required)**: once all work is complete, ensure the **final line** of `{result_file}` contains this exact marker:

{sentinel}
"""


_GENERIC_WORKDIR_NAMES = frozenset({"gemini-handoff", ".gemini-handoff", "tmp", "temp", "var", "t"})
_TITLE_ZH_LEAD_RE = re.compile(
    r"^(?:请帮我|请协助|请直接|请对当前|请你|请先|请|帮我|麻烦帮我|麻烦)\s*"
)
_TITLE_EN_LEAD_RE = re.compile(
    r"^(?:please\s+|can\s+you\s+|could\s+you\s+|help\s+me\s+)",
    re.IGNORECASE,
)
_TITLE_ABS_PATH_RE = re.compile(r"(?:~/|/(?:Users|home|tmp|var|private|opt|Applications)/)[^\s`\"'，。；：、（）()]+")


def _clean_title_fragment(raw: str, *, workdir: Optional[Path] = None) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    # Strip markdown heading/list/quote markers & inline code backticks
    s = re.sub(r"^[#>\-\*\d\.\)\s]+", "", s)
    s = s.replace("`", "")
    # Remove explicit workdir path prefix first so project name isn't repeated as a long path
    if workdir is not None:
        raw_wd = str(workdir)
        wd_str = str(workdir.resolve())
        home_str = str(Path.home().resolve())
        for variant in {raw_wd, wd_str}:
            s = s.replace(variant, " ")
            if variant.startswith(home_str):
                s = s.replace(variant.replace(home_str, "~", 1), " ")
    # Collapse remaining long absolute paths to their basename
    s = _TITLE_ABS_PATH_RE.sub(lambda m: Path(m.group(0)).name, s)
    s = re.sub(r"\s+", " ", s).strip()
    s = _TITLE_ZH_LEAD_RE.sub("", s)
    s = _TITLE_EN_LEAD_RE.sub("", s)
    s = re.sub(r"^(?:对当前|针对当前|当前|在|把)\s*", "", s)
    s = re.sub(r"\s+", " ", s).strip(" ：:，,。.;；！!？?—–-")
    return s


def derive_task_title(
    prompt: str,
    *,
    workdir: Optional[Path] = None,
    explicit_title: Optional[str] = None,
    max_len: int = 44,
) -> str:
    """
    Build a concise, human-readable conversation title (`[project] summary`) placed on line 1 of
    the Gemini.app composer dispatch message so Gemini.app's sidebar and window titles identify
    the real task instead of generic `'任务文件执行与结果输出'` / `'ProjectA 任务自动化处理'`.
    """
    proj_tag = ""
    if workdir is not None:
        cand_name = workdir.name.strip()
        low_name = cand_name.lower()
        if (
            cand_name
            and low_name not in _GENERIC_WORKDIR_NAMES
            and not low_name.startswith("tmp")
            and not low_name.startswith("gem-")
        ):
            proj_tag = cand_name

    def _truncate(text: str, budget: int) -> str:
        t = re.sub(r"\s+", " ", text).strip()
        if len(t) <= budget:
            return t
        return t[: max(1, budget - 1)].rstrip(" ：:，,。.;；—–-/(") + "…"

    if explicit_title and explicit_title.strip():
        clean_exp = re.sub(r"\s+", " ", explicit_title).strip()
        if proj_tag and proj_tag.lower() not in clean_exp.lower():
            prefix = f"[{proj_tag}] "
            return prefix + _truncate(clean_exp, max(12, max_len - len(prefix)))
        return _truncate(clean_exp, max_len)

    # Pick the first meaningful line from `prompt`
    candidate_line = ""
    in_fence = False
    for raw_line in (prompt or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or line in ("---", "***"):
            continue
        if re.match(r"^[-*]\s*\*\*(?:Job ID|Caller|Mode|Workdir|Result File)\*\*", line, re.IGNORECASE):
            continue
        cleaned = _clean_title_fragment(line, workdir=workdir)
        if cleaned:
            candidate_line = cleaned
            break

    if not candidate_line:
        candidate_line = _clean_title_fragment(prompt, workdir=workdir)

    # Prefer first sentence/clause if the opening line is a full paragraph
    if candidate_line:
        m_sent = re.split(r"[。！？\n]|(?<=[A-Za-z0-9])\.\s+", candidate_line, maxsplit=1)
        if m_sent and m_sent[0].strip():
            first_clause = m_sent[0].strip()
            # Drop parenthetical instructions at end of first clause if long
            if len(first_clause) > 24:
                first_clause = re.sub(r"[（(][^）)]*[）)]\s*$", "", first_clause).strip() or first_clause
            candidate_line = first_clause

    if proj_tag:
        if candidate_line and proj_tag.lower() in candidate_line.lower():
            return _truncate(candidate_line, max_len)
        prefix = f"[{proj_tag}] "
        if candidate_line:
            return prefix + _truncate(candidate_line, max(12, max_len - len(prefix)))
        return f"[{proj_tag}] Delegated Task"

    return _truncate(candidate_line, max_len) if candidate_line else "Delegated Task"


def build_dispatch_prompt(
    task_file: Path,
    result_file: Path,
    lang: str,
    *,
    title: Optional[str] = None,
) -> str:
    clean_title = re.sub(r"\s+", " ", (title or "")).strip()
    if lang == "zh":
        body = (
            f"请直接读取 `{task_file}` 并严格按其中要求执行，最终将完整结果及结尾完成标记写入 `{result_file}`。"
            "无需反问，直接执行。"
        )
        return f"{clean_title}\n\n{body}" if clean_title else body
    body = (
        f"Read `{task_file}` and execute all instructions directly. "
        f"Write the complete report ending with the required completion marker to `{result_file}`. "
        "Do not ask clarifying questions; proceed immediately."
    )
    return f"{clean_title}\n\n{body}" if clean_title else body


# ---------------------------------------------------------------------------
# Multi-Account Config, Runtime State, Per-Account Folder Cache & Priority Router
# ---------------------------------------------------------------------------


def _default_accounts_config() -> Dict[str, Any]:
    return {
        "default_account": None,
        "quota_threshold": DEFAULT_QUOTA_THRESHOLD,
        "auto_switch": False,
        "auto_authorize_folders": False,
        "prefer_highest_tier_when_idle": True,
        "lazy_quota_check": True,
        "max_concurrent_tasks": DEFAULT_MAX_CONCURRENT_TASKS,
        "virtual_display_mode": DEFAULT_VIRTUAL_DISPLAY_MODE,
        "accounts": {},
    }


def load_accounts_config(path: Optional[Path] = None) -> Dict[str, Any]:
    cfg_path = path if path is not None else _resolve_accounts_config_file()
    base = _default_accounts_config()
    if not cfg_path.exists():
        return base
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return base
        for k in (
            "default_account",
            "quota_threshold",
            "auto_switch",
            "auto_authorize_folders",
            "prefer_highest_tier_when_idle",
            "lazy_quota_check",
            "max_concurrent_tasks",
            "virtual_display_mode",
        ):
            if k in raw:
                base[k] = raw[k]
        base["auto_authorize_folders"] = bool(base.get("auto_authorize_folders", False))
        base["lazy_quota_check"] = bool(base.get("lazy_quota_check", True))
        try:
            base["max_concurrent_tasks"] = max(
                0, int(base.get("max_concurrent_tasks", DEFAULT_MAX_CONCURRENT_TASKS))
            )
        except Exception:
            base["max_concurrent_tasks"] = DEFAULT_MAX_CONCURRENT_TASKS
        raw_vdm = str(base.get("virtual_display_mode") or DEFAULT_VIRTUAL_DISPLAY_MODE).strip().lower()
        base["virtual_display_mode"] = (
            raw_vdm if raw_vdm in VALID_VIRTUAL_DISPLAY_MODES else DEFAULT_VIRTUAL_DISPLAY_MODE
        )
        accts_raw = raw.get("accounts")
        if isinstance(accts_raw, dict):
            norm_accts: Dict[str, Dict[str, Any]] = {}
            for em, info in accts_raw.items():
                if isinstance(info, dict) and em:
                    norm_accts[str(em).strip().lower()] = dict(info)
            base["accounts"] = norm_accts
    except Exception:
        return _default_accounts_config()
    return base


def save_accounts_config(cfg: Dict[str, Any], path: Optional[Path] = None) -> Path:
    cfg_path = path if path is not None else _resolve_accounts_config_file()
    atomic_write_text(cfg_path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    return cfg_path


def _default_accounts_state() -> Dict[str, Any]:
    return {
        "active_account": None,
        "known_accounts": [],
        "accounts": {},
        "updated_at": 0.0,
    }


def load_accounts_state(path: Optional[Path] = None) -> Dict[str, Any]:
    st_path = path if path is not None else _resolve_accounts_state_file()
    base = _default_accounts_state()
    if not st_path.exists():
        return base
    try:
        raw = json.loads(st_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return base
        base["active_account"] = (
            str(raw["active_account"]).strip().lower() if raw.get("active_account") else None
        )
        known = raw.get("known_accounts")
        if isinstance(known, list):
            base["known_accounts"] = [str(x).strip().lower() for x in known if x]
        accts = raw.get("accounts")
        if isinstance(accts, dict):
            norm_accts: Dict[str, Dict[str, Any]] = {}
            for em, info in accts.items():
                if isinstance(info, dict) and em:
                    norm_accts[str(em).strip().lower()] = dict(info)
            base["accounts"] = norm_accts
        base["updated_at"] = float(raw.get("updated_at") or 0.0)
    except Exception:
        return _default_accounts_state()
    return base


def save_accounts_state(state: Dict[str, Any], path: Optional[Path] = None) -> Path:
    st_path = path if path is not None else _resolve_accounts_state_file()
    payload = dict(state)
    payload["updated_at"] = round(time.time(), 3)
    atomic_write_text(st_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return st_path


def update_accounts_state_observation(
    *,
    active_account: Optional[str] = None,
    discovered_accounts: Optional[Sequence[str]] = None,
    tier: Optional[str] = None,
    tier_source: Optional[str] = None,
    quota: Optional[Dict[str, Any]] = None,
    cooldown_until: Optional[float] = None,
    clear_cooldown: bool = False,
    cooldown_reason: Optional[str] = None,
    authorized_folders_count: Optional[int] = None,
    folders_updated_at: Optional[float] = None,
    state_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Passively merge live observations into `accounts_state.json` and persist atomically."""
    state = load_accounts_state(state_path)
    known: List[str] = list(state.get("known_accounts") or [])
    accounts_map: Dict[str, Dict[str, Any]] = dict(state.get("accounts") or {})
    entered_cooldown_iso: Optional[str] = None

    if discovered_accounts:
        for raw_em in discovered_accounts:
            em = str(raw_em).strip().lower()
            if em and em not in known:
                known.append(em)
            if em and em not in accounts_map:
                accounts_map[em] = {"email": em, "tier": "unknown", "tier_source": "unknown"}

    act_em = str(active_account).strip().lower() if active_account else None
    if act_em:
        state["active_account"] = act_em
        if act_em not in known:
            known.append(act_em)
        rec = dict(accounts_map.get(act_em) or {"email": act_em, "tier": "unknown", "tier_source": "unknown"})
        prev_cd = rec.get("cooldown_until")
        rec["email"] = act_em
        rec["last_seen_at"] = round(time.time(), 3)
        if tier and (tier != "unknown" or not rec.get("tier") or rec.get("tier") == "unknown"):
            rec["tier"] = tier
            if tier_source:
                rec["tier_source"] = tier_source
        if quota is not None:
            clean_q = {k: v for k, v in quota.items() if k not in ("active_account", "accounts")}
            rec["quota"] = clean_q
        if clear_cooldown:
            rec.pop("cooldown_until", None)
            rec.pop("cooldown_until_iso", None)
            rec.pop("cooldown_reason", None)
        if cooldown_until is not None:
            cd_rounded = round(float(cooldown_until), 3)
            cd_iso = datetime.fromtimestamp(float(cooldown_until), tz=timezone.utc).isoformat()
            rec["cooldown_until"] = cd_rounded
            rec["cooldown_until_iso"] = cd_iso
            if cooldown_reason:
                rec["cooldown_reason"] = cooldown_reason
            if prev_cd != cd_rounded:
                entered_cooldown_iso = cd_iso
        if authorized_folders_count is not None:
            rec["authorized_folders_count"] = int(authorized_folders_count)
        if folders_updated_at is not None:
            rec["folders_updated_at"] = round(float(folders_updated_at), 3)
        accounts_map[act_em] = rec

    state["known_accounts"] = known
    state["accounts"] = accounts_map
    save_accounts_state(state, state_path)
    if act_em and entered_cooldown_iso:
        _maybe_emit_peer_bus_event(
            f"Account {act_em} entered quota cooldown ({cooldown_reason or 'quota_exhausted'}) "
            f"until {entered_cooldown_iso}"
        )
    return state


def _read_cached_folders(
    account: Optional[str] = None,
    *,
    require_fresh: bool = False,
    ttl_sec: float = FOLDERS_CACHE_TTL_SEC,
) -> List[Dict[str, str]]:
    """
    Read cached Connected Folders from `folders_cache.json`.
    Supports per-account `by_account[email]` isolation while remaining 100% backwards-compatible
    with legacy v0.1.0/v0.2.0 flat cache files (`{"updated_at": ..., "folders": [...]}`).
    """
    cache_file = _resolve_folders_cache_file()
    if not cache_file.exists():
        return []
    try:
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
        if not isinstance(cached, dict):
            return []
        now = time.time()
        by_acct = cached.get("by_account")
        norm_acct = account.strip().lower() if account else None
        if not norm_acct and isinstance(cached.get("active_account"), str):
            norm_acct = cached["active_account"].strip().lower() or None

        if norm_acct and isinstance(by_acct, dict):
            entry = by_acct.get(norm_acct)
            if isinstance(entry, dict):
                if require_fresh and (now - float(entry.get("updated_at") or 0)) >= ttl_sec:
                    return []
                return list(entry.get("folders") or [])
            # Account explicitly queried and not present in multi-account map -> do not leak another account's folders!
            if account is not None and by_acct:
                # Only fall back to legacy top-level folders if `by_account` was empty (pre-migration)
                return []

        # Legacy flat cache fallback (or no active account known yet)
        if "folders" in cached and isinstance(cached["folders"], list):
            if require_fresh and (now - float(cached.get("updated_at") or 0)) >= ttl_sec:
                return []
            return list(cached["folders"])
    except Exception:
        return []
    return []


def _read_all_cached_folders_by_account() -> Dict[str, List[Dict[str, str]]]:
    """
    Return a map `{email_lower: [folder_dict, ...]}` across all accounts cached in `folders_cache.json`
    for O(1) workdir-aware account ranking without extra UI probes.
    """
    cache_file = _resolve_folders_cache_file()
    if not cache_file.exists():
        return {}
    try:
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
        if not isinstance(cached, dict):
            return {}
        out: Dict[str, List[Dict[str, str]]] = {}
        by_acct = cached.get("by_account")
        if isinstance(by_acct, dict):
            for raw_em, entry in by_acct.items():
                em = str(raw_em).strip().lower()
                if em and isinstance(entry, dict) and isinstance(entry.get("folders"), list):
                    out[em] = list(entry["folders"])
        if not out and isinstance(cached.get("active_account"), str) and isinstance(cached.get("folders"), list):
            act = cached["active_account"].strip().lower()
            if act:
                out[act] = list(cached["folders"])
        return out
    except Exception:
        return {}


def _write_cached_folders(clean: List[Dict[str, str]], account: Optional[str] = None) -> None:
    """
    Persist Connected Folders into `folders_cache.json` keyed by `by_account[email]`
    AND atomically sync `authorized_folders_count` + `folders_updated_at` into `accounts_state.json`
    so the dual ledgers never drift out of sync.
    """
    cache_file = _resolve_folders_cache_file()
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    now = round(time.time(), 3)
    existing: Dict[str, Any] = {}
    if cache_file.exists():
        try:
            loaded = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    by_acct: Dict[str, Any] = dict(existing.get("by_account") or {})
    st = load_accounts_state()
    norm_acct = account.strip().lower() if account else None
    if not norm_acct and st.get("active_account"):
        norm_acct = str(st["active_account"]).strip().lower() or None

    if norm_acct:
        by_acct[norm_acct] = {
            "updated_at": now,
            "folders": clean,
        }
        existing["active_account"] = norm_acct

    existing["by_account"] = by_acct
    existing["updated_at"] = now
    existing["folders"] = clean
    atomic_write_text(cache_file, json.dumps(existing, ensure_ascii=False, indent=2) + "\n")

    if norm_acct:
        known: List[str] = list(st.get("known_accounts") or [])
        accounts_map: Dict[str, Dict[str, Any]] = dict(st.get("accounts") or {})
        if norm_acct not in known:
            known.append(norm_acct)
        rec = dict(accounts_map.get(norm_acct) or {"email": norm_acct, "tier": "unknown", "tier_source": "unknown"})
        rec["email"] = norm_acct
        rec["authorized_folders_count"] = len(clean)
        rec["folders_updated_at"] = now
        accounts_map[norm_acct] = rec
        if not st.get("active_account"):
            st["active_account"] = norm_acct
        st["known_accounts"] = known
        st["accounts"] = accounts_map
        save_accounts_state(st)


def max_quota_usage_pct(quota: Optional[Dict[str, Any]]) -> int:
    if not isinstance(quota, dict):
        return 0
    vals = [
        int(quota[k])
        for k in ("current_used_pct", "weekly_used_pct")
        if quota.get(k) is not None
    ]
    return max(vals) if vals else 0


def is_quota_exhausted(quota: Optional[Dict[str, Any]], *, threshold: int = DEFAULT_QUOTA_THRESHOLD) -> bool:
    """
    Layer-1 silent-downgrade condition:
    `(current_used_pct >= threshold OR weekly_used_pct >= threshold)`
    AND `(credits_remaining is None OR credits_remaining == 0)`.
    """
    if not isinstance(quota, dict):
        return False
    cur = quota.get("current_used_pct")
    wk = quota.get("weekly_used_pct")
    hit_cur = cur is not None and int(cur) >= int(threshold)
    hit_wk = wk is not None and int(wk) >= int(threshold)
    if not (hit_cur or hit_wk):
        return False
    creds = quota.get("credits_remaining")
    return creds is None or int(creds) <= 0


def compute_cooldown_until(
    quota: Optional[Dict[str, Any]],
    *,
    threshold: int = DEFAULT_QUOTA_THRESHOLD,
    now_ts: Optional[float] = None,
    fallback_sec: float = DEFAULT_COOLDOWN_FALLBACK_SEC,
) -> float:
    """
    Compute `cooldown_until` epoch timestamp from the exhausted quota window's `resets_at_ts`
    (falling back to `now + 60 min` when no future parsed timestamp is available).
    """
    ref_now = float(now_ts if now_ts is not None else time.time())
    if isinstance(quota, dict):
        candidates: List[float] = []
        cur = quota.get("current_used_pct")
        wk = quota.get("weekly_used_pct")
        cur_ts = quota.get("current_resets_at_ts")
        wk_ts = quota.get("weekly_resets_at_ts")
        if cur is not None and int(cur) >= int(threshold) and cur_ts and float(cur_ts) > ref_now:
            candidates.append(float(cur_ts))
        if wk is not None and int(wk) >= int(threshold) and wk_ts and float(wk_ts) > ref_now:
            candidates.append(float(wk_ts))
        if candidates:
            # If weekly limit hit, cooldown must last until weekly reset; if both hit, wait for the binding (max) reset
            return max(candidates)
        for ts_val in (cur_ts, wk_ts):
            if ts_val and float(ts_val) > ref_now:
                candidates.append(float(ts_val))
        if candidates:
            return min(candidates)
    return round(ref_now + float(fallback_sec), 3)


def resolve_effective_tier(
    email: str,
    *,
    state: Dict[str, Any],
    config: Dict[str, Any],
) -> Tuple[str, str]:
    norm = email.strip().lower()
    cfg_entry = (config.get("accounts") or {}).get(norm) or {}
    override_tier = cfg_entry.get("tier")
    if isinstance(override_tier, str) and override_tier.strip().lower() in VALID_USER_TIERS:
        return override_tier.strip().lower(), "override"
    st_entry = (state.get("accounts") or {}).get(norm) or {}
    st_tier = str(st_entry.get("tier") or "unknown").strip().lower()
    if st_tier not in TIER_RANKS:
        st_tier = "unknown"
    return st_tier, str(st_entry.get("tier_source") or "unknown")


def _is_exhausted_quota_reset_expired(
    quota: Optional[Dict[str, Any]],
    *,
    threshold: int = DEFAULT_QUOTA_THRESHOLD,
    now_ts: Optional[float] = None,
) -> bool:
    """
    Return True when `quota` is exhausted at `threshold` AND all binding exhausted windows
    have a known `resets_at_ts <= now_ts` (so the account should re-enter candidacy for live recheck).
    """
    if not isinstance(quota, dict) or not is_quota_exhausted(quota, threshold=threshold):
        return False
    ref_now = float(now_ts if now_ts is not None else time.time())
    cur = quota.get("current_used_pct")
    wk = quota.get("weekly_used_pct")
    hit_cur = cur is not None and int(cur) >= int(threshold)
    hit_wk = wk is not None and int(wk) >= int(threshold)
    binding_ts: List[float] = []
    if hit_cur:
        cur_ts = quota.get("current_resets_at_ts")
        if not cur_ts:
            return False
        binding_ts.append(float(cur_ts))
    if hit_wk:
        wk_ts = quota.get("weekly_resets_at_ts")
        if not wk_ts:
            return False
        binding_ts.append(float(wk_ts))
    return bool(binding_ts) and max(binding_ts) <= ref_now


def rank_accounts(
    emails: Sequence[str],
    *,
    state: Dict[str, Any],
    config: Dict[str, Any],
    quota_threshold: int = DEFAULT_QUOTA_THRESHOLD,
    now_ts: Optional[float] = None,
    required_paths: Sequence[Path] = (),
    allow_home: bool = False,
    folders_by_account: Optional[Dict[str, List[Dict[str, str]]]] = None,
) -> List[Dict[str, Any]]:
    """
    Build enriched account records sorted strictly by canonical priority routing policy:
      1. Tier rank: `ultra (0) > pro (1) > plus (2) > free (3) > unknown (4)`
      2. Optional user integer `priority` in `accounts.json` (lower wins; default `100`)
      3. Workdir folder coverage (when `required_paths` is non-empty):
         `workdir_authorized is True (0) > None/unscanned (1) > False (2)`
      4. Lower `max(current_used_pct, weekly_used_pct)`
      5. Email alphabetical
    Annotates each account with `workdir_authorized`, `in_cooldown`, `quota_exhausted`, `eligible`, and `routing_rank`.
    """
    ref_now = float(now_ts if now_ts is not None else time.time())
    active_em = (state.get("active_account") or "").strip().lower() or None
    cfg_accts = config.get("accounts") or {}
    st_accts = state.get("accounts") or {}
    norm_req_paths = [Path(p).resolve() for p in required_paths] if required_paths else []
    folders_map: Dict[str, List[Dict[str, str]]] = {}
    if norm_req_paths:
        if folders_by_account is not None:
            folders_map = {str(k).strip().lower(): list(v) for k, v in folders_by_account.items()}
        else:
            folders_map = _read_all_cached_folders_by_account()

    unique_emails: List[str] = []
    for raw in emails:
        em = str(raw).strip().lower()
        if em and em not in unique_emails:
            unique_emails.append(em)

    records: List[Dict[str, Any]] = []
    for em in unique_emails:
        tier, tier_src = resolve_effective_tier(em, state=state, config=config)
        cfg_rec = cfg_accts.get(em) or {}
        st_rec = st_accts.get(em) or {}
        prio_raw = cfg_rec.get("priority")
        priority = int(prio_raw) if prio_raw is not None else DEFAULT_USER_PRIORITY
        quota = st_rec.get("quota") if isinstance(st_rec.get("quota"), dict) else None
        usage_max = max_quota_usage_pct(quota)
        cd_until = float(st_rec["cooldown_until"]) if st_rec.get("cooldown_until") else None
        in_cd = bool(cd_until is not None and cd_until > ref_now)
        cd_expired = bool(cd_until is not None and cd_until <= ref_now)
        q_reset_expired = bool(
            cd_until is None
            and _is_exhausted_quota_reset_expired(quota, threshold=quota_threshold, now_ts=ref_now)
        )
        raw_q_exhausted = is_quota_exhausted(quota, threshold=quota_threshold)
        needs_quota_recheck = bool(raw_q_exhausted and (cd_expired or q_reset_expired))
        q_exhausted = bool(raw_q_exhausted and not needs_quota_recheck)
        eligible = not in_cd and not q_exhausted

        workdir_authorized: Optional[bool] = None
        if norm_req_paths and em in folders_map:
            acct_folders = folders_map[em]
            try:
                for rp in norm_req_paths:
                    resolve_authorized_folder(rp, acct_folders, allow_home=allow_home)
                workdir_authorized = True
            except DelegateError:
                workdir_authorized = False

        # Earliest reset hint for diagnostics / ALL_ACCOUNTS_EXHAUSTED
        reset_candidates: List[float] = []
        if cd_until and cd_until > ref_now:
            reset_candidates.append(cd_until)
        if isinstance(quota, dict):
            for tk in ("current_resets_at_ts", "weekly_resets_at_ts"):
                tv = quota.get(tk)
                if tv and float(tv) > ref_now:
                    reset_candidates.append(float(tv))
        next_reset_ts = min(reset_candidates) if reset_candidates else None
        next_reset_iso = (
            datetime.fromtimestamp(next_reset_ts, tz=timezone.utc).isoformat()
            if next_reset_ts is not None
            else None
        )

        records.append(
            {
                "email": em,
                "active": em == active_em,
                "tier": tier,
                "tier_rank": TIER_RANKS.get(tier, 4),
                "tier_source": tier_src,
                "priority": priority,
                "workdir_authorized": workdir_authorized,
                "max_used_pct": usage_max,
                "quota": quota,
                "in_cooldown": in_cd,
                "cooldown_until": cd_until if in_cd else None,
                "cooldown_until_iso": st_rec.get("cooldown_until_iso") if in_cd else None,
                "cooldown_reason": st_rec.get("cooldown_reason") if in_cd else None,
                "quota_exhausted": q_exhausted,
                "needs_quota_recheck": needs_quota_recheck,
                "eligible": eligible,
                "next_reset_at_ts": next_reset_ts,
                "next_reset_at": next_reset_iso,
                "authorized_folders_count": st_rec.get("authorized_folders_count"),
                "folders_updated_at": st_rec.get("folders_updated_at"),
            }
        )

    if norm_req_paths:
        records.sort(
            key=lambda r: (
                r["tier_rank"],
                r["priority"],
                0 if r["workdir_authorized"] is True else (1 if r["workdir_authorized"] is None else 2),
                r["max_used_pct"],
                r["email"],
            )
        )
    else:
        records.sort(
            key=lambda r: (
                r["tier_rank"],
                r["priority"],
                r["max_used_pct"],
                r["email"],
            )
        )
    for idx, rec in enumerate(records, start=1):
        rec["routing_rank"] = idx
    return records


def choose_account_for_dispatch(
    ranked_accounts: Sequence[Dict[str, Any]],
    *,
    active_account: Optional[str],
    requested_account: Optional[str],
    has_active_tasks: bool,
    prefer_highest_tier_when_idle: bool = True,
    excluded_accounts: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """
    Pure routing decision function for `dispatch_task` (`--account <email|auto>`):
      - Explicit `<email>`: validates presence and eligibility; returns target account.
      - `"auto"`:
        - Filters to `eligible` accounts not in `excluded_accounts`.
        - If none remain -> raises `DelegateError(code="ALL_ACCOUNTS_EXHAUSTED")` with earliest `next_reset_at`
          (NEVER silently falling back to an exhausted/downgraded weak account!).
        - If `has_active_tasks` is True and `active_account` is among eligible accounts -> stays on `active_account`
          safely without killing the running task.
        - If idle (`not has_active_tasks`) and `prefer_highest_tier_when_idle` is True -> selects the highest-ranked
          eligible account (`Ultra > Pro > Plus > Free`, e.g. switching `Pro -> Ultra` automatically!).
        - If `prefer_highest_tier_when_idle` is False and `active_account` is eligible -> stays on `active_account`;
          otherwise picks highest-ranked eligible account.
    """
    excluded = {e.strip().lower() for e in (excluded_accounts or set()) if e}
    act_norm = active_account.strip().lower() if active_account else None
    by_email = {r["email"]: r for r in ranked_accounts}

    if requested_account and requested_account.strip().lower() != "auto":
        want = requested_account.strip().lower()
        if want not in by_email:
            raise DelegateError(
                f"Requested account '{want}' is not signed in to Gemini.app. "
                f"Signed-in accounts: {', '.join(by_email.keys()) or 'none'}.",
                code="ACCOUNT_NOT_FOUND",
                details={"requested_account": want, "available_accounts": list(by_email.keys())},
            )
        rec = by_email[want]
        if want in excluded or not rec["eligible"]:
            raise DelegateError(
                f"Requested account '{want}' ({rec['tier']}) has exhausted its quota or is in cooldown.",
                code="QUOTA_EXHAUSTED",
                details={
                    "account": want,
                    "tier": rec["tier"],
                    "quota": rec.get("quota"),
                    "cooldown_until": rec.get("cooldown_until"),
                    "next_reset_at": rec.get("next_reset_at"),
                },
            )
        return {
            "target_account": want,
            "requires_switch": bool(act_norm and want != act_norm),
            "reason": "explicit_account",
            "account_info": rec,
        }

    # Auto routing ("auto")
    eligible_list = [r for r in ranked_accounts if r["eligible"] and r["email"] not in excluded]
    if not eligible_list:
        reset_pairs = [
            (float(r["next_reset_at_ts"]), r["next_reset_at"], r["email"])
            for r in ranked_accounts
            if r.get("next_reset_at_ts") is not None
        ]
        reset_pairs.sort(key=lambda x: x[0])
        earliest_iso = reset_pairs[0][1] if reset_pairs else None
        earliest_ts = reset_pairs[0][0] if reset_pairs else None
        earliest_acct = reset_pairs[0][2] if reset_pairs else None
        raise DelegateError(
            "All signed-in Gemini.app accounts have reached their quota threshold or are in cooldown. "
            f"Refusing to run on a silently downgraded weak model. Earliest reset: {earliest_iso or 'unknown'}.",
            code="ALL_ACCOUNTS_EXHAUSTED",
            details={
                "accounts": [
                    {
                        "email": r["email"],
                        "tier": r["tier"],
                        "max_used_pct": r["max_used_pct"],
                        "in_cooldown": r["in_cooldown"],
                        "next_reset_at": r["next_reset_at"],
                    }
                    for r in ranked_accounts
                ],
                "next_reset_at": earliest_iso,
                "next_reset_at_ts": earliest_ts,
                "next_reset_account": earliest_acct,
            },
        )

    eligible_by_email = {r["email"]: r for r in eligible_list}
    top = eligible_list[0]

    if act_norm and act_norm in eligible_by_email:
        cur_rec = eligible_by_email[act_norm]
        if has_active_tasks:
            return {
                "target_account": act_norm,
                "requires_switch": False,
                "reason": "stay_on_busy_eligible_account",
                "account_info": cur_rec,
            }
        if not prefer_highest_tier_when_idle:
            return {
                "target_account": act_norm,
                "requires_switch": False,
                "reason": "stay_on_current_eligible_account",
                "account_info": cur_rec,
            }

    return {
        "target_account": top["email"],
        "requires_switch": bool(act_norm and top["email"] != act_norm),
        "reason": "highest_priority_idle" if (act_norm and top["email"] != act_norm) else "already_highest_priority",
        "account_info": top,
    }


# ---------------------------------------------------------------------------
# cua-driver background AX client
# ---------------------------------------------------------------------------


def _is_cua_user_busy_payload(res: Any) -> bool:
    if not isinstance(res, dict):
        return False
    code = str(res.get("code") or res.get("status") or "").strip().lower()
    if code == "user_busy":
        return True
    err_obj = res.get("error")
    if isinstance(err_obj, dict) and str(err_obj.get("code") or "").strip().lower() == "user_busy":
        return True
    if isinstance(err_obj, str) and "user_busy" in err_obj.lower():
        return True
    return False


def _is_cua_user_busy_error(exc: BaseException) -> bool:
    if isinstance(exc, DelegateError):
        if exc.code == "CUA_USER_BUSY":
            return True
        det = exc.details or {}
        if "user_busy" in str(det.get("stderr") or "").lower() or "user_busy" in str(det.get("stdout") or "").lower():
            return True
    return "user_busy" in str(exc).lower()


def _bounds_wh(
    bounds: Optional[Dict[str, Any]],
    *,
    default_w: float = 0.0,
    default_h: float = 0.0,
) -> Tuple[float, float]:
    """Read `(width, height)` from a window/display bounds dict supporting both `w`/`h` and `width`/`height`."""
    if not isinstance(bounds, dict):
        return float(default_w), float(default_h)
    raw_w = bounds.get("w")
    if raw_w is None:
        raw_w = bounds.get("width")
    raw_h = bounds.get("h")
    if raw_h is None:
        raw_h = bounds.get("height")
    try:
        w = float(raw_w) if raw_w is not None else float(default_w)
    except Exception:
        w = float(default_w)
    try:
        h = float(raw_h) if raw_h is not None else float(default_h)
    except Exception:
        h = float(default_h)
    return w, h


def _is_gemini_settings_window_info(win: Dict[str, Any]) -> bool:
    title = str(win.get("title") or "").strip().lower()
    if not title or title.startswith("gemini"):
        return False
    return title in native_ax.SETTINGS_WINDOW_TITLES


class CuaClient:
    def __init__(self, binary: Optional[str] = None, session: Optional[str] = None):
        self.binary = resolve_cua_driver_bin(binary)
        self.session = session or f"gemini-delegate-{os.getpid()}-{secrets.token_hex(3)}"
        self._preserve_session = self.session == DEFAULT_AGENT_DISPLAY_SESSION
        self._cursor_disabled = False
        self._supports_post_action_wait = True
        self._pending_menu_click_threads: List[threading.Thread] = []
        self._pending_lock = threading.Lock()

    def register_pending_menu_click(self, thread: threading.Thread) -> None:
        with self._pending_lock:
            self._pending_menu_click_threads = [
                t for t in self._pending_menu_click_threads if t.is_alive()
            ]
            self._pending_menu_click_threads.append(thread)

    def cleanup_pending_menu_clicks(self, *, timeout: float = 0.25) -> int:
        with self._pending_lock:
            threads = list(self._pending_menu_click_threads)
        joined = 0
        remaining: List[threading.Thread] = []
        for t in threads:
            if t.is_alive():
                t.join(timeout=max(0.0, float(timeout)))
            if t.is_alive():
                remaining.append(t)
            else:
                joined += 1
        with self._pending_lock:
            self._pending_menu_click_threads = [t for t in remaining if t.is_alive()]
        return joined

    def _require_binary(self) -> str:
        if not self.binary:
            raise DelegateError(
                "cua-driver binary not found. Install it on macOS via:\n"
                "  brew install --cask cuadriver\n"
                "or:\n"
                "  curl -fsSL https://cua.ai/driver/install.sh | bash\n"
                "Then grant Accessibility permission via `cua-driver permissions grant`.",
                code="CUA_DRIVER_NOT_FOUND",
            )
        return self.binary

    def call(self, tool: str, args: Optional[Dict[str, Any]] = None, *, timeout: float = 25.0) -> Any:
        binary = self._require_binary()
        payload = dict(args or {})
        payload.setdefault("session", self.session)
        cmd = [binary, "call", tool, json.dumps(payload, ensure_ascii=False)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = proc.stdout.strip()
        err = proc.stderr.strip()
        if proc.returncode != 0:
            raise DelegateError(
                f"cua-driver call {tool} failed (rc={proc.returncode}): {err or out}",
                code="CUA_CALL_FAILED",
                details={"tool": tool, "rc": proc.returncode, "stderr": err[:500], "stdout": out[:500]},
            )
        if not out:
            return {}
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return {"raw": out}

    def disable_cursor_overlay(self) -> None:
        """Disable the session's agent cursor overlay to eliminate cua-driver's 600ms/move floor."""
        if self._cursor_disabled:
            return
        try:
            self.call("set_agent_cursor_enabled", {"enabled": False}, timeout=5.0)
        except Exception:
            pass
        self._cursor_disabled = True

    def end_session(self, *, force: bool = False) -> None:
        """Best-effort cleanup of the cua-driver lifecycle session (preserves named virtual-display session unless forced)."""
        self.cleanup_pending_menu_clicks(timeout=0.15)
        if self._preserve_session and not force:
            return
        try:
            self.call("end_session", {}, timeout=5.0)
        except Exception:
            pass

    def list_agent_displays(self, *, session: Optional[str] = None) -> List[Dict[str, Any]]:
        payload: Dict[str, Any] = {"action": "list"}
        if session:
            payload["session"] = session
        res = self.call("agent_display", payload, timeout=10.0)
        if isinstance(res, dict):
            if isinstance(res.get("displays"), list):
                return [dict(d) for d in res["displays"] if isinstance(d, dict)]
            if "display_id" in res:
                return [dict(res)]
        if isinstance(res, list):
            return [dict(d) for d in res if isinstance(d, dict)]
        return []

    def create_agent_display(
        self,
        width: int = DEFAULT_AGENT_DISPLAY_WIDTH,
        height: int = DEFAULT_AGENT_DISPLAY_HEIGHT,
        name: str = DEFAULT_AGENT_DISPLAY_NAME,
        *,
        session: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "action": "create",
            "width": int(width),
            "height": int(height),
            "name": str(name),
        }
        if session:
            payload["session"] = session
        res = self.call("agent_display", payload, timeout=15.0)
        if isinstance(res, dict):
            inner = res.get("display") if isinstance(res.get("display"), dict) else res
            if "display_id" in inner:
                return dict(inner)
        raise DelegateError(
            f"Unexpected agent_display create response: {str(res)[:300]}",
            code="VIRTUAL_DISPLAY_CREATE_FAILED",
            details={"response": res},
        )

    def remove_agent_display(self, display_id: int, *, session: Optional[str] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "action": "remove",
            "display_id": int(display_id),
        }
        if session:
            payload["session"] = session
        res = self.call("agent_display", payload, timeout=10.0)
        return dict(res) if isinstance(res, dict) else {"ok": True}

    def set_window_frame(
        self,
        pid: int,
        window_id: int,
        x: float,
        y: float,
        width: float,
        height: float,
        *,
        session: Optional[str] = None,
    ) -> Dict[str, Any]:
        def _num(v: float) -> Any:
            fv = float(v)
            return int(round(fv)) if fv.is_integer() else round(fv, 2)

        payload: Dict[str, Any] = {
            "pid": int(pid),
            "window_id": int(window_id),
            "x": _num(x),
            "y": _num(y),
            "width": _num(max(1.0, float(width))),
            "height": _num(max(1.0, float(height))),
        }
        if session:
            payload["session"] = session
        with native_ax.active_focus_guard_mutating_op():
            res = self.call("set_window_frame", payload, timeout=12.0)
        return dict(res) if isinstance(res, dict) else {"ok": True}

    def find_gemini_window(self) -> Tuple[int, int, Dict[str, Any]]:
        res = self.call("list_windows", {"app": "Gemini"})
        windows = res.get("windows") if isinstance(res, dict) else None
        if not windows:
            if native_ax.is_screen_locked():
                raise build_screen_locked_error(native_ax.get_screen_lock_state())
            raise DelegateError(
                "Gemini.app window not found. Open /Applications/Gemini.app so its main window exists.",
                code="GEMINI_WINDOW_NOT_FOUND",
            )
        non_indicator = [w for w in windows if w.get("kind") != "window_sharing_indicator"]
        candidates = non_indicator or windows
        layer0 = [w for w in candidates if w.get("layer", 0) == 0]
        pool = layer0 or candidates
        non_settings = [w for w in pool if not _is_gemini_settings_window_info(w)]
        if non_settings:
            pool = non_settings

        def _window_sort_key(w: Dict[str, Any]) -> Tuple[int, float]:
            bw, bh = _bounds_wh(w.get("bounds"))
            return (0 if _is_gemini_settings_window_info(w) else 1, bw * bh)

        pool.sort(key=_window_sort_key, reverse=True)
        win = pool[0]
        return int(win["pid"]), int(win["window_id"]), win

    def get_window_screenshot_png(self, pid: int, window_id: int, *, timeout_ms: int = 5000) -> Optional[bytes]:
        """Capture a background PNG screenshot of `window_id` via `cua-driver` without stealing focus."""
        try:
            res = self.call(
                "get_window_state",
                {
                    "pid": pid,
                    "window_id": window_id,
                    "include_accessibility_tree": False,
                    "include_screenshot": True,
                    "screenshot_format": "png",
                    "timeout_ms": timeout_ms,
                },
                timeout=max(10.0, timeout_ms / 1000.0 + 6.0),
            )
            if not isinstance(res, dict):
                return None
            b64 = res.get("screenshot_png_b64") or res.get("screenshot_b64") or res.get("screenshot")
            if isinstance(b64, str) and b64.strip():
                raw_b64 = b64.split(",", 1)[-1].strip()
                return base64.b64decode(raw_b64)
        except Exception:
            return None
        return None

    def get_elements(
        self,
        pid: int,
        window_id: int,
        *,
        max_depth: int = 14,
        max_elements: int = 250,
        timeout_ms: int = 5000,
        query: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "pid": pid,
            "window_id": window_id,
            "include_accessibility_tree": True,
            "include_screenshot": False,
            "max_depth": max_depth,
            "max_elements": max_elements,
            "timeout_ms": timeout_ms,
            "tree_format": "elements",
        }
        if query:
            payload["query"] = query
        res = self.call("get_window_state", payload, timeout=max(15.0, timeout_ms / 1000.0 + 10.0))
        if not isinstance(res, dict) or "elements" not in res:
            raise DelegateError(
                f"Unexpected get_window_state response: {str(res)[:300]}",
                code="CUA_UNEXPECTED_STATE",
            )
        if is_cua_state_screen_locked(res):
            raise build_screen_locked_error(native_ax.get_screen_lock_state(), cua_state=res)
        return res

    def _call_with_optional_post_wait(
        self,
        tool: str,
        args: Dict[str, Any],
        *,
        post_action_wait: Optional[str],
    ) -> Any:
        payload = dict(args)
        use_paw = bool(post_action_wait and self._supports_post_action_wait)
        if use_paw:
            payload["post_action_wait"] = post_action_wait
        try:
            return self.call(tool, payload)
        except DelegateError as exc:
            if use_paw and "post_action_wait" in str(exc):
                self._supports_post_action_wait = False
                payload.pop("post_action_wait", None)
                return self.call(tool, payload)
            raise

    def click_token(
        self,
        pid: int,
        window_id: int,
        token: str,
        *,
        action: Optional[str] = None,
        allow_ax_25204: bool = False,
        post_action_wait: Optional[str] = "none",
        user_busy_retries: int = CUA_USER_BUSY_MAX_RETRIES,
        user_busy_retry_delay: float = CUA_USER_BUSY_RETRY_DELAY_SEC,
    ) -> Any:
        args: Dict[str, Any] = {
            "pid": pid,
            "window_id": window_id,
            "element_token": token,
            "delivery_mode": "background",
        }
        if action:
            args["action"] = action
        max_tries = max(0, int(user_busy_retries)) + 1
        for try_idx in range(max_tries):
            try:
                with native_ax.active_focus_guard_mutating_op():
                    res = self._call_with_optional_post_wait("click", args, post_action_wait=post_action_wait)
                if _is_cua_user_busy_payload(res):
                    if try_idx + 1 < max_tries:
                        time.sleep(max(0.0, float(user_busy_retry_delay)))
                        continue
                    raise DelegateError(
                        "cua-driver refused background click due to user_busy.",
                        code="CUA_USER_BUSY",
                        details={"response": res},
                    )
                return res
            except DelegateError as exc:
                if allow_ax_25204 and "-25204" in str(exc):
                    return {"warning": "ax_25204_ignored"}
                if _is_cua_user_busy_error(exc):
                    if try_idx + 1 < max_tries:
                        time.sleep(max(0.0, float(user_busy_retry_delay)))
                        continue
                    if exc.code != "CUA_USER_BUSY":
                        raise DelegateError(
                            str(exc),
                            code="CUA_USER_BUSY",
                            details=dict(exc.details or {}),
                        ) from exc
                raise
        return {}

    def type_into(
        self,
        pid: int,
        window_id: int,
        token: str,
        text: str,
        *,
        post_action_wait: Optional[str] = "none",
    ) -> Any:
        args: Dict[str, Any] = {
            "pid": pid,
            "window_id": window_id,
            "element_token": token,
            "text": text,
            "delivery_mode": "background",
        }
        with native_ax.active_focus_guard_mutating_op():
            return self._call_with_optional_post_wait("type_text", args, post_action_wait=post_action_wait)


# ---------------------------------------------------------------------------
# Element matchers on cua-driver structured elements JSON
# ---------------------------------------------------------------------------


def _el_texts(el: Dict[str, Any]) -> Tuple[str, str, str, str]:
    return (
        str(el.get("identifier") or el.get("automation_id") or ""),
        str(el.get("label") or ""),
        str(el.get("description") or ""),
        str(el.get("title") or ""),
    )


def find_element(
    elements: Iterable[Dict[str, Any]],
    *,
    roles: Optional[Tuple[str, ...]] = None,
    ids: Tuple[str, ...] = (),
    labels: Tuple[str, ...] = (),
    help_contains: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    has_filters = bool(ids or labels or help_contains)
    for el in elements:
        if roles and el.get("role") not in roles:
            continue
        if not has_filters:
            return el
        eid, lbl, desc, title = _el_texts(el)
        if ids and eid in ids:
            return el
        if labels and any(x in labels for x in (lbl, desc, title)):
            return el
        if help_contains and help_contains in str(el.get("help") or ""):
            return el
    return None


def find_all_elements(
    elements: Iterable[Dict[str, Any]],
    *,
    roles: Optional[Tuple[str, ...]] = None,
    ids: Tuple[str, ...] = (),
    labels: Tuple[str, ...] = (),
    help_contains: Optional[str] = None,
) -> List[Dict[str, Any]]:
    has_filters = bool(ids or labels or help_contains)
    out: List[Dict[str, Any]] = []
    for el in elements:
        if roles and el.get("role") not in roles:
            continue
        if not has_filters:
            out.append(el)
            continue
        eid, lbl, desc, title = _el_texts(el)
        if ids and eid in ids:
            out.append(el)
            continue
        if labels and any(x in labels for x in (lbl, desc, title)):
            out.append(el)
            continue
        if help_contains and help_contains in str(el.get("help") or ""):
            out.append(el)
    return out


def find_composer_element(elements: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    tas = [el for el in elements if el.get("role") == "AXTextArea"]
    if not tas:
        return None
    for ta in tas:
        _, lbl, desc, title = _el_texts(ta)
        if native_ax.is_composer_textarea(desc or lbl, title):
            return ta
    return tas[-1]


def find_folder_chip_button(elements: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    btn = find_element(elements, roles=("AXButton",), labels=FOLDER_BTN_LABELS)
    if btn:
        return btn
    for idx, el in enumerate(elements):
        if el.get("role") == "AXButton" and any(x in REMOVE_BTN_LABELS for x in _el_texts(el)[1:]):
            if idx + 1 < len(elements) and elements[idx + 1].get("role") == "AXButton":
                return elements[idx + 1]
    return None


def parse_folder_menu_items(elements: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Extract all pre-authorized folder entries from the opened AXMenu."""
    if not find_element(elements, roles=("AXMenu",)):
        return []
    items: List[Dict[str, Any]] = []
    for el in elements:
        if el.get("role") != "AXMenuItem":
            continue
        if el.get("enabled") is False:
            continue
        val = str(el.get("value") or "").strip()
        title = str(el.get("title") or el.get("label") or "").strip()
        if not val or not (val.startswith("~") or val.startswith("/")):
            continue
        items.append(
            {
                "name": title,
                "path": val,
                "resolved_path": str(expand_real_path(val)),
                "element_token": el.get("element_token"),
            }
        )
    return items


def parse_cua_account_menu_items(elements: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Parse `账号和设置` (`Account and settings`) `AXMenu` from a `cua-driver` element list.
    First `@` `AXMenuItem` is `active_account`; subsequent `@` `AXMenuItem`s in nested submenu
    give all signed-in accounts + tokens for switching.
    """
    if not find_element(elements, roles=("AXMenu",)):
        return {"active_account": None, "accounts": [], "switch_tokens": {}, "settings_token": None}
    active_email: Optional[str] = None
    accounts: List[str] = []
    switch_tokens: Dict[str, str] = {}
    settings_token: Optional[str] = None

    for el in elements:
        if el.get("role") != "AXMenuItem" or el.get("enabled") is False:
            continue
        _, lbl, desc, title = _el_texts(el)
        raw_t = (title or lbl or desc).strip()
        tok = str(el.get("element_token") or "")
        em = native_ax.extract_email_from_menu_title(raw_t)
        if em:
            if active_email is None:
                active_email = em
                if em not in accounts:
                    accounts.append(em)
            else:
                if em not in accounts:
                    accounts.append(em)
                if tok:
                    switch_tokens[em] = tok
            continue
        if raw_t in SETTINGS_MENU_TITLES or any(raw_t.lower() == s.lower() for s in SETTINGS_MENU_TITLES):
            if tok and not settings_token:
                settings_token = tok

    return {
        "active_account": active_email,
        "accounts": accounts,
        "switch_tokens": switch_tokens,
        "settings_token": settings_token,
    }


def find_deep_research_menu_item(elements: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Locate `AXMenuItem(title="Deep Research")` inside an opened Attach (`⌘U`) `AXMenu`."""
    if not find_element(elements, roles=("AXMenu",)):
        return None
    for el in elements:
        if el.get("role") != "AXMenuItem" or el.get("enabled") is False:
            continue
        _, lbl, desc, title = _el_texts(el)
        for raw in (title, lbl, desc):
            first = raw.splitlines()[0].strip() if raw else ""
            if first in DEEP_RESEARCH_MENU_TITLES or any(first.lower() == t.lower() for t in DEEP_RESEARCH_MENU_TITLES):
                return el
    return None


def find_model_selector_button(elements: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    btn = find_element(elements, roles=("AXButton",), ids=MODEL_SELECTOR_IDS)
    if btn:
        return btn
    for el in elements:
        if el.get("role") != "AXButton":
            continue
        _, lbl, desc, title = _el_texts(el)
        hlp = str(el.get("help") or "")
        joined = f"{lbl} {desc} {title}".lower()
        if "选择模型" in joined or "choose model" in joined or "⇧⌘]" in hlp or "下一个模型" in hlp or "next model" in hlp.lower():
            return el
    return None


def is_cua_deep_research_active(elements: Sequence[Dict[str, Any]]) -> bool:
    if find_element(elements, roles=("AXButton",), labels=REMOVE_TOOL_LABELS):
        return True
    ta = find_composer_element(elements)
    if not ta:
        return False
    _, lbl, desc, title = _el_texts(ta)
    ph = str(ta.get("placeholder") or "").strip()
    return any(x in DEEP_RESEARCH_PLACEHOLDERS for x in (lbl, desc, title, ph))


def detect_cua_composer_quota_banner(elements: Sequence[Dict[str, Any]]) -> Optional[str]:
    texts: List[str] = []
    for el in elements:
        role = el.get("role")
        if role not in ("AXStaticText", "AXButton"):
            continue
        eid, lbl, desc, title = _el_texts(el)
        if eid.startswith(SIDEBAR_CONV_PREFIX):
            continue
        for raw in (str(el.get("value") or ""), lbl, desc, title):
            if raw and raw.strip():
                texts.append(raw.strip())
    return native_ax.detect_composer_quota_banner(texts)


def extract_cua_popover_buttons(
    after_elements: Sequence[Dict[str, Any]],
    *,
    before_tokens: Optional[set[str]] = None,
) -> List[Dict[str, Any]]:
    """
    Extract button records belonging to an opened `AXPopover` in `cua-driver` flat elements list.
    Uses `depth` when available to stop cleanly at the popover subtree boundary (never bleeding
    into subsequent toolbar/composer controls), falling back to token/label filtering on synthetic
    snapshots without `depth`.
    """
    pop_indices = [idx for idx, el in enumerate(after_elements) if el.get("role") == "AXPopover"]
    if not pop_indices:
        return []
    pop_idx = pop_indices[-1]
    pop_el = after_elements[pop_idx]
    pop_depth = pop_el.get("depth")
    out: List[Dict[str, Any]] = []
    skip_until_depth: Optional[int] = None
    for el in after_elements[pop_idx + 1 :]:
        el_depth = el.get("depth")
        if pop_depth is not None and el_depth is not None:
            if el_depth <= pop_depth:
                break
            if skip_until_depth is not None:
                if el_depth <= skip_until_depth:
                    skip_until_depth = None
                else:
                    continue
            if el.get("role") == "AXPopover":
                skip_until_depth = el_depth
                continue
        if el.get("role") != "AXButton":
            continue
        tok = str(el.get("element_token") or "")
        if before_tokens and tok in before_tokens:
            continue
        eid, lbl, desc, title = _el_texts(el)
        if eid in (
            SIDEBAR_TOGGLE_IDS
            + TASK_MODE_IDS
            + ASK_MODE_IDS
            + SEND_BTN_IDS
            + STOP_BTN_IDS
            + MODEL_SELECTOR_IDS
            + COPY_RESPONSE_IDS
            + ARTIFACT_OPEN_IDS
        ) or eid.startswith(SIDEBAR_CONV_PREFIX):
            continue
        text_label = (desc or lbl or title).strip()
        if not text_label:
            continue
        if text_label in (
            NEW_CHAT_LABELS
            + FOLDER_BTN_LABELS
            + SEND_BTN_LABELS
            + STOP_BTN_LABELS
            + REMOVE_BTN_LABELS
            + ATTACH_BTN_LABELS
            + REMOVE_TOOL_LABELS
        ):
            continue
        out.append(
            {
                "label": text_label,
                "value": str(el.get("value") or "").strip(),
                "help": str(el.get("help") or "").strip(),
                "selected": bool(el.get("selected")),
                "enabled": el.get("enabled") is not False,
                "element_token": tok,
            }
        )
    return out


# ---------------------------------------------------------------------------
# Lock & Job ledger persistence
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def dispatch_lock(timeout_sec: float = 60.0):
    lock_path = _resolve_lock_file()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+")
    deadline = time.monotonic() + timeout_sec
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DelegateError(
                        f"Timed out waiting {timeout_sec}s for Gemini.app dispatch lock ({lock_path}).",
                        code="LOCK_TIMEOUT",
                    )
                time.sleep(0.25)
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        fh.close()


def _write_switch_lease(
    *,
    from_account: Optional[str],
    target_account: str,
    ttl_sec: float = SWITCH_LEASE_TTL_SEC,
    now_ts: Optional[float] = None,
) -> Path:
    """Write `switch.lease` atomically before triggering an app-restarting account switch."""
    lease_path = _resolve_switch_lease_file()
    ref_now = round(float(now_ts if now_ts is not None else time.time()), 3)
    payload = {
        "pid": os.getpid(),
        "from_account": from_account.strip().lower() if from_account else None,
        "target_account": target_account.strip().lower(),
        "started_at": ref_now,
        "expires_at": round(ref_now + float(ttl_sec), 3),
    }
    atomic_write_text(lease_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return lease_path


def _read_active_switch_lease(*, now_ts: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Return active unexpired `switch.lease` dict, lazily unlinking expired leases."""
    lease_path = _resolve_switch_lease_file()
    if not lease_path.exists():
        return None
    ref_now = float(now_ts if now_ts is not None else time.time())
    try:
        raw = json.loads(lease_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        exp = float(raw.get("expires_at") or 0.0)
        if exp <= ref_now:
            try:
                lease_path.unlink()
            except Exception:
                pass
            return None
        return raw
    except Exception:
        return None


def _clear_switch_lease() -> None:
    lease_path = _resolve_switch_lease_file()
    try:
        if lease_path.exists():
            lease_path.unlink()
    except Exception:
        pass


_CACHED_GEMINI_WINDOW: Optional[Tuple[int, int]] = None
_CACHED_GEMINI_WINDOW_LOCK = threading.Lock()


def _cache_gemini_window(pid: Optional[int], window_id: Optional[int]) -> None:
    try:
        p = int(pid or 0)
        w = int(window_id or 0)
    except Exception:
        return
    if p <= 0 or w <= 0:
        return
    global _CACHED_GEMINI_WINDOW
    with _CACHED_GEMINI_WINDOW_LOCK:
        _CACHED_GEMINI_WINDOW = (p, w)


def _clear_cached_gemini_window() -> None:
    global _CACHED_GEMINI_WINDOW
    with _CACHED_GEMINI_WINDOW_LOCK:
        _CACHED_GEMINI_WINDOW = None


def _get_cached_gemini_window(meta: Optional[Dict[str, Any]] = None) -> Optional[Tuple[int, int]]:
    if isinstance(meta, dict):
        try:
            mp = int(meta.get("gemini_pid") or meta.get("pid") or 0)
            mw = int(meta.get("window_id") or 0)
            if mp > 0 and mw > 0:
                return (mp, mw)
        except Exception:
            pass
    with _CACHED_GEMINI_WINDOW_LOCK:
        return _CACHED_GEMINI_WINDOW


def _find_gemini_window_waiting_lease(
    cua: CuaClient,
    *,
    timeout_sec: float = 25.0,
    poll_interval: float = 0.4,
) -> Tuple[int, int, Dict[str, Any]]:
    """
    Locate the Gemini.app main window while tolerating concurrent app-restarting account switches.
    If `switch.lease` is active during a transient `GEMINI_WINDOW_NOT_FOUND`, polls every
    `poll_interval` until the restarted Gemini.app window re-appears.
    """
    deadline = time.monotonic() + max(0.1, float(timeout_sec))
    saw_active_lease = _read_active_switch_lease() is not None
    while True:
        try:
            pid, wid, win_info = cua.find_gemini_window()
            _cache_gemini_window(pid, wid)
            return pid, wid, win_info
        except DelegateError as exc:
            if exc.code != "GEMINI_WINDOW_NOT_FOUND":
                raise
            _clear_cached_gemini_window()
            if _read_active_switch_lease() is not None:
                saw_active_lease = True
            if saw_active_lease and time.monotonic() < deadline:
                time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))
                continue
            raise


def _load_raw_in_flight_map() -> Dict[str, Dict[str, Any]]:
    inf_path = _resolve_in_flight_file()
    if not inf_path.exists():
        return {}
    try:
        raw = json.loads(inf_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        jobs = raw.get("jobs")
        if isinstance(jobs, dict):
            return {str(k): dict(v) for k, v in jobs.items() if k and isinstance(v, dict)}
    except Exception:
        return {}
    return {}


def _save_raw_in_flight_map(jobs_map: Dict[str, Dict[str, Any]]) -> Path:
    inf_path = _resolve_in_flight_file()
    payload = {
        "updated_at": round(time.time(), 3),
        "jobs": jobs_map,
    }
    atomic_write_text(inf_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return inf_path


class AppLeaseClient:
    """
    Optional pure-stdlib `socket.AF_UNIX` client for local App-Lease AutoQuit protection daemons.

    Socket resolution order:
      1. `GEMINI_DELEGATE_APP_LEASE_SOCKET`: if set to `'off'`/`'0'`/`'false'`/`'no'`, disabled;
         if set to a non-empty path, uses that path when it exists.
      2. Default `~/Library/Application Support/Aion/ipc/ai-protection.sock` when present.
      3. Missing socket / connection failure / malformed reply / `not_entitled` degrades 100% silently.

    Keeps authenticated per-`holderId` UNIX socket connections alive while a job is in flight inside
    this process (since the server router releases a holder's lease upon socket EOF), and cleanly
    issues `lease.end` before closing.
    """

    def __init__(
        self,
        socket_path: Optional[Union[str, Path]] = None,
        *,
        timeout_sec: float = APP_LEASE_SOCKET_TIMEOUT_SEC,
        app_key: str = GEMINI_APP_BUNDLE_ID,
        client_name: str = "gemini-app-delegate",
    ) -> None:
        self._explicit_socket_path = Path(socket_path).expanduser() if socket_path is not None else None
        self.timeout_sec = max(0.05, float(timeout_sec))
        self.app_key = app_key
        self.client_name = client_name
        self._lock = threading.Lock()
        self._connections: Dict[str, Tuple[socket.socket, Path, bytearray]] = {}

    @staticmethod
    def holder_id_for_job(job_id: str) -> str:
        return f"gemini-app-delegate:{job_id}"

    def resolve_socket_path(self) -> Optional[Path]:
        if self._explicit_socket_path is not None:
            return self._explicit_socket_path if self._explicit_socket_path.exists() else None
        raw_env = os.environ.get(APP_LEASE_SOCKET_ENV)
        if raw_env is not None:
            trimmed = raw_env.strip()
            if trimmed.lower() in ("", "0", "off", "false", "no", "none", "disable", "disabled"):
                return None
            cand = Path(trimmed).expanduser()
            return cand if cand.exists() else None
        default_sock = Path.home().joinpath(*APP_LEASE_DEFAULT_REL_PARTS)
        return default_sock if default_sock.exists() else None

    @staticmethod
    def _send_ndjson(sock: socket.socket, payload: Dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        sock.sendall(line)

    @staticmethod
    def _recv_ndjson(
        sock: socket.socket,
        rx_buf: Optional[bytearray] = None,
        *,
        max_bytes: int = 65536,
    ) -> Optional[Dict[str, Any]]:
        buf = rx_buf if rx_buf is not None else bytearray()
        while True:
            nl = buf.find(b"\n")
            if nl >= 0:
                line_bytes = bytes(buf[:nl])
                del buf[: nl + 1]
                raw_line = line_bytes.decode("utf-8", errors="replace").strip()
                if not raw_line:
                    continue
                obj = json.loads(raw_line)
                return obj if isinstance(obj, dict) else None
            if len(buf) >= max_bytes:
                return None
            chunk = sock.recv(min(4096, max_bytes - len(buf)))
            if not chunk:
                return None
            buf.extend(chunk)

    def _drop_conn_unlocked(self, holder_id: str) -> None:
        entry = self._connections.pop(holder_id, None)
        if entry is not None:
            try:
                entry[0].close()
            except Exception:
                pass

    def close_all(self) -> None:
        with self._lock:
            holders = list(self._connections.keys())
            for hid in holders:
                self._drop_conn_unlocked(hid)

    def _connect_unix_socket(self, sock_path: Path) -> socket.socket:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout_sec)
            sock.connect(str(sock_path))
            return sock
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise

    def _open_authenticated_unlocked(
        self, holder_id: str, sock_path: Path
    ) -> Optional[Tuple[socket.socket, bytearray]]:
        existing = self._connections.get(holder_id)
        if existing is not None:
            if existing[1] == sock_path:
                return existing[0], existing[2]
            self._drop_conn_unlocked(holder_id)
        sock: Optional[socket.socket] = None
        rx_buf = bytearray()
        try:
            sock = self._connect_unix_socket(sock_path)
            sock.settimeout(self.timeout_sec)
            hello = {
                "action": "session.hello",
                "protocolVersion": 1,
                "holderId": holder_id,
                "clientName": self.client_name,
                "pid": int(os.getpid()),
            }
            self._send_ndjson(sock, hello)
            ready = self._recv_ndjson(sock, rx_buf)
            if not isinstance(ready, dict) or ready.get("action") != "session.ready":
                try:
                    sock.close()
                except Exception:
                    pass
                return None
            self._connections[holder_id] = (sock, sock_path, rx_buf)
            return sock, rx_buf
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            return None

    def _request(
        self,
        action: str,
        job_id: str,
        *,
        lease_seconds: Optional[int] = None,
        close_after: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if not job_id or not hasattr(socket, "AF_UNIX"):
            return None
        try:
            sock_path = self.resolve_socket_path()
            if sock_path is None:
                if close_after:
                    with self._lock:
                        self._drop_conn_unlocked(self.holder_id_for_job(job_id))
                return None
            holder_id = self.holder_id_for_job(job_id)
            want_req_id = secrets.token_hex(8)
            envelope: Dict[str, Any] = {
                "action": action,
                "requestId": want_req_id,
                "holderId": holder_id,
                "appKey": self.app_key,
            }
            if lease_seconds is not None:
                envelope["leaseSeconds"] = int(lease_seconds)

            with self._lock:
                for attempt in range(2):
                    conn = self._open_authenticated_unlocked(holder_id, sock_path)
                    if conn is None:
                        return None
                    sock, rx_buf = conn
                    try:
                        sock.settimeout(self.timeout_sec)
                        self._send_ndjson(sock, envelope)
                        resp: Optional[Dict[str, Any]] = None
                        pending_close_ack_ids: set[str] = set()
                        for _ in range(6):
                            frame = self._recv_ndjson(sock, rx_buf)
                            if frame is None:
                                break
                            # Drain optional inbound close-check request cleanly even when pipelined with our reply
                            if frame.get("action") == "lease.can_close.request":
                                cc_req_id = str(frame.get("requestId") or "")
                                if cc_req_id and not close_after:
                                    self._send_ndjson(
                                        sock,
                                        {
                                            "action": "lease.can_close.reply",
                                            "requestId": cc_req_id,
                                            "holderId": holder_id,
                                            "appKey": self.app_key,
                                            "result": "extend_lease",
                                            "leaseSeconds": int(lease_seconds or APP_LEASE_DEFAULT_SECONDS),
                                        },
                                    )
                                    pending_close_ack_ids.add(cc_req_id)
                                continue
                            frame_req_id = str(frame.get("requestId") or "")
                            if frame_req_id and frame_req_id in pending_close_ack_ids:
                                pending_close_ack_ids.discard(frame_req_id)
                                if resp is not None:
                                    break
                                continue
                            if not frame_req_id or frame_req_id == want_req_id:
                                resp = frame
                                if not pending_close_ack_ids:
                                    break
                                continue
                            resp = frame
                            break
                        if resp is None:
                            self._drop_conn_unlocked(holder_id)
                            if attempt == 0:
                                continue
                            return None
                        if close_after or resp.get("code") != "accepted":
                            self._drop_conn_unlocked(holder_id)
                        return resp
                    except Exception:
                        self._drop_conn_unlocked(holder_id)
                        if attempt == 0:
                            continue
                        return None
        except Exception:
            return None
        return None

    def begin_lease(
        self,
        job_id: str,
        *,
        lease_seconds: int = APP_LEASE_DEFAULT_SECONDS,
    ) -> Optional[Dict[str, Any]]:
        return self._request("lease.begin", job_id, lease_seconds=int(lease_seconds), close_after=False)

    def renew_lease(
        self,
        job_id: str,
        *,
        lease_seconds: int = APP_LEASE_DEFAULT_SECONDS,
    ) -> Optional[Dict[str, Any]]:
        return self._request("lease.renew", job_id, lease_seconds=int(lease_seconds), close_after=False)

    def end_lease(self, job_id: str) -> Optional[Dict[str, Any]]:
        return self._request("lease.end", job_id, lease_seconds=None, close_after=True)


_APP_LEASE_CLIENT = AppLeaseClient()
atexit.register(_APP_LEASE_CLIENT.close_all)


def _load_active_in_flight_jobs(
    *,
    account: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """
    Load active in-flight jobs from `in_flight.json`, lazily pruning entries whose
    `result_file` already contains `sentinel` or whose age exceeds `IN_FLIGHT_STALE_SEC` (7200s).
    """
    jobs_map = _load_raw_in_flight_map()
    if not jobs_map:
        return []
    ref_now = float(now_ts if now_ts is not None else time.time())
    kept: Dict[str, Dict[str, Any]] = {}
    pruned_ids: List[str] = []
    dirty = False

    for jid, rec in jobs_map.items():
        started_at = float(rec.get("started_at") or 0.0)
        if started_at > 0 and (ref_now - started_at) > IN_FLIGHT_STALE_SEC:
            dirty = True
            pruned_ids.append(jid)
            continue
        res_raw = rec.get("result_file")
        sentinel = str(rec.get("sentinel") or "")
        if res_raw and sentinel:
            res_path = Path(str(res_raw))
            try:
                if res_path.is_file():
                    txt = res_path.read_text(encoding="utf-8", errors="replace")
                    if sentinel in txt:
                        dirty = True
                        pruned_ids.append(jid)
                        continue
            except Exception:
                pass
        kept[jid] = rec

    if dirty:
        _save_raw_in_flight_map(kept)
        for p_jid in pruned_ids:
            _APP_LEASE_CLIENT.end_lease(p_jid)
        if kept:
            next_jid = next(iter(kept.keys()))
            _APP_LEASE_CLIENT.begin_lease(next_jid, lease_seconds=APP_LEASE_DEFAULT_SECONDS)

    norm_acct = account.strip().lower() if account else None
    out: List[Dict[str, Any]] = []
    for rec in kept.values():
        rec_acct = str(rec.get("account") or "").strip().lower() or None
        if norm_acct is not None and rec_acct is not None and rec_acct != norm_acct:
            continue
        out.append(rec)
    out.sort(key=lambda r: float(r.get("started_at") or 0.0))
    return out


def _register_in_flight_job(
    *,
    job_id: str,
    account: Optional[str],
    mode: str,
    caller: str,
    workdir: str,
    result_file: str,
    sentinel: str,
    title: Optional[str] = None,
    started_at: Optional[float] = None,
) -> Dict[str, Any]:
    """Atomically register a newly dispatched job in shared `in_flight.json` and acquire optional App-Lease."""
    # Trigger lazy pruning first
    _load_active_in_flight_jobs()
    jobs_map = _load_raw_in_flight_map()
    rec: Dict[str, Any] = {
        "job_id": job_id,
        "account": account.strip().lower() if account else None,
        "mode": mode,
        "caller": caller,
        "workdir": workdir,
        "result_file": result_file,
        "sentinel": sentinel,
        "started_at": round(float(started_at if started_at is not None else time.time()), 3),
    }
    if title:
        rec["title"] = title
    jobs_map[job_id] = rec
    _save_raw_in_flight_map(jobs_map)
    _APP_LEASE_CLIENT.begin_lease(job_id, lease_seconds=APP_LEASE_DEFAULT_SECONDS)
    return rec


def _prune_in_flight_job(job_id: str) -> bool:
    """Remove `job_id` from shared `in_flight.json` upon completion or timeout and hand off or release App-Lease."""
    _APP_LEASE_CLIENT.end_lease(job_id)
    inf_path = _resolve_in_flight_file()
    if not inf_path.exists():
        return False
    jobs_map = _load_raw_in_flight_map()
    if job_id not in jobs_map:
        return False
    jobs_map.pop(job_id, None)
    _save_raw_in_flight_map(jobs_map)
    if jobs_map:
        next_jid = next(iter(jobs_map.keys()))
        _APP_LEASE_CLIENT.begin_lease(next_jid, lease_seconds=APP_LEASE_DEFAULT_SECONDS)
    return True


def save_job(meta: Dict[str, Any]) -> Path:
    jobs_dir = _resolve_jobs_dir()
    jobs_dir.mkdir(parents=True, exist_ok=True)
    path = jobs_dir / f"{meta['job_id']}.json"
    atomic_write_text(path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    return path


def load_job(job_id: str) -> Dict[str, Any]:
    path = _resolve_jobs_dir() / f"{job_id}.json"
    if not path.exists():
        raise DelegateError(f"Unknown job_id: {job_id}", code="JOB_NOT_FOUND")
    return json.loads(path.read_text(encoding="utf-8"))


def list_all_jobs(limit: int = 20) -> List[Dict[str, Any]]:
    jobs_dir = _resolve_jobs_dir()
    if not jobs_dir.exists():
        return []
    files = sorted(jobs_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    out: List[Dict[str, Any]] = []
    for p in files[:limit]:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# Core UI operations (run under short-lived dispatch_lock)
# ---------------------------------------------------------------------------


def _folder_chip_label(el: Optional[Dict[str, Any]]) -> str:
    if not el:
        return ""
    for k in ("label", "description", "title"):
        val = str(el.get(k) or "").strip()
        if val:
            return val
    return ""


def _make_native_session(
    pid: int,
    *,
    window_id: Optional[int] = None,
) -> native_ax.NativeGeminiSession:
    return native_ax.NativeGeminiSession(
        pid,
        window_id=window_id,
        sidebar_toggle_ids=SIDEBAR_TOGGLE_IDS,
        sidebar_toggle_labels=SIDEBAR_TOGGLE_LABELS,
        new_chat_labels=NEW_CHAT_LABELS,
        task_mode_ids=TASK_MODE_IDS,
        task_mode_labels=TASK_MODE_LABELS,
        ask_mode_ids=ASK_MODE_IDS,
        ask_mode_labels=ASK_MODE_LABELS,
        folder_btn_labels=FOLDER_BTN_LABELS,
        send_btn_ids=SEND_BTN_IDS,
        send_btn_labels=SEND_BTN_LABELS,
        stop_btn_ids=STOP_BTN_IDS,
        stop_btn_labels=STOP_BTN_LABELS,
        remove_btn_labels=REMOVE_BTN_LABELS,
    )


def _open_native_session(pid: int, window_id: Optional[int] = None) -> native_ax.NativeGeminiSession:
    """Open `_make_native_session` forwarding `window_id` while staying backwards-compatible with 1-arg test mocks."""
    if window_id is not None and int(window_id) > 0:
        try:
            return _make_native_session(pid, window_id=int(window_id))
        except TypeError:
            return _make_native_session(pid)
    return _make_native_session(pid)


def _map_native_runtime_error(exc: RuntimeError, *, requested_model: Optional[str] = None) -> DelegateError:
    raw = str(exc)
    if isinstance(exc, native_ax.ScreenLockedError) or raw == "SCREEN_LOCKED" or raw.startswith("SCREEN_LOCKED:"):
        return build_screen_locked_error(native_ax.get_screen_lock_state())
    if raw == "TASK_MODE_UPGRADE_REQUIRED":
        return DelegateError(
            "Current Gemini.app account is on the Free tier ('Upgrade to assign tasks'). "
            "Switch to a Pro / Ultra / Plus account or use --mode ask.",
            code="QUOTA_EXHAUSTED",
            details={"reason": "free_tier_task_mode_upgrade_required"},
        )
    if raw == "TASK_MODE_BTN_MISSING":
        return DelegateError(
            "Could not find Task Mode button ('任务' / 'Task') on the new conversation screen. "
            "Verify your Google account & region support Gemini Mac app Task Mode.",
            code="TASK_MODE_BTN_MISSING",
        )
    if raw == "ASK_MODE_BTN_MISSING":
        return DelegateError(
            "Could not find Ask Mode button ('对话' / 'Ask' / 'Chat') on the new conversation screen.",
            code="ASK_MODE_BTN_MISSING",
        )
    if raw == "FOLDER_BTN_MISSING":
        return DelegateError(
            "Switched to Task Mode, but the Connected Folders button ('文件夹' / 'Folders') did not appear.",
            code="FOLDER_BTN_MISSING",
        )
    if raw == "FOLDER_CHIP_MISSING":
        return DelegateError("Lost folder chip button while attaching folder.", code="FOLDER_CHIP_MISSING")
    if raw == "FOLDER_MENU_EMPTY":
        return DelegateError(
            "Could not read Connected Folders menu items from Gemini.app. "
            "If Gemini.app is on another macOS Space, retry with --reuse-conversation <cid|auto> "
            "to continue an idle thread already mounted with this folder, or move Gemini.app to the current Space.",
            code="FOLDER_MENU_EMPTY",
        )
    if raw.startswith("CONVERSATION_NOT_FOUND:"):
        cid = raw.split(":", 1)[1]
        return DelegateError(
            f"Sidebar conversation '{cid}' was not found in Gemini.app.",
            code="CONVERSATION_NOT_FOUND",
            details={"conversation_id": cid},
        )
    if raw.startswith("CONVERSATION_BUSY:"):
        cid = raw.split(":", 1)[1]
        return DelegateError(
            f"Conversation '{cid}' is currently in progress. Wait for it to finish before reusing it.",
            code="CONVERSATION_BUSY",
            details={"conversation_id": cid},
        )
    if raw.startswith("CONVERSATION_NEEDS_ATTENTION:"):
        cid = raw.split(":", 1)[1]
        return DelegateError(
            f"Conversation '{cid}' is currently paused waiting for user/agent attention. "
            "Handle it with `gemini-app-delegate respond <job_id> --action continue|stop` before reusing it.",
            code="CONVERSATION_NEEDS_ATTENTION",
            details={"conversation_id": cid},
        )
    if raw.startswith("ATTENTION_BUTTON_NOT_FOUND:"):
        parts = raw.split(":", 2)
        req_btn = parts[1] if len(parts) > 1 else ""
        avail = parts[2] if len(parts) > 2 else ""
        return DelegateError(
            f"Could not find an enabled attention prompt button matching '{req_btn}' "
            f"(available: {avail or 'none'}).",
            code="ATTENTION_BUTTON_NOT_FOUND",
            details={"requested": req_btn, "available": avail},
        )
    if raw.startswith("ATTENTION_BUTTON_CLICK_FAILED:"):
        rc = raw.split(":", 1)[1]
        return DelegateError(
            f"Failed to press attention prompt button via AXPress (rc={rc}).",
            code="ATTENTION_BUTTON_CLICK_FAILED",
            details={"ax_error": rc},
        )
    if raw.startswith("REUSE_FOLDER_NOT_MOUNTED:"):
        cid = raw.split(":", 1)[1]
        return DelegateError(
            f"Conversation '{cid}' does not have a Connected Folder chip mounted. "
            "Refusing to reuse it for Task Mode.",
            code="REUSE_FOLDER_NOT_MOUNTED",
            details={"conversation_id": cid},
        )
    if raw.startswith("REUSE_FOLDER_MISMATCH:"):
        parts = raw.split(":", 2)
        cid = parts[1] if len(parts) > 1 else ""
        reason = parts[2] if len(parts) > 2 else ""
        return DelegateError(
            f"Conversation '{cid}' has a different Connected Folder mounted ({reason}). "
            "Refusing to send this task into the wrong project.",
            code="REUSE_FOLDER_MISMATCH",
            details={"conversation_id": cid, "reason": reason},
        )
    if raw.startswith("REUSE_TITLE_PROJECT_MISMATCH:"):
        parts = raw.split(":", 3)
        cid = parts[1] if len(parts) > 1 else ""
        conflict = parts[2] if len(parts) > 2 else ""
        win_title = parts[3] if len(parts) > 3 else ""
        return DelegateError(
            f"Conversation '{cid}' appears to belong to another project ('{conflict}' in '{win_title}'). "
            "Refusing to reuse it.",
            code="REUSE_TITLE_PROJECT_MISMATCH",
            details={"conversation_id": cid, "conflicting_project": conflict, "title": win_title},
        )
    if raw == "ATTACH_BTN_MISSING":
        return DelegateError("Could not find Attach ('附加' / 'Attach', ⌘U) button.", code="ATTACH_BTN_MISSING")
    if raw == "DEEP_RESEARCH_TOOL_MISSING":
        return DelegateError(
            "Could not activate Deep Research tool from Attach -> More tools -> Deep Research.",
            code="DEEP_RESEARCH_TOOL_MISSING",
        )
    if raw in ("ACCOUNT_MENU_BTN_MISSING", "ACCOUNT_MENU_EMPTY"):
        return DelegateError(
            "Could not open '账号和设置' ('Account and settings') menu in Gemini.app sidebar.",
            code=raw,
        )
    if raw.startswith("ACCOUNT_NOT_FOUND:"):
        avail_str = raw.split(":", 1)[1]
        avail = [x for x in avail_str.split(",") if x]
        return DelegateError(
            f"Target account is not signed in to Gemini.app. Signed-in accounts: {', '.join(avail) or 'none'}.",
            code="ACCOUNT_NOT_FOUND",
            details={"available_accounts": avail},
        )
    if raw in (
        "SETTINGS_MENU_ITEM_MISSING",
        "SETTINGS_WINDOW_MISSING",
        "SETTINGS_OUTLINE_MISSING",
        "USAGE_LIMITS_ROW_MISSING",
    ):
        return DelegateError(
            f"Could not navigate Settings -> Usage limits ('用量限额') in Gemini.app ({raw}).",
            code=raw,
        )
    if raw in ("MODEL_SELECTOR_MISSING", "MODEL_POPOVER_MISSING"):
        return DelegateError(
            "Could not open model selector ('tab_stop_model_selector') popover in Gemini.app.",
            code=raw,
        )
    if raw.startswith("MODEL_NOT_AVAILABLE:"):
        avail_str = raw.split(":", 1)[1]
        avail = [x for x in avail_str.split(",") if x]
        return DelegateError(
            f"Requested model '{requested_model or ''}' is not available in this mode. "
            f"Available models: {', '.join(avail) or 'none'}.",
            code="MODEL_NOT_AVAILABLE",
            details={"requested_model": requested_model, "available_models": avail},
        )
    if raw.startswith("MODEL_QUOTA_EXHAUSTED:"):
        parts = raw.split(":", 2)
        m_key = parts[1] if len(parts) > 1 else (requested_model or "")
        m_detail = parts[2] if len(parts) > 2 else ""
        return DelegateError(
            f"Model '{m_key}' has reached its usage limit or was rejected by Gemini.app ({m_detail}). "
            "Blocking silent downgrade to a weaker model.",
            code="MODEL_QUOTA_EXHAUSTED",
            details={"requested_model": requested_model or m_key, "model": m_key, "reason": m_detail},
        )
    if raw in ("THINKING_LEVEL_UNSUPPORTED", "THINKING_POPOVER_MISSING"):
        return DelegateError(
            "Thinking level selection is not supported for the current mode or model in Gemini.app.",
            code="THINKING_LEVEL_UNSUPPORTED",
        )
    if raw.startswith("FOLDER_PATH_NOT_FOUND:"):
        p_str = raw.split(":", 1)[1]
        return DelegateError(
            f"Folder path does not exist: {p_str}",
            code="FOLDER_PATH_NOT_FOUND",
            details={"target_path": p_str},
        )
    if raw.startswith("FOLDER_PATH_NOT_DIR:"):
        p_str = raw.split(":", 1)[1]
        return DelegateError(
            f"Target path is not a directory: {p_str}",
            code="FOLDER_PATH_NOT_DIR",
            details={"target_path": p_str},
        )
    if raw.startswith("ROOT_MOUNT_REFUSED:"):
        p_str = raw.split(":", 1)[1] or "/"
        return DelegateError(
            "Refusing to authorize filesystem root '/'. Choose a narrower project or workspace folder.",
            code="ROOT_MOUNT_REFUSED",
            details={"target_path": p_str},
        )
    if raw.startswith("HOME_MOUNT_REFUSED:"):
        p_str = raw.split(":", 1)[1]
        return DelegateError(
            f"Refusing to authorize entire home directory '{p_str}' by default. "
            "Authorize a narrower subdirectory (e.g. ~/dev or ~/Documents) or pass --allow-home explicitly.",
            code="HOME_MOUNT_REFUSED",
            details={"target_path": p_str},
        )
    if raw.startswith("FOLDER_HIDDEN_IN_OPEN_PANEL:"):
        parts = raw.split(":", 2)
        seg = parts[1] if len(parts) > 1 else ""
        p_str = parts[2] if len(parts) > 2 else ""
        return DelegateError(
            f"Hidden directory segment '{seg}' in '{p_str}' is not visible in NSOpenPanel ListView. "
            "Authorize its visible parent folder instead.",
            code="FOLDER_HIDDEN_IN_OPEN_PANEL",
            details={"segment": seg, "target_path": p_str},
        )
    if raw.startswith("FOLDER_AUTHORIZE_UNVERIFIED:"):
        p_str = raw.split(":", 1)[1]
        return DelegateError(
            f"Confirmed NSOpenPanel for '{p_str}', but it did not appear in Gemini.app Connected Folders.",
            code="FOLDER_AUTHORIZE_UNVERIFIED",
            details={"target_path": p_str},
        )
    if raw.startswith("FOLDER_NOT_ALLOWED_BY_GEMINI:"):
        p_str = raw.split(":", 1)[1]
        return DelegateError(
            f"Gemini.app refused access to folder '{p_str}' (restricted or unsupported location).",
            code="FOLDER_NOT_ALLOWED_BY_GEMINI",
            details={"target_path": p_str},
        )
    if raw.startswith("FOLDER_AUTHORIZE_PATH_MISMATCH:"):
        p_str = raw.split(":", 1)[1]
        return DelegateError(
            f"Gemini.app folder consent dialog displayed a different folder than requested ('{p_str}'). Cancelled for safety.",
            code="FOLDER_AUTHORIZE_PATH_MISMATCH",
            details={"target_path": p_str},
        )
    if raw.startswith("FOLDER_ALLOW_PRESS_FAILED:") or raw.startswith("FOLDER_ALLOW_SHEET_STUCK:"):
        code_part, detail_part = raw.split(":", 1)
        return DelegateError(
            f"Failed to confirm Gemini.app folder access consent dialog ({raw}).",
            code=code_part,
            details={"detail": detail_part},
        )
    if raw == "ADD_FOLDER_MENU_ITEM_MISSING":
        return DelegateError(
            "Could not find 'Add new folder...' ('添加新文件夹…') item in Connected Folders menu.",
            code="ADD_FOLDER_MENU_ITEM_MISSING",
        )
    if raw.startswith("OPEN_PANEL_"):
        op_code = raw.split(":", 1)[0]
        op_detail = raw.split(":", 1)[1] if ":" in raw else ""
        return DelegateError(
            f"NSOpenPanel pure-AX folder navigation failed ({raw}).",
            code=op_code,
            details={"detail": op_detail} if op_detail else {},
        )
    if raw.startswith("EXTRA_FOLDER_MISSING:"):
        return DelegateError(
            f"Extra folder disappeared from menu: {raw.split(':', 1)[1]}",
            code="EXTRA_FOLDER_MISSING",
        )
    if raw.startswith("FOLDER_MOUNT_UNVERIFIED:") or raw.startswith("EXTRA_FOLDER_MOUNT_UNVERIFIED:"):
        return DelegateError(
            f"Clicked Connected Folder item, but Gemini.app did not attach it: {raw.split(':', 1)[1]}",
            code="FOLDER_MOUNT_UNVERIFIED",
        )
    if raw == "TEXTAREA_MISSING":
        return DelegateError("Could not find composer AXTextArea input box.", code="TEXTAREA_MISSING")
    if raw == "SEND_BTN_MISSING":
        return DelegateError("Inserted prompt, but submit button did not appear.", code="SEND_BTN_MISSING")
    return DelegateError(f"Native Accessibility dispatch failed: {raw}", code="NATIVE_AX_FAILED")


def _can_use_native_ax(win_info: Dict[str, Any]) -> bool:
    """Use the pure-Python ctypes Async-AX fast path whenever the window is on the current Space and trusted."""
    if win_info.get("on_current_space") is False:
        return False
    return native_ax.is_trusted()


def _dismiss_open_menu_if_any(
    cua: CuaClient,
    pid: int,
    window_id: int,
    *,
    existing_elements: Optional[List[Dict[str, Any]]] = None,
) -> None:
    try:
        if existing_elements is not None:
            menu = find_element(existing_elements, roles=("AXMenu",))
            if not menu:
                cua.cleanup_pending_menu_clicks(timeout=0.1)
                return
        else:
            state = cua.get_elements(
                pid,
                window_id,
                max_depth=10,
                max_elements=MENU_READ_MAX_ELEMENTS,
                timeout_ms=3000,
            )
            menu = find_element(state["elements"], roles=("AXMenu",))
        if menu:
            cua.click_token(
                pid,
                window_id,
                menu["element_token"],
                action="AXCancel",
                allow_ax_25204=True,
                post_action_wait="none",
            )
            time.sleep(0.15)
        cua.cleanup_pending_menu_clicks(timeout=0.2)
    except Exception:
        pass


def _dismiss_open_popover_if_any(
    cua: CuaClient,
    pid: int,
    window_id: int,
    *,
    existing_elements: Optional[List[Dict[str, Any]]] = None,
) -> None:
    try:
        els = (
            existing_elements
            if existing_elements is not None
            else cua.get_elements(pid, window_id, max_depth=16, max_elements=500, timeout_ms=3000)["elements"]
        )
        pops = [e for e in els if e.get("role") == "AXPopover"]
        if not pops:
            return
        for pop in reversed(pops):
            cua.click_token(pid, window_id, pop["element_token"], action="AXCancel", post_action_wait="none")
        time.sleep(0.12)
        els2 = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=3000)["elements"]
        if any(e.get("role") == "AXPopover" for e in els2):
            msel = find_model_selector_button(els2)
            if msel:
                cua.click_token(pid, window_id, msel["element_token"], post_action_wait="none")
                time.sleep(0.12)
    except Exception:
        pass


def _cua_list_sidebar_conversations(elements: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    for el in elements:
        if el.get("role") != "AXButton":
            continue
        eid, lbl, desc, title = _el_texts(el)
        if not eid.startswith(SIDEBAR_CONV_PREFIX):
            continue
        conv_id = eid[len(SIDEBAR_CONV_PREFIX) :].strip()
        if not conv_id or conv_id in seen_ids:
            continue
        seen_ids.add(conv_id)
        text = desc or lbl or title
        rows.append(
            {
                "conversation_id": conv_id,
                "identifier": eid,
                "description": text,
                "selected": bool(el.get("selected")),
                "in_progress": native_ax.text_has_in_progress(text),
                "ready": native_ax.text_has_ready(text),
                "needs_attention": native_ax.text_has_needs_attention(text),
                "element_token": el.get("element_token"),
            }
        )
    return rows


def _raise_if_concurrency_limit_reached(
    sidebar_rows: Sequence[Dict[str, Any]],
    *,
    max_concurrent: int,
    account: Optional[str],
    mode: str,
    stage: str = "preflight",
) -> None:
    if max_concurrent <= 0:
        return
    active = [r for r in sidebar_rows if r.get("in_progress")]
    if len(active) < max_concurrent:
        return
    if stage == "submit_btn_hidden_or_disabled":
        reason = (
            "Submit stayed hidden/disabled while in-progress conversations met the configured "
            "concurrency guard (Google Gemini Tasks allows up to 15 concurrent running tasks across plans)."
        )
    else:
        reason = (
            "Refusing to fill the composer because the configured concurrency guard was reached "
            "(Google Gemini Tasks allows up to 15 concurrent running tasks across plans)."
        )
    raise DelegateError(
        f"Gemini.app already has {len(active)} in-progress conversation(s) "
        f"(limit: {max_concurrent}). {reason} Wait for an active task "
        "to finish, adjust accounts.json max_concurrent_tasks / GEMINI_DELEGATE_MAX_CONCURRENT, "
        "or pass --max-concurrent 0 to bypass this preflight.",
        code="CONCURRENCY_LIMIT_REACHED",
        details={
            "active_count": len(active),
            "max_concurrent": max_concurrent,
            "active_conversations": [
                {
                    "conversation_id": str(r.get("conversation_id") or ""),
                    "description": str(r.get("description") or ""),
                }
                for r in active
            ],
            "account": account,
            "mode": mode,
            "stage": stage,
        },
    )


def _enrich_folders_from_job_history(
    authorized_folders: Sequence[Dict[str, str]],
    recent_jobs: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    target_workdir: Optional[Path] = None,
) -> List[Dict[str, str]]:
    """
    Merge verified `mounted_folders` from recent job history (plus disjoint historical `workdir`s
    for sibling-project title conflict detection) into `authorized_folders` without allowing
    unmounted ancestor `workdir`s to masquerade as mounted Connected Folders.
    """
    merged: List[Dict[str, str]] = []
    seen_resolved: set[str] = set()
    resolved_target = target_workdir.resolve() if target_workdir is not None else None

    for item in authorized_folders or ():
        raw_p = str(item.get("resolved_path") or item.get("path") or "").strip()
        if not raw_p:
            continue
        try:
            fp = Path(os.path.expanduser(raw_p)).resolve()
        except Exception:
            continue
        key = str(fp)
        if key in seen_resolved:
            continue
        seen_resolved.add(key)
        merged.append(
            {
                "name": str(item.get("name") or fp.name).strip() or fp.name,
                "path": str(item.get("path") or raw_p),
                "resolved_path": key,
            }
        )

    jobs_iter = recent_jobs if recent_jobs is not None else list_all_jobs(limit=REUSE_HISTORY_SCAN_LIMIT)
    for job in jobs_iter:
        if not isinstance(job, dict):
            continue
        for mf in job.get("mounted_folders") or ():
            if not isinstance(mf, dict):
                continue
            raw_mp = str(mf.get("resolved_path") or mf.get("path") or "").strip()
            if not raw_mp:
                continue
            try:
                mfp = Path(os.path.expanduser(raw_mp)).resolve()
            except Exception:
                continue
            mkey = str(mfp)
            if mkey in seen_resolved:
                continue
            seen_resolved.add(mkey)
            merged.append(
                {
                    "name": str(mf.get("name") or mfp.name).strip() or mfp.name,
                    "path": str(mf.get("path") or raw_mp),
                    "resolved_path": mkey,
                }
            )

        if resolved_target is not None:
            raw_jwd = str(job.get("workdir") or "").strip()
            if raw_jwd:
                try:
                    jwd = Path(os.path.expanduser(raw_jwd)).resolve()
                except Exception:
                    jwd = None
                if jwd is not None:
                    is_related = is_subpath(resolved_target, jwd) or is_subpath(jwd, resolved_target)
                    jkey = str(jwd)
                    if not is_related and jkey not in seen_resolved:
                        seen_resolved.add(jkey)
                        merged.append(
                            {
                                "name": jwd.name,
                                "path": jkey,
                                "resolved_path": jkey,
                            }
                        )

    return merged


def _find_reuse_candidates(
    target_workdir: Optional[Path],
    sidebar_rows: Sequence[Dict[str, Any]],
    authorized_folders: Sequence[Dict[str, str]] = (),
) -> List[str]:
    """
    Return ordered, deduplicated idle `conversation_id` candidates mounted with or covering `target_workdir`:
      1. Recent idle task jobs (up to `REUSE_HISTORY_SCAN_LIMIT=80`) with exact `job_workdir == resolved_wd`.
      2. Recent idle task jobs whose recorded `mounted_folders` already cover `resolved_wd`, sorted
         strictly narrowest-first (`max(len(mf_path.parts))` descending, then same-lineage `workdir`, then recency).
      3. Idle sidebar rows whose description mentions `target_workdir.name`.
    All tiers strictly enforce `detect_conflicting_project_in_title` anti-cross-contamination.
    """
    if target_workdir is None:
        return []
    resolved_wd = target_workdir.resolve()
    home_resolved = Path.home().resolve()
    idle_by_id: Dict[str, Dict[str, Any]] = {}
    for r in sidebar_rows:
        cid = native_ax.normalize_conversation_id(str(r.get("conversation_id") or ""))
        if cid and not r.get("in_progress") and not r.get("needs_attention"):
            idle_by_id[cid] = dict(r)
    if not idle_by_id:
        return []

    recent_jobs = list_all_jobs(limit=REUSE_HISTORY_SCAN_LIMIT)
    conflict_folders = _enrich_folders_from_job_history(
        authorized_folders,
        recent_jobs,
        target_workdir=resolved_wd,
    )

    exact_candidates: List[str] = []
    seen_exact: set[str] = set()
    mounted_matches: List[Tuple[int, int, int, str]] = []
    seen_mounted: set[str] = set()

    for idx, job in enumerate(recent_jobs):
        if str(job.get("mode") or "task") != "task":
            continue
        raw_cid = str(job.get("conversation_id") or "").strip()
        if not raw_cid:
            continue
        cid = native_ax.normalize_conversation_id(raw_cid)
        if cid not in idle_by_id:
            continue

        row_desc = str(idle_by_id[cid].get("description") or "")
        job_title = str(job.get("title") or "")
        if native_ax.detect_conflicting_project_in_title(row_desc, resolved_wd, conflict_folders):
            continue
        if job_title and native_ax.detect_conflicting_project_in_title(job_title, resolved_wd, conflict_folders):
            continue

        job_wd: Optional[Path] = None
        job_wd_raw = str(job.get("workdir") or "").strip()
        if job_wd_raw:
            try:
                job_wd = Path(os.path.expanduser(job_wd_raw)).resolve()
            except Exception:
                job_wd = None

        if job_wd is not None and job_wd == resolved_wd:
            if cid not in seen_exact:
                seen_exact.add(cid)
                exact_candidates.append(cid)
            continue

        if cid in seen_exact or cid in seen_mounted:
            continue

        best_depth = -1
        for mf in job.get("mounted_folders") or ():
            if not isinstance(mf, dict):
                continue
            raw_mp = str(mf.get("resolved_path") or mf.get("path") or "").strip()
            if not raw_mp:
                continue
            try:
                mf_path = Path(os.path.expanduser(raw_mp)).resolve()
            except Exception:
                continue
            if mf_path == home_resolved and resolved_wd != home_resolved:
                continue
            if is_subpath(resolved_wd, mf_path):
                best_depth = max(best_depth, len(mf_path.parts))

        if best_depth >= 0:
            same_lineage = (
                1
                if (job_wd is not None and (is_subpath(resolved_wd, job_wd) or is_subpath(job_wd, resolved_wd)))
                else 0
            )
            seen_mounted.add(cid)
            mounted_matches.append((-best_depth, -same_lineage, idx, cid))

    candidates: List[str] = list(exact_candidates)
    seen: set[str] = set(exact_candidates)

    mounted_matches.sort()
    for _, _, _, cid in mounted_matches:
        if cid not in seen:
            seen.add(cid)
            candidates.append(cid)

    # 3. Idle sidebar rows mentioning target_workdir.name (no conflicting project name)
    wd_name = resolved_wd.name
    if wd_name and wd_name.lower() not in native_ax._GENERIC_PROJECT_NAMES:
        for cid, row in idle_by_id.items():
            if cid in seen:
                continue
            desc = str(row.get("description") or "")
            if not native_ax._text_mentions_name(desc, wd_name):
                continue
            if native_ax.detect_conflicting_project_in_title(desc, resolved_wd, conflict_folders):
                continue
            seen.add(cid)
            candidates.append(cid)

    return candidates


def _build_reused_mounted_folders(
    chip_label: str,
    chip_help: str,
    target_workdir: Optional[Path],
    authorized_folders: Sequence[Dict[str, str]] = (),
) -> List[Dict[str, str]]:
    if target_workdir is None:
        return []
    lbl = native_ax._strip_bidi_isolates((chip_label or chip_help).strip())
    if authorized_folders:
        for item in authorized_folders:
            raw_path = str(item.get("resolved_path") or item.get("path") or "").strip()
            if not raw_path:
                continue
            fp = Path(os.path.expanduser(raw_path)).resolve()
            item_name = str(item.get("name") or fp.name).strip()
            if lbl and lbl.lower() in (item_name.lower(), fp.name.lower(), raw_path.lower(), str(fp).lower()):
                return [
                    {
                        "name": item_name or fp.name,
                        "path": str(item.get("path") or raw_path),
                        "resolved_path": str(fp),
                    }
                ]
    resolved_wd = target_workdir.resolve()
    return [
        {
            "name": lbl or resolved_wd.name,
            "path": str(resolved_wd),
            "resolved_path": str(resolved_wd),
        }
    ]


def _cua_verify_and_select_reused_conversation(
    cua: CuaClient,
    pid: int,
    window_id: int,
    conversation_id: str,
    *,
    mode: str = "task",
    target_workdir: Optional[Path] = None,
    authorized_folders: Sequence[Dict[str, str]] = (),
    settle_timeout_sec: float = 1.5,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], bool]:
    """
    CUA-driver mirror of `NativeGeminiSession.verify_reused_conversation(...)`.
    Returns `(reuse_info, elements_after_select, we_opened_sidebar)`.
    """
    conv_id = native_ax.normalize_conversation_id(conversation_id)
    if not conv_id:
        raise DelegateError("Conversation ID is empty.", code="CONVERSATION_NOT_FOUND")

    we_opened, els = _cua_ensure_sidebar_open(cua, pid, window_id)
    rows = _cua_list_sidebar_conversations(els)
    row = next((r for r in rows if r["conversation_id"] == conv_id), None)
    if not row:
        raise DelegateError(
            f"Sidebar conversation '{conv_id}' was not found in Gemini.app.",
            code="CONVERSATION_NOT_FOUND",
            details={"conversation_id": conv_id},
        )
    if row.get("in_progress"):
        raise DelegateError(
            f"Conversation '{conv_id}' is currently in progress. Wait for it to finish before reusing it.",
            code="CONVERSATION_BUSY",
            details={"conversation_id": conv_id, "description": row.get("description")},
        )
    if row.get("needs_attention"):
        raise DelegateError(
            f"Conversation '{conv_id}' is currently paused waiting for user/agent attention. "
            "Handle it with `gemini-app-delegate respond <job_id> --action continue|stop` before reusing it.",
            code="CONVERSATION_NEEDS_ATTENTION",
            details={"conversation_id": conv_id, "description": row.get("description")},
        )

    win_el_pre = find_element(els, roles=("AXWindow",))
    prev_title = str((win_el_pre or {}).get("title") or (win_el_pre or {}).get("label") or "")
    switched = not bool(row.get("selected"))
    if switched and row.get("element_token"):
        cua.click_token(pid, window_id, row["element_token"], post_action_wait="none")
        time.sleep(0.2)
        els = cua.get_elements(pid, window_id, max_depth=14, max_elements=600, timeout_ms=5000)["elements"]

    def _inspect_els(cur_els: Sequence[Dict[str, Any]]) -> Tuple[str, str, str, bool, bool]:
        w_el = find_element(cur_els, roles=("AXWindow",))
        wt = str((w_el or {}).get("title") or (w_el or {}).get("label") or "")
        chip_el = find_folder_chip_button(list(cur_els))
        clbl = _folder_chip_label(chip_el)
        chlp = str((chip_el or {}).get("help") or "")
        has_rem = find_element(cur_els, roles=("AXButton",), labels=REMOVE_BTN_LABELS) is not None
        has_stop = find_element(cur_els, roles=("AXButton",), ids=STOP_BTN_IDS, labels=STOP_BTN_LABELS) is not None
        return wt, clbl, chlp, has_rem, has_stop

    win_title, chip_label, chip_help, has_rem, has_stop = _inspect_els(els)
    if switched and settle_timeout_sec > 0:
        deadline = time.monotonic() + float(settle_timeout_sec)
        while time.monotonic() < deadline:
            title_settled = (win_title != prev_title) or (
                bool(row.get("description")) and str(row["description"]).split("，")[0].strip("“”\" ") in win_title
            )
            chip_ok = True
            if mode == "task" and target_workdir is not None:
                chip_ok, _ = native_ax.folder_chip_matches_workdir(
                    chip_label, chip_help, has_rem, target_workdir, authorized_folders
                )
            if title_settled and chip_ok and not has_stop:
                break
            time.sleep(0.15)
            els = cua.get_elements(pid, window_id, max_depth=14, max_elements=600, timeout_ms=5000)["elements"]
            win_title, chip_label, chip_help, has_rem, has_stop = _inspect_els(els)

    if has_stop:
        raise DelegateError(
            f"Conversation '{conv_id}' is currently in progress. Wait for it to finish before reusing it.",
            code="CONVERSATION_BUSY",
            details={"conversation_id": conv_id},
        )

    matched_chip = ""
    if mode == "task" and target_workdir is not None:
        ok_chip, chip_reason = native_ax.folder_chip_matches_workdir(
            chip_label, chip_help, has_rem, target_workdir, authorized_folders
        )
        if not ok_chip:
            if chip_reason == "not_mounted":
                raise DelegateError(
                    f"Conversation '{conv_id}' does not have a Connected Folder chip mounted. "
                    "Refusing to reuse it for Task Mode.",
                    code="REUSE_FOLDER_NOT_MOUNTED",
                    details={"conversation_id": conv_id},
                )
            raise DelegateError(
                f"Conversation '{conv_id}' has a different Connected Folder mounted ({chip_reason}). "
                "Refusing to send this task into the wrong project.",
                code="REUSE_FOLDER_MISMATCH",
                details={"conversation_id": conv_id, "reason": chip_reason},
            )
        matched_chip = chip_reason

        conflict_win = native_ax.detect_conflicting_project_in_title(
            win_title, target_workdir, authorized_folders
        )
        if conflict_win:
            raise DelegateError(
                f"Conversation '{conv_id}' appears to belong to another project ('{conflict_win}' in '{win_title}'). "
                "Refusing to reuse it.",
                code="REUSE_TITLE_PROJECT_MISMATCH",
                details={"conversation_id": conv_id, "conflicting_project": conflict_win, "title": win_title},
            )
        conflict_row = native_ax.detect_conflicting_project_in_title(
            str(row.get("description") or ""), target_workdir, authorized_folders
        )
        if conflict_row:
            raise DelegateError(
                f"Conversation '{conv_id}' appears to belong to another project "
                f"('{conflict_row}' in '{row.get('description') or ''}'). Refusing to reuse it.",
                code="REUSE_TITLE_PROJECT_MISMATCH",
                details={
                    "conversation_id": conv_id,
                    "conflicting_project": conflict_row,
                    "title": str(row.get("description") or ""),
                },
            )

    return (
        {
            "conversation_id": conv_id,
            "window_title": win_title,
            "description": str(row.get("description") or ""),
            "chip_label": chip_label,
            "chip_help": chip_help,
            "matched_chip": matched_chip,
            "we_opened_sidebar": we_opened,
        },
        els,
        we_opened,
    )


def _cua_ensure_sidebar_open(cua: CuaClient, pid: int, window_id: int) -> Tuple[bool, List[Dict[str, Any]]]:
    st = cua.get_elements(
        pid,
        window_id,
        max_depth=14,
        max_elements=SIDEBAR_READ_MAX_ELEMENTS,
        timeout_ms=4000,
    )
    els = st["elements"]
    if find_element(els, roles=("AXButton", "AXMenuButton"), labels=NEW_CHAT_LABELS + ACCOUNT_MENU_BTN_LABELS):
        if st.get("truncated"):
            st = cua.get_elements(
                pid,
                window_id,
                max_depth=14,
                max_elements=SIDEBAR_READ_FALLBACK_MAX_ELEMENTS,
                timeout_ms=5000,
            )
            els = st["elements"]
        return False, els
    sb = find_element(els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)
    if not sb:
        if native_ax.is_screen_locked():
            raise build_screen_locked_error(native_ax.get_screen_lock_state())
        raise DelegateError("Could not locate Gemini.app sidebar toggle button.", code="UI_ELEMENT_MISSING")
    cua.click_token(pid, window_id, sb["element_token"], post_action_wait="none")
    time.sleep(0.25)
    st2 = cua.get_elements(
        pid,
        window_id,
        max_depth=14,
        max_elements=SIDEBAR_READ_MAX_ELEMENTS,
        timeout_ms=4000,
    )
    if st2.get("truncated"):
        st2 = cua.get_elements(
            pid,
            window_id,
            max_depth=14,
            max_elements=SIDEBAR_READ_FALLBACK_MAX_ELEMENTS,
            timeout_ms=5000,
        )
    return True, st2["elements"]


def _cua_inspect_active_tasks(cua: CuaClient, pid: int, window_id: int) -> Dict[str, Any]:
    we_opened, els = _cua_ensure_sidebar_open(cua, pid, window_id)
    try:
        has_stop = find_element(els, roles=("AXButton",), ids=STOP_BTN_IDS, labels=STOP_BTN_LABELS) is not None
        rows = _cua_list_sidebar_conversations(els)
        active_convs = [
            {
                "conversation_id": r["conversation_id"],
                "description": r["description"],
                "selected": r["selected"],
                "needs_attention": bool(r.get("needs_attention")),
            }
            for r in rows
            if r.get("in_progress") or r.get("needs_attention")
        ]
        return {
            "has_active_task": bool(has_stop or active_convs),
            "has_stop_button": has_stop,
            "active_conversations": active_convs,
            "total_visible_conversations": len(rows),
        }
    finally:
        _restore_sidebar(cua, pid, window_id, not we_opened)


def _cua_discover_accounts_unlocked(cua: CuaClient, pid: int, window_id: int) -> Dict[str, Any]:
    we_opened, els = _cua_ensure_sidebar_open(cua, pid, window_id)
    try:
        acct_btn = find_element(els, roles=("AXMenuButton", "AXButton"), labels=ACCOUNT_MENU_BTN_LABELS)
        if not acct_btn:
            raise DelegateError(
                "Could not open '账号和设置' ('Account and settings') menu in Gemini.app sidebar.",
                code="ACCOUNT_MENU_BTN_MISSING",
            )
        cua.click_token(pid, window_id, acct_btn["element_token"], allow_ax_25204=True, post_action_wait="none")
        time.sleep(0.25)
        menu_st = cua.get_elements(pid, window_id, max_depth=16, max_elements=MENU_READ_MAX_ELEMENTS, timeout_ms=5000)
        parsed = parse_cua_account_menu_items(menu_st["elements"])
        _dismiss_open_menu_if_any(cua, pid, window_id, existing_elements=menu_st["elements"])
        return {
            "active_account": parsed["active_account"],
            "accounts": parsed["accounts"],
        }
    finally:
        _dismiss_open_menu_if_any(cua, pid, window_id)
        _restore_sidebar(cua, pid, window_id, not we_opened)


def _inspect_active_tasks_unlocked(
    cua: CuaClient,
    pid: int,
    window_id: int,
    win_info: Dict[str, Any],
    *,
    active_account: Optional[str] = None,
) -> Dict[str, Any]:
    ui_res: Optional[Dict[str, Any]] = None
    if _can_use_native_ax(win_info):
        try:
            with _make_native_session(pid) as nax:
                ui_res = nax.inspect_active_tasks()
        except native_ax.NativeAXUnavailable:
            ui_res = None
        except native_ax.ScreenLockedError as exc:
            raise _map_native_runtime_error(exc) from exc
    if ui_res is None:
        ui_res = _cua_inspect_active_tasks(cua, pid, window_id)

    eff_acct = (active_account or load_accounts_state().get("active_account") or "").strip().lower() or None
    in_flight = _load_active_in_flight_jobs(account=eff_acct)
    merged = dict(ui_res)
    merged["in_flight_jobs"] = in_flight
    merged["has_in_flight_jobs"] = bool(in_flight)
    merged["has_active_task"] = bool(merged.get("has_active_task") or in_flight)
    return merged


def _discover_accounts_unlocked(
    cua: CuaClient,
    pid: int,
    window_id: int,
    win_info: Dict[str, Any],
) -> Dict[str, Any]:
    if _can_use_native_ax(win_info):
        try:
            with _make_native_session(pid) as nax:
                return nax.discover_accounts()
        except native_ax.NativeAXUnavailable:
            pass
        except RuntimeError as exc:
            raise _map_native_runtime_error(exc) from exc
    return _cua_discover_accounts_unlocked(cua, pid, window_id)


def _detect_active_account_tier_unlocked(
    cua: CuaClient,
    pid: int,
    window_id: int,
    win_info: Dict[str, Any],
    *,
    active_email: Optional[str],
    config: Dict[str, Any],
    extra_ax_texts: Sequence[str] = (),
    allow_ocr: bool = True,
) -> Tuple[str, str, str]:
    """
    Run the 4-stage zero-config tier cascade (`override -> ax -> vision_ocr -> upgrade_banner -> unknown`)
    for the currently active Gemini.app account. Returns `(tier, tier_source, ocr_raw_text)`.
    """
    override_tier: Optional[str] = None
    if active_email:
        cfg_rec = (config.get("accounts") or {}).get(active_email.strip().lower()) or {}
        if isinstance(cfg_rec.get("tier"), str):
            override_tier = cfg_rec["tier"]
            if override_tier.strip().lower() in VALID_USER_TIERS:
                return override_tier.strip().lower(), "override", ""

    ax_texts: List[str] = list(extra_ax_texts)
    has_upgrade = False
    we_opened_sb = False
    nax_used = False

    if _can_use_native_ax(win_info):
        try:
            with _make_native_session(pid) as nax:
                nax_used = True
                sig = nax.collect_window_tier_signals()
                ax_texts.extend(sig["ax_texts"])
                has_upgrade = bool(sig["has_upgrade_banner"])
                tier_fast, src_fast = native_ax.detect_tier_from_signals(
                    user_override=override_tier,
                    ax_texts=ax_texts,
                    ocr_text="",
                    has_upgrade_banner=False,
                )
                if tier_fast != "unknown":
                    return tier_fast, src_fast, ""
                if allow_ocr:
                    # Sidebar must be open so the bottom-left Ultra/Pro/Plus pill is visible in window screenshot!
                    we_opened_sb = nax.ensure_sidebar_open()
                    if we_opened_sb:
                        time.sleep(0.18)
                    try:
                        png = cua.get_window_screenshot_png(pid, window_id)
                        ocr_txt = native_ax.run_vision_ocr_on_bottom_left_png(png) if png else ""
                    finally:
                        nax.restore_sidebar(we_opened_sb)
                    tier_res, src_res = native_ax.detect_tier_from_signals(
                        user_override=override_tier,
                        ax_texts=ax_texts,
                        ocr_text=ocr_txt,
                        has_upgrade_banner=has_upgrade,
                    )
                    return tier_res, src_res, ocr_txt
        except native_ax.NativeAXUnavailable:
            nax_used = False
        except native_ax.ScreenLockedError as exc:
            raise _map_native_runtime_error(exc) from exc

    if not nax_used:
        we_opened_cua, els = _cua_ensure_sidebar_open(cua, pid, window_id)
        try:
            for el in els:
                if el.get("role") in ("AXStaticText", "AXButton", "AXMenuButton"):
                    for txt in _el_texts(el)[1:] + (str(el.get("value") or ""),):
                        if txt and txt.strip():
                            ax_texts.append(txt.strip())
            ocr_txt = ""
            if allow_ocr:
                if we_opened_cua:
                    time.sleep(0.2)
                png = cua.get_window_screenshot_png(pid, window_id)
                ocr_txt = native_ax.run_vision_ocr_on_bottom_left_png(png) if png else ""
            tier_res, src_res = native_ax.detect_tier_from_signals(
                user_override=override_tier,
                ax_texts=ax_texts,
                ocr_text=ocr_txt,
                has_upgrade_banner=has_upgrade,
            )
            return tier_res, src_res, ocr_txt
        finally:
            _restore_sidebar(cua, pid, window_id, not we_opened_cua)

    tier_final, src_final = native_ax.detect_tier_from_signals(
        user_override=override_tier,
        ax_texts=ax_texts,
        ocr_text="",
        has_upgrade_banner=has_upgrade,
    )
    return tier_final, src_final, ""


def _read_usage_limits_unlocked(
    cua: CuaClient,
    pid: int,
    window_id: int,
    win_info: Dict[str, Any],
    *,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Read live `Settings → 用量限额` (`Usage limits`) for the active account."""
    if _can_use_native_ax(win_info):
        try:
            with _make_native_session(pid) as nax:
                return nax.read_usage_limits(force_refresh=force_refresh)
        except native_ax.NativeAXUnavailable:
            pass
        except RuntimeError as exc:
            raise _map_native_runtime_error(exc) from exc

    # CUA fallback for Settings -> Usage limits when off-Space or native AX disabled
    we_opened, els = _cua_ensure_sidebar_open(cua, pid, window_id)
    settings_wid: Optional[int] = None
    try:
        acct_btn = find_element(els, roles=("AXMenuButton", "AXButton"), labels=ACCOUNT_MENU_BTN_LABELS)
        if not acct_btn:
            raise DelegateError(
                "Could not open '账号和设置' ('Account and settings') menu in Gemini.app sidebar.",
                code="ACCOUNT_MENU_BTN_MISSING",
            )
        cua.click_token(pid, window_id, acct_btn["element_token"], allow_ax_25204=True, post_action_wait="none")
        time.sleep(0.25)
        menu_st = cua.get_elements(pid, window_id, max_depth=16, max_elements=MENU_READ_MAX_ELEMENTS, timeout_ms=5000)
        parsed_menu = parse_cua_account_menu_items(menu_st["elements"])
        if not parsed_menu["settings_token"]:
            _dismiss_open_menu_if_any(cua, pid, window_id, existing_elements=menu_st["elements"])
            raise DelegateError("Could not locate 'Settings' menu item.", code="SETTINGS_MENU_ITEM_MISSING")
        cua.click_token(
            pid, window_id, parsed_menu["settings_token"], allow_ax_25204=True, post_action_wait="none"
        )
        time.sleep(0.5)

        # Find newly opened Settings window in list_windows
        w_res = cua.call("list_windows", {"app": "Gemini"})
        for w in (w_res.get("windows") or []) if isinstance(w_res, dict) else []:
            wid_cand = int(w["window_id"])
            if wid_cand != window_id:
                settings_wid = wid_cand
                break
        if settings_wid is None:
            raise DelegateError("Settings window did not appear.", code="SETTINGS_WINDOW_MISSING")

        sw_els = cua.get_elements(pid, settings_wid, max_depth=16, max_elements=800, timeout_ms=5000)["elements"]
        ul_el = find_element(sw_els, labels=native_ax.USAGE_LIMITS_ROW_LABELS)
        if ul_el and ul_el.get("element_token"):
            cua.click_token(pid, settings_wid, ul_el["element_token"], post_action_wait="none")
            time.sleep(0.35)
            sw_els = cua.get_elements(pid, settings_wid, max_depth=16, max_elements=800, timeout_ms=5000)["elements"]

        if force_refresh:
            rel_el = find_element(sw_els, roles=("AXButton",), labels=native_ax.RELOAD_BTN_LABELS)
            if rel_el and rel_el.get("element_token"):
                cua.click_token(pid, settings_wid, rel_el["element_token"], post_action_wait="none")
                time.sleep(0.75)
                sw_els = cua.get_elements(pid, settings_wid, max_depth=16, max_elements=800, timeout_ms=5000)[
                    "elements"
                ]

        texts = [
            str(el.get("value") or el.get("title") or el.get("label") or "").strip()
            for el in sw_els
            if el.get("role") == "AXStaticText"
        ]
        parsed_q = native_ax.parse_usage_limits_texts([t for t in texts if t])
        if parsed_menu["active_account"]:
            parsed_q["active_account"] = parsed_menu["active_account"]
        if parsed_menu["accounts"]:
            parsed_q["accounts"] = parsed_menu["accounts"]
        return parsed_q
    finally:
        if settings_wid is not None:
            try:
                sw_close_els = cua.get_elements(pid, settings_wid, max_depth=6, max_elements=80, timeout_ms=3000)[
                    "elements"
                ]
                close_el = next(
                    (e for e in sw_close_els if e.get("subrole") == "AXCloseButton" and e.get("element_token")),
                    None,
                )
                if close_el:
                    cua.click_token(pid, settings_wid, close_el["element_token"], post_action_wait="none")
            except Exception:
                pass
        _dismiss_open_menu_if_any(cua, pid, window_id)
        _restore_sidebar(cua, pid, window_id, not we_opened)


def _switch_account_unlocked(
    cua: CuaClient,
    target_email: str,
    *,
    force: bool = False,
    timeout_sec: float = 22.0,
) -> Tuple[int, int, Dict[str, Any], Dict[str, Any]]:
    """
    Safely switch `Gemini.app` to `target_email` while holding `dispatch_lock`:
      1. Inspects ALL `sidebar.conversation.*` rows for `'进行中'` / `'in progress'` AND `stop_button`.
         Refuses with `ACCOUNT_SWITCH_BLOCKED_BY_ACTIVE_TASK` unless `force=True` (or target is already active).
      2. Clicks `<target_email>` in `账号和设置` nested submenu and presses confirmation dialog if shown.
      3. Polls across optional app restart (`cua.find_gemini_window()`) and `'正在切换账号…'` / `'Switching account…'`.
      4. Verifies `账号和设置` active email matches `target_email` (else raises `ACCOUNT_SWITCH_UNVERIFIED`).
    Returns `(new_pid, new_window_id, new_win_info, switch_summary)`.
    """
    want = target_email.strip().lower()
    if not native_ax.is_valid_account_email(want):
        raise DelegateError(
            f"Invalid account email '{target_email}'.",
            code="INVALID_ACCOUNT_EMAIL",
            details={"email": target_email},
        )

    pid, window_id, win_info = _find_gemini_window_waiting_lease(cua)
    with native_ax.session_focus_guard(pid):
        disc = _discover_accounts_unlocked(cua, pid, window_id, win_info)
        cur_active = (disc.get("active_account") or "").strip().lower() or None
        all_accts = [str(x).strip().lower() for x in (disc.get("accounts") or []) if x]

        if cur_active == want:
            update_accounts_state_observation(active_account=want, discovered_accounts=all_accts)
            return pid, window_id, win_info, {
                "switched": False,
                "already_active": True,
                "previous_account": cur_active,
                "active_account": want,
                "accounts": all_accts,
                "pid": pid,
                "window_id": window_id,
            }

        if all_accts and want not in all_accts:
            raise DelegateError(
                f"Account '{want}' is not signed in to Gemini.app. Signed-in accounts: {', '.join(all_accts)}.",
                code="ACCOUNT_NOT_FOUND",
                details={"requested_account": want, "available_accounts": all_accts},
            )

        # CRITICAL Safety Lock: inspect live UI + shared in_flight.json BEFORE triggering an app-restarting switch!
        task_check = _inspect_active_tasks_unlocked(cua, pid, window_id, win_info, active_account=cur_active)
        if task_check["has_active_task"] and not force:
            raise DelegateError(
                f"Refusing to switch Gemini.app from '{cur_active or 'current'}' to '{want}' because active "
                "conversation(s) or in-flight delegated job(s) are currently in progress "
                "(switching accounts restarts Gemini.app). Wait for active tasks to complete or pass --force / --force-switch.",
                code="ACCOUNT_SWITCH_BLOCKED_BY_ACTIVE_TASK",
                details={
                    "current_account": cur_active,
                    "target_account": want,
                    "has_stop_button": task_check["has_stop_button"],
                    "active_conversations": task_check["active_conversations"],
                    "in_flight_jobs": task_check.get("in_flight_jobs", []),
                },
            )

        _write_switch_lease(
            from_account=cur_active,
            target_account=want,
            ttl_sec=max(SWITCH_LEASE_TTL_SEC, float(timeout_sec) + 10.0),
        )
        try:
            # Trigger switch via native AX or CUA fallback
            triggered = False
            if _can_use_native_ax(win_info):
                try:
                    with _make_native_session(pid) as nax:
                        trig = nax.trigger_account_switch(want)
                        if trig.get("already_active"):
                            return pid, window_id, win_info, {
                                "switched": False,
                                "already_active": True,
                                "previous_account": want,
                                "active_account": want,
                                "accounts": trig.get("accounts") or all_accts,
                                "pid": pid,
                                "window_id": window_id,
                            }
                        triggered = True
                except native_ax.NativeAXUnavailable:
                    triggered = False
                except RuntimeError as exc:
                    raise _map_native_runtime_error(exc) from exc

            if not triggered:
                we_opened, els = _cua_ensure_sidebar_open(cua, pid, window_id)
                acct_btn = find_element(els, roles=("AXMenuButton", "AXButton"), labels=ACCOUNT_MENU_BTN_LABELS)
                if not acct_btn:
                    raise DelegateError(
                        "Could not open '账号和设置' ('Account and settings') menu in Gemini.app sidebar.",
                        code="ACCOUNT_MENU_BTN_MISSING",
                    )
                cua.click_token(pid, window_id, acct_btn["element_token"], allow_ax_25204=True, post_action_wait="none")
                time.sleep(0.25)
                menu_st = cua.get_elements(
                    pid, window_id, max_depth=16, max_elements=MENU_READ_MAX_ELEMENTS, timeout_ms=5000
                )
                parsed_m = parse_cua_account_menu_items(menu_st["elements"])
                tok = parsed_m["switch_tokens"].get(want)
                if not tok:
                    _dismiss_open_menu_if_any(cua, pid, window_id, existing_elements=menu_st["elements"])
                    raise DelegateError(
                        f"Account '{want}' was not found in '账号和设置' submenu.",
                        code="ACCOUNT_NOT_FOUND",
                        details={"requested_account": want, "available_accounts": parsed_m["accounts"]},
                    )
                cua.click_token(pid, window_id, tok, allow_ax_25204=True, post_action_wait="none")
                time.sleep(0.25)
                # Check for CUA confirmation button if shown
                try:
                    dlg_els = cua.get_elements(pid, window_id, max_depth=10, max_elements=300, timeout_ms=3000)["elements"]
                    c_btn = find_element(dlg_els, roles=("AXButton",), labels=SWITCH_CONFIRM_LABELS)
                    if c_btn and c_btn.get("element_token"):
                        cua.click_token(pid, window_id, c_btn["element_token"], post_action_wait="none")
                except Exception:
                    pass

            # Poll up to `timeout_sec` across app restart / loading indicator until active email == `want`
            deadline = time.monotonic() + timeout_sec
            last_observed: Optional[str] = cur_active
            new_pid, new_wid, new_win = pid, window_id, win_info
            observed_accounts: List[str] = list(all_accts)

            while time.monotonic() < deadline:
                time.sleep(0.45)
                try:
                    native_ax.confirm_switch_dialog_if_present(new_pid)
                except Exception:
                    pass
                try:
                    new_pid, new_wid, new_win = cua.find_gemini_window()
                except DelegateError:
                    # Gemini.app is mid-restart; keep polling until its window re-registers
                    continue

                # Immediately demote restarted Gemini.app back behind the user's original frontmost app!
                native_ax.update_active_focus_guard_pid(new_pid)
                native_ax.restore_active_focus_guard(only_if_gemini_raised=True)

                try:
                    native_ax.confirm_switch_dialog_if_present(new_pid)
                    if native_ax.is_account_switch_loading_native(new_pid):
                        continue
                except Exception:
                    pass

                try:
                    verify = _discover_accounts_unlocked(cua, new_pid, new_wid, new_win)
                    last_observed = (verify.get("active_account") or "").strip().lower() or None
                    if verify.get("accounts"):
                        observed_accounts = [str(x).strip().lower() for x in verify["accounts"] if x]
                    if last_observed == want:
                        update_accounts_state_observation(
                            active_account=want,
                            discovered_accounts=observed_accounts,
                        )
                        _maybe_emit_peer_bus_event(
                            f"Switched active Gemini.app account from {cur_active or 'unknown'} to {want}"
                        )
                        native_ax.restore_active_focus_guard(only_if_gemini_raised=True, settle_sec=0.14)
                        return new_pid, new_wid, new_win, {
                            "switched": True,
                            "already_active": False,
                            "previous_account": cur_active,
                            "active_account": want,
                            "accounts": observed_accounts,
                            "pid": new_pid,
                            "window_id": new_wid,
                        }
                except Exception:
                    continue

            raise DelegateError(
                f"Triggered switch to '{want}', but active Gemini.app account is '{last_observed or 'unknown'}' "
                f"after {timeout_sec:.0f}s.",
                code="ACCOUNT_SWITCH_UNVERIFIED",
                details={
                    "previous_account": cur_active,
                    "target_account": want,
                    "observed_account": last_observed,
                },
            )
        finally:
            _clear_switch_lease()


# ---------------------------------------------------------------------------
# Public Multi-Account Operations (`list`, `quota`, `switch`, `scan`, `init`, `set-tier`, `config`)
# ---------------------------------------------------------------------------


def inspect_account_quota(cua: CuaClient, *, force_refresh: bool = False) -> Dict[str, Any]:
    """Read live `Settings → 用量限额` + tier for the active account and update `accounts_state.json`."""
    config = load_accounts_config()
    threshold = validate_quota_threshold(config.get("quota_threshold"))
    try:
        with dispatch_lock():
            pid, window_id, win_info = _find_gemini_window_waiting_lease(cua)
            with native_ax.session_focus_guard(pid):
                quota = _read_usage_limits_unlocked(cua, pid, window_id, win_info, force_refresh=force_refresh)
                active_em = quota.get("active_account")
                all_accts = quota.get("accounts") or []
                if not active_em:
                    disc = _discover_accounts_unlocked(cua, pid, window_id, win_info)
                    active_em = disc.get("active_account")
                    all_accts = disc.get("accounts") or all_accts

                extra_ax = [f"Google AI {quota['ax_detected_tier'].capitalize()}"] if quota.get("ax_detected_tier") else []
                tier, tier_src, _ = _detect_active_account_tier_unlocked(
                    cua,
                    pid,
                    window_id,
                    win_info,
                    active_email=active_em,
                    config=config,
                    extra_ax_texts=extra_ax,
                    allow_ocr=True,
                )
                exhausted = is_quota_exhausted(quota, threshold=threshold)
                cd_until = compute_cooldown_until(quota, threshold=threshold) if exhausted else None
                state = update_accounts_state_observation(
                    active_account=active_em,
                    discovered_accounts=all_accts,
                    tier=tier,
                    tier_source=tier_src,
                    quota=quota,
                    cooldown_until=cd_until,
                    clear_cooldown=not exhausted,
                    cooldown_reason="quota_threshold_reached" if exhausted else None,
                )
                ranked = rank_accounts(
                    state.get("known_accounts") or ([active_em] if active_em else []),
                    state=state,
                    config=config,
                    quota_threshold=threshold,
                )
                cur_info = next((r for r in ranked if r["email"] == active_em), None)
                clean_q = {k: v for k, v in quota.items() if k not in ("active_account", "accounts")}
                return {
                    "active_account": active_em,
                    "tier": tier,
                    "tier_source": tier_src,
                    "quota_threshold": threshold,
                    "quota_exhausted": exhausted,
                    "quota": clean_q,
                    "account": cur_info,
                }
    finally:
        cua.end_session()


def list_accounts(cua: CuaClient, *, force_refresh: bool = False) -> Dict[str, Any]:
    """
    Discover signed-in Gemini.app accounts, passively detect active account tier (and live quota
    when `--refresh`), persist to `accounts_state.json`, and return ranked routing status.
    """
    config = load_accounts_config()
    threshold = validate_quota_threshold(config.get("quota_threshold"))
    try:
        with dispatch_lock():
            pid, window_id, win_info = _find_gemini_window_waiting_lease(cua)
            with native_ax.session_focus_guard(pid):
                disc = _discover_accounts_unlocked(cua, pid, window_id, win_info)
                active_em = disc.get("active_account")
                all_accts = disc.get("accounts") or ([] if not active_em else [active_em])

                quota: Optional[Dict[str, Any]] = None
                extra_ax: List[str] = []
                if force_refresh:
                    quota = _read_usage_limits_unlocked(cua, pid, window_id, win_info, force_refresh=True)
                    if quota.get("ax_detected_tier"):
                        extra_ax.append(f"Google AI {quota['ax_detected_tier'].capitalize()}")

                # Check if we already know active account's tier to avoid unnecessary OCR unless --refresh or unknown
                cur_state = load_accounts_state()
                existing_tier, _ = (
                    resolve_effective_tier(active_em, state=cur_state, config=config)
                    if active_em
                    else ("unknown", "unknown")
                )
                need_ocr = bool(force_refresh or existing_tier == "unknown")
                tier, tier_src, _ = _detect_active_account_tier_unlocked(
                    cua,
                    pid,
                    window_id,
                    win_info,
                    active_email=active_em,
                    config=config,
                    extra_ax_texts=extra_ax,
                    allow_ocr=need_ocr,
                )

                exhausted = is_quota_exhausted(quota, threshold=threshold) if quota is not None else False
                cd_until = compute_cooldown_until(quota, threshold=threshold) if (quota and exhausted) else None
                state = update_accounts_state_observation(
                    active_account=active_em,
                    discovered_accounts=all_accts,
                    tier=tier,
                    tier_source=tier_src,
                    quota=quota,
                    cooldown_until=cd_until,
                    clear_cooldown=bool(quota is not None and not exhausted),
                    cooldown_reason="quota_threshold_reached" if exhausted else None,
                )
                task_check = _inspect_active_tasks_unlocked(
                    cua, pid, window_id, win_info, active_account=active_em
                )

        # Merge any known accounts with live signed-in list (preserving live signed-in accounts primary)
        ranked = rank_accounts(all_accts, state=state, config=config, quota_threshold=threshold)
        return {
            "active_account": active_em,
            "has_active_task": task_check["has_active_task"],
            "active_conversations": task_check["active_conversations"],
            "in_flight_jobs": task_check.get("in_flight_jobs", []),
            "quota_threshold": threshold,
            "policy": {
                "default_account": config.get("default_account"),
                "auto_switch": bool(config.get("auto_switch", False)),
                "auto_authorize_folders": bool(config.get("auto_authorize_folders", False)),
                "prefer_highest_tier_when_idle": bool(config.get("prefer_highest_tier_when_idle", True)),
                "lazy_quota_check": bool(config.get("lazy_quota_check", True)),
                "virtual_display_mode": config.get("virtual_display_mode", DEFAULT_VIRTUAL_DISPLAY_MODE),
            },
            "accounts": ranked,
            "routing_order": [r["email"] for r in ranked if r["eligible"]],
        }
    finally:
        cua.end_session()


def switch_account(cua: CuaClient, target_email: str, *, force: bool = False) -> Dict[str, Any]:
    """Safely switch active Gemini.app account and passively record its tier."""
    config = load_accounts_config()
    try:
        with dispatch_lock():
            new_pid, new_wid, new_win, summary = _switch_account_unlocked(cua, target_email, force=force)
            active_em = summary["active_account"]
            tier, tier_src, _ = _detect_active_account_tier_unlocked(
                cua,
                new_pid,
                new_wid,
                new_win,
                active_email=active_em,
                config=config,
                allow_ocr=True,
            )
            update_accounts_state_observation(
                active_account=active_em,
                discovered_accounts=summary.get("accounts"),
                tier=tier,
                tier_source=tier_src,
            )
            summary["tier"] = tier
            summary["tier_source"] = tier_src
            return summary
    finally:
        cua.end_session()


def _read_folders_for_current_account_unlocked(
    cua: CuaClient,
    pid: int,
    window_id: int,
    win_info: Dict[str, Any],
    *,
    account_email: Optional[str],
) -> List[Dict[str, str]]:
    """Read Connected Folders on the currently active account (returning `[]` cleanly on Free tier)."""
    if _can_use_native_ax(win_info):
        try:
            with _make_native_session(pid) as nax:
                we_opened_sidebar = False
                try:
                    we_opened_sidebar = nax.prepare_new_task_view()
                    clean = nax.read_authorized_folders()
                    _write_cached_folders(clean, account=account_email)
                    return clean
                finally:
                    nax.dismiss_open_menu_if_any()
                    nax.restore_sidebar(we_opened_sidebar)
        except native_ax.NativeAXUnavailable:
            pass
        except RuntimeError as exc:
            raw = str(exc)
            if raw == "FOLDER_MENU_EMPTY":
                # Fall through to cua-driver multi-window menu lookup before giving up.
                pass
            elif raw in ("TASK_MODE_UPGRADE_REQUIRED", "TASK_MODE_BTN_MISSING"):
                _write_cached_folders([], account=account_email)
                return []
            else:
                raise _map_native_runtime_error(exc) from exc

    sidebar_was_open = False
    popup_menu_wid: Optional[int] = None
    try:
        sidebar_was_open, els = _prepare_new_task_view(cua, pid, window_id)
        items = _open_folder_menu_items(cua, pid, window_id, els)
        popup_menu_wid = next(
            (int(it["menu_window_id"]) for it in items if it.get("menu_window_id") is not None and int(it["menu_window_id"]) != int(window_id)),
            None,
        )
        clean = [{"name": it["name"], "path": it["path"], "resolved_path": it["resolved_path"]} for it in items]
        _write_cached_folders(clean, account=account_email)
        return clean
    except DelegateError as exc:
        if exc.code in ("TASK_MODE_BTN_MISSING", "FOLDER_BTN_MISSING", "FOLDER_MENU_EMPTY"):
            _write_cached_folders([], account=account_email)
            return []
        raise
    finally:
        if popup_menu_wid is not None:
            _dismiss_open_menu_if_any(cua, pid, popup_menu_wid)
        _dismiss_open_menu_if_any(cua, pid, window_id)
        _restore_sidebar(cua, pid, window_id, sidebar_was_open)


def scan_all_accounts(cua: CuaClient, *, force: bool = False) -> Dict[str, Any]:
    """
    One-shot idle scan (`gemini-app-delegate accounts scan [--force]`):
      1. Discovers all signed-in accounts in `账号和设置`.
      2. Checks active-task safety lock before switching across accounts.
      3. Inspects every signed-in account's tier (AX + Vision OCR + Free upgrade banner),
         live `Settings → 用量限额`, and Connected Folders (persisted per-account in `folders_cache.json`).
      4. Automatically returns `Gemini.app` to the highest-priority available account
         (`Ultra > Pro > Plus > Free`)!
    """
    config = load_accounts_config()
    threshold = validate_quota_threshold(config.get("quota_threshold"))
    scanned: List[Dict[str, Any]] = []
    try:
        with dispatch_lock(timeout_sec=120.0):
            pid, window_id, win_info = _find_gemini_window_waiting_lease(cua)
            with native_ax.session_focus_guard(pid):
                disc = _discover_accounts_unlocked(cua, pid, window_id, win_info)
                start_active = (disc.get("active_account") or "").strip().lower() or None
                all_accts = [str(x).strip().lower() for x in (disc.get("accounts") or []) if x]
                if start_active and start_active not in all_accts:
                    all_accts.insert(0, start_active)

                if len(all_accts) > 1:
                    task_check = _inspect_active_tasks_unlocked(
                        cua, pid, window_id, win_info, active_account=start_active
                    )
                    if task_check["has_active_task"] and not force:
                        raise DelegateError(
                            "Cannot scan multiple accounts while conversation(s) or in-flight delegated job(s) "
                            "are in progress (switching accounts restarts Gemini.app). Wait until idle or pass --force.",
                            code="ACCOUNT_SWITCH_BLOCKED_BY_ACTIVE_TASK",
                            details={
                                "current_account": start_active,
                                "has_stop_button": task_check["has_stop_button"],
                                "active_conversations": task_check["active_conversations"],
                                "in_flight_jobs": task_check.get("in_flight_jobs", []),
                            },
                        )

                # Scan current active account first to minimize app restarts
                ordered_scan = ([start_active] if start_active else []) + [
                    em for em in all_accts if em != start_active
                ]

                cur_pid, cur_wid, cur_win = pid, window_id, win_info
                for idx, em in enumerate(ordered_scan):
                    if idx > 0:
                        cur_pid, cur_wid, cur_win, _ = _switch_account_unlocked(
                            cua, em, force=True
                        )
                    quota = _read_usage_limits_unlocked(cua, cur_pid, cur_wid, cur_win, force_refresh=True)
                    extra_ax = (
                        [f"Google AI {quota['ax_detected_tier'].capitalize()}"]
                        if quota.get("ax_detected_tier")
                        else []
                    )
                    tier, tier_src, _ = _detect_active_account_tier_unlocked(
                        cua,
                        cur_pid,
                        cur_wid,
                        cur_win,
                        active_email=em,
                        config=config,
                        extra_ax_texts=extra_ax,
                        allow_ocr=True,
                    )
                    folders = _read_folders_for_current_account_unlocked(
                        cua, cur_pid, cur_wid, cur_win, account_email=em
                    )
                    # If tier was still unknown and Task Mode had 0 folders + upgrade banner appeared
                    if tier == "unknown" and not folders:
                        tier2, src2, _ = _detect_active_account_tier_unlocked(
                            cua,
                            cur_pid,
                            cur_wid,
                            cur_win,
                            active_email=em,
                            config=config,
                            extra_ax_texts=extra_ax,
                            allow_ocr=False,
                        )
                        if tier2 != "unknown":
                            tier, tier_src = tier2, src2

                    exhausted = is_quota_exhausted(quota, threshold=threshold)
                    cd_until = compute_cooldown_until(quota, threshold=threshold) if exhausted else None
                    update_accounts_state_observation(
                        active_account=em,
                        discovered_accounts=all_accts,
                        tier=tier,
                        tier_source=tier_src,
                        quota=quota,
                        cooldown_until=cd_until,
                        clear_cooldown=not exhausted,
                        cooldown_reason="quota_threshold_reached" if exhausted else None,
                        authorized_folders_count=len(folders),
                    )
                    scanned.append(
                        {
                            "email": em,
                            "tier": tier,
                            "tier_source": tier_src,
                            "authorized_folders_count": len(folders),
                            "quota_exhausted": exhausted,
                        }
                    )

                # Rank all scanned accounts and switch back to highest-priority available (or top-ranked overall if all exhausted)
                final_state = load_accounts_state()
                ranked = rank_accounts(all_accts, state=final_state, config=config, quota_threshold=threshold)
                eligible = [r for r in ranked if r["eligible"]]
                best_target = eligible[0]["email"] if eligible else (ranked[0]["email"] if ranked else start_active)
                final_active = ordered_scan[-1] if ordered_scan else start_active

                if best_target and best_target != final_active:
                    _, _, _, sw = _switch_account_unlocked(cua, best_target, force=True)
                    final_active = sw["active_account"]
                    final_state = load_accounts_state()
                    ranked = rank_accounts(all_accts, state=final_state, config=config, quota_threshold=threshold)

                return {
                    "scanned_count": len(scanned),
                    "active_account": final_active,
                    "selected_highest_priority_account": best_target,
                    "quota_threshold": threshold,
                    "accounts": ranked,
                    "routing_order": [r["email"] for r in ranked if r["eligible"]],
                }
    finally:
        cua.end_session()


def set_account_tier_override(
    email: str,
    tier: str,
    *,
    priority: Optional[int] = None,
) -> Dict[str, Any]:
    norm_em = email.strip().lower()
    if not native_ax.is_valid_account_email(norm_em):
        raise DelegateError(
            f"Invalid account email '{email}'.",
            code="INVALID_ACCOUNT_EMAIL",
            details={"email": email},
        )
    norm_tier = tier.strip().lower()
    if norm_tier not in VALID_USER_TIERS:
        raise DelegateError(
            f"Invalid tier '{tier}'. Choose from: {', '.join(VALID_USER_TIERS)}.",
            code="INVALID_TIER",
            details={"tier": tier, "valid_tiers": list(VALID_USER_TIERS)},
        )
    cfg = load_accounts_config()
    accts = dict(cfg.get("accounts") or {})
    entry = dict(accts.get(norm_em) or {})
    entry["tier"] = norm_tier
    if priority is not None:
        entry["priority"] = int(priority)
    accts[norm_em] = entry
    cfg["accounts"] = accts
    cfg_path = save_accounts_config(cfg)
    return {
        "config_file": str(cfg_path),
        "email": norm_em,
        "override": entry,
    }


def update_or_inspect_accounts_config(
    *,
    quota_threshold: Optional[int] = None,
    auto_switch: Optional[bool] = None,
    auto_authorize_folders: Optional[bool] = None,
    prefer_highest_tier: Optional[bool] = None,
    lazy_quota_check: Optional[bool] = None,
    default_account: Optional[str] = None,
    virtual_display_mode: Optional[str] = None,
) -> Dict[str, Any]:
    cfg = load_accounts_config()
    changed = False
    if quota_threshold is not None:
        cfg["quota_threshold"] = validate_quota_threshold(quota_threshold)
        changed = True
    if auto_switch is not None:
        cfg["auto_switch"] = bool(auto_switch)
        changed = True
    if auto_authorize_folders is not None:
        cfg["auto_authorize_folders"] = bool(auto_authorize_folders)
        changed = True
    if prefer_highest_tier is not None:
        cfg["prefer_highest_tier_when_idle"] = bool(prefer_highest_tier)
        changed = True
    if lazy_quota_check is not None:
        cfg["lazy_quota_check"] = bool(lazy_quota_check)
        changed = True
    if default_account is not None:
        da = default_account.strip().lower()
        cfg["default_account"] = None if da in ("", "none", "off") else da
        changed = True
    if virtual_display_mode is not None:
        cfg["virtual_display_mode"] = validate_virtual_display_mode(virtual_display_mode)
        changed = True
    cfg_path = _resolve_accounts_config_file()
    if changed:
        cfg_path = save_accounts_config(cfg)
    return {
        "config_file": str(cfg_path),
        "updated": changed,
        "config": cfg,
    }


def init_accounts_config(
    cua: CuaClient,
    *,
    scan: bool = False,
    pin_tiers: bool = True,
    auto_switch: Optional[bool] = None,
    auto_authorize_folders: Optional[bool] = None,
    quota_threshold: Optional[int] = None,
    virtual_display_mode: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """
    One-shot multi-account setup (`gemini-app-delegate accounts init [--scan]`):
      1. Optionally runs `scan_all_accounts(cua, force=force)` when `scan=True`.
      2. Writes `~/.config/gemini-app-delegate/accounts.json` with `auto_switch` (default True on init),
         `prefer_highest_tier_when_idle: True`, `quota_threshold`, and `auto_authorize_folders`.
      3. When `pin_tiers=True` (default), pins all discovered non-`unknown` tiers from `accounts_state.json`
         into `accounts.json` so concurrent sessions share a deterministic tier table without re-probing.
    """
    scan_summary: Optional[Dict[str, Any]] = None
    if scan:
        scan_summary = scan_all_accounts(cua, force=force)

    cfg = load_accounts_config()
    cfg["auto_switch"] = True if auto_switch is None else bool(auto_switch)
    cfg["prefer_highest_tier_when_idle"] = True
    cfg["quota_threshold"] = validate_quota_threshold(
        quota_threshold if quota_threshold is not None else cfg.get("quota_threshold")
    )
    cfg["auto_authorize_folders"] = (
        bool(cfg.get("auto_authorize_folders", False))
        if auto_authorize_folders is None
        else bool(auto_authorize_folders)
    )
    if virtual_display_mode is not None:
        cfg["virtual_display_mode"] = validate_virtual_display_mode(virtual_display_mode)

    state = load_accounts_state()
    accts_cfg: Dict[str, Dict[str, Any]] = dict(cfg.get("accounts") or {})
    pinned_tiers: Dict[str, str] = {}

    if pin_tiers:
        for em, st_info in (state.get("accounts") or {}).items():
            norm_em = str(em).strip().lower()
            if not norm_em or not isinstance(st_info, dict):
                continue
            det_tier = str(st_info.get("tier") or "").strip().lower()
            if det_tier not in VALID_USER_TIERS:
                continue
            entry = dict(accts_cfg.get(norm_em) or {})
            existing_override = str(entry.get("tier") or "").strip().lower()
            if force or existing_override not in VALID_USER_TIERS:
                entry["tier"] = det_tier
            accts_cfg[norm_em] = entry
            pinned_tiers[norm_em] = str(entry["tier"])

    cfg["accounts"] = accts_cfg
    cfg_path = save_accounts_config(cfg)

    known_emails = list(state.get("known_accounts") or [])
    if scan_summary and scan_summary.get("accounts"):
        known_emails = [r["email"] for r in scan_summary["accounts"]]
    ranked = rank_accounts(
        known_emails,
        state=state,
        config=cfg,
        quota_threshold=int(cfg["quota_threshold"]),
    )
    return {
        "ok": True,
        "config_file": str(cfg_path),
        "scanned": bool(scan),
        "pin_tiers": bool(pin_tiers),
        "pinned_tiers": pinned_tiers,
        "active_account": (scan_summary or {}).get("active_account") or state.get("active_account"),
        "config": cfg,
        "accounts": ranked,
        "routing_order": [r["email"] for r in ranked if r["eligible"]],
    }


# ---------------------------------------------------------------------------
# View Preparation, Model Selection & Folder Mounting Helpers
# ---------------------------------------------------------------------------


def _prepare_new_view(
    cua: CuaClient,
    pid: int,
    window_id: int,
    *,
    mode: str = "task",
) -> Tuple[bool, List[Dict[str, Any]]]:
    cua.disable_cursor_overlay()
    state = cua.get_elements(
        pid,
        window_id,
        max_depth=10,
        max_elements=MENU_READ_MAX_ELEMENTS,
        timeout_ms=4000,
    )
    els = state["elements"]
    if find_element(els, roles=("AXMenu",)):
        _dismiss_open_menu_if_any(cua, pid, window_id, existing_elements=els)
        state = cua.get_elements(pid, window_id, max_depth=8, max_elements=250, timeout_ms=4000)
        els = state["elements"]
    if find_element(els, roles=("AXPopover",)):
        _dismiss_open_popover_if_any(cua, pid, window_id, existing_elements=els)
        state = cua.get_elements(pid, window_id, max_depth=8, max_elements=250, timeout_ms=4000)
        els = state["elements"]

    new_chat_btn = find_element(els, roles=("AXButton",), labels=NEW_CHAT_LABELS)
    sidebar_toggle = find_element(els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)
    sidebar_was_open = new_chat_btn is not None or find_element(els, roles=("AXOutline",)) is not None

    if not sidebar_was_open:
        if not sidebar_toggle:
            full = cua.get_elements(pid, window_id, max_depth=12, max_elements=400, timeout_ms=4000)
            sidebar_toggle = find_element(
                full["elements"], roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS
            )
        if not sidebar_toggle:
            if native_ax.is_screen_locked():
                raise build_screen_locked_error(native_ax.get_screen_lock_state())
            raise DelegateError(
                "Could not locate Gemini.app sidebar toggle button. "
                "Make sure Gemini.app is on its Gemini Chat/Task view (not Antigravity view).",
                code="UI_ELEMENT_MISSING",
            )
        cua.click_token(pid, window_id, sidebar_toggle["element_token"], post_action_wait="none")
        time.sleep(0.25)
        state = cua.get_elements(pid, window_id, max_depth=8, max_elements=200, timeout_ms=4000)
        els = state["elements"]
        new_chat_btn = find_element(els, roles=("AXButton",), labels=NEW_CHAT_LABELS)

    if not new_chat_btn:
        raise DelegateError(
            "Could not find 'New chat' / '发起新对话' button in Gemini.app sidebar.",
            code="NEW_CHAT_BTN_MISSING",
        )

    cua.click_token(pid, window_id, new_chat_btn["element_token"], post_action_wait="none")
    time.sleep(0.25)

    for _ in range(2):
        st2 = cua.get_elements(pid, window_id, max_depth=8, max_elements=160, timeout_ms=4000)
        st2_els = st2["elements"]
        if not find_element(st2_els, roles=("AXButton",), labels=NEW_CHAT_LABELS):
            break
        sb = find_element(st2_els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)
        if not sb:
            break
        cua.click_token(pid, window_id, sb["element_token"], post_action_wait="none")
        time.sleep(0.25)

    collapsed = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)
    c_els = collapsed["elements"]

    rem_tool = find_element(c_els, roles=("AXButton",), labels=REMOVE_TOOL_LABELS)
    if rem_tool:
        cua.click_token(pid, window_id, rem_tool["element_token"], post_action_wait="none")
        time.sleep(0.2)
        c_els = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]

    if mode == "task":
        task_btn = find_element(c_els, roles=("AXButton",), ids=TASK_MODE_IDS, labels=TASK_MODE_LABELS)
        if not task_btn:
            raise DelegateError(
                "Could not find Task Mode button ('任务' / 'Task') on the new conversation screen. "
                "Verify your Google account & region support Gemini Mac app Task Mode.",
                code="TASK_MODE_BTN_MISSING",
            )

        if not find_folder_chip_button(c_els):
            cua.click_token(pid, window_id, task_btn["element_token"], post_action_wait="none")
            time.sleep(0.25)
            c_els = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]

        if not find_folder_chip_button(c_els):
            raise DelegateError(
                "Switched to Task Mode, but the Connected Folders button ('文件夹' / 'Folders') did not appear.",
                code="FOLDER_BTN_MISSING",
            )

        rem_btn = find_element(c_els, roles=("AXButton",), labels=REMOVE_BTN_LABELS)
        if rem_btn:
            cua.click_token(pid, window_id, rem_btn["element_token"], post_action_wait="none")
            time.sleep(0.2)
            c_els = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]

        return sidebar_was_open, c_els

    ask_btn = find_element(c_els, roles=("AXButton",), ids=ASK_MODE_IDS, labels=ASK_MODE_LABELS)
    if not ask_btn:
        raise DelegateError(
            "Could not find Ask Mode button ('对话' / 'Ask' / 'Chat') on the new conversation screen.",
            code="ASK_MODE_BTN_MISSING",
        )
    if not ask_btn.get("selected") or find_folder_chip_button(c_els) is not None:
        cua.click_token(pid, window_id, ask_btn["element_token"], post_action_wait="none")
        time.sleep(0.25)
        c_els = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]

    if mode == "deep-research":
        c_els = _cua_activate_deep_research(cua, pid, window_id, c_els)

    return sidebar_was_open, c_els


def _prepare_new_task_view(cua: CuaClient, pid: int, window_id: int) -> Tuple[bool, List[Dict[str, Any]]]:
    """Backwards-compatible wrapper for v0.1.0 callers."""
    return _prepare_new_view(cua, pid, window_id, mode="task")


def _cua_activate_deep_research(
    cua: CuaClient,
    pid: int,
    window_id: int,
    els: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if is_cua_deep_research_active(els):
        return els

    for attempt in range(1, 3):
        attach_btn = find_element(els, roles=("AXButton",), labels=ATTACH_BTN_LABELS, help_contains="⌘U") or find_element(
            els, roles=("AXButton",), labels=ATTACH_BTN_LABELS
        )
        if not attach_btn:
            raise DelegateError("Could not find Attach ('附加' / 'Attach', ⌘U) button.", code="ATTACH_BTN_MISSING")
        cua.click_token(pid, window_id, attach_btn["element_token"], allow_ax_25204=True, post_action_wait="none")
        time.sleep(0.25 * attempt)
        menu_st = cua.get_elements(pid, window_id, max_depth=16, max_elements=MENU_READ_MAX_ELEMENTS, timeout_ms=5000)
        dr_item = find_deep_research_menu_item(menu_st["elements"])
        if dr_item is None and menu_st.get("truncated"):
            menu_st = cua.get_elements(
                pid, window_id, max_depth=16, max_elements=MENU_READ_FALLBACK_MAX_ELEMENTS, timeout_ms=5000
            )
            dr_item = find_deep_research_menu_item(menu_st["elements"])
        if dr_item is not None:
            cua.click_token(pid, window_id, dr_item["element_token"], allow_ax_25204=True, post_action_wait="none")
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                time.sleep(0.15)
                cur = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]
                if is_cua_deep_research_active(cur):
                    return cur
        _dismiss_open_menu_if_any(cua, pid, window_id, existing_elements=menu_st["elements"])
        time.sleep(0.2)
        els = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]

    raise DelegateError(
        "Could not activate Deep Research tool from Attach -> More tools -> Deep Research.",
        code="DEEP_RESEARCH_TOOL_MISSING",
    )


def _cua_open_model_popover(
    cua: CuaClient,
    pid: int,
    window_id: int,
    base_els: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], set[str]]:
    els = (
        base_els
        if base_els is not None
        else cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]
    )
    msel = find_model_selector_button(els)
    if not msel:
        raise DelegateError(
            "Could not open model selector ('tab_stop_model_selector') popover in Gemini.app.",
            code="MODEL_SELECTOR_MISSING",
        )
    trig_desc = str(msel.get("description") or msel.get("label") or msel.get("title") or "").strip()
    before_tokens = {str(e.get("element_token") or "") for e in els if e.get("element_token")}
    cua.click_token(pid, window_id, msel["element_token"], post_action_wait="none")
    time.sleep(0.2)
    pop_st = cua.get_elements(pid, window_id, max_depth=16, max_elements=600, timeout_ms=5000)
    pop_els = pop_st["elements"]
    if not find_element(pop_els, roles=("AXPopover",)):
        time.sleep(0.2)
        pop_els = cua.get_elements(pid, window_id, max_depth=16, max_elements=600, timeout_ms=5000)["elements"]
    if not find_element(pop_els, roles=("AXPopover",)):
        raise DelegateError(
            "Could not open model selector ('tab_stop_model_selector') popover in Gemini.app.",
            code="MODEL_POPOVER_MISSING",
        )
    raw_btns = extract_cua_popover_buttons(pop_els, before_tokens=before_tokens)
    parsed = native_ax.parse_model_popover_snapshot(raw_btns, trigger_description=trig_desc)
    return parsed, pop_els, before_tokens


def _cua_list_models(cua: CuaClient, pid: int, window_id: int, els: List[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        parsed, pop_els, _ = _cua_open_model_popover(cua, pid, window_id, els)
        clean_models = [
            {k: v for k, v in m.items() if k != "element_token" and not k.startswith("_")}
            for m in parsed["models"]
        ]
        return {
            "models": clean_models,
            "selected_model": parsed["selected_model"],
            "thinking_supported": parsed["thinking_supported"],
            "thinking_level": parsed["thinking_level"],
            "thinking_raw_value": parsed["thinking_raw_value"],
            "thinking_options": parsed["thinking_options"],
            "selector_description": parsed["selector_description"],
        }
    finally:
        _dismiss_open_popover_if_any(cua, pid, window_id)


def _cua_selector_reflects_model(selector_desc: str, key: str, name: str) -> bool:
    if not selector_desc:
        return False
    low = selector_desc.lower()
    if key == "auto":
        return "自动" in selector_desc or "auto" in low
    return key in low or name.lower() in low


def _cua_select_model(
    cua: CuaClient,
    pid: int,
    window_id: int,
    els: List[Dict[str, Any]],
    *,
    model: Optional[str],
    thinking: Optional[str],
    mode: str = "ask",
    guard_default_quota: bool = False,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    if not model and not thinking and not guard_default_quota:
        msel = find_model_selector_button(els)
        desc = str((msel or {}).get("description") or (msel or {}).get("label") or "")
        return {"selected_model": None, "thinking_level": None, "selector_description": desc}, els

    try:
        parsed, pop_els, before_tokens = _cua_open_model_popover(cua, pid, window_id, els)
        selected_key = parsed["selected_model"]
        applied_thinking = parsed["thinking_level"]

        if model:
            matched = native_ax.match_requested_model(parsed["models"], model)
            if matched is None:
                avail = [m["key"] for m in parsed["models"]]
                raise DelegateError(
                    f"Requested model '{model}' is not available in this mode. "
                    f"Available models: {', '.join(avail) or 'none'}.",
                    code="MODEL_NOT_AVAILABLE",
                    details={"requested_model": model, "available_models": avail},
                )
            if not matched.get("enabled", True) or matched.get("quota_reached"):
                raise DelegateError(
                    f"Model '{matched['key']}' has reached its usage limit ({matched['label']}). "
                    "Blocking silent downgrade to a weaker model.",
                    code="MODEL_QUOTA_EXHAUSTED",
                    details={"requested_model": model, "model": matched["key"], "reason": matched["label"]},
                )
            selected_key = matched["key"]
            if not matched.get("selected"):
                cua.click_token(pid, window_id, matched["element_token"], post_action_wait="none")
                time.sleep(0.25)
                verify_els = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)[
                    "elements"
                ]
                msel_v = find_model_selector_button(verify_els)
                desc_v = str((msel_v or {}).get("description") or (msel_v or {}).get("label") or "")
                if desc_v and not _cua_selector_reflects_model(desc_v, matched["key"], matched["name"]):
                    raise DelegateError(
                        f"Pressed model '{matched['key']}', but selector remained '{desc_v}'. "
                        "Blocking silent downgrade.",
                        code="MODEL_QUOTA_EXHAUSTED",
                        details={
                            "requested_model": model,
                            "model": matched["key"],
                            "reason": "selector_rejected_switch",
                        },
                    )
            elif not thinking:
                _dismiss_open_popover_if_any(cua, pid, window_id, existing_elements=pop_els)
                cur = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]
                msel = find_model_selector_button(cur)
                return {
                    "selected_model": selected_key,
                    "thinking_level": applied_thinking,
                    "selector_description": str((msel or {}).get("description") or (msel or {}).get("label") or ""),
                }, cur
        elif guard_default_quota:
            for m in parsed["models"]:
                if m["key"] in ("carbon", "neon") and m.get("quota_reached"):
                    if m.get("selected") or (mode == "task" and selected_key not in ("carbon", "neon")):
                        raise DelegateError(
                            f"Default high-capability model '{m['key']}' has reached its quota ({m['label']}). "
                            "Blocking silent downgrade.",
                            code="MODEL_QUOTA_EXHAUSTED",
                            details={"requested_model": None, "model": m["key"], "reason": m["label"]},
                        )
            if not thinking:
                _dismiss_open_popover_if_any(cua, pid, window_id, existing_elements=pop_els)
                cur = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]
                msel = find_model_selector_button(cur)
                return {
                    "selected_model": selected_key,
                    "thinking_level": applied_thinking,
                    "selector_description": str((msel or {}).get("description") or (msel or {}).get("label") or ""),
                }, cur

        if thinking:
            want_thinking = thinking.strip().lower()
            cur_els = cua.get_elements(pid, window_id, max_depth=16, max_elements=600, timeout_ms=5000)["elements"]
            if find_element(cur_els, roles=("AXPopover",)):
                raw_btns2 = extract_cua_popover_buttons(cur_els, before_tokens=before_tokens)
                msel_now = find_model_selector_button(cur_els)
                parsed2 = native_ax.parse_model_popover_snapshot(
                    raw_btns2,
                    trigger_description=str((msel_now or {}).get("description") or ""),
                )
                pop2_els = cur_els
            else:
                parsed2, pop2_els, _ = _cua_open_model_popover(cua, pid, window_id, cur_els)

            t_btn = parsed2.get("_thinking_button")
            if not parsed2["thinking_supported"] or not t_btn:
                raise DelegateError(
                    "Thinking level selection is not supported for the current mode or model in Gemini.app.",
                    code="THINKING_LEVEL_UNSUPPORTED",
                )
            applied_thinking = want_thinking
            if parsed2["thinking_level"] != want_thinking:
                pop2_tokens = {str(e.get("element_token") or "") for e in pop2_els if e.get("element_token")}
                cua.click_token(pid, window_id, t_btn["element_token"], post_action_wait="none")
                time.sleep(0.2)
                nested_els = cua.get_elements(pid, window_id, max_depth=18, max_elements=700, timeout_ms=5000)[
                    "elements"
                ]
                nested_btns = extract_cua_popover_buttons(nested_els, before_tokens=pop2_tokens)
                target_opt = next(
                    (b for b in nested_btns if native_ax.match_thinking_option(b["label"], want_thinking)),
                    None,
                )
                if not target_opt:
                    raise DelegateError(
                        f"Thinking level option '{want_thinking}' was not found in nested popover.",
                        code="THINKING_LEVEL_UNSUPPORTED",
                    )
                if not target_opt.get("selected"):
                    cua.click_token(pid, window_id, target_opt["element_token"], post_action_wait="none")
                    time.sleep(0.15)
    finally:
        _dismiss_open_popover_if_any(cua, pid, window_id)

    final_els = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]
    msel_f = find_model_selector_button(final_els)
    return {
        "selected_model": selected_key,
        "thinking_level": applied_thinking,
        "selector_description": str((msel_f or {}).get("description") or (msel_f or {}).get("label") or ""),
    }, final_els


def _restore_sidebar(cua: CuaClient, pid: int, window_id: int, sidebar_was_open: bool) -> None:
    try:
        state = cua.get_elements(pid, window_id, max_depth=8, max_elements=160, timeout_ms=3000)
        els = state["elements"]
        is_open = find_element(els, roles=("AXButton",), labels=NEW_CHAT_LABELS) is not None
        if sidebar_was_open and not is_open:
            sb = find_element(els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)
            if sb:
                cua.click_token(pid, window_id, sb["element_token"], post_action_wait="none")
        elif not sidebar_was_open and is_open:
            sb = find_element(els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)
            if sb:
                cua.click_token(pid, window_id, sb["element_token"], post_action_wait="none")
    except Exception:
        pass


def _cua_list_windows_every_layer(cua: CuaClient, pid: int) -> List[Dict[str, Any]]:
    """
    Query `cua-driver list_windows` with `{"pid": pid}` so WindowServer returns EVERY window layer
    (including layer-101 `NSPopUpMenuWindowLevel` `NSMenu` popup windows that `list_windows({"app": "Gemini"})`
    silently filters out!), falling back to `{"app": "Gemini"}` only if `pid` lookup fails or returns no list.
    """
    win_list: Optional[List[Dict[str, Any]]] = None
    try:
        lw = cua.call("list_windows", {"pid": int(pid)})
        if isinstance(lw, dict) and isinstance(lw.get("windows"), list):
            win_list = [dict(w) for w in lw["windows"] if isinstance(w, dict)]
    except Exception:
        win_list = None

    if win_list is None:
        try:
            lw_fb = cua.call("list_windows", {"app": "Gemini"})
            if isinstance(lw_fb, dict) and isinstance(lw_fb.get("windows"), list):
                win_list = [dict(w) for w in lw_fb["windows"] if isinstance(w, dict)]
        except Exception:
            win_list = None

    return win_list or []


def _cua_read_open_menu_elements(
    cua: CuaClient,
    pid: int,
    window_id: int,
) -> Tuple[List[Dict[str, Any]], int, List[int]]:
    """
    Locate and read an open `AXMenu` owned by `pid`:
      1. Queries `list_windows({"pid": pid})` (all layers, with `{"app": "Gemini"}` fallback) and
         prioritizes non-main popup windows (`layer == 101` `NSPopUpMenuWindowLevel` and other `layer != 0`
         windows first) so standalone `NSMenu` popup windows are captured in ~15ms without walking
         the entire main window tree first.
      2. Falls back to `window_id` (depth 16, escalating `max_elements` on truncation).
    Returns `(elements, menu_window_id, checked_window_ids)`.
    """
    checked: List[int] = []
    win_list = _cua_list_windows_every_layer(cua, pid)
    popup_candidates: List[Tuple[int, int, int]] = []
    seen_cand: set[int] = set()

    for w in win_list:
        if w.get("kind") == "window_sharing_indicator":
            continue
        try:
            cand_pid = int(w.get("pid", pid))
            cand_wid = int(w.get("window_id", 0))
            cand_layer = int(w.get("layer", 0))
        except Exception:
            continue
        if cand_pid != pid or cand_wid <= 0 or cand_wid == window_id or cand_wid in seen_cand:
            continue
        seen_cand.add(cand_wid)
        if cand_layer == 101:
            layer_prio = 0
        elif cand_layer >= 100:
            layer_prio = 1
        elif cand_layer != 0:
            layer_prio = 2
        else:
            layer_prio = 3
        popup_candidates.append((layer_prio, -cand_wid, cand_wid))

    popup_candidates.sort()
    first_popup_menu_shell: Optional[Tuple[List[Dict[str, Any]], int]] = None

    for _, _, cand_wid in popup_candidates:
        checked.append(cand_wid)
        try:
            pop_state = cua.get_elements(
                pid,
                cand_wid,
                max_depth=14,
                max_elements=MENU_READ_MAX_ELEMENTS,
                timeout_ms=4000,
            )
            pop_els = list(pop_state.get("elements") or [])
            if not parse_folder_menu_items(pop_els) and pop_state.get("truncated"):
                pop_state = cua.get_elements(
                    pid,
                    cand_wid,
                    max_depth=14,
                    max_elements=MENU_READ_FALLBACK_MAX_ELEMENTS,
                    timeout_ms=4000,
                )
                pop_els = list(pop_state.get("elements") or [])
            if parse_folder_menu_items(pop_els):
                return pop_els, cand_wid, checked
            if first_popup_menu_shell is None and find_element(pop_els, roles=("AXMenu",)):
                first_popup_menu_shell = (pop_els, cand_wid)
        except Exception:
            continue

    checked.append(window_id)
    menu_state = cua.get_elements(
        pid,
        window_id,
        max_depth=16,
        max_elements=MENU_READ_MAX_ELEMENTS,
        timeout_ms=5000,
    )
    els = list(menu_state.get("elements") or [])
    if not parse_folder_menu_items(els) and menu_state.get("truncated"):
        menu_state = cua.get_elements(
            pid,
            window_id,
            max_depth=16,
            max_elements=MENU_READ_FALLBACK_MAX_ELEMENTS,
            timeout_ms=5000,
        )
        els = list(menu_state.get("elements") or [])
    if parse_folder_menu_items(els):
        return els, window_id, checked

    if first_popup_menu_shell is not None and not find_element(els, roles=("AXMenu",)):
        return first_popup_menu_shell[0], first_popup_menu_shell[1], checked

    return els, window_id, checked


def _open_folder_menu_items(
    cua: CuaClient,
    pid: int,
    window_id: int,
    els: List[Dict[str, Any]],
    attempts: int = 3,
    *,
    poll_timeout_sec: float = 1.5,
    poll_interval_sec: float = 0.05,
) -> List[Dict[str, Any]]:
    """
    Open Gemini.app's Connected Folders `NSMenu` asynchronously and read its folder items concurrently:
      - Pressing `ConnectedFolderInputChip` enters AppKit `NSEventTrackingRunLoopMode`, blocking synchronous
        AXPress calls until menu dismissal or `-25204` (`kAXErrorCannotComplete`, ~3.5s).
      - Fires `cua.click_token(..., allow_ax_25204=True)` on a daemon background thread while polling
        `_cua_read_open_menu_elements` on the main thread so items are captured immediately as soon as the
        popup window materializes.
      - Gracefully backs off and retries when `cua-driver` reports transient `user_busy`.
    """
    attempt = 1
    busy_retries_left = CUA_USER_BUSY_MAX_RETRIES
    max_attempts = max(1, int(attempts))

    while attempt <= max_attempts:
        folder_btn = find_folder_chip_button(els)
        if folder_btn is None:
            break

        click_state: Dict[str, Any] = {
            "done_at": None,
            "user_busy": False,
            "fatal_error": None,
        }
        done_evt = threading.Event()
        btn_token = folder_btn["element_token"]

        def _async_press_worker(tok: str = btn_token, st_box: Dict[str, Any] = click_state, ev: threading.Event = done_evt) -> None:
            try:
                res = cua.click_token(
                    pid,
                    window_id,
                    tok,
                    allow_ax_25204=True,
                    post_action_wait="none",
                    user_busy_retries=0,
                )
                if _is_cua_user_busy_payload(res):
                    st_box["user_busy"] = True
            except DelegateError as exc:
                if _is_cua_user_busy_error(exc):
                    st_box["user_busy"] = True
                elif "-25204" not in str(exc):
                    st_box["fatal_error"] = exc
            except Exception as exc:  # pragma: no cover
                st_box["fatal_error"] = exc
            finally:
                st_box["done_at"] = time.monotonic()
                ev.set()

        click_thread = threading.Thread(
            target=_async_press_worker,
            name=f"gemini-folder-menu-click-{pid}-{attempt}",
            daemon=True,
        )
        cua.register_pending_menu_click(click_thread)
        click_thread.start()

        # Yield up to 40ms so fast synchronous mocks complete before poll #1 while blocking
        # NSEventTrackingRunLoopMode presses continue running concurrently in the background.
        done_evt.wait(timeout=0.04)

        poll_deadline = time.monotonic() + max(0.1, float(poll_timeout_sec))
        post_done_reads = 0
        polls = 0
        last_menu_els: List[Dict[str, Any]] = []
        last_menu_wid = window_id

        while polls < 40:
            polls += 1
            if click_state["fatal_error"] is not None:
                err = click_state["fatal_error"]
                if isinstance(err, BaseException):
                    raise err
            if click_state["user_busy"]:
                break

            was_done_before_read = done_evt.is_set()
            last_menu_els, last_menu_wid, _ = _cua_read_open_menu_elements(cua, pid, window_id)
            items = parse_folder_menu_items(last_menu_els)
            if items:
                if last_menu_wid != window_id:
                    for it in items:
                        it["menu_window_id"] = last_menu_wid
                return items

            if click_state["fatal_error"] is not None:
                err = click_state["fatal_error"]
                if isinstance(err, BaseException):
                    raise err
            if click_state["user_busy"]:
                break

            now = time.monotonic()
            if now >= poll_deadline:
                break

            if was_done_before_read:
                post_done_reads += 1
                done_at = click_state["done_at"] or now
                if post_done_reads >= 2 or (now - float(done_at)) >= 0.2 * attempt:
                    break
                time.sleep(min(float(poll_interval_sec), max(0.01, poll_deadline - now)))
            else:
                done_evt.wait(timeout=min(float(poll_interval_sec), max(0.01, poll_deadline - now)))

        if click_state["user_busy"]:
            cua.cleanup_pending_menu_clicks(timeout=0.2)
            if busy_retries_left > 0:
                busy_retries_left -= 1
                time.sleep(CUA_USER_BUSY_RETRY_DELAY_SEC)
                els = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]
                continue
            raise DelegateError(
                "cua-driver could not open Connected Folders menu because user input remained busy (user_busy).",
                code="CUA_USER_BUSY",
                details={"pid": pid, "window_id": window_id, "attempts": attempt},
            )

        _dismiss_open_menu_if_any(cua, pid, last_menu_wid, existing_elements=last_menu_els)
        if last_menu_wid != window_id:
            _dismiss_open_menu_if_any(cua, pid, window_id)
        cua.cleanup_pending_menu_clicks(timeout=0.2)
        if attempt < max_attempts:
            time.sleep(0.2)
            els = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)["elements"]
        attempt += 1

    return []


def _cua_verify_folder_mounted(
    cua: CuaClient,
    pid: int,
    window_id: int,
    *,
    prev_label: Optional[str],
    timeout_sec: float = 1.5,
) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    deadline = time.monotonic() + timeout_sec
    last_els: List[Dict[str, Any]] = []
    while True:
        st = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)
        last_els = st["elements"]
        rem = find_element(last_els, roles=("AXButton",), labels=REMOVE_BTN_LABELS)
        chip = find_folder_chip_button(last_els)
        lbl = _folder_chip_label(chip)
        if rem and chip and lbl and lbl not in FOLDER_BTN_LABELS and (prev_label is None or lbl != prev_label):
            return lbl, last_els
        if time.monotonic() >= deadline:
            return None, last_els
        time.sleep(0.15)


def _cua_mount_folders(
    cua: CuaClient,
    pid: int,
    window_id: int,
    els: List[Dict[str, Any]],
    resolve_targets: Any,
) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], List[Dict[str, Any]]]:
    live_items = _open_folder_menu_items(cua, pid, window_id, els)
    if not live_items:
        raise DelegateError("Could not read Connected Folders menu items from Gemini.app.", code="FOLDER_MENU_EMPTY")

    clean_live = [{"name": it["name"], "path": it["path"], "resolved_path": it["resolved_path"]} for it in live_items]
    try:
        unique_needed = resolve_targets(live_items)
    except Exception:
        for pwid in {
            int(it["menu_window_id"])
            for it in live_items
            if it.get("menu_window_id") is not None and int(it["menu_window_id"]) != int(window_id)
        }:
            _dismiss_open_menu_if_any(cua, pid, pwid)
        raise

    first = unique_needed[0]
    mounted_folders: List[Dict[str, str]] = []
    cua.click_token(pid, int(first.get("menu_window_id", window_id)), first["element_token"], post_action_wait="none")
    cua.cleanup_pending_menu_clicks(timeout=0.25)
    chip_label, cur_els = _cua_verify_folder_mounted(cua, pid, window_id, prev_label=None, timeout_sec=1.5)
    if chip_label is None:
        _dismiss_open_menu_if_any(cua, pid, window_id, existing_elements=cur_els)
        retry_items = _open_folder_menu_items(cua, pid, window_id, cur_els)
        retry_target = next((m for m in retry_items if m["resolved_path"] == first["resolved_path"]), None)
        if not retry_target:
            raise DelegateError(
                f"Clicked Connected Folder '{first['path']}', but it did not mount and could not be re-located.",
                code="FOLDER_MOUNT_UNVERIFIED",
            )
        cua.click_token(
            pid, int(retry_target.get("menu_window_id", window_id)), retry_target["element_token"], post_action_wait="none"
        )
        cua.cleanup_pending_menu_clicks(timeout=0.25)
        chip_label, cur_els = _cua_verify_folder_mounted(cua, pid, window_id, prev_label=None, timeout_sec=1.5)
        if chip_label is None:
            raise DelegateError(
                f"Clicked Connected Folder '{first['path']}', but Gemini.app did not attach it.",
                code="FOLDER_MOUNT_UNVERIFIED",
            )
    mounted_folders.append({"name": first["name"], "path": first["path"], "resolved_path": first["resolved_path"]})
    prev_label = chip_label

    for extra in unique_needed[1:]:
        mitems = _open_folder_menu_items(cua, pid, window_id, cur_els)
        if not mitems:
            raise DelegateError(
                f"Could not re-open Connected Folders menu for extra folder: {extra['path']}",
                code="FOLDER_MENU_EMPTY",
            )
        target_item = next((m for m in mitems if m["resolved_path"] == extra["resolved_path"]), None)
        if not target_item:
            raise DelegateError(f"Extra folder disappeared from menu: {extra['path']}", code="EXTRA_FOLDER_MISSING")
        cua.click_token(
            pid, int(target_item.get("menu_window_id", window_id)), target_item["element_token"], post_action_wait="none"
        )
        cua.cleanup_pending_menu_clicks(timeout=0.25)
        new_label, cur_els = _cua_verify_folder_mounted(cua, pid, window_id, prev_label=prev_label, timeout_sec=1.5)
        if new_label is None:
            raise DelegateError(
                f"Clicked extra Connected Folder '{extra['path']}', but Gemini.app did not attach it.",
                code="FOLDER_MOUNT_UNVERIFIED",
            )
        prev_label = new_label
        mounted_folders.append(
            {"name": target_item["name"], "path": target_item["path"], "resolved_path": target_item["resolved_path"]}
        )

    return clean_live, mounted_folders, cur_els


# ---------------------------------------------------------------------------
# Virtual Display (`agent_display` / `CGVirtualDisplay`) Workspace & Rescue
# ---------------------------------------------------------------------------


def load_virtual_display_state(path: Optional[Path] = None) -> Dict[str, Any]:
    vd_path = path if path is not None else _resolve_virtual_display_state_file()
    if not vd_path.exists():
        return {"active": False}
    try:
        raw = json.loads(vd_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return dict(raw)
    except Exception:
        pass
    return {"active": False}


def save_virtual_display_state(state: Dict[str, Any], path: Optional[Path] = None) -> Path:
    vd_path = path if path is not None else _resolve_virtual_display_state_file()
    payload = dict(state)
    payload["updated_at"] = round(time.time(), 3)
    atomic_write_text(vd_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return vd_path


def _is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or int(pid) <= 1:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _stop_virtual_display_keepalive_process(pid: Optional[int]) -> bool:
    if not _is_pid_alive(pid):
        return False
    assert pid is not None
    try:
        os.kill(int(pid), signal.SIGTERM)
        return True
    except OSError:
        return False


def _start_virtual_display_keepalive_process(
    cua_bin: Optional[str],
    *,
    session: str = DEFAULT_AGENT_DISPLAY_SESSION,
    interval_sec: float = AGENT_DISPLAY_KEEPALIVE_INTERVAL_SEC,
) -> Optional[int]:
    if not cua_bin:
        return None
    bin_name = Path(cua_bin).name.lower()
    if "cua-driver" not in bin_name:
        return None
    env = dict(os.environ)
    src_parent = str(Path(__file__).resolve().parents[1])
    existing_pp = env.get("PYTHONPATH", "")
    if src_parent not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{src_parent}{os.pathsep}{existing_pp}" if existing_pp else src_parent
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "gemini_app_delegate.cli",
                "display",
                "_keepalive",
                "--session",
                session,
                "--interval",
                str(float(interval_sec)),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
        return int(proc.pid)
    except Exception:
        return None


def _run_virtual_display_keepalive_loop(
    cua: CuaClient,
    *,
    session: str = DEFAULT_AGENT_DISPLAY_SESSION,
    interval_sec: float = AGENT_DISPLAY_KEEPALIVE_INTERVAL_SEC,
) -> int:
    """
    Lightweight background TTL refresher for `display on`:
    Periodically calls `agent_display({action:"list", session:"gemini-agent-display"})` every ~180s
    so `cua-driver`'s 5-minute session idle sweep does not tear down the virtual display mid-movie.
    Exits automatically as soon as `virtual_display.json` marks `active: false` or the display disappears.
    """
    sleep_step = max(5.0, float(interval_sec))
    my_pid = os.getpid()
    while True:
        time.sleep(sleep_step)
        st = load_virtual_display_state()
        if not st.get("active"):
            return 0
        rec_pid = st.get("keepalive_pid")
        if rec_pid and int(rec_pid) != my_pid:
            return 0
        try:
            displays = cua.list_agent_displays(session=session)
            if not displays:
                return 0
        except Exception:
            return 0


def _touch_persistent_virtual_display_ttl(cua: CuaClient) -> Optional[List[Dict[str, Any]]]:
    """
    Zero-cost O(1) disk check: when a persistent virtual display is recorded in `virtual_display.json`,
    send a quick `agent_display({action:"list", session:"gemini-agent-display"})` call to renew
    `cua-driver`'s 5-minute session idle TTL. Does nothing when `virtual_display.json` does not exist.
    """
    vd_path = _resolve_virtual_display_state_file()
    if not vd_path.exists():
        return None
    st = load_virtual_display_state(vd_path)
    if not st.get("active"):
        return None
    sess = str(st.get("session") or DEFAULT_AGENT_DISPLAY_SESSION)
    try:
        displays = cua.list_agent_displays(session=sess)
        return displays
    except Exception:
        return None


def _window_bounds_on_display(win_bounds: Optional[Dict[str, Any]], disp: Dict[str, Any]) -> bool:
    if not isinstance(win_bounds, dict) or not isinstance(disp, dict):
        return False
    try:
        wx = float(win_bounds.get("x", 0.0))
        wy = float(win_bounds.get("y", 0.0))
        ww = max(0.0, float(win_bounds.get("w", win_bounds.get("width", 0.0))))
        wh = max(0.0, float(win_bounds.get("h", win_bounds.get("height", 0.0))))
        dx = float(disp.get("x", 0.0))
        dy = float(disp.get("y", 0.0))
        dw = float(disp.get("width", disp.get("w", 0.0)))
        dh = float(disp.get("height", disp.get("h", 0.0)))
    except Exception:
        return False
    if dw <= 0 or dh <= 0:
        return False
    cx = wx + (ww / 2.0 if ww > 0 else 10.0)
    cy = wy + (wh / 2.0 if wh > 0 else 10.0)
    return (dx <= cx < dx + dw) and (dy <= cy < dy + dh)


def _compute_parked_window_frame(
    orig_bounds: Optional[Dict[str, Any]],
    disp: Dict[str, Any],
) -> Dict[str, int]:
    dx = int(round(float(disp.get("x", 0.0))))
    dy = int(round(float(disp.get("y", 0.0))))
    dw = max(640, int(round(float(disp.get("width", disp.get("w", DEFAULT_AGENT_DISPLAY_WIDTH))))))
    dh = max(480, int(round(float(disp.get("height", disp.get("h", DEFAULT_AGENT_DISPLAY_HEIGHT))))))

    orig_w = int(round(float((orig_bounds or {}).get("w", (orig_bounds or {}).get("width", 1200))))) or 1200
    orig_h = int(round(float((orig_bounds or {}).get("h", (orig_bounds or {}).get("height", 820))))) or 820

    inset_x = min(40, max(16, dw // 24))
    inset_y = min(36, max(16, dh // 24))
    avail_w = max(480, dw - 2 * inset_x)
    avail_h = max(360, dh - 2 * inset_y)
    target_w = min(avail_w, max(min(960, avail_w), orig_w))
    target_h = min(avail_h, max(min(680, avail_h), orig_h))
    return {
        "x": dx + inset_x,
        "y": dy + inset_y,
        "w": target_w,
        "h": target_h,
    }


def _verify_extended_virtual_display_not_mirrored(
    cua: CuaClient,
    disp: Dict[str, Any],
    *,
    orig_bounds: Optional[Dict[str, Any]],
    created_now: bool,
    session: str,
) -> None:
    """
    Guard against `trycua/cua#9185` on older `cua-driver <= 0.73` builds where `agent_display create`
    mirrored the built-in screen at `(0, 0)` instead of extending the desktop.
    """
    try:
        dx = float(disp.get("x", 0.0))
        dy = float(disp.get("y", 0.0))
    except Exception:
        return
    if dx != 0.0 or dy != 0.0:
        return
    # If an external/built-in primary monitor already hosts Gemini near >=0, an extended display cannot sit at (0, 0).
    orig_w, _ = _bounds_wh(orig_bounds)
    if orig_w > 0:
        if created_now and disp.get("display_id") is not None:
            try:
                cua.remove_agent_display(int(disp["display_id"]), session=session)
            except Exception:
                pass
        raise DelegateError(
            "Created virtual display reported origin (0, 0), indicating main-display mirroring (cua-driver issue #9185). "
            "Removed virtual display immediately to protect your screen resolution; upgrade cua-driver to >= 0.86.0.",
            code="VIRTUAL_DISPLAY_MIRRORED_UNSAFE",
            details={"display": disp},
        )


def enable_virtual_display(
    cua: CuaClient,
    *,
    width: int = DEFAULT_AGENT_DISPLAY_WIDTH,
    height: int = DEFAULT_AGENT_DISPLAY_HEIGHT,
    name: str = DEFAULT_AGENT_DISPLAY_NAME,
    session: str = DEFAULT_AGENT_DISPLAY_SESSION,
    spawn_keepalive: bool = False,
    night_mode: bool = False,
    dim: bool = False,
) -> Dict[str, Any]:
    """
    `gemini-app-delegate display on`:
    Idempotently create or reuse a persistent `cua-driver` `agent_display`, record Gemini.app's
    original window frame into `~/.cache/gemini-app-delegate/virtual_display.json`, and silently
    move Gemini.app onto the virtual display via `set_window_frame` without stealing focus or
    switching Display 1's active Space.
    """
    try:
        with dispatch_lock():
            existing_state = load_virtual_display_state()
            existing_displays = cua.list_agent_displays(session=session)
            reused_display = bool(existing_displays)
            if existing_displays:
                disp = existing_displays[0]
            else:
                disp = cua.create_agent_display(width=width, height=height, name=name, session=session)

            try:
                pid, window_id, win_info = _find_gemini_window_waiting_lease(cua)
                cur_bounds = dict(win_info.get("bounds") or {})
                _verify_extended_virtual_display_not_mirrored(
                    cua,
                    disp,
                    orig_bounds=cur_bounds,
                    created_now=not reused_display,
                    session=session,
                )

                already_on_vd = _window_bounds_on_display(cur_bounds, disp)
                saved_orig = existing_state.get("original_bounds")
                saved_w, _ = _bounds_wh(saved_orig)
                cur_w, _ = _bounds_wh(cur_bounds)
                if already_on_vd and saved_w > 0:
                    original_bounds = dict(saved_orig)
                else:
                    original_bounds = cur_bounds if cur_w > 0 else {"x": 80, "y": 80, "w": 1200, "h": 820}

                parked = _compute_parked_window_frame(original_bounds, disp)
                with native_ax.session_focus_guard(pid):
                    cua.set_window_frame(
                        pid,
                        window_id,
                        parked["x"],
                        parked["y"],
                        parked["w"],
                        parked["h"],
                        session=session,
                    )
            except Exception as setup_exc:
                already_removed = isinstance(setup_exc, DelegateError) and setup_exc.code == "VIRTUAL_DISPLAY_MIRRORED_UNSAFE"
                if not reused_display and not already_removed and disp.get("display_id") is not None:
                    try:
                        cua.remove_agent_display(int(disp["display_id"]), session=session)
                    except Exception:
                        pass
                raise

            try:
                v_pid, v_wid, v_win = cua.find_gemini_window()
            except Exception:
                v_pid, v_wid, v_win = pid, window_id, win_info

            keepalive_pid = existing_state.get("keepalive_pid")
            if not _is_pid_alive(keepalive_pid):
                keepalive_pid = None
            if spawn_keepalive and keepalive_pid is None:
                keepalive_pid = _start_virtual_display_keepalive_process(cua.binary, session=session)

            night_info: Optional[Dict[str, Any]] = None
            if night_mode:
                night_info = enable_night_mode(dim=dim, source="display")

            state_payload: Dict[str, Any] = {
                "active": True,
                "session": session,
                "display_id": int(disp["display_id"]),
                "display": disp,
                "pid": v_pid,
                "window_id": v_wid,
                "original_bounds": original_bounds,
                "parked_bounds": parked,
                "reused_existing_display": reused_display,
                "keepalive_pid": keepalive_pid,
                "enabled_at": existing_state.get("enabled_at") if existing_state.get("active") else round(time.time(), 3),
            }
            state_path = save_virtual_display_state(state_payload)
            out: Dict[str, Any] = {
                "ok": True,
                "action": "on",
                "active": True,
                "reused_existing_display": reused_display,
                "session": session,
                "display_id": int(disp["display_id"]),
                "display": disp,
                "gemini_window": {
                    "pid": v_pid,
                    "window_id": v_wid,
                    "bounds": v_win.get("bounds") or parked,
                    "on_current_space": v_win.get("on_current_space"),
                    "is_on_screen": v_win.get("is_on_screen"),
                    "on_virtual_display": _window_bounds_on_display(v_win.get("bounds") or parked, disp),
                },
                "original_bounds": original_bounds,
                "parked_bounds": parked,
                "keepalive_pid": keepalive_pid,
                "state_file": str(state_path),
            }
            if night_info is not None:
                out["night_mode"] = night_info
            return out
    finally:
        if cua.session != session:
            cua.end_session()
        else:
            cua.cleanup_pending_menu_clicks(timeout=0.15)


def inspect_virtual_display_status(
    cua: CuaClient,
    *,
    session: str = DEFAULT_AGENT_DISPLAY_SESSION,
) -> Dict[str, Any]:
    """
    `gemini-app-delegate display status`:
    List active `agent_display` virtual displays (simultaneously renewing the named session's
    5-minute idle TTL) and check whether Gemini.app is currently parked on an active virtual display.
    """
    config = load_accounts_config()
    saved = load_virtual_display_state()
    eff_session = str(saved.get("session") or session or DEFAULT_AGENT_DISPLAY_SESSION)
    try:
        displays = cua.list_agent_displays(session=eff_session)
        gem_win: Optional[Dict[str, Any]] = None
        on_vd = False
        hosting_display_id: Optional[int] = None
        try:
            pid, wid, win_info = _find_gemini_window_waiting_lease(cua, timeout_sec=5.0)
            bounds = win_info.get("bounds")
            for d in displays:
                if _window_bounds_on_display(bounds, d):
                    on_vd = True
                    if d.get("display_id") is not None:
                        hosting_display_id = int(d["display_id"])
                    break
            gem_win = {
                "pid": pid,
                "window_id": wid,
                "bounds": bounds,
                "on_current_space": win_info.get("on_current_space"),
                "is_on_screen": win_info.get("is_on_screen"),
                "on_virtual_display": on_vd,
                "hosting_display_id": hosting_display_id,
            }
        except DelegateError:
            gem_win = None

        expired_by_ttl = bool(saved.get("active") and not displays)
        ka_pid = saved.get("keepalive_pid")
        ka_alive = _is_pid_alive(ka_pid)
        return {
            "ok": True,
            "action": "status",
            "active": bool(displays),
            "expired_by_ttl": expired_by_ttl,
            "session": eff_session,
            "virtual_display_mode": config.get("virtual_display_mode", DEFAULT_VIRTUAL_DISPLAY_MODE),
            "displays": displays,
            "gemini_window": gem_win,
            "original_bounds": saved.get("original_bounds"),
            "parked_bounds": saved.get("parked_bounds"),
            "keepalive_pid": ka_pid if ka_alive else None,
            "keepalive_running": ka_alive,
            "state_file": str(_resolve_virtual_display_state_file()),
        }
    finally:
        if cua.session != eff_session:
            cua.end_session()
        else:
            cua.cleanup_pending_menu_clicks(timeout=0.15)


def disable_virtual_display(
    cua: CuaClient,
    *,
    session: str = DEFAULT_AGENT_DISPLAY_SESSION,
) -> Dict[str, Any]:
    """
    `gemini-app-delegate display off`:
    Stop any background keepalive worker, restore Gemini.app's main window back to its saved
    `original_bounds`, remove all active `agent_display` virtual displays in the named session,
    and close the persistent session cleanly.
    """
    saved = load_virtual_display_state()
    eff_session = str(saved.get("session") or session or DEFAULT_AGENT_DISPLAY_SESSION)
    stopped_keepalive = _stop_virtual_display_keepalive_process(saved.get("keepalive_pid"))
    restored_window = False
    removed_ids: List[int] = []

    try:
        with dispatch_lock():
            displays = cua.list_agent_displays(session=eff_session)
            orig_bounds = saved.get("original_bounds")
            orig_w, orig_h = _bounds_wh(orig_bounds, default_w=0.0, default_h=0.0)
            if isinstance(orig_bounds, dict) and orig_w > 0:
                try:
                    pid, wid, _ = _find_gemini_window_waiting_lease(cua, timeout_sec=5.0)
                    with native_ax.session_focus_guard(pid):
                        cua.set_window_frame(
                            pid,
                            wid,
                            float(orig_bounds.get("x", 80)),
                            float(orig_bounds.get("y", 80)),
                            orig_w if orig_w > 0 else 1200.0,
                            orig_h if orig_h > 0 else 820.0,
                            session=eff_session,
                        )
                    restored_window = True
                except Exception:
                    restored_window = False

            target_ids: List[int] = []
            for d in displays:
                if d.get("display_id") is not None:
                    did = int(d["display_id"])
                    if did not in target_ids:
                        target_ids.append(did)
            if not target_ids and saved.get("active") and saved.get("display_id") is not None:
                target_ids.append(int(saved["display_id"]))

            for did in target_ids:
                try:
                    cua.remove_agent_display(did, session=eff_session)
                    removed_ids.append(did)
                except Exception:
                    pass

            try:
                cua.call("end_session", {"session": eff_session}, timeout=5.0)
            except Exception:
                pass

            night_stopped = disable_night_mode(only_if_source="display")
            new_state = {
                "active": False,
                "session": eff_session,
                "original_bounds": orig_bounds,
                "removed_display_ids": removed_ids,
                "restored_window": restored_window,
                "keepalive_pid": None,
                "disabled_at": round(time.time(), 3),
            }
            state_path = save_virtual_display_state(new_state)
            out_off: Dict[str, Any] = {
                "ok": True,
                "action": "off",
                "active": False,
                "session": eff_session,
                "restored_window": restored_window,
                "original_bounds": orig_bounds,
                "removed_display_ids": removed_ids,
                "stopped_keepalive": stopped_keepalive,
                "state_file": str(state_path),
            }
            if night_stopped.get("stopped_caffeinate") or night_stopped.get("restored_displays"):
                out_off["night_mode"] = night_stopped
            return out_off
    finally:
        cua.end_session(force=cua.session == eff_session)


# ---------------------------------------------------------------------------
# Overnight Night Mode (`caffeinate -d -i` + optional brightness dim/restore)
# & silent Screen Unlock Waiter
# ---------------------------------------------------------------------------


def load_night_mode_state(path: Optional[Path] = None) -> Dict[str, Any]:
    target = path or _resolve_night_mode_state_file()
    if not target.exists():
        return {"active": False}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"active": False}
    except Exception:
        return {"active": False}


def save_night_mode_state(state: Dict[str, Any], path: Optional[Path] = None) -> Path:
    target = path or _resolve_night_mode_state_file()
    atomic_write_text(target, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return target


def _is_caffeinate_pid_alive(pid: Optional[int]) -> bool:
    if not _is_pid_alive(pid):
        return False
    assert pid is not None
    try:
        proc = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        comm = (proc.stdout or "").strip().lower()
        return proc.returncode == 0 and comm.endswith("caffeinate")
    except Exception:
        return False


def _stop_managed_caffeinate(pid: Optional[int]) -> bool:
    if not _is_caffeinate_pid_alive(pid):
        return False
    assert pid is not None
    try:
        os.kill(int(pid), signal.SIGTERM)
        return True
    except OSError:
        return False


def _start_managed_caffeinate() -> int:
    """
    Launch `caffeinate -d -i` in a detached session to keep both displays and system from
    idle-sleeping during unattended overnight runs. Deliberately omits `-u` so a sleeping
    display is NEVER forcibly woken up.
    """
    if not Path(CAFFEINATE_BIN).is_file():
        raise DelegateError(
            f"Could not find macOS caffeinate binary at '{CAFFEINATE_BIN}'.",
            code="CAFFEINATE_NOT_FOUND",
        )
    proc = subprocess.Popen(
        [CAFFEINATE_BIN, "-d", "-i"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return int(proc.pid)


def _read_screen_lock_policy() -> Optional[str]:
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            ["sysadminctl", "-screenLock", "status"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        for line in combined.splitlines():
            if "screenLock" in line:
                return line.split("]", 1)[-1].strip()
        return combined[:160] if combined else None
    except Exception:
        return None


def _is_night_wake_watcher_alive(pid: Optional[int], *, token: Optional[str] = None) -> bool:
    if not _is_pid_alive(pid):
        return False
    assert pid is not None
    try:
        proc = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "args="],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        args_line = (proc.stdout or "").strip()
        if proc.returncode != 0 or "_wake_watch" not in args_line or "gemini_app_delegate" not in args_line:
            return False
        if token and token not in args_line:
            return False
        return True
    except Exception:
        return False


def _stop_managed_wake_watcher(pid: Optional[int]) -> bool:
    if pid is None or int(pid) == os.getpid():
        return False
    if not _is_night_wake_watcher_alive(pid):
        return False
    try:
        os.kill(int(pid), signal.SIGTERM)
        return True
    except OSError:
        return False


def _start_night_wake_watcher(
    *,
    token: str,
    grace_sec: float = NIGHT_WAKE_GRACE_SEC,
    poll_interval: float = NIGHT_WAKE_POLL_INTERVAL_SEC,
) -> Optional[int]:
    env = dict(os.environ)
    src_parent = str(Path(__file__).resolve().parents[1])
    existing_pp = env.get("PYTHONPATH", "")
    if src_parent not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{src_parent}{os.pathsep}{existing_pp}" if existing_pp else src_parent
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "gemini_app_delegate.cli",
                "night",
                "_wake_watch",
                "--token",
                str(token),
                "--grace-sec",
                str(float(grace_sec)),
                "--poll-interval",
                str(float(poll_interval)),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
        return int(proc.pid)
    except Exception:
        return None


def _run_night_wake_watch_loop(
    *,
    token: str,
    grace_sec: float = NIGHT_WAKE_GRACE_SEC,
    idle_arm_sec: float = NIGHT_WAKE_IDLE_ARM_SEC,
    idle_wake_sec: float = NIGHT_WAKE_IDLE_TRIGGER_SEC,
    poll_interval: float = NIGHT_WAKE_POLL_INTERVAL_SEC,
) -> int:
    """
    Background HID idle watcher for `night on --dim`:
    Monitors `IOKit IOHIDSystem/HIDIdleTime` (immune to agent `AXPress` / `cua-driver` calls).
    Once armed (user walked away so idle >= `idle_arm_sec` or past `grace_sec` with idle >= 2s),
    any real mouse, trackpad, or keyboard activity dropping idle below `idle_wake_sec` immediately
    restores saved display brightness and stops `caffeinate -d -i` via `disable_night_mode`.
    """
    step = max(0.1, float(poll_interval))
    grace = max(0.0, float(grace_sec))
    arm_sec = max(1.0, float(idle_arm_sec))
    wake_sec = max(0.2, float(idle_wake_sec))
    started = time.monotonic()
    armed = False
    prev_idle: Optional[float] = None
    while True:
        st = load_night_mode_state()
        if not st.get("active") or str(st.get("session_token") or "") != str(token):
            return 0
        cur_idle = native_ax.get_hid_idle_seconds()
        if cur_idle is not None and cur_idle >= 0.0:
            elapsed = time.monotonic() - started
            if not armed:
                if cur_idle >= arm_sec or (elapsed >= grace and prev_idle is not None and cur_idle >= 2.0):
                    armed = True
            else:
                if cur_idle < wake_sec and prev_idle is not None and (
                    prev_idle >= max(2.0, arm_sec - 1.0) or cur_idle < prev_idle - 1.0
                ):
                    disable_night_mode(only_if_token=token)
                    return 0
            prev_idle = cur_idle
        time.sleep(step)


def enable_night_mode(
    *,
    dim: bool = False,
    source: str = "cli",
    wake_on_input: Optional[bool] = None,
    grace_sec: float = NIGHT_WAKE_GRACE_SEC,
) -> Dict[str, Any]:
    """
    `gemini-app-delegate night on [--dim] [--wake-on-input | --no-wake-on-input]`:
    Refuses with `SCREEN_LOCKED` if macOS is already locked (never wakes the screen!).
    Holds a managed `caffeinate -d -i` assertion so idle display sleep does not trigger
    screen lock. When `dim=True`, snapshots current `DisplayServices` brightness, sets
    controllable online displays to `0.0`, and enables `--wake-on-input` by default so
    moving the mouse/trackpad or pressing a key restores brightness automatically.
    """
    lock_state = native_ax.get_screen_lock_state()
    if lock_state.get("locked"):
        raise build_screen_locked_error(lock_state)

    existing = load_night_mode_state()
    existing_pid = existing.get("caffeinate_pid")
    reused_caffeinate = _is_caffeinate_pid_alive(existing_pid)
    if reused_caffeinate:
        caf_pid = int(existing_pid)
        eff_source = str(existing.get("source") or source)
    else:
        caf_pid = _start_managed_caffeinate()
        eff_source = source

    session_token = (
        str(existing.get("session_token"))
        if existing.get("active") and existing.get("session_token")
        else secrets.token_hex(6)
    )
    eff_wake_on_input = bool(
        (dim or existing.get("wake_on_input")) if (wake_on_input is None and existing.get("active"))
        else (dim if wake_on_input is None else wake_on_input)
    )

    saved_brightness: Dict[str, float] = dict(existing.get("saved_brightness") or {}) if existing.get("active") else {}
    dimmed_displays: List[Dict[str, Any]] = []
    warnings: List[str] = []

    if dim:
        displays = native_ax.get_display_brightness_states()
        any_external_dimmed = False
        for d in displays:
            if not d.get("can_change_brightness"):
                continue
            did = int(d["display_id"])
            key = str(did)
            cur_b = d.get("brightness")
            if key not in saved_brightness and cur_b is not None:
                saved_brightness[key] = float(cur_b)
            ok = native_ax.set_display_brightness(did, 0.0)
            if ok and not d.get("builtin"):
                any_external_dimmed = True
            dimmed_displays.append(
                {
                    "display_id": did,
                    "builtin": bool(d.get("builtin")),
                    "previous_brightness": saved_brightness.get(key, cur_b),
                    "target_brightness": 0.0,
                    "dimmed": ok,
                }
            )
        if any_external_dimmed:
            warnings.append(
                "External monitors may still emit minimum backlight glow at brightness 0%; "
                "use the monitor hardware power button or display blanking (e.g. BetterDisplay) for pitch black."
            )

    lock_policy = _read_screen_lock_policy()
    if lock_policy and "immediate" in lock_policy.lower():
        warnings.append(
            "Screen lock delay is immediate: do NOT run `pmset displaysleepnow` while night mode is active, "
            "or macOS will immediately engage the password lock screen and block AX."
        )

    old_wake_pid = existing.get("wake_watcher_pid")
    wake_watcher_pid: Optional[int] = None
    if eff_wake_on_input:
        if _is_night_wake_watcher_alive(old_wake_pid, token=session_token):
            wake_watcher_pid = int(old_wake_pid)
        else:
            if old_wake_pid:
                _stop_managed_wake_watcher(old_wake_pid)
            # Persist active state + token BEFORE spawning watcher so watcher doesn't self-exit immediately.
            save_night_mode_state(
                {
                    "active": True,
                    "session_token": session_token,
                    "source": eff_source,
                    "caffeinate_pid": caf_pid,
                    "wake_on_input": True,
                    "wake_watcher_pid": None,
                    "dim_requested": bool(dim or existing.get("dim_requested")) if existing.get("active") else bool(dim),
                    "saved_brightness": saved_brightness,
                    "screen_lock_policy": lock_policy,
                    "enabled_at": existing.get("enabled_at") if existing.get("active") else round(time.time(), 3),
                }
            )
            wake_watcher_pid = _start_night_wake_watcher(token=session_token, grace_sec=grace_sec)
    elif old_wake_pid:
        _stop_managed_wake_watcher(old_wake_pid)

    state_payload: Dict[str, Any] = {
        "active": True,
        "session_token": session_token,
        "source": eff_source,
        "caffeinate_pid": caf_pid,
        "wake_on_input": eff_wake_on_input,
        "wake_watcher_pid": wake_watcher_pid,
        "dim_requested": bool(dim or existing.get("dim_requested")) if existing.get("active") else bool(dim),
        "saved_brightness": saved_brightness,
        "screen_lock_policy": lock_policy,
        "enabled_at": existing.get("enabled_at") if existing.get("active") else round(time.time(), 3),
    }
    state_path = save_night_mode_state(state_payload)
    return {
        "ok": True,
        "action": "on",
        "active": True,
        "session_token": session_token,
        "source": eff_source,
        "reused_caffeinate": reused_caffeinate,
        "caffeinate_pid": caf_pid,
        "caffeinate_args": ["-d", "-i"],
        "wake_on_input": eff_wake_on_input,
        "wake_watcher_pid": wake_watcher_pid,
        "grace_sec": float(grace_sec),
        "dim_requested": bool(dim),
        "dimmed_displays": dimmed_displays,
        "saved_brightness": saved_brightness,
        "screen_lock_policy": lock_policy,
        "warnings": warnings,
        "state_file": str(state_path),
    }


def inspect_night_mode_status() -> Dict[str, Any]:
    saved = load_night_mode_state()
    caf_pid = saved.get("caffeinate_pid")
    caf_alive = _is_caffeinate_pid_alive(caf_pid)
    ww_pid = saved.get("wake_watcher_pid")
    ww_alive = _is_night_wake_watcher_alive(ww_pid, token=saved.get("session_token"))
    lock_state = native_ax.get_screen_lock_state()
    hid_idle = native_ax.get_hid_idle_seconds()
    return {
        "ok": True,
        "action": "status",
        "active": bool(saved.get("active") and caf_alive),
        "state_active_flag": bool(saved.get("active")),
        "source": saved.get("source"),
        "caffeinate_pid": int(caf_pid) if caf_alive else None,
        "caffeinate_running": caf_alive,
        "wake_on_input": bool(saved.get("wake_on_input")),
        "wake_watcher_pid": int(ww_pid) if ww_alive else None,
        "wake_watcher_running": ww_alive,
        "hid_idle_sec": round(float(hid_idle), 2) if hid_idle is not None else None,
        "screen_locked": bool(lock_state.get("locked")),
        "screen_lock": lock_state,
        "screen_lock_policy": saved.get("screen_lock_policy"),
        "saved_brightness": saved.get("saved_brightness") or {},
        "display_brightness": native_ax.get_display_brightness_states(),
        "state_file": str(_resolve_night_mode_state_file()),
    }


def disable_night_mode(
    *,
    only_if_source: Optional[str] = None,
    only_if_token: Optional[str] = None,
) -> Dict[str, Any]:
    saved = load_night_mode_state()
    if only_if_source and saved.get("source") != only_if_source:
        return {
            "ok": True,
            "action": "off",
            "skipped": True,
            "reason": "source_mismatch",
            "active": bool(saved.get("active") and _is_caffeinate_pid_alive(saved.get("caffeinate_pid"))),
            "stopped_caffeinate": False,
            "stopped_wake_watcher": False,
            "restored_displays": [],
            "state_file": str(_resolve_night_mode_state_file()),
        }
    if only_if_token and (not saved.get("active") or str(saved.get("session_token") or "") != str(only_if_token)):
        return {
            "ok": True,
            "action": "off",
            "skipped": True,
            "reason": "token_mismatch",
            "active": bool(saved.get("active") and _is_caffeinate_pid_alive(saved.get("caffeinate_pid"))),
            "stopped_caffeinate": False,
            "stopped_wake_watcher": False,
            "restored_displays": [],
            "state_file": str(_resolve_night_mode_state_file()),
        }

    stopped_caf = _stop_managed_caffeinate(saved.get("caffeinate_pid"))
    stopped_ww = _stop_managed_wake_watcher(saved.get("wake_watcher_pid"))
    saved_brightness = saved.get("saved_brightness") or {}
    restored_displays: List[Dict[str, Any]] = []
    if isinstance(saved_brightness, dict):
        for raw_id, prev_level in saved_brightness.items():
            try:
                did = int(raw_id)
                lvl = float(prev_level)
                ok = native_ax.set_display_brightness(did, lvl)
                restored_displays.append({"display_id": did, "brightness": lvl, "restored": ok})
            except Exception:
                continue

    new_state = {
        "active": False,
        "session_token": None,
        "source": None,
        "caffeinate_pid": None,
        "wake_on_input": False,
        "wake_watcher_pid": None,
        "saved_brightness": {},
        "stopped_caffeinate": stopped_caf,
        "stopped_wake_watcher": stopped_ww,
        "disabled_at": round(time.time(), 3),
    }
    state_path = save_night_mode_state(new_state)
    return {
        "ok": True,
        "action": "off",
        "active": False,
        "stopped_caffeinate": stopped_caf,
        "stopped_wake_watcher": stopped_ww,
        "restored_displays": restored_displays,
        "state_file": str(state_path),
    }


def wait_for_screen_unlock(
    *,
    timeout_sec: float = 0.0,
    poll_interval: float = 5.0,
    ensure_night: bool = False,
    dim: bool = False,
) -> Dict[str, Any]:
    """
    Silently wait until `CGSSessionScreenIsLocked` becomes `0` without waking any display
    or touching focus. When unlocked and `ensure_night=True`, starts `caffeinate -d -i`
    (never `-u`) so the session does not idle-lock again.
    """
    step = max(0.5, float(poll_interval))
    timeout = max(0.0, float(timeout_sec))
    started = time.monotonic()
    polls = 0
    while True:
        polls += 1
        lock_state = native_ax.get_screen_lock_state()
        if not lock_state.get("locked"):
            night_info: Optional[Dict[str, Any]] = None
            if ensure_night:
                night_info = enable_night_mode(dim=dim, source="wait-unlock")
            out: Dict[str, Any] = {
                "ok": True,
                "unlocked": True,
                "waited_sec": round(time.monotonic() - started, 2),
                "polls": polls,
                "screen_lock": lock_state,
            }
            if night_info is not None:
                out["night_mode"] = night_info
            return out
        elapsed = time.monotonic() - started
        if timeout > 0.0 and elapsed >= timeout:
            raise DelegateError(
                f"Timed out after {elapsed:.1f}s waiting for macOS screen unlock.",
                code="SCREEN_LOCK_WAIT_TIMEOUT",
                details={"waited_sec": round(elapsed, 2), "polls": polls, "screen_lock": lock_state},
            )
        sleep_for = step if timeout <= 0.0 else min(step, max(0.05, timeout - elapsed))
        time.sleep(sleep_for)


def validate_authorizable_folder_path(target_path: Any, *, allow_home: bool = False) -> Path:
    """Validate a target path for programmatic folder authorization, raising `DelegateError` on violation."""
    try:
        return native_ax.validate_folder_path_for_authorization(target_path, allow_home=allow_home)
    except RuntimeError as exc:
        raise _map_native_runtime_error(exc) from exc


def _authorize_single_folder_unlocked(
    cua: CuaClient,
    pid: int,
    window_id: int,
    win_info: Dict[str, Any],
    target_path: Path,
    *,
    allow_home: bool = False,
    account_email: Optional[str] = None,
) -> Dict[str, Any]:
    """Authorize `target_path` on the currently active Gemini.app account inside `dispatch_lock`."""
    resolved = validate_authorizable_folder_path(target_path, allow_home=allow_home)
    eff_acct = (account_email or load_accounts_state().get("active_account") or "").strip().lower() or None

    if _can_use_native_ax(win_info):
        try:
            with _make_native_session(pid) as nax:
                if not eff_acct:
                    try:
                        disc = nax.discover_accounts()
                        if disc.get("active_account"):
                            eff_acct = str(disc["active_account"]).strip().lower()
                            update_accounts_state_observation(
                                active_account=eff_acct,
                                discovered_accounts=disc.get("accounts"),
                            )
                    except Exception:
                        pass
                res = nax.authorize_folder_via_open_panel(resolved, allow_home=allow_home)
                clean_folders = list(res.get("folders") or [])
                _write_cached_folders(clean_folders, account=eff_acct)
                if res.get("added"):
                    _maybe_emit_peer_bus_event(
                        f"Authorized Connected Folder '{resolved}' on {eff_acct or 'active account'}",
                        workdir=resolved,
                    )
                return {
                    **res,
                    "account": eff_acct,
                    "backend": "native_ax",
                }
        except native_ax.NativeAXUnavailable:
            pass
        except DelegateError:
            raise
        except RuntimeError as exc:
            raise _map_native_runtime_error(exc) from exc

    # Off-Space or NativeAXUnavailable fallback: check idempotency via CUA first
    live_folders: List[Dict[str, str]] = []
    try:
        live_folders = _read_folders_for_current_account_unlocked(
            cua, pid, window_id, win_info, account_email=eff_acct
        )
    except Exception:
        live_folders = _read_cached_folders(account=eff_acct)

    matched = next((f for f in live_folders if f.get("resolved_path") == str(resolved)), None)
    if matched is not None:
        return {
            "already_authorized": True,
            "added": False,
            "target_path": str(resolved),
            "folder": matched,
            "folders": live_folders,
            "account": eff_acct,
            "backend": "cua_driver",
        }

    raise DelegateError(
        f"Programmatic NSOpenPanel folder authorization for '{resolved}' requires Gemini.app "
        "to be on the current macOS Space with Accessibility permission granted.",
        code="OPEN_PANEL_REQUIRES_CURRENT_SPACE",
        details={
            "target_path": str(resolved),
            "account": eff_acct,
            "on_current_space": win_info.get("on_current_space"),
        },
    )


def _authorize_missing_paths_unlocked(
    cua: CuaClient,
    pid: int,
    window_id: int,
    win_info: Dict[str, Any],
    *,
    required_paths: Sequence[Path],
    allow_home: bool,
    account_email: Optional[str],
) -> List[Dict[str, Any]]:
    """
    Authorize all uncovered paths in `required_paths` (shallowest first so authorizing `workdir`
    automatically covers nested `.gemini-handoff/<job_id>` directories without duplicate dialogs).
    """
    unique_candidates: List[Path] = []
    seen: set[str] = set()
    for rp in required_paths:
        validated = validate_authorizable_folder_path(rp, allow_home=allow_home)
        key = str(validated)
        if key not in seen:
            seen.add(key)
            unique_candidates.append(validated)
    unique_candidates.sort(key=lambda p: len(p.parts))

    cur_folders = _read_cached_folders(account=account_email)
    results: List[Dict[str, Any]] = []
    for cand in unique_candidates:
        covered = False
        if cur_folders:
            try:
                resolve_authorized_folder(cand, cur_folders, allow_home=allow_home)
                covered = True
            except DelegateError as exc:
                if exc.code not in ("FOLDER_NOT_AUTHORIZED", "HOME_MOUNT_REFUSED"):
                    raise
        if covered:
            continue
        auth_res = _authorize_single_folder_unlocked(
            cua,
            pid,
            window_id,
            win_info,
            cand,
            allow_home=allow_home,
            account_email=account_email,
        )
        cur_folders = list(auth_res.get("folders") or cur_folders)
        results.append(auth_res)
    return results


def add_authorized_folder(
    cua: CuaClient,
    target_path: Any,
    *,
    allow_home: bool = False,
    account: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Programmatically authorize `target_path` in Gemini.app's Connected Folders (`folders add <path>`)
    and atomically persist updated folders to both `folders_cache.json` and `accounts_state.json`.
    """
    resolved = validate_authorizable_folder_path(target_path, allow_home=allow_home)
    try:
        with dispatch_lock():
            if account and account.strip().lower() != "auto":
                pid, window_id, win_info, sw = _switch_account_unlocked(cua, account, force=False)
                eff_acct: Optional[str] = sw["active_account"]
            else:
                pid, window_id, win_info = _find_gemini_window_waiting_lease(cua)
                eff_acct = (load_accounts_state().get("active_account") or "").strip().lower() or None
            with native_ax.session_focus_guard(pid):
                return _authorize_single_folder_unlocked(
                    cua,
                    pid,
                    window_id,
                    win_info,
                    resolved,
                    allow_home=allow_home,
                    account_email=eff_acct,
                )
    finally:
        cua.end_session()


def read_authorized_folders(
    cua: CuaClient,
    *,
    force_refresh: bool = False,
    account: Optional[str] = None,
) -> List[Dict[str, str]]:
    st = load_accounts_state()
    eff_acct = (account or st.get("active_account") or "").strip().lower() or None
    if not force_refresh:
        cached_list = _read_cached_folders(account=eff_acct, require_fresh=True)
        if cached_list:
            return cached_list

    try:
        with dispatch_lock():
            pid, window_id, win_info = _find_gemini_window_waiting_lease(cua)
            with native_ax.session_focus_guard(pid):
                if _can_use_native_ax(win_info):
                    try:
                        with _make_native_session(pid) as nax:
                            we_opened_sidebar = False
                            try:
                                if not eff_acct:
                                    try:
                                        acct_btn = nax._find_account_menu_button()
                                        if acct_btn:
                                            nax.ax.release(acct_btn)
                                            disc = nax.discover_accounts()
                                            if disc.get("active_account"):
                                                eff_acct = str(disc["active_account"]).strip().lower()
                                                update_accounts_state_observation(
                                                    active_account=eff_acct,
                                                    discovered_accounts=disc.get("accounts"),
                                                )
                                    except Exception:
                                        pass
                                we_opened_sidebar = nax.prepare_new_task_view()
                                clean = nax.read_authorized_folders()
                                _write_cached_folders(clean, account=eff_acct)
                                return clean
                            finally:
                                nax.dismiss_open_menu_if_any()
                                nax.restore_sidebar(we_opened_sidebar)
                    except native_ax.NativeAXUnavailable:
                        pass
                    except DelegateError:
                        raise
                    except RuntimeError as exc:
                        raise _map_native_runtime_error(exc) from exc

                sidebar_was_open = False
                popup_menu_wid: Optional[int] = None
                try:
                    sidebar_was_open, els = _prepare_new_task_view(cua, pid, window_id)
                    items = _open_folder_menu_items(cua, pid, window_id, els)
                    popup_menu_wid = next(
                        (int(it["menu_window_id"]) for it in items if it.get("menu_window_id") is not None and int(it["menu_window_id"]) != int(window_id)),
                        None,
                    )
                    clean = [{"name": it["name"], "path": it["path"], "resolved_path": it["resolved_path"]} for it in items]
                    _write_cached_folders(clean, account=eff_acct)
                    return clean
                finally:
                    if popup_menu_wid is not None:
                        _dismiss_open_menu_if_any(cua, pid, popup_menu_wid)
                    _dismiss_open_menu_if_any(cua, pid, window_id)
                    _restore_sidebar(cua, pid, window_id, sidebar_was_open)
    finally:
        cua.end_session()


def read_available_models(cua: CuaClient, *, mode: str = "ask") -> Dict[str, Any]:
    if mode not in ("ask", "task"):
        raise DelegateError(
            f"Unsupported mode '{mode}' for models inspection. Use 'ask' or 'task'.",
            code="INVALID_MODE",
        )
    try:
        with dispatch_lock():
            pid, window_id, win_info = _find_gemini_window_waiting_lease(cua)
            with native_ax.session_focus_guard(pid):
                if _can_use_native_ax(win_info):
                    try:
                        with _make_native_session(pid) as nax:
                            we_opened_sidebar = False
                            try:
                                we_opened_sidebar = nax.prepare_new_view(mode=mode)
                                info = nax.list_models()
                                info["mode"] = mode
                                info["backend"] = "native_ax"
                                return info
                            finally:
                                nax.dismiss_open_popover_if_any()
                                nax.dismiss_open_menu_if_any()
                                nax.restore_sidebar(we_opened_sidebar)
                    except native_ax.NativeAXUnavailable:
                        pass
                    except DelegateError:
                        raise
                    except RuntimeError as exc:
                        raise _map_native_runtime_error(exc) from exc

                sidebar_was_open = False
                try:
                    sidebar_was_open, els = _prepare_new_view(cua, pid, window_id, mode=mode)
                    info = _cua_list_models(cua, pid, window_id, els)
                    info["mode"] = mode
                    info["backend"] = "cua_driver"
                    return info
                finally:
                    _dismiss_open_popover_if_any(cua, pid, window_id)
                    _dismiss_open_menu_if_any(cua, pid, window_id)
                    _restore_sidebar(cua, pid, window_id, sidebar_was_open)
    finally:
        cua.end_session()


list_available_models = read_available_models


def _resolve_unique_folders(
    required_paths: List[Path],
    live_items: List[Dict[str, Any]],
    *,
    allow_home: bool,
) -> List[Dict[str, Any]]:
    unique_needed: List[Dict[str, Any]] = []
    seen_resolved: set[str] = set()
    for rp in required_paths:
        matched = resolve_authorized_folder(rp, live_items, allow_home=allow_home)
        if matched["resolved_path"] not in seen_resolved:
            seen_resolved.add(matched["resolved_path"])
            unique_needed.append(matched)
    return unique_needed


# ---------------------------------------------------------------------------
# macOS `usernoted` Unified Log Event Watcher (Edge-Triggered Wakeup Hint)
# ---------------------------------------------------------------------------

LOG_BINARY = "/usr/bin/log"
USERNOTED_LOG_PREDICATE = (
    'process == "usernoted" '
    'AND subsystem == "com.apple.unc" '
    'AND eventMessage CONTAINS "com.google.GeminiMacOS"'
)
_USERNOTED_LOCAL_REQ_RE = re.compile(r"^c_[0-9a-fA-Z_-]+(?::r_[0-9a-fA-Z_-]+)?$")
_USERNOTED_REQ_FIELD_RE = re.compile(r'req:"([^"]+)"')
_USERNOTED_UUID_FIELD_RE = re.compile(r'uuid:"([^"]*)"')
_USERNOTED_IDENT_FIELD_RE = re.compile(r'ident:"([^"]*)"')
_USERNOTED_ALERT_STYLE_RE = re.compile(r'alertStyle:"([^"]*)"')
_USERNOTED_COMPACT_TS_RE = re.compile(
    r"^\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)\s+"
)
_USERNOTED_ACCEPTED_MARKERS = (
    "successfully processed by pipeline",
    "Delivering <NotificationRecord",
    "Presenting <NotificationRecord",
)
_USERNOTED_EXCLUDED_MARKERS = (
    "_removeDelivered",
    "_removeDisplayed",
    "[com.apple.unc:push]",
)


def parse_usernoted_notification_line(line: str) -> Optional[Dict[str, Any]]:
    """
    Parse a single `usernoted` compact unified log line for `com.google.GeminiMacOS`.

    Host cross-verification invariants:
      - `req:"c_<hex>"` and `req:"c_<hex>:r_<hex>"` are BOTH valid local Gemini notification IDs,
        and DO NOT share the AX `sidebar.conversation.c_...` ID space (0/20 match on real hardware).
      - APNs pushes use random 8-4-4-4-12 UUIDs and/or `[com.apple.unc:push]` and MUST be rejected.
      - Removal events (`_removeDelivered`, `_removeDisplayed`) MUST be rejected.
      - Accepts `successfully processed by pipeline`, `Delivering <NotificationRecord`, and
        `Presenting <NotificationRecord` so Focus/DND, `alertStyle:"none"`, and foreground
        `askBeforePresenting: true` all wake the waiter reliably.
    """
    if not line or 'app:"com.google.GeminiMacOS"' not in line:
        return None
    if any(excl in line for excl in _USERNOTED_EXCLUDED_MARKERS):
        return None
    if not any(acc in line for acc in _USERNOTED_ACCEPTED_MARKERS):
        return None

    req_m = _USERNOTED_REQ_FIELD_RE.search(line)
    if not req_m:
        return None
    req = req_m.group(1).strip()
    if not _USERNOTED_LOCAL_REQ_RE.match(req):
        return None

    uuid_m = _USERNOTED_UUID_FIELD_RE.search(line)
    ident_m = _USERNOTED_IDENT_FIELD_RE.search(line)
    style_m = _USERNOTED_ALERT_STYLE_RE.search(line)
    uuid_val = uuid_m.group(1).strip() if uuid_m else ""
    ident_val = ident_m.group(1).strip() if ident_m else ""
    alert_style = style_m.group(1).strip() if style_m else ""

    log_ts: Optional[float] = None
    ts_m = _USERNOTED_COMPACT_TS_RE.match(line)
    if ts_m:
        raw_ts = ts_m.group(1).strip()
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                dt_local = datetime.strptime(raw_ts, fmt).astimezone()
                log_ts = dt_local.timestamp()
                break
            except Exception:
                continue

    return {
        "req": req,
        "uuid": uuid_val,
        "ident": ident_val,
        "alert_style": alert_style,
        "log_ts": log_ts,
        "raw_line": line.strip(),
    }


def probe_usernoted_log_watch(*, timeout_sec: float = 1.5) -> Tuple[bool, str]:
    """
    Non-destructive diagnostic probe for `run_doctor()` checking whether `/usr/bin/log`
    can query `usernoted` unified logs or is blocked by macOS Seatbelt sandbox / permissions.
    """
    if sys.platform != "darwin":
        return False, "unsupported_platform: unified log watcher requires macOS"
    if os.environ.get("GEMINI_DELEGATE_DISABLE_NOTIF_WATCH", "").strip().lower() in ("1", "true", "yes"):
        return False, "disabled_by_env: GEMINI_DELEGATE_DISABLE_NOTIF_WATCH=1"
    if not os.path.exists(LOG_BINARY) or not os.access(LOG_BINARY, os.X_OK):
        return False, f"binary_missing: {LOG_BINARY} is not executable"
    try:
        proc = subprocess.run(
            [
                LOG_BINARY,
                "show",
                "--last",
                "1s",
                "--style",
                "compact",
                "--no-backtrace",
                "--predicate",
                'process == "usernoted"',
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        combined = "\n".join((proc.stdout or "", proc.stderr or "")).strip()
        if "Cannot run while sandboxed" in combined:
            return False, "sandboxed: /usr/bin/log blocked by Seatbelt sandbox (passive AX fallback active)"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit_code={proc.returncode}").strip().splitlines()[0]
            return False, f"log_exit_{proc.returncode}: {detail}"
        return True, "ready: /usr/bin/log stream & show available for usernoted edge wakeups"
    except subprocess.TimeoutExpired:
        return True, "ready: /usr/bin/log accessible (probe timed out after 1.5s)"
    except Exception as exc:
        return False, f"probe_error: {exc}"


class UsernotedNotificationWatcher:
    """
    Streams local `com.google.GeminiMacOS` delivery events from `usernoted` via `/usr/bin/log stream`
    with one-shot `/usr/bin/log show --start` race-condition backfill.

    CRITICAL: Never filters events by `event["req"] == conversation_id` because `usernoted` `req` IDs
    and AX `sidebar.conversation.c_...` IDs live in disjoint ID spaces on macOS Gemini.app. Any new
    deduplicated `(req, uuid)` local delivery acts as an edge-triggered wakeup hint.
    """

    def __init__(self) -> None:
        self.available: bool = False
        self.unavailable_reason: str = ""
        self._proc: Optional[subprocess.Popen[str]] = None
        self._queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._seen: set[Tuple[str, str]] = set()
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._stdout_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None

    def _ingest_event(self, ev: Dict[str, Any], *, min_ts: Optional[float] = None) -> bool:
        if min_ts is not None and ev.get("log_ts") is not None:
            if float(ev["log_ts"]) < float(min_ts):
                return False
        dedup_key = (str(ev.get("req") or ""), str(ev.get("uuid") or ev.get("ident") or ""))
        with self._lock:
            if dedup_key in self._seen:
                return False
            self._seen.add(dedup_key)
        self._queue.put(ev)
        return True

    def _stdout_loop(self, pipe: Any) -> None:
        try:
            for line in iter(pipe.readline, ""):
                if self._closed.is_set():
                    break
                if "Cannot run while sandboxed" in line:
                    self.available = False
                    self.unavailable_reason = "sandboxed"
                    break
                ev = parse_usernoted_notification_line(line)
                if ev is not None:
                    self._ingest_event(ev)
        except Exception:
            pass
        finally:
            if not self._closed.is_set() and self._proc is not None:
                rc = self._proc.poll()
                if rc is not None and rc != 0:
                    self.available = False

    def _stderr_loop(self, pipe: Any) -> None:
        try:
            for line in iter(pipe.readline, ""):
                if self._closed.is_set():
                    break
                if "Cannot run while sandboxed" in line or "not authorized" in line.lower():
                    self.available = False
                    self.unavailable_reason = line.strip()
                    break
        except Exception:
            pass
        finally:
            if not self._closed.is_set() and self._proc is not None:
                rc = self._proc.poll()
                if rc is not None and rc != 0:
                    self.available = False

    def __enter__(self) -> "UsernotedNotificationWatcher":
        if sys.platform != "darwin":
            self.available = False
            self.unavailable_reason = "non_darwin"
            return self
        if os.environ.get("GEMINI_DELEGATE_DISABLE_NOTIF_WATCH", "").strip().lower() in ("1", "true", "yes"):
            self.available = False
            self.unavailable_reason = "disabled_by_env"
            return self
        if not os.path.exists(LOG_BINARY) or not os.access(LOG_BINARY, os.X_OK):
            self.available = False
            self.unavailable_reason = "binary_missing"
            return self

        try:
            self._proc = subprocess.Popen(
                [
                    LOG_BINARY,
                    "stream",
                    "--style",
                    "compact",
                    "--no-backtrace",
                    "--predicate",
                    USERNOTED_LOG_PREDICATE,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            self.available = True
            if self._proc.stdout is not None:
                self._stdout_thread = threading.Thread(
                    target=self._stdout_loop, args=(self._proc.stdout,), daemon=True
                )
                self._stdout_thread.start()
            if self._proc.stderr is not None:
                self._stderr_thread = threading.Thread(
                    target=self._stderr_loop, args=(self._proc.stderr,), daemon=True
                )
                self._stderr_thread.start()

            # Brief settle window (~40ms) to catch instant Seatbelt sandbox / non-zero exit
            time.sleep(0.04)
            if self._proc.poll() is not None:
                self.available = False
                if not self.unavailable_reason:
                    self.unavailable_reason = f"exit_{self._proc.returncode}"
        except Exception as exc:
            self.available = False
            self.unavailable_reason = str(exc)
            self.close()
        return self

    def backfill(self, since_ts: float, *, lookback_margin_sec: float = 3.0) -> int:
        """
        Run `/usr/bin/log show --start ...` once after `log stream` starts, filtering out compact
        log entries older than `since_ts - lookback_margin_sec` and feeding the shared `(req, uuid)`
        deduplicator into the wakeup queue.
        """
        if not self.available:
            return 0
        cutoff_ts = float(since_ts) - float(lookback_margin_sec)
        start_str = datetime.fromtimestamp(cutoff_ts).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        try:
            res = subprocess.run(
                [
                    LOG_BINARY,
                    "show",
                    "--start",
                    start_str,
                    "--style",
                    "compact",
                    "--no-backtrace",
                    "--predicate",
                    USERNOTED_LOG_PREDICATE,
                ],
                capture_output=True,
                text=True,
                timeout=3.5,
            )
            combined_err = "\n".join((res.stderr or "", res.stdout or ""))
            if "Cannot run while sandboxed" in combined_err:
                self.available = False
                self.unavailable_reason = "sandboxed"
                return 0
            if res.returncode != 0:
                self.available = False
                self.unavailable_reason = f"show_exit_{res.returncode}"
                return 0
            added = 0
            for line in (res.stdout or "").splitlines():
                ev = parse_usernoted_notification_line(line)
                if ev is not None and self._ingest_event(ev, min_ts=cutoff_ts):
                    added += 1
            return added
        except subprocess.TimeoutExpired:
            return 0
        except Exception:
            self.available = False
            return 0

    def wait_for_wakeup(self, timeout_sec: float) -> Optional[Dict[str, Any]]:
        """
        Block up to `timeout_sec` for any new deduplicated Gemini local notification wakeup hint.
        Drains coalesced bursts so a single burst triggers one clean inspection pass.
        """
        wait_sec = max(0.0, float(timeout_sec))
        if not self.available and self._queue.empty():
            if wait_sec > 0:
                time.sleep(wait_sec)
            return None
        try:
            ev = self._queue.get(timeout=wait_sec)
        except queue.Empty:
            return None
        # Drain any other events already buffered in the same millisecond burst
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        return ev

    def close(self) -> None:
        self._closed.set()
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.35)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=0.35)
                        except Exception:
                            pass
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
        for t in (self._stdout_thread, self._stderr_thread):
            if t is not None and t.is_alive():
                t.join(timeout=0.2)
        self._stdout_thread = None
        self._stderr_thread = None

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Deep Research Plan Confirmation & CUA Thread Sync Fallback
# ---------------------------------------------------------------------------


def _is_deep_research_report_ready(
    meta: Dict[str, Any],
    *,
    has_open_canvas: bool,
    copy_button_count: int,
    has_body_text: bool = False,
) -> bool:
    """
    Determine whether a Deep Research final report is ready for extraction even if the historical
    plan card's `tab_stop_开始研究` button remains enabled in the AX tree.
    """
    if has_open_canvas:
        return True
    plan_confirmed = bool(meta.get("plan_confirmed", False))
    raw_baseline = meta.get("plan_copy_button_count")
    if raw_baseline is not None:
        baseline = int(raw_baseline)
        if copy_button_count > baseline:
            return True
    elif copy_button_count > 1:
        return True
    if plan_confirmed and (
        (copy_button_count > 0 and (raw_baseline is None or copy_button_count > int(raw_baseline)))
        or (has_body_text and not has_open_canvas and raw_baseline is None)
    ):
        return True
    return False


def _persist_deep_research_step_meta(meta: Dict[str, Any], step: Dict[str, Any]) -> bool:
    """Apply monotonic `plan_confirmed`, `plan_confirmed_ts`, and `plan_copy_button_count` updates from `step`."""
    dirty = False
    if not meta.get("conversation_id") and step.get("captured_conversation_id"):
        meta["conversation_id"] = step["captured_conversation_id"]
        dirty = True
    if step.get("plan_copy_button_count") is not None:
        new_cnt = int(step["plan_copy_button_count"])
        if meta.get("plan_copy_button_count") != new_cnt:
            meta["plan_copy_button_count"] = new_cnt
            dirty = True
    if step.get("action") == "confirmed_plan" or step.get("inferred_plan_confirmed"):
        if not meta.get("plan_confirmed"):
            meta["plan_confirmed"] = True
            dirty = True
        if "plan_confirmed_at" not in meta:
            meta["plan_confirmed_at"] = datetime.now(timezone.utc).isoformat()
            dirty = True
        if "plan_confirmed_ts" not in meta:
            meta["plan_confirmed_ts"] = time.time()
            dirty = True
    return dirty


def _cua_inspect_and_sync_thread(
    cua: CuaClient,
    pid: int,
    window_id: int,
    *,
    conversation_id: Optional[str],
    mode: str,
    auto_confirm: bool,
    allow_extract: bool,
    meta: Optional[Dict[str, Any]] = None,
    respect_foreground_user: bool = True,
    restore_previous_conversation: bool = True,
) -> Dict[str, Any]:
    meta_ref = meta if meta is not None else {}
    plan_confirmed = bool(meta_ref.get("plan_confirmed", False))
    ax = native_ax._get_ax()
    gemini_frontmost = bool(ax.is_pid_frontmost(pid)) if ax is not None else False
    human_idle_sec = float(ax.human_idle_seconds()) if ax is not None else 999.0

    cua.disable_cursor_overlay()
    we_opened_sb, sb_els = _cua_ensure_sidebar_open(cua, pid, window_id)
    sidebar_row: Optional[Dict[str, Any]] = None
    captured_cid: Optional[str] = None
    prev_selected_token: Optional[str] = None
    prev_selected_cid: Optional[str] = None
    switched_away = False
    try:
        rows = _cua_list_sidebar_conversations(sb_els)
        prev_sel = next((r for r in rows if r.get("selected")), None)
        if prev_sel:
            prev_selected_cid = str(prev_sel.get("conversation_id") or "") or None
            prev_selected_token = prev_sel.get("element_token")

        if conversation_id:
            sidebar_row = next((r for r in rows if r["conversation_id"] == conversation_id), None)
            if sidebar_row and not sidebar_row.get("selected"):
                if respect_foreground_user and gemini_frontmost:
                    return {
                        "action": "deferred_user_active",
                        "ui_hint": "deferred_user_active: user is viewing another conversation in Gemini.app",
                    }
                if sidebar_row.get("element_token"):
                    cua.click_token(pid, window_id, sidebar_row["element_token"], post_action_wait="none")
                    switched_away = True
                    time.sleep(0.2)
            elif sidebar_row is None and respect_foreground_user and gemini_frontmost and prev_selected_cid and prev_selected_cid != conversation_id:
                return {
                    "action": "deferred_user_active",
                    "ui_hint": "deferred_user_active: target conversation off-screen while user is active in Gemini.app",
                }
        else:
            if prev_sel:
                sidebar_row = prev_sel
                captured_cid = str(prev_sel["conversation_id"])

        st = cua.get_elements(pid, window_id, max_depth=18, max_elements=1200, timeout_ms=5000)
        els = st["elements"]

        eff_cid = conversation_id or captured_cid
        if eff_cid:
            rows_now = _cua_list_sidebar_conversations(els)
            sidebar_row = next((r for r in rows_now if r["conversation_id"] == eff_cid), sidebar_row)

        def _attach_cid(payload: Dict[str, Any]) -> Dict[str, Any]:
            if captured_cid and not conversation_id:
                payload["captured_conversation_id"] = captured_cid
            return payload

        start_btn = find_element(els, roles=("AXButton",), labels=START_RESEARCH_LABELS)
        has_start_research = bool(start_btn and start_btn.get("enabled") is not False)
        has_stop = find_element(els, roles=("AXButton",), ids=STOP_BTN_IDS, labels=STOP_BTN_LABELS) is not None
        sb_in_prog = bool(sidebar_row and sidebar_row.get("in_progress"))
        phase: Optional[str] = None
        for el in els:
            for txt in _el_texts(el)[1:] + (str(el.get("value") or ""),):
                if not txt:
                    continue
                matched_phase = native_ax.match_deep_research_progress_phase(txt)
                if matched_phase:
                    phase = matched_phase
                    break
            if phase:
                break

        is_plan_loading = bool(phase and native_ax._DEEP_RESEARCH_PLAN_LOADING_RE.search(phase))
        copy_btns = find_all_elements(els, roles=("AXButton",), ids=COPY_RESPONSE_IDS, labels=COPY_RESPONSE_LABELS)
        open_btns = find_all_elements(els, roles=("AXButton",), ids=ARTIFACT_OPEN_IDS, labels=ARTIFACT_OPEN_LABELS)
        copy_count = len(copy_btns)
        has_open_canvas = bool(open_btns)
        sb_ready = bool(sidebar_row and sidebar_row.get("ready"))
        sb_needs_att = bool(sidebar_row and sidebar_row.get("needs_attention"))
        is_generating = bool(has_stop or sb_in_prog or phase is not None)

        # Priority 1: `is_generating` ALWAYS takes precedence (never click persistent `开始研究` while generating!)
        if is_generating:
            inferred_confirmed = bool(mode == "deep-research" and phase is not None and not is_plan_loading)
            payload: Dict[str, Any] = {
                "action": "generating",
                "is_generating": True,
                "progress_phase": phase,
                "is_plan_loading": is_plan_loading,
                "copy_button_count": copy_count,
                "has_copy_button": copy_count > 0,
                "has_open_canvas": has_open_canvas,
                "ui_hint": phase or ("in_progress" if sb_in_prog else "generating"),
            }
            if inferred_confirmed:
                payload["inferred_plan_confirmed"] = True
            return _attach_cid(payload)

        cua_att_prompt = (
            _cua_inspect_attention_prompt(els, sidebar_row=sidebar_row)
            if (sb_needs_att or (not sb_ready and not has_start_research))
            else None
        )
        if sb_needs_att or (
            cua_att_prompt is not None
            and not (mode == "deep-research" and not plan_confirmed and not has_open_canvas and has_start_research)
        ):
            return _attach_cid(
                {
                    "action": "needs_attention",
                    "is_generating": False,
                    "attention_prompt": cua_att_prompt,
                    "ui_hint": (
                        f"needs_attention: {(cua_att_prompt or {}).get('title') or 'Action required'}"
                    ),
                }
            )

        ta_preview = _cua_read_non_composer_textareas(els)
        report_ready = (
            _is_deep_research_report_ready(
                meta_ref,
                has_open_canvas=has_open_canvas,
                copy_button_count=copy_count,
                has_body_text=bool(ta_preview) and not has_start_research,
            )
            if mode == "deep-research"
            else (copy_count > 0 or bool(ta_preview))
        )

        # Priority 2: For Deep Research, if report is NOT ready yet and plan has NOT been confirmed, handle `开始研究`
        if mode == "deep-research" and not report_ready and not plan_confirmed and not has_open_canvas and has_start_research:
            if auto_confirm:
                if respect_foreground_user and gemini_frontmost and human_idle_sec < 2.5:
                    return _attach_cid(
                        {
                            "action": "deferred_user_active",
                            "ui_hint": "deferred_user_active: waiting for brief user idle before clicking Start research",
                        }
                    )
                assert start_btn is not None
                cua.click_token(pid, window_id, start_btn["element_token"], post_action_wait="none")
                time.sleep(0.15)
                return _attach_cid(
                    {
                        "action": "confirmed_plan",
                        "status": "researching",
                        "plan_copy_button_count": copy_count,
                        "ui_hint": "Start research clicked",
                    }
                )
            return _attach_cid(
                {
                    "action": "awaiting_confirmation",
                    "status": "awaiting_plan_confirmation",
                    "plan_copy_button_count": copy_count,
                    "ui_hint": "Research Plan ready (awaiting Start research confirmation)",
                }
            )

        if not allow_extract:
            idle_payload: Dict[str, Any] = {
                "action": "idle",
                "is_generating": False,
                "copy_button_count": copy_count,
                "has_copy_button": copy_count > 0,
                "has_open_canvas": has_open_canvas,
                "report_ready": report_ready,
                "ui_hint": "idle",
            }
            if mode == "deep-research" and report_ready:
                idle_payload["inferred_plan_confirmed"] = True
            return _attach_cid(idle_payload)

        if mode == "deep-research" and not report_ready:
            if not plan_confirmed:
                return _attach_cid(
                    {
                        "action": "awaiting_plan",
                        "is_generating": False,
                        "ui_hint": "Waiting for Deep Research plan",
                    }
                )
            return _attach_cid(
                {
                    "action": "empty",
                    "is_generating": False,
                    "ui_hint": "Waiting for Deep Research final report",
                }
            )

        if respect_foreground_user and gemini_frontmost and human_idle_sec < 2.5 and (has_open_canvas or copy_count > 0):
            return _attach_cid(
                {
                    "action": "deferred_user_active",
                    "ui_hint": "deferred_user_active: waiting for brief user idle before clipboard extraction",
                }
            )

        candidates: List[Tuple[str, str]] = []
        with native_ax.PasteboardGuard() as pb_guard:
            if mode == "deep-research" and open_btns:
                already_close = find_element(els, roles=("AXButton",), labels=CLOSE_CANVAS_LABELS) is not None
                we_opened_canvas = False
                if not already_close:
                    cua.click_token(pid, window_id, open_btns[-1]["element_token"], post_action_wait="none")
                    we_opened_canvas = True
                    time.sleep(0.3)
                try:
                    c_els = cua.get_elements(pid, window_id, max_depth=18, max_elements=1400, timeout_ms=5000)[
                        "elements"
                    ]
                    c_copies = find_all_elements(
                        c_els, roles=("AXButton",), ids=COPY_RESPONSE_IDS, labels=COPY_RESPONSE_LABELS
                    )
                    if c_copies:
                        prev_cc = pb_guard.current_change_count()
                        cua.click_token(pid, window_id, c_copies[-1]["element_token"], post_action_wait="none")
                        copied = pb_guard.wait_and_read_after(prev_cc, timeout_sec=1.0).strip()
                        if copied:
                            candidates.append((copied, "canvas_copy_button" if we_opened_canvas else "copy_button"))
                    ta_txt = _cua_read_non_composer_textareas(c_els)
                    if ta_txt:
                        candidates.append((ta_txt, "canvas_textarea" if we_opened_canvas else "ax_textarea"))
                finally:
                    if we_opened_canvas:
                        c_els2 = cua.get_elements(pid, window_id, max_depth=14, max_elements=600, timeout_ms=4000)[
                            "elements"
                        ]
                        close_btn = find_element(c_els2, roles=("AXButton",), labels=CLOSE_CANVAS_LABELS)
                        if close_btn:
                            cua.click_token(pid, window_id, close_btn["element_token"], post_action_wait="none")
                            time.sleep(0.1)
                        els = cua.get_elements(pid, window_id, max_depth=18, max_elements=1200, timeout_ms=5000)[
                            "elements"
                        ]
                        copy_btns = find_all_elements(
                            els, roles=("AXButton",), ids=COPY_RESPONSE_IDS, labels=COPY_RESPONSE_LABELS
                        )

            if copy_btns:
                prev_cc = pb_guard.current_change_count()
                cua.click_token(pid, window_id, copy_btns[-1]["element_token"], post_action_wait="none")
                copied = pb_guard.wait_and_read_after(prev_cc, timeout_sec=1.0).strip()
                if copied:
                    candidates.append((copied, "copy_button"))

        ta_fallback = _cua_read_non_composer_textareas(els)
        if ta_fallback:
            candidates.append((ta_fallback, "ax_textarea"))

        if candidates:
            best_text, best_via = max(
                candidates,
                key=lambda item: (len(item[0]), 1 if "copy_button" in item[1] else 0),
            )
            ext_payload: Dict[str, Any] = {
                "action": "extracted",
                "markdown": best_text,
                "extracted_via": best_via,
            }
            if mode == "deep-research":
                ext_payload["inferred_plan_confirmed"] = True
            return _attach_cid(ext_payload)

        return _attach_cid({"action": "empty", "is_generating": False, "ui_hint": "awaiting_response"})
    finally:
        if switched_away and restore_previous_conversation and prev_selected_cid and prev_selected_cid != conversation_id:
            try:
                rows_restore = _cua_list_sidebar_conversations(
                    cua.get_elements(pid, window_id, max_depth=16, max_elements=900, timeout_ms=3000)["elements"]
                )
                prev_row_now = next((r for r in rows_restore if r.get("conversation_id") == prev_selected_cid), None)
                tok = (prev_row_now or {}).get("element_token") or prev_selected_token
                if tok:
                    cua.click_token(pid, window_id, tok, post_action_wait="none")
                    time.sleep(0.1)
            except Exception:
                pass
        _restore_sidebar(cua, pid, window_id, not we_opened_sb)


def _cua_read_non_composer_textareas(elements: Sequence[Dict[str, Any]]) -> str:
    chunks: List[str] = []
    for el in elements:
        if el.get("role") != "AXTextArea":
            continue
        _, lbl, desc, title = _el_texts(el)
        if native_ax.is_composer_textarea(desc or lbl, title):
            continue
        val = str(el.get("value") or "").strip()
        if val:
            chunks.append(val)
    if not chunks:
        return ""
    if len(chunks) == 1:
        return chunks[0]
    longest = max(chunks, key=len)
    return longest if len(longest) > len(chunks[-1]) * 1.5 else chunks[-1]


def _probe_job_passive_readonly(meta: Dict[str, Any]) -> Dict[str, Any]:
    """
    Zero-mutation passive probe of Gemini.app for `wait_for_job`:
    Does NOT acquire `session_focus_guard` restore, does NOT toggle sidebar, does NOT switch
    conversations, and does NOT touch clipboard or buttons.

    Fast path (zero subprocess fork): when `meta` or `_CACHED_GEMINI_WINDOW` already holds a live
    `(pid, window_id)` and SkyLight `is_window_on_current_space(window_id)` succeeds in-process,
    probes via `NativeGeminiSession(pid, window_id=window_id)` directly without spawning `cua-driver`.
    Transparently falls back to `cua.find_gemini_window()` if the PID restarted, window disappeared,
    or SkyLight is unavailable.
    """
    conv_id = meta.get("conversation_id")
    expected_titles = [
        str(t).strip()
        for t in (meta.get("window_title"), meta.get("title"))
        if t and str(t).strip()
    ]

    cached_target = _get_cached_gemini_window(meta)
    if cached_target is not None:
        c_pid, c_wid = cached_target
        if _is_pid_alive(c_pid) and native_ax.is_trusted():
            on_cur = native_ax.is_window_on_current_space(c_wid)
            if on_cur is False:
                ax = native_ax._get_ax()
                return {
                    "available": False,
                    "reason": "cross_space_or_native_ax_unavailable",
                    "gemini_frontmost": bool(ax.is_pid_frontmost(c_pid)) if ax is not None else False,
                    "human_idle_sec": float(ax.human_idle_seconds()) if ax is not None else 999.0,
                    "view_matches_target": False,
                    "in_process_fast_path": True,
                }
            if on_cur is True:
                try:
                    with _open_native_session(c_pid, c_wid) as nax:
                        res_fast = nax.probe_passive_readonly(
                            str(conv_id) if conv_id else None,
                            expected_titles=expected_titles,
                        )
                        res_fast["available"] = True
                        res_fast["in_process_fast_path"] = True
                        _cache_gemini_window(c_pid, c_wid)
                        return res_fast
                except Exception:
                    _clear_cached_gemini_window()
        else:
            _clear_cached_gemini_window()

    cua = CuaClient()
    try:
        pid, wid, win_info = _find_gemini_window_waiting_lease(cua, timeout_sec=3.0)
        _cache_gemini_window(pid, wid)
        if isinstance(meta, dict) and pid > 0 and wid > 0:
            meta["gemini_pid"] = int(pid)
            meta["window_id"] = int(wid)
        if not _can_use_native_ax(win_info):
            ax = native_ax._get_ax()
            return {
                "available": False,
                "reason": "cross_space_or_native_ax_unavailable",
                "gemini_frontmost": bool(ax.is_pid_frontmost(pid)) if ax is not None else False,
                "human_idle_sec": float(ax.human_idle_seconds()) if ax is not None else 999.0,
                "view_matches_target": False,
            }
        with _open_native_session(pid, wid) as nax:
            res = nax.probe_passive_readonly(
                str(conv_id) if conv_id else None,
                expected_titles=expected_titles,
            )
            res["available"] = True
            return res
    except Exception as exc:
        return {
            "available": False,
            "reason": str(exc),
            "gemini_frontmost": False,
            "human_idle_sec": 999.0,
            "view_matches_target": False,
        }
    finally:
        cua.end_session()


def _sync_single_ui_step(
    meta: Dict[str, Any],
    *,
    auto_confirm: bool,
    allow_extract: bool,
    respect_foreground_user: bool = True,
    restore_previous_conversation: bool = True,
) -> Dict[str, Any]:
    """
    Acquire `dispatch_lock` briefly (~100ms on native AX) to inspect a single `ask` or
    `deep-research` job's thread, lazily capture `conversation_id` if still `None`,
    optionally click `开始研究` / `Start research` (at most once per job), or extract the
    finished response while yielding to active foreground users (`deferred_user_active`).
    """
    cua = CuaClient()
    mode = str(meta.get("mode") or "ask")
    conv_id = meta.get("conversation_id")
    norm_conv_id = native_ax.normalize_conversation_id(str(conv_id)) if conv_id else None
    plan_confirmed = bool(meta.get("plan_confirmed", False))
    expected_titles = [
        str(t).strip()
        for t in (meta.get("window_title"), meta.get("title"))
        if t and str(t).strip()
    ]

    try:
        with dispatch_lock(timeout_sec=10.0):
            pid, window_id, win_info = _find_gemini_window_waiting_lease(cua, timeout_sec=10.0)
            with native_ax.session_focus_guard(pid):
                if _can_use_native_ax(win_info):
                    try:
                        with _open_native_session(pid, window_id) as nax:
                            we_opened_sb = False
                            sidebar_row: Optional[Dict[str, Any]] = None
                            captured_cid: Optional[str] = None
                            prev_selected_cid: Optional[str] = None
                            switched_conversation = False
                            try:
                                gemini_frontmost = bool(nax.ax.is_pid_frontmost(pid))
                                human_idle_sec = native_ax._ax_human_idle_seconds(nax.ax)

                                # Before mutating sidebar or switching conversations, yield if user is
                                # actively viewing a different conversation in foreground Gemini.app!
                                if respect_foreground_user and gemini_frontmost:
                                    passive = nax.probe_passive_readonly(
                                        norm_conv_id,
                                        expected_titles=expected_titles,
                                    )
                                    if norm_conv_id and not passive.get("view_matches_target"):
                                        return {
                                            "action": "deferred_user_active",
                                            "ui_hint": "deferred_user_active: user is actively using Gemini.app on another conversation",
                                        }
                                    if not norm_conv_id and not passive.get("view_matches_target") and human_idle_sec < 2.5:
                                        return {
                                            "action": "deferred_user_active",
                                            "ui_hint": "deferred_user_active: user is actively interacting with Gemini.app",
                                        }

                                # Record currently selected conversation before switching (if sidebar is open or once opened)
                                if norm_conv_id:
                                    if nax.is_sidebar_open_readonly():
                                        cur_rows = nax.list_sidebar_conversations()
                                        cur_sel = next((r for r in cur_rows if r.get("selected")), None)
                                        if cur_sel:
                                            prev_selected_cid = str(cur_sel["conversation_id"])
                                        target_vis = next(
                                            (r for r in cur_rows if r.get("conversation_id") == norm_conv_id),
                                            None,
                                        )
                                        if target_vis and target_vis.get("selected"):
                                            sidebar_row = target_vis
                                        else:
                                            if respect_foreground_user and gemini_frontmost:
                                                return {
                                                    "action": "deferred_user_active",
                                                    "ui_hint": "deferred_user_active: deferring conversation switch while Gemini.app is frontmost",
                                                }
                                            _, sidebar_row, we_opened_sb = nax.select_conversation(norm_conv_id)
                                            switched_conversation = bool(sidebar_row and sidebar_row.get("_switched"))
                                    else:
                                        # Sidebar is collapsed: check passive window title match first when foreground
                                        if respect_foreground_user and gemini_frontmost:
                                            # Reaching here means passive.view_matches_target was True via window title
                                            sidebar_row = None
                                        else:
                                            we_opened_sb = nax.ensure_sidebar_open()
                                            cur_rows = nax.list_sidebar_conversations()
                                            cur_sel = next((r for r in cur_rows if r.get("selected")), None)
                                            if cur_sel:
                                                prev_selected_cid = str(cur_sel["conversation_id"])
                                            _, sidebar_row, extra_opened = nax.select_conversation(norm_conv_id)
                                            we_opened_sb = we_opened_sb or extra_opened
                                            switched_conversation = bool(
                                                sidebar_row
                                                and (
                                                    sidebar_row.get("_switched")
                                                    or (prev_selected_cid and prev_selected_cid != norm_conv_id)
                                                )
                                            )
                                else:
                                    if nax.is_sidebar_open_readonly():
                                        cur_rows = nax.list_sidebar_conversations()
                                        sel_row = next((r for r in cur_rows if r.get("selected")), None)
                                        if sel_row:
                                            sidebar_row = sel_row
                                            captured_cid = str(sel_row["conversation_id"])
                                    elif not (respect_foreground_user and gemini_frontmost and human_idle_sec < 2.5):
                                        sel_row, we_opened_sb = nax.get_selected_conversation()
                                        if sel_row:
                                            sidebar_row = sel_row
                                            captured_cid = str(sel_row["conversation_id"])

                                def _with_cid(payload: Dict[str, Any]) -> Dict[str, Any]:
                                    if captured_cid and not conv_id:
                                        payload["captured_conversation_id"] = captured_cid
                                    return payload

                                prog = nax.inspect_thread_progress(sidebar_row=sidebar_row)

                                # Priority 1: `is_generating` FIRST (never click persistent `开始研究` while generating!)
                                if prog["is_generating"]:
                                    is_plan_loading = bool(prog.get("is_plan_loading", False))
                                    inferred_confirmed = bool(
                                        mode == "deep-research"
                                        and prog.get("progress_phase")
                                        and not is_plan_loading
                                    )
                                    gen_payload: Dict[str, Any] = {
                                        "action": "generating",
                                        "is_generating": True,
                                        "progress_phase": prog["progress_phase"],
                                        "is_plan_loading": is_plan_loading,
                                        "copy_button_count": prog.get("copy_button_count", 0),
                                        "has_copy_button": prog["has_copy_button"],
                                        "has_open_canvas": prog["has_open_canvas"],
                                        "sidebar_ready": prog.get("sidebar_ready", False),
                                        "ui_hint": prog["progress_phase"]
                                        or ("in_progress" if prog["sidebar_in_progress"] else "generating"),
                                    }
                                    if inferred_confirmed:
                                        gen_payload["inferred_plan_confirmed"] = True
                                    return _with_cid(gen_payload)

                                copy_count = int(prog.get("copy_button_count", 1 if prog.get("has_copy_button") else 0))
                                has_open_canvas = bool(prog.get("has_open_canvas", False))
                                has_start_research = bool(prog.get("has_start_research", False))

                                if prog.get("sidebar_needs_attention") or (
                                    prog.get("needs_attention")
                                    and not (
                                        mode == "deep-research"
                                        and not plan_confirmed
                                        and not has_open_canvas
                                        and has_start_research
                                    )
                                ):
                                    att_p = prog.get("attention_prompt")
                                    return _with_cid(
                                        {
                                            "action": "needs_attention",
                                            "is_generating": False,
                                            "attention_prompt": att_p,
                                            "ui_hint": (
                                                f"needs_attention: {(att_p or {}).get('title') or 'Action required'}"
                                            ),
                                        }
                                    )

                                ta_body = ""
                                if mode == "deep-research" and plan_confirmed and not has_open_canvas and copy_count == 0:
                                    rd_fn = getattr(nax, "_read_non_composer_textareas", None)
                                    if callable(rd_fn):
                                        ta_body = str(rd_fn() or "").strip()

                                report_ready = (
                                    _is_deep_research_report_ready(
                                        meta,
                                        has_open_canvas=has_open_canvas,
                                        copy_button_count=copy_count,
                                        has_body_text=bool(ta_body),
                                    )
                                    if mode == "deep-research"
                                    else True
                                )

                                # Priority 2: Report ready -> extract (never hijacked by persistent `tab_stop_开始研究`!)
                                # Priority 3: Only when `not plan_confirmed and not is_generating and not has_open_canvas and has_start_research`
                                if (
                                    mode == "deep-research"
                                    and not report_ready
                                    and not plan_confirmed
                                    and not has_open_canvas
                                    and has_start_research
                                ):
                                    if auto_confirm:
                                        if respect_foreground_user and gemini_frontmost and human_idle_sec < 2.5:
                                            return _with_cid(
                                                {
                                                    "action": "deferred_user_active",
                                                    "ui_hint": "deferred_user_active: waiting for brief user idle before clicking Start research",
                                                }
                                            )
                                        if nax.click_start_research_if_present():
                                            return _with_cid(
                                                {
                                                    "action": "confirmed_plan",
                                                    "status": "researching",
                                                    "plan_copy_button_count": copy_count,
                                                    "ui_hint": "Start research clicked",
                                                }
                                            )
                                    return _with_cid(
                                        {
                                            "action": "awaiting_confirmation",
                                            "status": "awaiting_plan_confirmation",
                                            "plan_copy_button_count": copy_count,
                                            "ui_hint": "Research Plan ready (awaiting Start research confirmation)",
                                        }
                                    )

                                if not allow_extract:
                                    idle_out: Dict[str, Any] = {
                                        "action": "idle",
                                        "is_generating": False,
                                        "copy_button_count": copy_count,
                                        "has_copy_button": prog["has_copy_button"],
                                        "has_open_canvas": has_open_canvas,
                                        "report_ready": report_ready,
                                        "ui_hint": "idle",
                                    }
                                    if mode == "deep-research" and report_ready:
                                        idle_out["inferred_plan_confirmed"] = True
                                    return _with_cid(idle_out)

                                if mode == "deep-research" and not report_ready:
                                    if not plan_confirmed:
                                        return _with_cid(
                                            {
                                                "action": "awaiting_plan",
                                                "is_generating": False,
                                                "ui_hint": "Waiting for Deep Research plan",
                                            }
                                        )
                                    return _with_cid(
                                        {
                                            "action": "empty",
                                            "is_generating": False,
                                            "ui_hint": "Waiting for Deep Research final report",
                                        }
                                    )

                                # Same-conversation foreground yield: if Gemini is frontmost and extraction
                                # needs button clicks / pasteboard while the user is actively typing/clicking (<2.5s), yield!
                                if (
                                    respect_foreground_user
                                    and gemini_frontmost
                                    and human_idle_sec < 2.5
                                    and (has_open_canvas or prog["has_copy_button"])
                                ):
                                    return _with_cid(
                                        {
                                            "action": "deferred_user_active",
                                            "ui_hint": "deferred_user_active: waiting for brief user idle before extracting response",
                                        }
                                    )

                                md_text, via = nax.extract_finished_response(mode=mode)
                                if md_text:
                                    ext_out: Dict[str, Any] = {
                                        "action": "extracted",
                                        "markdown": md_text,
                                        "extracted_via": via,
                                    }
                                    if mode == "deep-research":
                                        ext_out["inferred_plan_confirmed"] = True
                                    return _with_cid(ext_out)
                                return _with_cid(
                                    {"action": "empty", "is_generating": False, "ui_hint": "awaiting_response"}
                                )
                            finally:
                                if (
                                    switched_conversation
                                    and restore_previous_conversation
                                    and prev_selected_cid
                                    and prev_selected_cid != norm_conv_id
                                    and not bool(nax.ax.is_pid_frontmost(pid))
                                ):
                                    try:
                                        nax.select_conversation(prev_selected_cid)
                                    except Exception:
                                        pass
                                nax.restore_sidebar(we_opened_sb)
                    except native_ax.NativeAXUnavailable:
                        pass
                    except native_ax.ScreenLockedError as exc:
                        raise _map_native_runtime_error(exc) from exc

                return _cua_inspect_and_sync_thread(
                    cua,
                    pid,
                    window_id,
                    conversation_id=norm_conv_id,
                    mode=mode,
                    auto_confirm=auto_confirm,
                    allow_extract=allow_extract,
                    meta=meta,
                    respect_foreground_user=respect_foreground_user,
                    restore_previous_conversation=restore_previous_conversation,
                )
    finally:
        cua.end_session()


def _poll_deep_research_plan_confirmation(
    meta: Dict[str, Any],
    *,
    auto_confirm: bool,
    plan_confirm_timeout: float,
    poll_interval: float = 1.5,
) -> Dict[str, Any]:
    if plan_confirm_timeout <= 0:
        meta["status"] = "awaiting_plan" if auto_confirm else "awaiting_plan_confirmation"
        save_job(meta)
        return meta

    deadline = time.monotonic() + plan_confirm_timeout
    while True:
        try:
            step = _sync_single_ui_step(
                meta,
                auto_confirm=auto_confirm,
                allow_extract=False,
                respect_foreground_user=True,
                restore_previous_conversation=False,
            )
        except DelegateError as exc:
            if exc.code == "LOCK_TIMEOUT":
                step = {"action": "lock_busy"}
            else:
                raise

        dirty = _persist_deep_research_step_meta(meta, step)
        if dirty:
            save_job(meta)

        act = step.get("action")
        if act == "confirmed_plan":
            meta["plan_confirmed"] = True
            meta["status"] = "researching"
            save_job(meta)
            return meta

        if act == "awaiting_confirmation" and not auto_confirm:
            meta["plan_confirmed"] = False
            meta["status"] = "awaiting_plan_confirmation"
            save_job(meta)
            return meta

        phase = str(step.get("progress_phase") or "")
        is_post_plan_phase = bool(
            step.get("inferred_plan_confirmed")
            or (phase and not native_ax._DEEP_RESEARCH_PLAN_LOADING_RE.search(phase))
        )
        has_finished_report = bool(
            not step.get("is_generating")
            and (
                step.get("report_ready")
                or step.get("has_open_canvas")
                or (
                    step.get("copy_button_count", 0) > int(meta.get("plan_copy_button_count", 1))
                )
            )
        )
        if is_post_plan_phase or has_finished_report:
            meta["plan_confirmed"] = True
            if "plan_confirmed_ts" not in meta:
                meta["plan_confirmed_ts"] = time.time()
            if "plan_confirmed_at" not in meta:
                meta["plan_confirmed_at"] = datetime.now(timezone.utc).isoformat()
            meta["status"] = "researching" if is_post_plan_phase else "running"
            save_job(meta)
            return meta

        if time.monotonic() >= deadline:
            meta["plan_confirmed"] = False
            meta["status"] = "awaiting_plan"
            save_job(meta)
            return meta

        time.sleep(min(poll_interval, max(0.2, deadline - time.monotonic())))


# ---------------------------------------------------------------------------
# Unified Task / Ask / Deep-Research Dispatcher (with Wave 2 Quota & Failover)
# ---------------------------------------------------------------------------


def _quota_cache_ttl_for_pct(max_pct: int) -> int:
    """Adaptive quota cache TTL: 30m at <50%, 15m at 50-79%, 5m at >=80%."""
    if max_pct >= QUOTA_HIGH_WATER_REFRESH_PCT:
        return QUOTA_CACHE_TTL_SEC
    if max_pct >= QUOTA_LOW_WATER_PCT:
        return QUOTA_MID_WATER_TTL_SEC
    return QUOTA_LOW_WATER_TTL_SEC


def _ensure_fresh_quota_for_account_unlocked(
    cua: CuaClient,
    pid: int,
    window_id: int,
    win_info: Dict[str, Any],
    *,
    active_email: Optional[str],
    state: Dict[str, Any],
    config: Dict[str, Any],
    quota_threshold: int,
    force_live: bool = False,
    lazy: bool = True,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """
    Layer-1 Pre-dispatch Quota Gate helper (lazy by default to avoid popping open Gemini.app's
    Settings -> Usage Limits window on every dispatch):
      - Default `lazy=True` (and `force_live=False`):
        * Does NOT open Settings on normal dispatches — relies on zero-popup main-window Layer 2
          (Model Popover limit check) and Layer 3 (Composer quota banner check).
        * Only refreshes live `Settings → 用量限额` when:
          (a) cached quota was previously exhausted AND its cooldown has now expired (confirm reset), OR
          (b) cached usage is already at high water (`>= 80%`) AND older than `QUOTA_CACHE_TTL_SEC` (5m).
      - When `force_live=True` (`--check-quota`) or `lazy=False` (`accounts config --lazy-quota off`):
        * Uses adaptive TTL (`30m` for `<50%`, `15m` for `50-79%`, `5m` for `>=80%`), refreshing live
          only when missing, past cooldown recovery, or expired.
    """
    now = time.time()
    norm_em = active_email.strip().lower() if active_email else None
    st_rec = (state.get("accounts") or {}).get(norm_em or "") or {}
    cached_q = st_rec.get("quota") if isinstance(st_rec.get("quota"), dict) else None
    cd_until = float(st_rec["cooldown_until"]) if st_rec.get("cooldown_until") else None

    prev_exhausted_ready = bool(
        cached_q is not None
        and is_quota_exhausted(cached_q, threshold=quota_threshold)
        and (
            (cd_until is not None and cd_until <= now)
            or (
                cd_until is None
                and _is_exhausted_quota_reset_expired(cached_q, threshold=quota_threshold, now_ts=now)
            )
        )
    )

    if cached_q is not None:
        fetched_at = float(cached_q.get("fetched_at") or 0.0)
        age = max(0.0, now - fetched_at)
        max_pct = max_quota_usage_pct(cached_q)
    else:
        age = float("inf")
        max_pct = 0

    if not force_live and lazy:
        # Only open Settings when confirming cooldown/reset recovery or watching a high-water (>=80%) account
        needs_high_water_refresh = (
            cached_q is not None
            and max_pct >= QUOTA_HIGH_WATER_REFRESH_PCT
            and age >= QUOTA_CACHE_TTL_SEC
        )
        if not prev_exhausted_ready and not needs_high_water_refresh:
            return cached_q, state
    elif not force_live:
        # Non-lazy mode (`--lazy-quota off`): follow adaptive TTL (30m / 15m / 5m)
        if cached_q is not None and not prev_exhausted_ready:
            if age < _quota_cache_ttl_for_pct(max_pct):
                return cached_q, state

    live_q = _read_usage_limits_unlocked(
        cua,
        pid,
        window_id,
        win_info,
        force_refresh=bool(prev_exhausted_ready or force_live),
    )
    obs_em = norm_em or (str(live_q.get("active_account") or "").strip().lower() or None)
    exhausted = is_quota_exhausted(live_q, threshold=quota_threshold)
    cd_until_new = compute_cooldown_until(live_q, threshold=quota_threshold) if exhausted else None
    extra_tier = live_q.get("ax_detected_tier")
    updated_state = update_accounts_state_observation(
        active_account=obs_em,
        discovered_accounts=live_q.get("accounts"),
        tier=extra_tier,
        tier_source="ax" if extra_tier else None,
        quota=live_q,
        cooldown_until=cd_until_new,
        clear_cooldown=not exhausted,
        cooldown_reason="quota_threshold_reached" if exhausted else None,
    )
    return live_q, updated_state


def _attempt_single_account_ui_dispatch_unlocked(
    cua: CuaClient,
    pid: int,
    window_id: int,
    win_info: Dict[str, Any],
    *,
    mode: str,
    model: Optional[str],
    thinking: Optional[str],
    composer_prompt: str,
    required_paths: List[Path],
    allow_home: bool,
    active_account: Optional[str],
    guard_silent_downgrade: bool,
    reuse_conversation: Optional[str] = None,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT_TASKS,
    target_workdir: Optional[Path] = None,
    authorized_folders: Optional[Sequence[Dict[str, str]]] = None,
    virtual_display_mode: str = DEFAULT_VIRTUAL_DISPLAY_MODE,
) -> Dict[str, Any]:
    """
    Execute a single UI dispatch attempt on the currently active account inside `dispatch_lock`,
    enforcing concurrency preflight, optional safe conversation reuse (`--reuse-conversation`),
    cross-Space virtual-display rescue (`virtual_display_mode`), and Layer-2/Layer-3 quota gates.
    """
    mounted_folders: List[Dict[str, str]] = []
    window_title = ""
    started = False
    backend_used = "cua_driver"
    conversation_id: Optional[str] = None
    model_selection_info: Dict[str, Any] = {}
    observed_active_account: Optional[str] = active_account
    reused_conversation = False
    reuse_reason: Optional[str] = None
    virtual_display_rescue_info: Optional[Dict[str, Any]] = None

    reuse_raw = (reuse_conversation or "").strip()
    reuse_auto = reuse_raw.lower() == "auto"
    reuse_explicit_cid = (
        native_ax.normalize_conversation_id(reuse_raw) if (reuse_raw and not reuse_auto) else None
    )
    eff_auth_folders = list(
        authorized_folders
        if authorized_folders is not None
        else _read_cached_folders(account=observed_active_account)
    )
    eff_target_wd = target_workdir or (required_paths[0] if required_paths else None)
    reuse_auth_folders = _enrich_folders_from_job_history(
        eff_auth_folders,
        target_workdir=eff_target_wd,
    )

    def _resolve_targets(live_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return _resolve_unique_folders(required_paths, live_items, allow_home=allow_home)

    guard_default = bool(guard_silent_downgrade or mode == "task")

    if _can_use_native_ax(win_info):
        try:
            with _open_native_session(pid, window_id) as nax:
                we_opened_sidebar = False
                we_opened_for_sb = False
                try:
                    # Passively observe active account if unknown and sidebar is already open
                    if not observed_active_account:
                        acct_btn = nax._find_account_menu_button()
                        if acct_btn:
                            nax.ax.release(acct_btn)
                            try:
                                disc_p = nax.discover_accounts()
                                if disc_p.get("active_account"):
                                    observed_active_account = disc_p["active_account"]
                                    update_accounts_state_observation(
                                        active_account=observed_active_account,
                                        discovered_accounts=disc_p.get("accounts"),
                                    )
                            except Exception:
                                pass

                    # Open sidebar once for concurrency preflight, conversation reuse, and before_ids capture
                    we_opened_for_sb = nax.ensure_sidebar_open()
                    we_opened_sidebar = we_opened_for_sb
                    sidebar_rows = nax.list_sidebar_conversations()
                    _raise_if_concurrency_limit_reached(
                        sidebar_rows,
                        max_concurrent=max_concurrent,
                        account=observed_active_account,
                        mode=mode,
                        stage="preflight",
                    )
                    before_ids = [r["conversation_id"] for r in sidebar_rows]

                    reuse_info: Optional[Dict[str, Any]] = None
                    if reuse_explicit_cid:
                        reuse_info = nax.verify_reused_conversation(
                            reuse_explicit_cid,
                            mode=mode,
                            target_workdir=eff_target_wd,
                            authorized_folders=reuse_auth_folders,
                        )
                        reused_conversation = True
                        reuse_reason = "explicit"
                        we_opened_sidebar = we_opened_for_sb or bool(reuse_info.get("we_opened_sidebar"))
                    elif reuse_auto:
                        for cand_cid in _find_reuse_candidates(eff_target_wd, sidebar_rows, reuse_auth_folders):
                            try:
                                reuse_info = nax.verify_reused_conversation(
                                    cand_cid,
                                    mode=mode,
                                    target_workdir=eff_target_wd,
                                    authorized_folders=reuse_auth_folders,
                                )
                                reused_conversation = True
                                reuse_reason = "auto_same_workdir"
                                we_opened_sidebar = we_opened_for_sb or bool(reuse_info.get("we_opened_sidebar"))
                                break
                            except RuntimeError:
                                continue

                    if reused_conversation and reuse_info is not None:
                        conversation_id = reuse_info["conversation_id"]
                        if mode == "task":
                            mounted_folders = _build_reused_mounted_folders(
                                reuse_info.get("chip_label", ""),
                                reuse_info.get("chip_help", ""),
                                eff_target_wd,
                                eff_auth_folders,
                            )
                    else:
                        we_opened_prep = nax.prepare_new_view(mode=mode)
                        we_opened_sidebar = we_opened_for_sb or we_opened_prep

                    # Layer 3 pre-submit composer quota banner check
                    if guard_silent_downgrade:
                        banner_pre = nax.check_composer_quota_banner()
                        if banner_pre:
                            raise DelegateError(
                                f"Gemini.app composer displayed quota limit banner ('{banner_pre}'). "
                                "Refusing to submit on a downgraded model.",
                                code="QUOTA_EXHAUSTED",
                                details={"account": observed_active_account, "banner": banner_pre},
                            )

                    if mode == "task" and not reused_conversation:
                        live_folders, mounted_folders = nax.mount_folders(_resolve_targets)
                        _write_cached_folders(live_folders, account=observed_active_account)

                    # Layer 2 model selection & silent-downgrade popover gate
                    # Deep Research defaults to Carbon when no explicit model is passed
                    # so it never silently inherits a leftover Helium selection.
                    effective_model = model or ("carbon" if mode == "deep-research" else None)
                    if effective_model or thinking or (guard_silent_downgrade and mode == "task"):
                        model_selection_info = nax.select_model(
                            effective_model,
                            thinking,
                            mode=mode,
                            guard_default_quota=guard_default and guard_silent_downgrade,
                        )

                    if guard_silent_downgrade:
                        banner_post_model = nax.check_composer_quota_banner()
                        if banner_post_model:
                            raise DelegateError(
                                f"Gemini.app composer displayed quota limit banner ('{banner_post_model}'). "
                                "Refusing to submit on a downgraded model.",
                                code="QUOTA_EXHAUSTED",
                                details={"account": observed_active_account, "banner": banner_post_model},
                            )

                    try:
                        window_title, started = nax.insert_prompt_and_submit(composer_prompt)
                    except RuntimeError as sub_exc:
                        if str(sub_exc) == "SEND_BTN_MISSING" and max_concurrent > 0:
                            post_rows = nax.list_sidebar_conversations()
                            _raise_if_concurrency_limit_reached(
                                post_rows,
                                max_concurrent=max_concurrent,
                                account=observed_active_account,
                                mode=mode,
                                stage="submit_btn_hidden_or_disabled",
                            )
                        raise

                    if not reused_conversation:
                        cid, opened_post = nax.capture_new_conversation_id(
                            before_ids,
                            timeout_sec=5.0 if mode in ("ask", "deep-research") else 3.0,
                        )
                        conversation_id = cid
                        we_opened_sidebar = we_opened_sidebar or opened_post

                    res_native: Dict[str, Any] = {
                        "backend": "native_ax",
                        "mounted_folders": mounted_folders,
                        "model_selection_info": model_selection_info,
                        "window_title": window_title,
                        "started": started,
                        "conversation_id": conversation_id,
                        "active_account": observed_active_account,
                        "gemini_pid": int(pid),
                        "window_id": int(window_id),
                    }
                    if reused_conversation:
                        res_native["reused_conversation"] = True
                        if reuse_reason:
                            res_native["reuse_reason"] = reuse_reason
                    return res_native
                finally:
                    nax.dismiss_open_popover_if_any()
                    nax.dismiss_open_menu_if_any()
                    nax.restore_sidebar(we_opened_sidebar)
        except native_ax.NativeAXUnavailable:
            pass
        except DelegateError:
            raise
        except RuntimeError as exc:
            # Automatically degrade to cua-driver multi-window menu / reuse fallback on FOLDER_MENU_EMPTY
            if str(exc) == "FOLDER_MENU_EMPTY" and not reused_conversation:
                pass
            else:
                raise _map_native_runtime_error(exc, requested_model=model) from exc

    # CUA fallback path (also handles off-Space windows and native_ax FOLDER_MENU_EMPTY degradation)
    sidebar_was_open = False
    ephemeral_vd_cleanup: Optional[Dict[str, Any]] = None
    try:
        we_opened_pre, sb_pre_els = _cua_ensure_sidebar_open(cua, pid, window_id)
        sidebar_was_open = not we_opened_pre
        cua_sidebar_rows = _cua_list_sidebar_conversations(sb_pre_els)
        _raise_if_concurrency_limit_reached(
            cua_sidebar_rows,
            max_concurrent=max_concurrent,
            account=observed_active_account,
            mode=mode,
            stage="preflight",
        )
        before_ids_cua = [r["conversation_id"] for r in cua_sidebar_rows]

        cur_els: List[Dict[str, Any]] = sb_pre_els
        reuse_info_cua: Optional[Dict[str, Any]] = None
        if reuse_explicit_cid:
            reuse_info_cua, cur_els, _ = _cua_verify_and_select_reused_conversation(
                cua,
                pid,
                window_id,
                reuse_explicit_cid,
                mode=mode,
                target_workdir=eff_target_wd,
                authorized_folders=reuse_auth_folders,
            )
            reused_conversation = True
            reuse_reason = "explicit"
        elif reuse_auto:
            for cand_cid in _find_reuse_candidates(eff_target_wd, cua_sidebar_rows, reuse_auth_folders):
                try:
                    reuse_info_cua, cur_els, _ = _cua_verify_and_select_reused_conversation(
                        cua,
                        pid,
                        window_id,
                        cand_cid,
                        mode=mode,
                        target_workdir=eff_target_wd,
                        authorized_folders=reuse_auth_folders,
                    )
                    reused_conversation = True
                    reuse_reason = "auto_same_workdir"
                    break
                except DelegateError:
                    continue

        if reused_conversation and reuse_info_cua is not None:
            conversation_id = reuse_info_cua["conversation_id"]
            if mode == "task":
                mounted_folders = _build_reused_mounted_folders(
                    reuse_info_cua.get("chip_label", ""),
                    reuse_info_cua.get("chip_help", ""),
                    eff_target_wd,
                    reuse_auth_folders,
                )
        else:
            _, cur_els = _prepare_new_view(cua, pid, window_id, mode=mode)

        if guard_silent_downgrade:
            cua_banner = detect_cua_composer_quota_banner(cur_els)
            if cua_banner:
                raise DelegateError(
                    f"Gemini.app composer displayed quota limit banner ('{cua_banner}'). "
                    "Refusing to submit on a downgraded model.",
                    code="QUOTA_EXHAUSTED",
                    details={"account": observed_active_account, "banner": cua_banner},
                )

        if mode == "task" and not reused_conversation:
            try:
                clean_live, mounted_folders, cur_els = _cua_mount_folders(
                    cua, pid, window_id, cur_els, _resolve_targets
                )
                _write_cached_folders(clean_live, account=observed_active_account)
            except DelegateError as m_exc:
                if m_exc.code != "FOLDER_MENU_EMPTY":
                    raise
                # Layer 2 zero-menu fallback: reuse a verified idle thread covering target_workdir
                tried_cands = _find_reuse_candidates(eff_target_wd, cua_sidebar_rows, reuse_auth_folders)
                for cand_cid in tried_cands:
                    try:
                        reuse_info_cua, cur_els, _ = _cua_verify_and_select_reused_conversation(
                            cua,
                            pid,
                            window_id,
                            cand_cid,
                            mode=mode,
                            target_workdir=eff_target_wd,
                            authorized_folders=reuse_auth_folders,
                        )
                        reused_conversation = True
                        reuse_reason = "folder_menu_empty_fallback"
                        conversation_id = reuse_info_cua["conversation_id"]
                        mounted_folders = _build_reused_mounted_folders(
                            reuse_info_cua.get("chip_label", ""),
                            reuse_info_cua.get("chip_help", ""),
                            eff_target_wd,
                            reuse_auth_folders,
                        )
                        break
                    except DelegateError:
                        continue

                # Layer 3 virtual-display rescue: ONLY when off-Space (`on_current_space is False`)!
                # Same-Space dispatches NEVER touch `agent_display` (strict 0-flicker invariant).
                is_cross_space = win_info.get("on_current_space") is False
                eff_vd_mode = validate_virtual_display_mode(virtual_display_mode)
                vd_rescue_err: Optional[str] = None

                if not reused_conversation and is_cross_space and eff_vd_mode in ("auto", "persistent"):
                    vd_sess = DEFAULT_AGENT_DISPLAY_SESSION
                    try:
                        existing_vds = cua.list_agent_displays(session=vd_sess)
                        reused_vd = bool(existing_vds)
                        if not reused_vd and eff_vd_mode == "auto":
                            fs_video_active, fs_video_reason = native_ax.is_fullscreen_video_active()
                            if fs_video_active:
                                raise DelegateError(
                                    "Fullscreen video playback is actively preventing display sleep "
                                    f"({fs_video_reason or 'PreventUserIdleDisplaySleep'}); skipping ephemeral "
                                    "`--virtual-display auto` cold hotplug to avoid screen blackout / DRM handshake "
                                    "flicker. Run `gemini-app-delegate display on` once to park Gemini.app on a "
                                    "persistent virtual display, or retry with `--virtual-display persistent` / "
                                    "`--reuse-conversation auto`.",
                                    code="FULLSCREEN_VIDEO_ACTIVE_DISPLAY_HOTPLUG_SKIPPED",
                                    details={
                                        "on_current_space": win_info.get("on_current_space"),
                                        "window_id": window_id,
                                        "virtual_display_mode": eff_vd_mode,
                                        "video_assertion": fs_video_reason,
                                        "reuse_candidates_tried": tried_cands,
                                        "suggested_commands": [
                                            "gemini-app-delegate display on",
                                            "gemini-app-delegate run --virtual-display persistent ...",
                                            "gemini-app-delegate run --reuse-conversation auto ...",
                                        ],
                                    },
                                )
                        if existing_vds:
                            vd_disp = existing_vds[0]
                        else:
                            vd_disp = cua.create_agent_display(session=vd_sess)

                        orig_bounds = dict(win_info.get("bounds") or {})
                        _verify_extended_virtual_display_not_mirrored(
                            cua,
                            vd_disp,
                            orig_bounds=orig_bounds,
                            created_now=not reused_vd,
                            session=vd_sess,
                        )
                        parked = _compute_parked_window_frame(orig_bounds, vd_disp)
                        if eff_vd_mode == "auto":
                            ephemeral_vd_cleanup = {
                                "session": vd_sess,
                                "created_display_id": None if reused_vd else int(vd_disp["display_id"]),
                                "original_bounds": orig_bounds,
                                "moved_window": False,
                            }
                        cua.set_window_frame(
                            pid,
                            window_id,
                            parked["x"],
                            parked["y"],
                            parked["w"],
                            parked["h"],
                            session=vd_sess,
                        )
                        if ephemeral_vd_cleanup is not None:
                            ephemeral_vd_cleanup["moved_window"] = True
                        if eff_vd_mode == "persistent":
                            saved_vd = load_virtual_display_state()
                            persist_orig = (
                                dict(saved_vd["original_bounds"])
                                if (
                                    _window_bounds_on_display(orig_bounds, vd_disp)
                                    and isinstance(saved_vd.get("original_bounds"), dict)
                                )
                                else (orig_bounds or {"x": 80, "y": 80, "w": 1200, "h": 820})
                            )
                            save_virtual_display_state(
                                {
                                    "active": True,
                                    "session": vd_sess,
                                    "display_id": int(vd_disp["display_id"]),
                                    "display": vd_disp,
                                    "pid": pid,
                                    "window_id": window_id,
                                    "original_bounds": persist_orig,
                                    "parked_bounds": parked,
                                    "reused_existing_display": reused_vd,
                                    "keepalive_pid": saved_vd.get("keepalive_pid")
                                    if _is_pid_alive(saved_vd.get("keepalive_pid"))
                                    else None,
                                    "enabled_at": round(time.time(), 3),
                                }
                            )

                        _, cur_els = _prepare_new_view(cua, pid, window_id, mode=mode)
                        clean_live, mounted_folders, cur_els = _cua_mount_folders(
                            cua, pid, window_id, cur_els, _resolve_targets
                        )
                        _write_cached_folders(clean_live, account=observed_active_account)
                        virtual_display_rescue_info = {
                            "mode": eff_vd_mode,
                            "display_id": int(vd_disp["display_id"]),
                            "reused_existing_display": reused_vd,
                            "ephemeral_cleaned_up": eff_vd_mode == "auto",
                        }
                    except DelegateError as vd_exc:
                        if vd_exc.code in (
                            "FOLDER_NOT_AUTHORIZED",
                            "HOME_MOUNT_REFUSED",
                            "FULLSCREEN_VIDEO_ACTIVE_DISPLAY_HOTPLUG_SKIPPED",
                        ):
                            raise
                        vd_rescue_err = f"{vd_exc.code}: {vd_exc}"

                if not reused_conversation and not mounted_folders:
                    err_details: Dict[str, Any] = {
                        "on_current_space": win_info.get("on_current_space"),
                        "is_on_screen": win_info.get("is_on_screen"),
                        "window_id": window_id,
                        "reuse_candidates_tried": tried_cands,
                        "virtual_display_mode": eff_vd_mode,
                        "suggested_commands": [
                            "gemini-app-delegate display on",
                            "gemini-app-delegate run --virtual-display auto ...",
                            "gemini-app-delegate run --reuse-conversation auto ...",
                        ],
                    }
                    if vd_rescue_err:
                        err_details["virtual_display_rescue_error"] = vd_rescue_err
                    if is_cross_space:
                        msg_hint = (
                            "Could not read Connected Folders menu items while Gemini.app is on another macOS Space "
                            "(e.g. during Fullscreen Video), and no idle conversation covering this workdir was available to reuse. "
                            "Run `gemini-app-delegate display on` once before fullscreen video to park Gemini.app on a "
                            "zero-flicker background virtual display, pass `--virtual-display auto` (or "
                            "`gemini-app-delegate accounts config --virtual-display auto`), or pass `--reuse-conversation <cid|auto>`."
                        )
                        if vd_rescue_err:
                            msg_hint += f" (Virtual display rescue failed: {vd_rescue_err})"
                    else:
                        msg_hint = (
                            "Could not read Connected Folders menu items from Gemini.app. "
                            "Retry with `--reuse-conversation <cid|auto>` to continue an idle thread already mounted "
                            "with this folder, or verify Gemini.app's main window is responsive."
                        )
                    raise DelegateError(msg_hint, code="FOLDER_MENU_EMPTY", details=err_details) from m_exc

        if model or thinking or (guard_silent_downgrade and mode == "task"):
            model_selection_info, cur_els = _cua_select_model(
                cua,
                pid,
                window_id,
                cur_els,
                model=model,
                thinking=thinking,
                mode=mode,
                guard_default_quota=guard_default and guard_silent_downgrade,
            )

        textarea = find_composer_element(cur_els)
        if not textarea:
            st = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)
            textarea = find_composer_element(st["elements"])
        if not textarea:
            raise DelegateError("Could not find composer AXTextArea input box.", code="TEXTAREA_MISSING")
        cua.type_into(pid, window_id, textarea["element_token"], composer_prompt, post_action_wait="none")
        time.sleep(0.2)

        st_send = cua.get_elements(pid, window_id, max_depth=14, max_elements=400, timeout_ms=5000)
        send_btn = find_element(st_send["elements"], roles=("AXButton",), ids=SEND_BTN_IDS, labels=SEND_BTN_LABELS)
        if not send_btn or send_btn.get("enabled") is False:
            if max_concurrent > 0:
                _, post_sb = _cua_ensure_sidebar_open(cua, pid, window_id)
                _raise_if_concurrency_limit_reached(
                    _cua_list_sidebar_conversations(post_sb),
                    max_concurrent=max_concurrent,
                    account=observed_active_account,
                    mode=mode,
                    stage="submit_btn_hidden_or_disabled",
                )
            raise DelegateError("Inserted prompt, but submit button did not appear.", code="SEND_BTN_MISSING")
        cua.click_token(pid, window_id, send_btn["element_token"], post_action_wait="none")

        poll_deadline = time.monotonic() + 1.5
        st_after_els: List[Dict[str, Any]] = []
        while True:
            time.sleep(0.2)
            st_after = cua.get_elements(pid, window_id, max_depth=12, max_elements=250, timeout_ms=5000)
            st_after_els = st_after["elements"]
            if find_element(st_after_els, roles=("AXButton",), ids=STOP_BTN_IDS, labels=STOP_BTN_LABELS):
                started = True
                break
            if time.monotonic() >= poll_deadline:
                started = False
                break
        win_el = find_element(st_after_els, roles=("AXWindow",))
        window_title = str((win_el or {}).get("title") or (win_el or {}).get("label") or "")

        if not reused_conversation:
            before_set = set(before_ids_cua)
            cid_deadline = time.monotonic() + (5.0 if mode in ("ask", "deep-research") else 3.0)
            _, sb_post_els = _cua_ensure_sidebar_open(cua, pid, window_id)
            while True:
                rows_post = _cua_list_sidebar_conversations(sb_post_els)
                new_row = next((r for r in rows_post if r["conversation_id"] not in before_set), None)
                if new_row:
                    conversation_id = str(new_row["conversation_id"])
                    break
                if time.monotonic() >= cid_deadline:
                    sel_row = next((r for r in rows_post if r.get("selected")), None)
                    if sel_row:
                        conversation_id = str(sel_row["conversation_id"])
                    break
                time.sleep(0.25)
                sb_post_els = cua.get_elements(
                    pid,
                    window_id,
                    max_depth=14,
                    max_elements=SIDEBAR_READ_MAX_ELEMENTS,
                    timeout_ms=4000,
                )["elements"]

        res_cua: Dict[str, Any] = {
            "backend": backend_used,
            "mounted_folders": mounted_folders,
            "model_selection_info": model_selection_info,
            "window_title": window_title,
            "started": started,
            "conversation_id": conversation_id,
            "active_account": observed_active_account,
            "gemini_pid": int(pid),
            "window_id": int(window_id),
        }
        if reused_conversation:
            res_cua["reused_conversation"] = True
            if reuse_reason:
                res_cua["reuse_reason"] = reuse_reason
        if virtual_display_rescue_info is not None:
            res_cua["virtual_display_rescue"] = virtual_display_rescue_info
        return res_cua
    finally:
        _dismiss_open_popover_if_any(cua, pid, window_id)
        _dismiss_open_menu_if_any(cua, pid, window_id)
        _restore_sidebar(cua, pid, window_id, sidebar_was_open)
        if ephemeral_vd_cleanup is not None:
            vd_sess_clean = str(ephemeral_vd_cleanup.get("session") or DEFAULT_AGENT_DISPLAY_SESSION)
            orig_b = ephemeral_vd_cleanup.get("original_bounds")
            if ephemeral_vd_cleanup.get("moved_window") and isinstance(orig_b, dict) and float(orig_b.get("w", orig_b.get("width", 0)) or 0) > 0:
                try:
                    cua.set_window_frame(
                        pid,
                        window_id,
                        float(orig_b.get("x", 80)),
                        float(orig_b.get("y", 80)),
                        float(orig_b.get("w", orig_b.get("width", 1200))),
                        float(orig_b.get("h", orig_b.get("height", 820))),
                        session=vd_sess_clean,
                    )
                except Exception:
                    pass
            created_did = ephemeral_vd_cleanup.get("created_display_id")
            if created_did is not None:
                try:
                    cua.remove_agent_display(int(created_did), session=vd_sess_clean)
                except Exception:
                    pass
                if not load_virtual_display_state().get("active"):
                    try:
                        cua.call("end_session", {"session": vd_sess_clean}, timeout=5.0)
                    except Exception:
                        pass


def _probe_unknown_accounts_when_idle_unlocked(
    cua: CuaClient,
    pid: int,
    window_id: int,
    win_info: Dict[str, Any],
    *,
    cur_active: Optional[str],
    signed_in: Sequence[str],
    state: Dict[str, Any],
    config: Dict[str, Any],
    quota_threshold: int,
) -> Tuple[int, int, Dict[str, Any], Optional[str], Dict[str, Any]]:
    """
    Zero-config onboarding optimization for `--account auto` / `auto_switch`:
    When `Gemini.app` is idle (0 active tasks) and the currently active account is NOT `ultra`,
    automatically probe any unscanned (`unknown`-tier) signed-in accounts so a higher-tier
    `Ultra` account is discovered and used immediately without requiring a manual `accounts scan`.

    Stops early as soon as a healthy (`not exhausted`) `ultra` account is found to minimize restarts.
    """
    if not cur_active or len(signed_in) <= 1:
        return pid, window_id, win_info, cur_active, state

    cur_tier, _ = resolve_effective_tier(cur_active, state=state, config=config)
    if cur_tier == "ultra":
        return pid, window_id, win_info, cur_active, state

    unknown_others = [
        em
        for em in signed_in
        if em != cur_active and resolve_effective_tier(em, state=state, config=config)[0] == "unknown"
    ]
    if not unknown_others:
        return pid, window_id, win_info, cur_active, state

    cur_pid, cur_wid, cur_win = pid, window_id, win_info
    cur_email: Optional[str] = cur_active
    cur_state = state

    lazy_quota = bool(config.get("lazy_quota_check", True))
    for candidate in unknown_others:
        cur_pid, cur_wid, cur_win, sw_info = _switch_account_unlocked(cua, candidate, force=True)
        cur_email = sw_info["active_account"]
        quota: Optional[Dict[str, Any]] = None
        extra_ax: List[str] = []
        if not lazy_quota:
            quota = _read_usage_limits_unlocked(cua, cur_pid, cur_wid, cur_win, force_refresh=False)
            if quota.get("ax_detected_tier"):
                extra_ax = [f"Google AI {quota['ax_detected_tier'].capitalize()}"]
        det_tier, det_src, _ = _detect_active_account_tier_unlocked(
            cua,
            cur_pid,
            cur_wid,
            cur_win,
            active_email=cur_email,
            config=config,
            extra_ax_texts=extra_ax,
            allow_ocr=True,
        )
        exhausted = is_quota_exhausted(quota, threshold=quota_threshold) if quota is not None else False
        cd_until = compute_cooldown_until(quota, threshold=quota_threshold) if (quota and exhausted) else None
        cur_state = update_accounts_state_observation(
            active_account=cur_email,
            discovered_accounts=list(signed_in),
            tier=det_tier,
            tier_source=det_src,
            quota=quota,
            cooldown_until=cd_until,
            clear_cooldown=bool(quota is not None and not exhausted),
            cooldown_reason="quota_threshold_reached" if exhausted else None,
        )
        eff_tier, _ = resolve_effective_tier(cur_email, state=cur_state, config=config)
        if eff_tier == "ultra" and not exhausted:
            break

    return cur_pid, cur_wid, cur_win, cur_email, cur_state


def _enrich_folder_not_authorized_error(
    exc: DelegateError,
    *,
    account: Optional[str] = None,
    failover_history: Optional[List[Dict[str, Any]]] = None,
) -> DelegateError:
    target = str((exc.details or {}).get("target") or "<path>")
    msg = str(exc)
    if "folders add" not in msg:
        msg = (
            f"{msg} Run `gemini-app-delegate folders add {target}` "
            "or pass `--auto-authorize-folder` to authorize it automatically."
        )
    details = dict(exc.details or {})
    if account:
        details["account"] = account
    if failover_history:
        details["failover_history"] = list(failover_history)
    return DelegateError(msg, code=exc.code, details=details)


def dispatch_task(
    cua: CuaClient,
    *,
    prompt: str,
    workdir: Optional[Path],
    extra_folders: List[Path],
    context_files: List[str],
    result_file: Optional[Path],
    direct_edit: bool,
    allow_home: bool,
    caller: str,
    lang: str = "auto",
    mode: str = "task",
    model: Optional[str] = None,
    thinking: Optional[str] = None,
    auto_confirm: bool = True,
    plan_confirm_timeout: float = 45.0,
    account: Optional[str] = None,
    quota_threshold: Optional[int] = None,
    check_quota: bool = False,
    force_switch: bool = False,
    failover: bool = True,
    auto_authorize_folder: bool = False,
    title: Optional[str] = None,
    reuse_conversation: Optional[str] = None,
    max_concurrent: Optional[int] = None,
    virtual_display: Optional[str] = None,
    auto_context: bool = True,
    skills: Optional[Sequence[str]] = None,
    night_mode: bool = False,
) -> Dict[str, Any]:
    config = load_accounts_config()
    eff_max_concurrent = _resolve_max_concurrent(max_concurrent, config)
    eff_virtual_display = _resolve_virtual_display_mode(virtual_display, config)
    eff_threshold = validate_quota_threshold(
        quota_threshold if quota_threshold is not None else config.get("quota_threshold")
    )
    validate_mode_options(
        mode=mode,
        direct_edit=direct_edit,
        thinking=thinking,
        quota_threshold=eff_threshold,
        virtual_display=eff_virtual_display,
    )

    eff_account_req: Optional[str] = account
    if eff_account_req is None:
        if config.get("default_account"):
            eff_account_req = str(config["default_account"]).strip().lower()
        elif config.get("auto_switch"):
            eff_account_req = "auto"
    elif eff_account_req:
        eff_account_req = eff_account_req.strip().lower()

    multi_account_active = bool(
        eff_account_req is not None or check_quota or bool(config.get("auto_switch", False))
    )
    prefer_highest = bool(config.get("prefer_highest_tier_when_idle", True))
    eff_auto_authorize = bool(auto_authorize_folder or config.get("auto_authorize_folders", False))

    dispatch_started = time.monotonic()
    resolved_lang = detect_prompt_lang(prompt, lang)
    explicit_workdir = workdir.resolve() if workdir is not None else None
    if explicit_workdir is not None:
        explicit_workdir.mkdir(parents=True, exist_ok=True)

    inline_context_info: Optional[Dict[str, Any]] = None
    inline_composer_prompt = ""
    if mode in ("ask", "deep-research"):
        inline_composer_prompt, inline_context_info = build_inline_prompt_with_context(
            prompt,
            context_files,
            workdir=explicit_workdir,
            budget_chars=INLINE_CONTEXT_BUDGET_CHARS,
            lang=resolved_lang,
        )

    job_id = make_job_id()
    resolved_extras = [p.resolve() for p in extra_folders]
    explicit_result_file = result_file.resolve() if result_file is not None else None
    skill_payloads: List[Dict[str, Any]] = []
    if mode == "task" or skills:
        skill_payloads = resolve_skill_payloads(
            skills or (),
            prompt,
            scan_prompt=bool(auto_context and mode == "task"),
        )

    # Paths known independently of any account's default_root for workdir-aware account ranking
    routing_required_paths: List[Path] = []
    if mode == "task":
        if explicit_workdir is not None:
            routing_required_paths.append(explicit_workdir)
        if explicit_result_file is not None:
            routing_required_paths.append(explicit_result_file.parent)
        routing_required_paths.extend(resolved_extras)

    mirror_refreshed = False
    auto_context_cache: Dict[Tuple[Path, bool], Dict[str, str]] = {}
    auto_context_info_final: Optional[Dict[str, Any]] = None

    def _prepare_job_artifacts_for_account(
        target_acct: Optional[str],
    ) -> Tuple[Path, Path, Path, Path, str, List[Path], str]:
        nonlocal mirror_refreshed, auto_context_info_final
        acct_folders = _read_cached_folders(account=target_acct)
        default_root = choose_default_handoff_root(acct_folders)
        eff_wd = explicit_workdir if explicit_workdir is not None else default_root
        eff_wd.mkdir(parents=True, exist_ok=True)
        is_dedicated = explicit_workdir is None or eff_wd == default_root
        if is_dedicated:
            j_dir = eff_wd / job_id
        else:
            j_dir = eff_wd / ".gemini-handoff" / job_id
            ensure_git_local_exclude(eff_wd, ".gemini-handoff/")
        j_dir.mkdir(parents=True, exist_ok=True)
        t_file = j_dir / "task.md"
        r_file = explicit_result_file if explicit_result_file is not None else (j_dir / "result.md")
        r_file.parent.mkdir(parents=True, exist_ok=True)
        resolved_title = derive_task_title(prompt, workdir=eff_wd, explicit_title=title)

        auto_ctx_info: Optional[Dict[str, Any]] = None
        if mode == "task" or skill_payloads:
            mounted_roots: List[Path] = []
            for cand_p in [eff_wd, j_dir, r_file.parent] + list(resolved_extras):
                if acct_folders:
                    try:
                        matched_f = resolve_authorized_folder(cand_p, acct_folders, allow_home=allow_home)
                        raw_fp = matched_f.get("resolved_path") or matched_f.get("path")
                        if raw_fp:
                            mounted_roots.append(Path(os.path.expanduser(str(raw_fp))).resolve())
                            continue
                    except Exception:
                        pass
                mounted_roots.append(cand_p.resolve())
            agent_ctx_mounted = _is_agent_context_mounted_in_sandbox(mounted_roots)
            snapshots: Optional[Dict[str, str]] = None
            if mode == "task" and auto_context:
                if not mirror_refreshed:
                    _maybe_refresh_agent_context_mirror()
                    mirror_refreshed = True
                cache_key = (eff_wd.resolve(), agent_ctx_mounted)
                snapshots = auto_context_cache.get(cache_key)
                if snapshots is None:
                    snapshots = _collect_auto_context_snapshots(
                        workdir=eff_wd,
                        title=resolved_title,
                        agent_context_mounted=agent_ctx_mounted,
                    )
                    auto_context_cache[cache_key] = snapshots
            auto_ctx_info = _materialize_job_context_bundle(
                j_dir,
                auto_context_snapshots=snapshots,
                skill_payloads=skill_payloads,
                agent_context_mounted=agent_ctx_mounted,
            )
        auto_context_info_final = auto_ctx_info

        t_md = build_task_markdown(
            job_id=job_id,
            prompt=prompt,
            workdir=eff_wd,
            result_file=r_file,
            context_files=context_files,
            direct_edit=direct_edit,
            caller=caller,
            lang=resolved_lang,
            mode=mode,
            model=model,
            thinking=thinking,
            auto_context_info=auto_ctx_info,
        )
        t_file.write_text(t_md, encoding="utf-8")
        if mode == "task":
            c_prompt = build_dispatch_prompt(t_file, r_file, resolved_lang, title=resolved_title)
            req_p = [eff_wd, t_file.parent, r_file.parent] + list(resolved_extras)
        else:
            c_prompt = (
                f"{resolved_title}\n\n{inline_composer_prompt}"
                if (title and title.strip())
                else inline_composer_prompt
            )
            req_p = []
        return eff_wd, j_dir, t_file, r_file, c_prompt, req_p, resolved_title

    attempt_res: Optional[Dict[str, Any]] = None
    dispatched_account: Optional[str] = None
    dispatched_tier: Optional[str] = None
    failover_history: List[Dict[str, Any]] = []
    auto_authorized_records: List[Dict[str, Any]] = []
    effective_workdir: Optional[Path] = explicit_workdir
    job_dir: Optional[Path] = None
    task_file: Optional[Path] = None
    final_result_file: Optional[Path] = explicit_result_file
    resolved_job_title: str = derive_task_title(prompt, workdir=explicit_workdir, explicit_title=title)

    try:
        with dispatch_lock():
            if night_mode:
                enable_night_mode(dim=False, source="run")
            _touch_persistent_virtual_display_ttl(cua)
            pid, window_id, win_info = _find_gemini_window_waiting_lease(cua)
            with native_ax.session_focus_guard(pid):
                initial_state = load_accounts_state()

                if not multi_account_active:
                    live_acct = initial_state.get("active_account")
                    (
                        effective_workdir,
                        job_dir,
                        task_file,
                        final_result_file,
                        composer_prompt,
                        required_paths,
                        resolved_job_title,
                    ) = _prepare_job_artifacts_for_account(live_acct)
                    try:
                        attempt_res = _attempt_single_account_ui_dispatch_unlocked(
                            cua,
                            pid,
                            window_id,
                            win_info,
                            mode=mode,
                            model=model,
                            thinking=thinking,
                            composer_prompt=composer_prompt,
                            required_paths=required_paths,
                            allow_home=allow_home,
                            active_account=live_acct,
                            guard_silent_downgrade=bool(model),
                            reuse_conversation=reuse_conversation,
                            max_concurrent=eff_max_concurrent,
                            target_workdir=effective_workdir,
                            authorized_folders=_read_cached_folders(account=live_acct),
                            virtual_display_mode=eff_virtual_display,
                        )
                    except DelegateError as exc:
                        can_auto_auth = exc.code == "FOLDER_NOT_AUTHORIZED" or (
                            exc.code == "HOME_MOUNT_REFUSED"
                            and not allow_home
                            and all(rp.resolve() != Path.home().resolve() for rp in required_paths)
                        )
                        if can_auto_auth and eff_auto_authorize:
                            added = _authorize_missing_paths_unlocked(
                                cua,
                                pid,
                                window_id,
                                win_info,
                                required_paths=required_paths,
                                allow_home=allow_home,
                                account_email=live_acct,
                            )
                            auto_authorized_records.extend(added)
                            attempt_res = _attempt_single_account_ui_dispatch_unlocked(
                                cua,
                                pid,
                                window_id,
                                win_info,
                                mode=mode,
                                model=model,
                                thinking=thinking,
                                composer_prompt=composer_prompt,
                                required_paths=required_paths,
                                allow_home=allow_home,
                                active_account=live_acct,
                                guard_silent_downgrade=bool(model),
                                reuse_conversation=reuse_conversation,
                                max_concurrent=eff_max_concurrent,
                                target_workdir=effective_workdir,
                                authorized_folders=_read_cached_folders(account=live_acct),
                                virtual_display_mode=eff_virtual_display,
                            )
                        elif exc.code == "FOLDER_NOT_AUTHORIZED":
                            raise _enrich_folder_not_authorized_error(exc, account=live_acct) from exc
                        else:
                            raise

                    dispatched_account = attempt_res.get("active_account")
                    if dispatched_account:
                        st_now = load_accounts_state()
                        dispatched_tier, _ = resolve_effective_tier(dispatched_account, state=st_now, config=config)
                else:
                    # Wave 2/3 Multi-Account Workdir-Aware Priority Router + 3-Layer Quota Guard + Auto-Failover
                    disc = _discover_accounts_unlocked(cua, pid, window_id, win_info)
                    cur_active = (disc.get("active_account") or "").strip().lower() or None
                    signed_in = [str(x).strip().lower() for x in (disc.get("accounts") or []) if x]
                    if cur_active and cur_active not in signed_in:
                        signed_in.insert(0, cur_active)

                    state = update_accounts_state_observation(
                        active_account=cur_active,
                        discovered_accounts=signed_in,
                    )
                    task_info = _inspect_active_tasks_unlocked(cua, pid, window_id, win_info)
                    has_active_tasks = bool(task_info["has_active_task"])

                    # Passively detect active account tier if still unknown
                    if cur_active:
                        cur_tier, _ = resolve_effective_tier(cur_active, state=state, config=config)
                        if cur_tier == "unknown":
                            t_det, t_src, _ = _detect_active_account_tier_unlocked(
                                cua,
                                pid,
                                window_id,
                                win_info,
                                active_email=cur_active,
                                config=config,
                                allow_ocr=True,
                            )
                            state = update_accounts_state_observation(
                                active_account=cur_active,
                                tier=t_det,
                                tier_source=t_src,
                            )

                    wants_auto_route = eff_account_req == "auto" or (
                        eff_account_req is None and bool(config.get("auto_switch", False))
                    )
                    if wants_auto_route and prefer_highest and not has_active_tasks and cur_active and len(signed_in) > 1:
                        pid, window_id, win_info, cur_active, state = _probe_unknown_accounts_when_idle_unlocked(
                            cua,
                            pid,
                            window_id,
                            win_info,
                            cur_active=cur_active,
                            signed_in=signed_in,
                            state=state,
                            config=config,
                            quota_threshold=eff_threshold,
                        )

                    excluded: set[str] = set()
                    auto_auth_attempted: set[str] = set()
                    can_failover = bool(
                        failover
                        and (eff_account_req in (None, "auto") or bool(config.get("auto_switch", False)))
                        and not (eff_account_req and eff_account_req != "auto")
                    )
                    lazy_quota_cfg = bool(config.get("lazy_quota_check", True))
                    use_lazy_quota = bool(not check_quota and lazy_quota_cfg)
                    max_attempts = max(1, len(signed_in) + 1)

                    for _ in range(max_attempts):
                        state = load_accounts_state()
                        ranked = rank_accounts(
                            signed_in or ([cur_active] if cur_active else []),
                            state=state,
                            config=config,
                            quota_threshold=eff_threshold,
                            required_paths=routing_required_paths,
                            allow_home=allow_home,
                        )

                        if eff_account_req is None and check_quota and not config.get("auto_switch"):
                            target_em = cur_active
                            need_switch = False
                        else:
                            choice = choose_account_for_dispatch(
                                ranked,
                                active_account=cur_active,
                                requested_account=eff_account_req or "auto",
                                has_active_tasks=has_active_tasks,
                                prefer_highest_tier_when_idle=prefer_highest,
                                excluded_accounts=excluded,
                            )
                            target_em = choice["target_account"]
                            need_switch = bool(choice["requires_switch"])

                        if need_switch and target_em:
                            pid, window_id, win_info, sw_info = _switch_account_unlocked(
                                cua, target_em, force=force_switch
                            )
                            cur_active = sw_info["active_account"]
                            has_active_tasks = False
                            state = load_accounts_state()
                            sw_tier, _ = resolve_effective_tier(cur_active, state=state, config=config)
                            if sw_tier == "unknown":
                                t_det2, t_src2, _ = _detect_active_account_tier_unlocked(
                                    cua,
                                    pid,
                                    window_id,
                                    win_info,
                                    active_email=cur_active,
                                    config=config,
                                    allow_ocr=True,
                                )
                                state = update_accounts_state_observation(
                                    active_account=cur_active,
                                    tier=t_det2,
                                    tier_source=t_src2,
                                )

                        (
                            effective_workdir,
                            job_dir,
                            task_file,
                            final_result_file,
                            composer_prompt,
                            required_paths,
                            resolved_job_title,
                        ) = _prepare_job_artifacts_for_account(cur_active)

                        # Layer 1: Lazy-by-default Pre-dispatch Usage Limits (`用量限额`) check
                        quota_now, state = _ensure_fresh_quota_for_account_unlocked(
                            cua,
                            pid,
                            window_id,
                            win_info,
                            active_email=cur_active,
                            state=state,
                            config=config,
                            quota_threshold=eff_threshold,
                            force_live=bool(check_quota),
                            lazy=use_lazy_quota,
                        )
                        if is_quota_exhausted(quota_now, threshold=eff_threshold):
                            cd_ts = compute_cooldown_until(quota_now, threshold=eff_threshold)
                            state = update_accounts_state_observation(
                                active_account=cur_active,
                                quota=quota_now,
                                cooldown_until=cd_ts,
                                cooldown_reason="quota_threshold_reached",
                            )
                            if cur_active:
                                excluded.add(cur_active)
                            failover_history.append(
                                {
                                    "account": cur_active,
                                    "code": "QUOTA_EXHAUSTED",
                                    "max_used_pct": max_quota_usage_pct(quota_now),
                                    "cooldown_until": cd_ts,
                                }
                            )
                            remaining_elig = [
                                r for r in ranked if r["eligible"] and r["email"] not in excluded
                            ]
                            if can_failover and remaining_elig:
                                continue
                            if can_failover and not any(
                                h.get("code") == "FOLDER_NOT_AUTHORIZED" for h in failover_history
                            ):
                                ranked_after = rank_accounts(
                                    signed_in,
                                    state=state,
                                    config=config,
                                    quota_threshold=eff_threshold,
                                    required_paths=routing_required_paths,
                                    allow_home=allow_home,
                                )
                                choose_account_for_dispatch(
                                    ranked_after,
                                    active_account=cur_active,
                                    requested_account="auto",
                                    has_active_tasks=has_active_tasks,
                                    excluded_accounts=excluded,
                                )
                            raise DelegateError(
                                f"Account '{cur_active or 'current'}' has reached quota threshold "
                                f"({max_quota_usage_pct(quota_now)}% >= {eff_threshold}%) with 0 AI credits remaining.",
                                code="QUOTA_EXHAUSTED",
                                details={
                                    "account": cur_active,
                                    "quota_threshold": eff_threshold,
                                    "quota": quota_now,
                                    "cooldown_until": cd_ts,
                                    "failover_history": failover_history,
                                },
                            )

                        # Layers 2 & 3 (+ Folder Authorization / Failover): Attempt UI dispatch
                        try:
                            attempt_res = _attempt_single_account_ui_dispatch_unlocked(
                                cua,
                                pid,
                                window_id,
                                win_info,
                                mode=mode,
                                model=model,
                                thinking=thinking,
                                composer_prompt=composer_prompt,
                                required_paths=required_paths,
                                allow_home=allow_home,
                                active_account=cur_active,
                                guard_silent_downgrade=True,
                                reuse_conversation=reuse_conversation,
                                max_concurrent=eff_max_concurrent,
                                target_workdir=effective_workdir,
                                authorized_folders=_read_cached_folders(account=cur_active),
                                virtual_display_mode=eff_virtual_display,
                            )
                            dispatched_account = cur_active
                            dispatched_tier, _ = (
                                resolve_effective_tier(cur_active, state=load_accounts_state(), config=config)
                                if cur_active
                                else ("unknown", "unknown")
                            )
                            break
                        except DelegateError as exc:
                            is_folder_unauth = exc.code == "FOLDER_NOT_AUTHORIZED" or (
                                exc.code == "HOME_MOUNT_REFUSED"
                                and not allow_home
                                and all(rp.resolve() != Path.home().resolve() for rp in required_paths)
                            )
                            if is_folder_unauth:
                                acct_key = cur_active or "__current__"
                                if eff_auto_authorize and acct_key not in auto_auth_attempted:
                                    auto_auth_attempted.add(acct_key)
                                    added = _authorize_missing_paths_unlocked(
                                        cua,
                                        pid,
                                        window_id,
                                        win_info,
                                        required_paths=required_paths,
                                        allow_home=allow_home,
                                        account_email=cur_active,
                                    )
                                    auto_authorized_records.extend(added)
                                    attempt_res = _attempt_single_account_ui_dispatch_unlocked(
                                        cua,
                                        pid,
                                        window_id,
                                        win_info,
                                        mode=mode,
                                        model=model,
                                        thinking=thinking,
                                        composer_prompt=composer_prompt,
                                        required_paths=required_paths,
                                        allow_home=allow_home,
                                        active_account=cur_active,
                                        guard_silent_downgrade=True,
                                        reuse_conversation=reuse_conversation,
                                        max_concurrent=eff_max_concurrent,
                                        target_workdir=effective_workdir,
                                        authorized_folders=_read_cached_folders(account=cur_active),
                                        virtual_display_mode=eff_virtual_display,
                                    )
                                    dispatched_account = cur_active
                                    dispatched_tier, _ = (
                                        resolve_effective_tier(
                                            cur_active, state=load_accounts_state(), config=config
                                        )
                                        if cur_active
                                        else ("unknown", "unknown")
                                    )
                                    break

                                if exc.code == "FOLDER_NOT_AUTHORIZED":
                                    # Skip this account WITHOUT placing it into quota cooldown!
                                    if cur_active:
                                        excluded.add(cur_active)
                                    failover_history.append(
                                        {
                                            "account": cur_active,
                                            "code": "FOLDER_NOT_AUTHORIZED",
                                            "error": str(exc),
                                        }
                                    )
                                    remaining_elig = [
                                        r for r in ranked if r["eligible"] and r["email"] not in excluded
                                    ]
                                    if can_failover and remaining_elig:
                                        continue
                                    raise _enrich_folder_not_authorized_error(
                                        exc, account=cur_active, failover_history=failover_history
                                    ) from exc
                                raise

                            if exc.code not in ("MODEL_QUOTA_EXHAUSTED", "QUOTA_EXHAUSTED"):
                                raise

                            # Layer 2/3 hit exhaustion: if cached quota is missing, stale, not yet
                            # showing exhaustion, or lacking a future reset timestamp, do ONE best-effort
                            # live Settings read (force_refresh=True) to capture accurate `resets_at_ts`!
                            now_ex = time.time()
                            q_age = (
                                now_ex - float(quota_now.get("fetched_at") or 0.0)
                                if isinstance(quota_now, dict)
                                else float("inf")
                            )
                            has_future_reset = isinstance(quota_now, dict) and any(
                                quota_now.get(k) and float(quota_now[k]) > now_ex
                                for k in ("current_resets_at_ts", "weekly_resets_at_ts")
                            )
                            need_live_ex_q = (
                                not isinstance(quota_now, dict)
                                or q_age >= QUOTA_CACHE_TTL_SEC
                                or not is_quota_exhausted(quota_now, threshold=eff_threshold)
                                or not has_future_reset
                            )
                            if need_live_ex_q:
                                try:
                                    live_ex_q = _read_usage_limits_unlocked(
                                        cua, pid, window_id, win_info, force_refresh=True
                                    )
                                    if isinstance(live_ex_q, dict):
                                        quota_now = live_ex_q
                                except Exception:
                                    pass

                            cd_ts = compute_cooldown_until(quota_now, threshold=eff_threshold)
                            state = update_accounts_state_observation(
                                active_account=cur_active,
                                quota=quota_now if isinstance(quota_now, dict) else None,
                                cooldown_until=cd_ts,
                                cooldown_reason=exc.code.lower(),
                            )
                            if cur_active:
                                excluded.add(cur_active)
                            failover_history.append(
                                {
                                    "account": cur_active,
                                    "code": exc.code,
                                    "error": str(exc),
                                    "cooldown_until": cd_ts,
                                }
                            )
                            remaining_elig = [
                                r for r in ranked if r["eligible"] and r["email"] not in excluded
                            ]
                            if can_failover and remaining_elig:
                                continue
                            if (
                                can_failover
                                and signed_in
                                and not any(
                                    h.get("code") == "FOLDER_NOT_AUTHORIZED" for h in failover_history
                                )
                            ):
                                ranked_after = rank_accounts(
                                    signed_in,
                                    state=state,
                                    config=config,
                                    quota_threshold=eff_threshold,
                                    required_paths=routing_required_paths,
                                    allow_home=allow_home,
                                )
                                choose_account_for_dispatch(
                                    ranked_after,
                                    active_account=cur_active,
                                    requested_account="auto",
                                    has_active_tasks=has_active_tasks,
                                    excluded_accounts=excluded,
                                )
                            raise

                assert attempt_res is not None
                assert effective_workdir is not None and final_result_file is not None
                _register_in_flight_job(
                    job_id=job_id,
                    account=dispatched_account,
                    mode=mode,
                    caller=caller,
                    workdir=str(effective_workdir),
                    result_file=str(final_result_file),
                    sentinel=make_sentinel(job_id),
                    title=resolved_job_title,
                )
    finally:
        cua.end_session()

    assert attempt_res is not None
    assert effective_workdir is not None and job_dir is not None and task_file is not None and final_result_file is not None
    started = bool(attempt_res["started"])
    backend_used = str(attempt_res["backend"])
    mounted_folders = list(attempt_res["mounted_folders"])
    model_selection_info = dict(attempt_res["model_selection_info"])
    conversation_id = attempt_res["conversation_id"]
    window_title = str(attempt_res["window_title"])

    initial_status = "running" if started else "dispatched"
    if mode == "deep-research":
        initial_status = "awaiting_plan"

    meta: Dict[str, Any] = {
        "job_id": job_id,
        "title": resolved_job_title,
        "mode": mode,
        "status": initial_status,
        "backend": backend_used,
        "dispatch_elapsed_sec": round(time.monotonic() - dispatch_started, 2),
        "caller": caller,
        "lang": resolved_lang,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "created_ts": time.time(),
        "workdir": str(effective_workdir),
        "job_dir": str(job_dir),
        "task_file": str(task_file),
        "result_file": str(final_result_file),
        "mounted_folders": mounted_folders,
        "direct_edit": direct_edit,
        "model": model_selection_info.get("selected_model") or model,
        "requested_model": model,
        "thinking": model_selection_info.get("thinking_level") or thinking,
        "account": dispatched_account,
        "account_tier": dispatched_tier,
        "requested_account": eff_account_req,
        "conversation_id": conversation_id,
        "window_title": window_title,
        "sentinel": make_sentinel(job_id),
        "auto_context": bool(auto_context),
    }
    if auto_context_info_final is not None:
        meta["context_dir"] = auto_context_info_final.get("context_dir")
        if auto_context_info_final.get("skills"):
            meta["packaged_skills"] = [s["name"] for s in auto_context_info_final["skills"]]
    if attempt_res.get("gemini_pid"):
        meta["gemini_pid"] = int(attempt_res["gemini_pid"])
    if attempt_res.get("window_id"):
        meta["window_id"] = int(attempt_res["window_id"])
    if failover_history:
        meta["failover_history"] = failover_history
    if auto_authorized_records:
        meta["auto_authorized_folders"] = [
            {"target_path": r.get("target_path"), "added": r.get("added"), "account": r.get("account")}
            for r in auto_authorized_records
        ]
    if attempt_res.get("reused_conversation"):
        meta["reused_conversation"] = True
        if attempt_res.get("reuse_reason"):
            meta["reuse_reason"] = attempt_res["reuse_reason"]
    if attempt_res.get("virtual_display_rescue"):
        meta["virtual_display_rescue"] = attempt_res["virtual_display_rescue"]
    if inline_context_info is not None:
        meta["inline_context"] = inline_context_info
    if mode == "deep-research":
        meta["auto_confirm"] = bool(auto_confirm)
        meta["plan_confirmed"] = False
        meta["plan_confirm_timeout"] = float(plan_confirm_timeout)

    save_job(meta)

    if mode == "deep-research":
        meta = _poll_deep_research_plan_confirmation(
            meta,
            auto_confirm=bool(auto_confirm),
            plan_confirm_timeout=float(plan_confirm_timeout),
        )

    return meta


# ---------------------------------------------------------------------------
# Status, wait, read, doctor
# ---------------------------------------------------------------------------


def _write_extracted_result_and_complete(
    meta: Dict[str, Any],
    *,
    markdown: str,
    extracted_via: str,
) -> Tuple[Path, int, str]:
    job_id = str(meta["job_id"])
    result_path = Path(meta["result_file"])
    sentinel = make_sentinel(job_id)
    body = markdown.rstrip()
    payload = f"{body}\n\n{sentinel}\n"
    atomic_write_text(result_path, payload)
    size = result_path.stat().st_size
    preview = body[:500]
    meta["status"] = "completed"
    meta["extracted_via"] = extracted_via
    meta["completed_at"] = datetime.now(timezone.utc).isoformat()
    save_job(meta)
    return result_path, size, preview


def _cua_inspect_attention_prompt(
    elements: Sequence[Dict[str, Any]],
    *,
    sidebar_row: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """CUA-driver mirror of `NativeGeminiSession.inspect_attention_prompt(...)`."""
    sb_desc = str(sidebar_row.get("description") or "") if sidebar_row else ""
    sb_needs_att = bool(sidebar_row and (sidebar_row.get("needs_attention") or native_ax.text_has_needs_attention(sb_desc)))

    buttons: List[Dict[str, Any]] = []
    texts: List[Dict[str, Any]] = []
    links: List[Dict[str, Any]] = []
    known_phrases = (
        native_ax._ATTENTION_BACKUP_PHRASES
        + native_ax._ATTENTION_NETWORK_PHRASES
        + native_ax._ATTENTION_COMMAND_PHRASES
        + native_ax._ATTENTION_PERMISSION_PHRASES
    )
    for el in elements or ():
        role = str(el.get("role") or "")
        eid, lbl, desc, title = _el_texts(el)
        val = str(el.get("value") or "").strip()
        if role == "AXButton":
            if el.get("enabled") is False:
                continue
            disp_lbl = desc or lbl or title
            if native_ax.is_attention_action_button(disp_lbl, eid, allow_non_tab_stop=sb_needs_att):
                buttons.append(
                    {
                        "identifier": eid,
                        "label": disp_lbl or native_ax._strip_tab_stop_prefix(eid),
                        "enabled": True,
                        "element_token": el.get("element_token"),
                    }
                )
        elif role == "AXLink":
            if eid.startswith("gemini://"):
                links.append({"role": role, "identifier": eid, "description": desc or lbl or title})
        elif role in ("AXGroup", "AXStaticText"):
            blob_low = f"{desc}\n{val}\n{lbl}\n{title}".lower()
            if any(p in blob_low for p in known_phrases):
                if role == "AXGroup":
                    texts.append({"role": role, "description": desc or lbl or title})
                else:
                    texts.append({"role": role, "value": val, "description": desc or lbl or title})

    return native_ax.parse_attention_prompt_snapshot(buttons, texts, links, sidebar_row=sidebar_row)


def _build_attention_guidance(job_id: str, prompt: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    p = prompt if isinstance(prompt, dict) else {}
    kind = str(p.get("kind") or "action_required")
    avail_actions = [str(a) for a in (p.get("available_actions") or ()) if a]
    buttons = [b for b in (p.get("buttons") or ()) if isinstance(b, dict)]

    suggested: List[str] = []
    if kind == "backup_limit":
        guidance = (
            "Gemini.app paused because the mounted Connected Folder exceeded its 100,000-file backup limit. "
            "As the initiating conversation, decide whether to: "
            "(1) continue without Gemini backup (safe if files are tracked in git) via "
            f"`gemini-app-delegate respond {job_id} --action continue --wait`, or "
            f"(2) stop via `gemini-app-delegate respond {job_id} --action stop`, authorize a narrower subfolder "
            "with `gemini-app-delegate folders add <smaller-workdir>`, and re-dispatch."
        )
        suggested = [
            f"gemini-app-delegate respond {job_id} --action continue --wait",
            f"gemini-app-delegate respond {job_id} --action stop",
        ]
    else:
        guidance = (
            "Gemini.app paused and requested approval/confirmation before continuing this task. "
            "Inspect `attention_prompt.title`, `attention_prompt.message`, and `attention_prompt.buttons`: "
            "if the requested action is safe and within scope, call `gemini-app-delegate respond <job_id> --action <action> --wait` "
            "(or `--button <label>` / MCP `gemini_app_respond`); for sensitive or destructive actions, ask the user first."
        )
        for act in avail_actions:
            suffix = " --wait" if act in native_ax.ATTENTION_POSITIVE_ACTIONS else ""
            cmd = f"gemini-app-delegate respond {job_id} --action {act}{suffix}"
            if cmd not in suggested:
                suggested.append(cmd)
        if not suggested:
            for b in buttons[:3]:
                blbl = str(b.get("label") or "").strip()
                if blbl:
                    suggested.append(f'gemini-app-delegate respond {job_id} --button "{blbl}"')
        if not suggested:
            suggested = [
                f"gemini-app-delegate status {job_id} --check-ui",
                f"gemini-app-delegate respond {job_id} --action continue --wait",
                f"gemini-app-delegate respond {job_id} --action stop",
            ]
    return {"guidance": guidance, "suggested_commands": suggested}


def _inspect_job_attention_details(
    meta: Dict[str, Any],
    *,
    respect_foreground_user: bool = True,
    only_if_needs_attention: bool = True,
) -> Dict[str, Any]:
    """
    Acquire `dispatch_lock` briefly to inspect whether `meta['conversation_id']` is paused on
    `needs_attention` (`需要注意` / `Needs attention` / inline confirmation card), and when possible
    (background Gemini or already selected) extract the full `attention_prompt` (`title`, `message`,
    `buttons`) before restoring the previous conversation & sidebar.
    """
    conv_id = meta.get("conversation_id")
    norm_cid = native_ax.normalize_conversation_id(str(conv_id)) if conv_id else None
    if not norm_cid:
        return {"needs_attention": False, "attention_prompt": None, "ui_hint": None}

    cua = CuaClient()
    try:
        with dispatch_lock(timeout_sec=5.0):
            pid, window_id, win_info = _find_gemini_window_waiting_lease(cua, timeout_sec=5.0)
            with native_ax.session_focus_guard(pid):
                if _can_use_native_ax(win_info):
                    try:
                        with _open_native_session(pid, window_id) as nax:
                            gemini_frontmost = bool(nax.ax.is_pid_frontmost(pid))
                            we_opened_sb = False
                            prev_selected_cid: Optional[str] = None
                            switched = False
                            try:
                                sb_open = nax.is_sidebar_open_readonly()
                                if not sb_open:
                                    if respect_foreground_user and gemini_frontmost:
                                        return {
                                            "needs_attention": False,
                                            "attention_prompt": None,
                                            "deferred_user_active": True,
                                            "ui_hint": "deferred_user_active: sidebar collapsed while user is active in Gemini.app",
                                        }
                                    we_opened_sb = nax.ensure_sidebar_open()

                                rows = nax.list_sidebar_conversations()
                                prev_sel = next((r for r in rows if r.get("selected")), None)
                                if prev_sel:
                                    prev_selected_cid = str(prev_sel.get("conversation_id") or "") or None
                                target_row = next((r for r in rows if r.get("conversation_id") == norm_cid), None)
                                if not target_row:
                                    return {"needs_attention": False, "attention_prompt": None, "ui_hint": None}

                                is_selected = bool(target_row.get("selected"))
                                sb_needs_att = bool(target_row.get("needs_attention"))
                                sb_in_prog = bool(target_row.get("in_progress"))
                                sb_ready = bool(target_row.get("ready"))

                                if only_if_needs_attention and not sb_needs_att and not is_selected:
                                    hint = (
                                        "in_progress"
                                        if sb_in_prog
                                        else ("ready" if sb_ready else str(target_row.get("description") or ""))
                                    )
                                    return {
                                        "needs_attention": False,
                                        "attention_prompt": None,
                                        "sidebar_row": target_row,
                                        "ui_hint": hint or None,
                                    }

                                if not is_selected:
                                    if respect_foreground_user and gemini_frontmost:
                                        fallback_prompt = native_ax.parse_attention_prompt_snapshot(
                                            [], [], [], sidebar_row=target_row
                                        )
                                        return {
                                            "needs_attention": sb_needs_att,
                                            "attention_prompt": fallback_prompt,
                                            "sidebar_row": target_row,
                                            "deferred_user_active": True,
                                            "ui_hint": (
                                                f"needs_attention: {target_row.get('description') or norm_cid} "
                                                "(user active in another Gemini.app conversation)"
                                                if sb_needs_att
                                                else None
                                            ),
                                        }
                                    _, sel_row, extra_sb = nax.select_conversation(norm_cid)
                                    we_opened_sb = we_opened_sb or extra_sb
                                    if sel_row:
                                        target_row = sel_row
                                        switched = bool(
                                            sel_row.get("_switched")
                                            or (prev_selected_cid and prev_selected_cid != norm_cid)
                                        )

                                prog = nax.inspect_thread_progress(sidebar_row=target_row)
                                att_prompt = prog.get("attention_prompt")
                                needs_att = bool(prog.get("needs_attention") or prog.get("sidebar_needs_attention"))
                                if needs_att and att_prompt is None:
                                    att_prompt = native_ax.parse_attention_prompt_snapshot(
                                        [], [], [], sidebar_row=target_row
                                    )
                                return {
                                    "needs_attention": needs_att,
                                    "attention_prompt": att_prompt,
                                    "sidebar_row": target_row,
                                    "is_generating": bool(prog.get("is_generating")),
                                    "ui_hint": (
                                        f"needs_attention: {(att_prompt or {}).get('title') or 'Action required'}"
                                        if needs_att
                                        else (
                                            "in_progress"
                                            if prog.get("is_generating")
                                            else ("ready" if prog.get("sidebar_ready") else str(target_row.get("description") or ""))
                                        )
                                    ),
                                }
                            finally:
                                if (
                                    switched
                                    and prev_selected_cid
                                    and prev_selected_cid != norm_cid
                                    and not bool(nax.ax.is_pid_frontmost(pid))
                                ):
                                    try:
                                        nax.select_conversation(prev_selected_cid)
                                    except Exception:
                                        pass
                                nax.restore_sidebar(we_opened_sb)
                    except native_ax.NativeAXUnavailable:
                        pass
                    except native_ax.ScreenLockedError as exc:
                        raise _map_native_runtime_error(exc) from exc

                # CUA fallback path (e.g. cross-Space Gemini window)
                ax = native_ax._get_ax()
                gemini_frontmost = bool(ax.is_pid_frontmost(pid)) if ax is not None else False
                cua.disable_cursor_overlay()
                we_opened_sb, sb_els = _cua_ensure_sidebar_open(cua, pid, window_id)
                prev_sel_cid: Optional[str] = None
                prev_sel_tok: Optional[str] = None
                switched_cua = False
                try:
                    rows = _cua_list_sidebar_conversations(sb_els)
                    prev_sel = next((r for r in rows if r.get("selected")), None)
                    if prev_sel:
                        prev_sel_cid = str(prev_sel.get("conversation_id") or "") or None
                        prev_sel_tok = prev_sel.get("element_token")
                    target_row = next((r for r in rows if r.get("conversation_id") == norm_cid), None)
                    if not target_row:
                        return {"needs_attention": False, "attention_prompt": None, "ui_hint": None}

                    is_selected = bool(target_row.get("selected"))
                    sb_needs_att = bool(target_row.get("needs_attention"))
                    if only_if_needs_attention and not sb_needs_att and not is_selected:
                        return {
                            "needs_attention": False,
                            "attention_prompt": None,
                            "sidebar_row": target_row,
                            "ui_hint": "in_progress" if target_row.get("in_progress") else (
                                "ready" if target_row.get("ready") else str(target_row.get("description") or "")
                            ),
                        }

                    if not is_selected:
                        if respect_foreground_user and gemini_frontmost:
                            fallback_prompt = native_ax.parse_attention_prompt_snapshot(
                                [], [], [], sidebar_row=target_row
                            )
                            return {
                                "needs_attention": sb_needs_att,
                                "attention_prompt": fallback_prompt,
                                "sidebar_row": target_row,
                                "deferred_user_active": True,
                                "ui_hint": (
                                    f"needs_attention: {target_row.get('description') or norm_cid}"
                                    if sb_needs_att
                                    else None
                                ),
                            }
                        if target_row.get("element_token"):
                            cua.click_token(pid, window_id, target_row["element_token"], post_action_wait="none")
                            switched_cua = True
                            time.sleep(0.2)

                    els = cua.get_elements(pid, window_id, max_depth=18, max_elements=1200, timeout_ms=5000)["elements"]
                    start_btn = find_element(els, roles=("AXButton",), labels=START_RESEARCH_LABELS)
                    has_start = bool(start_btn and start_btn.get("enabled") is not False)
                    has_stop = find_element(els, roles=("AXButton",), ids=STOP_BTN_IDS, labels=STOP_BTN_LABELS) is not None
                    is_gen = bool(has_stop or target_row.get("in_progress"))
                    sb_ready = bool(target_row.get("ready"))
                    att_prompt = (
                        _cua_inspect_attention_prompt(els, sidebar_row=target_row)
                        if (sb_needs_att or (not is_gen and not sb_ready and not has_start))
                        else None
                    )
                    needs_att = bool(sb_needs_att or (att_prompt is not None and not is_gen))
                    return {
                        "needs_attention": needs_att,
                        "attention_prompt": att_prompt,
                        "sidebar_row": target_row,
                        "is_generating": is_gen,
                        "ui_hint": (
                            f"needs_attention: {(att_prompt or {}).get('title') or 'Action required'}"
                            if needs_att
                            else ("in_progress" if is_gen else str(target_row.get("description") or ""))
                        ),
                    }
                finally:
                    if switched_cua and prev_sel_cid and prev_sel_cid != norm_cid:
                        try:
                            cur_rows = _cua_list_sidebar_conversations(
                                cua.get_elements(pid, window_id, max_depth=16, max_elements=900, timeout_ms=3000)["elements"]
                            )
                            prev_now = next((r for r in cur_rows if r.get("conversation_id") == prev_sel_cid), None)
                            tok = (prev_now or {}).get("element_token") or prev_sel_tok
                            if tok:
                                cua.click_token(pid, window_id, tok, post_action_wait="none")
                                time.sleep(0.1)
                        except Exception:
                            pass
                    _restore_sidebar(cua, pid, window_id, not we_opened_sb)
    except Exception as exc:
        return {"needs_attention": False, "attention_prompt": None, "ui_hint": f"ui_check_error: {exc}"}
    finally:
        cua.end_session()


def _finalize_needs_attention_payload(
    meta: Dict[str, Any],
    attention_prompt: Optional[Dict[str, Any]],
    *,
    ui_hint: Optional[str] = None,
    emit_peer_bus: bool = True,
) -> Dict[str, Any]:
    """
    Persist `status='needs_attention'` + `attention_prompt` onto `meta` (keeping the job in
    `in_flight.json` so concurrent callers never switch accounts and kill a paused task!),
    emit a best-effort non-waking `peer-bus` notice, and build the structured status response.
    """
    job_id = str(meta["job_id"])
    prompt_clean = dict(attention_prompt) if isinstance(attention_prompt, dict) else {
        "kind": "action_required",
        "title": "Needs attention",
        "message": str(ui_hint or "Gemini.app paused and needs your decision to continue."),
        "buttons": [],
        "available_actions": [],
        "sidebar_needs_attention": True,
        "source": "sidebar_badge",
    }
    meta["status"] = "needs_attention"
    meta["attention_prompt"] = prompt_clean
    meta["attention_detected_at"] = datetime.now(timezone.utc).isoformat()
    save_job(meta)

    if emit_peer_bus:
        wd_raw = str(meta.get("workdir") or "").strip()
        wd_path = Path(os.path.expanduser(wd_raw)) if wd_raw else None
        _maybe_emit_peer_bus_event(
            f"[FYI|NO_REPLY] gemini-app-delegate: Job {job_id} ({meta.get('title') or meta.get('conversation_id')}) "
            f"needs attention ({prompt_clean.get('kind')}: {prompt_clean.get('title')}). "
            f"Handle via `gemini-app-delegate respond {job_id} --action continue|stop`.",
            workdir=wd_path if (wd_path and wd_path.exists()) else None,
        )

    guidance_info = _build_attention_guidance(job_id, prompt_clean)
    result_path = Path(meta["result_file"])
    exists = result_path.exists()
    size = result_path.stat().st_size if exists else 0
    elapsed = round(time.time() - float(meta.get("created_ts", time.time())), 1)
    res: Dict[str, Any] = {
        "job_id": job_id,
        "title": meta.get("title"),
        "mode": str(meta.get("mode") or "task"),
        "status": "needs_attention",
        "attention_required": True,
        "attention_prompt": prompt_clean,
        "guidance": guidance_info["guidance"],
        "suggested_commands": guidance_info["suggested_commands"],
        "caller": meta.get("caller"),
        "elapsed_sec": elapsed,
        "workdir": meta.get("workdir"),
        "task_file": meta.get("task_file"),
        "result_file": meta.get("result_file"),
        "mounted_folders": meta.get("mounted_folders", []),
        "model": meta.get("model"),
        "thinking": meta.get("thinking"),
        "account": meta.get("account"),
        "account_tier": meta.get("account_tier"),
        "conversation_id": meta.get("conversation_id"),
        "result_exists": exists,
        "result_bytes": size,
        "sentinel_found": False,
        "preview": "",
        "ui_hint": ui_hint or f"needs_attention: {prompt_clean.get('title') or 'Action required'}",
    }
    if str(meta.get("mode") or "task") == "deep-research":
        res["plan_confirmed"] = bool(meta.get("plan_confirmed", False))
        res["auto_confirm"] = bool(meta.get("auto_confirm", True))
    return res


def inspect_job_status(
    job_id: str,
    *,
    check_ui: bool = False,
    sync_ui: bool = True,
) -> Dict[str, Any]:
    meta = load_job(job_id)
    mode = str(meta.get("mode") or "task")
    result_path = Path(meta["result_file"])
    elapsed = round(time.time() - float(meta.get("created_ts", time.time())), 1)

    exists = result_path.exists()
    size = result_path.stat().st_size if exists else 0
    mtime = result_path.stat().st_mtime if exists else 0.0
    sentinel_found = False
    preview = ""

    if exists and size > 0:
        try:
            content = result_path.read_text(encoding="utf-8", errors="replace")
            sentinel_found = has_sentinel(content, job_id)
            preview = strip_sentinel(content, job_id)[:500]
        except Exception:
            pass

    status = str(meta.get("status", "running"))
    ui_hint: Optional[str] = None
    meta_dirty = False
    attention_prompt: Optional[Dict[str, Any]] = (
        dict(meta["attention_prompt"]) if isinstance(meta.get("attention_prompt"), dict) else None
    )

    if mode == "task":
        if sentinel_found:
            status = "completed"
            if meta.pop("attention_prompt", None) is not None:
                meta_dirty = True
            attention_prompt = None
        elif exists and size > 0 and (time.time() - mtime) >= 20.0:
            status = "completed_no_sentinel"
            if meta.pop("attention_prompt", None) is not None:
                meta_dirty = True
            attention_prompt = None

        if check_ui and status not in ("completed", "completed_no_sentinel"):
            if meta.get("conversation_id"):
                probe = _probe_job_passive_readonly(meta)
                if probe.get("available") and (probe.get("needs_attention") or probe.get("sidebar_needs_attention")):
                    att_p = probe.get("attention_prompt")
                    if not att_p or not att_p.get("buttons"):
                        det = _inspect_job_attention_details(meta, respect_foreground_user=True, only_if_needs_attention=False)
                        att_p = det.get("attention_prompt") or att_p
                        ui_hint = det.get("ui_hint") or ui_hint
                    status = "needs_attention"
                    attention_prompt = att_p or native_ax.parse_attention_prompt_snapshot(
                        [], [], [], sidebar_row=probe.get("sidebar_row")
                    )
                    meta["attention_prompt"] = attention_prompt
                    meta["attention_detected_at"] = datetime.now(timezone.utc).isoformat()
                    meta_dirty = True
                    ui_hint = ui_hint or f"needs_attention: {(attention_prompt or {}).get('title') or 'Action required'}"
                elif probe.get("available") and (probe.get("sidebar_row") is not None or probe.get("view_matches_target")):
                    if probe.get("sidebar_in_progress") or (probe.get("progress") or {}).get("is_generating"):
                        ui_hint = "in_progress"
                        if status == "needs_attention":
                            status = "running"
                            meta.pop("attention_prompt", None)
                            attention_prompt = None
                            meta_dirty = True
                    elif probe.get("sidebar_ready"):
                        ui_hint = "ready"
                    else:
                        sb_row = probe.get("sidebar_row") or {}
                        ui_hint = str(sb_row.get("description") or probe.get("window_title") or "idle")
                else:
                    det = _inspect_job_attention_details(meta, respect_foreground_user=True, only_if_needs_attention=True)
                    ui_hint = det.get("ui_hint")
                    if det.get("needs_attention"):
                        status = "needs_attention"
                        attention_prompt = det.get("attention_prompt")
                        meta["attention_prompt"] = attention_prompt
                        meta["attention_detected_at"] = datetime.now(timezone.utc).isoformat()
                        meta_dirty = True
            else:
                cua = CuaClient()
                try:
                    with dispatch_lock(timeout_sec=3.0):
                        pid, window_id, _ = _find_gemini_window_waiting_lease(cua, timeout_sec=5.0)
                        st = cua.get_elements(
                            pid,
                            window_id,
                            max_depth=6,
                            max_elements=140,
                            timeout_ms=3000,
                            query="进行中|需要注意|准备就绪|In progress|Needs attention|Ready|回答了|task.md|stop_button",
                        )
                    labels = [str(e.get("label") or "") for e in st["elements"] if e.get("label")]
                    ui_hint = " | ".join(labels[:8])
                except DelegateError as exc:
                    ui_hint = (
                        "ui_check_skipped: dispatch in progress"
                        if exc.code == "LOCK_TIMEOUT"
                        else f"ui_check_error: {exc}"
                    )
                except Exception as exc:
                    ui_hint = f"ui_check_error: {exc}"
                finally:
                    cua.end_session()
    else:
        if sentinel_found:
            status = "completed"
            if meta.pop("attention_prompt", None) is not None:
                meta_dirty = True
            attention_prompt = None
        elif sync_ui:
            try:
                auto_conf = bool(meta.get("auto_confirm", True))
                step = _sync_single_ui_step(meta, auto_confirm=auto_conf, allow_extract=True)
                if _persist_deep_research_step_meta(meta, step):
                    meta_dirty = True
                act = step.get("action")
                ui_hint = step.get("ui_hint")
                if act == "needs_attention":
                    status = "needs_attention"
                    attention_prompt = step.get("attention_prompt")
                    meta["attention_prompt"] = attention_prompt
                    meta["attention_detected_at"] = datetime.now(timezone.utc).isoformat()
                    meta_dirty = True
                elif act == "confirmed_plan":
                    if meta.pop("attention_prompt", None) is not None:
                        meta_dirty = True
                    attention_prompt = None
                    meta["plan_confirmed"] = True
                    status = "researching"
                    meta_dirty = True
                elif act == "awaiting_confirmation":
                    if meta.pop("attention_prompt", None) is not None:
                        meta_dirty = True
                    attention_prompt = None
                    meta["plan_confirmed"] = False
                    status = "awaiting_plan_confirmation"
                elif act == "awaiting_plan":
                    status = "awaiting_plan"
                elif act == "deferred_user_active":
                    # Preserve current job status while yielding foreground focus to user
                    pass
                elif act == "generating":
                    if meta.pop("attention_prompt", None) is not None:
                        meta_dirty = True
                    attention_prompt = None
                    phase = str(step.get("progress_phase") or "")
                    if mode == "deep-research" and (
                        meta.get("plan_confirmed")
                        or step.get("inferred_plan_confirmed")
                        or (phase and not native_ax._DEEP_RESEARCH_PLAN_LOADING_RE.search(phase))
                    ):
                        if not meta.get("plan_confirmed"):
                            meta["plan_confirmed"] = True
                            meta["plan_confirmed_ts"] = time.time()
                            meta["plan_confirmed_at"] = datetime.now(timezone.utc).isoformat()
                            meta_dirty = True
                        status = "researching"
                    else:
                        status = "researching" if (mode == "deep-research" and meta.get("plan_confirmed")) else "running"
                elif act == "extracted" and step.get("markdown"):
                    _, size, preview = _write_extracted_result_and_complete(
                        meta,
                        markdown=str(step["markdown"]),
                        extracted_via=str(step.get("extracted_via") or "copy_button"),
                    )
                    exists = True
                    sentinel_found = True
                    status = "completed"
                    attention_prompt = None
                    meta_dirty = False
            except DelegateError as exc:
                ui_hint = (
                    "ui_sync_skipped: dispatch in progress"
                    if exc.code == "LOCK_TIMEOUT"
                    else f"ui_sync_error: {exc}"
                )
            except Exception as exc:
                ui_hint = f"ui_sync_error: {exc}"

    if status in ("completed", "completed_no_sentinel", "timeout", "failed", "stopped"):
        _prune_in_flight_job(job_id)

    if status != meta.get("status") or meta_dirty:
        meta["status"] = status
        if status.startswith("completed") and "completed_at" not in meta:
            meta["completed_at"] = datetime.now(timezone.utc).isoformat()
        save_job(meta)

    res: Dict[str, Any] = {
        "job_id": job_id,
        "title": meta.get("title"),
        "mode": mode,
        "status": status,
        "caller": meta.get("caller"),
        "elapsed_sec": elapsed,
        "workdir": meta.get("workdir"),
        "task_file": meta.get("task_file"),
        "result_file": meta.get("result_file"),
        "mounted_folders": meta.get("mounted_folders", []),
        "model": meta.get("model"),
        "thinking": meta.get("thinking"),
        "account": meta.get("account"),
        "account_tier": meta.get("account_tier"),
        "conversation_id": meta.get("conversation_id"),
        "result_exists": exists,
        "result_bytes": size,
        "sentinel_found": sentinel_found,
        "preview": preview,
        "ui_hint": ui_hint,
    }
    if status == "needs_attention":
        guidance_info = _build_attention_guidance(job_id, attention_prompt)
        res["attention_required"] = True
        res["attention_prompt"] = attention_prompt
        res["guidance"] = guidance_info["guidance"]
        res["suggested_commands"] = guidance_info["suggested_commands"]
    if mode == "deep-research":
        res["plan_confirmed"] = bool(meta.get("plan_confirmed", False))
        res["auto_confirm"] = bool(meta.get("auto_confirm", True))
    if meta.get("extracted_via"):
        res["extracted_via"] = meta["extracted_via"]
    return res


PASSIVE_PROBE_INTERVAL_SEC = 8.0
TASK_ATTENTION_PROBE_INTERVAL_SEC = 10.0
BACKGROUND_VERIFY_INTERVAL_SEC = 35.0
DEFERRED_USER_POLL_INTERVAL_SEC = 3.0


def _passive_probe_indicates_action_needed(meta: Dict[str, Any], probe: Dict[str, Any]) -> bool:
    """
    Evaluate a pure read-only `probe_passive_readonly` snapshot and return True when a mutating
    confirmation click, attention-prompt inspection, or final extraction should be attempted.
    """
    mode = str(meta.get("mode") or "ask")
    if not probe.get("available"):
        return False

    if probe.get("needs_attention") or probe.get("sidebar_needs_attention"):
        return True

    if probe.get("sidebar_ready") and not probe.get("gemini_frontmost"):
        return True

    if not probe.get("view_matches_target"):
        return False

    prog = probe.get("progress") or {}
    if prog.get("is_generating"):
        return False

    if mode == "ask":
        return bool(prog.get("has_copy_button"))

    # mode == "deep-research"
    plan_confirmed = bool(meta.get("plan_confirmed", False))
    has_open_canvas = bool(prog.get("has_open_canvas", False))
    copy_count = int(prog.get("copy_button_count", 1 if prog.get("has_copy_button") else 0))
    if _is_deep_research_report_ready(
        meta,
        has_open_canvas=has_open_canvas,
        copy_button_count=copy_count,
    ):
        return True
    if not plan_confirmed and not has_open_canvas and prog.get("has_start_research"):
        return True
    return False


def _sync_and_inspect_for_wait(job_id: str) -> Tuple[Dict[str, Any], Optional[str]]:
    """Run one foreground-safe UI sync via `inspect_job_status` and return `(status_info, ui_hint)`."""
    info = inspect_job_status(job_id, check_ui=False, sync_ui=True)
    return info, info.get("ui_hint")


def _check_task_attention_for_wait(
    job_id: str,
    *,
    allow_bg_peek: bool = False,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """
    Lightweight zero-mutation `needs_attention` check for `wait_for_job` in Task Mode.
    Returns `(needs_attention_payload_or_None, did_bg_peek)`.
    """
    meta = load_job(job_id)
    if not meta.get("conversation_id"):
        return None, False

    probe = _probe_job_passive_readonly(meta)
    if probe.get("available") and (probe.get("needs_attention") or probe.get("sidebar_needs_attention")):
        att_prompt = probe.get("attention_prompt")
        ui_hint: Optional[str] = None
        if not att_prompt or not att_prompt.get("buttons"):
            det = _inspect_job_attention_details(meta, respect_foreground_user=True, only_if_needs_attention=False)
            att_prompt = det.get("attention_prompt") or att_prompt
            ui_hint = det.get("ui_hint")
        if att_prompt is None:
            att_prompt = native_ax.parse_attention_prompt_snapshot([], [], [], sidebar_row=probe.get("sidebar_row"))
        return _finalize_needs_attention_payload(meta, att_prompt, ui_hint=ui_hint, emit_peer_bus=True), True

    # Detect multi-account switch blind spot: job belongs to account A while Gemini.app is currently on account B
    job_acct = str(meta.get("account") or "").strip().lower()
    if job_acct and probe.get("available") and probe.get("sidebar_open") and not probe.get("sidebar_row") and not probe.get("view_matches_target"):
        try:
            acct_state = load_accounts_state()
            live_acct = str(acct_state.get("active_account") or "").strip()
            if live_acct and live_acct.lower() != job_acct:
                hint_msg = (
                    f"account_mismatch: job belongs to {meta.get('account')} while active Gemini.app account is {live_acct} "
                    f"(switch back to {meta.get('account')} if it is waiting on an approval flag)"
                )
                if meta.get("ui_hint") != hint_msg:
                    meta["ui_hint"] = hint_msg
                    save_job(meta)
                if not meta.get("_account_mismatch_notified"):
                    meta["_account_mismatch_notified"] = True
                    save_job(meta)
                    wd_str = meta.get("workdir")
                    _maybe_emit_peer_bus_event(
                        f"gemini-app-delegate: {job_id} ({hint_msg})",
                        workdir=Path(wd_str) if wd_str else None,
                    )
        except Exception:
            pass

    # When sidebar is collapsed, window is on another Space, OR target sidebar row is stalled without
    # `in_progress`/`ready`/`needs_attention` suffix (e.g. silent small-flag badge), run a low-frequency
    # background peek (`only_if_needs_attention=False` for stalled rows) without stealing focus.
    sb_row = probe.get("sidebar_row") if isinstance(probe.get("sidebar_row"), dict) else None
    stalled_unflagged_row = bool(
        probe.get("available")
        and sb_row
        and not probe.get("view_matches_target")
        and not sb_row.get("in_progress")
        and not sb_row.get("ready")
        and not sb_row.get("needs_attention")
    )
    needs_bg_peek = bool(
        allow_bg_peek
        and not probe.get("gemini_frontmost")
        and (
            not probe.get("available")
            or (not probe.get("sidebar_open") and not probe.get("view_matches_target"))
            or stalled_unflagged_row
        )
    )
    if needs_bg_peek:
        det = _inspect_job_attention_details(
            meta,
            respect_foreground_user=True,
            only_if_needs_attention=not stalled_unflagged_row,
        )
        if det.get("needs_attention"):
            return (
                _finalize_needs_attention_payload(
                    meta,
                    det.get("attention_prompt"),
                    ui_hint=det.get("ui_hint"),
                    emit_peer_bus=True,
                ),
                True,
            )
        return None, True
    return None, False


def _parse_amh_decisions_from_result(
    result_text: str,
    *,
    default_project: str,
) -> Tuple[List[Dict[str, str]], Optional[str]]:
    """
    Extract optional `<!-- AMH_DECISIONS_JSON [...] -->` blocks from `result_text`, validating JSON
    structure and normalizing `(fact, kind, project)` entries. Never raises on malformed input.
    """
    matches = _AMH_DECISIONS_BLOCK_RE.findall(result_text or "")
    if not matches:
        return [], None
    decisions: List[Dict[str, str]] = []
    parse_error: Optional[str] = None
    for raw_block in matches:
        stripped = raw_block.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except Exception as exc:
            parse_error = f"json_decode_error:{exc}"
            continue
        if not isinstance(parsed, list):
            parse_error = "amh_decisions_not_list"
            continue
        for item in parsed:
            if len(decisions) >= AMH_DECISIONS_MAX_ITEMS:
                break
            if isinstance(item, str):
                fact = item.strip()
                kind = "project"
                project = default_project
            elif isinstance(item, dict):
                fact = str(
                    item.get("fact") or item.get("text") or item.get("decision") or ""
                ).strip()
                kind_raw = str(item.get("kind") or "project").strip().lower()
                kind = kind_raw if kind_raw in ("workflow", "project") else "project"
                project = str(item.get("project") or default_project).strip() or default_project
            else:
                continue
            if not fact:
                continue
            decisions.append({"fact": fact, "kind": kind, "project": project})
    return decisions, parse_error


def sync_back_completed_job(
    job_id: str,
    *,
    result_text: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Layer 3 idempotent completion hook: when `wait` or `read` first observes `result.md`
    containing the completion sentinel, emit one concise non-waking `peer-bus broadcast`
    and persist validated, secret-free `<!-- AMH_DECISIONS_JSON [...] -->` facts via
    `ai-memory-hub record` (fail-open; guarded by `meta['synced_back'] = True`).
    """
    meta = load_job(job_id)
    if meta.get("synced_back"):
        return {"synced_back": True, "already_synced": True}

    result_path = Path(meta["result_file"])
    if result_text is None:
        if not result_path.exists():
            return {"synced_back": False, "reason": "result_missing"}
        try:
            result_text = result_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return {"synced_back": False, "reason": "result_unreadable"}

    if not has_sentinel(result_text, job_id):
        return {"synced_back": False, "reason": "sentinel_missing"}

    # Persist idempotency flag immediately before side-effectful CLI calls so concurrent wait/read never doubles.
    meta["synced_back"] = True
    meta["synced_back_at"] = datetime.now(timezone.utc).isoformat()
    save_job(meta)

    wd_raw = str(meta.get("workdir") or "").strip()
    wd_path = Path(os.path.expanduser(wd_raw)) if wd_raw else None
    default_project = wd_path.name if (wd_path and wd_path.name) else "default"
    title_label = str(meta.get("title") or job_id).strip()
    peer_bus_emitted = _maybe_emit_peer_bus_event(
        f"Job {job_id} ({title_label}) completed -> {result_path}",
        workdir=wd_path if (wd_path and wd_path.exists()) else None,
    )

    decisions, parse_err = _parse_amh_decisions_from_result(
        result_text,
        default_project=default_project,
    )
    amh_recorded = 0
    amh_skipped_secrets = 0
    amh_errors = 0
    amh_bin = shutil.which("ai-memory-hub") if decisions else None
    for entry in decisions:
        fact = entry["fact"]
        project = entry["project"]
        kind = entry["kind"]
        if _find_secret_match(fact) is not None or _find_secret_match(project) is not None:
            amh_skipped_secrets += 1
            continue
        if not amh_bin:
            continue
        try:
            proc = subprocess.run(
                [
                    amh_bin,
                    "record",
                    fact,
                    "--source",
                    "gemini",
                    "--kind",
                    kind,
                    "--project",
                    project,
                ],
                capture_output=True,
                text=True,
                timeout=3.0,
                stdin=subprocess.DEVNULL,
            )
            if proc.returncode == 0:
                amh_recorded += 1
            else:
                amh_errors += 1
        except Exception:
            amh_errors += 1

    sync_summary: Dict[str, Any] = {
        "peer_bus_emitted": bool(peer_bus_emitted),
        "amh_decisions_found": len(decisions),
        "amh_recorded": amh_recorded,
        "amh_skipped_secrets": amh_skipped_secrets,
    }
    if amh_errors:
        sync_summary["amh_errors"] = amh_errors
    if parse_err:
        sync_summary["amh_parse_error"] = parse_err

    meta_latest = load_job(job_id)
    meta_latest["synced_back"] = True
    meta_latest.setdefault("synced_back_at", meta["synced_back_at"])
    meta_latest["sync_back"] = sync_summary
    save_job(meta_latest)
    return {"synced_back": True, "already_synced": False, **sync_summary}


def wait_for_job(job_id: str, *, timeout_sec: float = 600.0, poll_interval: float = 5.0) -> Dict[str, Any]:
    deadline = time.monotonic() + float(timeout_sec)
    meta = load_job(job_id)
    mode = str(meta.get("mode") or "task")
    # Ensure an active App-Lease is held in this waiting process (covers separate `wait <job_id>` invocations)
    _APP_LEASE_CLIENT.renew_lease(job_id, lease_seconds=APP_LEASE_DEFAULT_SECONDS)
    last_lease_renew = time.monotonic()

    def _maybe_renew_app_lease(now_mono: float) -> None:
        nonlocal last_lease_renew
        if (now_mono - last_lease_renew) > APP_LEASE_RENEW_INTERVAL_SEC:
            _APP_LEASE_CLIENT.renew_lease(job_id, lease_seconds=APP_LEASE_DEFAULT_SECONDS)
            last_lease_renew = now_mono

    def _finish_completed_wait(done_info: Dict[str, Any]) -> Dict[str, Any]:
        _prune_in_flight_job(job_id)
        if done_info.get("status") == "completed" or done_info.get("sentinel_found"):
            sb = sync_back_completed_job(job_id)
            if sb.get("synced_back"):
                done_info["synced_back"] = True
        return done_info

    # 1. Task mode: fast local result.md polling + zero-mutation passive `needs_attention` check (NEVER spawns `log stream`!)
    if mode == "task":
        task_sleep = max(0.2, min(float(poll_interval), 5.0))
        has_cid = bool(meta.get("conversation_id"))
        att_interval = (
            max(0.08, float(poll_interval) * 2.0)
            if 0 < float(poll_interval) < 1.0
            else TASK_ATTENTION_PROBE_INTERVAL_SEC
        )
        bg_peek_interval = (
            max(0.2, float(poll_interval) * 4.0)
            if 0 < float(poll_interval) < 1.0
            else BACKGROUND_VERIFY_INTERVAL_SEC
        )
        # Trigger an immediate first passive attention probe if `conversation_id` is already known and not finished
        last_att_probe = 0.0
        last_bg_peek = time.monotonic()
        while True:
            info = inspect_job_status(job_id, check_ui=False, sync_ui=False)
            if info["status"] in ("completed", "completed_no_sentinel"):
                return _finish_completed_wait(info)
            now = time.monotonic()
            _maybe_renew_app_lease(now)

            if has_cid and (last_att_probe == 0.0 or (now - last_att_probe) >= att_interval):
                allow_bg = (now - last_bg_peek) >= bg_peek_interval
                att_info, did_bg = _check_task_attention_for_wait(job_id, allow_bg_peek=allow_bg)
                last_att_probe = time.monotonic()
                if did_bg:
                    last_bg_peek = last_att_probe
                if att_info is not None:
                    return att_info

            now = time.monotonic()
            if now >= deadline:
                info = inspect_job_status(job_id, check_ui=True, sync_ui=False)
                if info["status"] in ("completed", "completed_no_sentinel"):
                    return _finish_completed_wait(info)
                if info["status"] == "needs_attention":
                    return info
                info["status"] = "timeout"
                meta_to = load_job(job_id)
                meta_to["status"] = "timeout"
                save_job(meta_to)
                _prune_in_flight_job(job_id)
                return info
            time.sleep(min(task_sleep, max(0.05, deadline - now)))

    # 2. Ask / Deep Research mode: fast local file check first
    fast_info = inspect_job_status(job_id, check_ui=False, sync_ui=False)
    if fast_info["status"] in ("completed", "completed_no_sentinel"):
        return _finish_completed_wait(fast_info)
    if mode == "deep-research" and not fast_info.get("auto_confirm", True):
        if fast_info["status"] == "awaiting_plan_confirmation":
            return fast_info

    # Initial zero-mutation passive probe before starting log stream
    meta = load_job(job_id)
    init_probe = _probe_job_passive_readonly(meta)
    if init_probe.get("captured_conversation_id") and not meta.get("conversation_id"):
        meta["conversation_id"] = init_probe["captured_conversation_id"]
        save_job(meta)
    if mode == "deep-research" and init_probe.get("view_matches_target"):
        init_prog = init_probe.get("progress") or {}
        init_phase = str(init_prog.get("progress_phase") or "")
        if init_phase and not init_prog.get("is_plan_loading") and not meta.get("plan_confirmed"):
            meta["plan_confirmed"] = True
            meta["plan_confirmed_ts"] = time.time()
            meta["plan_confirmed_at"] = datetime.now(timezone.utc).isoformat()
            meta["status"] = "researching"
            save_job(meta)

    pending_extract_after_notif = False
    if _passive_probe_indicates_action_needed(meta, init_probe):
        info, hint = _sync_and_inspect_for_wait(job_id)
        if info["status"] in ("completed", "completed_no_sentinel"):
            return _finish_completed_wait(info)
        if info["status"] == "needs_attention":
            return info
        if mode == "deep-research" and not info.get("auto_confirm", True):
            if info["status"] == "awaiting_plan_confirmation":
                return info
        if hint and str(hint).startswith("deferred_user_active"):
            pending_extract_after_notif = True

    meta = load_job(job_id)
    anchor_ts = float(meta.get("plan_confirmed_ts") or meta.get("created_ts") or time.time())
    passive_interval = PASSIVE_PROBE_INTERVAL_SEC
    bg_verify_interval = BACKGROUND_VERIFY_INTERVAL_SEC
    deferred_interval = DEFERRED_USER_POLL_INTERVAL_SEC
    if 0 < float(poll_interval) < 1.0:
        # Allow unit tests passing sub-second poll_interval to run deterministically & fast
        passive_interval = max(0.05, float(poll_interval))
        bg_verify_interval = max(0.15, float(poll_interval) * 4.0)
        deferred_interval = max(0.04, float(poll_interval))

    last_bg_verify = time.monotonic()

    with UsernotedNotificationWatcher() as watcher:
        watcher.backfill(anchor_ts)
        while True:
            # Quick local file check in case external inspect_job_status already extracted it
            local_info = inspect_job_status(job_id, check_ui=False, sync_ui=False)
            if local_info["status"] in ("completed", "completed_no_sentinel"):
                return _finish_completed_wait(local_info)

            now = time.monotonic()
            _maybe_renew_app_lease(now)
            if now >= deadline:
                info = inspect_job_status(job_id, check_ui=True, sync_ui=True)
                if info["status"] in ("completed", "completed_no_sentinel"):
                    return _finish_completed_wait(info)
                if info["status"] == "needs_attention":
                    return info
                info["status"] = "timeout"
                meta_to = load_job(job_id)
                meta_to["status"] = "timeout"
                save_job(meta_to)
                _prune_in_flight_job(job_id)
                return info

            wait_slice = deferred_interval if pending_extract_after_notif else passive_interval
            wait_slice = min(wait_slice, max(0.02, deadline - now))
            wakeup_ev = watcher.wait_for_wakeup(wait_slice)

            if wakeup_ev is not None:
                # Notification wakeup signal -> brief 0.25s settle, then foreground-safe sync
                settle_sleep = min(0.25, max(0.0, deadline - time.monotonic()))
                if settle_sleep > 0 and poll_interval >= 1.0:
                    time.sleep(settle_sleep)
                prev_plan_confirmed = bool(load_job(job_id).get("plan_confirmed", False))
                info, hint = _sync_and_inspect_for_wait(job_id)
                last_bg_verify = time.monotonic()
                if info["status"] in ("completed", "completed_no_sentinel"):
                    return _finish_completed_wait(info)
                if info["status"] == "needs_attention":
                    return info
                if mode == "deep-research" and not info.get("auto_confirm", True):
                    if info["status"] == "awaiting_plan_confirmation":
                        return info
                if hint and str(hint).startswith("deferred_user_active"):
                    pending_extract_after_notif = True
                else:
                    pending_extract_after_notif = False
                    cur_meta = load_job(job_id)
                    if not prev_plan_confirmed and cur_meta.get("plan_confirmed"):
                        anchor_ts = float(cur_meta.get("plan_confirmed_ts") or time.time())
                continue

            # No notification arrived during slice:
            meta = load_job(job_id)
            probe = _probe_job_passive_readonly(meta)
            if probe.get("captured_conversation_id") and not meta.get("conversation_id"):
                meta["conversation_id"] = probe["captured_conversation_id"]
                save_job(meta)
            if mode == "deep-research" and probe.get("view_matches_target"):
                p_prog = probe.get("progress") or {}
                p_phase = str(p_prog.get("progress_phase") or "")
                if p_phase and not p_prog.get("is_plan_loading") and not meta.get("plan_confirmed"):
                    meta["plan_confirmed"] = True
                    meta["plan_confirmed_ts"] = time.time()
                    meta["plan_confirmed_at"] = datetime.now(timezone.utc).isoformat()
                    meta["status"] = "researching"
                    save_job(meta)

            gemini_frontmost = bool(probe.get("gemini_frontmost", False))
            human_idle_sec = float(probe.get("human_idle_sec", 999.0))

            if pending_extract_after_notif:
                # Lightweight 3.0s read-only observation until user leaves Gemini or becomes idle on target view
                can_try_now = (not gemini_frontmost) or (
                    bool(probe.get("view_matches_target")) and human_idle_sec >= 2.5
                )
                if can_try_now:
                    info, hint = _sync_and_inspect_for_wait(job_id)
                    last_bg_verify = time.monotonic()
                    if info["status"] in ("completed", "completed_no_sentinel"):
                        return _finish_completed_wait(info)
                    if info["status"] == "needs_attention":
                        return info
                    if mode == "deep-research" and not info.get("auto_confirm", True):
                        if info["status"] == "awaiting_plan_confirmation":
                            return info
                    pending_extract_after_notif = bool(hint and str(hint).startswith("deferred_user_active"))
                continue

            # Every 8.0s: if zero-mutation passive probe sees plan-ready, attention-required, or completion
            if _passive_probe_indicates_action_needed(meta, probe):
                info, hint = _sync_and_inspect_for_wait(job_id)
                last_bg_verify = time.monotonic()
                if info["status"] in ("completed", "completed_no_sentinel"):
                    return _finish_completed_wait(info)
                if info["status"] == "needs_attention":
                    return info
                if mode == "deep-research" and not info.get("auto_confirm", True):
                    if info["status"] == "awaiting_plan_confirmation":
                        return info
                if hint and str(hint).startswith("deferred_user_active"):
                    pending_extract_after_notif = True
                continue

            # Every 35.0s: low-frequency background verification ONLY when Gemini is in background
            # and target view was not already directly readable via passive probe.
            now_after = time.monotonic()
            if (now_after - last_bg_verify) >= bg_verify_interval:
                if not gemini_frontmost and not probe.get("view_matches_target"):
                    info, hint = _sync_and_inspect_for_wait(job_id)
                    last_bg_verify = time.monotonic()
                    if info["status"] in ("completed", "completed_no_sentinel"):
                        return _finish_completed_wait(info)
                    if info["status"] == "needs_attention":
                        return info
                    if mode == "deep-research" and not info.get("auto_confirm", True):
                        if info["status"] == "awaiting_plan_confirmation":
                            return info
                    if hint and str(hint).startswith("deferred_user_active"):
                        pending_extract_after_notif = True
                else:
                    last_bg_verify = now_after


def respond_to_job(
    cua: CuaClient,
    job_id: str,
    *,
    action: Optional[str] = None,
    button: Optional[str] = None,
    wait: bool = False,
    timeout_sec: float = 600.0,
    poll_interval: float = 5.0,
) -> Dict[str, Any]:
    """
    Programmatically respond to an active `needs_attention` confirmation/approval card inside
    `job_id`'s Gemini.app conversation (zero focus steal, supports both native AX and CUA fallback),
    enabling the initiating conversation to decide (`continue`, `stop`, `allow`, `deny`, or custom `--button`).
    """
    norm_action: Optional[str] = None
    if action is not None and str(action).strip():
        norm_action = str(action).strip().lower().replace("-", "_")
        if norm_action not in VALID_RESPOND_ACTIONS:
            raise DelegateError(
                f"Invalid respond action '{action}'. Choose from: {', '.join(VALID_RESPOND_ACTIONS)} (or pass --button).",
                code="INVALID_RESPOND_ACTION",
                details={"action": action, "valid_actions": list(VALID_RESPOND_ACTIONS)},
            )
    norm_button = str(button).strip() if (button is not None and str(button).strip()) else None
    if not norm_action and not norm_button:
        raise DelegateError(
            "Provide --action (continue|stop|allow|always_allow|deny|cancel|approve|confirm|skip) or --button <label>.",
            code="MISSING_RESPOND_ACTION",
        )

    meta = load_job(job_id)
    raw_cid = str(meta.get("conversation_id") or "").strip()
    norm_cid = native_ax.normalize_conversation_id(raw_cid) if raw_cid else ""
    if not norm_cid:
        raise DelegateError(
            f"Job '{job_id}' does not have a recorded conversation_id; cannot locate its Gemini.app thread.",
            code="CONVERSATION_ID_MISSING",
            details={"job_id": job_id},
        )

    backend_used = "cua"
    click_res: Dict[str, Any] = {}
    try:
        with dispatch_lock():
            pid, window_id, win_info = _find_gemini_window_waiting_lease(cua)
            with native_ax.session_focus_guard(pid):
                handled_native = False
                if _can_use_native_ax(win_info):
                    try:
                        with _open_native_session(pid, window_id) as nax:
                            we_opened_sb = False
                            prev_selected_cid: Optional[str] = None
                            switched = False
                            try:
                                if nax.is_sidebar_open_readonly():
                                    pre_rows = nax.list_sidebar_conversations()
                                else:
                                    we_opened_sb = nax.ensure_sidebar_open()
                                    pre_rows = nax.list_sidebar_conversations()
                                prev_sel = next((r for r in pre_rows if r.get("selected")), None)
                                if prev_sel:
                                    prev_selected_cid = str(prev_sel.get("conversation_id") or "") or None
                                found, sel_row, extra_sb = nax.select_conversation(norm_cid)
                                we_opened_sb = we_opened_sb or extra_sb
                                if not found:
                                    raise RuntimeError(f"CONVERSATION_NOT_FOUND:{norm_cid}")
                                switched = bool(
                                    sel_row
                                    and (
                                        sel_row.get("_switched")
                                        or (prev_selected_cid and prev_selected_cid != norm_cid)
                                    )
                                )
                                click_res = nax.click_attention_prompt_button(
                                    action=norm_action,
                                    button=norm_button,
                                    sidebar_row=sel_row,
                                )
                                backend_used = "native_ax"
                                handled_native = True
                            finally:
                                if (
                                    switched
                                    and prev_selected_cid
                                    and prev_selected_cid != norm_cid
                                    and not bool(nax.ax.is_pid_frontmost(pid))
                                ):
                                    try:
                                        nax.select_conversation(prev_selected_cid)
                                    except Exception:
                                        pass
                                nax.restore_sidebar(we_opened_sb)
                    except native_ax.NativeAXUnavailable:
                        handled_native = False
                    except RuntimeError as exc:
                        raise _map_native_runtime_error(exc) from exc

                if not handled_native:
                    cua.disable_cursor_overlay()
                    we_opened_sb, sb_els = _cua_ensure_sidebar_open(cua, pid, window_id)
                    prev_sel_cid: Optional[str] = None
                    prev_sel_tok: Optional[str] = None
                    switched_cua = False
                    try:
                        rows = _cua_list_sidebar_conversations(sb_els)
                        prev_sel = next((r for r in rows if r.get("selected")), None)
                        if prev_sel:
                            prev_sel_cid = str(prev_sel.get("conversation_id") or "") or None
                            prev_sel_tok = prev_sel.get("element_token")
                        row = next((r for r in rows if r.get("conversation_id") == norm_cid), None)
                        if not row:
                            raise DelegateError(
                                f"Sidebar conversation '{norm_cid}' was not found in Gemini.app.",
                                code="CONVERSATION_NOT_FOUND",
                                details={"conversation_id": norm_cid},
                            )
                        if not row.get("selected") and row.get("element_token"):
                            cua.click_token(pid, window_id, row["element_token"], post_action_wait="none")
                            switched_cua = True
                            time.sleep(0.2)
                        els = cua.get_elements(pid, window_id, max_depth=18, max_elements=1200, timeout_ms=5000)["elements"]
                        prompt = _cua_inspect_attention_prompt(els, sidebar_row=row)
                        if prompt is None or not prompt.get("buttons"):
                            click_res = {"already_resolved": True, "attention_prompt": prompt}
                        else:
                            chosen = native_ax.match_attention_button(
                                prompt["buttons"], action=norm_action, button=norm_button
                            )
                            if chosen is None or not chosen.get("element_token"):
                                avail = ",".join(f"{b.get('action')}:{b.get('label')}" for b in prompt["buttons"])
                                raise DelegateError(
                                    f"Could not find an enabled attention prompt button matching "
                                    f"'{norm_action or norm_button}' (available: {avail or 'none'}).",
                                    code="ATTENTION_BUTTON_NOT_FOUND",
                                    details={"requested": norm_action or norm_button, "available_buttons": prompt["buttons"]},
                                )
                            cua.click_token(pid, window_id, chosen["element_token"], post_action_wait="none")
                            time.sleep(0.25)
                            after_els = cua.get_elements(pid, window_id, max_depth=16, max_elements=900, timeout_ms=4000)["elements"]
                            has_stop = find_element(after_els, roles=("AXButton",), ids=STOP_BTN_IDS, labels=STOP_BTN_LABELS) is not None
                            after_prompt = _cua_inspect_attention_prompt(after_els, sidebar_row=None)
                            click_res = {
                                "already_resolved": False,
                                "clicked_action": str(chosen.get("action") or "custom"),
                                "clicked_label": str(chosen.get("label") or ""),
                                "clicked_identifier": str(chosen.get("identifier") or ""),
                                "prompt_dismissed": bool(has_stop or after_prompt is None or not after_prompt.get("buttons")),
                                "resumed_generating": bool(has_stop),
                                "attention_prompt": prompt,
                            }
                        backend_used = "cua"
                    finally:
                        if switched_cua and prev_sel_cid and prev_sel_cid != norm_cid:
                            try:
                                cur_rows = _cua_list_sidebar_conversations(
                                    cua.get_elements(pid, window_id, max_depth=16, max_elements=900, timeout_ms=3000)["elements"]
                                )
                                prev_now = next((r for r in cur_rows if r.get("conversation_id") == prev_sel_cid), None)
                                tok = (prev_now or {}).get("element_token") or prev_sel_tok
                                if tok:
                                    cua.click_token(pid, window_id, tok, post_action_wait="none")
                                    time.sleep(0.1)
                            except Exception:
                                pass
                        _restore_sidebar(cua, pid, window_id, not we_opened_sb)
    finally:
        cua.end_session()

    already_resolved = bool(click_res.get("already_resolved"))
    clicked_action = str(click_res.get("clicked_action") or norm_action or "custom")
    is_terminal = (not already_resolved) and (clicked_action in native_ax.ATTENTION_TERMINAL_ACTIONS)

    prev_prompt = meta.pop("attention_prompt", None) or click_res.get("attention_prompt")
    if prev_prompt is not None:
        meta["last_attention_prompt"] = prev_prompt
    if not already_resolved:
        meta["last_attention_response"] = {
            "action": clicked_action,
            "button_label": click_res.get("clicked_label"),
            "button_identifier": click_res.get("clicked_identifier"),
            "prompt_dismissed": bool(click_res.get("prompt_dismissed")),
            "resumed_generating": bool(click_res.get("resumed_generating")),
            "responded_at": datetime.now(timezone.utc).isoformat(),
            "backend": backend_used,
        }
        if is_terminal:
            meta["status"] = "stopped"
            save_job(meta)
            _prune_in_flight_job(job_id)
        else:
            meta["status"] = "running"
            save_job(meta)
        wd_raw = str(meta.get("workdir") or "").strip()
        wd_path = Path(os.path.expanduser(wd_raw)) if wd_raw else None
        _maybe_emit_peer_bus_event(
            f"[FYI|NO_REPLY] gemini-app-delegate: Responded to job {job_id} attention prompt "
            f"with '{clicked_action}' ({click_res.get('clicked_label') or ''}) -> status={meta['status']}.",
            workdir=wd_path if (wd_path and wd_path.exists()) else None,
        )
    else:
        if meta.get("status") == "needs_attention":
            meta["status"] = "running"
            save_job(meta)

    out: Dict[str, Any] = {
        "ok": True,
        "job_id": job_id,
        "conversation_id": norm_cid,
        "status": meta.get("status"),
        "backend": backend_used,
        "already_resolved": already_resolved,
        "clicked_action": None if already_resolved else clicked_action,
        "clicked_label": click_res.get("clicked_label"),
        "clicked_identifier": click_res.get("clicked_identifier"),
        "prompt_dismissed": bool(click_res.get("prompt_dismissed")) if not already_resolved else True,
        "resumed_generating": bool(click_res.get("resumed_generating")),
        "attention_prompt": prev_prompt,
    }
    if wait and not is_terminal:
        wait_res = wait_for_job(job_id, timeout_sec=timeout_sec, poll_interval=poll_interval)
        wait_res["attention_response"] = out
        return wait_res
    return out


def read_job_result(job_id: str) -> Dict[str, Any]:
    info = inspect_job_status(job_id, check_ui=False, sync_ui=True)
    result_path = Path(info["result_file"])
    if not result_path.exists():
        raise DelegateError(
            f"Result file does not exist yet for job {job_id}: {result_path} (current status: {info['status']})",
            code="RESULT_NOT_READY",
            details=info,
        )
    raw = result_path.read_text(encoding="utf-8", errors="replace")
    if has_sentinel(raw, job_id):
        sb = sync_back_completed_job(job_id, result_text=raw)
        if sb.get("synced_back"):
            info["synced_back"] = True
    info["content"] = strip_sentinel(raw, job_id)
    return info


def run_doctor(cua: CuaClient) -> Dict[str, Any]:
    next_steps: List[str] = []
    acct_cfg = load_accounts_config()
    acct_state = load_accounts_state()
    vd_state = load_virtual_display_state()
    cached_folders = _read_cached_folders(account=acct_state.get("active_account"))
    ax_trusted = native_ax.is_trusted()
    lock_state = native_ax.get_screen_lock_state()
    screen_locked = bool(lock_state.get("locked"))
    night_status = inspect_night_mode_status()
    notif_ready, notif_detail = probe_usernoted_log_watch()
    report: Dict[str, Any] = {
        "version": __version__,
        "cua_driver_bin": cua.binary,
        "cua_driver_found": bool(cua.binary),
        "native_ax_trusted": ax_trusted,
        "screen_locked": screen_locked,
        "screen_lock": lock_state,
        "night_mode": night_status,
        "fast_path_ready": False,
        "usernoted_log_watch_ready": notif_ready,
        "usernoted_log_watch_detail": notif_detail,
        "gemini_app_installed": _safe_path_exists(GEMINI_APP_BUNDLE),
        "default_handoff_root": str(choose_default_handoff_root(cached_folders)),
        "jobs_dir": str(JOBS_DIR),
        "lock_file": str(LOCK_FILE),
        "switch_lease_file": str(_resolve_switch_lease_file()),
        "switch_lease_active": _read_active_switch_lease() is not None,
        "in_flight_file": str(_resolve_in_flight_file()),
        "in_flight_jobs_count": len(_load_active_in_flight_jobs()),
        "virtual_display_state_file": str(_resolve_virtual_display_state_file()),
        "virtual_display_mode": acct_cfg.get("virtual_display_mode", DEFAULT_VIRTUAL_DISPLAY_MODE),
        "virtual_display_active": bool(vd_state.get("active")),
        "accounts_config_file": str(_resolve_accounts_config_file()),
        "accounts_state_file": str(_resolve_accounts_state_file()),
        "active_account": acct_state.get("active_account"),
        "known_accounts_count": len(acct_state.get("known_accounts") or []),
        "gemini_window": None,
        "cached_folders_count": len(cached_folders),
        "cached_folders": [f["path"] for f in cached_folders],
        "ok": False,
        "next_steps": next_steps,
    }

    if not cua.binary:
        next_steps.append(
            "Install cua-driver: brew install --cask cuadriver  (or: curl -fsSL https://cua.ai/driver/install.sh | bash)"
        )
        next_steps.append("Grant Accessibility permission: cua-driver permissions grant")
    if not report["gemini_app_installed"]:
        next_steps.append("Install the native macOS Gemini app from https://gemini.google/mac")
    if screen_locked:
        report["error_code"] = "SCREEN_LOCKED"
        report["error"] = str(build_screen_locked_error(lock_state))
        next_steps.append(
            "Unlock macOS normally (CGSSessionScreenIsLocked=1 blocks AX and hides AXWindows); "
            "run `gemini-app-delegate wait-unlock --ensure-night` to resume automatically after unlock."
        )
        next_steps.append(
            "Before future overnight runs, run `gemini-app-delegate night on` instead of `pmset displaysleepnow`."
        )

    if cua.binary and not screen_locked:
        try:
            live_vds = _touch_persistent_virtual_display_ttl(cua)
            if live_vds is not None:
                report["virtual_display_active"] = bool(live_vds)
            pid, wid, win = _find_gemini_window_waiting_lease(cua, timeout_sec=10.0)
            report["gemini_window"] = {
                "pid": pid,
                "window_id": wid,
                "on_current_space": win.get("on_current_space"),
                "is_on_screen": win.get("is_on_screen"),
            }
            report["fast_path_ready"] = bool(ax_trusted and win.get("on_current_space") is not False)
            report["ok"] = True
            if win.get("on_current_space") is False and not report["virtual_display_active"]:
                next_steps.append(
                    "Gemini.app is on another macOS Space; before Fullscreen Video, run 'gemini-app-delegate display on' "
                    "to park it on a zero-flicker background virtual display."
                )
        except DelegateError as exc:
            report["error"] = str(exc)
            next_steps.append("Open /Applications/Gemini.app so its main window is available.")
            next_steps.append("If Accessibility permission is missing, run: cua-driver permissions grant")
        finally:
            cua.end_session()

    if report["ok"] and not cached_folders:
        next_steps.append("Discover your pre-authorized Connected Folders: gemini-app-delegate folders --refresh")
    if report["ok"] and not acct_state.get("known_accounts"):
        next_steps.append("Initialize multi-account routing & pin tiers: gemini-app-delegate accounts init --scan")

    return report


# ---------------------------------------------------------------------------
# Lightweight Stdio MCP Server (--mcp) — Pure Python Stdlib, JSON-RPC 2.0
# ---------------------------------------------------------------------------

MCP_TOOLS = [
    {
        "name": "gemini_app_folders",
        "description": (
            "List all pre-authorized Connected Folders in macOS Gemini.app and optionally check "
            "which least-privilege folder matches a target workdir."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workdir": {"type": "string", "description": "Optional local path to resolve against authorized folders."},
                "refresh": {"type": "boolean", "description": "Force live UI refresh of Gemini.app folder menu.", "default": False},
                "allow_home": {"type": "boolean", "description": "Allow falling back to '~' if no narrower folder matches.", "default": False},
            },
        },
    },
    {
        "name": "gemini_app_add_folder",
        "description": (
            "Programmatically authorize a new local folder in macOS Gemini.app Connected Folders "
            "via zero-focus-steal pure-AX NSOpenPanel navigation (idempotent; syncs folders_cache.json "
            "and accounts_state.json atomically)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Local directory path to authorize in Gemini.app."},
                "allow_home": {
                    "type": "boolean",
                    "default": False,
                    "description": "Explicitly allow authorizing the entire home directory ('~').",
                },
                "account": {
                    "type": "string",
                    "description": "Optional signed-in account email to switch to before authorizing.",
                },
            },
        },
    },
    {
        "name": "gemini_app_models",
        "description": (
            "Inspect available Gemini.app models (e.g. Auto, Helium, Neon, Carbon, Hydrogen), "
            "quota_reached / enabled status, currently selected model, and Thinking level support/options."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["task", "ask"],
                    "default": "ask",
                    "description": "Composer mode to inspect ('ask' exposes Auto + Thinking level; 'task' shows Task models).",
                },
            },
        },
    },
    {
        "name": "gemini_app_accounts",
        "description": (
            "Zero-config multi-account discovery, tier detection (Ultra > Pro > Plus > Free), "
            "live Usage Limits quota reading, one-shot idle scan & tier pinning ('init'), "
            "and policy configuration."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "quota", "scan", "init", "set_tier", "config"],
                    "default": "list",
                    "description": "Account operation to perform.",
                },
                "email": {"type": "string", "description": "Target account email (for 'set_tier')."},
                "tier": {
                    "type": "string",
                    "enum": ["ultra", "pro", "plus", "free"],
                    "description": "Manual tier override for 'set_tier'.",
                },
                "priority": {"type": "integer", "description": "Optional tie-breaker priority integer (lower wins)."},
                "refresh": {"type": "boolean", "default": False, "description": "Force live UI refresh ('list' / 'quota')."},
                "scan": {"type": "boolean", "default": False, "description": "Run full multi-account scan during 'init'."},
                "pin_tiers": {"type": "boolean", "default": True, "description": "Pin discovered non-unknown tiers into accounts.json during 'init'."},
                "force": {"type": "boolean", "default": False, "description": "Allow switching during 'scan' or 'init' even if tasks are running."},
                "quota_threshold": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Update quota threshold % (1..100) in 'init' or 'config'."},
                "auto_switch": {"type": "boolean", "description": "Enable/disable automatic multi-account routing in 'init' or 'config'."},
                "auto_authorize_folders": {"type": "boolean", "description": "Enable/disable automatic NSOpenPanel folder authorization in 'init' or 'config'."},
                "prefer_highest_tier": {"type": "boolean", "description": "Enable/disable automatic switch back to highest tier when idle in 'config'."},
                "lazy_quota_check": {"type": "boolean", "description": "Skip pre-dispatch Settings -> Usage limits popup unless high-water (>=80%) or cooldown recovery (default true)."},
                "virtual_display_mode": {
                    "type": "string",
                    "enum": ["off", "auto", "persistent"],
                    "description": "Cross-Space virtual display rescue policy ('off' default, 'auto' ephemeral rescue, 'persistent' keep parked).",
                },
            },
        },
    },
    {
        "name": "gemini_app_display",
        "description": (
            "Manage a persistent background macOS virtual display (`cua-driver agent_display` / `CGVirtualDisplay`) "
            "so Gemini.app keeps an independent active Space (`on_current_space: true`) with zero interruption "
            "while watching Fullscreen Video on the main display."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "on", "off"],
                    "default": "status",
                    "description": "Virtual display operation: 'on' (create/reuse & park Gemini.app), 'status', or 'off' (restore window & remove display).",
                },
                "width": {
                    "type": "integer",
                    "default": DEFAULT_AGENT_DISPLAY_WIDTH,
                    "minimum": 640,
                    "description": "Virtual display logical width in points (default 1440).",
                },
                "height": {
                    "type": "integer",
                    "default": DEFAULT_AGENT_DISPLAY_HEIGHT,
                    "minimum": 480,
                    "description": "Virtual display logical height in points (default 900).",
                },
                "name": {
                    "type": "string",
                    "default": DEFAULT_AGENT_DISPLAY_NAME,
                    "description": "Virtual display name shown to macOS WindowServer.",
                },
            },
        },
    },
    {
        "name": "gemini_app_switch_account",
        "description": (
            "Safely switch the active Google account in macOS Gemini.app. Refuses switching with "
            "ACCOUNT_SWITCH_BLOCKED_BY_ACTIVE_TASK if any conversation is currently in progress unless force=true."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["email"],
            "properties": {
                "email": {"type": "string", "description": "Signed-in account email to switch to."},
                "force": {"type": "boolean", "default": False, "description": "Force switch even if active tasks are running."},
            },
        },
    },
    {
        "name": "gemini_app_delegate",
        "description": (
            "Delegate a job to macOS native Gemini.app (separate Gemini App quota) in 'task' (Connected Folders "
            "+ offline bash/python3/swift/git + web search), 'ask' (direct reasoning with model + thinking level "
            "selection, no folder mount needed), or 'deep-research' (native multi-wave Deep Research report with "
            "automatic two-stage Research Plan confirmation). Supports workdir-aware Ultra > Pro > Plus > Free "
            "priority routing, live quota checks, silent-downgrade prevention, and safe auto-failover."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["prompt"],
            "properties": {
                "prompt": {"type": "string", "description": "Detailed task, question, or research instructions for Gemini.app."},
                "title": {
                    "type": "string",
                    "description": "Optional short human-readable title for the Gemini.app sidebar conversation (auto-derived from workdir + prompt when omitted).",
                },
                "mode": {
                    "type": "string",
                    "enum": ["task", "ask", "deep-research"],
                    "default": "task",
                    "description": "Execution mode: 'task' (Connected Folders), 'ask' (chat/reasoning), or 'deep-research'.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model name/key (e.g. 'neon', 'carbon', 'helium', 'hydrogen', 'auto').",
                },
                "thinking": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "Optional Thinking level ('low', 'medium', 'high') — supported only in 'ask' mode.",
                },
                "account": {
                    "type": "string",
                    "description": "Optional account email or 'auto' for Ultra > Pro > Plus > Free priority routing & failover.",
                },
                "quota_threshold": {
                    "type": "integer",
                    "default": DEFAULT_QUOTA_THRESHOLD,
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Usage percentage threshold (1..100, default 95) above which an account with 0 AI credits fails over.",
                },
                "force_switch": {
                    "type": "boolean",
                    "default": False,
                    "description": "Allow switching accounts even if another sidebar conversation is in progress.",
                },
                "failover": {
                    "type": "boolean",
                    "default": True,
                    "description": "Automatically fail over to the next highest-priority account on quota exhaustion or missing folder authorization.",
                },
                "auto_authorize_folder": {
                    "type": "boolean",
                    "default": False,
                    "description": "Automatically authorize missing Task Mode folder(s) via pure-AX NSOpenPanel on the selected account.",
                },
                "reuse_conversation": {
                    "type": "string",
                    "description": (
                        "Reuse an idle conversation ID (or 'auto' to pick a verified idle same-workdir Task thread) "
                        "instead of opening a new thread and Connected Folders menu."
                    ),
                },
                "max_concurrent": {
                    "type": "integer",
                    "minimum": 0,
                    "description": (
                        "Preflight cap on sidebar in-progress conversations before filling the composer "
                        "(default 15, matching Gemini Tasks' concurrent running limit; 0 disables the preflight)."
                    ),
                },
                "virtual_display": {
                    "type": "string",
                    "enum": ["off", "auto", "persistent"],
                    "description": (
                        "Cross-Space virtual display rescue policy when Gemini.app is on another Space and both "
                        "async NSMenu read and idle thread reuse fail ('off' default for zero screen flash, "
                        "'auto' ephemeral rescue, 'persistent' park on virtual display)."
                    ),
                },
                "auto_confirm": {
                    "type": "boolean",
                    "default": True,
                    "description": "Automatically click 'Start research' when Deep Research presents its Research Plan.",
                },
                "plan_confirm_timeout": {
                    "type": "number",
                    "default": 45,
                    "description": "Seconds to poll for initial Deep Research plan confirmation during dispatch.",
                },
                "workdir": {
                    "type": "string",
                    "description": "Local working directory (must be inside an authorized folder for 'task' mode unless auto_authorize_folder=true).",
                },
                "extra_folders": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional extra pre-authorized folders to attach in 'task' mode (e.g. ['~/Downloads']).",
                },
                "context_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional file paths (referenced in 'task' mode; inlined up to 48k chars in 'ask'/'deep-research').",
                },
                "auto_context": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "Auto-package workspace live state (git status + peer-bus roster), AMH recall/BOOTSTRAP, "
                        "stale-checked _agent-context mirror refresh, and `skill://<name>` prompts into `<job_dir>/context/` "
                        "before writing `task.md` ('task' mode, default true)."
                    ),
                },
                "skills": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional Organon/agent skill names to package pure Markdown files (`SKILL.md` + `references/*.md`) "
                        "into `<job_dir>/context/skills/<name>/` with size and fail-closed secret guards."
                    ),
                },
                "result_file": {"type": "string", "description": "Optional explicit path for result.md."},
                "direct_edit": {
                    "type": "boolean",
                    "description": "If true, permits Gemini.app to edit files directly in workdir ('task' mode only).",
                    "default": False,
                },
                "allow_home": {"type": "boolean", "default": False},
                "caller": {"type": "string", "description": "Calling agent/harness name (e.g. claude-code, codex, antigravity, cursor)."},
                "lang": {"type": "string", "enum": ["auto", "en", "zh"], "default": "auto"},
                "wait": {
                    "type": "boolean",
                    "description": "Wait for result.md before returning (default false for non-blocking async dispatch).",
                    "default": False,
                },
                "timeout_sec": {"type": "number", "default": 600},
            },
        },
    },
    {
        "name": "gemini_app_status",
        "description": (
            "Check status of a delegated Gemini.app job (syncs & extracts result.md automatically for "
            "ask/deep-research; detects 'needs_attention' prompts such as backup-limit or approval cards when check_ui=true)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string"},
                "check_ui": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "gemini_app_wait",
        "description": (
            "Wait until a delegated Gemini.app job completes and writes result.md, pauses with "
            "status='needs_attention' (returning attention_prompt + guidance for the initiating agent to decide), or times out."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string"},
                "timeout_sec": {"type": "number", "default": 600},
                "poll_interval": {"type": "number", "default": 5},
            },
        },
    },
    {
        "name": "gemini_app_respond",
        "description": (
            "Respond programmatically to a paused Gemini.app 'needs_attention' card (e.g. 'Backup can't be completed' "
            "100,000-file limit, permission/network/command approval) for a delegated job without stealing focus, "
            "and optionally resume waiting."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string", "description": "Delegated job ID currently in 'needs_attention'."},
                "action": {
                    "type": "string",
                    "enum": list(VALID_RESPOND_ACTIONS),
                    "description": "Semantic button action to click (e.g. 'continue', 'stop', 'allow', 'always_allow', 'deny', 'cancel').",
                },
                "button": {
                    "type": "string",
                    "description": "Optional exact button label or AXIdentifier override (e.g. '继续', '停止', 'Continue').",
                },
                "wait": {
                    "type": "boolean",
                    "default": False,
                    "description": "Resume waiting for completion after clicking a continuing action.",
                },
                "timeout_sec": {"type": "number", "default": 600},
                "poll_interval": {"type": "number", "default": 5},
            },
        },
    },
    {
        "name": "gemini_app_read_result",
        "description": "Read the completed result.md and metadata for a delegated Gemini.app job.",
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {"job_id": {"type": "string"}},
        },
    },
    {
        "name": "gemini_app_jobs",
        "description": "List recent Gemini.app delegated jobs across all harnesses.",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 20}},
        },
    },
    {
        "name": "gemini_app_doctor",
        "description": "Diagnose cua-driver, Gemini.app window availability, switch lease, in-flight jobs, accounts state, and cached folders.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _handle_mcp_tool(name: str, args: Dict[str, Any]) -> Any:
    cua = CuaClient()
    if name == "gemini_app_folders":
        folders = read_authorized_folders(cua, force_refresh=bool(args.get("refresh", False)))
        res: Dict[str, Any] = {"folders": folders}
        if args.get("workdir"):
            res["matched"] = resolve_authorized_folder(
                expand_real_path(args["workdir"]),
                folders,
                allow_home=bool(args.get("allow_home", False)),
            )
        return res

    if name == "gemini_app_add_folder":
        if not args.get("path"):
            raise DelegateError("gemini_app_add_folder requires 'path'.", code="MISSING_ARGUMENTS")
        return add_authorized_folder(
            cua,
            str(args["path"]),
            allow_home=bool(args.get("allow_home", False)),
            account=str(args["account"]) if args.get("account") else None,
        )

    if name == "gemini_app_models":
        return read_available_models(cua, mode=str(args.get("mode", "ask")))

    if name == "gemini_app_accounts":
        action = str(args.get("action") or "list").strip().lower()
        if action == "list":
            return list_accounts(cua, force_refresh=bool(args.get("refresh", False)))
        if action == "quota":
            return inspect_account_quota(cua, force_refresh=bool(args.get("refresh", False)))
        if action == "scan":
            return scan_all_accounts(cua, force=bool(args.get("force", False)))
        if action == "init":
            qt_init = int(args["quota_threshold"]) if args.get("quota_threshold") is not None else None
            auto_sw_init = (
                bool(args["auto_switch"])
                if "auto_switch" in args and args["auto_switch"] is not None
                else None
            )
            auto_auth_init = (
                bool(args["auto_authorize_folders"])
                if "auto_authorize_folders" in args and args["auto_authorize_folders"] is not None
                else None
            )
            pin_init = bool(args.get("pin_tiers", True))
            vdm_init = str(args["virtual_display_mode"]) if args.get("virtual_display_mode") is not None else None
            return init_accounts_config(
                cua,
                scan=bool(args.get("scan", False)),
                pin_tiers=pin_init,
                auto_switch=auto_sw_init,
                auto_authorize_folders=auto_auth_init,
                quota_threshold=qt_init,
                virtual_display_mode=vdm_init,
                force=bool(args.get("force", False)),
            )
        if action == "set_tier":
            if not args.get("email") or not args.get("tier"):
                raise DelegateError(
                    "gemini_app_accounts action='set_tier' requires 'email' and 'tier'.",
                    code="MISSING_ARGUMENTS",
                )
            prio = int(args["priority"]) if args.get("priority") is not None else None
            return set_account_tier_override(str(args["email"]), str(args["tier"]), priority=prio)
        if action == "config":
            qt = int(args["quota_threshold"]) if args.get("quota_threshold") is not None else None
            auto_sw = bool(args["auto_switch"]) if "auto_switch" in args and args["auto_switch"] is not None else None
            auto_auth = (
                bool(args["auto_authorize_folders"])
                if "auto_authorize_folders" in args and args["auto_authorize_folders"] is not None
                else None
            )
            pref_hi = (
                bool(args["prefer_highest_tier"])
                if "prefer_highest_tier" in args and args["prefer_highest_tier"] is not None
                else None
            )
            lazy_q = (
                bool(args["lazy_quota_check"])
                if "lazy_quota_check" in args and args["lazy_quota_check"] is not None
                else None
            )
            vdm = str(args["virtual_display_mode"]) if args.get("virtual_display_mode") is not None else None
            return update_or_inspect_accounts_config(
                quota_threshold=qt,
                auto_switch=auto_sw,
                auto_authorize_folders=auto_auth,
                prefer_highest_tier=pref_hi,
                lazy_quota_check=lazy_q,
                virtual_display_mode=vdm,
            )
        raise DelegateError(f"Unsupported gemini_app_accounts action: {action}", code="INVALID_ACTION")

    if name == "gemini_app_display":
        disp_action = str(args.get("action") or "status").strip().lower()
        cua_vd = CuaClient(binary=cua.binary, session=DEFAULT_AGENT_DISPLAY_SESSION)
        if disp_action == "status":
            return inspect_virtual_display_status(cua_vd)
        if disp_action == "on":
            w = int(args.get("width") or DEFAULT_AGENT_DISPLAY_WIDTH)
            h = int(args.get("height") or DEFAULT_AGENT_DISPLAY_HEIGHT)
            nm = str(args.get("name") or DEFAULT_AGENT_DISPLAY_NAME)
            return enable_virtual_display(cua_vd, width=w, height=h, name=nm, spawn_keepalive=True)
        if disp_action == "off":
            return disable_virtual_display(cua_vd)
        raise DelegateError(f"Unsupported gemini_app_display action: {disp_action}", code="INVALID_ACTION")

    if name == "gemini_app_switch_account":
        if not args.get("email"):
            raise DelegateError("gemini_app_switch_account requires 'email'.", code="MISSING_ARGUMENTS")
        return switch_account(cua, str(args["email"]), force=bool(args.get("force", False)))

    if name == "gemini_app_delegate":
        workdir = expand_real_path(args["workdir"]) if args.get("workdir") else None
        extra = [expand_real_path(p) for p in (args.get("extra_folders") or [])]
        result_file = expand_real_path(args["result_file"]) if args.get("result_file") else None
        qt_arg = int(args["quota_threshold"]) if args.get("quota_threshold") is not None else None
        meta = dispatch_task(
            cua,
            prompt=str(args["prompt"]),
            workdir=workdir,
            extra_folders=extra,
            context_files=list(args.get("context_files") or []),
            result_file=result_file,
            direct_edit=bool(args.get("direct_edit", False)),
            allow_home=bool(args.get("allow_home", False)),
            caller=detect_caller(args.get("caller")),
            lang=str(args.get("lang", "auto")),
            mode=str(args.get("mode", "task")),
            model=str(args["model"]) if args.get("model") is not None else None,
            thinking=str(args["thinking"]) if args.get("thinking") is not None else None,
            auto_confirm=bool(args.get("auto_confirm", True)),
            plan_confirm_timeout=float(args.get("plan_confirm_timeout", 45.0)),
            account=str(args["account"]) if args.get("account") is not None else None,
            quota_threshold=qt_arg,
            force_switch=bool(args.get("force_switch", False)),
            failover=bool(args.get("failover", True)),
            auto_authorize_folder=bool(args.get("auto_authorize_folder", False)),
            title=str(args["title"]) if args.get("title") is not None else None,
            reuse_conversation=str(args["reuse_conversation"]) if args.get("reuse_conversation") is not None else None,
            max_concurrent=int(args["max_concurrent"]) if args.get("max_concurrent") is not None else None,
            virtual_display=str(args["virtual_display"]) if args.get("virtual_display") is not None else None,
            auto_context=bool(args.get("auto_context", True)),
            skills=list(args.get("skills") or []),
        )
        if args.get("wait", False):
            return wait_for_job(meta["job_id"], timeout_sec=float(args.get("timeout_sec", 600)))
        return meta

    if name == "gemini_app_status":
        return inspect_job_status(str(args["job_id"]), check_ui=bool(args.get("check_ui", False)))

    if name == "gemini_app_wait":
        return wait_for_job(
            str(args["job_id"]),
            timeout_sec=float(args.get("timeout_sec", 600)),
            poll_interval=float(args.get("poll_interval", 5)),
        )

    if name == "gemini_app_respond":
        if not args.get("job_id"):
            raise DelegateError("gemini_app_respond requires 'job_id'.", code="MISSING_ARGUMENTS")
        return respond_to_job(
            cua,
            str(args["job_id"]),
            action=str(args["action"]) if args.get("action") is not None else None,
            button=str(args["button"]) if args.get("button") is not None else None,
            wait=bool(args.get("wait", False)),
            timeout_sec=float(args.get("timeout_sec", 600)),
            poll_interval=float(args.get("poll_interval", 5)),
        )

    if name == "gemini_app_read_result":
        return read_job_result(str(args["job_id"]))

    if name == "gemini_app_jobs":
        return {"jobs": list_all_jobs(limit=int(args.get("limit", 20)))}

    if name == "gemini_app_doctor":
        return run_doctor(cua)

    raise DelegateError(f"Unknown MCP tool: {name}", code="UNKNOWN_TOOL")


def _mcp_write(msg: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def run_mcp_server() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "notifications/initialized":
            continue
        if method == "initialize":
            _mcp_write(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "gemini-app-delegate", "version": __version__},
                    },
                }
            )
            continue
        if method == "ping":
            _mcp_write({"jsonrpc": "2.0", "id": req_id, "result": {}})
            continue
        if method == "tools/list":
            _mcp_write({"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}})
            continue
        if method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                result = _handle_mcp_tool(tool_name, tool_args)
                _mcp_write(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                            "isError": False,
                        },
                    }
                )
            except Exception as exc:
                err_payload = (
                    {"error": str(exc), "code": exc.code, "details": exc.details}
                    if isinstance(exc, DelegateError)
                    else {"error": str(exc), "code": "INTERNAL_ERROR"}
                )
                _mcp_write(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False, indent=2)}],
                            "isError": True,
                        },
                    }
                )
            continue

        if req_id is not None:
            _mcp_write(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )
    return 0


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _emit(data: Any) -> None:
    if isinstance(data, str):
        print(data)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gemini-app-delegate",
        description="Zero-focus-stealing CLI & MCP bridge to macOS native Gemini.app (Task, Ask, Deep Research & Multi-Account Failover).",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--mcp", action="store_true", help="Run as a stdio JSON-RPC MCP server.")
    sub = p.add_subparsers(dest="cmd")

    p_doc = sub.add_parser("doctor", help="Check cua-driver, Gemini.app window, accounts state, and folder cache.")
    p_doc.add_argument("--json", action="store_true")

    p_fol = sub.add_parser(
        "folders",
        help="List pre-authorized Connected Folders or programmatically authorize a folder ('folders add <path>').",
    )
    p_fol.add_argument(
        "folders_action",
        nargs="?",
        choices=("list", "add"),
        default="list",
        help="Optional action: 'list' (default) or 'add <path>'.",
    )
    p_fol.add_argument(
        "folder_path",
        nargs="?",
        default=None,
        help="Directory path to authorize when using 'folders add <path>'.",
    )
    p_fol.add_argument("--workdir", help="Resolve which pre-authorized folder matches this path.")
    p_fol.add_argument("--refresh", action="store_true", help="Force live UI refresh from Gemini.app.")
    p_fol.add_argument("--allow-home", action="store_true", help="Allow matching or authorizing '~' when explicitly set.")
    p_fol.add_argument("--account", default=None, help="Optional account email for folder listing or authorization.")
    p_fol.add_argument("--json", action="store_true")

    p_mod = sub.add_parser("models", help="List available models and Thinking level options in Gemini.app.")
    p_mod.add_argument("--mode", choices=("task", "ask"), default="ask", help="Mode to inspect (default: ask).")
    p_mod.add_argument("--json", action="store_true")

    # v0.3.0 / v0.4.0 Multi-account management subcommand (`accounts`)
    p_acc = sub.add_parser("accounts", help="Discover signed-in accounts, inspect live quota, scan/init tiers, or switch accounts.")
    acc_sub = p_acc.add_subparsers(dest="accounts_cmd")

    p_acc_ls = acc_sub.add_parser("list", help="List signed-in accounts, tiers, cached quotas, cooldowns, and routing order.")
    p_acc_ls.add_argument("--refresh", action="store_true", help="Also refresh live quota & tier for active account.")
    p_acc_ls.add_argument("--json", action="store_true")

    p_acc_qt = acc_sub.add_parser("quota", help="Read live Settings -> Usage limits ('用量限额') for the active account.")
    p_acc_qt.add_argument("--refresh", action="store_true", help="Click Reload ('重新加载') inside Usage limits before reading.")
    p_acc_qt.add_argument("--json", action="store_true")

    p_acc_sw = acc_sub.add_parser("switch", help="Safely switch active account in Gemini.app (blocked if active tasks are running).")
    p_acc_sw.add_argument("email", help="Target signed-in account email.")
    p_acc_sw.add_argument("--force", action="store_true", help="Force switch even if conversations are in progress.")
    p_acc_sw.add_argument("--json", action="store_true")

    p_acc_sc = acc_sub.add_parser("scan", help="Scan all signed-in accounts (tier + live quota + folders) and return to highest tier.")
    p_acc_sc.add_argument("--force", action="store_true", help="Force scan even if conversations are in progress.")
    p_acc_sc.add_argument("--json", action="store_true")

    p_acc_in = acc_sub.add_parser(
        "init",
        help="One-shot multi-account setup: optionally scan accounts, enable auto_switch, and pin discovered tiers in accounts.json.",
    )
    p_acc_in.add_argument("--scan", action="store_true", help="Run full multi-account scan before writing accounts.json.")
    pin_grp = p_acc_in.add_mutually_exclusive_group()
    pin_grp.add_argument(
        "--pin-tiers",
        dest="pin_tiers",
        action="store_true",
        default=True,
        help="Pin discovered non-unknown tiers from accounts_state.json into accounts.json (default).",
    )
    pin_grp.add_argument(
        "--no-pin-tiers",
        dest="pin_tiers",
        action="store_false",
        help="Do not copy discovered tiers into accounts.json.",
    )
    p_acc_in.add_argument(
        "--auto-switch",
        choices=("on", "off"),
        default=None,
        help="Enable/disable automatic multi-account routing (defaults to 'on' during init).",
    )
    p_acc_in.add_argument(
        "--auto-authorize-folders",
        choices=("on", "off"),
        default=None,
        help="Enable/disable automatic NSOpenPanel folder authorization (default: off).",
    )
    p_acc_in.add_argument(
        "--quota-threshold",
        type=int,
        default=None,
        help="Quota threshold percentage (1..100, default 95).",
    )
    p_acc_in.add_argument(
        "--virtual-display",
        choices=VALID_VIRTUAL_DISPLAY_MODES,
        default=None,
        help="Cross-Space virtual display rescue mode in accounts.json (off, auto, persistent; default: off).",
    )
    p_acc_in.add_argument("--force", action="store_true", help="Force scan/re-pin even if tasks are active.")
    p_acc_in.add_argument("--json", action="store_true")

    p_acc_st = acc_sub.add_parser("set-tier", help="Set optional manual tier/priority override in ~/.config/gemini-app-delegate/accounts.json.")
    p_acc_st.add_argument("email", help="Account email.")
    p_acc_st.add_argument("tier", choices=VALID_USER_TIERS, help="Account subscription tier.")
    p_acc_st.add_argument("--priority", type=int, default=None, help="Optional tie-breaker priority integer (lower wins).")
    p_acc_st.add_argument("--json", action="store_true")

    p_acc_cf = acc_sub.add_parser("config", help="Inspect or update ~/.config/gemini-app-delegate/accounts.json routing policy.")
    p_acc_cf.add_argument("--quota-threshold", type=int, default=None, help="Quota threshold percentage (1..100, default 95).")
    p_acc_cf.add_argument("--auto-switch", choices=("on", "off"), default=None, help="Enable/disable default automatic account routing.")
    p_acc_cf.add_argument(
        "--auto-authorize-folders",
        choices=("on", "off"),
        default=None,
        help="Enable/disable default automatic NSOpenPanel folder authorization (default: off).",
    )
    p_acc_cf.add_argument(
        "--prefer-highest-tier",
        choices=("on", "off"),
        default=None,
        help="Enable/disable switching back to highest tier (e.g. Ultra) when Gemini.app is idle.",
    )
    p_acc_cf.add_argument(
        "--lazy-quota",
        choices=("on", "off"),
        default=None,
        help="Lazy Layer-1 quota check (default: on — avoids opening Settings -> Usage limits on normal dispatches).",
    )
    p_acc_cf.add_argument(
        "--virtual-display",
        choices=VALID_VIRTUAL_DISPLAY_MODES,
        default=None,
        help="Cross-Space virtual display rescue policy: off (default, zero screen flash), auto, or persistent.",
    )
    p_acc_cf.add_argument("--default-account", default=None, help="Optional default --account value (email, 'auto', or 'none').")
    p_acc_cf.add_argument("--json", action="store_true")

    p_disp = sub.add_parser(
        "display",
        help="Park Gemini.app on a persistent virtual display (`display on/off/status`) for zero-interruption Fullscreen Video work.",
    )
    p_disp.add_argument(
        "display_action",
        nargs="?",
        choices=("on", "off", "status", "_keepalive"),
        default="status",
        help="Virtual display action: 'on', 'off', or 'status' (default).",
    )
    p_disp.add_argument("--width", type=int, default=DEFAULT_AGENT_DISPLAY_WIDTH, help="Virtual display width in points (default: 1440).")
    p_disp.add_argument("--height", type=int, default=DEFAULT_AGENT_DISPLAY_HEIGHT, help="Virtual display height in points (default: 900).")
    p_disp.add_argument("--name", default=DEFAULT_AGENT_DISPLAY_NAME, help="Virtual display name (default: 'Gemini Agent Display').")
    p_disp.add_argument("--session", default=DEFAULT_AGENT_DISPLAY_SESSION, help=argparse.SUPPRESS)
    p_disp.add_argument("--interval", type=float, default=AGENT_DISPLAY_KEEPALIVE_INTERVAL_SEC, help=argparse.SUPPRESS)
    p_disp.add_argument("--no-keepalive", action="store_true", help="Do not spawn background 5-min TTL keepalive refresher on 'display on'.")
    p_disp.add_argument("--night-mode", action="store_true", help="Hold `caffeinate -d -i` (never `-u`) alongside 'display on' so idle display sleep won't lock the screen.")
    p_disp.add_argument("--dim", action="store_true", help="When combined with --night-mode, dim controllable displays to 0% and restore on 'display off'.")
    p_disp.add_argument("--json", action="store_true")

    p_night = sub.add_parser(
        "night",
        help="Overnight unattended guard (`night on/off/status`): holds `caffeinate -d -i` (never `-u`) and optional brightness dim/restore.",
    )
    p_night.add_argument(
        "night_action",
        nargs="?",
        choices=("on", "off", "status", "_wake_watch"),
        default="status",
        help="Night mode action: 'on', 'off', or 'status' (default).",
    )
    p_night.add_argument("--dim", action="store_true", help="Snapshot DisplayServices brightness and dim controllable displays to 0% on 'night on'.")
    wake_grp = p_night.add_mutually_exclusive_group()
    wake_grp.add_argument(
        "--wake-on-input",
        dest="wake_on_input",
        action="store_true",
        default=None,
        help="Auto-restore brightness and stop night mode when physical mouse/trackpad/keyboard input resumes (default ON with --dim).",
    )
    wake_grp.add_argument(
        "--no-wake-on-input",
        dest="wake_on_input",
        action="store_false",
        help="Disable automatic HID-input brightness restoration.",
    )
    p_night.add_argument("--grace-sec", type=float, default=NIGHT_WAKE_GRACE_SEC, help="Seconds before wake-on-input arms if idle stays >= 2s (default: 30).")
    p_night.add_argument("--token", default=None, help=argparse.SUPPRESS)
    p_night.add_argument("--poll-interval", type=float, default=NIGHT_WAKE_POLL_INTERVAL_SEC, help=argparse.SUPPRESS)
    p_night.add_argument("--json", action="store_true")

    p_wu = sub.add_parser(
        "wait-unlock",
        help="Silently wait until macOS `CGSSessionScreenIsLocked` becomes 0 (never wakes displays).",
    )
    p_wu.add_argument("--timeout", type=float, default=0.0, help="Max seconds to wait (0 = wait indefinitely).")
    p_wu.add_argument("--poll-interval", type=float, default=5.0, help="Polling interval in seconds (default: 5.0).")
    p_wu.add_argument("--ensure-night", action="store_true", help="Enable `night on` (`caffeinate -d -i`) immediately upon unlock.")
    p_wu.add_argument("--dim", action="store_true", help="With --ensure-night, also dim controllable displays to 0%.")
    p_wu.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="Dispatch a Task, Ask, or Deep Research job to Gemini.app in the background.")
    p_run.add_argument(
        "--mode",
        choices=VALID_MODES,
        default="task",
        help="Execution mode: task (default, Connected Folders), ask (chat + thinking), or deep-research.",
    )
    p_run.add_argument("--model", default=None, help="Optional model key/name (e.g. auto, helium, hydrogen, neon, carbon).")
    p_run.add_argument(
        "--thinking",
        choices=VALID_THINKING_LEVELS,
        default=None,
        help="Optional Thinking level (low, medium, high) — supported in --mode ask only.",
    )
    p_run.add_argument(
        "--account",
        default=None,
        help="Target account email or 'auto' for Ultra > Pro > Plus > Free priority routing & failover.",
    )
    p_run.add_argument(
        "--quota-threshold",
        type=int,
        default=DEFAULT_QUOTA_THRESHOLD,
        help="Usage percentage threshold (1..100, default: 95) for quota exhaustion & failover.",
    )
    p_run.add_argument(
        "--check-quota",
        action="store_true",
        default=False,
        help="Enforce pre-dispatch Usage Limits check & silent-downgrade guard even when --account is omitted.",
    )
    p_run.add_argument(
        "--force-switch",
        action="store_true",
        default=False,
        help="Allow switching accounts even when other sidebar conversations show 'in progress'.",
    )
    p_run.add_argument(
        "--no-failover",
        dest="failover",
        action="store_false",
        default=True,
        help="Disable automatic failover on quota exhaustion or missing folder auth; fail fast instead.",
    )
    p_run.add_argument(
        "--auto-authorize-folder",
        action="store_true",
        default=False,
        help="Automatically authorize missing Task Mode folder(s) via background NSOpenPanel instead of failing.",
    )
    p_run.add_argument(
        "--reuse-conversation",
        default=None,
        help=(
            "Reuse an idle existing conversation ID (or 'auto' for a verified idle same-workdir Task thread) "
            "after checking window title and mounted folder chip — avoids opening Connected Folders NSMenu."
        ),
    )
    p_run.add_argument(
        "--max-concurrent",
        type=int,
        default=None,
        help=(
            "Preflight limit on sidebar in-progress conversations before filling the composer "
            "(default: 15, or GEMINI_DELEGATE_MAX_CONCURRENT / accounts.json max_concurrent_tasks; 0 disables)."
        ),
    )
    p_run.add_argument(
        "--virtual-display",
        choices=VALID_VIRTUAL_DISPLAY_MODES,
        default=None,
        help=(
            "Cross-Space virtual display rescue policy when Gemini.app is on another Space and both "
            "async NSMenu read and idle thread reuse fail (off, auto, persistent; default from accounts.json or off)."
        ),
    )
    p_run.add_argument(
        "--no-auto-confirm",
        dest="auto_confirm",
        action="store_false",
        default=True,
        help="Do not auto-click 'Start research' on the Deep Research plan card.",
    )
    p_run.add_argument(
        "--plan-confirm-timeout",
        type=float,
        default=45.0,
        help="Seconds to poll for Deep Research plan confirmation after submit (default: 45.0).",
    )
    p_run.add_argument("--prompt", help="Task/query prompt text (use '-' to read stdin).")
    p_run.add_argument("--prompt-file", help="Path to a file containing the prompt.")
    p_run.add_argument(
        "--title",
        default=None,
        help="Optional short human-readable title for the Gemini.app conversation (auto-derived from workdir + prompt if omitted).",
    )
    p_run.add_argument("--workdir", help="Working directory (inside an authorized folder for task mode).")
    p_run.add_argument("--folder", action="append", default=[], help="Extra pre-authorized folder(s) to mount in task mode.")
    p_run.add_argument("--context-file", action="append", default=[], help="Reference file(s) to include or inline.")
    p_run.add_argument(
        "--skill",
        dest="skills",
        metavar="NAME",
        action="append",
        default=[],
        help=(
            "Repeatable skill name to package (`SKILL.md` + `references/*.md` from ~/.config/organon/skills/ "
            "or ~/.agents/skills/) into `<job_dir>/context/skills/<name>/` (pure .md, size & secret guarded)."
        ),
    )
    auto_ctx_grp = p_run.add_mutually_exclusive_group()
    auto_ctx_grp.add_argument(
        "--auto-context",
        dest="auto_context",
        action="store_true",
        default=True,
        help=(
            "Auto-package AMH recall/BOOTSTRAP, live `git status --short` + `peer-bus roster`, "
            "`skill://<name>` references, and stale-checked `_agent-context` mirror refresh into "
            "`<job_dir>/context/` before writing `task.md` (default: on)."
        ),
    )
    auto_ctx_grp.add_argument(
        "--no-auto-context",
        dest="auto_context",
        action="store_false",
        help="Disable automatic Layer 2A context packaging and `skill://` prompt scanning.",
    )
    p_run.add_argument("--result-file", help="Explicit output result.md path.")
    p_run.add_argument("--direct", action="store_true", help="Allow direct edits to project files inside workdir (task mode).")
    p_run.add_argument("--allow-home", action="store_true", help="Explicitly permit mounting '~' if needed.")
    p_run.add_argument("--caller", help="Calling agent/harness label (claude-code, codex, antigravity, cursor, etc.).")
    p_run.add_argument("--lang", choices=("auto", "en", "zh"), default="auto", help="Prompt template language.")
    p_run.add_argument(
        "--night-mode",
        action="store_true",
        default=False,
        help="Ensure managed `caffeinate -d -i` night guard is running (refuses with SCREEN_LOCKED if already locked; never runs `-u`).",
    )
    wait_grp = p_run.add_mutually_exclusive_group()
    wait_grp.add_argument("--wait", dest="wait", action="store_true", default=True, help="Wait for completion (default).")
    wait_grp.add_argument("--no-wait", dest="wait", action="store_false", help="Return immediately with job_id.")
    p_run.add_argument("--timeout", type=float, default=600.0, help="Wait timeout in seconds (default: 600).")
    p_run.add_argument("--poll-interval", type=float, default=5.0, help="Poll interval in seconds (default: 5).")
    p_run.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status", help="Inspect status of a delegated job.")
    p_st.add_argument("job_id")
    p_st.add_argument("--check-ui", action="store_true", help="Also peek Gemini.app sidebar text read-only.")
    p_st.add_argument("--json", action="store_true")

    p_wt = sub.add_parser("wait", help="Wait for a previously dispatched job to finish (exits 3 on needs_attention).")
    p_wt.add_argument("job_id")
    p_wt.add_argument("--timeout", type=float, default=600.0)
    p_wt.add_argument("--poll-interval", type=float, default=5.0)
    p_wt.add_argument("--json", action="store_true")

    p_rs = sub.add_parser(
        "respond",
        help="Respond to a paused 'needs_attention' prompt card (e.g. backup limit or approval) for a delegated job.",
    )
    p_rs.add_argument("job_id")
    p_rs.add_argument(
        "--action",
        choices=VALID_RESPOND_ACTIONS,
        default=None,
        help="Semantic action button to click (e.g. continue, stop, allow, always_allow, deny, cancel).",
    )
    p_rs.add_argument(
        "--button",
        default=None,
        help="Optional exact button label or AXIdentifier override (e.g. '继续', '停止', 'Continue').",
    )
    p_rs.add_argument("--wait", action="store_true", default=False, help="Resume waiting after responding.")
    p_rs.add_argument("--timeout", type=float, default=600.0, help="Wait timeout when --wait is passed (default: 600).")
    p_rs.add_argument("--poll-interval", type=float, default=5.0, help="Poll interval when --wait is passed (default: 5).")
    p_rs.add_argument("--json", action="store_true")

    p_rd = sub.add_parser("read", help="Read result.md of a completed job.")
    p_rd.add_argument("job_id")
    p_rd.add_argument("--json", action="store_true")

    p_jb = sub.add_parser("jobs", help="List recent delegated jobs across all harnesses.")
    p_jb.add_argument("--limit", type=int, default=20)
    p_jb.add_argument("--json", action="store_true")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.mcp:
        return run_mcp_server()

    if not args.cmd:
        parser.print_help()
        return 2

    cua = CuaClient()
    try:
        if args.cmd == "doctor":
            res = run_doctor(cua)
            _emit(res)
            return 0 if res.get("ok") else 1

        if args.cmd == "folders":
            if args.folders_action == "add":
                if not args.folder_path:
                    raise DelegateError(
                        "Provide a target directory path: gemini-app-delegate folders add <path>",
                        code="MISSING_FOLDER_PATH",
                    )
                res_add = add_authorized_folder(
                    cua,
                    args.folder_path,
                    allow_home=args.allow_home,
                    account=args.account,
                )
                _emit(res_add)
                return 0

            folders = read_authorized_folders(cua, force_refresh=args.refresh, account=args.account)
            out: Dict[str, Any] = {"folders": folders}
            if args.workdir:
                out["matched"] = resolve_authorized_folder(
                    expand_real_path(args.workdir),
                    folders,
                    allow_home=args.allow_home,
                )
            _emit(out)
            return 0

        if args.cmd == "models":
            _emit(read_available_models(cua, mode=args.mode))
            return 0

        if args.cmd == "display":
            cua_vd = CuaClient(binary=cua.binary, session=args.session or DEFAULT_AGENT_DISPLAY_SESSION)
            cua_vd._preserve_session = True
            if args.display_action == "_keepalive":
                return _run_virtual_display_keepalive_loop(
                    cua_vd,
                    session=args.session or DEFAULT_AGENT_DISPLAY_SESSION,
                    interval_sec=args.interval,
                )
            if args.display_action == "on":
                _emit(
                    enable_virtual_display(
                        cua_vd,
                        width=args.width,
                        height=args.height,
                        name=args.name,
                        session=args.session or DEFAULT_AGENT_DISPLAY_SESSION,
                        spawn_keepalive=not args.no_keepalive,
                        night_mode=args.night_mode,
                        dim=args.dim,
                    )
                )
                return 0
            if args.display_action == "off":
                _emit(disable_virtual_display(cua_vd, session=args.session or DEFAULT_AGENT_DISPLAY_SESSION))
                return 0
            _emit(inspect_virtual_display_status(cua_vd, session=args.session or DEFAULT_AGENT_DISPLAY_SESSION))
            return 0

        if args.cmd == "night":
            if args.night_action == "_wake_watch":
                return _run_night_wake_watch_loop(
                    token=str(args.token or ""),
                    grace_sec=args.grace_sec,
                    poll_interval=args.poll_interval,
                )
            if args.night_action == "on":
                _emit(
                    enable_night_mode(
                        dim=args.dim,
                        source="cli",
                        wake_on_input=args.wake_on_input,
                        grace_sec=args.grace_sec,
                    )
                )
                return 0
            if args.night_action == "off":
                _emit(disable_night_mode())
                return 0
            _emit(inspect_night_mode_status())
            return 0

        if args.cmd == "wait-unlock":
            _emit(
                wait_for_screen_unlock(
                    timeout_sec=args.timeout,
                    poll_interval=args.poll_interval,
                    ensure_night=args.ensure_night,
                    dim=args.dim,
                )
            )
            return 0

        if args.cmd == "accounts":
            acmd = args.accounts_cmd or "list"
            if acmd == "list":
                _emit(list_accounts(cua, force_refresh=getattr(args, "refresh", False)))
                return 0
            if acmd == "quota":
                _emit(inspect_account_quota(cua, force_refresh=args.refresh))
                return 0
            if acmd == "switch":
                _emit(switch_account(cua, args.email, force=args.force))
                return 0
            if acmd == "scan":
                _emit(scan_all_accounts(cua, force=args.force))
                return 0
            if acmd == "init":
                auto_sw_in = None if args.auto_switch is None else (args.auto_switch == "on")
                auto_auth_in = (
                    None if args.auto_authorize_folders is None else (args.auto_authorize_folders == "on")
                )
                _emit(
                    init_accounts_config(
                        cua,
                        scan=args.scan,
                        pin_tiers=args.pin_tiers,
                        auto_switch=auto_sw_in,
                        auto_authorize_folders=auto_auth_in,
                        quota_threshold=args.quota_threshold,
                        virtual_display_mode=args.virtual_display,
                        force=args.force,
                    )
                )
                return 0
            if acmd == "set-tier":
                _emit(set_account_tier_override(args.email, args.tier, priority=args.priority))
                return 0
            if acmd == "config":
                auto_sw = None if args.auto_switch is None else (args.auto_switch == "on")
                auto_auth = (
                    None if args.auto_authorize_folders is None else (args.auto_authorize_folders == "on")
                )
                pref_hi = None if args.prefer_highest_tier is None else (args.prefer_highest_tier == "on")
                lazy_q = None if args.lazy_quota is None else (args.lazy_quota == "on")
                _emit(
                    update_or_inspect_accounts_config(
                        quota_threshold=args.quota_threshold,
                        auto_switch=auto_sw,
                        auto_authorize_folders=auto_auth,
                        prefer_highest_tier=pref_hi,
                        lazy_quota_check=lazy_q,
                        default_account=args.default_account,
                        virtual_display_mode=args.virtual_display,
                    )
                )
                return 0

        if args.cmd == "run":
            prompt_text = ""
            if args.prompt_file:
                prompt_text = Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
            elif args.prompt == "-":
                prompt_text = sys.stdin.read()
            elif args.prompt:
                prompt_text = args.prompt
            else:
                raise DelegateError("Provide --prompt, --prompt-file, or --prompt - (stdin).", code="MISSING_PROMPT")

            validate_mode_options(
                mode=args.mode,
                direct_edit=args.direct,
                thinking=args.thinking,
                quota_threshold=args.quota_threshold,
                virtual_display=args.virtual_display,
            )

            workdir = expand_real_path(args.workdir) if args.workdir else None
            extras = [expand_real_path(f) for f in args.folder]
            res_file = expand_real_path(args.result_file) if args.result_file else None
            meta = dispatch_task(
                cua,
                prompt=prompt_text,
                workdir=workdir,
                extra_folders=extras,
                context_files=args.context_file,
                result_file=res_file,
                direct_edit=args.direct,
                allow_home=args.allow_home,
                caller=detect_caller(args.caller),
                lang=args.lang,
                mode=args.mode,
                model=args.model,
                thinking=args.thinking,
                auto_confirm=args.auto_confirm,
                plan_confirm_timeout=args.plan_confirm_timeout,
                account=args.account,
                quota_threshold=args.quota_threshold,
                check_quota=args.check_quota,
                force_switch=args.force_switch,
                failover=args.failover,
                auto_authorize_folder=args.auto_authorize_folder,
                title=args.title,
                reuse_conversation=args.reuse_conversation,
                max_concurrent=args.max_concurrent,
                virtual_display=args.virtual_display,
                auto_context=args.auto_context,
                skills=args.skills,
                night_mode=args.night_mode,
            )
            if not args.wait:
                _emit(meta)
                return 0
            final = wait_for_job(meta["job_id"], timeout_sec=args.timeout, poll_interval=args.poll_interval)
            _emit(final)
            if final["status"].startswith("completed"):
                return 0
            if final["status"] == "needs_attention":
                return EXIT_NEEDS_ATTENTION
            if args.mode == "deep-research" and not args.auto_confirm and final["status"] == "awaiting_plan_confirmation":
                return 0
            return 1

        if args.cmd == "status":
            _emit(inspect_job_status(args.job_id, check_ui=args.check_ui))
            return 0

        if args.cmd == "wait":
            final = wait_for_job(args.job_id, timeout_sec=args.timeout, poll_interval=args.poll_interval)
            _emit(final)
            if final["status"].startswith("completed"):
                return 0
            if final["status"] == "needs_attention":
                return EXIT_NEEDS_ATTENTION
            return 1

        if args.cmd == "respond":
            res_resp = respond_to_job(
                cua,
                args.job_id,
                action=args.action,
                button=args.button,
                wait=args.wait,
                timeout_sec=args.timeout,
                poll_interval=args.poll_interval,
            )
            _emit(res_resp)
            if args.wait:
                st = str(res_resp.get("status") or "")
                if st.startswith("completed") or st == "stopped":
                    return 0
                if st == "needs_attention":
                    return EXIT_NEEDS_ATTENTION
                return 1
            return 0

        if args.cmd == "read":
            res = read_job_result(args.job_id)
            _emit(res if args.json else res["content"])
            return 0

        if args.cmd == "jobs":
            _emit({"jobs": list_all_jobs(limit=args.limit)})
            return 0

    except native_ax.ScreenLockedError as exc:
        locked_err = _map_native_runtime_error(exc)
        err = {"ok": False, "code": locked_err.code, "error": str(locked_err), "details": locked_err.details}
        print(json.dumps(err, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    except DelegateError as exc:
        err = {"ok": False, "code": exc.code, "error": str(exc), "details": exc.details}
        print(json.dumps(err, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
