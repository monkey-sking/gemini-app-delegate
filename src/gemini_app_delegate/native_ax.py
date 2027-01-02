"""
Pure-Python stdlib (`ctypes`) macOS Accessibility fast path for Gemini.app.

Why this exists alongside `cua-driver`:
  - Gemini.app's Connected Folders button (`ConnectedFolderInputChip`), Attach button
    (`附加` / `Attach`, `⌘U`), and Account Switcher (`账号和设置` / `Account and settings`)
    pop up custom AppKit `NSMenu`s synchronously inside `NSEventTrackingRunLoopMode`.
  - Synchronous `AXUIElementPerformAction(AXPress)` therefore blocks until the
    AX messaging timeout expires (~3.5s) and returns `kAXErrorCannotComplete` (-25204),
    leaving the menu frozen on screen and prone to focus-loss dismissal.
  - Firing `AXPress(btn)` on a worker thread while the main thread immediately
    polls `AXMenu` (skipping heavy `AXOutline`/`AXMenuBar` subtrees) and calls
    `AXPress(target_menu_item)` closes the menu in ~70-100ms and unblocks the worker
    thread cleanly with `kAXErrorSuccess` (0) in ~0.33s — with zero external dependencies.
  - Model selection (`tab_stop_model_selector`) and Thinking level (`思考等级` / `Thinking level`)
    open SwiftUI/AppKit `AXPopover` trees inside the main window rather than `AXMenu`.
  - Live quota inspection (`Settings → 用量限额` / `Usage limits`) selects the `AXOutline`
    row via `AXSelected = kCFBooleanTrue` and parses percentages, reset timestamps, and credits.
  - Lossless `NSPasteboard` snapshot & restore via `ctypes` ObjC allows pressing
    `copy-button` (`复制回答` / `Copy response`) in Ask and Deep Research modes without
    clobbering the user's clipboard (preserving text, RTF, HTML, and binary image items).

When unavailable (non-macOS, caller process lacks Accessibility TCC, Gemini.app window
is on another macOS Space where `AXWindows` is empty, or `GEMINI_DELEGATE_DISABLE_NATIVE_AX=1`),
callers transparently fall back to the `cua-driver` backend.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

kCFStringEncodingUTF8 = 0x08000100
kAXErrorSuccess = 0
kAXErrorCannotComplete = -25204

# Subtrees that contain hundreds of unrelated items (chat history outline, top menu bar).
_SKIP_MENUBAR_ONLY = frozenset({"AXMenuBar", "AXExtrasMenuBar"})
_SKIP_ROLES = frozenset({"AXOutline", "AXMenuBar", "AXExtrasMenuBar"})
_GENERIC_PROJECT_NAMES = frozenset(
    {
        "dev",
        "desktop",
        "documents",
        "downloads",
        "tmp",
        "temp",
        "home",
        "users",
        "app",
        "apps",
        "src",
        "docs",
        "web",
        "projects",
        "work",
        "workspace",
        "gemini-handoff",
    }
)
_FOLDER_BTN_PLACEHOLDERS = ("文件夹", "Folders", "Connected folders", "Folder")

# Known localized / canonical UI constants for macOS Gemini.app
ASK_MODE_IDS_DEFAULT = ("chat-input-mode-ask",)
ASK_MODE_LABELS_DEFAULT = ("对话", "Ask", "Chat")
MODEL_SELECTOR_IDS = ("tab_stop_model_selector",)
THINKING_BTN_LABELS = ("思考等级", "Thinking level")
ATTACH_BTN_LABELS = ("附加", "Attach")
ATTACH_BTN_HELP_SUBSTRS = ("⌘U", "添加文件和工具", "Add files and tools")
MORE_TOOLS_LABELS = ("更多工具", "More tools")
DEEP_RESEARCH_MENU_TITLES = ("Deep Research", "深度研究")
REMOVE_TOOL_LABELS = ("移除工具", "Remove tool")
DEEP_RESEARCH_PLACEHOLDERS = ("你想研究什么？", "What do you want to research?")
START_RESEARCH_LABELS = ("开始研究", "Start research", "開始研究")
DEEP_RESEARCH_EDIT_PLAN_LABELS = (
    "修改方案",
    "修改计划",
    "修改計畫",
    "编辑计划",
    "編輯計劃",
    "編輯計畫",
    "Edit plan",
)
DEEP_RESEARCH_ESCAPE_HATCH_LABELS = (
    "不使用 Deep Research，再试一次",
    "不使用 Deep Research, 再试一次",
    "不使用 Deep Research 再試一次",
    "停用 Deep Research 後再試一次",
    "Try again without Deep Research",
)
_DEEP_RESEARCH_ESCAPE_HATCH_SUBSTRS = (
    "without deep research",
    "不使用 deep research",
    "停用 deep research",
)
COPY_RESPONSE_IDS = ("copy-button",)
COPY_RESPONSE_LABELS = ("复制回答", "Copy response")
ARTIFACT_OPEN_IDS = ("cua_artifact_open_button",)
ARTIFACT_OPEN_LABELS = ("打开", "Open")
ARTIFACT_OPEN_HELP_SUBSTRS = ("打开 Canvas", "Opens Canvas")
CLOSE_CANVAS_LABELS = ("关闭", "Close")
SIDEBAR_CONV_PREFIX = "sidebar.conversation."

# Multi-account, Usage Limits, Tier detection & Silent-Downgrade Guard constants (v0.3.0)
ACCOUNT_MENU_BTN_LABELS = ("账号和设置", "Account and settings")
SETTINGS_MENU_TITLES = ("设置", "Settings", "设置…", "Settings…")
ACCOUNT_MENU_NON_EMAIL_TITLES = (
    "添加账号",
    "Add account",
    "退出",
    "退出登录",
    "Log out",
    "Sign out",
)
SWITCH_CONFIRM_LABELS = (
    "Switch",
    "Switch account",
    "OK",
    "Restart",
    "切换",
    "切换账号",
    "确定",
    "重启",
)
SWITCH_LOADING_PHRASES = (
    "Switching account…",
    "Switching account...",
    "正在切换账号…",
    "正在切换账号...",
)
SETTINGS_SEARCH_FIELD_IDS = ("settings_search_field",)
SETTINGS_WINDOW_TITLES = frozenset(
    {
        "settings",
        "preferences",
        "general",
        "usage limits",
        "tasks",
        "connected folders",
        "permissions",
        "shortcuts",
        "privacy",
        "browser",
        "connectors",
        "models",
        "plan",
        "appearance",
        "notifications",
        "account",
        "personalization",
        "设置",
        "設定",
        "常规",
        "一般",
        "用量限额",
        "用量限制",
        "任务",
        "工作",
        "关联的文件夹",
        "連結的資料夾",
        "权限",
        "權限",
        "快捷键",
        "快速鍵",
        "隐私",
        "隱私權",
        "通知",
        "账号",
        "帳戶",
    }
)
USAGE_LIMITS_ROW_LABELS = ("用量限额", "Usage limits")
RELOAD_BTN_LABELS = ("重新加载", "Reload")

# Programmatic Connected Folder Authorization (`NSOpenPanel`, v0.4.0)
ADD_NEW_FOLDER_MENU_TITLES = (
    "添加新文件夹…",
    "添加新文件夹...",
    "Add new folder...",
    "Add new folder…",
)
OPEN_PANEL_WINDOW_ID = "open-panel"
OPEN_PANEL_WHERE_POPUP_ID = "where popup"
OPEN_PANEL_VIEW_OPTIONS_ID = "View Options"
OPEN_PANEL_LIST_VIEW_ID = "ListView"
OPEN_PANEL_OK_BTN_ID = "OKButton"
OPEN_PANEL_CANCEL_BTN_ID = "CancelButton"
OPEN_PANEL_OK_LABELS = ("选择文件夹", "Choose", "Open", "打开")
OPEN_PANEL_CANCEL_LABELS = ("取消", "Cancel")
OPEN_PANEL_LIST_VIEW_MENU_LABELS = ("列表", "作为列表", "List", "as List")

VALID_TIERS = ("ultra", "pro", "plus", "free", "unknown")

FREE_UPGRADE_BANNER_PHRASES = (
    "Upgrade to assign tasks",
    "升级即可为 Gemini 分配任务",
)

MODEL_QUOTA_PHRASES = (
    "已达到上限",
    "limit reached",
    "已达到用量限额",
    "usage limit reached",
    "用量限额重置时间",
    "usage limit resets",
    "limit resets",
    "upgrade to unlock",
    "升级即可解锁",
)

_MODEL_QUOTA_RESET_SUFFIX_RE = re.compile(
    r"(?:用量限额重置时间|usage\s+limit\s+resets(?:\s+(?:at|on|in))?|limit\s+resets(?:\s+(?:at|on|in))?).*$",
    re.IGNORECASE,
)

MODEL_ROLE_DESCRIPTION_MAP: Tuple[Tuple[Tuple[str, ...], Tuple[str, str]], ...] = (
    (
        (
            "代码和复杂工作",
            "coding & complex work",
            "coding and complex work",
        ),
        ("carbon", "Carbon"),
    ),
    (
        (
            "更深入的分析",
            "deeper analysis",
            "complex reasoning",
        ),
        ("neon", "Neon"),
    ),
    (
        (
            "日常帮助",
            "everyday help",
        ),
        ("helium", "Helium"),
    ),
)

_SYSTEM_DISPLAY_ASSERTION_DAEMONS = frozenset(
    {
        "powerd",
        "windowserver",
        "loginwindow",
        "corebrightnessd",
        "useractivityd",
        "sharingd",
        "caffeinate",
        "cua-driver",
        "cuadriver",
    }
)

_VIDEO_DISPLAY_ASSERTION_TYPES = frozenset(
    {
        "PreventUserIdleDisplaySleep",
        "NoDisplaySleepAssertion",
    }
)

COMPOSER_QUOTA_DIRECT_PHRASES = (
    "已达到上限",
    "limit reached",
    "已达到用量限额",
    "usage limit reached",
    "you’ve reached your",
    "you've reached your",
    "已达到您的",
)

COMPOSER_DESCRIPTIONS = (
    "问问 Gemini",
    "Ask Gemini",
    "分配任务",
    "Assign a task",
    "你想研究什么？",
    "What do you want to research?",
    "接下来做什么？",
    "What's next?",
    "What to do next?",
    "输入提示",
    "Enter a prompt",
)

DEEP_RESEARCH_PROGRESS_PHRASES = (
    "正在加载研究计划…",
    "正在加载研究计划...",
    "Loading research plan…",
    "Loading research plan...",
    "正在研究…",
    "正在研究...",
    "Researching…",
    "Researching...",
    "正在研究网站…",
    "正在研究网站...",
    "Researching websites…",
    "Researching websites...",
    "正在分析结果…",
    "正在分析结果...",
    "Analyzing results…",
    "Analyzing results...",
    "正在创建报告…",
    "正在创建报告...",
    "Creating your report…",
    "Creating your report...",
    "正在撰写报告…",
    "正在撰写报告...",
    "Writing your report…",
    "Writing your report...",
    "正在生成您的报告…",
    "正在生成您的报告...",
    "正在生成报告…",
    "正在生成报告...",
    "Generating your report…",
    "Generating your report...",
)

_DEEP_RESEARCH_PROGRESS_RE = re.compile(
    r"(?:正在加载研究计划(?:[….]*)?"
    r"|Loading\s+research\s+plan(?:[….]*)?"
    r"|正在研究(?:\s*\d+\s*个网站|\s*网站)?(?:[….]*)?"
    r"|Researching(?:\s+\d+\s+websites?|\s+websites?)?(?:[….]*)?"
    r"|正在分析结果(?:[….]*)?"
    r"|Analyzing\s+results(?:[….]*)?"
    r"|正在(?:创建|撰写|生成您的|生成)报告(?:[….]*)?"
    r"|(?:Creating|Writing|Generating)\s+your\s+report(?:[….]*)?)",
    re.IGNORECASE,
)

_DEEP_RESEARCH_PLAN_LOADING_RE = re.compile(
    r"(?:正在加载研究计划|Loading\s+research\s+plan)",
    re.IGNORECASE,
)


def match_deep_research_progress_phase(text: str) -> Optional[str]:
    """
    Match static or dynamic Deep Research progress copy (e.g. `'正在研究 214 个网站…'`,
    `'Researching 214 websites...'`, `'正在生成您的报告...'`, `'Generating your report...'`).
    """
    if not text:
        return None
    cleaned = text.strip()
    if not cleaned:
        return None
    m = _DEEP_RESEARCH_PROGRESS_RE.search(cleaned)
    if m:
        return m.group(0).strip()
    for phrase in DEEP_RESEARCH_PROGRESS_PHRASES:
        if phrase in cleaned:
            return phrase
    return None


IN_PROGRESS_SUFFIXES = ("，进行中", ", in progress", "进行中", "in progress")
READY_SUFFIXES = ("，准备就绪", ", ready", "，已有結果")
NEEDS_ATTENTION_SUFFIXES = (
    "，需要注意",
    ", needs attention",
    "，需要處理",
    "，需要处理",
    "，需要批准",
    "，等待批准",
    "，需要确认",
    "，需要操作",
    ", action needed",
    ", requires approval",
    ", waiting for approval",
    "需要注意",
    "needs attention",
    "需要處理",
    "需要处理",
    "需要批准",
    "等待批准",
    "需要确认",
    "需要操作",
    "action needed",
    "requires approval",
    "waiting for approval",
)

ATTENTION_POSITIVE_ACTIONS = frozenset({"continue", "allow", "always_allow", "approve", "confirm"})
ATTENTION_NEGATIVE_ACTIONS = frozenset({"stop", "deny", "cancel", "skip"})
ATTENTION_TERMINAL_ACTIONS = frozenset({"stop", "cancel"})

_ATTENTION_ACTION_LABEL_MAP: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("always_allow", ("始终允许", "一律允許", "always allow")),
    ("deny", ("不允许", "不允許", "拒绝", "拒絕", "don't allow", "don’t allow", "deny", "reject", "decline")),
    ("continue", ("继续执行", "繼續執行", "继续", "繼續", "continue", "proceed", "resume")),
    ("allow", ("允许", "允許", "allow")),
    ("approve", ("批准", "核准", "approve")),
    ("confirm", ("确认", "確認", "确定", "確定", "confirm")),
    ("stop", ("停止", "stop")),
    ("cancel", ("取消", "cancel")),
    ("skip", ("跳过", "略過", "skip")),
)

_NON_ATTENTION_BUTTON_IDS = frozenset(
    {
        "tab_stop_model_selector",
        "tab_stop_settings_sidebar_list",
        "sidebar_toggle",
        "sidebar_header_search",
        "mic_button",
        "more_button",
        "omnichatOverviewButton",
        "send_button",
        "stop_button",
        "copy-button",
        "cua_artifact_open_button",
        "canvas-entry-chip",
    }
)
_NON_ATTENTION_BUTTON_ID_PREFIXES = ("tab_stop_virtual_display_",)

_ATTENTION_BACKUP_PHRASES = (
    "backup can’t be completed",
    "backup can't be completed",
    "100,000-file backup limit",
    "without a backup",
    "backup failed",
    "connect a smaller folder",
    "manage alerts for failed backups",
    "无法完成备份",
    "無法完成備份",
    "备份失败",
    "備份失敗",
    "备份上限",
    "備份上限",
    "无法备份",
    "無法備份",
)

_ATTENTION_NETWORK_PHRASES = (
    "network access",
    "allow network",
    "网络访问",
    "網路存取",
    "访问网络",
)

_ATTENTION_COMMAND_PHRASES = (
    "run command",
    "execute command",
    "terminal command",
    "shell command",
    "运行命令",
    "执行命令",
    "執行命令",
)

_ATTENTION_PERMISSION_PHRASES = (
    "allow gemini",
    "needs permission",
    "requires permission",
    "gemini wants to",
    "wants to browse",
    "wants to download",
    "允许 gemini",
    "允許 gemini",
    "需要权限",
    "需要權限",
    "请求你批准",
    "请求你确认",
)


def text_has_in_progress(text: str) -> bool:
    low = (text or "").lower()
    return any(sfx.lower() in low for sfx in IN_PROGRESS_SUFFIXES)


def text_has_ready(text: str) -> bool:
    low = (text or "").lower()
    return any(sfx.lower() in low for sfx in READY_SUFFIXES)


def text_has_needs_attention(text: str) -> bool:
    low = (text or "").lower()
    return any(sfx.lower() in low for sfx in NEEDS_ATTENTION_SUFFIXES)


def _strip_tab_stop_prefix(identifier: str) -> str:
    raw = (identifier or "").strip()
    if raw.lower().startswith("tab_stop_"):
        return raw[len("tab_stop_") :].strip()
    return raw


def _is_non_attention_button_id(identifier: str) -> bool:
    eid = (identifier or "").strip()
    if not eid:
        return False
    if eid in _NON_ATTENTION_BUTTON_IDS or eid.startswith(SIDEBAR_CONV_PREFIX):
        return True
    eid_low = eid.lower()
    return any(eid_low.startswith(pfx) for pfx in _NON_ATTENTION_BUTTON_ID_PREFIXES)


def _is_start_research_button(label: str, identifier: str = "") -> bool:
    lbl_low = re.sub(r"\s+", " ", (label or "").strip()).lower()
    id_tail_low = re.sub(r"\s+", " ", _strip_tab_stop_prefix(identifier)).lower()
    for sr in START_RESEARCH_LABELS:
        sr_low = sr.lower()
        if lbl_low == sr_low or id_tail_low == sr_low:
            return True
    return False


def _is_deep_research_plan_button(label: str, identifier: str = "") -> bool:
    if _is_start_research_button(label, identifier):
        return True
    lbl_low = re.sub(r"\s+", " ", (label or "").strip()).lower()
    id_tail_low = re.sub(r"\s+", " ", _strip_tab_stop_prefix(identifier)).lower()
    candidates = [c for c in (lbl_low, id_tail_low) if c]
    if not candidates:
        return False
    exact_labels = DEEP_RESEARCH_EDIT_PLAN_LABELS + DEEP_RESEARCH_ESCAPE_HATCH_LABELS
    for cand in candidates:
        for lbl in exact_labels:
            if cand == lbl.lower():
                return True
        if any(sub in cand for sub in _DEEP_RESEARCH_ESCAPE_HATCH_SUBSTRS):
            return True
    return False


def classify_attention_button(label: str, identifier: str = "") -> Optional[str]:
    """Map an inline confirmation/approval button's label/AXIdentifier to a canonical action name."""
    eid = (identifier or "").strip()
    if _is_non_attention_button_id(eid):
        return None
    if _is_deep_research_plan_button(label, eid):
        return None
    lbl_norm = re.sub(r"\s+", " ", (label or "").strip()).lower()
    id_tail = re.sub(r"\s+", " ", _strip_tab_stop_prefix(eid)).lower()
    candidates = [c for c in (lbl_norm, id_tail) if c]
    if not candidates:
        return None
    for action_name, phrases in _ATTENTION_ACTION_LABEL_MAP:
        for cand in candidates:
            for p in phrases:
                pl = p.lower()
                if cand == pl or cand.startswith(pl + " ") or cand.startswith(pl + "（") or cand.startswith(pl + "("):
                    return action_name
    return None


def is_attention_action_button(
    label: str,
    identifier: str = "",
    *,
    allow_non_tab_stop: bool = False,
) -> bool:
    eid = (identifier or "").strip()
    if _is_non_attention_button_id(eid):
        return False
    if _is_deep_research_plan_button(label, eid):
        return False
    if eid.lower().startswith("tab_stop_"):
        return bool((label or _strip_tab_stop_prefix(eid)).strip())
    if allow_non_tab_stop:
        return classify_attention_button(label, eid) is not None
    return False


def parse_attention_prompt_snapshot(
    buttons: Sequence[Dict[str, Any]],
    texts: Sequence[Dict[str, Any]] = (),
    links: Sequence[Dict[str, Any]] = (),
    *,
    sidebar_row: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Parse inline Gemini.app approval / attention card elements (shared by native AX and CUA fallback)
    into a structured `attention_prompt` dict, or return `None` when no blocking prompt is active.
    """
    sb_desc = str(sidebar_row.get("description") or "").strip() if sidebar_row else ""
    sb_needs_att = bool(sidebar_row and (sidebar_row.get("needs_attention") or text_has_needs_attention(sb_desc)))

    parsed_buttons: List[Dict[str, Any]] = []
    seen_btn_keys: set[Tuple[str, str]] = set()
    has_tab_stop_btn = False
    for raw_b in buttons or ():
        if raw_b.get("enabled") is False:
            continue
        eid = str(raw_b.get("identifier") or raw_b.get("id") or "").strip()
        lbl = str(raw_b.get("label") or raw_b.get("description") or raw_b.get("title") or "").strip()
        if not lbl and eid.lower().startswith("tab_stop_"):
            lbl = _strip_tab_stop_prefix(eid)
        if not is_attention_action_button(lbl, eid, allow_non_tab_stop=sb_needs_att):
            continue
        act = classify_attention_button(lbl, eid)
        if eid.lower().startswith("tab_stop_"):
            has_tab_stop_btn = True
        elif act is None:
            continue
        key = (eid.lower(), lbl.lower())
        if key in seen_btn_keys:
            continue
        seen_btn_keys.add(key)
        entry: Dict[str, Any] = {
            "action": act or "custom",
            "label": lbl,
            "identifier": eid,
            "enabled": True,
        }
        if raw_b.get("element_token"):
            entry["element_token"] = raw_b["element_token"]
        parsed_buttons.append(entry)

    # Extract card title, message, and settings links
    settings_url: Optional[str] = None
    for lk in links or ():
        lid = str(lk.get("identifier") or lk.get("id") or "").strip()
        if lid.startswith("gemini://"):
            settings_url = lid
            break

    title_candidates: List[str] = []
    body_candidates: List[str] = []
    for t_item in texts or ():
        role = str(t_item.get("role") or "")
        val = str(t_item.get("value") or t_item.get("val") or "").strip()
        desc = str(t_item.get("description") or t_item.get("desc") or "").strip()
        if role == "AXGroup" and desc:
            if desc not in title_candidates:
                title_candidates.append(desc)
        elif val:
            if val not in body_candidates:
                body_candidates.append(val)
        elif desc:
            if desc not in body_candidates:
                body_candidates.append(desc)

    combined_low = "\n".join(title_candidates + body_candidates + ([settings_url] if settings_url else [])).lower()
    has_known_card_signal = bool(
        settings_url == "gemini://settings/tasks"
        or any(p in combined_low for p in _ATTENTION_BACKUP_PHRASES)
        or any(p in combined_low for p in _ATTENTION_NETWORK_PHRASES)
        or any(p in combined_low for p in _ATTENTION_COMMAND_PHRASES)
        or any(p in combined_low for p in _ATTENTION_PERMISSION_PHRASES)
    )

    actions_present = [str(b["action"]) for b in parsed_buttons if b.get("action") and b["action"] != "custom"]
    has_pos_and_neg = bool(
        any(a in ATTENTION_POSITIVE_ACTIONS for a in actions_present)
        and any(a in ATTENTION_NEGATIVE_ACTIONS for a in actions_present)
    )

    # Guard against false positives on normal idle threads (e.g., Deep Research plan cards,
    # virtual display overlays, or inline action chips whose SwiftUI focus wrappers also use
    # `tab_stop_*` identifiers):
    # Require sidebar `needs_attention`, OR enabled `tab_stop_*` action button(s) backed by a
    # recognized semantic attention action (`continue`/`stop`/`allow`/`deny`/...) or a known
    # attention card signal, OR paired positive+negative buttons with a known card signal.
    inline_active = bool(
        (has_tab_stop_btn and (bool(actions_present) or has_known_card_signal))
        or (has_pos_and_neg and has_known_card_signal)
        or (sb_needs_att and bool(parsed_buttons))
    )

    if not inline_active and not sb_needs_att:
        return None

    kind = "action_required"
    if settings_url == "gemini://settings/tasks" or any(p in combined_low for p in _ATTENTION_BACKUP_PHRASES):
        kind = "backup_limit"
    elif any(p in combined_low for p in _ATTENTION_NETWORK_PHRASES):
        kind = "network_access"
    elif any(p in combined_low for p in _ATTENTION_COMMAND_PHRASES):
        kind = "command_approval"
    elif any(p in combined_low for p in _ATTENTION_PERMISSION_PHRASES):
        kind = "permission_approval"

    title = title_candidates[0] if title_candidates else ""
    if not title and body_candidates:
        first_line = body_candidates[0].splitlines()[0].strip()
        if len(first_line) <= 120:
            title = first_line
    if not title:
        title = "Backup can’t be completed" if kind == "backup_limit" else "Needs attention"

    # Prefer substantive body lines over repetitive footer lines like "Manage alerts for failed backups in Settings"
    cleaned_bodies: List[str] = []
    for b in body_candidates:
        if b == title:
            continue
        if b not in cleaned_bodies:
            cleaned_bodies.append(b)
    message = "\n\n".join(cleaned_bodies[:3]).strip()
    if not message and sb_desc:
        message = sb_desc

    dedup_actions: List[str] = []
    for b in parsed_buttons:
        act = str(b.get("action") or "")
        if act and act != "custom" and act not in dedup_actions:
            dedup_actions.append(act)

    out: Dict[str, Any] = {
        "kind": kind,
        "title": title,
        "message": message,
        "buttons": parsed_buttons,
        "available_actions": dedup_actions,
        "sidebar_needs_attention": sb_needs_att,
        "source": "inline_card" if inline_active else "sidebar_badge",
    }
    if settings_url:
        out["settings_url"] = settings_url
    return out


def match_attention_button(
    buttons: Sequence[Dict[str, Any]],
    *,
    action: Optional[str] = None,
    button: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Select the target enabled button dict matching `button` label/id or semantic `action`."""
    enabled_btns = [b for b in (buttons or ()) if b.get("enabled") is not False]
    if not enabled_btns:
        return None
    if button is not None and str(button).strip():
        want = str(button).strip().lower()
        for b in enabled_btns:
            lbl = str(b.get("label") or "").strip().lower()
            eid = str(b.get("identifier") or "").strip().lower()
            tail = _strip_tab_stop_prefix(eid).lower()
            if want in (lbl, eid, tail):
                return b
        for b in enabled_btns:
            lbl = str(b.get("label") or "").strip().lower()
            if want and want in lbl:
                return b
        return None

    if action is not None and str(action).strip():
        want_act = str(action).strip().lower().replace("-", "_")
        for b in enabled_btns:
            if str(b.get("action") or "").lower() == want_act:
                return b
        # Convenience synonyms: approve/confirm/allow <-> continue when only one positive button exists
        if want_act in ATTENTION_POSITIVE_ACTIONS:
            pos = [b for b in enabled_btns if str(b.get("action") or "") in ATTENTION_POSITIVE_ACTIONS]
            if len(pos) == 1:
                return pos[0]
        if want_act in ATTENTION_NEGATIVE_ACTIONS:
            neg = [b for b in enabled_btns if str(b.get("action") or "") in ATTENTION_NEGATIVE_ACTIONS]
            if len(neg) == 1:
                return neg[0]
    return None

KNOWN_PERIODIC_MODELS = (
    "helium",
    "hydrogen",
    "neon",
    "carbon",
    "argon",
    "krypton",
    "xenon",
    "radon",
    "lithium",
    "beryllium",
    "boron",
    "nitrogen",
    "oxygen",
    "fluorine",
)

THINKING_PREFIX_MAP: Dict[str, Tuple[str, ...]] = {
    "low": ("低", "low"),
    "medium": ("中", "medium"),
    "high": ("高", "high"),
}

_TOKEN_SPLIT_RE = re.compile(r"[\s,，、/·\-():：]+")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_OCR_ULTRA_RE = re.compile(r"\bultra\b", re.IGNORECASE)
_OCR_PRO_RE = re.compile(r"\bpro\b", re.IGNORECASE)
_OCR_PLUS_RE = re.compile(r"\bplus\b", re.IGNORECASE)

_ZH_USED_PCT_RE = re.compile(r"已使用\s*(\d{1,3})\s*%")
_EN_USED_PCT_RE = re.compile(r"(\d{1,3})\s*%\s*used", re.IGNORECASE)
_ZH_CREDITS_RE = re.compile(r"剩余点数[：:]\s*(\d+)")
_EN_CREDITS_RE = re.compile(r"(\d+)\s*credits?\s*remaining", re.IGNORECASE)
_ZH_RESET_PREFIX_RE = re.compile(r"^重置时间[：:]\s*(.+)$")
_EN_RESET_PREFIX_RE = re.compile(r"^Resets(?:\s+at)?\s+(.+)$", re.IGNORECASE)

_EN_MONTHS: Dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_VISION_OCR_SWIFT_SCRIPT = r"""
import Foundation
import Vision
import ImageIO
import CoreGraphics

guard CommandLine.arguments.count > 1 else { exit(0) }
let url = URL(fileURLWithPath: CommandLine.arguments[1])
guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
      let cgImg = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
    exit(0)
}
let w = Double(cgImg.width)
let h = Double(cgImg.height)
// CGImage cropping uses top-left origin: bottom-left sidebar footer is x: 0..40%, y: 86%..100%
let cropRect = CGRect(
    x: 0,
    y: floor(h * 0.86),
    width: max(1.0, ceil(w * 0.42)),
    height: max(1.0, ceil(h * 0.14))
)
guard let cropped = cgImg.cropping(to: cropRect) else { exit(0) }

let req = VNRecognizeTextRequest()
req.recognitionLevel = .accurate
req.usesLanguageCorrection = false
let handler = VNImageRequestHandler(cgImage: cropped, options: [:])
do {
    try handler.perform([req])
    let lines = (req.results ?? []).compactMap { $0.topCandidates(1).first?.string }
    print(lines.joined(separator: " | "))
} catch {
    exit(0)
}
"""


class NativeAXUnavailable(RuntimeError):
    """Raised when the native macOS Accessibility fast path cannot operate on this target."""


class ScreenLockedError(RuntimeError):
    """Raised when macOS reports a locked screen (`CGSSessionScreenIsLocked == 1`)."""


# ---------------------------------------------------------------------------
# Pure-stdlib macOS screen-lock & DisplayServices brightness helpers
# ---------------------------------------------------------------------------

_SESSION_LIBS_LOCK = threading.Lock()
_SESSION_LIBS: Optional[Dict[str, Any]] = None
_DISPLAY_LIBS_LOCK = threading.Lock()
_DISPLAY_LIBS: Optional[Dict[str, Any]] = None


def _get_session_libs() -> Optional[Dict[str, Any]]:
    """Lazy-load CoreGraphics + CoreFoundation bindings independent of AX trust."""
    if sys.platform != "darwin":
        return None
    global _SESSION_LIBS
    with _SESSION_LIBS_LOCK:
        if _SESSION_LIBS is not None:
            return _SESSION_LIBS or None
        try:
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            cg.CGSessionCopyCurrentDictionary.argtypes = []
            cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p

            cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
            cf.CFStringCreateWithCString.restype = ctypes.c_void_p
            cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            cf.CFDictionaryGetValue.restype = ctypes.c_void_p
            cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
            cf.CFGetTypeID.restype = ctypes.c_ulong
            cf.CFBooleanGetTypeID.argtypes = []
            cf.CFBooleanGetTypeID.restype = ctypes.c_ulong
            cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
            cf.CFBooleanGetValue.restype = ctypes.c_bool
            cf.CFNumberGetTypeID.argtypes = []
            cf.CFNumberGetTypeID.restype = ctypes.c_ulong
            cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            cf.CFNumberGetValue.restype = ctypes.c_bool
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            cf.CFRelease.restype = None

            _SESSION_LIBS = {
                "cg": cg,
                "cf": cf,
                "bool_tid": cf.CFBooleanGetTypeID(),
                "num_tid": cf.CFNumberGetTypeID(),
            }
            return _SESSION_LIBS
        except Exception:
            _SESSION_LIBS = {}
            return None


def _cf_dict_read_scalar(libs: Dict[str, Any], cf_dict: int, key_bytes: bytes) -> Optional[Union[bool, float]]:
    cf = libs["cf"]
    key_ref = cf.CFStringCreateWithCString(None, key_bytes, kCFStringEncodingUTF8)
    if not key_ref:
        return None
    try:
        val_ref = cf.CFDictionaryGetValue(cf_dict, key_ref)
        if not val_ref:
            return None
        tid = cf.CFGetTypeID(val_ref)
        if tid == libs["bool_tid"]:
            return bool(cf.CFBooleanGetValue(val_ref))
        if tid == libs["num_tid"]:
            num_d = ctypes.c_double(0.0)
            # kCFNumberFloat64Type = 6
            if cf.CFNumberGetValue(val_ref, 6, ctypes.byref(num_d)):
                return float(num_d.value)
        return None
    finally:
        cf.CFRelease(key_ref)


def get_screen_lock_state() -> Dict[str, Any]:
    """
    Query macOS WindowServer lock state via `CGSessionCopyCurrentDictionary()` (pure ctypes,
    zero Accessibility trust required, zero focus steal, never wakes displays).
    """
    empty: Dict[str, Any] = {
        "supported": sys.platform == "darwin",
        "locked": False,
        "locked_at_ts": None,
        "locked_at_iso": None,
        "secure_input_pid": None,
    }
    libs = _get_session_libs()
    if not libs:
        empty["supported"] = False
        return empty
    cf = libs["cf"]
    cg = libs["cg"]
    sess = 0
    try:
        sess = int(cg.CGSessionCopyCurrentDictionary() or 0)
        if not sess:
            return empty
        raw_locked = _cf_dict_read_scalar(libs, sess, b"CGSSessionScreenIsLocked")
        locked = bool(raw_locked) if raw_locked is not None else False
        raw_time = _cf_dict_read_scalar(libs, sess, b"CGSSessionScreenLockedTime")
        locked_ts: Optional[float] = None
        locked_iso: Optional[str] = None
        if isinstance(raw_time, (int, float)) and raw_time > 0:
            locked_ts = float(raw_time)
            try:
                locked_iso = datetime.fromtimestamp(locked_ts).astimezone().isoformat(timespec="seconds")
            except Exception:
                locked_iso = None
        raw_sec_pid = _cf_dict_read_scalar(libs, sess, b"kCGSSessionSecureInputPID")
        sec_pid = int(raw_sec_pid) if isinstance(raw_sec_pid, (int, float)) and raw_sec_pid > 0 else None
        return {
            "supported": True,
            "locked": locked,
            "locked_at_ts": locked_ts,
            "locked_at_iso": locked_iso,
            "secure_input_pid": sec_pid,
        }
    except Exception:
        return empty
    finally:
        if sess:
            try:
                cf.CFRelease(sess)
            except Exception:
                pass


def is_screen_locked() -> bool:
    """Return True iff macOS currently reports `CGSSessionScreenIsLocked == 1`."""
    return bool(get_screen_lock_state().get("locked"))


def _get_display_libs() -> Optional[Dict[str, Any]]:
    """Lazy-load CoreGraphics + DisplayServices brightness bindings (pure ctypes, optional)."""
    if sys.platform != "darwin":
        return None
    global _DISPLAY_LIBS
    with _DISPLAY_LIBS_LOCK:
        if _DISPLAY_LIBS is not None:
            return _DISPLAY_LIBS or None
        try:
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cg.CGGetOnlineDisplayList.argtypes = [
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
            ]
            cg.CGGetOnlineDisplayList.restype = ctypes.c_int32
            cg.CGDisplayIsBuiltin.argtypes = [ctypes.c_uint32]
            cg.CGDisplayIsBuiltin.restype = ctypes.c_uint32
            cg.CGDisplayIsMain.argtypes = [ctypes.c_uint32]
            cg.CGDisplayIsMain.restype = ctypes.c_uint32
            cg.CGDisplayIsAsleep.argtypes = [ctypes.c_uint32]
            cg.CGDisplayIsAsleep.restype = ctypes.c_uint32

            ds = None
            try:
                ds_lib = ctypes.CDLL(
                    "/System/Library/PrivateFrameworks/DisplayServices.framework/DisplayServices"
                )
                ds_lib.DisplayServicesCanChangeBrightness.argtypes = [ctypes.c_uint32]
                ds_lib.DisplayServicesCanChangeBrightness.restype = ctypes.c_bool
                ds_lib.DisplayServicesGetBrightness.argtypes = [
                    ctypes.c_uint32,
                    ctypes.POINTER(ctypes.c_float),
                ]
                ds_lib.DisplayServicesGetBrightness.restype = ctypes.c_int32
                ds_lib.DisplayServicesSetBrightness.argtypes = [ctypes.c_uint32, ctypes.c_float]
                ds_lib.DisplayServicesSetBrightness.restype = ctypes.c_int32
                ds = ds_lib
            except Exception:
                ds = None

            _DISPLAY_LIBS = {"cg": cg, "ds": ds}
            return _DISPLAY_LIBS
        except Exception:
            _DISPLAY_LIBS = {}
            return None


def get_display_brightness_states() -> List[Dict[str, Any]]:
    """Read online macOS displays and their DisplayServices brightness (read-only, never wakes screens)."""
    libs = _get_display_libs()
    if not libs:
        return []
    cg = libs["cg"]
    ds = libs["ds"]
    max_displays = 16
    ids = (ctypes.c_uint32 * max_displays)()
    cnt = ctypes.c_uint32(0)
    if cg.CGGetOnlineDisplayList(max_displays, ids, ctypes.byref(cnt)) != 0:
        return []
    out: List[Dict[str, Any]] = []
    for i in range(min(int(cnt.value), max_displays)):
        did = int(ids[i])
        can_change = False
        brightness: Optional[float] = None
        if ds is not None:
            try:
                can_change = bool(ds.DisplayServicesCanChangeBrightness(did))
                if can_change:
                    val = ctypes.c_float(-1.0)
                    if ds.DisplayServicesGetBrightness(did, ctypes.byref(val)) == 0 and 0.0 <= val.value <= 1.0:
                        brightness = round(float(val.value), 4)
            except Exception:
                can_change = False
                brightness = None
        out.append(
            {
                "display_id": did,
                "builtin": bool(cg.CGDisplayIsBuiltin(did)),
                "main": bool(cg.CGDisplayIsMain(did)),
                "asleep": bool(cg.CGDisplayIsAsleep(did)),
                "can_change_brightness": can_change,
                "brightness": brightness,
            }
        )
    return out


def set_display_brightness(display_id: int, level: float) -> bool:
    """Set brightness in [0.0, 1.0] for `display_id` via DisplayServices (returns False if unsupported)."""
    libs = _get_display_libs()
    if not libs or libs["ds"] is None:
        return False
    ds = libs["ds"]
    clamped = max(0.0, min(1.0, float(level)))
    try:
        if not bool(ds.DisplayServicesCanChangeBrightness(int(display_id))):
            return False
        return int(ds.DisplayServicesSetBrightness(int(display_id), ctypes.c_float(clamped))) == 0
    except Exception:
        return False


class _RetryableMenuError(RuntimeError):
    """Internal marker for transient menu-click failures that are safe to retry."""


# ---------------------------------------------------------------------------
# Pure model / thinking / quota / tier parsing helpers (shared by Native AX & CUA)
# ---------------------------------------------------------------------------


def is_valid_account_email(text: str) -> bool:
    s = (text or "").strip()
    if not s or "@" not in s:
        return False
    if any(skip.lower() == s.lower() for skip in ACCOUNT_MENU_NON_EMAIL_TITLES):
        return False
    first_line = s.splitlines()[0].strip()
    return bool(_EMAIL_RE.match(first_line))


def extract_email_from_menu_title(text: str) -> Optional[str]:
    s = (text or "").strip()
    if not s:
        return None
    for line in s.splitlines():
        cand = line.strip()
        if is_valid_account_email(cand):
            return cand.lower()
    return None


def is_thinking_level_label(label: str) -> bool:
    s = (label or "").strip()
    if not s:
        return False
    low = s.lower()
    return s in THINKING_BTN_LABELS or low == "thinking level" or s.startswith("思考等级")


def normalize_thinking_value(raw: str) -> Optional[str]:
    s = (raw or "").strip()
    if not s:
        return None
    low = s.lower()
    for canonical, prefixes in THINKING_PREFIX_MAP.items():
        for pref in prefixes:
            if low == pref or low.startswith(pref + "、") or low.startswith(pref + ",") or low.startswith(pref + " "):
                return canonical
            if len(pref) == 1 and s.startswith(pref):
                return canonical
    return None


def match_thinking_option(label: str, requested: str) -> bool:
    want = (requested or "").strip().lower()
    if want not in THINKING_PREFIX_MAP:
        return False
    return normalize_thinking_value(label) == want


def is_model_quota_reached(
    label: str,
    value: str = "",
    help_text: str = "",
    *,
    enabled: bool = True,
) -> bool:
    """
    Return True when a model button in `tab_stop_model_selector` indicates quota exhaustion
    or plan lock (`enabled=False` or contains localized limit/upsell text).
    """
    if not enabled:
        return True
    combined = f"{label or ''} {value or ''} {help_text or ''}".lower()
    return any(phrase.lower() in combined for phrase in MODEL_QUOTA_PHRASES)


def _strip_quota_phrases_for_key_extraction(raw: str) -> str:
    cleaned = _MODEL_QUOTA_RESET_SUFFIX_RE.sub(" ", raw or "")
    for phrase in (
        "已达到用量限额",
        "已达到上限",
        "升级即可解锁",
        "Usage limit reached",
        "usage limit reached",
        "Limit reached",
        "limit reached",
        "Upgrade to unlock",
        "upgrade to unlock",
    ):
        cleaned = re.sub(re.escape(phrase), " ", cleaned, flags=re.IGNORECASE)
    return cleaned.strip(" \t\r\n,，、;；:：-·")


def _infer_model_from_role_description(text: str) -> Optional[Tuple[str, str]]:
    low = re.sub(r"\s+", " ", (text or "").strip().lower())
    if not low:
        return None
    for phrases, canonical in MODEL_ROLE_DESCRIPTION_MAP:
        for p in phrases:
            if p.lower() in low:
                return canonical
    return None


def extract_model_key_and_name(label: str) -> Tuple[str, str]:
    """
    Extract normalized `(key, display_name)` from a model button's `AXDescription` / `AXTitle`.
    Handles trailing quota suffixes and reset-timestamp replacements cleanly (e.g.
    `"代码和复杂工作、Carbon，已达到上限"` or `"代码和复杂工作、用量限额重置时间：12月28日 20:06"`
    -> `("carbon", "Carbon")`).
    """
    orig = (label or "").strip()
    raw = _strip_quota_phrases_for_key_extraction(orig)
    if not raw:
        inferred_empty = _infer_model_from_role_description(orig)
        return inferred_empty if inferred_empty is not None else ("", "")
    tokens = [t for t in _TOKEN_SPLIT_RE.split(raw) if t]
    if not tokens:
        inferred_tok = _infer_model_from_role_description(raw)
        return inferred_tok if inferred_tok is not None else ("", "")
    low_tokens = [t.lower() for t in tokens]

    if "auto" in low_tokens or any(t == "自动" or t.startswith("自动") for t in tokens):
        return "auto", "Auto"

    for known in KNOWN_PERIODIC_MODELS:
        if known in low_tokens:
            return known, known.capitalize()

    inferred = _infer_model_from_role_description(raw)
    if inferred is not None:
        return inferred

    for tok, ltok in zip(reversed(tokens), reversed(low_tokens)):
        if re.fullmatch(r"[a-zA-Z][a-zA-Z0-9._-]*", tok):
            return ltok, tok

    for tok, ltok in zip(reversed(tokens), reversed(low_tokens)):
        if not tok.isdigit():
            return ltok, tok

    return "", ""


def _looks_like_disabled_model_row(label: str, key: str) -> bool:
    """Keep disabled popover buttons iff they clearly correspond to a model row (not a decorative separator)."""
    if not label or not key:
        return False
    low = label.lower()
    if key == "auto" or key in KNOWN_PERIODIC_MODELS:
        return True
    if _infer_model_from_role_description(label) is not None:
        return True
    if any(p.lower() in low for p in MODEL_QUOTA_PHRASES):
        return True
    if "、" in label or "," in label:
        return True
    return False


def parse_model_popover_snapshot(
    raw_buttons: Sequence[Dict[str, Any]],
    *,
    trigger_description: str = "",
) -> Dict[str, Any]:
    """
    Parse raw button records (`{"label": ..., "value": ..., "selected": ..., "enabled": ..., ...}`)
    from the opened `tab_stop_model_selector` `AXPopover`.
    Annotates each model with `"enabled": bool` and `"quota_reached": bool` (keeping disabled
    or quota-reached model rows visible so callers can block silent weak-model downgrades).
    """
    models: List[Dict[str, Any]] = []
    selected_key: Optional[str] = None
    thinking_supported = False
    thinking_raw_value = ""
    thinking_level: Optional[str] = None
    thinking_button: Optional[Dict[str, Any]] = None

    for btn in raw_buttons:
        label = str(btn.get("label") or btn.get("description") or btn.get("title") or "").strip()
        if not label:
            continue
        is_enabled = btn.get("enabled") is not False
        if is_thinking_level_label(label):
            if not is_enabled:
                continue
            thinking_supported = True
            thinking_raw_value = str(btn.get("value") or "").strip()
            thinking_level = normalize_thinking_value(thinking_raw_value)
            thinking_button = btn
            continue
        key, name = extract_model_key_and_name(label)
        if not key:
            continue
        if not is_enabled and not _looks_like_disabled_model_row(label, key):
            continue
        val = str(btn.get("value") or "").strip()
        hlp = str(btn.get("help") or "").strip()
        quota_hit = is_model_quota_reached(label, val, hlp, enabled=is_enabled)
        is_sel = bool(btn.get("selected"))
        entry: Dict[str, Any] = {
            "key": key,
            "name": name,
            "label": label,
            "selected": is_sel,
            "enabled": is_enabled,
            "quota_reached": quota_hit,
        }
        if "_ref" in btn:
            entry["_ref"] = btn["_ref"]
        if "element_token" in btn:
            entry["element_token"] = btn["element_token"]
        models.append(entry)
        if is_sel:
            selected_key = key

    # Fallback: infer selected model from trigger description (e.g. "Carbon，选择模型" or "Carbon 高，选择模型")
    if selected_key is None and trigger_description:
        trig_low = trigger_description.lower()
        for m in models:
            if m["key"] in trig_low or m["name"].lower() in trig_low:
                m["selected"] = True
                selected_key = m["key"]
                break
            if m["key"] == "auto" and ("自动" in trigger_description or "auto" in trig_low):
                m["selected"] = True
                selected_key = "auto"
                break

    res: Dict[str, Any] = {
        "models": models,
        "selected_model": selected_key,
        "thinking_supported": thinking_supported,
        "thinking_level": thinking_level,
        "thinking_raw_value": thinking_raw_value or None,
        "thinking_options": ["low", "medium", "high"] if thinking_supported else [],
        "selector_description": trigger_description,
    }
    if thinking_button is not None:
        res["_thinking_button"] = thinking_button
    return res


def match_requested_model(models: Sequence[Dict[str, Any]], requested: str) -> Optional[Dict[str, Any]]:
    """
    Match user-requested `--model` against parsed live popover `models`.
    Supports exact key (`auto`, `helium`, `hydrogen`, `neon`, `carbon`), localized `"自动"`,
    exact token match, or unambiguous case-insensitive substring match.
    """
    q = (requested or "").strip()
    if not q:
        return None
    q_low = q.lower()
    norm_q = "auto" if q in ("自动",) or q_low == "auto" else q_low

    # 1. Exact key or display name match
    for m in models:
        if m["key"].lower() == norm_q or m["name"].lower() == norm_q:
            return m

    # 2. Exact token match inside full label
    for m in models:
        tokens = [t.lower() for t in _TOKEN_SPLIT_RE.split(m["label"]) if t]
        if norm_q in tokens or q_low in tokens:
            return m

    # 3. Case-insensitive substring match across label
    sub_matches = [m for m in models if q_low in m["label"].lower()]
    if len(sub_matches) == 1:
        return sub_matches[0]

    return None


def detect_composer_quota_banner(texts: Sequence[str]) -> Optional[str]:
    """
    Inspect non-textarea UI texts around the composer for quota exhaustion banners
    (`QUOTA_DISCLAIMER_UNTIL_FORMAT`: `"%1$@ until %2$@"` / `"%1$@，直到 %2$@"`,
    `"已达到上限"`, `"Limit reached"`, `"You've reached your ..."`).
    Returns the matched banner text or `None`.
    """
    for raw in texts:
        s = (raw or "").strip()
        if not s or len(s) > 280:
            continue
        low = s.lower()
        if any(p in low for p in COMPOSER_QUOTA_DIRECT_PHRASES):
            return s
        # Localized "%1$@，直到 %2$@" / "%1$@ until %2$@" quota disclaimer
        if "，直到" in s or "直到 " in s:
            if any(k in low for k in ("上限", "限额", "额度", "模型", "体验", "对话", "任务", *KNOWN_PERIODIC_MODELS, "pro", "ultra", "plus")):
                return s
        if " until " in low:
            if any(
                k in low
                for k in (
                    "limit",
                    "quota",
                    "reached",
                    "downgrad",
                    "switch",
                    "using ",
                    "responses use",
                    "chatting with",
                    *KNOWN_PERIODIC_MODELS,
                )
            ):
                return s
    return None


def _parse_12_or_24h_time(time_part: str) -> Optional[Tuple[int, int]]:
    s = time_part.strip()
    # Chinese AM/PM prefixes: 上午 / 下午 / 凌晨 / 晚上
    zh_pm = any(p in s for p in ("下午", "晚上", "傍晚"))
    zh_am = any(p in s for p in ("上午", "凌晨", "早上"))
    s_clean = re.sub(r"(上午|下午|凌晨|早上|晚上|傍晚)", "", s).strip()

    m12 = re.match(r"^(\d{1,2}):(\d{2})\s*([AaPp][Mm])$", s_clean)
    if m12:
        hh = int(m12.group(1))
        mm = int(m12.group(2))
        ampm = m12.group(3).upper()
        if hh == 12:
            hh = 0 if ampm == "AM" else 12
        elif ampm == "PM":
            hh += 12
        if 0 <= hh < 24 and 0 <= mm < 60:
            return hh, mm
        return None

    m24 = re.match(r"^(\d{1,2}):(\d{2})$", s_clean)
    if m24:
        hh = int(m24.group(1))
        mm = int(m24.group(2))
        if zh_pm and 1 <= hh < 12:
            hh += 12
        elif zh_am and hh == 12:
            hh = 0
        if 0 <= hh < 24 and 0 <= mm < 60:
            return hh, mm
    return None


def parse_reset_timestamp(
    raw_reset: Optional[str],
    *,
    now_dt: Optional[datetime] = None,
) -> Tuple[Optional[float], Optional[str]]:
    """
    Parse localized Gemini.app reset strings into `(epoch_seconds, iso8601_str)`:
      - `"重置时间：17:52"` / `"17:52"`
      - `"Resets at 5:52 PM"` / `"5:52 PM"`
      - `"重置时间：12月29日15:52"` / `"12月29日 15:52"`
      - `"Resets Dec 29 at 3:52 PM"` / `"Dec 29 at 3:52 PM"`
    Uses `now_dt` (defaults to local timezone `datetime.now().astimezone()`) so year/day rollovers
    resolve accurately into the next upcoming reset instant.
    """
    if not raw_reset:
        return None, None
    s = raw_reset.strip()
    m_zh_pref = _ZH_RESET_PREFIX_RE.match(s)
    if m_zh_pref:
        s = m_zh_pref.group(1).strip()
    else:
        m_en_pref = _EN_RESET_PREFIX_RE.match(s)
        if m_en_pref:
            s = m_en_pref.group(1).strip()

    ref = now_dt if now_dt is not None else datetime.now().astimezone()
    tz = ref.tzinfo

    # 1. Chinese date + time: "12月29日15:52" or "2027年1月2日 09:30"
    m_zh_dt = re.match(r"^(?:(\d{4})年\s*)?(\d{1,2})月\s*(\d{1,2})日\s*(.+)$", s)
    if m_zh_dt:
        yr = int(m_zh_dt.group(1)) if m_zh_dt.group(1) else ref.year
        mo = int(m_zh_dt.group(2))
        dy = int(m_zh_dt.group(3))
        hm = _parse_12_or_24h_time(m_zh_dt.group(4))
        if hm is not None:
            try:
                cand = datetime(yr, mo, dy, hm[0], hm[1], tzinfo=tz)
                if m_zh_dt.group(1) is None and cand < ref - timedelta(hours=12):
                    cand = datetime(yr + 1, mo, dy, hm[0], hm[1], tzinfo=tz)
                return round(cand.timestamp(), 3), cand.isoformat()
            except ValueError:
                return None, None

    # 2. English Month Day + time: "Dec 29 at 3:52 PM" or "December 29, 3:52 PM"
    m_en_dt = re.match(r"^([A-Za-z]+)\s+(\d{1,2})(?:,?\s*(\d{4}))?(?:\s+at|\s*,)?\s+(.+)$", s)
    if m_en_dt:
        mo_num = _EN_MONTHS.get(m_en_dt.group(1).lower())
        if mo_num is not None:
            dy = int(m_en_dt.group(2))
            yr = int(m_en_dt.group(3)) if m_en_dt.group(3) else ref.year
            hm = _parse_12_or_24h_time(m_en_dt.group(4))
            if hm is not None:
                try:
                    cand = datetime(yr, mo_num, dy, hm[0], hm[1], tzinfo=tz)
                    if m_en_dt.group(3) is None and cand < ref - timedelta(hours=12):
                        cand = datetime(yr + 1, mo_num, dy, hm[0], hm[1], tzinfo=tz)
                    return round(cand.timestamp(), 3), cand.isoformat()
                except ValueError:
                    return None, None

    # 3. Time-only today/tomorrow: "17:52" or "5:52 PM"
    hm_only = _parse_12_or_24h_time(s)
    if hm_only is not None:
        cand = ref.replace(hour=hm_only[0], minute=hm_only[1], second=0, microsecond=0)
        if cand <= ref - timedelta(minutes=1):
            cand = cand + timedelta(days=1)
        return round(cand.timestamp(), 3), cand.isoformat()

    return None, None


def detect_ax_plan_tier(texts: Sequence[str]) -> Optional[str]:
    """Detect explicit plan tier strings (`Google AI Ultra/Pro/Plus` or standalone `Free` plan row) from AX texts."""
    for idx, raw in enumerate(texts):
        s = (raw or "").strip()
        if not s:
            continue
        low = s.lower()
        if "google ai ultra" in low or s == "Gemini Ultra":
            return "ultra"
        if "google ai pro" in low or s == "Gemini Pro":
            return "pro"
        if "google ai plus" in low or s == "Gemini Plus":
            return "plus"
        if low in ("google ai free", "free plan", "免费版"):
            return "free"
        if s == "Free":
            prev_s = (texts[idx - 1] if idx > 0 else "").strip().lower()
            if any(k in prev_s for k in ("plan", "subscription", "tier", "套餐", "订阅", "方案")) or idx <= 3:
                return "free"
    return None


def detect_tier_from_ocr_text(ocr_text: str) -> Optional[str]:
    """Match bottom-left sidebar pill OCR output (`<Name> | Ultra | ...`) to `ultra | pro | plus`."""
    s = (ocr_text or "").strip()
    if not s:
        return None
    if _OCR_ULTRA_RE.search(s):
        return "ultra"
    if _OCR_PRO_RE.search(s):
        return "pro"
    if _OCR_PLUS_RE.search(s):
        return "plus"
    return None


def detect_tier_from_signals(
    *,
    user_override: Optional[str] = None,
    ax_texts: Sequence[str] = (),
    ocr_text: str = "",
    has_upgrade_banner: bool = False,
) -> Tuple[str, str]:
    """
    Resolve an account's tier (`ultra | pro | plus | free | unknown`) and detection source:
      1. Optional user override in `~/.config/gemini-app-delegate/accounts.json` (`"override"`)
      2. Pure AX plan strings (`Google AI Ultra` / `Pro` / `Plus` / `Free`) (`"ax"`)
      3. Sidebar footer Vision OCR (`\bUltra\b` / `\bPro\b` / `\bPlus\b`) (`"vision_ocr"`)
      4. Task Mode upgrade banner (`Upgrade to assign tasks` / `升级即可为 Gemini 分配任务` -> `free`) (`"upgrade_banner"`)
      5. Clean sidebar footer Vision OCR text with no Ultra/Pro/Plus badge -> `free` (`"vision_ocr_no_badge"`)
      6. Fallback `"unknown"`
    """
    if user_override:
        norm = user_override.strip().lower()
        if norm in ("ultra", "pro", "plus", "free"):
            return norm, "override"

    ax_tier = detect_ax_plan_tier(ax_texts)
    if ax_tier:
        return ax_tier, "ax"

    ocr_tier = detect_tier_from_ocr_text(ocr_text)
    if ocr_tier:
        return ocr_tier, "vision_ocr"

    if has_upgrade_banner or any(
        any(bp.lower() in (t or "").lower() for bp in FREE_UPGRADE_BANNER_PHRASES) for t in ax_texts
    ):
        return "free", "upgrade_banner"

    ocr_clean = (ocr_text or "").strip()
    if ocr_clean and any(ch.isalnum() for ch in ocr_clean):
        return "free", "vision_ocr_no_badge"

    return "unknown", "unknown"


def validate_folder_path_for_authorization(
    target_path: Union[Path, str],
    *,
    allow_home: bool = False,
) -> Path:
    """
    Pre-validate a local folder path before programmatic `NSOpenPanel` authorization:
      - Must exist (`FOLDER_PATH_NOT_FOUND`)
      - Must be a directory (`FOLDER_PATH_NOT_DIR`)
      - Refuses filesystem root `/` (`ROOT_MOUNT_REFUSED`)
      - Refuses `$HOME` unless `allow_home=True` (`HOME_MOUNT_REFUSED`)
    """
    raw_str = str(target_path).strip() if target_path is not None else ""
    if not raw_str:
        raise RuntimeError("FOLDER_PATH_NOT_FOUND:")
    expanded = Path(os.path.expanduser(raw_str))
    if not expanded.exists():
        raise RuntimeError(f"FOLDER_PATH_NOT_FOUND:{expanded}")
    if not expanded.is_dir():
        raise RuntimeError(f"FOLDER_PATH_NOT_DIR:{expanded}")
    resolved = expanded.resolve()
    if resolved == Path("/"):
        raise RuntimeError("ROOT_MOUNT_REFUSED:/")
    home = Path.home().resolve()
    if resolved == home and not allow_home:
        raise RuntimeError(f"HOME_MOUNT_REFUSED:{resolved}")
    return resolved


def _is_macos_uf_hidden(path: Path) -> bool:
    """Return True if `path` carries the macOS BSD `UF_HIDDEN` flag (hidden in default NSOpenPanel)."""
    try:
        st = os.stat(path)
        uf_hidden = int(getattr(stat, "UF_HIDDEN", 0x8000))
        return bool(int(getattr(st, "st_flags", 0)) & uf_hidden)
    except Exception:
        return False


_MACOS_LOCALIZED_FOLDER_ALIASES: Dict[str, Tuple[str, ...]] = {
    "desktop": ("Desktop", "桌面"),
    "桌面": ("Desktop", "桌面"),
    "documents": ("Documents", "文稿"),
    "文稿": ("Documents", "文稿"),
    "downloads": ("Downloads", "下载"),
    "下载": ("Downloads", "下载"),
    "applications": ("Applications", "应用程序"),
    "应用程序": ("Applications", "应用程序"),
    "pictures": ("Pictures", "图片"),
    "图片": ("Pictures", "图片"),
    "movies": ("Movies", "影片"),
    "影片": ("Movies", "影片"),
    "music": ("Music", "音乐"),
    "音乐": ("Music", "音乐"),
    "public": ("Public", "公共"),
    "公共": ("Public", "公共"),
    "library": ("Library", "资源库"),
    "资源库": ("Library", "资源库"),
    "users": ("Users", "用户"),
    "用户": ("Users", "用户"),
}

_BIDI_ISOLATES_TABLE = {0x2066: None, 0x2067: None, 0x2068: None, 0x2069: None}


def _strip_bidi_isolates(text: str) -> str:
    return (text or "").translate(_BIDI_ISOLATES_TABLE).strip()


def _macos_folder_display_aliases(segment_name: str) -> Tuple[str, ...]:
    """Return canonical + localized macOS Finder display aliases for a path segment."""
    clean = _strip_bidi_isolates(segment_name)
    if not clean:
        return ()
    aliases = _MACOS_LOCALIZED_FOLDER_ALIASES.get(clean.lower()) or _MACOS_LOCALIZED_FOLDER_ALIASES.get(clean)
    if aliases:
        if clean not in aliases:
            return (clean,) + aliases
        return aliases
    return (clean,)


def _detect_boot_volume_names() -> Tuple[str, ...]:
    """Discover the live macOS boot volume name via `/Volumes` symlink pointing to `/`."""
    names: List[str] = []
    try:
        vols = Path("/Volumes")
        if vols.is_dir():
            for entry in vols.iterdir():
                try:
                    if entry.resolve() == Path("/"):
                        if entry.name and entry.name not in names:
                            names.append(entry.name)
                except Exception:
                    continue
    except Exception:
        pass
    for fallback in ("Macintosh HD", "/"):
        if fallback not in names:
            names.append(fallback)
    return tuple(names)


def _open_panel_candidate_roots(resolved: Path) -> List[Tuple[Path, Tuple[str, ...]]]:
    """Return containing root directories ordered from deepest to shallowest for `NSOpenPanel` jump."""
    home = Path.home().resolve()
    known: List[Tuple[Path, Tuple[str, ...]]] = [
        (home / "Desktop", ("桌面", "Desktop")),
        (home / "Documents", ("文稿", "Documents")),
        (home / "Downloads", ("下载", "Downloads")),
        (Path("/Applications"), ("应用程序", "Applications")),
        (home, (home.name,)),
        (Path("/"), _detect_boot_volume_names()),
    ]
    matches: List[Tuple[Path, Tuple[str, ...]]] = []
    for root_p, labels in known:
        try:
            rp = root_p.resolve() if root_p != Path("/") else Path("/")
        except Exception:
            rp = root_p
        try:
            resolved.relative_to(rp)
            matches.append((rp, labels))
        except ValueError:
            continue
    matches.sort(key=lambda pair: len(pair[0].parts), reverse=True)
    return matches


def parse_usage_limits_texts(
    texts: Sequence[str],
    *,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Parse `AXStaticText` values collected from `Settings → 用量限额` (`Usage limits`) in `zh-Hans` or `en`.
    Returns:
      `current_used_pct`, `current_resets_at`, `current_resets_at_ts`, `current_resets_at_iso`,
      `weekly_used_pct`, `weekly_resets_at`, `weekly_resets_at_ts`, `weekly_resets_at_iso`,
      `credits_remaining`, `updated_label`, `fetched_at`, and optional `ax_detected_tier`.
    """
    ref_dt = now_dt if now_dt is not None else datetime.now().astimezone()
    section = "unknown"  # "current" | "weekly" | "credits"
    current_pct: Optional[int] = None
    current_reset_raw: Optional[str] = None
    weekly_pct: Optional[int] = None
    weekly_reset_raw: Optional[str] = None
    credits_remaining: Optional[int] = None
    updated_label: Optional[str] = None

    for raw in texts:
        s = (raw or "").strip()
        if not s:
            continue
        low = s.lower()

        # Updated timestamp label
        if s.startswith("更新时间") or low.startswith("updated "):
            updated_label = s
            continue

        # Section headers
        if "当前用量" in s or low == "current usage" or low.startswith("current usage"):
            section = "current"
            continue
        if "每周限额" in s or low == "weekly limit" or low.startswith("weekly limit"):
            section = "weekly"
            continue
        if "使用 ai 点数" in low or "use ai credits" in low or "ai credits" == low:
            section = "credits"
            continue

        # Percentage used
        m_pct = _ZH_USED_PCT_RE.search(s) or _EN_USED_PCT_RE.search(s)
        if m_pct:
            pct_val = max(0, min(100, int(m_pct.group(1))))
            if section == "weekly" or (section != "current" and current_pct is not None and weekly_pct is None):
                weekly_pct = pct_val
            else:
                current_pct = pct_val
            continue

        # Reset time
        if _ZH_RESET_PREFIX_RE.match(s) or _EN_RESET_PREFIX_RE.match(s):
            if section == "weekly" or (
                section != "current" and current_reset_raw is not None and weekly_reset_raw is None
            ):
                weekly_reset_raw = s
            else:
                current_reset_raw = s
            continue

        # AI credits remaining
        m_cred = _ZH_CREDITS_RE.search(s) or _EN_CREDITS_RE.search(s)
        if m_cred:
            credits_remaining = int(m_cred.group(1))
            continue

    cur_ts, cur_iso = parse_reset_timestamp(current_reset_raw, now_dt=ref_dt)
    wk_ts, wk_iso = parse_reset_timestamp(weekly_reset_raw, now_dt=ref_dt)
    ax_tier = detect_ax_plan_tier(texts)

    out: Dict[str, Any] = {
        "current_used_pct": current_pct,
        "current_resets_at": current_reset_raw,
        "current_resets_at_ts": cur_ts,
        "current_resets_at_iso": cur_iso,
        "weekly_used_pct": weekly_pct,
        "weekly_resets_at": weekly_reset_raw,
        "weekly_resets_at_ts": wk_ts,
        "weekly_resets_at_iso": wk_iso,
        "credits_remaining": credits_remaining,
        "updated_label": updated_label,
        "fetched_at": round(ref_dt.timestamp(), 3),
    }
    if ax_tier:
        out["ax_detected_tier"] = ax_tier
    return out


def run_vision_ocr_on_bottom_left_png(png_bytes: bytes, *, timeout_sec: float = 6.0) -> str:
    """
    Run offline Apple Vision OCR (`VNRecognizeTextRequest`, `.accurate`) via `swift -` on the
    bottom-left sidebar footer of a PNG window screenshot.
    Gracefully returns `""` if non-macOS, `swift` is unavailable, or OCR times out.
    """
    if sys.platform != "darwin" or not png_bytes:
        return ""
    swift_bin = shutil.which("swift") or ("/usr/bin/swift" if os.access("/usr/bin/swift", os.X_OK) else None)
    if not swift_bin:
        return ""
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(prefix="gad_tier_", suffix=".png", delete=False) as tf:
            tf.write(png_bytes)
            tmp_path = Path(tf.name)
        proc = subprocess.run(
            [swift_bin, "-", str(tmp_path)],
            input=_VISION_OCR_SWIFT_SCRIPT,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        if proc.returncode != 0:
            return ""
        return proc.stdout.strip()
    except Exception:
        return ""
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass


def is_composer_textarea(description: str, title: str = "") -> bool:
    for s in (description, title):
        st = (s or "").strip()
        if not st:
            continue
        if st in COMPOSER_DESCRIPTIONS:
            return True
        low = st.lower()
        if any(
            k in low
            for k in (
                "ask gemini",
                "assign a task",
                "what do you want to research",
                "what's next",
                "enter a prompt",
            )
        ):
            return True
        if any(k in st for k in ("问问 Gemini", "分配任务", "你想研究什么", "接下来做什么")):
            return True
    return False


# ---------------------------------------------------------------------------
# Lossless Clipboard Preservation (`ctypes` ObjC NSPasteboard + CLI fallback)
# ---------------------------------------------------------------------------


class _ObjCPasteboard:
    """Pure-stdlib `ctypes` bindings for lossless multi-type `NSPasteboard` snapshot & restore."""

    def __init__(self) -> None:
        if sys.platform != "darwin":
            raise RuntimeError("NSPasteboard requires macOS")
        self.objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
        ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

        c_void_p = ctypes.c_void_p
        c_long = ctypes.c_long
        c_ulong = ctypes.c_ulong
        c_bool = ctypes.c_bool

        self.objc.objc_getClass.argtypes = [ctypes.c_char_p]
        self.objc.objc_getClass.restype = c_void_p
        self.objc.sel_registerName.argtypes = [ctypes.c_char_p]
        self.objc.sel_registerName.restype = c_void_p

        self.msg_id = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self.msg_long = ctypes.CFUNCTYPE(c_long, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self.msg_ulong = ctypes.CFUNCTYPE(c_ulong, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self.msg_id_ulong = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_ulong)(("objc_msgSend", self.objc))
        self.msg_id_id = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self.msg_bool_id = ctypes.CFUNCTYPE(c_bool, c_void_p, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self.msg_bool_id_id = ctypes.CFUNCTYPE(c_bool, c_void_p, c_void_p, c_void_p, c_void_p)(
            ("objc_msgSend", self.objc)
        )
        self.msg_id_bytes_ulong = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p, ctypes.c_char_p, c_ulong)(
            ("objc_msgSend", self.objc)
        )

        self.cf.CFStringCreateWithCString.argtypes = [c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        self.cf.CFStringCreateWithCString.restype = c_void_p
        self.cf.CFStringGetLength.argtypes = [c_void_p]
        self.cf.CFStringGetLength.restype = c_long
        self.cf.CFStringGetMaximumSizeForEncoding.argtypes = [c_long, ctypes.c_uint32]
        self.cf.CFStringGetMaximumSizeForEncoding.restype = c_long
        self.cf.CFStringGetCString.argtypes = [c_void_p, ctypes.c_char_p, c_long, ctypes.c_uint32]
        self.cf.CFStringGetCString.restype = c_bool
        self.cf.CFRelease.argtypes = [c_void_p]
        self.cf.CFRelease.restype = None

        self.cls_pb = self.objc.objc_getClass(b"NSPasteboard")
        self.cls_pbi = self.objc.objc_getClass(b"NSPasteboardItem")
        self.cls_arr = self.objc.objc_getClass(b"NSMutableArray")
        self.cls_data = self.objc.objc_getClass(b"NSData")
        self.cls_pool = self.objc.objc_getClass(b"NSAutoreleasePool")

        self.sel_alloc = self.objc.sel_registerName(b"alloc")
        self.sel_init = self.objc.sel_registerName(b"init")
        self.sel_release = self.objc.sel_registerName(b"release")
        self.sel_drain = self.objc.sel_registerName(b"drain")
        self.sel_general = self.objc.sel_registerName(b"generalPasteboard")
        self.sel_change_count = self.objc.sel_registerName(b"changeCount")
        self.sel_items = self.objc.sel_registerName(b"pasteboardItems")
        self.sel_count = self.objc.sel_registerName(b"count")
        self.sel_obj_at = self.objc.sel_registerName(b"objectAtIndex:")
        self.sel_types = self.objc.sel_registerName(b"types")
        self.sel_data_for_type = self.objc.sel_registerName(b"dataForType:")
        self.sel_str_for_type = self.objc.sel_registerName(b"stringForType:")
        self.sel_length = self.objc.sel_registerName(b"length")
        self.sel_bytes = self.objc.sel_registerName(b"bytes")
        self.sel_clear = self.objc.sel_registerName(b"clearContents")
        self.sel_array = self.objc.sel_registerName(b"array")
        self.sel_add_obj = self.objc.sel_registerName(b"addObject:")
        self.sel_data_with_bytes = self.objc.sel_registerName(b"dataWithBytes:length:")
        self.sel_set_data = self.objc.sel_registerName(b"setData:forType:")
        self.sel_write_objs = self.objc.sel_registerName(b"writeObjects:")

    def _nsstr(self, s: str) -> int:
        return int(self.cf.CFStringCreateWithCString(None, s.encode("utf-8"), kCFStringEncodingUTF8))

    def _py_str(self, ref: Optional[int]) -> str:
        if not ref:
            return ""
        ln = int(self.cf.CFStringGetLength(ref))
        if ln <= 0:
            return ""
        mx = int(self.cf.CFStringGetMaximumSizeForEncoding(ln, kCFStringEncodingUTF8)) + 1
        buf = ctypes.create_string_buffer(max(64, mx))
        if self.cf.CFStringGetCString(ref, buf, len(buf), kCFStringEncodingUTF8):
            return buf.value.decode("utf-8", errors="replace")
        return ""

    def change_count(self) -> int:
        pb = self.msg_id(self.cls_pb, self.sel_general)
        if not pb:
            return 0
        return int(self.msg_long(pb, self.sel_change_count))

    def snapshot(self) -> Tuple[int, List[List[Tuple[str, bytes]]]]:
        pool = self.msg_id(self.msg_id(self.cls_pool, self.sel_alloc), self.sel_init)
        try:
            pb = self.msg_id(self.cls_pb, self.sel_general)
            if not pb:
                return 0, []
            cc = int(self.msg_long(pb, self.sel_change_count))
            items_ref = self.msg_id(pb, self.sel_items)
            icnt = int(self.msg_ulong(items_ref, self.sel_count)) if items_ref else 0
            saved: List[List[Tuple[str, bytes]]] = []
            for idx in range(icnt):
                item = self.msg_id_ulong(items_ref, self.sel_obj_at, idx)
                if not item:
                    continue
                types_ref = self.msg_id(item, self.sel_types)
                tcnt = int(self.msg_ulong(types_ref, self.sel_count)) if types_ref else 0
                type_pairs: List[Tuple[str, bytes]] = []
                for j in range(tcnt):
                    uti_ref = self.msg_id_ulong(types_ref, self.sel_obj_at, j)
                    if not uti_ref:
                        continue
                    uti = self._py_str(uti_ref)
                    if not uti:
                        continue
                    data_ref = self.msg_id_id(item, self.sel_data_for_type, uti_ref)
                    if not data_ref:
                        continue
                    dlen = int(self.msg_ulong(data_ref, self.sel_length))
                    dptr = self.msg_id(data_ref, self.sel_bytes)
                    raw = ctypes.string_at(dptr, dlen) if (dptr and dlen > 0) else b""
                    type_pairs.append((uti, raw))
                saved.append(type_pairs)
            return cc, saved
        finally:
            if pool:
                self.msg_id(pool, self.sel_drain)

    def read_utf8(self) -> str:
        pool = self.msg_id(self.msg_id(self.cls_pool, self.sel_alloc), self.sel_init)
        try:
            pb = self.msg_id(self.cls_pb, self.sel_general)
            if not pb:
                return ""
            for uti in ("public.utf8-plain-text", "NSStringPboardType", "public.plain-text"):
                t_ref = self._nsstr(uti)
                try:
                    s_ref = self.msg_id_id(pb, self.sel_str_for_type, t_ref)
                    if s_ref:
                        txt = self._py_str(s_ref)
                        if txt:
                            return txt
                finally:
                    if t_ref:
                        self.cf.CFRelease(t_ref)
            return ""
        finally:
            if pool:
                self.msg_id(pool, self.sel_drain)

    def restore(self, saved: List[List[Tuple[str, bytes]]]) -> None:
        pool = self.msg_id(self.msg_id(self.cls_pool, self.sel_alloc), self.sel_init)
        try:
            pb = self.msg_id(self.cls_pb, self.sel_general)
            if not pb:
                return
            self.msg_long(pb, self.sel_clear)
            if not saved:
                return
            arr = self.msg_id(self.cls_arr, self.sel_array)
            written_any = False
            for type_pairs in saved:
                if not type_pairs:
                    continue
                pbi = self.msg_id(self.msg_id(self.cls_pbi, self.sel_alloc), self.sel_init)
                if not pbi:
                    continue
                try:
                    item_has_type = False
                    for uti, raw in type_pairs:
                        u_ref = self._nsstr(uti)
                        if not u_ref:
                            continue
                        try:
                            ns_d = self.msg_id_bytes_ulong(self.cls_data, self.sel_data_with_bytes, raw, len(raw))
                            if ns_d and self.msg_bool_id_id(pbi, self.sel_set_data, ns_d, u_ref):
                                item_has_type = True
                        finally:
                            self.cf.CFRelease(u_ref)
                    if item_has_type:
                        self.msg_id_id(arr, self.sel_add_obj, pbi)
                        written_any = True
                finally:
                    self.msg_id(pbi, self.sel_release)
            if written_any:
                self.msg_bool_id(pb, self.sel_write_objs, arr)
        finally:
            if pool:
                self.msg_id(pool, self.sel_drain)


_PB_SINGLETON: Optional[_ObjCPasteboard] = None
_PB_LOCK = threading.Lock()


def _get_pasteboard() -> Optional[_ObjCPasteboard]:
    if sys.platform != "darwin":
        return None
    global _PB_SINGLETON
    with _PB_LOCK:
        if _PB_SINGLETON is None:
            try:
                _PB_SINGLETON = _ObjCPasteboard()
            except Exception:
                return None
        return _PB_SINGLETON


class PasteboardGuard:
    """
    Context manager that snapshots all user clipboard items (text, RTF, HTML, images, files)
    before clicking a copy button, reads newly copied UTF-8 text on `wait_and_read_after`,
    and unconditionally restores the original clipboard on exit.
    """

    def __init__(self, pb: Optional[Any] = None) -> None:
        self._pb = pb if pb is not None else _get_pasteboard()
        self._use_objc = self._pb is not None
        self._initial_cc = 0
        self._saved_items: List[List[Tuple[str, bytes]]] = []
        self._fallback_bytes: Optional[bytes] = None

    def __enter__(self) -> "PasteboardGuard":
        if self._use_objc:
            try:
                self._initial_cc, self._saved_items = self._pb.snapshot()
                return self
            except Exception:
                self._use_objc = False
        try:
            proc = subprocess.run(["pbpaste"], capture_output=True, timeout=2.0)
            if proc.returncode == 0:
                self._fallback_bytes = proc.stdout
        except Exception:
            self._fallback_bytes = None
        return self

    def current_change_count(self) -> int:
        if self._use_objc:
            try:
                return int(self._pb.change_count())
            except Exception:
                return 0
        return 0

    def wait_and_read_after(self, prev_cc: int, *, timeout_sec: float = 1.0) -> str:
        deadline = time.monotonic() + timeout_sec
        if self._use_objc:
            while True:
                try:
                    now_cc = int(self._pb.change_count())
                    if now_cc != prev_cc:
                        txt = self._pb.read_utf8()
                        if txt:
                            return txt
                except Exception:
                    break
                if time.monotonic() >= deadline:
                    try:
                        return self._pb.read_utf8() if int(self._pb.change_count()) != self._initial_cc else ""
                    except Exception:
                        return ""
                time.sleep(0.03)

        # Fallback: pbpaste subprocess
        time.sleep(min(0.25, timeout_sec))
        try:
            proc = subprocess.run(["pbpaste"], capture_output=True, timeout=2.0)
            if proc.returncode == 0 and proc.stdout != self._fallback_bytes:
                return proc.stdout.decode("utf-8", errors="replace")
        except Exception:
            pass
        return ""

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._use_objc:
            try:
                if int(self._pb.change_count()) != self._initial_cc:
                    self._pb.restore(self._saved_items)
                return
            except Exception:
                pass
        if self._fallback_bytes is not None:
            try:
                subprocess.run(["pbcopy"], input=self._fallback_bytes, timeout=2.0)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Core AX Ctypes Library & FocusGuard
# ---------------------------------------------------------------------------


class _AXLib:
    """Lazy-loaded ApplicationServices + CoreFoundation ctypes bindings."""

    def __init__(self) -> None:
        if sys.platform != "darwin":
            raise NativeAXUnavailable("Native AX is only supported on macOS.")

        self.app_svc = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        self.cf = ctypes.CDLL(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        self.cg = ctypes.CDLL(
            "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
        )
        self.objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        # Ensure AppKit classes (NSRunningApplication) are loaded in the ObjC runtime.
        ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")

        c_void_p = ctypes.c_void_p
        c_int32 = ctypes.c_int32
        c_float = ctypes.c_float
        c_long = ctypes.c_long
        c_bool = ctypes.c_bool

        self.cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        self.cg.CGWindowListCopyWindowInfo.restype = c_void_p
        self.cg.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]
        self.cg.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
        self.cg.CGEventSourceCounterForEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]
        self.cg.CGEventSourceCounterForEventType.restype = ctypes.c_uint32
        self._has_cg_session_check = False
        try:
            self.cg.CGSessionCopyCurrentDictionary.argtypes = []
            self.cg.CGSessionCopyCurrentDictionary.restype = c_void_p
            self._has_cg_session_check = True
        except Exception:
            self._has_cg_session_check = False

        self.iokit: Optional[ctypes.CDLL] = None
        self._iopm_copy_assertions_by_process: Optional[Any] = None
        try:
            iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
            iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
            iokit.IOServiceMatching.restype = c_void_p
            iokit.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, c_void_p]
            iokit.IOServiceGetMatchingService.restype = ctypes.c_uint32
            iokit.IORegistryEntryCreateCFProperty.argtypes = [
                ctypes.c_uint32,
                c_void_p,
                c_void_p,
                ctypes.c_uint32,
            ]
            iokit.IORegistryEntryCreateCFProperty.restype = c_void_p
            iokit.IOObjectRelease.argtypes = [ctypes.c_uint32]
            iokit.IOObjectRelease.restype = ctypes.c_int32
            try:
                iokit.IOPMCopyAssertionsByProcess.argtypes = [ctypes.POINTER(c_void_p)]
                iokit.IOPMCopyAssertionsByProcess.restype = c_int32
                self._iopm_copy_assertions_by_process = iokit.IOPMCopyAssertionsByProcess
            except Exception:
                self._iopm_copy_assertions_by_process = None
            self.iokit = iokit
        except Exception:
            self.iokit = None
            self._iopm_copy_assertions_by_process = None

        self._ax_get_window: Optional[Any] = None
        try:
            self.app_svc._AXUIElementGetWindow.argtypes = [c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            self.app_svc._AXUIElementGetWindow.restype = c_int32
            self._ax_get_window = self.app_svc._AXUIElementGetWindow
        except Exception:
            self._ax_get_window = None

        self.skylight: Optional[ctypes.CDLL] = None
        self._cgs_main_conn: Optional[Any] = None
        self._cgs_copy_spaces_for_windows: Optional[Any] = None
        self._cgs_copy_managed_display_spaces: Optional[Any] = None
        self._cgs_get_current_space: Optional[Any] = None
        self._cg_display_create_uuid: Optional[Any] = None
        try:
            sl = ctypes.CDLL("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight")
            for sym_name in ("CGSMainConnectionID", "SLSMainConnectionID"):
                if hasattr(sl, sym_name):
                    fn = getattr(sl, sym_name)
                    fn.argtypes = []
                    fn.restype = c_int32
                    self._cgs_main_conn = fn
                    break
            for sym_name in ("CGSCopySpacesForWindows", "SLSCopySpacesForWindows"):
                if hasattr(sl, sym_name):
                    fn = getattr(sl, sym_name)
                    fn.argtypes = [c_int32, c_int32, c_void_p]
                    fn.restype = c_void_p
                    self._cgs_copy_spaces_for_windows = fn
                    break
            for sym_name in ("CGSCopyManagedDisplaySpaces", "SLSCopyManagedDisplaySpaces"):
                if hasattr(sl, sym_name):
                    fn = getattr(sl, sym_name)
                    fn.argtypes = [c_int32]
                    fn.restype = c_void_p
                    self._cgs_copy_managed_display_spaces = fn
                    break
            if hasattr(sl, "CGSManagedDisplayGetCurrentSpace"):
                fn_cur = sl.CGSManagedDisplayGetCurrentSpace
                fn_cur.argtypes = [c_int32, c_void_p]
                fn_cur.restype = ctypes.c_uint64
                self._cgs_get_current_space = fn_cur
            if hasattr(sl, "CGDisplayCreateUUIDFromDisplayID"):
                fn_uuid = sl.CGDisplayCreateUUIDFromDisplayID
                fn_uuid.argtypes = [ctypes.c_uint32]
                fn_uuid.restype = c_void_p
                self._cg_display_create_uuid = fn_uuid
            self.skylight = sl
        except Exception:
            self.skylight = None

        try:
            self.cg.CGMainDisplayID.argtypes = []
            self.cg.CGMainDisplayID.restype = ctypes.c_uint32
        except Exception:
            pass

        self.cf.CFDictionaryGetTypeID.argtypes = []
        self.cf.CFDictionaryGetTypeID.restype = ctypes.c_ulong
        self.cf.CFDictionaryGetCount.argtypes = [c_void_p]
        self.cf.CFDictionaryGetCount.restype = c_long
        self.cf.CFDictionaryGetKeysAndValues.argtypes = [
            c_void_p,
            ctypes.POINTER(c_void_p),
            ctypes.POINTER(c_void_p),
        ]
        self.cf.CFDictionaryGetKeysAndValues.restype = None
        self.cf.CFDictionaryGetValue.argtypes = [c_void_p, c_void_p]
        self.cf.CFDictionaryGetValue.restype = c_void_p

        self.cf.CFNumberCreate.argtypes = [c_void_p, ctypes.c_int, c_void_p]
        self.cf.CFNumberCreate.restype = c_void_p
        self.cf.CFNumberGetValue.argtypes = [c_void_p, ctypes.c_int, c_void_p]
        self.cf.CFNumberGetValue.restype = c_bool

        self.cf.CFArrayCreate.argtypes = [
            c_void_p,
            ctypes.POINTER(c_void_p),
            c_long,
            c_void_p,
        ]
        self.cf.CFArrayCreate.restype = c_void_p
        self._cf_type_array_callbacks: Optional[int] = None
        try:
            self._cf_type_array_callbacks = ctypes.addressof(
                c_void_p.in_dll(self.cf, "kCFTypeArrayCallBacks")
            )
        except Exception:
            self._cf_type_array_callbacks = None

        try:
            self.cf.CFUUIDCreateString.argtypes = [c_void_p, c_void_p]
            self.cf.CFUUIDCreateString.restype = c_void_p
        except Exception:
            pass

        self.cf.CFDataGetTypeID.argtypes = []
        self.cf.CFDataGetTypeID.restype = ctypes.c_ulong
        self.cf.CFDataGetLength.argtypes = [c_void_p]
        self.cf.CFDataGetLength.restype = c_long
        self.cf.CFDataGetBytePtr.argtypes = [c_void_p]
        self.cf.CFDataGetBytePtr.restype = c_void_p

        self.objc.objc_getClass.argtypes = [ctypes.c_char_p]
        self.objc.objc_getClass.restype = c_void_p
        self.objc.sel_registerName.argtypes = [ctypes.c_char_p]
        self.objc.sel_registerName.restype = c_void_p
        self.objc.objc_autoreleasePoolPush.argtypes = []
        self.objc.objc_autoreleasePoolPush.restype = c_void_p
        self.objc.objc_autoreleasePoolPop.argtypes = [c_void_p]
        self.objc.objc_autoreleasePoolPop.restype = None
        self._msg_id_0 = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self._msg_i_0 = ctypes.CFUNCTYPE(c_int32, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self._msg_id_i = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_int32)(("objc_msgSend", self.objc))
        self._msg_bool_ulong = ctypes.CFUNCTYPE(c_bool, c_void_p, c_void_p, ctypes.c_ulong)(("objc_msgSend", self.objc))
        self._cls_ns_running_app = self.objc.objc_getClass(b"NSRunningApplication")
        self._sel_running_app_for_pid = self.objc.sel_registerName(b"runningApplicationWithProcessIdentifier:")
        self._sel_activate_with_options = self.objc.sel_registerName(b"activateWithOptions:")
        self._cls_ns_workspace = self.objc.objc_getClass(b"NSWorkspace")
        self._sel_shared_workspace = self.objc.sel_registerName(b"sharedWorkspace")
        self._sel_frontmost_app = self.objc.sel_registerName(b"frontmostApplication")
        self._sel_process_identifier = self.objc.sel_registerName(b"processIdentifier")

        self.app_svc.AXIsProcessTrusted.argtypes = []
        self.app_svc.AXIsProcessTrusted.restype = c_bool

        self.app_svc.AXUIElementCreateApplication.argtypes = [c_int32]
        self.app_svc.AXUIElementCreateApplication.restype = c_void_p

        self.app_svc.AXUIElementSetMessagingTimeout.argtypes = [c_void_p, c_float]
        self.app_svc.AXUIElementSetMessagingTimeout.restype = c_int32

        self.app_svc.AXUIElementCopyAttributeValue.argtypes = [
            c_void_p,
            c_void_p,
            ctypes.POINTER(c_void_p),
        ]
        self.app_svc.AXUIElementCopyAttributeValue.restype = c_int32

        self.app_svc.AXUIElementSetAttributeValue.argtypes = [c_void_p, c_void_p, c_void_p]
        self.app_svc.AXUIElementSetAttributeValue.restype = c_int32

        self.app_svc.AXUIElementPerformAction.argtypes = [c_void_p, c_void_p]
        self.app_svc.AXUIElementPerformAction.restype = c_int32

        self.cf.CFStringCreateWithCString.argtypes = [c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        self.cf.CFStringCreateWithCString.restype = c_void_p

        self.cf.CFStringGetLength.argtypes = [c_void_p]
        self.cf.CFStringGetLength.restype = c_long

        self.cf.CFStringGetMaximumSizeForEncoding.argtypes = [c_long, ctypes.c_uint32]
        self.cf.CFStringGetMaximumSizeForEncoding.restype = c_long

        self.cf.CFStringGetCString.argtypes = [c_void_p, ctypes.c_char_p, c_long, ctypes.c_uint32]
        self.cf.CFStringGetCString.restype = c_bool

        self.cf.CFGetTypeID.argtypes = [c_void_p]
        self.cf.CFGetTypeID.restype = ctypes.c_ulong

        self.cf.CFStringGetTypeID.argtypes = []
        self.cf.CFStringGetTypeID.restype = ctypes.c_ulong

        self.cf.CFArrayGetTypeID.argtypes = []
        self.cf.CFArrayGetTypeID.restype = ctypes.c_ulong

        self.cf.CFBooleanGetTypeID.argtypes = []
        self.cf.CFBooleanGetTypeID.restype = ctypes.c_ulong

        self.cf.CFNumberGetTypeID.argtypes = []
        self.cf.CFNumberGetTypeID.restype = ctypes.c_ulong

        self.cf.CFBooleanGetValue.argtypes = [c_void_p]
        self.cf.CFBooleanGetValue.restype = c_bool

        self.cf.CFArrayGetCount.argtypes = [c_void_p]
        self.cf.CFArrayGetCount.restype = c_long

        self.cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_long]
        self.cf.CFArrayGetValueAtIndex.restype = c_void_p

        self.cf.CFRelease.argtypes = [c_void_p]
        self.cf.CFRelease.restype = None

        self.cf.CFRetain.argtypes = [c_void_p]
        self.cf.CFRetain.restype = c_void_p

        self.cf.CFEqual.argtypes = [c_void_p, c_void_p]
        self.cf.CFEqual.restype = c_bool

        self.k_cf_boolean_true = int(c_void_p.in_dll(self.cf, "kCFBooleanTrue").value or 0)
        self.k_cf_boolean_false = int(c_void_p.in_dll(self.cf, "kCFBooleanFalse").value or 0)

        self.str_tid = self.cf.CFStringGetTypeID()
        self.arr_tid = self.cf.CFArrayGetTypeID()
        self.dict_tid = self.cf.CFDictionaryGetTypeID()
        self.bool_tid = self.cf.CFBooleanGetTypeID()
        self.num_tid = self.cf.CFNumberGetTypeID()
        self.data_tid = self.cf.CFDataGetTypeID()
        self._const_strings: Dict[str, int] = {}
        self._const_lock = threading.Lock()
        self._ws_session_cached: Optional[bool] = None

    def const_cfstr(self, s: str) -> int:
        with self._const_lock:
            ref = self._const_strings.get(s)
            if ref is None:
                ref = self.cf.CFStringCreateWithCString(None, s.encode("utf-8"), kCFStringEncodingUTF8)
                self._const_strings[s] = ref
            return ref

    def make_cfstr(self, s: str) -> int:
        return self.cf.CFStringCreateWithCString(None, s.encode("utf-8"), kCFStringEncodingUTF8)

    def release(self, ref: Optional[int]) -> None:
        if ref:
            self.cf.CFRelease(ref)

    def retain(self, ref: int) -> int:
        return self.cf.CFRetain(ref)

    def equal(self, a: int, b: int) -> bool:
        if a == b:
            return True
        if not a or not b:
            return False
        return bool(self.cf.CFEqual(a, b))

    def is_trusted(self) -> bool:
        return bool(self.app_svc.AXIsProcessTrusted())

    def set_timeout(self, el: int, seconds: float) -> int:
        return int(self.app_svc.AXUIElementSetMessagingTimeout(el, float(seconds)))

    def attr_raw(self, el: int, name: str) -> Optional[int]:
        out = ctypes.c_void_p()
        err = self.app_svc.AXUIElementCopyAttributeValue(el, self.const_cfstr(name), ctypes.byref(out))
        if err != kAXErrorSuccess or not out.value:
            return None
        return int(out.value)

    def attr_str(self, el: int, name: str) -> str:
        ref = self.attr_raw(el, name)
        if not ref:
            return ""
        try:
            if self.cf.CFGetTypeID(ref) != self.str_tid:
                return ""
            length = int(self.cf.CFStringGetLength(ref))
            if length <= 0:
                return ""
            max_bytes = int(self.cf.CFStringGetMaximumSizeForEncoding(length, kCFStringEncodingUTF8)) + 1
            buf = ctypes.create_string_buffer(max(64, max_bytes))
            if self.cf.CFStringGetCString(ref, buf, len(buf), kCFStringEncodingUTF8):
                return buf.value.decode("utf-8", errors="replace")
            return ""
        finally:
            self.release(ref)

    def attr_bool(self, el: int, name: str) -> Optional[bool]:
        ref = self.attr_raw(el, name)
        if not ref:
            return None
        try:
            if self.cf.CFGetTypeID(ref) != self.bool_tid:
                return None
            return bool(self.cf.CFBooleanGetValue(ref))
        finally:
            self.release(ref)

    def attr_int(self, el: int, name: str) -> Optional[int]:
        ref = self.attr_raw(el, name)
        if not ref:
            return None
        try:
            if self.cf.CFGetTypeID(ref) != self.num_tid:
                return None
            kCFNumberSInt64Type = 4
            val = ctypes.c_int64(0)
            if self.cf.CFNumberGetValue(ref, kCFNumberSInt64Type, ctypes.byref(val)):
                return int(val.value)
            return None
        finally:
            self.release(ref)

    def attr_children(self, el: int, attr: str = "AXChildren") -> List[int]:
        ref = self.attr_raw(el, attr)
        if not ref:
            return []
        try:
            if self.cf.CFGetTypeID(ref) != self.arr_tid:
                return []
            count = int(self.cf.CFArrayGetCount(ref))
            items: List[int] = []
            for idx in range(count):
                child = self.cf.CFArrayGetValueAtIndex(ref, idx)
                if child:
                    self.retain(child)
                    items.append(int(child))
            return items
        finally:
            self.release(ref)

    def perform_action(self, el: int, action: str) -> int:
        return int(self.app_svc.AXUIElementPerformAction(el, self.const_cfstr(action)))

    def set_str_attr(self, el: int, name: str, value: str) -> int:
        cf_val = self.make_cfstr(value)
        if not cf_val:
            return kAXErrorCannotComplete
        try:
            return int(self.app_svc.AXUIElementSetAttributeValue(el, self.const_cfstr(name), cf_val))
        finally:
            self.release(cf_val)

    def set_bool_attr(self, el: int, name: str, value: bool) -> int:
        cf_bool = self.k_cf_boolean_true if value else self.k_cf_boolean_false
        if not cf_bool:
            return kAXErrorCannotComplete
        return int(self.app_svc.AXUIElementSetAttributeValue(el, self.const_cfstr(name), cf_bool))

    def layer0_windows(self, *, limit: int = 20) -> List[Tuple[int, int]]:
        """Return on-screen layer-0 `(window_number, owner_pid)` pairs in front-to-back z-order."""
        # kCGWindowListOptionOnScreenOnly (1) | kCGWindowListExcludeDesktopElements (16) = 17
        arr = self.cg.CGWindowListCopyWindowInfo(17, 0)
        if not arr:
            return []
        k_layer = self.const_cfstr("kCGWindowLayer")
        k_num = self.const_cfstr("kCGWindowNumber")
        k_pid = self.const_cfstr("kCGWindowOwnerPID")
        kCFNumberSInt32Type = 3
        out: List[Tuple[int, int]] = []
        try:
            count = int(self.cf.CFArrayGetCount(arr))
            for idx in range(count):
                entry = self.cf.CFArrayGetValueAtIndex(arr, idx)
                if not entry:
                    continue
                layer_ref = self.cf.CFDictionaryGetValue(entry, k_layer)
                num_ref = self.cf.CFDictionaryGetValue(entry, k_num)
                pid_ref = self.cf.CFDictionaryGetValue(entry, k_pid)
                layer = ctypes.c_int32(0)
                wnum = ctypes.c_int32(0)
                opid = ctypes.c_int32(0)
                if layer_ref:
                    self.cf.CFNumberGetValue(layer_ref, kCFNumberSInt32Type, ctypes.byref(layer))
                if layer.value != 0:
                    continue
                if num_ref:
                    self.cf.CFNumberGetValue(num_ref, kCFNumberSInt32Type, ctypes.byref(wnum))
                if pid_ref:
                    self.cf.CFNumberGetValue(pid_ref, kCFNumberSInt32Type, ctypes.byref(opid))
                if opid.value > 0:
                    out.append((int(wnum.value), int(opid.value)))
                    if len(out) >= limit:
                        break
        finally:
            self.release(arr)
        return out

    def _nsworkspace_frontmost_pid(self) -> int:
        """Query `NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier` in-process (zero IPC)."""
        if not self._cls_ns_workspace:
            return -1
        pool = self.objc.objc_autoreleasePoolPush()
        try:
            ws = self._msg_id_0(self._cls_ns_workspace, self._sel_shared_workspace)
            if not ws:
                return -1
            front_app = self._msg_id_0(ws, self._sel_frontmost_app)
            if not front_app:
                return -1
            pid = int(self._msg_i_0(front_app, self._sel_process_identifier))
            return pid if pid > 0 else -1
        except Exception:
            return -1
        finally:
            self.objc.objc_autoreleasePoolPop(pool)

    def is_pid_frontmost(self, pid: int) -> bool:
        if pid <= 0:
            return False
        ws_pid = self._nsworkspace_frontmost_pid()
        if ws_pid > 0:
            return ws_pid == int(pid)
        app = self.app_svc.AXUIElementCreateApplication(int(pid))
        if not app:
            return False
        try:
            self.set_timeout(app, 0.2)
            return self.attr_bool(app, "AXFrontmost") is True
        finally:
            self.release(app)

    def get_frontmost_pid(self, windows: Optional[Sequence[Tuple[int, int]]] = None) -> int:
        """Identify the live frontmost application PID without spawning subprocesses."""
        ws_pid = self._nsworkspace_frontmost_pid()
        if ws_pid > 0:
            return ws_pid
        pool = list(windows) if windows is not None else self.layer0_windows(limit=12)
        seen: set[int] = set()
        for _, opid in pool:
            if opid in seen:
                continue
            seen.add(opid)
            if self.is_pid_frontmost(opid):
                return opid
        return -1

    def activate_pid(self, pid: int) -> bool:
        """
        Hand keyboard focus back to `pid` via `NSRunningApplication.activateWithOptions:` AND
        Accessibility `AXFrontmost = True` fallback (essential on macOS 14+ Cooperative Activation).
        """
        if pid <= 0:
            return False
        ok = False
        if self._cls_ns_running_app:
            pool = self.objc.objc_autoreleasePoolPush()
            try:
                nsapp = self._msg_id_i(self._cls_ns_running_app, self._sel_running_app_for_pid, int(pid))
                if nsapp:
                    # NSApplicationActivateIgnoringOtherApps = 1 << 1 = 2
                    ok = bool(self._msg_bool_ulong(nsapp, self._sel_activate_with_options, 2))
            finally:
                self.objc.objc_autoreleasePoolPop(pool)
        if not ok or self._nsworkspace_frontmost_pid() != int(pid):
            app = self.app_svc.AXUIElementCreateApplication(int(pid))
            if app:
                try:
                    self.set_timeout(app, 0.25)
                    if self.set_bool_attr(app, "AXFrontmost", True) == kAXErrorSuccess:
                        ok = True
                finally:
                    self.release(app)
        return ok

    def _has_windowserver_session(self) -> bool:
        if self._ws_session_cached is not None:
            return self._ws_session_cached
        if not self._has_cg_session_check:
            self._ws_session_cached = True
            return True
        try:
            sess = self.cg.CGSessionCopyCurrentDictionary()
            if sess:
                self.release(sess)
                self._ws_session_cached = True
            else:
                self._ws_session_cached = False
        except Exception:
            self._ws_session_cached = False
        return self._ws_session_cached

    def _iokit_hid_idle_seconds(self) -> Optional[float]:
        if self.iokit is None:
            return None
        entry = 0
        prop = 0
        try:
            matching = self.iokit.IOServiceMatching(b"IOHIDSystem")
            if not matching:
                return None
            # IOServiceGetMatchingService consumes `matching` reference automatically.
            entry = int(self.iokit.IOServiceGetMatchingService(0, matching) or 0)
            if not entry:
                return None
            key_ref = self.const_cfstr("HIDIdleTime")
            prop = int(self.iokit.IORegistryEntryCreateCFProperty(entry, key_ref, None, 0) or 0)
            if not prop:
                return None
            tid = self.cf.CFGetTypeID(prop)
            if tid == self.num_tid:
                ns = ctypes.c_int64(0)
                # kCFNumberSInt64Type = 4
                if self.cf.CFNumberGetValue(prop, 4, ctypes.byref(ns)) and ns.value >= 0:
                    return float(ns.value) / 1_000_000_000.0
            elif tid == self.data_tid:
                length = int(self.cf.CFDataGetLength(prop))
                if length >= 8:
                    ptr = self.cf.CFDataGetBytePtr(prop)
                    if ptr:
                        raw_ns = ctypes.c_uint64.from_address(int(ptr)).value
                        return float(raw_ns) / 1_000_000_000.0
            return None
        except Exception:
            return None
        finally:
            if prop:
                try:
                    self.release(prop)
                except Exception:
                    pass
            if entry:
                try:
                    self.iokit.IOObjectRelease(entry)
                except Exception:
                    pass

    def _cg_combined_idle_seconds(self) -> Optional[float]:
        if not self._has_windowserver_session():
            return None
        try:
            # kCGEventSourceStateCombinedSessionState = 0, kCGAnyInputEventType = 0xFFFFFFFF
            sec = float(self.cg.CGEventSourceSecondsSinceLastEventType(0, 0xFFFFFFFF))
            if sec >= 0.0:
                return sec
        except Exception:
            pass
        return None

    def human_idle_seconds(self) -> float:
        """
        Return minimum idle time across `CombinedSessionState (0)` and `IOKit IOHIDSystem/HIDIdleTime`,
        immunizing FocusGuard against the macOS 27 `.hidSystemState` freeze regression.
        """
        samples: List[float] = []
        iokit_sec = self._iokit_hid_idle_seconds()
        if iokit_sec is not None and iokit_sec >= 0.0:
            samples.append(iokit_sec)
        cg_sec = self._cg_combined_idle_seconds()
        if cg_sec is not None and (cg_sec > 0.0 or not samples):
            samples.append(cg_sec)
        if not samples:
            return 999.0
        return min(samples)

    def input_event_counter_sum(self) -> int:
        """
        Sum hardware/session input counters in `CombinedSessionState (0)` across:
        leftMouseDown(1) + rightMouseDown(3) + otherMouseDown(25) + keyDown(10) + flagsChanged(12).
        """
        if not self._has_windowserver_session():
            return 0
        total = 0
        try:
            for ev_type in (1, 3, 25, 10, 12):
                total += int(self.cg.CGEventSourceCounterForEventType(0, ev_type))
        except Exception:
            return 0
        return total

    def _cf_to_py(self, ref: Optional[int], *, _depth: int = 0) -> Any:
        """Convert nested CoreFoundation plist containers (String/Number/Boolean/Array/Dict) into Python values."""
        if not ref or _depth > 8:
            return None
        tid = self.cf.CFGetTypeID(ref)
        if tid == self.str_tid:
            length = int(self.cf.CFStringGetLength(ref))
            if length <= 0:
                return ""
            max_bytes = int(self.cf.CFStringGetMaximumSizeForEncoding(length, kCFStringEncodingUTF8)) + 1
            buf = ctypes.create_string_buffer(max(64, max_bytes))
            if self.cf.CFStringGetCString(ref, buf, len(buf), kCFStringEncodingUTF8):
                return buf.value.decode("utf-8", errors="replace")
            return ""
        if tid == self.bool_tid:
            return bool(self.cf.CFBooleanGetValue(ref))
        if tid == self.num_tid:
            val = ctypes.c_int64(0)
            if self.cf.CFNumberGetValue(ref, 4, ctypes.byref(val)):
                return int(val.value)
            return 0
        if tid == self.arr_tid:
            cnt = int(self.cf.CFArrayGetCount(ref))
            return [
                self._cf_to_py(self.cf.CFArrayGetValueAtIndex(ref, idx), _depth=_depth + 1)
                for idx in range(max(0, cnt))
            ]
        if tid == self.dict_tid:
            cnt = int(self.cf.CFDictionaryGetCount(ref))
            if cnt <= 0:
                return {}
            keys = (ctypes.c_void_p * cnt)()
            vals = (ctypes.c_void_p * cnt)()
            self.cf.CFDictionaryGetKeysAndValues(ref, keys, vals)
            out: Dict[Any, Any] = {}
            for idx in range(cnt):
                k = self._cf_to_py(keys[idx], _depth=_depth + 1)
                if k is not None:
                    out[k] = self._cf_to_py(vals[idx], _depth=_depth + 1)
            return out
        return None

    def window_id_for_element(self, win_ref: int) -> Optional[int]:
        """
        Resolve `CGWindowID` for an `AXWindow` element in O(1):
          1. Query `AXWindowNumber` attribute via Accessibility;
          2. Fall back to `ApplicationServices._AXUIElementGetWindow`.
        """
        if not win_ref:
            return None
        try:
            wnum = self.attr_int(win_ref, "AXWindowNumber")
            if wnum is not None and int(wnum) > 0:
                return int(wnum)
        except Exception:
            pass
        if self._ax_get_window is not None:
            try:
                wid = ctypes.c_uint32(0)
                if int(self._ax_get_window(win_ref, ctypes.byref(wid))) == kAXErrorSuccess and wid.value > 0:
                    return int(wid.value)
            except Exception:
                pass
        return None

    def _query_managed_display_spaces(self) -> Optional[List[Dict[str, Any]]]:
        """Query SkyLight `CGSCopyManagedDisplaySpaces(conn)` and decode into Python dicts."""
        if not self._has_windowserver_session():
            return None
        if self._cgs_main_conn is None or self._cgs_copy_managed_display_spaces is None:
            return None
        arr_ref = 0
        try:
            conn = int(self._cgs_main_conn())
            if conn <= 0:
                return None
            arr_ref = int(self._cgs_copy_managed_display_spaces(conn) or 0)
            if not arr_ref:
                return None
            parsed = self._cf_to_py(arr_ref)
            if isinstance(parsed, list):
                return [d for d in parsed if isinstance(d, dict)]
            return None
        except Exception:
            return None
        finally:
            if arr_ref:
                try:
                    self.release(arr_ref)
                except Exception:
                    pass

    def _query_active_space_ids_and_fullscreen(self) -> Tuple[Optional[set[int]], List[Dict[str, Any]]]:
        """
        Return `(active_space_ids, active_fullscreen_spaces)` across all managed displays.
        `active_fullscreen_spaces` records displays currently showing a `type == 4` Fullscreen Space.
        """
        displays = self._query_managed_display_spaces()
        active_ids: set[int] = set()
        fullscreen_spaces: List[Dict[str, Any]] = []

        if displays:
            conn = int(self._cgs_main_conn()) if self._cgs_main_conn is not None else 0
            for disp in displays:
                cur_sid = 0
                cur_obj = disp.get("Current Space")
                if isinstance(cur_obj, dict):
                    raw_id = cur_obj.get("id64") or cur_obj.get("ManagedSpaceID")
                    if isinstance(raw_id, int) and raw_id > 0:
                        cur_sid = int(raw_id)
                disp_uuid = str(disp.get("Display Identifier") or "").strip()
                if cur_sid <= 0 and conn > 0 and disp_uuid and self._cgs_get_current_space is not None:
                    cf_uuid = self.make_cfstr(disp_uuid)
                    if cf_uuid:
                        try:
                            cur_sid = int(self._cgs_get_current_space(conn, cf_uuid) or 0)
                        finally:
                            self.release(cf_uuid)
                if cur_sid > 0:
                    active_ids.add(cur_sid)
                spaces_list = disp.get("Spaces")
                if isinstance(spaces_list, list):
                    for sp in spaces_list:
                        if not isinstance(sp, dict):
                            continue
                        sid = sp.get("id64") or sp.get("ManagedSpaceID")
                        sp_type = sp.get("type")
                        if sp_type == 4 and isinstance(sid, int) and sid > 0 and (cur_sid <= 0 or sid == cur_sid):
                            fullscreen_spaces.append(
                                {
                                    "space_id": int(sid),
                                    "display_uuid": disp_uuid,
                                    "pid": sp.get("pid"),
                                    "owner": sp.get("owner"),
                                }
                            )
            if active_ids:
                return active_ids, fullscreen_spaces

        # Fallback: main display UUID -> CGSManagedDisplayGetCurrentSpace
        if (
            self._has_windowserver_session()
            and self._cgs_main_conn is not None
            and self._cgs_get_current_space is not None
            and self._cg_display_create_uuid is not None
        ):
            uuid_ref = 0
            uuid_str_ref = 0
            try:
                conn = int(self._cgs_main_conn())
                if conn > 0:
                    main_did = int(self.cg.CGMainDisplayID())
                    uuid_ref = int(self._cg_display_create_uuid(main_did) or 0)
                    if uuid_ref:
                        uuid_str_ref = int(self.cf.CFUUIDCreateString(None, uuid_ref) or 0)
                        if uuid_str_ref:
                            sid = int(self._cgs_get_current_space(conn, uuid_str_ref) or 0)
                            if sid > 0:
                                return {sid}, fullscreen_spaces
            except Exception:
                pass
            finally:
                if uuid_str_ref:
                    self.release(uuid_str_ref)
                if uuid_ref:
                    self.release(uuid_ref)
        return None, fullscreen_spaces

    def is_window_on_current_space(self, window_id: int) -> Optional[bool]:
        """
        Pure in-process Space membership check via SkyLight `CGSCopySpacesForWindows(conn, 0x17, [window_id])`.
        Passes mask `0x17` (`0x7 | 0x10`) so Fullscreen Spaces (`type == 4`) are included.
        Returns `None` if SkyLight is unavailable or inconclusive so callers fall back to `cua-driver`.
        """
        wid_int = int(window_id or 0)
        if wid_int <= 0 or not self._has_windowserver_session():
            return None
        if (
            self._cgs_main_conn is None
            or self._cgs_copy_spaces_for_windows is None
            or self._cf_type_array_callbacks is None
        ):
            return None
        active_spaces, _ = self._query_active_space_ids_and_fullscreen()
        if not active_spaces:
            return None
        num_ref = 0
        wids_arr = 0
        spaces_ref = 0
        try:
            conn = int(self._cgs_main_conn())
            if conn <= 0:
                return None
            c_wid = ctypes.c_int32(wid_int)
            # kCFNumberSInt32Type = 3
            num_ref = int(self.cf.CFNumberCreate(None, 3, ctypes.byref(c_wid)) or 0)
            if not num_ref:
                return None
            items = (ctypes.c_void_p * 1)(num_ref)
            wids_arr = int(self.cf.CFArrayCreate(None, items, 1, self._cf_type_array_callbacks) or 0)
            if not wids_arr:
                return None

            window_spaces: List[int] = []
            for mask in (0x17, 0x7):
                spaces_ref = int(self._cgs_copy_spaces_for_windows(conn, mask, wids_arr) or 0)
                if spaces_ref:
                    try:
                        parsed = self._cf_to_py(spaces_ref)
                        if isinstance(parsed, list):
                            window_spaces = [int(x) for x in parsed if isinstance(x, int) and x > 0]
                    finally:
                        self.release(spaces_ref)
                        spaces_ref = 0
                if window_spaces:
                    break

            if not window_spaces:
                return None
            return any(sid in active_spaces for sid in window_spaces)
        except Exception:
            return None
        finally:
            if spaces_ref:
                self.release(spaces_ref)
            if wids_arr:
                self.release(wids_arr)
            if num_ref:
                self.release(num_ref)

    def _copy_assertions_by_process_dict(self) -> Optional[Dict[Any, Any]]:
        """Invoke public IOKit `IOPMCopyAssertionsByProcess` and safely release the returned `CFDictionary`."""
        if self._iopm_copy_assertions_by_process is None:
            return None
        out_dict = ctypes.c_void_p()
        try:
            rc = int(self._iopm_copy_assertions_by_process(ctypes.byref(out_dict)))
            if rc != 0 or not out_dict.value:
                return None
            parsed = self._cf_to_py(int(out_dict.value))
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
        finally:
            if out_dict.value:
                try:
                    self.release(int(out_dict.value))
                except Exception:
                    pass

    def is_display_sleep_prevented(self) -> Tuple[bool, Optional[str]]:
        """
        Inspect public IOKit `IOPMCopyAssertionsByProcess` (zero TCC, zero private API) for active
        `PreventUserIdleDisplaySleep` or `NoDisplaySleepAssertion` assertions held by media/user apps
        (excluding unrelated system background daemons).
        """
        try:
            by_proc = self._copy_assertions_by_process_dict()
            if not by_proc:
                return False, None
            my_pid = os.getpid()
            for raw_pid, assertions in by_proc.items():
                if not isinstance(assertions, list):
                    continue
                owner_pid = 0
                try:
                    owner_pid = int(raw_pid)
                except Exception:
                    owner_pid = 0
                if owner_pid == my_pid:
                    continue
                for item in assertions:
                    if not isinstance(item, dict):
                        continue
                    atype = str(item.get("AssertType") or item.get("AssertionType") or "").strip()
                    true_type = str(item.get("AssertionTrueType") or "").strip()
                    if atype not in _VIDEO_DISPLAY_ASSERTION_TYPES and true_type not in _VIDEO_DISPLAY_ASSERTION_TYPES:
                        continue
                    level = item.get("AssertLevel")
                    if level is None:
                        level = item.get("AssertionLevel")
                    if isinstance(level, int) and level <= 0:
                        continue
                    proc_name = str(item.get("Process Name") or item.get("AssertProcessName") or "").strip()
                    aname = str(item.get("AssertName") or item.get("AssertionName") or "").strip()
                    on_behalf = item.get("AssertionOnBehalfOfPID") or item.get("CreatedForPID")
                    proc_low = proc_name.lower()
                    aname_low = aname.lower()
                    if not on_behalf and (
                        proc_low in _SYSTEM_DISPLAY_ASSERTION_DAEMONS
                        or aname_low.startswith("cua driver:")
                    ):
                        continue
                    eff_type = atype if atype in _VIDEO_DISPLAY_ASSERTION_TYPES else true_type
                    who = proc_name or (f"pid:{owner_pid}" if owner_pid > 0 else "unknown")
                    detail = f"{who} ({eff_type}: {aname})" if aname else f"{who} ({eff_type})"
                    return True, detail
            return False, None
        except Exception:
            return False, None

    def is_fullscreen_video_active(self) -> Tuple[bool, Optional[str]]:
        """
        Detect active fullscreen video playback preventing display sleep via public IOKit
        `IOPMCopyAssertionsByProcess` cross-checked against active SkyLight `type == 4`
        Fullscreen Spaces (so desktop apps holding `NoDisplaySleepAssertion` on a regular
        Desktop Space do not false-positive; falls back to assertion-only if SkyLight is unavailable).
        """
        prevented, reason = self.is_display_sleep_prevented()
        if not prevented:
            return False, None
        try:
            active_spaces, fs_spaces = self._query_active_space_ids_and_fullscreen()
            if fs_spaces:
                owners = [str(s.get("owner") or s.get("pid") or "").strip() for s in fs_spaces]
                owners = [o for o in owners if o]
                fs_tag = f"fullscreen_space={','.join(owners)}" if owners else "fullscreen_space=type4"
                return True, f"{reason} [{fs_tag}]" if reason else fs_tag
            if active_spaces:
                # SkyLight topology succeeded and confirmed no display is in an active type==4 Fullscreen Space.
                return False, None
        except Exception:
            pass
        return True, reason


def _ax_human_idle_seconds(ax: Any) -> float:
    fn = getattr(ax, "human_idle_seconds", None)
    if callable(fn):
        try:
            return float(fn())
        except Exception:
            return 999.0
    return 999.0


def _ax_input_counter_sum(ax: Any) -> int:
    fn = getattr(ax, "input_event_counter_sum", None)
    if callable(fn):
        try:
            return int(fn())
        except Exception:
            return 0
    return 0


class _FocusGuard:
    """
    Causality-verified FocusGuard:
    Captures the user's frontmost app and layer-0 window stack above Gemini.app before
    touching Gemini.app UI, tracks actual mutating AX operations (`mutating_op`), and
    restores z-order + keyboard focus ONLY when an AX mutation causally raised Gemini
    without concurrent human input — never bouncing a user who manually switched to Gemini.
    """

    def __init__(self, ax: _AXLib, gemini_pid: int) -> None:
        self.ax = ax
        self.gemini_pid = int(gemini_pid)
        self.prior_front_pid: int = -1
        self._prior_app: Optional[int] = None
        self._prior_win: Optional[int] = None
        # Non-frontmost windows that were strictly above Gemini, top-to-bottom: [(app_ref, win_ref)]
        self._above_windows: List[Tuple[int, int]] = []
        self._has_mutated: bool = False
        self._caused_focus_steal: bool = False
        self._disarmed_by_user: bool = False
        self._pushed_on_stack: bool = False
        self._last_input_ticks: int = _ax_input_counter_sum(self.ax)
        self._last_mutation_mono: float = 0.0
        self._capture()
        if self.prior_front_pid <= 0:
            self._disarmed_by_user = True

    def update_gemini_pid(self, new_pid: int) -> None:
        """Update tracked Gemini PID (e.g. across an app-restarting account switch) without losing `prior_front_pid`."""
        np = int(new_pid)
        if np > 0:
            self.gemini_pid = np

    def _capture_app_window(self, pid: int, *, prefer_focused: bool) -> Tuple[Optional[int], Optional[int]]:
        app = self.ax.app_svc.AXUIElementCreateApplication(int(pid))
        if not app:
            return None, None
        self.ax.set_timeout(app, 0.25)
        first_attr = "AXFocusedWindow" if prefer_focused else "AXMainWindow"
        second_attr = "AXMainWindow" if prefer_focused else "AXFocusedWindow"
        win = self.ax.attr_raw(app, first_attr) or self.ax.attr_raw(app, second_attr)
        if not win:
            self.ax.release(app)
            return None, None
        return int(app), int(win)

    def _capture(self) -> None:
        try:
            windows = self.ax.layer0_windows(limit=16)
            front_pid = self.ax.get_frontmost_pid(windows)
            if front_pid <= 0 or front_pid == self.gemini_pid:
                return
            self.prior_front_pid = front_pid
            self._prior_app, self._prior_win = self._capture_app_window(front_pid, prefer_focused=True)

            # Record distinct non-frontmost apps strictly above Gemini in z-order (e.g. split-screen sibling).
            seen_pids: set[int] = {front_pid, self.gemini_pid}
            for _, opid in windows:
                if opid == self.gemini_pid:
                    break
                if opid in seen_pids:
                    continue
                seen_pids.add(opid)
                app_ref, win_ref = self._capture_app_window(opid, prefer_focused=False)
                if app_ref and win_ref:
                    self._above_windows.append((app_ref, win_ref))
                    if len(self._above_windows) >= 3:
                        break
        except Exception:
            self.prior_front_pid = -1
            self.close()

    def _is_gemini_above_pid(self, target_pid: int, windows: Sequence[Tuple[int, int]]) -> bool:
        gemini_idx: Optional[int] = None
        target_idx: Optional[int] = None
        for idx, (_, opid) in enumerate(windows):
            if opid == self.gemini_pid and gemini_idx is None:
                gemini_idx = idx
            if opid == target_pid and target_idx is None:
                target_idx = idx
        if gemini_idx is None:
            return False
        if target_idx is None:
            return gemini_idx == 0
        return gemini_idx < target_idx

    @contextlib.contextmanager
    def mutating_op(self):
        """
        Bracket an AX UI-mutating operation (`AXPress`, `AXSetAttributeValue`, menu open, dialog confirm).
        Distinguishes manual user switches to Gemini.app from causal AX focus steals (including
        delayed AppKit runloop raises from async NSMenu / Settings / NSOpenPanel with zero user input).
        """
        pre_front = -1
        pre_ticks = self._last_input_ticks
        if not self._disarmed_by_user and self.prior_front_pid > 0:
            try:
                pre_front = self.ax.get_frontmost_pid()
                pre_ticks = _ax_input_counter_sum(self.ax)
                if pre_front == self.gemini_pid and not self._caused_focus_steal:
                    pre_idle = _ax_human_idle_seconds(self.ax)
                    if not self._has_mutated or pre_ticks != self._last_input_ticks or pre_idle < 0.20:
                        self._disarmed_by_user = True
                    else:
                        self._caused_focus_steal = True
            except Exception:
                pass
        self._has_mutated = True
        try:
            yield self
        finally:
            self._last_mutation_mono = time.monotonic()
            if not self._disarmed_by_user and self.prior_front_pid > 0:
                try:
                    post_front = self.ax.get_frontmost_pid()
                    post_ticks = _ax_input_counter_sum(self.ax)
                    post_idle = _ax_human_idle_seconds(self.ax)
                    self._last_input_ticks = post_ticks
                    if post_ticks != pre_ticks and post_front == self.gemini_pid:
                        self._disarmed_by_user = True
                    elif pre_front != self.gemini_pid:
                        wins = self.ax.layer0_windows(limit=16)
                        gemini_jumped = (
                            post_front == self.gemini_pid
                            or self._is_gemini_above_pid(self.prior_front_pid, wins)
                        )
                        if gemini_jumped:
                            if post_ticks == pre_ticks and post_idle >= 0.20:
                                self._caused_focus_steal = True
                            elif post_front == self.gemini_pid and post_idle < 0.20:
                                self._disarmed_by_user = True
                except Exception:
                    pass

    def restore(self, *, only_if_gemini_raised: bool = False) -> bool:
        if self._disarmed_by_user or self.prior_front_pid <= 0:
            return False
        try:
            if only_if_gemini_raised:
                if not self._has_mutated:
                    return False
                if not self._caused_focus_steal:
                    # Allow catching a delayed post-mutation AppKit raise (<= 1.0s after our mutation)
                    # strictly when zero human input occurred since the mutation and idle >= 0.20s.
                    cur_ticks = _ax_input_counter_sum(self.ax)
                    cur_idle = _ax_human_idle_seconds(self.ax)
                    within_async_window = (
                        self._last_mutation_mono > 0.0
                        and (time.monotonic() - self._last_mutation_mono) <= 1.0
                    )
                    if not within_async_window or cur_ticks != self._last_input_ticks or cur_idle < 0.20:
                        if self.ax.is_pid_frontmost(self.gemini_pid) and (
                            cur_ticks != self._last_input_ticks or cur_idle < 0.20
                        ):
                            self._disarmed_by_user = True
                        return False
                    wins_delayed = self.ax.layer0_windows(limit=16)
                    if not self._is_gemini_above_pid(self.prior_front_pid, wins_delayed) and not self.ax.is_pid_frontmost(
                        self.gemini_pid
                    ):
                        return False
                    self._caused_focus_steal = True
                if self.ax.is_pid_frontmost(self.gemini_pid) and _ax_human_idle_seconds(self.ax) < 0.20:
                    self._disarmed_by_user = True
                    return False
                wins = self.ax.layer0_windows(limit=16)
                gemini_raised = self._is_gemini_above_pid(self.prior_front_pid, wins)
                if not gemini_raised and not self.ax.is_pid_frontmost(self.gemini_pid):
                    return False
            else:
                if self.ax.is_pid_frontmost(self.gemini_pid) and _ax_human_idle_seconds(self.ax) < 0.20:
                    self._disarmed_by_user = True
                    return False

            # Never yank the user away if they deliberately switched to a third app during the operation.
            prior_is_front = self.ax.is_pid_frontmost(self.prior_front_pid)
            gemini_is_front = self.ax.is_pid_frontmost(self.gemini_pid)
            if not prior_is_front and not gemini_is_front:
                # Only demote Gemini if it jumped above the user's newly chosen third app.
                wins = self.ax.layer0_windows(limit=16)
                new_front = self.ax.get_frontmost_pid(wins)
                if new_front > 0 and new_front != self.gemini_pid and self._is_gemini_above_pid(new_front, wins):
                    new_app, new_win = self._capture_app_window(new_front, prefer_focused=True)
                    try:
                        self.ax.activate_pid(new_front)
                        if new_win:
                            set_bool_fn = getattr(self.ax, "set_bool_attr", None)
                            if callable(set_bool_fn):
                                try:
                                    set_bool_fn(new_win, "AXMain", True)
                                except Exception:
                                    pass
                            self.ax.perform_action(new_win, "AXRaise")
                    finally:
                        self.ax.release(new_win)
                        self.ax.release(new_app)
                return False

            # 1. Restore non-frontmost windows that were strictly above Gemini (bottom-to-top, no activation).
            for _, win_ref in reversed(self._above_windows):
                try:
                    self.ax.perform_action(win_ref, "AXRaise")
                except Exception:
                    pass

            # 2. Activate target app FIRST, then promote `_prior_win` (`AXMain = True` + `AXRaise`)
            #    so multi-window apps never bring a sibling non-target window in front.
            self.ax.activate_pid(self.prior_front_pid)
            if self._prior_win:
                set_bool_fn = getattr(self.ax, "set_bool_attr", None)
                if callable(set_bool_fn):
                    try:
                        set_bool_fn(self._prior_win, "AXMain", True)
                    except Exception:
                        pass
                self.ax.perform_action(self._prior_win, "AXRaise")
            return True
        except Exception:
            return False

    def restore_after_window_close(
        self,
        *,
        only_if_gemini_raised: bool = False,
        settle_sec: float = 0.14,
        interval_sec: float = 0.03,
    ) -> bool:
        """
        Restore focus immediately AND guard briefly against macOS AppKit asynchronously re-activating
        Gemini.app's main window on the next runloop tick after closing Settings / NSOpenPanel / AXSheet.
        """
        if self._disarmed_by_user or self.prior_front_pid <= 0:
            return False
        base_ticks = _ax_input_counter_sum(self.ax)
        restored = self.restore(only_if_gemini_raised=only_if_gemini_raised)
        if self._disarmed_by_user or self.prior_front_pid <= 0 or settle_sec <= 0:
            return restored
        deadline = time.monotonic() + float(settle_sec)
        while time.monotonic() < deadline:
            if self._disarmed_by_user or _ax_input_counter_sum(self.ax) != base_ticks:
                break
            time.sleep(min(interval_sec, max(0.005, deadline - time.monotonic())))
            if self._disarmed_by_user or _ax_input_counter_sum(self.ax) != base_ticks:
                break
            try:
                prior_front = self.ax.is_pid_frontmost(self.prior_front_pid)
                gemini_front = self.ax.is_pid_frontmost(self.gemini_pid)
                if not prior_front and not gemini_front:
                    # User switched to a third app — stop polling immediately
                    break
                if gemini_front and _ax_human_idle_seconds(self.ax) < 0.20:
                    self._disarmed_by_user = True
                    break
                wins = self.ax.layer0_windows(limit=16)
                if gemini_front or self._is_gemini_above_pid(self.prior_front_pid, wins):
                    if self.restore(only_if_gemini_raised=False):
                        restored = True
            except Exception:
                break
        return restored

    def close(self) -> None:
        self.ax.release(self._prior_win)
        self.ax.release(self._prior_app)
        self._prior_win = None
        self._prior_app = None
        for app_ref, win_ref in self._above_windows:
            self.ax.release(win_ref)
            self.ax.release(app_ref)
        self._above_windows.clear()

    def __enter__(self) -> "_FocusGuard":
        stack: Optional[List["_FocusGuard"]] = getattr(_FOCUS_GUARD_LOCAL, "stack", None)
        if stack is None:
            stack = []
            _FOCUS_GUARD_LOCAL.stack = stack
        if self not in stack:
            stack.append(self)
            self._pushed_on_stack = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._pushed_on_stack:
            stack: Optional[List["_FocusGuard"]] = getattr(_FOCUS_GUARD_LOCAL, "stack", None)
            if stack:
                if stack[-1] is self:
                    stack.pop()
                elif self in stack:
                    stack.remove(self)
            self._pushed_on_stack = False
        self.close()


_FOCUS_GUARD_LOCAL = threading.local()


class _BorrowedFocusGuard:
    """Non-owning wrapper around an active session-wide `_FocusGuard` so nested calls never clobber `prior_front_pid`."""

    def __init__(self, inner: _FocusGuard) -> None:
        self._inner = inner

    @property
    def prior_front_pid(self) -> int:
        return self._inner.prior_front_pid

    @property
    def _has_mutated(self) -> bool:
        return self._inner._has_mutated

    @property
    def _caused_focus_steal(self) -> bool:
        return self._inner._caused_focus_steal

    @property
    def _disarmed_by_user(self) -> bool:
        return self._inner._disarmed_by_user

    def mutating_op(self):
        return self._inner.mutating_op()

    def update_gemini_pid(self, new_pid: int) -> None:
        self._inner.update_gemini_pid(new_pid)

    def restore(self, *, only_if_gemini_raised: bool = False) -> bool:
        return self._inner.restore(only_if_gemini_raised=only_if_gemini_raised)

    def restore_after_window_close(
        self,
        *,
        only_if_gemini_raised: bool = False,
        settle_sec: float = 0.14,
        interval_sec: float = 0.03,
    ) -> bool:
        return self._inner.restore_after_window_close(
            only_if_gemini_raised=only_if_gemini_raised,
            settle_sec=settle_sec,
            interval_sec=interval_sec,
        )

    def close(self) -> None:
        pass

    def __enter__(self) -> "_BorrowedFocusGuard":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        pass


def _current_session_focus_guard() -> Optional[_FocusGuard]:
    stack: Optional[List[_FocusGuard]] = getattr(_FOCUS_GUARD_LOCAL, "stack", None)
    if stack:
        return stack[-1]
    return None


def _acquire_focus_guard(ax: _AXLib, gemini_pid: int) -> Union[_FocusGuard, _BorrowedFocusGuard]:
    """
    Reuse the active thread-local session `_FocusGuard` if one is already open (preserving the
    user's original `prior_front_pid` across multi-step UI chains), or create a standalone one.
    """
    active = _current_session_focus_guard()
    if active is not None:
        active.update_gemini_pid(gemini_pid)
        return _BorrowedFocusGuard(active)
    return _FocusGuard(ax, gemini_pid)


def update_active_focus_guard_pid(new_pid: int) -> None:
    """Update the ambient session `_FocusGuard`'s Gemini PID after an app-restarting account switch."""
    active = _current_session_focus_guard()
    if active is not None:
        active.update_gemini_pid(new_pid)


def restore_active_focus_guard(*, only_if_gemini_raised: bool = True, settle_sec: float = 0.0) -> bool:
    """Best-effort restore via the ambient session `_FocusGuard` if one is currently active."""
    active = _current_session_focus_guard()
    if active is None:
        return False
    if settle_sec > 0:
        return active.restore_after_window_close(only_if_gemini_raised=only_if_gemini_raised, settle_sec=settle_sec)
    return active.restore(only_if_gemini_raised=only_if_gemini_raised)


@contextlib.contextmanager
def active_focus_guard_mutating_op():
    """
    Bracket external UI-mutating calls (e.g. `cua-driver` `click`/`type_text`/`set_window_frame`)
    with the ambient `session_focus_guard`'s `mutating_op()` when one is active.
    """
    active = _current_session_focus_guard()
    if active is not None:
        with active.mutating_op():
            yield active
    else:
        yield None


@contextlib.contextmanager
def session_focus_guard(gemini_pid: int):
    """
    Session-wide outer `_FocusGuard` for an entire `dispatch_lock()` critical section.
    Captures `prior_front_pid` ONCE before any Gemini.app UI interaction begins so intermediate
    menus, popovers, Settings windows, NSOpenPanels, or account-switch restarts can never
    overwrite `prior_front_pid` with `-1` and strand Gemini.app in the foreground.
    """
    existing = _current_session_focus_guard()
    if existing is not None:
        existing.update_gemini_pid(gemini_pid)
        yield existing
        return

    ax = _get_ax()
    if ax is None or not ax.is_trusted():
        yield None
        return

    fg = _FocusGuard(ax, gemini_pid)
    stack: List[_FocusGuard] = getattr(_FOCUS_GUARD_LOCAL, "stack", None)
    if stack is None:
        stack = []
        _FOCUS_GUARD_LOCAL.stack = stack
    stack.append(fg)
    try:
        yield fg
    finally:
        try:
            if stack and stack[-1] is fg:
                stack.pop()
            elif fg in stack:
                stack.remove(fg)
        finally:
            try:
                fg.restore(only_if_gemini_raised=True)
            finally:
                fg.close()


_AX_SINGLETON: Optional[_AXLib] = None
_AX_INIT_LOCK = threading.Lock()


def _get_ax() -> Optional[_AXLib]:
    if sys.platform != "darwin":
        return None
    if os.environ.get("GEMINI_DELEGATE_DISABLE_NATIVE_AX", "").strip().lower() in ("1", "true", "yes"):
        return None
    global _AX_SINGLETON
    with _AX_INIT_LOCK:
        if _AX_SINGLETON is None:
            try:
                _AX_SINGLETON = _AXLib()
            except Exception:
                return None
        return _AX_SINGLETON


def is_trusted() -> bool:
    """Return True if the current process has macOS Accessibility trust and native AX is enabled."""
    ax = _get_ax()
    if ax is None:
        return False
    try:
        return ax.is_trusted()
    except Exception:
        return False


def is_display_sleep_prevented() -> Tuple[bool, Optional[str]]:
    """Module-level helper querying `_AXLib.is_display_sleep_prevented()` safely."""
    ax = _get_ax()
    if ax is None:
        return False, None
    try:
        return ax.is_display_sleep_prevented()
    except Exception:
        return False, None


def get_hid_idle_seconds() -> Optional[float]:
    """
    Query IOKit `IOHIDSystem/HIDIdleTime` seconds since the last physical mouse, trackpad,
    or keyboard event (immune to background AXPress / cua-driver calls).
    """
    ax = _get_ax()
    if ax is None:
        return None
    try:
        return ax._iokit_hid_idle_seconds()
    except Exception:
        return None


def is_fullscreen_video_active() -> Tuple[bool, Optional[str]]:
    """Module-level helper querying `_AXLib.is_fullscreen_video_active()` safely."""
    ax = _get_ax()
    if ax is None:
        return False, None
    try:
        return ax.is_fullscreen_video_active()
    except Exception:
        return False, None


def is_window_on_current_space(window_id: int) -> Optional[bool]:
    """Module-level helper querying SkyLight `CGSCopySpacesForWindows(0x17)` in-process."""
    ax = _get_ax()
    if ax is None:
        return None
    try:
        return ax.is_window_on_current_space(int(window_id))
    except Exception:
        return None


def _release_all(ax: _AXLib, refs: Sequence[int]) -> None:
    for r in refs:
        ax.release(r)


def _walk_find(
    ax: _AXLib,
    root: int,
    predicate: Callable[[int, str], bool],
    *,
    max_depth: int = 14,
    skip_roles: frozenset[str] = _SKIP_ROLES,
    _depth: int = 0,
) -> Optional[int]:
    if _depth > max_depth:
        return None
    role = ax.attr_str(root, "AXRole")
    if role in skip_roles:
        return None
    if predicate(root, role):
        ax.retain(root)
        return root
    children = ax.attr_children(root)
    try:
        for child in children:
            found = _walk_find(
                ax,
                child,
                predicate,
                max_depth=max_depth,
                skip_roles=skip_roles,
                _depth=_depth + 1,
            )
            if found:
                return found
    finally:
        _release_all(ax, children)
    return None


def _walk_collect(
    ax: _AXLib,
    root: int,
    predicate: Callable[[int, str], bool],
    out: List[int],
    *,
    max_depth: int = 14,
    skip_roles: frozenset[str] = _SKIP_ROLES,
    _depth: int = 0,
) -> None:
    if _depth > max_depth:
        return
    role = ax.attr_str(root, "AXRole")
    if role in skip_roles:
        return
    if predicate(root, role):
        ax.retain(root)
        out.append(root)
    children = ax.attr_children(root)
    try:
        for child in children:
            _walk_collect(
                ax,
                child,
                predicate,
                out,
                max_depth=max_depth,
                skip_roles=skip_roles,
                _depth=_depth + 1,
            )
    finally:
        _release_all(ax, children)


def _button_matches(
    ax: _AXLib,
    el: int,
    role: str,
    *,
    roles: Tuple[str, ...] = ("AXButton",),
    ids: Tuple[str, ...] = (),
    labels: Tuple[str, ...] = (),
    help_substrs: Tuple[str, ...] = (),
) -> bool:
    if role not in roles:
        return False
    if ids:
        eid = ax.attr_str(el, "AXIdentifier")
        if eid in ids:
            return True
    if labels:
        desc = ax.attr_str(el, "AXDescription")
        if desc in labels:
            return True
        title = ax.attr_str(el, "AXTitle")
        if title in labels:
            return True
    if help_substrs:
        hlp = ax.attr_str(el, "AXHelp")
        if hlp and any(sub in hlp for sub in help_substrs):
            return True
    return False


def normalize_conversation_id(raw: str) -> str:
    """Strip whitespace and optional `sidebar.conversation.` prefix from a conversation identifier."""
    s = (raw or "").strip()
    if s.startswith(SIDEBAR_CONV_PREFIX):
        return s[len(SIDEBAR_CONV_PREFIX) :]
    return s


def _text_mentions_name(text: str, name: str) -> bool:
    """
    Case-insensitive boundary-safe match for a project/folder name inside a window title or
    sidebar description (handles mixed CJK + ASCII titles without false substring hits such as
    matching `'plan'` inside `'explanation'`).
    """
    t = (text or "").strip()
    n = (name or "").strip()
    if not t or not n:
        return False
    # For short ASCII names or standard identifiers, forbid adjacent ASCII word/hyphen chars.
    if re.search(r"[A-Za-z0-9]", n):
        pattern = r"(?<![A-Za-z0-9_-])" + re.escape(n) + r"(?![A-Za-z0-9_-])"
        return bool(re.search(pattern, t, re.IGNORECASE))
    return n in t


def _collect_known_project_names(
    target_workdir: Path,
    authorized_folders: Sequence[Dict[str, str]] = (),
) -> Tuple[set[str], set[str]]:
    """
    Return `(allowed_low_names, other_project_names)` derived from `target_workdir` and
    `authorized_folders`. Generic container dirs (`dev`, `Downloads`, etc.) and ancestors of
    `target_workdir` are excluded from `other_project_names` so they never cause false positives.
    """
    resolved_wd = target_workdir.resolve()
    allowed_low = {resolved_wd.name.lower()} if resolved_wd.name else set()
    ancestor_low = {p.name.lower() for p in resolved_wd.parents if p.name}
    other_names: set[str] = set()
    for item in authorized_folders:
        raw_path = str(item.get("resolved_path") or item.get("path") or "").strip()
        if not raw_path:
            continue
        fp = Path(os.path.expanduser(raw_path)).resolve()
        # Exclude target_workdir itself, its ancestors, and its children.
        try:
            resolved_wd.relative_to(fp)
            allowed_low.add(fp.name.lower())
            continue
        except ValueError:
            pass
        try:
            fp.relative_to(resolved_wd)
            continue
        except ValueError:
            pass
        cand_name = str(item.get("name") or fp.name).strip() or fp.name
        for nm in (cand_name, fp.name):
            low = nm.lower()
            if not nm or len(nm) < 2:
                continue
            if low in _GENERIC_PROJECT_NAMES or low in allowed_low or low in ancestor_low:
                continue
            other_names.add(nm)
    return allowed_low, other_names


def detect_conflicting_project_in_title(
    title: str,
    target_workdir: Path,
    authorized_folders: Sequence[Dict[str, str]] = (),
) -> Optional[str]:
    """
    Return the conflicting project name if `title` explicitly references a different authorized
    project than `target_workdir`; otherwise return `None`.
    Generic Gemini titles (e.g. `'Gemini - 任务文件执行与结果输出'`) return `None`.
    """
    clean_title = (title or "").strip()
    if not clean_title:
        return None
    _, other_names = _collect_known_project_names(target_workdir, authorized_folders)
    # Match longest project names first so `gemini-app-delegate` wins over shorter tokens.
    for proj in sorted(other_names, key=len, reverse=True):
        if _text_mentions_name(clean_title, proj):
            return proj
    return None


def _extract_chip_folder_candidates(chip_label: str, chip_help: str = "") -> List[str]:
    """Extract normalized folder name/path tokens from a Gemini.app Connected Folder chip."""
    candidates: List[str] = []
    for raw in (chip_help, chip_label):
        s = _strip_bidi_isolates((raw or "").strip())
        if not s:
            continue
        # Strip trailing multi-folder suffixes such as " 等 2 个文件夹", " +1", " and 1 more"
        s_clean = re.sub(r"\s*(?:等\s*\d+\s*个文件夹|\+\s*\d+|and\s+\d+\s+more)\s*$", "", s, flags=re.IGNORECASE).strip()
        if s_clean and s_clean not in candidates:
            candidates.append(s_clean)
        for part in re.split(r"[,，、;\n]+", s_clean):
            p = part.strip()
            if p and p not in candidates:
                candidates.append(p)
    return candidates


def folder_chip_matches_workdir(
    chip_label: str,
    chip_help: str,
    has_remove_button: bool,
    target_workdir: Path,
    authorized_folders: Sequence[Dict[str, str]] = (),
) -> Tuple[bool, str]:
    """
    Verify that a thread's currently mounted Connected Folder chip covers `target_workdir`.
    Returns `(True, matched_token)` or `(False, reason)`.
    """
    lbl = _strip_bidi_isolates((chip_label or "").strip())
    hlp = _strip_bidi_isolates((chip_help or "").strip())
    if not has_remove_button or not lbl or lbl in _FOLDER_BTN_PLACEHOLDERS:
        return False, "not_mounted"

    resolved_wd = target_workdir.resolve()
    wd_name_low = resolved_wd.name.lower()
    candidates = _extract_chip_folder_candidates(lbl, hlp)
    if not candidates:
        return False, "not_mounted"

    # 1. Exact path match or exact basename match against `target_workdir`
    for cand in candidates:
        if cand.startswith("/") or cand.startswith("~"):
            try:
                cand_path = Path(os.path.expanduser(cand)).resolve()
                resolved_wd.relative_to(cand_path)
                return True, cand
            except ValueError:
                continue
        if cand.lower() == wd_name_low:
            return True, cand

    # 2. Match candidate against known authorized folders covering `target_workdir`
    #    (e.g. chip shows `dev` while workdir is `~/dev/ProjectA`, or `ProjectA` for `~/dev/ProjectA/sub`).
    for cand in candidates:
        cand_low = cand.lower()
        for item in authorized_folders:
            raw_path = str(item.get("resolved_path") or item.get("path") or "").strip()
            if not raw_path:
                continue
            fp = Path(os.path.expanduser(raw_path)).resolve()
            item_name = str(item.get("name") or fp.name).strip()
            if cand_low in (item_name.lower(), fp.name.lower(), raw_path.lower(), str(fp).lower()):
                try:
                    resolved_wd.relative_to(fp)
                    return True, cand
                except ValueError:
                    continue

    return False, f"mismatch:{lbl}"


def _poll_until(fn: Callable[[], Optional[Any]], *, timeout_sec: float, interval_sec: float = 0.025) -> Optional[Any]:
    deadline = time.monotonic() + timeout_sec
    while True:
        res = fn()
        if res is not None:
            return res
        if time.monotonic() >= deadline:
            return None
        time.sleep(interval_sec)


def confirm_switch_dialog_if_present(pid: int) -> bool:
    """
    Check any AXWindows / AXSheets / AXDialogs of `pid` for an account-switch confirmation
    button (`Switch`, `切换`, `确定`, `OK`, `Restart`, `重启`) and press it under `_FocusGuard`.
    Safe to call while `Gemini.app` is mid-switch or restarting.
    """
    ax = _get_ax()
    if ax is None or not ax.is_trusted():
        return False
    app = ax.app_svc.AXUIElementCreateApplication(int(pid))
    if not app:
        return False
    ax.set_timeout(app, 0.5)
    windows = ax.attr_children(app, "AXWindows")
    clicked = False
    try:
        with _acquire_focus_guard(ax, int(pid)) as fg:
            for w in windows:
                subrole = ax.attr_str(w, "AXSubrole")
                role = ax.attr_str(w, "AXRole")
                # Look inside sheets/dialogs directly on main window OR standalone alert windows
                sheets: List[int] = []
                _walk_collect(
                    ax,
                    w,
                    lambda e, r: r in ("AXSheet", "AXDialog"),
                    sheets,
                    max_depth=6,
                    skip_roles=_SKIP_ROLES,
                )
                search_roots: List[int] = list(sheets)
                if subrole in ("AXDialog", "AXSystemDialog") or role in ("AXSheet", "AXDialog"):
                    ax.retain(w)
                    search_roots.append(w)
                elif not search_roots:
                    # Also check if window contains switch confirmation copy
                    confirm_txt = _walk_find(
                        ax,
                        w,
                        lambda e, r: r == "AXStaticText"
                        and any(
                            k in (ax.attr_str(e, "AXValue") or ax.attr_str(e, "AXTitle"))
                            for k in ("切换账号", "重启应用", "switch accounts", "restart the application")
                        ),
                        max_depth=8,
                        skip_roles=_SKIP_ROLES,
                    )
                    if confirm_txt:
                        ax.release(confirm_txt)
                        ax.retain(w)
                        search_roots.append(w)

                try:
                    for root in search_roots:
                        btn = _walk_find(
                            ax,
                            root,
                            lambda e, r: _button_matches(ax, e, r, labels=SWITCH_CONFIRM_LABELS),
                            max_depth=8,
                            skip_roles=_SKIP_ROLES,
                        )
                        if btn:
                            try:
                                with fg.mutating_op():
                                    if ax.perform_action(btn, "AXPress") == kAXErrorSuccess:
                                        clicked = True
                                        break
                            finally:
                                ax.release(btn)
                finally:
                    _release_all(ax, search_roots)
                    _release_all(ax, sheets)
                if clicked:
                    break
            fg.restore(only_if_gemini_raised=True)
    finally:
        _release_all(ax, windows)
        ax.release(app)
    return clicked


def is_account_switch_loading_native(pid: int) -> bool:
    """Return True if `pid` currently displays `'正在切换账号…'` / `'Switching account…'`."""
    ax = _get_ax()
    if ax is None or not ax.is_trusted():
        return False
    app = ax.app_svc.AXUIElementCreateApplication(int(pid))
    if not app:
        return False
    ax.set_timeout(app, 0.4)
    windows = ax.attr_children(app, "AXWindows")
    try:
        for w in windows:
            hit = _walk_find(
                ax,
                w,
                lambda e, r: r in ("AXStaticText", "AXGroup")
                and any(
                    p in (ax.attr_str(e, "AXValue") or ax.attr_str(e, "AXDescription") or ax.attr_str(e, "AXTitle"))
                    for p in SWITCH_LOADING_PHRASES
                ),
                max_depth=10,
                skip_roles=_SKIP_ROLES,
            )
            if hit:
                ax.release(hit)
                return True
        return False
    finally:
        _release_all(ax, windows)
        ax.release(app)


class NativeGeminiSession:
    """
    Context manager wrapping a retained native AX handle to Gemini.app's main window.

    Raises `NativeAXUnavailable` on `__enter__` when native AX cannot reach the window
    (e.g. non-macOS, missing TCC, or window lives on another macOS Space).
    """

    def __init__(
        self,
        pid: int,
        *,
        window_id: Optional[int] = None,
        sidebar_toggle_ids: Tuple[str, ...],
        sidebar_toggle_labels: Tuple[str, ...],
        new_chat_labels: Tuple[str, ...],
        task_mode_ids: Tuple[str, ...],
        task_mode_labels: Tuple[str, ...],
        ask_mode_ids: Tuple[str, ...] = ASK_MODE_IDS_DEFAULT,
        ask_mode_labels: Tuple[str, ...] = ASK_MODE_LABELS_DEFAULT,
        folder_btn_labels: Tuple[str, ...],
        send_btn_ids: Tuple[str, ...],
        send_btn_labels: Tuple[str, ...],
        stop_btn_ids: Tuple[str, ...],
        stop_btn_labels: Tuple[str, ...],
        remove_btn_labels: Tuple[str, ...],
    ) -> None:
        self.pid = int(pid)
        self.window_id: Optional[int] = int(window_id) if (window_id is not None and int(window_id) > 0) else None
        self.sidebar_toggle_ids = sidebar_toggle_ids
        self.sidebar_toggle_labels = sidebar_toggle_labels
        self.new_chat_labels = new_chat_labels
        self.task_mode_ids = task_mode_ids
        self.task_mode_labels = task_mode_labels
        self.ask_mode_ids = ask_mode_ids
        self.ask_mode_labels = ask_mode_labels
        self.folder_btn_labels = folder_btn_labels
        self.send_btn_ids = send_btn_ids
        self.send_btn_labels = send_btn_labels
        self.stop_btn_ids = stop_btn_ids
        self.stop_btn_labels = stop_btn_labels
        self.remove_btn_labels = remove_btn_labels

        self._ax: Optional[_AXLib] = None
        self._app: Optional[int] = None
        self._win: Optional[int] = None

    def __enter__(self) -> "NativeGeminiSession":
        if is_screen_locked():
            raise ScreenLockedError("SCREEN_LOCKED")
        ax = _get_ax()
        if ax is None:
            raise NativeAXUnavailable("Native AX disabled or unsupported on this platform.")
        if not ax.is_trusted():
            raise NativeAXUnavailable("Current process does not hold macOS Accessibility trust.")

        app = ax.app_svc.AXUIElementCreateApplication(self.pid)
        if not app:
            raise NativeAXUnavailable(f"Could not create AXApplication for pid {self.pid}.")
        ax.set_timeout(app, 1.0)

        windows = ax.attr_children(app, "AXWindows")
        if not windows:
            ax.release(app)
            if is_screen_locked():
                raise ScreenLockedError("SCREEN_LOCKED")
            raise NativeAXUnavailable("Gemini.app has no AXWindows on the current macOS Space.")

        chosen: Optional[int] = None
        try:
            # O(1) exact CGWindowID match fast path when caller supplies `window_id`,
            # while still rejecting Settings / NSOpenPanel windows!
            if self.window_id is not None:
                wid_fn = getattr(ax, "window_id_for_element", None)
                attr_str_fn = getattr(ax, "attr_str", None)
                if callable(wid_fn):
                    for w in windows:
                        try:
                            if wid_fn(w) != self.window_id:
                                continue
                            if callable(attr_str_fn):
                                w_id = str(attr_str_fn(w, "AXIdentifier") or "").strip()
                                if w_id == OPEN_PANEL_WINDOW_ID:
                                    continue
                                w_title = str(attr_str_fn(w, "AXTitle") or "").strip()
                                # Main chat windows start with "Gemini" (O(1), zero subtree walk).
                                # For non-"Gemini" titles (e.g. "常规", "General", "用量限额") when sibling
                                # windows exist, reject known Settings titles or `settings_search_field`.
                                if not w_title.lower().startswith("gemini"):
                                    if w_title.lower() in SETTINGS_WINDOW_TITLES and len(windows) > 1:
                                        continue
                                    if len(windows) > 1:
                                        sf = _walk_find(
                                            ax,
                                            w,
                                            lambda e, r: ax.attr_str(e, "AXIdentifier") in SETTINGS_SEARCH_FIELD_IDS,
                                            max_depth=6,
                                        )
                                        if sf:
                                            ax.release(sf)
                                            continue
                            chosen = w
                            break
                        except Exception:
                            continue

            if chosen is None:
                standard = [w for w in windows if ax.attr_str(w, "AXSubrole") == "AXStandardWindow"]
                pool = standard or windows
                # Prefer a window that actually hosts the Gemini chat controls (ignores Settings, open-panel, or popovers).
                for w in pool:
                    if ax.attr_str(w, "AXIdentifier") == OPEN_PANEL_WINDOW_ID:
                        continue
                    # Skip Settings window if open
                    settings_sf = _walk_find(
                        ax,
                        w,
                        lambda e, r: ax.attr_str(e, "AXIdentifier") in SETTINGS_SEARCH_FIELD_IDS,
                        max_depth=6,
                    )
                    if settings_sf:
                        ax.release(settings_sf)
                        continue
                    marker = _walk_find(
                        ax,
                        w,
                        lambda e, r: _button_matches(
                            ax,
                            e,
                            r,
                            ids=self.sidebar_toggle_ids + self.task_mode_ids + self.ask_mode_ids,
                            labels=self.sidebar_toggle_labels + self.new_chat_labels,
                        )
                        or r == "AXTextArea",
                        max_depth=10,
                    )
                    if marker:
                        ax.release(marker)
                        chosen = w
                        break
                if chosen is None:
                    chosen = pool[0]
            ax.retain(chosen)
        finally:
            _release_all(ax, windows)

        self._ax = ax
        self._app = int(app)
        self._win = int(chosen)
        ax.set_timeout(self._win, 1.0)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._ax:
            if self._win:
                self._ax.release(self._win)
            if self._app:
                self._ax.release(self._app)
        self._win = None
        self._app = None
        self._ax = None

    @property
    def ax(self) -> _AXLib:
        assert self._ax is not None
        return self._ax

    @property
    def app(self) -> int:
        assert self._app is not None
        return self._app

    @property
    def win(self) -> int:
        assert self._win is not None
        return self._win

    @contextlib.contextmanager
    def _mutating_op(self, fg: Optional[Any] = None):
        target_fg = fg if fg is not None else _current_session_focus_guard()
        if target_fg is not None and hasattr(target_fg, "mutating_op"):
            with target_fg.mutating_op():
                yield target_fg
        else:
            yield target_fg

    def _perform_action(self, el: int, action: str, *, fg: Optional[Any] = None) -> int:
        with self._mutating_op(fg):
            return self.ax.perform_action(el, action)

    def _set_str_attr(self, el: int, name: str, value: str, *, fg: Optional[Any] = None) -> int:
        with self._mutating_op(fg):
            return self.ax.set_str_attr(el, name, value)

    def _set_bool_attr(self, el: int, name: str, value: bool, *, fg: Optional[Any] = None) -> int:
        with self._mutating_op(fg):
            return self.ax.set_bool_attr(el, name, value)

    def _ax_equal(self, a: int, b: int) -> bool:
        eq_fn = getattr(self.ax, "equal", None)
        if callable(eq_fn):
            return bool(eq_fn(a, b))
        return a == b

    def _is_under_menubar(self, el: int, *, max_hops: int = 6) -> bool:
        cur = el
        owned_cur = False
        try:
            for _ in range(max_hops):
                role = self.ax.attr_str(cur, "AXRole")
                if role in _SKIP_MENUBAR_ONLY:
                    return True
                parent = self.ax.attr_raw(cur, "AXParent")
                if owned_cur:
                    self.ax.release(cur)
                if not parent:
                    owned_cur = False
                    return False
                cur = int(parent)
                owned_cur = True
            return False
        finally:
            if owned_cur:
                self.ax.release(cur)

    def find_open_menu(self, *, trigger: Optional[int] = None) -> Optional[int]:
        """
        Locate an active `AXMenu` across the trigger button, `self.win` (fast skip-outline pass
        then full pass up to depth 16), sibling `AXApplication.AXWindows` (standalone popup/menu
        windows, important when Gemini.app runs on another macOS Space), `AXApplication.AXChildren`,
        and `AXFocusedUIElement`. Always skips `AXMenuBar` and `AXExtrasMenuBar`.
        Caller MUST release the returned ref.
        """
        # 1. Menu nested directly beneath the trigger button (common for NSPopUpButton/AXMenuButton)
        if trigger is not None:
            found = _walk_find(
                self.ax, trigger, lambda e, r: r == "AXMenu", max_depth=4, skip_roles=_SKIP_MENUBAR_ONLY
            )
            if found:
                return found

        # 2. Fast pass inside self.win (skips heavy AXOutline chat history)
        found = _walk_find(
            self.ax, self.win, lambda e, r: r == "AXMenu", max_depth=16, skip_roles=_SKIP_ROLES
        )
        if found:
            return found

        # 3. Full pass inside self.win up to depth 16 (only skips menu bars)
        found = _walk_find(
            self.ax, self.win, lambda e, r: r == "AXMenu", max_depth=16, skip_roles=_SKIP_MENUBAR_ONLY
        )
        if found:
            return found

        app_ref = getattr(self, "_app", None)
        if not app_ref:
            return None

        checked_wins: List[int] = [self.win]
        # 4. Sibling top-level AXWindows (popup/menu/popover windows under AXApplication)
        app_wins = self.ax.attr_children(app_ref, "AXWindows")
        try:
            for w in app_wins:
                if any(self._ax_equal(w, prev) for prev in checked_wins):
                    continue
                checked_wins.append(w)
                if self.ax.attr_str(w, "AXRole") == "AXMenu":
                    self.ax.retain(w)
                    return w
                found = _walk_find(
                    self.ax, w, lambda e, r: r == "AXMenu", max_depth=12, skip_roles=_SKIP_MENUBAR_ONLY
                )
                if found:
                    return found

            # 5. Direct AXApplication.AXChildren (excluding menu bars and already-checked windows)
            app_kids = self.ax.attr_children(app_ref, "AXChildren")
            try:
                for kid in app_kids:
                    k_role = self.ax.attr_str(kid, "AXRole")
                    if k_role in _SKIP_MENUBAR_ONLY:
                        continue
                    if any(self._ax_equal(kid, prev) for prev in checked_wins):
                        continue
                    if k_role == "AXMenu":
                        self.ax.retain(kid)
                        return kid
                    found = _walk_find(
                        self.ax, kid, lambda e, r: r == "AXMenu", max_depth=10, skip_roles=_SKIP_MENUBAR_ONLY
                    )
                    if found:
                        return found
            finally:
                _release_all(self.ax, app_kids)
        finally:
            _release_all(self.ax, app_wins)

        # 6. AXFocusedUIElement guard (only if it is itself an AXMenu outside the app menu bar)
        focused = self.ax.attr_raw(app_ref, "AXFocusedUIElement")
        if focused:
            try:
                if self.ax.attr_str(focused, "AXRole") == "AXMenu" and not self._is_under_menubar(focused):
                    return int(focused)
                self.ax.release(focused)
            except Exception:
                self.ax.release(focused)
        return None

    def dismiss_open_menu_if_any(self) -> bool:
        menu = self.find_open_menu()
        if not menu:
            return False
        try:
            self._perform_action(menu, "AXCancel")
            time.sleep(0.06)
            return True
        finally:
            self.ax.release(menu)

    def dismiss_open_popover_if_any(self) -> bool:
        """Dismiss any open `AXPopover` (including nested Thinking level popover) cleanly."""
        dismissed = False
        for _ in range(3):
            popovers: List[int] = []
            _walk_collect(self.ax, self.win, lambda e, r: r == "AXPopover", popovers, max_depth=16)
            if not popovers:
                break
            dismissed = True
            try:
                # Cancel innermost (deepest) popover first
                for pop in reversed(popovers):
                    self._perform_action(pop, "AXCancel")
            finally:
                _release_all(self.ax, popovers)
            time.sleep(0.06)
            still: List[int] = []
            _walk_collect(self.ax, self.win, lambda e, r: r == "AXPopover", still, max_depth=16)
            has_still = bool(still)
            _release_all(self.ax, still)
            if not has_still:
                break
            # Toggle model selector closed if AXCancel was ignored by SwiftUI HostingView
            msel = self._find_button(ids=MODEL_SELECTOR_IDS)
            if msel:
                try:
                    self._perform_action(msel, "AXPress")
                finally:
                    self.ax.release(msel)
                time.sleep(0.08)
        return dismissed

    def _find_button(
        self,
        *,
        roles: Tuple[str, ...] = ("AXButton",),
        ids: Tuple[str, ...] = (),
        labels: Tuple[str, ...] = (),
        help_substrs: Tuple[str, ...] = (),
        skip_roles: frozenset[str] = _SKIP_ROLES,
    ) -> Optional[int]:
        return _walk_find(
            self.ax,
            self.win,
            lambda e, r: _button_matches(
                self.ax, e, r, roles=roles, ids=ids, labels=labels, help_substrs=help_substrs
            ),
            max_depth=14,
            skip_roles=skip_roles,
        )

    def _find_composer_textarea(self) -> Optional[int]:
        tas: List[int] = []
        _walk_collect(self.ax, self.win, lambda e, r: r == "AXTextArea", tas, max_depth=14)
        if not tas:
            return None
        chosen: Optional[int] = None
        for ta in tas:
            desc = self.ax.attr_str(ta, "AXDescription")
            title = self.ax.attr_str(ta, "AXTitle")
            if is_composer_textarea(desc, title):
                chosen = ta
                break
        if chosen is None:
            chosen = tas[-1]
        self.ax.retain(chosen)
        _release_all(self.ax, tas)
        return chosen

    def find_folder_chip(self) -> Tuple[Optional[int], str, bool]:
        """
        Return `(button_ref_or_None, label, has_remove_button)`.
        Caller must `ax.release(button_ref)` if non-None.
        """
        btn = self._find_button(labels=self.folder_btn_labels)
        if btn:
            lbl = self.ax.attr_str(btn, "AXDescription") or self.ax.attr_str(btn, "AXTitle")
            return btn, lbl, False

        rem = self._find_button(labels=self.remove_btn_labels)
        if not rem:
            return None, "", False
        parent = self.ax.attr_raw(rem, "AXParent")
        self.ax.release(rem)
        if not parent:
            return None, "", True
        try:
            siblings = self.ax.attr_children(parent)
            try:
                for idx, sib in enumerate(siblings):
                    if _button_matches(self.ax, sib, self.ax.attr_str(sib, "AXRole"), labels=self.remove_btn_labels):
                        if idx + 1 < len(siblings) and self.ax.attr_str(siblings[idx + 1], "AXRole") == "AXButton":
                            chip = siblings[idx + 1]
                            self.ax.retain(chip)
                            lbl = self.ax.attr_str(chip, "AXDescription") or self.ax.attr_str(chip, "AXTitle")
                            return chip, lbl, True
            finally:
                _release_all(self.ax, siblings)
        finally:
            self.ax.release(parent)
        return None, "", True

    def _detach_existing_folders_if_any(self) -> None:
        rem = self._find_button(labels=self.remove_btn_labels)
        if not rem:
            return
        try:
            self._perform_action(rem, "AXPress")
        finally:
            self.ax.release(rem)
        _poll_until(
            lambda: True if self._has_unattached_folder_btn() else None,
            timeout_sec=1.0,
            interval_sec=0.025,
        )

    def _has_unattached_folder_btn(self) -> bool:
        btn = self._find_button(labels=self.folder_btn_labels)
        if btn:
            self.ax.release(btn)
            return True
        return False

    def _remove_active_tool_if_any(self) -> bool:
        rem_tool = self._find_button(labels=REMOVE_TOOL_LABELS, help_substrs=REMOVE_TOOL_LABELS)
        if not rem_tool:
            return False
        try:
            self._perform_action(rem_tool, "AXPress")
        finally:
            self.ax.release(rem_tool)
        _poll_until(
            lambda: True if not self._has_remove_tool_btn() else None,
            timeout_sec=1.0,
            interval_sec=0.03,
        )
        return True

    def _has_remove_tool_btn(self) -> bool:
        btn = self._find_button(labels=REMOVE_TOOL_LABELS, help_substrs=REMOVE_TOOL_LABELS)
        if btn:
            self.ax.release(btn)
            return True
        return False

    def _is_deep_research_active(self) -> bool:
        if self._has_remove_tool_btn():
            return True
        ta = self._find_composer_textarea()
        if not ta:
            return False
        try:
            desc = self.ax.attr_str(ta, "AXDescription").strip()
            val_ph = self.ax.attr_str(ta, "AXPlaceholderValue").strip()
            return desc in DEEP_RESEARCH_PLACEHOLDERS or val_ph in DEEP_RESEARCH_PLACEHOLDERS
        finally:
            self.ax.release(ta)

    def _is_clean_new_conversation(self) -> bool:
        """Return True iff Gemini.app is already on a fresh, empty, non-running conversation."""
        mode_btn = self._find_button(
            ids=self.task_mode_ids + self.ask_mode_ids,
            labels=self.task_mode_labels + self.ask_mode_labels,
        )
        has_tool_chip = self._has_remove_tool_btn()
        if not mode_btn and not has_tool_chip:
            return False
        if mode_btn:
            self.ax.release(mode_btn)
        stop_btn = self._find_button(ids=self.stop_btn_ids, labels=self.stop_btn_labels)
        if stop_btn:
            self.ax.release(stop_btn)
            return False
        # Make sure there are no existing response copy buttons in this thread
        copy_btn = self._find_button(ids=COPY_RESPONSE_IDS, labels=COPY_RESPONSE_LABELS)
        if copy_btn:
            self.ax.release(copy_btn)
            return False
        ta = self._find_composer_textarea()
        if not ta:
            return False
        try:
            draft = self.ax.attr_str(ta, "AXValue").strip()
            return draft == ""
        finally:
            self.ax.release(ta)

    def ensure_sidebar_open(self) -> bool:
        """Ensure sidebar is open so `New chat`, `账号和设置`, and `sidebar.conversation.*` rows are accessible."""
        new_chat = self._find_button(labels=self.new_chat_labels, skip_roles=_SKIP_MENUBAR_ONLY)
        if new_chat:
            self.ax.release(new_chat)
            return False
        acct_btn = self._find_account_menu_button()
        if acct_btn:
            self.ax.release(acct_btn)
            return False
        with _acquire_focus_guard(self.ax, self.pid) as fg:
            for attempt in range(2):
                sb = self._find_button(ids=self.sidebar_toggle_ids, labels=self.sidebar_toggle_labels)
                if not sb:
                    raise NativeAXUnavailable("Could not locate Gemini.app sidebar toggle button via native AX.")
                try:
                    self._perform_action(sb, "AXPress")
                finally:
                    self.ax.release(sb)
                fg.restore(only_if_gemini_raised=True)
                opened = _poll_until(
                    lambda: self._find_button(labels=self.new_chat_labels, skip_roles=_SKIP_MENUBAR_ONLY)
                    or self._find_account_menu_button(),
                    timeout_sec=0.7 if attempt == 0 else 1.2,
                    interval_sec=0.03,
                )
                if opened:
                    self.ax.release(opened)
                    return True
        raise NativeAXUnavailable("Could not open Gemini.app sidebar via native AX.")

    def _open_fresh_conversation_if_needed(self) -> bool:
        self.dismiss_open_menu_if_any()
        self.dismiss_open_popover_if_any()
        we_opened_sidebar = False

        with _acquire_focus_guard(self.ax, self.pid) as fg:
            if not self._is_clean_new_conversation():
                new_chat = self._find_button(labels=self.new_chat_labels, skip_roles=_SKIP_MENUBAR_ONLY)
                if not new_chat:
                    we_opened_sidebar = self.ensure_sidebar_open()
                    new_chat = self._find_button(labels=self.new_chat_labels, skip_roles=_SKIP_MENUBAR_ONLY)
                if not new_chat:
                    raise NativeAXUnavailable("Could not locate 'New chat' button via native AX.")
                try:
                    self._perform_action(new_chat, "AXPress")
                finally:
                    self.ax.release(new_chat)
                fg.restore(only_if_gemini_raised=True)

            # Clear any leftover active tool chip (e.g. Deep Research) so mode switchers appear cleanly
            self._remove_active_tool_if_any()
            fg.restore(only_if_gemini_raised=True)
        return we_opened_sidebar

    def prepare_new_view(self, mode: str = "task") -> bool:
        """
        Prepare a fresh conversation view for `mode` (`"task"`, `"ask"`, or `"deep-research"`).
        Returns `we_opened_sidebar`.
        """
        if mode not in ("task", "ask", "deep-research"):
            raise ValueError(f"Unsupported mode: {mode}")

        we_opened_sidebar = self._open_fresh_conversation_if_needed()

        if mode == "task":
            task_btn = _poll_until(
                lambda: self._find_button(ids=self.task_mode_ids, labels=self.task_mode_labels),
                timeout_sec=2.0,
                interval_sec=0.03,
            )
            if not task_btn:
                # Check if Free upgrade banner is blocking Task Mode
                if self._has_free_upgrade_banner():
                    raise RuntimeError("TASK_MODE_UPGRADE_REQUIRED")
                raise RuntimeError("TASK_MODE_BTN_MISSING")
            try:
                chip, _, has_rem = self.find_folder_chip()
                if chip:
                    self.ax.release(chip)
                else:
                    self._perform_action(task_btn, "AXPress")
                    found_chip = _poll_until(
                        lambda: self._poll_folder_chip_present(),
                        timeout_sec=2.0,
                        interval_sec=0.03,
                    )
                    if not found_chip:
                        if self._has_free_upgrade_banner():
                            raise RuntimeError("TASK_MODE_UPGRADE_REQUIRED")
                        raise RuntimeError("FOLDER_BTN_MISSING")
                    _, _, has_rem = found_chip
            finally:
                self.ax.release(task_btn)

            if has_rem:
                self._detach_existing_folders_if_any()
            return we_opened_sidebar

        # mode in ("ask", "deep-research"): ensure Ask/Chat mode (`chat-input-mode-ask`) is active
        ask_btn = _poll_until(
            lambda: self._find_button(ids=self.ask_mode_ids, labels=self.ask_mode_labels),
            timeout_sec=2.0,
            interval_sec=0.03,
        )
        if not ask_btn:
            raise RuntimeError("ASK_MODE_BTN_MISSING")
        try:
            is_sel = self.ax.attr_bool(ask_btn, "AXSelected")
            has_folder = self._poll_folder_chip_present() is not None
            if is_sel is not True or has_folder:
                self._perform_action(ask_btn, "AXPress")
                _poll_until(
                    lambda: True if self._is_ask_mode_selected() else None,
                    timeout_sec=1.5,
                    interval_sec=0.03,
                )
        finally:
            self.ax.release(ask_btn)

        if mode == "deep-research":
            self.activate_deep_research_tool()

        return we_opened_sidebar

    def _is_ask_mode_selected(self) -> bool:
        btn = self._find_button(ids=self.ask_mode_ids, labels=self.ask_mode_labels)
        if not btn:
            return False
        try:
            if self.ax.attr_bool(btn, "AXSelected") is True:
                return True
            return self._poll_folder_chip_present() is None
        finally:
            self.ax.release(btn)

    def prepare_new_task_view(self) -> bool:
        """Backwards-compatible wrapper for v0.1.0 callers."""
        return self.prepare_new_view(mode="task")

    def _poll_folder_chip_present(self) -> Optional[Tuple[bool, str, bool]]:
        chip, lbl, has_rem = self.find_folder_chip()
        if chip:
            self.ax.release(chip)
            return (True, lbl, has_rem)
        return None

    def restore_sidebar(self, we_opened_sidebar: bool) -> None:
        if not we_opened_sidebar:
            return
        try:
            new_chat = self._find_button(labels=self.new_chat_labels, skip_roles=_SKIP_MENUBAR_ONLY)
            if not new_chat:
                return
            self.ax.release(new_chat)
            with _acquire_focus_guard(self.ax, self.pid) as fg:
                sb = self._find_button(ids=self.sidebar_toggle_ids, labels=self.sidebar_toggle_labels)
                if sb:
                    try:
                        self._perform_action(sb, "AXPress")
                    finally:
                        self.ax.release(sb)
                    fg.restore(only_if_gemini_raised=True)
                    _poll_until(
                        lambda: True if not self._has_new_chat_btn() else None,
                        timeout_sec=0.45,
                        interval_sec=0.03,
                    )
        except Exception:
            pass

    def _has_new_chat_btn(self) -> bool:
        btn = self._find_button(labels=self.new_chat_labels, skip_roles=_SKIP_MENUBAR_ONLY)
        if btn:
            self.ax.release(btn)
            return True
        return False

    # -----------------------------------------------------------------------
    # Generic Async `AXMenu` Runner (Connected Folders, Attach ⌘U, Account & Settings)
    # -----------------------------------------------------------------------

    def _with_open_button_menu(
        self,
        find_trigger: Callable[[], Optional[int]],
        missing_code: str,
        empty_code: str,
        collect_entries: Callable[[int], List[Any]],
        release_entries: Callable[[List[Any]], None],
        handler: Callable[[int, List[Any]], Any],
        *,
        attempts: int = 2,
    ) -> Any:
        last_err: Optional[Exception] = None
        for attempt in range(1, attempts + 1):
            tbtn = find_trigger()
            if not tbtn:
                raise RuntimeError(missing_code)

            with _acquire_focus_guard(self.ax, self.pid) as focus_guard:
                with focus_guard.mutating_op():
                    # Retain extra ref for worker thread; main thread retains its own ref for trigger-menu search.
                    self.ax.retain(tbtn)
                    press_done = threading.Event()

                    def _open_worker() -> None:
                        try:
                            self.ax.set_timeout(tbtn, 1.5)
                            self.ax.perform_action(tbtn, "AXPress")
                        finally:
                            self.ax.release(tbtn)
                            press_done.set()

                    worker = threading.Thread(target=_open_worker, daemon=True)
                    worker.start()
                    time.sleep(0.02)

                menu: Optional[int] = None
                entries: List[Any] = []
                handler_succeeded = False
                post_press_deadline: Optional[float] = None
                try:
                    t_open = time.monotonic()
                    deadline = t_open + (1.2 + 0.3 * attempt)
                    while time.monotonic() < deadline:
                        time.sleep(0.01 if (time.monotonic() - t_open) < 0.3 else 0.02)
                        if menu is None:
                            menu = self.find_open_menu(trigger=tbtn)
                        if menu is not None:
                            entries = collect_entries(menu)
                            if entries:
                                break
                            # Avoid latching onto an empty/unpopulated transient AXMenu shell
                            self.ax.release(menu)
                            menu = None
                        if press_done.is_set():
                            if post_press_deadline is None:
                                post_press_deadline = time.monotonic() + 0.25
                            menu = self.find_open_menu(trigger=tbtn)
                            if menu is not None:
                                entries = collect_entries(menu)
                                if entries:
                                    break
                                self.ax.release(menu)
                                menu = None
                            if time.monotonic() >= post_press_deadline:
                                break

                    if menu is not None and entries:
                        try:
                            res = handler(menu, entries)
                            handler_succeeded = True
                            focus_guard.restore(only_if_gemini_raised=False)
                            return res
                        except Exception:
                            try:
                                self._perform_action(menu, "AXCancel")
                            except Exception:
                                pass
                            focus_guard.restore(only_if_gemini_raised=False)
                            raise
                except _RetryableMenuError as exc:
                    last_err = exc
                except Exception as exc:
                    last_err = exc
                    if menu is not None and entries:
                        raise
                finally:
                    release_entries(entries)
                    if menu is not None:
                        if not handler_succeeded and not press_done.is_set():
                            still_open = self.find_open_menu(trigger=tbtn)
                            if still_open:
                                try:
                                    self._perform_action(still_open, "AXCancel")
                                except Exception:
                                    pass
                                finally:
                                    self.ax.release(still_open)
                        self.ax.release(menu)
                    worker.join(timeout=2.0)
                    if not handler_succeeded:
                        dangling = self.find_open_menu(trigger=tbtn)
                        if dangling:
                            try:
                                self._perform_action(dangling, "AXCancel")
                            except Exception:
                                pass
                            finally:
                                self.ax.release(dangling)
                    focus_guard.restore(only_if_gemini_raised=True)
                    self.ax.release(tbtn)

            time.sleep(0.12)

        if last_err is not None:
            raise last_err
        raise RuntimeError(empty_code)

    # -----------------------------------------------------------------------
    # Account Switcher (`账号和设置` / `Account and settings`) & Live Quota (`用量限额`)
    # -----------------------------------------------------------------------

    def _find_account_menu_button(self) -> Optional[int]:
        return self._find_button(
            roles=("AXMenuButton", "AXButton"),
            labels=ACCOUNT_MENU_BTN_LABELS,
            skip_roles=_SKIP_MENUBAR_ONLY,
        )

    def _collect_account_menu_tree(self, menu: int) -> List[Dict[str, Any]]:
        """
        Parse top-level `AXMenu` of `账号和设置` (`Account and settings`):
          - First top-level `AXMenuItem` containing `@` is `active_email`.
          - Its child `AXMenu` lists all signed-in `@` account `AXMenuItem`s.
          - Top-level `AXMenu` also includes `设置` / `Settings`.
        Caller MUST release every `_ref` in returned dicts.
        """
        top_children = self.ax.attr_children(menu)
        entries: List[Dict[str, Any]] = []
        active_found = False
        try:
            for item in top_children:
                if self.ax.attr_str(item, "AXRole") != "AXMenuItem":
                    continue
                if self.ax.attr_bool(item, "AXEnabled") is False:
                    continue
                title = (self.ax.attr_str(item, "AXTitle") or self.ax.attr_str(item, "AXDescription")).strip()
                email = extract_email_from_menu_title(title)
                if email and not active_found:
                    active_found = True
                    self.ax.retain(item)
                    entries.append({"kind": "active_account", "email": email, "title": title, "_ref": item})
                    # Inspect nested submenu for all signed-in accounts
                    submenus = self.ax.attr_children(item)
                    try:
                        for sub in submenus:
                            if self.ax.attr_str(sub, "AXRole") != "AXMenu":
                                continue
                            sub_items = self.ax.attr_children(sub)
                            try:
                                for smi in sub_items:
                                    if self.ax.attr_str(smi, "AXRole") != "AXMenuItem":
                                        continue
                                    if self.ax.attr_bool(smi, "AXEnabled") is False:
                                        continue
                                    stitle = (
                                        self.ax.attr_str(smi, "AXTitle") or self.ax.attr_str(smi, "AXDescription")
                                    ).strip()
                                    semail = extract_email_from_menu_title(stitle)
                                    if semail:
                                        self.ax.retain(smi)
                                        entries.append(
                                            {
                                                "kind": "sub_account",
                                                "email": semail,
                                                "title": stitle,
                                                "_ref": smi,
                                            }
                                        )
                            finally:
                                _release_all(self.ax, sub_items)
                    finally:
                        _release_all(self.ax, submenus)
                    continue

                if title in SETTINGS_MENU_TITLES or any(title.lower() == t.lower() for t in SETTINGS_MENU_TITLES):
                    self.ax.retain(item)
                    entries.append({"kind": "settings", "title": title, "_ref": item})
                elif email:
                    self.ax.retain(item)
                    entries.append({"kind": "sub_account", "email": email, "title": title, "_ref": item})
        finally:
            _release_all(self.ax, top_children)
        return entries

    def discover_accounts(self) -> Dict[str, Any]:
        """
        Discover active signed-in email and all signed-in emails from `账号和设置` (`Account and settings`).
        Restores sidebar & focus automatically.
        """
        self.dismiss_open_menu_if_any()
        self.dismiss_open_popover_if_any()
        we_opened_sb = self.ensure_sidebar_open()
        try:

            def _read_accounts(menu: int, entries: List[Dict[str, Any]]) -> Dict[str, Any]:
                active_email: Optional[str] = None
                all_emails: List[str] = []
                for ent in entries:
                    if ent["kind"] == "active_account" and not active_email:
                        active_email = ent["email"]
                    if ent["kind"] in ("active_account", "sub_account"):
                        em = ent["email"]
                        if em and em not in all_emails:
                            all_emails.append(em)
                self._perform_action(menu, "AXCancel")
                return {
                    "active_account": active_email,
                    "accounts": all_emails,
                }

            return self._with_open_button_menu(
                self._find_account_menu_button,
                "ACCOUNT_MENU_BTN_MISSING",
                "ACCOUNT_MENU_EMPTY",
                self._collect_account_menu_tree,
                lambda entries: _release_all(self.ax, [e["_ref"] for e in entries if "_ref" in e]),
                _read_accounts,
                attempts=2,
            )
        finally:
            self.dismiss_open_menu_if_any()
            self.restore_sidebar(we_opened_sb)

    def trigger_account_switch(self, target_email: str) -> Dict[str, Any]:
        """
        Open `账号和设置`, click `target_email` in the nested account submenu, and press confirm
        if an immediate confirmation sheet/dialog appears.
        """
        want = target_email.strip().lower()
        self.dismiss_open_menu_if_any()
        self.dismiss_open_popover_if_any()
        we_opened_sb = self.ensure_sidebar_open()
        try:

            def _click_account(menu: int, entries: List[Dict[str, Any]]) -> Dict[str, Any]:
                active_email: Optional[str] = None
                available: List[str] = []
                target_ref: Optional[int] = None
                for ent in entries:
                    if ent["kind"] == "active_account" and not active_email:
                        active_email = ent["email"]
                    if ent["kind"] in ("active_account", "sub_account"):
                        em = ent["email"]
                        if em and em not in available:
                            available.append(em)
                    if ent["kind"] == "sub_account" and ent["email"] == want and target_ref is None:
                        target_ref = ent["_ref"]

                if active_email == want:
                    self._perform_action(menu, "AXCancel")
                    return {"already_active": True, "active_account": active_email, "accounts": available}

                if target_ref is None:
                    self._perform_action(menu, "AXCancel")
                    raise RuntimeError(f"ACCOUNT_NOT_FOUND:{','.join(available)}")

                rc = self._perform_action(target_ref, "AXPress")
                if rc != kAXErrorSuccess:
                    self._perform_action(menu, "AXCancel")
                    raise _RetryableMenuError(f"AXPress on account '{want}' returned {rc}")
                return {"already_active": False, "previous_account": active_email, "accounts": available}

            res = self._with_open_button_menu(
                self._find_account_menu_button,
                "ACCOUNT_MENU_BTN_MISSING",
                "ACCOUNT_MENU_EMPTY",
                self._collect_account_menu_tree,
                lambda entries: _release_all(self.ax, [e["_ref"] for e in entries if "_ref" in e]),
                _click_account,
                attempts=2,
            )
            if not res.get("already_active"):
                time.sleep(0.15)
                confirm_switch_dialog_if_present(self.pid)
            else:
                self.restore_sidebar(we_opened_sb)
            return res
        except Exception:
            self.dismiss_open_menu_if_any()
            self.restore_sidebar(we_opened_sb)
            raise

    def inspect_active_tasks(self) -> Dict[str, Any]:
        """
        Inspect ALL `sidebar.conversation.*` rows for `'进行中'` / `'in progress'` AND `stop_button`.
        Used by the Active-Task Safety Lock before switching accounts (since account switch restarts Gemini.app).
        """
        stop_btn = self._find_button(ids=self.stop_btn_ids, labels=self.stop_btn_labels)
        has_stop = stop_btn is not None
        if stop_btn:
            self.ax.release(stop_btn)

        we_opened_sb = self.ensure_sidebar_open()
        try:
            rows = self.list_sidebar_conversations()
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
            self.restore_sidebar(we_opened_sb)

    def _has_free_upgrade_banner(self) -> bool:
        hit = _walk_find(
            self.ax,
            self.win,
            lambda e, r: r in ("AXStaticText", "AXButton", "AXGroup")
            and any(
                bp.lower()
                in (
                    self.ax.attr_str(e, "AXValue")
                    or self.ax.attr_str(e, "AXDescription")
                    or self.ax.attr_str(e, "AXTitle")
                ).lower()
                for bp in FREE_UPGRADE_BANNER_PHRASES
            ),
            max_depth=14,
            skip_roles=_SKIP_ROLES,
        )
        if hit:
            self.ax.release(hit)
            return True
        return False

    def collect_window_tier_signals(self) -> Dict[str, Any]:
        """Collect pure-AX plan strings and Free upgrade banner signals from the main window."""
        nodes: List[int] = []
        _walk_collect(
            self.ax,
            self.win,
            lambda e, r: r in ("AXStaticText", "AXButton", "AXMenuButton"),
            nodes,
            max_depth=12,
            skip_roles=_SKIP_ROLES,
        )
        texts: List[str] = []
        try:
            for n in nodes:
                for attr in ("AXValue", "AXTitle", "AXDescription"):
                    v = self.ax.attr_str(n, attr).strip()
                    if v:
                        texts.append(v)
        finally:
            _release_all(self.ax, nodes)

        has_upgrade = any(any(bp.lower() in t.lower() for bp in FREE_UPGRADE_BANNER_PHRASES) for t in texts)
        return {
            "ax_texts": texts,
            "ax_tier": detect_ax_plan_tier(texts),
            "has_upgrade_banner": has_upgrade,
        }

    def check_composer_quota_banner(self) -> Optional[str]:
        """
        Inspect non-textarea elements in the main window for composer quota banners
        (Layer 3 silent-downgrade guard). Excludes `AXTextArea` so user prompt text never false-positives.
        """
        nodes: List[int] = []
        _walk_collect(
            self.ax,
            self.win,
            lambda e, r: r in ("AXStaticText", "AXButton"),
            nodes,
            max_depth=14,
            skip_roles=_SKIP_ROLES,
        )
        texts: List[str] = []
        try:
            for n in nodes:
                eid = self.ax.attr_str(n, "AXIdentifier")
                if eid.startswith(SIDEBAR_CONV_PREFIX):
                    continue
                for attr in ("AXValue", "AXDescription", "AXTitle"):
                    v = self.ax.attr_str(n, attr).strip()
                    if v:
                        texts.append(v)
        finally:
            _release_all(self.ax, nodes)
        return detect_composer_quota_banner(texts)

    def _find_settings_window(self) -> Optional[int]:
        """Return retained Settings `AXWindow` (containing `settings_search_field`), or `None`."""
        windows = self.ax.attr_children(self.app, "AXWindows")
        chosen: Optional[int] = None
        try:
            for w in windows:
                sf = _walk_find(
                    self.ax,
                    w,
                    lambda e, r: self.ax.attr_str(e, "AXIdentifier") in SETTINGS_SEARCH_FIELD_IDS,
                    max_depth=8,
                    skip_roles=_SKIP_MENUBAR_ONLY,
                )
                if sf:
                    self.ax.release(sf)
                    chosen = w
                    self.ax.retain(chosen)
                    break
        finally:
            _release_all(self.ax, windows)
        return chosen

    def _close_settings_window(self, settings_win: Optional[int]) -> None:
        if not settings_win:
            return
        close_btn = self.ax.attr_raw(settings_win, "AXCloseButton")
        if not close_btn:
            close_btn = _walk_find(
                self.ax,
                settings_win,
                lambda e, r: self.ax.attr_str(e, "AXSubrole") == "AXCloseButton",
                max_depth=4,
                skip_roles=frozenset(),
            )
        if close_btn:
            try:
                self._perform_action(close_btn, "AXPress")
                time.sleep(0.08)
            finally:
                self.ax.release(close_btn)

    def read_usage_limits(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        """
        Navigate `账号和设置 → 设置 → 用量限额` (`Account and settings → Settings → Usage limits`)
        completely via native AX under `_FocusGuard`, parse live usage quota, close the Settings
        window immediately, and restore focus & sidebar.
        """
        self.dismiss_open_menu_if_any()
        self.dismiss_open_popover_if_any()

        with _acquire_focus_guard(self.ax, self.pid) as focus_guard:
            we_opened_sb = False
            settings_win: Optional[int] = None
            settings_was_already_open = False
            active_email: Optional[str] = None
            all_emails: List[str] = []
            try:
                existing_sw = self._find_settings_window()
                if existing_sw:
                    settings_win = existing_sw
                    settings_was_already_open = True
                else:
                    we_opened_sb = self.ensure_sidebar_open()

                    def _click_settings(menu: int, entries: List[Dict[str, Any]]) -> bool:
                        nonlocal active_email, all_emails
                        settings_ref: Optional[int] = None
                        for ent in entries:
                            if ent["kind"] == "active_account" and not active_email:
                                active_email = ent["email"]
                            if ent["kind"] in ("active_account", "sub_account"):
                                em = ent["email"]
                                if em and em not in all_emails:
                                    all_emails.append(em)
                            if ent["kind"] == "settings" and settings_ref is None:
                                settings_ref = ent["_ref"]
                        if settings_ref is None:
                            self._perform_action(menu, "AXCancel")
                            raise RuntimeError("SETTINGS_MENU_ITEM_MISSING")
                        rc = self._perform_action(settings_ref, "AXPress")
                        if rc != kAXErrorSuccess:
                            self._perform_action(menu, "AXCancel")
                            raise _RetryableMenuError(f"AXPress on Settings returned {rc}")
                        return True

                    self._with_open_button_menu(
                        self._find_account_menu_button,
                        "ACCOUNT_MENU_BTN_MISSING",
                        "SETTINGS_MENU_ITEM_MISSING",
                        self._collect_account_menu_tree,
                        lambda entries: _release_all(self.ax, [e["_ref"] for e in entries if "_ref" in e]),
                        _click_settings,
                        attempts=2,
                    )

                    settings_win = _poll_until(
                        self._find_settings_window,
                        timeout_sec=2.5,
                        interval_sec=0.04,
                    )
                    if not settings_win:
                        raise RuntimeError("SETTINGS_WINDOW_MISSING")
                    # Immediately demote Settings window behind user's active app; AX reads work in background!
                    focus_guard.restore(only_if_gemini_raised=False)

                self.ax.set_timeout(settings_win, 1.0)

                # Collect any plan texts from the initial General tab too before switching tabs
                general_text_nodes: List[int] = []
                _walk_collect(
                    self.ax,
                    settings_win,
                    lambda e, r: r == "AXStaticText",
                    general_text_nodes,
                    max_depth=12,
                    skip_roles=frozenset(),
                )
                general_texts: List[str] = []
                try:
                    for tn in general_text_nodes:
                        v = (self.ax.attr_str(tn, "AXValue") or self.ax.attr_str(tn, "AXTitle")).strip()
                        if v:
                            general_texts.append(v)
                finally:
                    _release_all(self.ax, general_text_nodes)

                # Find AXOutline inside Settings window (CRITICAL: skip_roles=frozenset() so AXOutline is NOT skipped!)
                outline = _walk_find(
                    self.ax,
                    settings_win,
                    lambda e, r: r == "AXOutline",
                    max_depth=10,
                    skip_roles=frozenset(),
                )
                if not outline:
                    raise RuntimeError("SETTINGS_OUTLINE_MISSING")
                try:
                    rows = self.ax.attr_children(outline, "AXRows")
                    if not rows:
                        rows = self.ax.attr_children(outline, "AXChildren")
                    target_row: Optional[int] = None
                    try:
                        for row in rows:
                            hit = _walk_find(
                                self.ax,
                                row,
                                lambda e, r: any(
                                    lbl.lower()
                                    in (
                                        self.ax.attr_str(e, "AXValue")
                                        or self.ax.attr_str(e, "AXTitle")
                                        or self.ax.attr_str(e, "AXDescription")
                                    ).lower()
                                    for lbl in USAGE_LIMITS_ROW_LABELS
                                ),
                                max_depth=6,
                                skip_roles=frozenset(),
                            )
                            if hit:
                                self.ax.release(hit)
                                target_row = row
                                break
                        if target_row is None:
                            raise RuntimeError("USAGE_LIMITS_ROW_MISSING")
                        rc_sel = self._set_bool_attr(target_row, "AXSelected", True)
                        if rc_sel != kAXErrorSuccess:
                            self._perform_action(target_row, "AXPress")
                    finally:
                        _release_all(self.ax, rows)
                finally:
                    self.ax.release(outline)
                focus_guard.restore(only_if_gemini_raised=True)

                # Wait until Usage Limits texts ("当前用量"/"Current usage" or "%") render
                def _collect_settings_texts() -> List[str]:
                    assert settings_win is not None
                    t_nodes: List[int] = []
                    _walk_collect(
                        self.ax,
                        settings_win,
                        lambda e, r: r == "AXStaticText",
                        t_nodes,
                        max_depth=14,
                        skip_roles=frozenset(),
                    )
                    vals: List[str] = []
                    try:
                        for tn in t_nodes:
                            v = (self.ax.attr_str(tn, "AXValue") or self.ax.attr_str(tn, "AXTitle")).strip()
                            if v:
                                vals.append(v)
                    finally:
                        _release_all(self.ax, t_nodes)
                    return vals

                def _poll_usage_texts() -> Optional[List[str]]:
                    txts = _collect_settings_texts()
                    if any(("当前用量" in t or "current usage" in t.lower() or "%" in t) for t in txts):
                        return txts
                    return None

                usage_texts = _poll_until(
                    _poll_usage_texts,
                    timeout_sec=2.5,
                    interval_sec=0.05,
                )
                if usage_texts is None:
                    usage_texts = _collect_settings_texts()

                if force_refresh:
                    reload_btn = _walk_find(
                        self.ax,
                        settings_win,
                        lambda e, r: _button_matches(self.ax, e, r, labels=RELOAD_BTN_LABELS),
                        max_depth=12,
                        skip_roles=frozenset(),
                    )
                    if reload_btn:
                        try:
                            self._perform_action(reload_btn, "AXPress")
                        finally:
                            self.ax.release(reload_btn)
                        time.sleep(0.75)
                        refreshed = _collect_settings_texts()
                        if refreshed:
                            usage_texts = refreshed

                parsed_quota = parse_usage_limits_texts(usage_texts)
                if "ax_detected_tier" not in parsed_quota:
                    gen_tier = detect_ax_plan_tier(general_texts)
                    if gen_tier:
                        parsed_quota["ax_detected_tier"] = gen_tier
                if active_email:
                    parsed_quota["active_account"] = active_email
                if all_emails:
                    parsed_quota["accounts"] = all_emails
                return parsed_quota
            finally:
                if settings_win and not settings_was_already_open:
                    self._close_settings_window(settings_win)
                self.ax.release(settings_win)
                self.dismiss_open_menu_if_any()
                self.restore_sidebar(we_opened_sb)
                focus_guard.restore_after_window_close(settle_sec=0.14)

    # -----------------------------------------------------------------------
    # Deep Research Activation (`附加` / `Attach` -> `更多工具` -> `Deep Research`)
    # -----------------------------------------------------------------------

    def _find_attach_button(self) -> Optional[int]:
        return self._find_button(labels=ATTACH_BTN_LABELS, help_substrs=ATTACH_BTN_HELP_SUBSTRS)

    def _collect_attach_menu_items(self, menu: int) -> List[Tuple[str, int]]:
        mitems: List[int] = []
        _walk_collect(self.ax, menu, lambda e, r: r == "AXMenuItem", mitems, max_depth=8)
        out: List[Tuple[str, int]] = []
        for mi in mitems:
            if self.ax.attr_bool(mi, "AXEnabled") is False:
                self.ax.release(mi)
                continue
            title = (self.ax.attr_str(mi, "AXTitle") or self.ax.attr_str(mi, "AXDescription")).strip()
            out.append((title, mi))
        return out

    def activate_deep_research_tool(self) -> None:
        """Activate `Deep Research` via `附加` (`⌘U`) -> `更多工具` (`More tools`) -> `Deep Research`."""
        if self._is_deep_research_active():
            return

        def _pick_dr(menu: int, entries: List[Tuple[str, int]]) -> bool:
            target_mi: Optional[int] = None
            for title, mi in entries:
                first_line = title.splitlines()[0].strip() if title else ""
                if first_line in DEEP_RESEARCH_MENU_TITLES or any(
                    first_line.lower() == t.lower() for t in DEEP_RESEARCH_MENU_TITLES
                ):
                    target_mi = mi
                    break
            if target_mi is None:
                self._perform_action(menu, "AXCancel")
                raise RuntimeError("DEEP_RESEARCH_TOOL_MISSING")
            rc = self._perform_action(target_mi, "AXPress")
            if rc != kAXErrorSuccess:
                self._perform_action(menu, "AXCancel")
                raise _RetryableMenuError(f"AXPress on Deep Research returned {rc}")
            return True

        self._with_open_button_menu(
            self._find_attach_button,
            "ATTACH_BTN_MISSING",
            "DEEP_RESEARCH_TOOL_MISSING",
            self._collect_attach_menu_items,
            lambda entries: _release_all(self.ax, [mi for _, mi in entries]),
            _pick_dr,
            attempts=2,
        )

        verified = _poll_until(
            lambda: True if self._is_deep_research_active() else None,
            timeout_sec=2.0,
            interval_sec=0.04,
        )
        if not verified:
            raise RuntimeError("DEEP_RESEARCH_TOOL_MISSING")

    # -----------------------------------------------------------------------
    # Model & Thinking Level Selection (`tab_stop_model_selector` `AXPopover`)
    # -----------------------------------------------------------------------

    def _open_model_popover(self) -> Tuple[int, str]:
        """
        Press `tab_stop_model_selector` and wait for the top-level `AXPopover`.
        Retries once if a preceding mode switch or popover teardown animation absorbed the first press.
        Returns `(retained_popover_ref, selector_desc)`. Caller MUST release `retained_popover_ref`.
        """
        trig_desc = ""
        for attempt in range(3):
            if attempt > 0:
                self.dismiss_open_popover_if_any()
                time.sleep(0.18)
            msel = self._find_button(ids=MODEL_SELECTOR_IDS)
            if not msel:
                raise RuntimeError("MODEL_SELECTOR_MISSING")
            try:
                trig_desc = self.ax.attr_str(msel, "AXDescription") or self.ax.attr_str(msel, "AXTitle")
                rc = self._perform_action(msel, "AXPress")
                if rc != kAXErrorSuccess:
                    raise RuntimeError(f"MODEL_SELECTOR_PRESS_FAILED:{rc}")
            finally:
                self.ax.release(msel)

            pop = _poll_until(
                lambda: _walk_find(self.ax, self.win, lambda e, r: r == "AXPopover", max_depth=14),
                timeout_sec=1.0 if attempt == 0 else 1.4,
                interval_sec=0.025,
            )
            if pop:
                # Wait briefly for SwiftUI AXHostingView inside AXPopover to hydrate its buttons.
                def _has_pop_children() -> Optional[bool]:
                    kids = self._collect_direct_popover_buttons(pop)
                    n = len(kids)
                    _release_all(self.ax, [b["_ref"] for b in kids if "_ref" in b])
                    return True if n > 0 else None

                _poll_until(_has_pop_children, timeout_sec=0.5, interval_sec=0.025)
                return pop, trig_desc
        raise RuntimeError("MODEL_POPOVER_MISSING")

    def _collect_direct_popover_buttons(self, pop: int) -> List[Dict[str, Any]]:
        """
        Collect `AXButton` children inside `pop` (excluding buttons inside any nested `AXPopover`).
        Caller MUST release every `item["_ref"]`.
        """
        btns: List[int] = []
        children = self.ax.attr_children(pop)
        try:
            for child in children:
                _walk_collect(
                    self.ax,
                    child,
                    lambda e, r: r == "AXButton",
                    btns,
                    max_depth=5,
                    skip_roles=_SKIP_ROLES | frozenset({"AXPopover"}),
                )
        finally:
            _release_all(self.ax, children)
        records: List[Dict[str, Any]] = []
        for b in btns:
            lbl = (self.ax.attr_str(b, "AXDescription") or self.ax.attr_str(b, "AXTitle")).strip()
            val = self.ax.attr_str(b, "AXValue").strip()
            hlp = self.ax.attr_str(b, "AXHelp").strip() if hasattr(self.ax, "attr_str") else ""
            sel = self.ax.attr_bool(b, "AXSelected") is True
            en = self.ax.attr_bool(b, "AXEnabled") is not False
            records.append(
                {
                    "label": lbl,
                    "value": val,
                    "help": hlp,
                    "selected": sel,
                    "enabled": en,
                    "_ref": b,
                }
            )
        return records

    def list_models(self) -> Dict[str, Any]:
        """Open `tab_stop_model_selector` under `_FocusGuard`, parse live models & thinking level, and dismiss."""
        with _acquire_focus_guard(self.ax, self.pid) as focus_guard:
            pop: Optional[int] = None
            raw_btns: List[Dict[str, Any]] = []
            try:
                self.dismiss_open_popover_if_any()
                pop, trig_desc = self._open_model_popover()
                raw_btns = self._collect_direct_popover_buttons(pop)
                parsed = parse_model_popover_snapshot(raw_btns, trigger_description=trig_desc)
                # Strip internal _ref handles before returning
                clean_models = [
                    {k: v for k, v in m.items() if not k.startswith("_")}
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
                _release_all(self.ax, [b["_ref"] for b in raw_btns if "_ref" in b])
                self.ax.release(pop)
                self.dismiss_open_popover_if_any()
                focus_guard.restore(only_if_gemini_raised=True)

    def select_model(
        self,
        model: Optional[str],
        thinking: Optional[str] = None,
        *,
        mode: str = "ask",
        guard_default_quota: bool = False,
    ) -> Dict[str, Any]:
        """
        Select `model` and/or `thinking` level (`low` | `medium` | `high`) via `tab_stop_model_selector`,
        enforcing Layer-2 Silent-Downgrade prevention:
          - If the requested model (or in `task` mode with `guard_default_quota=True` and no `--model`,
            when `carbon`/`neon` is active/default and marked `quota_reached`) is disabled or `quota_reached`,
            raises `RuntimeError("MODEL_QUOTA_EXHAUSTED:<key>:<reason>")`.
          - If pressing the requested model button fails to switch `tab_stop_model_selector` to that model,
            raises `RuntimeError("MODEL_QUOTA_EXHAUSTED:<key>:selector_rejected_switch")`.
        """
        if not model and not thinking and not guard_default_quota:
            msel = self._find_button(ids=MODEL_SELECTOR_IDS)
            desc = ""
            if msel:
                desc = self.ax.attr_str(msel, "AXDescription") or self.ax.attr_str(msel, "AXTitle")
                self.ax.release(msel)
            return {"selected_model": None, "thinking_level": None, "selector_description": desc}

        with _acquire_focus_guard(self.ax, self.pid) as focus_guard:
            selected_key: Optional[str] = None
            applied_thinking: Optional[str] = None
            try:
                self.dismiss_open_popover_if_any()

                # Step 1: Model selection (or Layer-2 default quota inspection)
                pop, trig_desc = self._open_model_popover()
                raw_btns = self._collect_direct_popover_buttons(pop)
                try:
                    parsed = parse_model_popover_snapshot(raw_btns, trigger_description=trig_desc)
                    selected_key = parsed["selected_model"]
                    applied_thinking = parsed["thinking_level"]

                    if model:
                        matched = match_requested_model(parsed["models"], model)
                        if matched is None:
                            avail = [m["key"] for m in parsed["models"]]
                            raise RuntimeError(f"MODEL_NOT_AVAILABLE:{','.join(avail)}")

                        if not matched.get("enabled", True) or matched.get("quota_reached"):
                            raise RuntimeError(f"MODEL_QUOTA_EXHAUSTED:{matched['key']}:{matched['label']}")

                        selected_key = matched["key"]
                        if not matched.get("selected"):
                            rc = self._perform_action(matched["_ref"], "AXPress")
                            if rc != kAXErrorSuccess:
                                raise RuntimeError(f"MODEL_CLICK_FAILED:{rc}")
                            switched = _poll_until(
                                lambda: True
                                if self._selector_reflects_model(matched["key"], matched["name"])
                                else None,
                                timeout_sec=1.2,
                                interval_sec=0.03,
                            )
                            if not switched:
                                raise RuntimeError(
                                    f"MODEL_QUOTA_EXHAUSTED:{matched['key']}:selector_rejected_switch"
                                )
                        elif not thinking:
                            self.dismiss_open_popover_if_any()
                            return {
                                "selected_model": selected_key,
                                "thinking_level": applied_thinking,
                                "selector_description": self._read_selector_desc(),
                            }
                    elif guard_default_quota:
                        # No explicit --model: in Task Mode (or auto-guarded dispatch), ensure Gemini didn't
                        # silently downgrade away from exhausted Carbon/Neon!
                        for m in parsed["models"]:
                            if m["key"] in ("carbon", "neon") and m.get("quota_reached"):
                                if m.get("selected") or mode == "task":
                                    # If selected model itself is quota_reached, or in task mode where Carbon/Neon
                                    # hit limit and forced weak fallback (e.g. Helium), block silent downgrade
                                    if m.get("selected") or selected_key not in ("carbon", "neon"):
                                        raise RuntimeError(f"MODEL_QUOTA_EXHAUSTED:{m['key']}:{m['label']}")
                        if not thinking:
                            self.dismiss_open_popover_if_any()
                            return {
                                "selected_model": selected_key,
                                "thinking_level": applied_thinking,
                                "selector_description": self._read_selector_desc(),
                            }
                finally:
                    _release_all(self.ax, [b["_ref"] for b in raw_btns if "_ref" in b])
                    self.ax.release(pop)

                # Step 2: Thinking level selection (if requested)
                if thinking:
                    want_thinking = thinking.strip().lower()
                    if model:
                        _poll_until(
                            lambda: True
                            if _walk_find(self.ax, self.win, lambda e, r: r == "AXPopover", max_depth=14) is None
                            else None,
                            timeout_sec=0.45,
                            interval_sec=0.03,
                        )
                        time.sleep(0.08)
                    pop2 = _walk_find(self.ax, self.win, lambda e, r: r == "AXPopover", max_depth=14)
                    if not pop2:
                        pop2, trig_desc2 = self._open_model_popover()
                    else:
                        trig_desc2 = self._read_selector_desc()

                    raw_btns2 = self._collect_direct_popover_buttons(pop2)
                    try:
                        parsed2 = parse_model_popover_snapshot(raw_btns2, trigger_description=trig_desc2)
                        t_btn_info = parsed2.get("_thinking_button")
                        if not parsed2["thinking_supported"] or not t_btn_info:
                            raise RuntimeError("THINKING_LEVEL_UNSUPPORTED")

                        applied_thinking = want_thinking
                        if parsed2["thinking_level"] != want_thinking:
                            t_btn_ref = t_btn_info["_ref"]
                            rc_t = self._perform_action(t_btn_ref, "AXPress")
                            if rc_t != kAXErrorSuccess:
                                raise RuntimeError(f"THINKING_BTN_CLICK_FAILED:{rc_t}")

                            nested_pop = _poll_until(
                                lambda: self._find_nested_thinking_popover(pop2, t_btn_ref),
                                timeout_sec=1.2,
                                interval_sec=0.025,
                            )
                            if not nested_pop:
                                raise RuntimeError("THINKING_POPOVER_MISSING")

                            def _poll_nested_btns() -> Optional[List[Dict[str, Any]]]:
                                btns = self._collect_direct_popover_buttons(nested_pop)
                                if btns:
                                    return btns
                                return None

                            nested_btns = _poll_until(_poll_nested_btns, timeout_sec=0.6, interval_sec=0.03) or []
                            try:
                                target_opt = next(
                                    (b for b in nested_btns if match_thinking_option(b["label"], want_thinking)),
                                    None,
                                )
                                if not target_opt:
                                    raise RuntimeError("THINKING_LEVEL_UNSUPPORTED")
                                if not target_opt.get("selected"):
                                    rc_opt = self._perform_action(target_opt["_ref"], "AXPress")
                                    if rc_opt != kAXErrorSuccess:
                                        raise RuntimeError(f"THINKING_OPTION_CLICK_FAILED:{rc_opt}")
                                    time.sleep(0.08)
                            finally:
                                _release_all(self.ax, [b["_ref"] for b in nested_btns if "_ref" in b])
                                self.ax.release(nested_pop)
                    finally:
                        _release_all(self.ax, [b["_ref"] for b in raw_btns2 if "_ref" in b])
                        self.ax.release(pop2)

                self.dismiss_open_popover_if_any()
                return {
                    "selected_model": selected_key,
                    "thinking_level": applied_thinking,
                    "selector_description": self._read_selector_desc(),
                }
            finally:
                self.dismiss_open_popover_if_any()
                focus_guard.restore(only_if_gemini_raised=True)

    def _find_nested_thinking_popover(self, outer_pop: int, thinking_btn: int) -> Optional[int]:
        inner = _walk_find(self.ax, thinking_btn, lambda e, r: r == "AXPopover", max_depth=5)
        if inner:
            return inner
        pops: List[int] = []
        _walk_collect(self.ax, self.win, lambda e, r: r == "AXPopover", pops, max_depth=16)
        chosen: Optional[int] = None
        for p in pops:
            if p != outer_pop:
                chosen = p
                self.ax.retain(chosen)
                break
        _release_all(self.ax, pops)
        return chosen

    def _read_selector_desc(self) -> str:
        msel = self._find_button(ids=MODEL_SELECTOR_IDS)
        if not msel:
            return ""
        try:
            return self.ax.attr_str(msel, "AXDescription") or self.ax.attr_str(msel, "AXTitle")
        finally:
            self.ax.release(msel)

    def _selector_reflects_model(self, key: str, name: str) -> bool:
        desc = self._read_selector_desc()
        if not desc:
            return False
        low = desc.lower()
        if key == "auto":
            return "自动" in desc or "auto" in low
        return key in low or name.lower() in low

    # -----------------------------------------------------------------------
    # Connected Folders Menu Operations (Task Mode)
    # -----------------------------------------------------------------------

    def _collect_menu_folder_entries(self, menu: int) -> List[Tuple[Dict[str, str], int]]:
        """
        Return `[(folder_dict, retained_menu_item_ref), ...]` for all enabled folder rows in `menu`.
        Caller MUST release every returned `retained_menu_item_ref`.
        """
        mitems: List[int] = []
        _walk_collect(self.ax, menu, lambda e, r: r == "AXMenuItem", mitems, max_depth=6)
        entries: List[Tuple[Dict[str, str], int]] = []
        for mi in mitems:
            if self.ax.attr_bool(mi, "AXEnabled") is False:
                self.ax.release(mi)
                continue
            val = self.ax.attr_str(mi, "AXValue").strip()
            if not val or not (val.startswith("~") or val.startswith("/")):
                self.ax.release(mi)
                continue
            title = (self.ax.attr_str(mi, "AXTitle") or self.ax.attr_str(mi, "AXDescription")).strip()
            resolved = str(Path(os.path.expanduser(val)).resolve())
            entries.append(
                (
                    {"name": title, "path": val, "resolved_path": resolved},
                    mi,
                )
            )
        return entries

    def _with_open_folder_menu(
        self,
        handler: Callable[[int, List[Tuple[Dict[str, str], int]]], Any],
        *,
        attempts: int = 2,
    ) -> Any:
        def _find_fbtn() -> Optional[int]:
            fbtn, _, _ = self.find_folder_chip()
            return fbtn

        return self._with_open_button_menu(
            _find_fbtn,
            "FOLDER_CHIP_MISSING",
            "FOLDER_MENU_EMPTY",
            self._collect_menu_folder_entries,
            lambda entries: _release_all(self.ax, [mi for _, mi in entries]),
            handler,
            attempts=attempts,
        )

    def read_authorized_folders(self) -> List[Dict[str, str]]:
        """Read all Connected Folder entries and immediately cancel the menu (~0.25s total)."""

        def _read(menu: int, entries: List[Tuple[Dict[str, str], int]]) -> List[Dict[str, str]]:
            folders = [dict(info) for info, _ in entries]
            self._perform_action(menu, "AXCancel")
            return folders

        return self._with_open_folder_menu(_read, attempts=2)

    def mount_folders(
        self,
        resolve_targets: Callable[[List[Dict[str, str]]], List[Dict[str, str]]],
    ) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
        live_folders: List[Dict[str, str]] = []
        targets: List[Dict[str, str]] = []
        mounted: List[Dict[str, str]] = []

        def _pick_first(menu: int, entries: List[Tuple[Dict[str, str], int]]) -> Dict[str, str]:
            nonlocal live_folders, targets
            live_folders = [dict(info) for info, _ in entries]
            targets = resolve_targets(live_folders)
            if not targets:
                self._perform_action(menu, "AXCancel")
                raise RuntimeError("NO_TARGET_FOLDERS")
            want = targets[0]["resolved_path"]
            for info, mi in entries:
                if info["resolved_path"] == want:
                    rc = self._perform_action(mi, "AXPress")
                    if rc != kAXErrorSuccess:
                        self._perform_action(menu, "AXCancel")
                        raise _RetryableMenuError(f"AXPress on folder item returned {rc}")
                    return dict(info)
            self._perform_action(menu, "AXCancel")
            raise RuntimeError(f"Target folder disappeared from menu: {want}")

        first_mounted = self._with_open_folder_menu(_pick_first, attempts=2)

        chip_after_first = _poll_until(
            lambda: self._verify_chip_mounted(prev_label=None, require_remove=True),
            timeout_sec=1.5,
            interval_sec=0.025,
        )
        if chip_after_first is None:
            first_mounted = self._with_open_folder_menu(_pick_first, attempts=2)
            chip_after_first = _poll_until(
                lambda: self._verify_chip_mounted(prev_label=None, require_remove=True),
                timeout_sec=1.5,
                interval_sec=0.025,
            )
            if chip_after_first is None:
                raise RuntimeError(f"FOLDER_MOUNT_UNVERIFIED:{first_mounted['path']}")

        mounted.append(first_mounted)
        prev_chip_label = chip_after_first

        for extra in targets[1:]:
            want = extra["resolved_path"]

            def _pick_extra(menu: int, entries: List[Tuple[Dict[str, str], int]]) -> Dict[str, str]:
                for info, mi in entries:
                    if info["resolved_path"] == want:
                        rc = self._perform_action(mi, "AXPress")
                        if rc != kAXErrorSuccess:
                            self._perform_action(menu, "AXCancel")
                            raise _RetryableMenuError(f"AXPress on extra folder item returned {rc}")
                        return dict(info)
                self._perform_action(menu, "AXCancel")
                raise RuntimeError(f"EXTRA_FOLDER_MISSING:{extra['path']}")

            picked_extra = self._with_open_folder_menu(_pick_extra, attempts=2)
            new_chip_label = _poll_until(
                lambda: self._verify_chip_mounted(prev_label=prev_chip_label, require_remove=True),
                timeout_sec=1.5,
                interval_sec=0.025,
            )
            if new_chip_label is None:
                raise RuntimeError(f"EXTRA_FOLDER_MOUNT_UNVERIFIED:{extra['path']}")
            prev_chip_label = new_chip_label
            mounted.append(picked_extra)

        return live_folders, mounted

    def _verify_chip_mounted(self, *, prev_label: Optional[str], require_remove: bool) -> Optional[str]:
        chip, lbl, has_rem = self.find_folder_chip()
        if chip:
            self.ax.release(chip)
        if not chip:
            return None
        if require_remove and not has_rem:
            return None
        if lbl in self.folder_btn_labels:
            return None
        if prev_label is not None and lbl == prev_label:
            return None
        return lbl

    # -----------------------------------------------------------------------
    # Pure-AX `NSOpenPanel` Folder Authorization (`open-panel`, v0.4.0)
    # -----------------------------------------------------------------------

    def _collect_folder_menu_with_actions(self, menu: int) -> List[Dict[str, Any]]:
        """Collect both existing folder entries and `'Add new folder…'` from Connected Folders `AXMenu`."""
        mitems: List[int] = []
        _walk_collect(self.ax, menu, lambda e, r: r == "AXMenuItem", mitems, max_depth=6)
        entries: List[Dict[str, Any]] = []
        for mi in mitems:
            if self.ax.attr_bool(mi, "AXEnabled") is False:
                self.ax.release(mi)
                continue
            val = self.ax.attr_str(mi, "AXValue").strip()
            title = (self.ax.attr_str(mi, "AXTitle") or self.ax.attr_str(mi, "AXDescription")).strip()
            eid = self.ax.attr_str(mi, "AXIdentifier").strip()
            if val and (val.startswith("~") or val.startswith("/")):
                resolved = str(Path(os.path.expanduser(val)).resolve())
                entries.append(
                    {
                        "kind": "folder",
                        "info": {"name": title, "path": val, "resolved_path": resolved},
                        "_ref": mi,
                    }
                )
                continue
            norm_title = title.replace("...", "…")
            if (
                title in ADD_NEW_FOLDER_MENU_TITLES
                or norm_title in ("添加新文件夹…", "Add new folder…")
                or "添加新文件夹" in title
                or "add new folder" in title.lower()
            ):
                entries.append({"kind": "add_new_folder", "title": title, "id": eid, "_ref": mi})
                continue
            self.ax.release(mi)
        return entries

    def _find_open_panel_window(self) -> Optional[int]:
        """Return retained `NSOpenPanel` `AXWindow` (`AXIdentifier == 'open-panel'`), or `None`."""
        windows = self.ax.attr_children(self.app, "AXWindows")
        chosen: Optional[int] = None
        try:
            for w in windows:
                if self.ax.attr_str(w, "AXIdentifier") == OPEN_PANEL_WINDOW_ID:
                    chosen = w
                    self.ax.retain(chosen)
                    break
        finally:
            _release_all(self.ax, windows)
        return chosen

    def _cancel_open_panel_if_present(self) -> bool:
        """Press `CancelButton` (`id='CancelButton'`) if `open-panel` is still open so it never dangles."""
        panel = self._find_open_panel_window()
        if not panel:
            return False
        try:
            self.ax.set_timeout(panel, 1.0)
            open_menu = _walk_find(
                self.ax, panel, lambda e, r: r == "AXMenu", max_depth=10, skip_roles=frozenset()
            )
            if open_menu:
                try:
                    self._perform_action(open_menu, "AXCancel")
                finally:
                    self.ax.release(open_menu)
            cancel_btn = _walk_find(
                self.ax,
                panel,
                lambda e, r: _button_matches(
                    self.ax,
                    e,
                    r,
                    ids=(OPEN_PANEL_CANCEL_BTN_ID,),
                    labels=OPEN_PANEL_CANCEL_LABELS,
                ),
                max_depth=12,
                skip_roles=frozenset(),
            )
            if cancel_btn:
                try:
                    self._perform_action(cancel_btn, "AXPress")
                finally:
                    self.ax.release(cancel_btn)
            else:
                self._perform_action(panel, "AXCancel")
        finally:
            self.ax.release(panel)
        _poll_until(
            lambda: True if self._find_open_panel_window() is None else None,
            timeout_sec=1.2,
            interval_sec=0.03,
        )
        return True

    def _read_open_panel_where_value(self, panel_win: int) -> str:
        where_btn = _walk_find(
            self.ax,
            panel_win,
            lambda e, r: r == "AXPopUpButton" and self.ax.attr_str(e, "AXIdentifier") == OPEN_PANEL_WHERE_POPUP_ID,
            max_depth=10,
            skip_roles=frozenset(),
        )
        if not where_btn:
            return ""
        try:
            return _strip_bidi_isolates(
                self.ax.attr_str(where_btn, "AXValue") or self.ax.attr_str(where_btn, "AXTitle")
            )
        finally:
            self.ax.release(where_btn)

    def _cancel_consent_sheet_if_present(self) -> bool:
        """Dismiss any dangling folder-consent `AXSheet`/`AXDialog` on the main window so errors never leave it stuck."""
        sheet = _walk_find(
            self.ax,
            self.win,
            lambda e, r: r in ("AXSheet", "AXDialog"),
            max_depth=6,
            skip_roles=frozenset(),
        )
        if not sheet:
            return False
        try:
            c_btn = _walk_find(
                self.ax,
                sheet,
                lambda e, r: _button_matches(
                    self.ax,
                    e,
                    r,
                    ids=("action-button-2",),
                    labels=("取消", "Cancel", "好", "OK", "确定"),
                ),
                max_depth=8,
                skip_roles=frozenset(),
            )
            if c_btn:
                try:
                    self._perform_action(c_btn, "AXPress")
                finally:
                    self.ax.release(c_btn)
            else:
                self._perform_action(sheet, "AXCancel")
        finally:
            self.ax.release(sheet)
        _poll_until(
            lambda: True
            if _walk_find(
                self.ax,
                self.win,
                lambda e, r: r in ("AXSheet", "AXDialog"),
                max_depth=6,
                skip_roles=frozenset(),
            )
            is None
            else None,
            timeout_sec=1.2,
            interval_sec=0.04,
        )
        return True

    def _open_panel_popup_and_pick(
        self,
        panel_win: int,
        trigger_btn: int,
        pick_item: Callable[[List[Tuple[str, int]]], Optional[int]],
        *,
        focus_guard: Optional[Any] = None,
    ) -> bool:
        """Open an `AXPopUpButton` / `AXMenuButton` inside `open-panel` on a worker thread and press a matched item."""
        self.ax.retain(trigger_btn)
        press_done = threading.Event()

        def _worker() -> None:
            try:
                self.ax.set_timeout(trigger_btn, 1.5)
                self.ax.perform_action(trigger_btn, "AXPress")
            finally:
                self.ax.release(trigger_btn)
                press_done.set()

        with self._mutating_op(focus_guard):
            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            time.sleep(0.02)
        menu: Optional[int] = None
        mitems: List[int] = []
        clicked = False
        try:
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                time.sleep(0.02)
                if menu is None:
                    menu = _walk_find(
                        self.ax, trigger_btn, lambda e, r: r == "AXMenu", max_depth=4, skip_roles=frozenset()
                    )
                if menu is None:
                    menu = _walk_find(
                        self.ax, panel_win, lambda e, r: r == "AXMenu", max_depth=12, skip_roles=frozenset()
                    )
                if menu is not None:
                    _walk_collect(
                        self.ax, menu, lambda e, r: r == "AXMenuItem", mitems, max_depth=6, skip_roles=frozenset()
                    )
                    if mitems:
                        break
                if press_done.is_set() and menu is None:
                    break
            if menu is not None and mitems:
                labeled: List[Tuple[str, int]] = []
                for mi in mitems:
                    if self.ax.attr_bool(mi, "AXEnabled") is False:
                        continue
                    lbl = _strip_bidi_isolates(
                        self.ax.attr_str(mi, "AXTitle") or self.ax.attr_str(mi, "AXDescription")
                    )
                    labeled.append((lbl, mi))
                chosen_mi = pick_item(labeled)
                if chosen_mi is not None:
                    if chosen_mi == -1:
                        # Sentinel meaning already at top/current item; just cancel menu
                        self._perform_action(menu, "AXCancel")
                        clicked = True
                    elif self._perform_action(chosen_mi, "AXPress") in (kAXErrorSuccess, -25204, -25205):
                        clicked = True
                    else:
                        self._perform_action(menu, "AXCancel")
                else:
                    self._perform_action(menu, "AXCancel")
            elif menu is not None:
                self._perform_action(menu, "AXCancel")
        finally:
            _release_all(self.ax, mitems)
            if menu is not None:
                self.ax.release(menu)
            t.join(timeout=1.5)
            if focus_guard is not None:
                focus_guard.restore(only_if_gemini_raised=True)
        return clicked

    def _extract_outline_row_texts(self, row: int) -> List[str]:
        nodes: List[int] = []
        _walk_collect(
            self.ax,
            row,
            lambda e, r: r in ("AXTextField", "AXStaticText", "AXCell"),
            nodes,
            max_depth=5,
            skip_roles=frozenset(),
        )
        texts: List[str] = []
        try:
            for attr in ("AXValue", "AXTitle", "AXDescription"):
                rv = _strip_bidi_isolates(self.ax.attr_str(row, attr))
                if rv:
                    texts.append(rv)
            for n in nodes:
                for attr in ("AXValue", "AXTitle", "AXDescription"):
                    v = _strip_bidi_isolates(self.ax.attr_str(n, attr))
                    if v:
                        texts.append(v)
        finally:
            _release_all(self.ax, nodes)
        return texts

    def _click_open_panel_sidebar_labels(
        self,
        panel_win: int,
        outlines: Sequence[int],
        want_labels: Sequence[str],
    ) -> bool:
        """Select a matching favorite in the NSOpenPanel sidebar and verify `where popup` updates."""
        for sb_outline in outlines:
            rows = self._get_listview_rows(sb_outline)
            matched_row: Optional[int] = None
            try:
                for row in rows:
                    r_texts = self._extract_outline_row_texts(row)
                    if any(t in want_labels for t in r_texts):
                        matched_row = row
                        break
                if matched_row is not None:
                    # If row is already selected but panel navigated elsewhere, re-trigger via AXPress too
                    if self._read_open_panel_where_value(panel_win) in want_labels:
                        return True
                    rc = self._set_bool_attr(matched_row, "AXSelected", True)
                    if rc != kAXErrorSuccess:
                        rc = self._perform_action(matched_row, "AXPress")
                    if rc == kAXErrorSuccess:
                        switched = _poll_until(
                            lambda: True
                            if self._read_open_panel_where_value(panel_win) in want_labels
                            else None,
                            timeout_sec=0.85,
                            interval_sec=0.03,
                        )
                        if switched:
                            return True
                        # Retry once via AXPress in case AXSelected was already True
                        if self._perform_action(matched_row, "AXPress") == kAXErrorSuccess:
                            switched2 = _poll_until(
                                lambda: True
                                if self._read_open_panel_where_value(panel_win) in want_labels
                                else None,
                                timeout_sec=0.75,
                                interval_sec=0.03,
                            )
                            if switched2:
                                return True
            finally:
                _release_all(self.ax, rows)
        return False

    def _jump_open_panel_where_ancestor(
        self,
        panel_win: int,
        cand_root: Path,
        cand_labels: Sequence[str],
        *,
        focus_guard: Optional[Any] = None,
    ) -> bool:
        """Use `where popup` ancestor chain to jump to `cand_root` and verify `where popup` updates."""
        where_btn = _walk_find(
            self.ax,
            panel_win,
            lambda e, r: r == "AXPopUpButton"
            and self.ax.attr_str(e, "AXIdentifier") == OPEN_PANEL_WHERE_POPUP_ID,
            max_depth=10,
            skip_roles=frozenset(),
        )
        if not where_btn:
            return False
        picked_label: List[str] = []
        try:
            def _pick_ancestor(
                items: List[Tuple[str, int]],
                want_labels: Sequence[str] = cand_labels,
                is_root: bool = (cand_root == Path("/")),
            ) -> Optional[int]:
                for idx, (lbl, mi) in enumerate(items):
                    if lbl in want_labels:
                        picked_label.append(lbl)
                        return -1 if idx == 0 else mi
                if is_root:
                    # Boot volume item immediately follows 'Users' / '用户' in ancestor chain
                    for idx, (lbl, _) in enumerate(items):
                        if lbl in ("Users", "用户") and idx + 1 < len(items):
                            picked_label.append(items[idx + 1][0])
                            return items[idx + 1][1]
                    # Also handle starting inside `/Applications` where boot volume follows it
                    for idx, (lbl, _) in enumerate(items):
                        if lbl in ("Applications", "应用程序") and idx + 1 < len(items):
                            picked_label.append(items[idx + 1][0])
                            return items[idx + 1][1]
                return None

            if not self._open_panel_popup_and_pick(
                panel_win, where_btn, _pick_ancestor, focus_guard=focus_guard
            ):
                return False

            expected_labels = tuple(picked_label) if picked_label else tuple(cand_labels)
            verified = _poll_until(
                lambda: True if self._read_open_panel_where_value(panel_win) in expected_labels else None,
                timeout_sec=1.0,
                interval_sec=0.03,
            )
            return bool(verified)
        finally:
            self.ax.release(where_btn)

    def _select_open_panel_root(
        self,
        panel_win: int,
        resolved: Path,
        *,
        focus_guard: Optional[Any] = None,
    ) -> Path:
        """
        Jump `open-panel` to the deepest containing root (`Desktop`, `Documents`, `Downloads`,
        `Applications`, `<home>`, or `/`) via Sidebar outline or `where popup` ancestor menu.
        Includes a Sidebar home-subdir pivot when `~` is hidden from Finder Sidebar and `open-panel`
        initially remembered an unrelated location (e.g. `/Applications` or `/tmp`).
        """
        candidates = _open_panel_candidate_roots(resolved)
        outlines: List[int] = []
        _walk_collect(
            self.ax,
            panel_win,
            lambda e, r: r == "AXOutline" and self.ax.attr_str(e, "AXIdentifier") != OPEN_PANEL_LIST_VIEW_ID,
            outlines,
            max_depth=12,
            skip_roles=frozenset(),
        )
        home = Path.home().resolve()
        pivoted_into_home = False
        try:
            for cand_root, cand_labels in candidates:
                # 1. Try Sidebar outline (`AXOutline` != 'ListView')
                if self._click_open_panel_sidebar_labels(panel_win, outlines, cand_labels):
                    return cand_root

                # 2. Fallback: `where popup` ancestor menu
                if self._jump_open_panel_where_ancestor(
                    panel_win, cand_root, cand_labels, focus_guard=focus_guard
                ):
                    return cand_root

                # 3. Pivot fallback for `~` or `/`: click Desktop/Documents/Downloads in Sidebar first
                #    so `where popup` is guaranteed to contain `[<subdir>, <home>, Users, <BootVolume>]`!
                if cand_root in (home, Path("/")) and not pivoted_into_home and outlines:
                    for pivot_labels in (
                        ("下载", "Downloads"),
                        ("桌面", "Desktop"),
                        ("文稿", "Documents"),
                    ):
                        if self._click_open_panel_sidebar_labels(panel_win, outlines, pivot_labels):
                            pivoted_into_home = True
                            break
                    if pivoted_into_home and self._jump_open_panel_where_ancestor(
                        panel_win, cand_root, cand_labels, focus_guard=focus_guard
                    ):
                        return cand_root
        finally:
            _release_all(self.ax, outlines)

        raise RuntimeError(f"OPEN_PANEL_ROOT_SELECT_FAILED:{resolved}")

    def _find_open_panel_listview(self, panel_win: int) -> Optional[int]:
        return _walk_find(
            self.ax,
            panel_win,
            lambda e, r: r == "AXOutline" and self.ax.attr_str(e, "AXIdentifier") == OPEN_PANEL_LIST_VIEW_ID,
            max_depth=14,
            skip_roles=frozenset(),
        )

    def _ensure_open_panel_listview(self, panel_win: int, *, focus_guard: Optional[Any] = None) -> int:
        lv = self._find_open_panel_listview(panel_win)
        if lv:
            return lv
        view_btn = _walk_find(
            self.ax,
            panel_win,
            lambda e, r: self.ax.attr_str(e, "AXIdentifier") == OPEN_PANEL_VIEW_OPTIONS_ID,
            max_depth=10,
            skip_roles=frozenset(),
        )
        if view_btn:
            try:
                def _pick_list_mode(items: List[Tuple[str, int]]) -> Optional[int]:
                    for lbl, mi in items:
                        if lbl in OPEN_PANEL_LIST_VIEW_MENU_LABELS or any(
                            k.lower() in lbl.lower() for k in OPEN_PANEL_LIST_VIEW_MENU_LABELS
                        ):
                            return mi
                    return None

                self._open_panel_popup_and_pick(panel_win, view_btn, _pick_list_mode, focus_guard=focus_guard)
            finally:
                self.ax.release(view_btn)
            lv = _poll_until(
                lambda: self._find_open_panel_listview(panel_win),
                timeout_sec=1.2,
                interval_sec=0.03,
            )
            if lv:
                return lv
        raise RuntimeError("OPEN_PANEL_LIST_VIEW_MISSING")

    def _get_listview_rows(self, lv: int) -> List[int]:
        rows = self.ax.attr_children(lv, "AXRows")
        if rows:
            return rows
        children = self.ax.attr_children(lv)
        out: List[int] = []
        for ch in children:
            if self.ax.attr_str(ch, "AXRole") == "AXRow":
                out.append(ch)
            else:
                self.ax.release(ch)
        return out

    def _count_open_panel_listview_rows(self, panel_win: int) -> int:
        lv = self._find_open_panel_listview(panel_win)
        if not lv:
            return 0
        try:
            rows = self._get_listview_rows(lv)
            cnt = len(rows)
            _release_all(self.ax, rows)
            return cnt
        finally:
            self.ax.release(lv)

    def _find_listview_row_by_name(
        self,
        panel_win: int,
        target_name: str,
        *,
        min_row_index: int = 0,
        parent_disclosure_level: Optional[int] = None,
        parent_row: Optional[int] = None,
    ) -> Optional[Tuple[int, Optional[int], Optional[int], int]]:
        """
        Locate `AXRow` in `ListView` (`index >= min_row_index`) whose `AXTextField`/`AXStaticText`
        value matches `target_name` (or its localized macOS Finder alias).
        When `parent_row` or `parent_disclosure_level` is provided (inline `AXDisclosing` fallback),
        constrains the search strictly to that parent's disclosed subtree so sibling directories
        with duplicate names (e.g. `src`/`docs`) can never be matched by mistake.
        Returns `(retained_row, retained_tf, retained_cell, row_index)`.
        """
        want_names = set(_macos_folder_display_aliases(target_name))

        def _match_row(row: int, idx: int) -> Optional[Tuple[int, Optional[int], Optional[int], int]]:
            tfs: List[int] = []
            cells: List[int] = []
            _walk_collect(
                self.ax,
                row,
                lambda e, r: r in ("AXTextField", "AXStaticText"),
                tfs,
                max_depth=5,
                skip_roles=frozenset(),
            )
            _walk_collect(
                self.ax,
                row,
                lambda e, r: r == "AXCell",
                cells,
                max_depth=3,
                skip_roles=frozenset(),
            )
            matched_tf: Optional[int] = None
            try:
                for tf in tfs:
                    val = _strip_bidi_isolates(
                        self.ax.attr_str(tf, "AXValue") or self.ax.attr_str(tf, "AXTitle")
                    )
                    if val in want_names:
                        matched_tf = tf
                        break
                row_matched = matched_tf is not None
                if not row_matched:
                    for attr in ("AXTitle", "AXDescription", "AXValue"):
                        if _strip_bidi_isolates(self.ax.attr_str(row, attr)) in want_names:
                            row_matched = True
                            break
                if row_matched:
                    self.ax.retain(row)
                    if matched_tf is not None:
                        self.ax.retain(matched_tf)
                    chosen_cell = cells[0] if cells else None
                    if chosen_cell is not None:
                        self.ax.retain(chosen_cell)
                    return row, matched_tf, chosen_cell, idx
            finally:
                _release_all(self.ax, tfs)
                _release_all(self.ax, cells)
            return None

        # Preferred when parent_row was expanded inline: query its exact `AXDisclosedRows` directly!
        if parent_row is not None:
            disclosed_rows = self.ax.attr_children(parent_row, "AXDisclosedRows")
            if disclosed_rows:
                try:
                    for off, drow in enumerate(disclosed_rows):
                        hit = _match_row(drow, min_row_index + off)
                        if hit is not None:
                            return hit
                    # Parent explicitly reported its disclosed children and target wasn't among them
                    return None
                finally:
                    _release_all(self.ax, disclosed_rows)

        lv = self._find_open_panel_listview(panel_win)
        if not lv:
            return None
        try:
            rows = self._get_listview_rows(lv)
            try:
                for idx, row in enumerate(rows):
                    if idx < min_row_index:
                        continue
                    if parent_disclosure_level is not None and hasattr(self.ax, "attr_int"):
                        row_lvl = self.ax.attr_int(row, "AXDisclosureLevel")
                        if row_lvl is not None and row_lvl <= parent_disclosure_level:
                            # Left the parent's disclosed subtree — stop immediately to avoid sibling collisions!
                            break
                    hit = _match_row(row, idx)
                    if hit is not None:
                        return hit
            finally:
                _release_all(self.ax, rows)
        finally:
            self.ax.release(lv)
        return None

    def authorize_folder_via_open_panel(
        self,
        target_path: Path,
        *,
        allow_home: bool = False,
    ) -> Dict[str, Any]:
        """
        Programmatically authorize `target_path` in Gemini.app's Connected Folders via 100% pure-AX
        `NSOpenPanel` (`AXWindow id='open-panel'`) navigation with zero foreground focus steal:
          - Pre-validates path existence, directory type, root `/` refusal, and `$HOME` guard.
          - Idempotent: returns `already_authorized=True` immediately if `target_path` is already listed.
          - Immediately restores user focus once `open-panel` / consent `AXSheet` opens while pure-AX
            drives navigation in the background.
          - Navigates Sidebar / `where popup` (with home-subdir pivot) -> `ListView`
            (`AXScrollToVisible` + `AXOpen` / `AXDisclosing=True`) -> leaf `AXOpen`/`AXSelected` ->
            `OKButton` -> consent `AXSheet` `Allow`.
          - Always cancels dangling `open-panel` / `AXSheet` in `finally` on error and settles focus.
          - Re-reads live Connected Folders after detaching any auto-mounted chip to verify persistence.
        """
        resolved = validate_folder_path_for_authorization(target_path, allow_home=allow_home)
        self.dismiss_open_menu_if_any()
        self.dismiss_open_popover_if_any()

        with _acquire_focus_guard(self.ax, self.pid) as focus_guard:
            we_opened_sidebar = False
            panel_win: Optional[int] = None
            try:
                we_opened_sidebar = self.prepare_new_view(mode="task")

                def _find_fbtn() -> Optional[int]:
                    fbtn, _, _ = self.find_folder_chip()
                    return fbtn

                def _check_or_trigger_add(
                    menu: int,
                    entries: List[Dict[str, Any]],
                ) -> Dict[str, Any]:
                    live_folders = [dict(e["info"]) for e in entries if e["kind"] == "folder"]
                    existing = next((f for f in live_folders if f["resolved_path"] == str(resolved)), None)
                    if existing is not None:
                        self._perform_action(menu, "AXCancel")
                        return {
                            "already_authorized": True,
                            "added": False,
                            "target_path": str(resolved),
                            "folder": existing,
                            "folders": live_folders,
                        }
                    add_entry = next((e for e in entries if e["kind"] == "add_new_folder"), None)
                    if add_entry is None:
                        self._perform_action(menu, "AXCancel")
                        raise RuntimeError("ADD_FOLDER_MENU_ITEM_MISSING")
                    rc = self._perform_action(add_entry["_ref"], "AXPress")
                    if rc != kAXErrorSuccess and self._find_open_panel_window() is None:
                        self._perform_action(menu, "AXCancel")
                        raise _RetryableMenuError(f"AXPress on Add new folder returned {rc}")
                    return {"already_authorized": False, "triggered": True}

                pre_res = self._with_open_button_menu(
                    _find_fbtn,
                    "FOLDER_CHIP_MISSING",
                    "FOLDER_MENU_EMPTY",
                    self._collect_folder_menu_with_actions,
                    lambda entries: _release_all(self.ax, [e["_ref"] for e in entries if "_ref" in e]),
                    _check_or_trigger_add,
                    attempts=2,
                )
                if pre_res.get("already_authorized"):
                    return pre_res

                panel_win = _poll_until(self._find_open_panel_window, timeout_sec=4.0, interval_sec=0.04)
                if not panel_win:
                    raise RuntimeError("OPEN_PANEL_NOT_FOUND")
                self.ax.set_timeout(panel_win, 1.0)
                # Immediately hand focus back to user's app; pure-AX operates NSOpenPanel in background!
                focus_guard.restore(only_if_gemini_raised=False)

                # 1. Jump to closest containing root via Sidebar or `where popup` (with home pivot fallback)
                active_root = self._select_open_panel_root(panel_win, resolved, focus_guard=focus_guard)
                focus_guard.restore(only_if_gemini_raised=True)

                # 2. Ensure `ListView` (`AXOutline id='ListView'`) is active
                lv = self._ensure_open_panel_listview(panel_win, focus_guard=focus_guard)
                self.ax.release(lv)
                focus_guard.restore(only_if_gemini_raised=True)

                # 3. Step through intermediate segments `[seg_1, ..., seg_{k-1}]`
                segments = list(resolved.relative_to(active_root).parts)
                min_row_index = 0
                parent_disclosure_level: Optional[int] = None
                disclosed_parent_row: Optional[int] = None
                cur_expected = active_root

                try:
                    for seg_i in segments[:-1]:
                        cur_expected = cur_expected / seg_i
                        seg_aliases = _macos_folder_display_aliases(seg_i)
                        found = _poll_until(
                            lambda s=seg_i, m=min_row_index, pl=parent_disclosure_level, pr=disclosed_parent_row: self._find_listview_row_by_name(
                                panel_win,
                                s,
                                min_row_index=m,
                                parent_disclosure_level=pl,
                                parent_row=pr,
                            ),
                            timeout_sec=2.0,
                            interval_sec=0.04,
                        )
                        if found is None:
                            if seg_i.startswith(".") or _is_macos_uf_hidden(cur_expected):
                                raise RuntimeError(f"FOLDER_HIDDEN_IN_OPEN_PANEL:{seg_i}:{resolved}")
                            raise RuntimeError(f"OPEN_PANEL_SEGMENT_NOT_FOUND:{seg_i}:{resolved}")

                        row_ref, tf_ref, cell_ref, row_idx = found
                        try:
                            # Scroll off-screen rows into view so XPC ListView materializes them cleanly
                            try:
                                self._perform_action(row_ref, "AXScrollToVisible")
                            except Exception:
                                pass
                            prev_count = self._count_open_panel_listview_rows(panel_win)
                            open_target = tf_ref or cell_ref or row_ref
                            rc_open = self._perform_action(open_target, "AXOpen")
                            if rc_open != kAXErrorSuccess and cell_ref and open_target != cell_ref:
                                self._perform_action(cell_ref, "AXOpen")

                            entered_dir = _poll_until(
                                lambda al=seg_aliases: True
                                if self._read_open_panel_where_value(panel_win) in al
                                else None,
                                timeout_sec=1.5,
                                interval_sec=0.03,
                            )
                            if entered_dir:
                                min_row_index = 0
                                parent_disclosure_level = None
                                self.ax.release(disclosed_parent_row)
                                disclosed_parent_row = None
                                continue

                            # Fallback: inline tree disclosure via `AXDisclosing = True`
                            rc_disc = self._set_bool_attr(row_ref, "AXDisclosing", True)
                            if rc_disc != kAXErrorSuccess:
                                tri = _walk_find(
                                    self.ax,
                                    row_ref,
                                    lambda e, r: r == "AXDisclosureTriangle",
                                    max_depth=4,
                                    skip_roles=frozenset(),
                                )
                                if tri:
                                    try:
                                        self._perform_action(tri, "AXPress")
                                    finally:
                                        self.ax.release(tri)

                            _poll_until(
                                lambda al=seg_aliases, pc=prev_count, rr=row_ref: True
                                if (
                                    self._read_open_panel_where_value(panel_win) in al
                                    or self._count_open_panel_listview_rows(panel_win) > pc
                                    or self.ax.attr_bool(rr, "AXDisclosing") is True
                                )
                                else None,
                                timeout_sec=1.0,
                                interval_sec=0.03,
                            )
                            if self._read_open_panel_where_value(panel_win) in seg_aliases:
                                min_row_index = 0
                                parent_disclosure_level = None
                                self.ax.release(disclosed_parent_row)
                                disclosed_parent_row = None
                            else:
                                min_row_index = row_idx + 1
                                parent_disclosure_level = (
                                    self.ax.attr_int(row_ref, "AXDisclosureLevel")
                                    if hasattr(self.ax, "attr_int")
                                    else None
                                )
                                self.ax.release(disclosed_parent_row)
                                self.ax.retain(row_ref)
                                disclosed_parent_row = row_ref
                        finally:
                            self.ax.release(row_ref)
                            self.ax.release(tf_ref)
                            self.ax.release(cell_ref)

                    # 4. Enter leaf directory `seg_k` via `AXOpen` (so `NSOpenPanel`'s current directory URL
                    #    unambiguously becomes `resolved` with zero selection-commit race!), falling back to
                    #    `AXSelected = True` + selection verification when inline `AXDisclosing` is active.
                    if segments:
                        seg_k = segments[-1]
                        seg_k_aliases = _macos_folder_display_aliases(seg_k)
                        cur_expected = cur_expected / seg_k
                        found_leaf = _poll_until(
                            lambda s=seg_k, m=min_row_index, pl=parent_disclosure_level, pr=disclosed_parent_row: self._find_listview_row_by_name(
                                panel_win,
                                s,
                                min_row_index=m,
                                parent_disclosure_level=pl,
                                parent_row=pr,
                            ),
                            timeout_sec=2.0,
                            interval_sec=0.04,
                        )
                        if found_leaf is None:
                            if seg_k.startswith(".") or _is_macos_uf_hidden(cur_expected):
                                raise RuntimeError(f"FOLDER_HIDDEN_IN_OPEN_PANEL:{seg_k}:{resolved}")
                            raise RuntimeError(f"OPEN_PANEL_SEGMENT_NOT_FOUND:{seg_k}:{resolved}")
                        leaf_row, leaf_tf, leaf_cell, _ = found_leaf
                        try:
                            try:
                                self._perform_action(leaf_row, "AXScrollToVisible")
                            except Exception:
                                pass
                            entered_leaf = False
                            if min_row_index == 0 and disclosed_parent_row is None:
                                open_leaf_target = leaf_tf or leaf_cell or leaf_row
                                rc_open_leaf = self._perform_action(open_leaf_target, "AXOpen")
                                if rc_open_leaf != kAXErrorSuccess and leaf_cell and open_leaf_target != leaf_cell:
                                    self._perform_action(leaf_cell, "AXOpen")
                                entered_leaf = bool(
                                    _poll_until(
                                        lambda al=seg_k_aliases: True
                                        if self._read_open_panel_where_value(panel_win) in al
                                        else None,
                                        timeout_sec=1.5,
                                        interval_sec=0.03,
                                    )
                                )
                            if not entered_leaf:
                                rc_sel = self._set_bool_attr(leaf_row, "AXSelected", True)
                                if rc_sel != kAXErrorSuccess:
                                    rc_sel = self._perform_action(leaf_row, "AXPress")
                                    if rc_sel != kAXErrorSuccess:
                                        raise RuntimeError(f"OPEN_PANEL_SELECT_FAILED:{seg_k}:{rc_sel}")
                                # Confirm AXSelected state and allow out-of-process NSOpenPanel XPC commit
                                _poll_until(
                                    lambda lr=leaf_row: True if self.ax.attr_bool(lr, "AXSelected") is True else None,
                                    timeout_sec=0.4,
                                    interval_sec=0.03,
                                )
                                time.sleep(0.2)
                            else:
                                time.sleep(0.15)
                        finally:
                            self.ax.release(leaf_row)
                            self.ax.release(leaf_tf)
                            self.ax.release(leaf_cell)
                finally:
                    self.ax.release(disclosed_parent_row)

                # 5. Verify `OKButton` (`id='OKButton'`) is enabled and press it
                ok_btn = _walk_find(
                    self.ax,
                    panel_win,
                    lambda e, r: _button_matches(
                        self.ax,
                        e,
                        r,
                        ids=(OPEN_PANEL_OK_BTN_ID,),
                        labels=OPEN_PANEL_OK_LABELS,
                    ),
                    max_depth=12,
                    skip_roles=frozenset(),
                )
                if not ok_btn:
                    raise RuntimeError("OPEN_PANEL_OK_BTN_MISSING")
                try:
                    ok_enabled = _poll_until(
                        lambda: True if self.ax.attr_bool(ok_btn, "AXEnabled") is not False else None,
                        timeout_sec=1.0,
                        interval_sec=0.03,
                    )
                    if not ok_enabled:
                        raise RuntimeError("OPEN_PANEL_OK_DISABLED")
                    rc_ok = self._perform_action(ok_btn, "AXPress")
                    if rc_ok not in (kAXErrorSuccess, -25204, -25205):
                        raise RuntimeError(f"OPEN_PANEL_OK_PRESS_FAILED:{rc_ok}")
                finally:
                    self.ax.release(ok_btn)

                closed = _poll_until(
                    lambda: True if self._find_open_panel_window() is None else None,
                    timeout_sec=3.5,
                    interval_sec=0.04,
                )
                if not closed:
                    raise RuntimeError("OPEN_PANEL_CLOSE_TIMEOUT")
                focus_guard.restore(only_if_gemini_raised=True)

                # 5b. Handle Gemini.app's second-step consent AXSheet
                #     ("要允许 Gemini 访问“<name>”中的文件吗？" / "Allow Gemini to access files in <name>?")
                #     with `AXButton(id='action-button-1', desc='允许'/'Allow')`.
                #     Short-circuit immediately if Gemini auto-mounted the folder chip without a sheet.
                def _poll_sheet_or_mounted() -> Optional[Tuple[str, Optional[int]]]:
                    sh = _walk_find(
                        self.ax,
                        self.win,
                        lambda e, r: r in ("AXSheet", "AXDialog"),
                        max_depth=6,
                        skip_roles=frozenset(),
                    )
                    if sh:
                        return ("sheet", sh)
                    rem = self._find_button(labels=self.remove_btn_labels)
                    if rem:
                        self.ax.release(rem)
                        return ("mounted", None)
                    return None

                post_ok = _poll_until(_poll_sheet_or_mounted, timeout_sec=2.5, interval_sec=0.05)
                consent_sheet = post_ok[1] if (post_ok and post_ok[0] == "sheet") else None
                if consent_sheet:
                    focus_guard.restore(only_if_gemini_raised=True)
                    try:
                        # Read sheet text (stripping Unicode bidirectional isolates U+2066..U+2069)
                        t_nodes: List[int] = []
                        _walk_collect(
                            self.ax,
                            consent_sheet,
                            lambda e, r: r == "AXStaticText",
                            t_nodes,
                            max_depth=8,
                            skip_roles=frozenset(),
                        )
                        sheet_texts: List[str] = []
                        try:
                            for tn in t_nodes:
                                raw_t = _strip_bidi_isolates(
                                    self.ax.attr_str(tn, "AXValue") or self.ax.attr_str(tn, "AXTitle")
                                )
                                if raw_t:
                                    sheet_texts.append(raw_t)
                        finally:
                            _release_all(self.ax, t_nodes)

                        joined_sheet = "\n".join(sheet_texts)
                        low_sheet = joined_sheet.lower()
                        not_allowed_markers = (
                            "无法添加该文件夹",
                            "folder not allowed",
                            "无法访问此文件夹",
                            "cannot access it",
                            "不支持添加 google 云端硬盘",
                            "google drive folder",
                            "供 gemini 内部使用",
                            "used internally by gemini",
                        )
                        if any(m in low_sheet for m in not_allowed_markers):
                            dismiss = _walk_find(
                                self.ax,
                                consent_sheet,
                                lambda e, r: _button_matches(
                                    self.ax, e, r, labels=("好", "OK", "确定", "取消", "Cancel")
                                ),
                                max_depth=8,
                                skip_roles=frozenset(),
                            )
                            if dismiss:
                                try:
                                    self._perform_action(dismiss, "AXPress")
                                finally:
                                    self.ax.release(dismiss)
                            raise RuntimeError(f"FOLDER_NOT_ALLOWED_BY_GEMINI:{resolved}")

                        # Safety check: decouple full-path verification from leaf-name-only sheets so
                        # same-leaf-different-parent mistakes (e.g. `~/other/app` vs `~/dev/app`) are caught!
                        leaf_aliases = _macos_folder_display_aliases(resolved.name)
                        home_str = str(Path.home().resolve())
                        resolved_str = str(resolved)
                        tilde_resolved = (
                            resolved_str.replace(home_str, "~", 1)
                            if resolved_str.startswith(home_str)
                            else resolved_str
                        )
                        if "/" in joined_sheet:
                            path_ok = (resolved_str in joined_sheet) or (tilde_resolved in joined_sheet)
                        else:
                            path_ok = any(al in joined_sheet for al in leaf_aliases)
                        if not path_ok:
                            c_btn = _walk_find(
                                self.ax,
                                consent_sheet,
                                lambda e, r: _button_matches(
                                    self.ax, e, r, ids=("action-button-2",), labels=("取消", "Cancel")
                                ),
                                max_depth=8,
                                skip_roles=frozenset(),
                            )
                            if c_btn:
                                try:
                                    self._perform_action(c_btn, "AXPress")
                                finally:
                                    self.ax.release(c_btn)
                            raise RuntimeError(f"FOLDER_AUTHORIZE_PATH_MISMATCH:{resolved}")

                        allow_btn = _walk_find(
                            self.ax,
                            consent_sheet,
                            lambda e, r: _button_matches(
                                self.ax,
                                e,
                                r,
                                ids=("action-button-1",),
                                labels=("允许", "Allow"),
                            ),
                            max_depth=8,
                            skip_roles=frozenset(),
                        )
                        if allow_btn:
                            try:
                                rc_allow = self._perform_action(allow_btn, "AXPress")
                                # macOS modal NSAlert sheets frequently tear down synchronously during AXPress,
                                # returning -25204/-25205 even though Allow succeeded; verify via sheet dismissal.
                                if rc_allow not in (kAXErrorSuccess, -25204, -25205):
                                    raise RuntimeError(f"FOLDER_ALLOW_PRESS_FAILED:{rc_allow}")
                            finally:
                                self.ax.release(allow_btn)
                            sheet_closed = _poll_until(
                                lambda: True
                                if _walk_find(
                                    self.ax,
                                    self.win,
                                    lambda e, r: r in ("AXSheet", "AXDialog"),
                                    max_depth=6,
                                    skip_roles=frozenset(),
                                )
                                is None
                                else None,
                                timeout_sec=2.5,
                                interval_sec=0.05,
                            )
                            if not sheet_closed:
                                raise RuntimeError(f"FOLDER_ALLOW_SHEET_STUCK:{resolved}")
                            focus_guard.restore(only_if_gemini_raised=True)
                    finally:
                        self.ax.release(consent_sheet)

                # 6. Gemini.app auto-attaches the newly authorized folder chip immediately upon
                # confirming the consent sheet (which disables/checks its row in the menu while attached).
                # Wait for the auto-mount, detach it cleanly before EVERY verification read (catching
                # delayed auto-mounts too!), then verify in the live menu!
                _poll_until(
                    lambda: True if self._find_button(labels=self.remove_btn_labels) is not None else None,
                    timeout_sec=2.0,
                    interval_sec=0.05,
                )

                verified_folders: List[Dict[str, str]] = []
                matched_folder: Optional[Dict[str, str]] = None
                for attempt_idx in range(5):
                    if attempt_idx > 0:
                        time.sleep(0.25)
                    self._detach_existing_folders_if_any()
                    verified_folders = self.read_authorized_folders()
                    matched_folder = next(
                        (f for f in verified_folders if f["resolved_path"] == str(resolved)),
                        None,
                    )
                    if matched_folder is not None:
                        break

                if matched_folder is None:
                    raise RuntimeError(f"FOLDER_AUTHORIZE_UNVERIFIED:{resolved}")

                return {
                    "already_authorized": False,
                    "added": True,
                    "target_path": str(resolved),
                    "folder": matched_folder,
                    "folders": verified_folders,
                }
            finally:
                self.ax.release(panel_win)
                self._cancel_open_panel_if_present()
                self._cancel_consent_sheet_if_present()
                self.dismiss_open_menu_if_any()
                self.restore_sidebar(we_opened_sidebar)
                focus_guard.restore_after_window_close(settle_sec=0.14)

    # -----------------------------------------------------------------------
    # Sidebar Conversation Tracking (`sidebar.conversation.<conv_id>`)
    # -----------------------------------------------------------------------

    def list_sidebar_conversations(self) -> List[Dict[str, Any]]:
        """
        Return all visible sidebar conversation rows (requires sidebar open).
        Reads `AXIdentifier`/`AXDescription`/`AXSelected` inline during traversal so virtualized
        rows cannot recycle into empty stubs before a second pass, deduplicates by `conversation_id`,
        and never skips `AXOutline`.
        """
        rows: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()

        def _visit(node: int, depth: int) -> None:
            if depth > 16:
                return
            role = self.ax.attr_str(node, "AXRole")
            if role in _SKIP_MENUBAR_ONLY:
                return
            if role == "AXButton":
                eid = self.ax.attr_str(node, "AXIdentifier")
                if eid.startswith(SIDEBAR_CONV_PREFIX):
                    conv_id = eid[len(SIDEBAR_CONV_PREFIX) :].strip()
                    if conv_id and conv_id not in seen_ids:
                        seen_ids.add(conv_id)
                        desc = self.ax.attr_str(node, "AXDescription") or self.ax.attr_str(node, "AXTitle")
                        sel = self.ax.attr_bool(node, "AXSelected") is True
                        in_prog = text_has_in_progress(desc)
                        is_ready = text_has_ready(desc)
                        needs_att = text_has_needs_attention(desc)
                        rows.append(
                            {
                                "conversation_id": conv_id,
                                "identifier": eid,
                                "description": desc,
                                "selected": sel,
                                "in_progress": in_prog,
                                "ready": is_ready,
                                "needs_attention": needs_att,
                            }
                        )
                    return
            children = self.ax.attr_children(node)
            try:
                for child in children:
                    _visit(child, depth + 1)
            finally:
                _release_all(self.ax, children)

        _visit(self.win, 0)
        return rows

    def capture_new_conversation_id(
        self,
        before_ids: Sequence[str],
        *,
        timeout_sec: float = 5.0,
    ) -> Tuple[Optional[str], bool]:
        """
        Poll up to `timeout_sec` (default `5.0s` in v0.3.0) after clicking `send_button`
        to identify the newly created `sidebar.conversation.<conv_id>`.
        Returns `(conversation_id_or_None, we_opened_sidebar)`.
        """
        before_set = set(before_ids)
        we_opened = self.ensure_sidebar_open()

        def _check() -> Optional[str]:
            rows = self.list_sidebar_conversations()
            for r in rows:
                if r["conversation_id"] not in before_set:
                    return str(r["conversation_id"])
            for r in rows:
                if r["selected"] and r["conversation_id"] not in before_set:
                    return str(r["conversation_id"])
            if not before_set:
                for r in rows:
                    if r["selected"]:
                        return str(r["conversation_id"])
            return None

        cid = _poll_until(_check, timeout_sec=timeout_sec, interval_sec=0.1)
        if cid is None:
            for r in self.list_sidebar_conversations():
                if r["selected"]:
                    cid = str(r["conversation_id"])
                    break
        return cid, we_opened

    def get_selected_conversation(self) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Return `(selected_row_or_None, we_opened_sidebar)` for lazy `conversation_id` capture."""
        we_opened = self.ensure_sidebar_open()
        rows = self.list_sidebar_conversations()
        for r in rows:
            if r.get("selected"):
                return r, we_opened
        return None, we_opened

    def select_conversation(self, conversation_id: str) -> Tuple[bool, Optional[Dict[str, Any]], bool]:
        """
        Ensure `sidebar.conversation.<conversation_id>` is selected.
        Returns `(found, row_info, we_opened_sidebar)`.
        """
        conv_id = normalize_conversation_id(conversation_id)
        if not conv_id:
            return False, None, False
        target_id = f"{SIDEBAR_CONV_PREFIX}{conv_id}"
        we_opened = self.ensure_sidebar_open()
        btn = _walk_find(
            self.ax,
            self.win,
            lambda e, r: r == "AXButton" and self.ax.attr_str(e, "AXIdentifier") == target_id,
            max_depth=16,
            skip_roles=_SKIP_MENUBAR_ONLY,
        )
        if not btn:
            return False, None, we_opened
        try:
            is_sel = self.ax.attr_bool(btn, "AXSelected") is True
            if not is_sel:
                with _acquire_focus_guard(self.ax, self.pid) as fg:
                    self._perform_action(btn, "AXPress")
                    time.sleep(0.15)
                    fg.restore(only_if_gemini_raised=True)
            desc = self.ax.attr_str(btn, "AXDescription") or self.ax.attr_str(btn, "AXTitle")
            in_prog = text_has_in_progress(desc)
            is_ready = text_has_ready(desc)
            needs_att = text_has_needs_attention(desc)
            row = {
                "conversation_id": conv_id,
                "identifier": target_id,
                "description": desc,
                "selected": True,
                "in_progress": in_prog,
                "ready": is_ready,
                "needs_attention": needs_att,
                "_switched": not is_sel,
            }
            return True, row, we_opened
        finally:
            self.ax.release(btn)

    def verify_reused_conversation(
        self,
        conversation_id: str,
        *,
        mode: str = "task",
        target_workdir: Optional[Path] = None,
        authorized_folders: Sequence[Dict[str, str]] = (),
        settle_timeout_sec: float = 1.5,
    ) -> Dict[str, Any]:
        """
        Select an existing idle conversation and enforce safety invariants before continuing it:
          - Conversation must exist (`CONVERSATION_NOT_FOUND:<cid>`).
          - Conversation must not be `in_progress` and must not show `stop_button` (`CONVERSATION_BUSY:<cid>`).
          - For `mode == "task"` with `target_workdir`:
            1. Connected Folder chip MUST already be mounted and cover `target_workdir`
               (`REUSE_FOLDER_NOT_MOUNTED:<cid>` / `REUSE_FOLDER_MISMATCH:<cid>:<reason>`).
            2. `AXWindow` title and sidebar row description MUST NOT name another project
               (`REUSE_TITLE_PROJECT_MISMATCH:<cid>:<conflict>:<title>`).
        """
        conv_id = normalize_conversation_id(conversation_id)
        if not conv_id:
            raise RuntimeError("CONVERSATION_NOT_FOUND:")

        prev_title = self.ax.attr_str(self.win, "AXTitle")
        found, row, we_opened = self.select_conversation(conv_id)
        if not found or row is None:
            raise RuntimeError(f"CONVERSATION_NOT_FOUND:{conv_id}")

        if row.get("in_progress"):
            raise RuntimeError(f"CONVERSATION_BUSY:{conv_id}")
        if row.get("needs_attention"):
            raise RuntimeError(f"CONVERSATION_NEEDS_ATTENTION:{conv_id}")

        switched = bool(row.get("_switched"))

        def _read_state() -> Tuple[str, str, str, bool, bool]:
            wt = self.ax.attr_str(self.win, "AXTitle")
            chip, clbl, has_rem = self.find_folder_chip()
            chlp = ""
            if chip:
                chlp = self.ax.attr_str(chip, "AXHelp")
                self.ax.release(chip)
            sb = self._find_button(ids=self.stop_btn_ids, labels=self.stop_btn_labels)
            has_stop = sb is not None
            if sb:
                self.ax.release(sb)
            return wt, clbl, chlp, has_rem, has_stop

        win_title, chip_label, chip_help, has_rem, has_stop = _read_state()
        if switched and settle_timeout_sec > 0:
            deadline = time.monotonic() + float(settle_timeout_sec)
            while time.monotonic() < deadline:
                title_settled = (win_title != prev_title) or (
                    bool(row.get("description")) and row["description"].split("，")[0].strip("“”\" ") in win_title
                )
                chip_ok = True
                if mode == "task" and target_workdir is not None:
                    chip_ok, _ = folder_chip_matches_workdir(
                        chip_label, chip_help, has_rem, target_workdir, authorized_folders
                    )
                if title_settled and chip_ok and not has_stop:
                    break
                time.sleep(0.05)
                win_title, chip_label, chip_help, has_rem, has_stop = _read_state()

        if has_stop:
            raise RuntimeError(f"CONVERSATION_BUSY:{conv_id}")

        matched_chip = ""
        if mode == "task" and target_workdir is not None:
            ok_chip, chip_reason = folder_chip_matches_workdir(
                chip_label, chip_help, has_rem, target_workdir, authorized_folders
            )
            if not ok_chip:
                if chip_reason == "not_mounted":
                    raise RuntimeError(f"REUSE_FOLDER_NOT_MOUNTED:{conv_id}")
                raise RuntimeError(f"REUSE_FOLDER_MISMATCH:{conv_id}:{chip_reason}")
            matched_chip = chip_reason

            conflict_win = detect_conflicting_project_in_title(
                win_title, target_workdir, authorized_folders
            )
            if conflict_win:
                raise RuntimeError(f"REUSE_TITLE_PROJECT_MISMATCH:{conv_id}:{conflict_win}:{win_title}")
            conflict_row = detect_conflicting_project_in_title(
                str(row.get("description") or ""), target_workdir, authorized_folders
            )
            if conflict_row:
                raise RuntimeError(
                    f"REUSE_TITLE_PROJECT_MISMATCH:{conv_id}:{conflict_row}:{row.get('description') or ''}"
                )

        return {
            "conversation_id": conv_id,
            "window_title": win_title,
            "description": str(row.get("description") or ""),
            "chip_label": chip_label,
            "chip_help": chip_help,
            "matched_chip": matched_chip,
            "we_opened_sidebar": we_opened,
        }

    # -----------------------------------------------------------------------
    # Prompt Submission, Deep Research Plan Confirmation & Response Extraction
    # -----------------------------------------------------------------------

    def insert_prompt_and_submit(self, prompt: str) -> Tuple[str, bool]:
        """
        Insert `prompt` into composer `AXTextArea`, click `send_button`, and wait briefly
        for `stop_button` to appear. Returns `(window_title, started)`.
        """
        with _acquire_focus_guard(self.ax, self.pid) as focus_guard:
            ta = self._find_composer_textarea()
            if not ta:
                raise RuntimeError("TEXTAREA_MISSING")
            try:
                rc = self._set_str_attr(ta, "AXValue", prompt)
                if rc != kAXErrorSuccess:
                    rc = self._set_str_attr(ta, "AXSelectedText", prompt)
                    if rc != kAXErrorSuccess:
                        raise RuntimeError(f"TEXTAREA_SET_FAILED:{rc}")
                readback = self.ax.attr_str(ta, "AXValue")
                if not readback:
                    raise RuntimeError("TEXTAREA_EMPTY_AFTER_SET")
            finally:
                self.ax.release(ta)

            send_btn = _poll_until(
                lambda: self._find_enabled_send_btn(),
                timeout_sec=1.5,
                interval_sec=0.03,
            )
            if not send_btn:
                raise RuntimeError("SEND_BTN_MISSING")
            try:
                rc_send = self._perform_action(send_btn, "AXPress")
                if rc_send != kAXErrorSuccess:
                    raise RuntimeError(f"SEND_CLICK_FAILED:{rc_send}")
            finally:
                self.ax.release(send_btn)
                focus_guard.restore(only_if_gemini_raised=True)

            stop_btn = _poll_until(
                lambda: self._find_button(ids=self.stop_btn_ids, labels=self.stop_btn_labels),
                timeout_sec=1.5,
                interval_sec=0.06,
            )
            started = stop_btn is not None
            if stop_btn:
                self.ax.release(stop_btn)

            focus_guard.restore(only_if_gemini_raised=True)
            win_title = self.ax.attr_str(self.win, "AXTitle")
            return win_title, started

    def _find_enabled_send_btn(self) -> Optional[int]:
        btn = self._find_button(ids=self.send_btn_ids, labels=self.send_btn_labels)
        if not btn:
            return None
        if self.ax.attr_bool(btn, "AXEnabled") is False:
            self.ax.release(btn)
            return None
        return btn

    def is_sidebar_open_readonly(self) -> bool:
        """Return True if the sidebar is already expanded without toggling any button."""
        new_chat = self._find_button(labels=self.new_chat_labels, skip_roles=_SKIP_MENUBAR_ONLY)
        if new_chat:
            self.ax.release(new_chat)
            return True
        acct_btn = self._find_account_menu_button()
        if acct_btn:
            self.ax.release(acct_btn)
            return True
        conv_btn = _walk_find(
            self.ax,
            self.win,
            lambda e, r: r == "AXButton" and self.ax.attr_str(e, "AXIdentifier").startswith(SIDEBAR_CONV_PREFIX),
            max_depth=14,
            skip_roles=_SKIP_MENUBAR_ONLY,
        )
        if conv_btn:
            self.ax.release(conv_btn)
            return True
        return False

    def _collect_attention_prompt_elements(
        self, *, sidebar_row: Optional[Dict[str, Any]] = None
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Tuple[Dict[str, Any], int]]]:
        """
        Inspect the active thread read-only for inline approval / attention card elements.
        Returns `(button_dicts, text_dicts, link_dicts, retained_button_pairs)`.
        Caller MUST release every AX ref inside `retained_button_pairs`.
        """
        sb_desc = str(sidebar_row.get("description") or "") if sidebar_row else ""
        sb_needs_att = bool(sidebar_row and (sidebar_row.get("needs_attention") or text_has_needs_attention(sb_desc)))

        cand_refs: List[int] = []
        _walk_collect(
            self.ax,
            self.win,
            lambda e, r: r == "AXButton",
            cand_refs,
            max_depth=18,
            skip_roles=_SKIP_ROLES,
        )
        retained_btns: List[Tuple[Dict[str, Any], int]] = []
        button_dicts: List[Dict[str, Any]] = []
        try:
            for ref in cand_refs:
                if self.ax.attr_bool(ref, "AXEnabled") is False:
                    continue
                eid = self.ax.attr_str(ref, "AXIdentifier")
                lbl = self.ax.attr_str(ref, "AXDescription") or self.ax.attr_str(ref, "AXTitle")
                if not is_attention_action_button(lbl, eid, allow_non_tab_stop=sb_needs_att):
                    continue
                info = {
                    "identifier": eid,
                    "label": lbl or _strip_tab_stop_prefix(eid),
                    "enabled": True,
                }
                self.ax.retain(ref)
                retained_btns.append((info, ref))
                button_dicts.append(info)
        finally:
            _release_all(self.ax, cand_refs)

        text_dicts: List[Dict[str, Any]] = []
        link_dicts: List[Dict[str, Any]] = []

        def _extract_texts_and_links(root_ref: int, *, max_depth: int, filter_known_only: bool) -> None:
            nodes: List[int] = []
            _walk_collect(
                self.ax,
                root_ref,
                lambda e, r: r in ("AXGroup", "AXStaticText", "AXLink"),
                nodes,
                max_depth=max_depth,
                skip_roles=_SKIP_ROLES,
            )
            try:
                for n in nodes:
                    role = self.ax.attr_str(n, "AXRole")
                    eid = self.ax.attr_str(n, "AXIdentifier")
                    desc = self.ax.attr_str(n, "AXDescription").strip()
                    val = self.ax.attr_str(n, "AXValue").strip() if role == "AXStaticText" else ""
                    if role == "AXLink":
                        if eid.startswith("gemini://") or not filter_known_only:
                            link_dicts.append({"role": role, "identifier": eid, "description": desc})
                        continue
                    blob_low = f"{desc}\n{val}".lower()
                    if filter_known_only:
                        if not any(
                            p in blob_low
                            for p in (
                                _ATTENTION_BACKUP_PHRASES
                                + _ATTENTION_NETWORK_PHRASES
                                + _ATTENTION_COMMAND_PHRASES
                                + _ATTENTION_PERMISSION_PHRASES
                            )
                        ):
                            continue
                    if role == "AXGroup" and desc:
                        text_dicts.append({"role": role, "description": desc})
                    elif role == "AXStaticText" and (val or desc):
                        text_dicts.append({"role": role, "value": val, "description": desc})
            finally:
                _release_all(self.ax, nodes)

        # Scope card text/links tightly by walking up 1..5 AXParent hops from the first action button.
        if retained_btns:
            anchor_btn = retained_btns[0][1]
            cur = anchor_btn
            owned_cur = False
            try:
                for _ in range(5):
                    parent = self.ax.attr_raw(cur, "AXParent")
                    if owned_cur:
                        self.ax.release(cur)
                        owned_cur = False
                    if not parent:
                        break
                    cur = int(parent)
                    owned_cur = True
                    if self._ax_equal(cur, self.win):
                        break
                    text_dicts.clear()
                    link_dicts.clear()
                    _extract_texts_and_links(cur, max_depth=8, filter_known_only=False)
                    if text_dicts or link_dicts:
                        break
            finally:
                if owned_cur:
                    self.ax.release(cur)

        if not text_dicts and not link_dicts and (retained_btns or sb_needs_att):
            _extract_texts_and_links(self.win, max_depth=16, filter_known_only=True)

        return button_dicts, text_dicts, link_dicts, retained_btns

    def inspect_attention_prompt(self, *, sidebar_row: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """Read-only inspection of any active inline approval/backup/attention card on the current thread."""
        btn_dicts, txt_dicts, lk_dicts, retained_btns = self._collect_attention_prompt_elements(
            sidebar_row=sidebar_row
        )
        try:
            return parse_attention_prompt_snapshot(btn_dicts, txt_dicts, lk_dicts, sidebar_row=sidebar_row)
        finally:
            _release_all(self.ax, [ref for _, ref in retained_btns])

    def click_attention_prompt_button(
        self,
        *,
        action: Optional[str] = None,
        button: Optional[str] = None,
        sidebar_row: Optional[Dict[str, Any]] = None,
        verify_timeout_sec: float = 1.5,
    ) -> Dict[str, Any]:
        """
        Press a specific action button on an active inline Gemini.app attention/approval card
        inside `_FocusGuard` and verify dismissal / resumption.
        """
        btn_dicts, txt_dicts, lk_dicts, retained_btns = self._collect_attention_prompt_elements(
            sidebar_row=sidebar_row
        )
        try:
            prompt = parse_attention_prompt_snapshot(btn_dicts, txt_dicts, lk_dicts, sidebar_row=sidebar_row)
            if prompt is None or not prompt.get("buttons"):
                return {
                    "already_resolved": True,
                    "attention_prompt": prompt,
                }
            chosen_btn = match_attention_button(prompt["buttons"], action=action, button=button)
            if chosen_btn is None:
                avail = ",".join(
                    f"{b.get('action')}:{b.get('label')}" for b in prompt["buttons"]
                )
                raise RuntimeError(f"ATTENTION_BUTTON_NOT_FOUND:{action or button or ''}:{avail}")

            chosen_ref: Optional[int] = None
            want_id = str(chosen_btn.get("identifier") or "")
            want_lbl = str(chosen_btn.get("label") or "")
            for info, ref in retained_btns:
                if want_id and str(info.get("identifier") or "") == want_id:
                    chosen_ref = ref
                    break
                if str(info.get("label") or "") == want_lbl:
                    chosen_ref = ref
                    break
            if chosen_ref is None:
                raise RuntimeError(f"ATTENTION_BUTTON_NOT_FOUND:{action or button or ''}:")

            with _acquire_focus_guard(self.ax, self.pid) as fg:
                rc = self._perform_action(chosen_ref, "AXPress")
                if rc not in (kAXErrorSuccess, -25204, -25205):
                    raise RuntimeError(f"ATTENTION_BUTTON_CLICK_FAILED:{rc}")
                fg.restore(only_if_gemini_raised=True)
        finally:
            _release_all(self.ax, [ref for _, ref in retained_btns])

        # Verify card dismissed or task resumed generating
        dismissed = False
        resumed_generating = False
        deadline = time.monotonic() + max(0.1, float(verify_timeout_sec))
        while True:
            stop_btn = self._find_button(ids=self.stop_btn_ids, labels=self.stop_btn_labels)
            if stop_btn:
                self.ax.release(stop_btn)
                resumed_generating = True
                dismissed = True
                break
            after_prompt = self.inspect_attention_prompt(sidebar_row=None)
            if after_prompt is None or not after_prompt.get("buttons"):
                dismissed = True
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.08)

        return {
            "already_resolved": False,
            "clicked_action": str(chosen_btn.get("action") or "custom"),
            "clicked_label": str(chosen_btn.get("label") or ""),
            "clicked_identifier": str(chosen_btn.get("identifier") or ""),
            "prompt_dismissed": dismissed,
            "resumed_generating": resumed_generating,
            "attention_prompt": prompt,
        }

    def inspect_thread_progress(self, *, sidebar_row: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Inspect the currently displayed conversation thread for:
          - `has_start_research`: enabled `开始研究` / `Start research` plan confirmation button
          - `has_stop_button`: `stop_button` active
          - `sidebar_in_progress`: sidebar conversation row has `"，进行中"` / `", in progress"`
          - `sidebar_ready`: sidebar conversation row has `"，准备就绪"` / `", ready"` / `"，已有結果"`
          - `sidebar_needs_attention`: sidebar conversation row has `"，需要注意"` / `", needs attention"` / `"，需要處理"`
          - `attention_prompt`: parsed inline approval/backup card when paused for user/agent decision
          - `needs_attention`: True when thread is paused waiting on a confirmation/approval prompt
          - `progress_phase`: matched static or dynamic Deep Research progress string if visible
          - `is_plan_loading`: True when `progress_phase` is the pre-plan `'正在加载研究计划'` / `'Loading research plan'` phase
          - `has_copy_button`: `copy-button` (`复制回答` / `Copy response`) present
          - `has_open_canvas`: `cua_artifact_open_button` / `打开` (`Opens Canvas`) present
        """
        start_btn = self._find_button(labels=START_RESEARCH_LABELS)
        has_start = False
        if start_btn:
            try:
                has_start = self.ax.attr_bool(start_btn, "AXEnabled") is not False
            finally:
                self.ax.release(start_btn)

        stop_btn = self._find_button(ids=self.stop_btn_ids, labels=self.stop_btn_labels)
        has_stop = stop_btn is not None
        if stop_btn:
            self.ax.release(stop_btn)

        copy_btns: List[int] = []
        _walk_collect(
            self.ax,
            self.win,
            lambda e, r: _button_matches(self.ax, e, r, ids=COPY_RESPONSE_IDS, labels=COPY_RESPONSE_LABELS),
            copy_btns,
            max_depth=16,
        )
        copy_count = len(copy_btns)
        _release_all(self.ax, copy_btns)

        open_btn = self._find_button(
            ids=ARTIFACT_OPEN_IDS,
            labels=ARTIFACT_OPEN_LABELS,
            help_substrs=ARTIFACT_OPEN_HELP_SUBSTRS,
        )
        has_open = open_btn is not None
        if open_btn:
            self.ax.release(open_btn)

        # Scan static text / group descriptions for static or dynamic Deep Research phase strings
        phase: Optional[str] = None
        text_nodes: List[int] = []
        _walk_collect(
            self.ax,
            self.win,
            lambda e, r: r in ("AXStaticText", "AXButton", "AXGroup"),
            text_nodes,
            max_depth=15,
        )
        try:
            for tn in text_nodes:
                for attr in ("AXValue", "AXDescription", "AXTitle"):
                    val = self.ax.attr_str(tn, attr).strip()
                    if not val:
                        continue
                    matched_phase = match_deep_research_progress_phase(val)
                    if matched_phase:
                        phase = matched_phase
                        break
                if phase:
                    break
        finally:
            _release_all(self.ax, text_nodes)

        is_plan_loading = bool(phase and _DEEP_RESEARCH_PLAN_LOADING_RE.search(phase))
        sb_desc = str(sidebar_row.get("description") or "") if sidebar_row else ""
        sb_in_prog = bool(sidebar_row and (sidebar_row.get("in_progress") or text_has_in_progress(sb_desc)))
        sb_ready = bool(sidebar_row and (sidebar_row.get("ready") or text_has_ready(sb_desc)))
        sb_needs_att = bool(sidebar_row and (sidebar_row.get("needs_attention") or text_has_needs_attention(sb_desc)))
        is_generating = bool(has_stop or sb_in_prog or phase is not None)

        attention_prompt: Optional[Dict[str, Any]] = None
        if sb_needs_att or (not is_generating and not sb_ready and not has_start):
            attention_prompt = self.inspect_attention_prompt(sidebar_row=sidebar_row)
        needs_attention = bool(sb_needs_att or (attention_prompt is not None and not is_generating))

        return {
            "has_start_research": has_start,
            "has_stop_button": has_stop,
            "sidebar_in_progress": sb_in_prog,
            "sidebar_ready": sb_ready,
            "sidebar_needs_attention": sb_needs_att,
            "attention_prompt": attention_prompt,
            "needs_attention": needs_attention,
            "progress_phase": phase,
            "is_plan_loading": is_plan_loading,
            "copy_button_count": copy_count,
            "has_copy_button": copy_count > 0,
            "has_open_canvas": has_open,
            "is_generating": is_generating,
        }

    def probe_passive_readonly(
        self,
        conversation_id: Optional[str],
        *,
        expected_titles: Sequence[str] = (),
    ) -> Dict[str, Any]:
        """
        100% zero-mutation passive inspection of Gemini.app:
          - NEVER toggles the sidebar (`ensure_sidebar_open` / `restore_sidebar`),
          - NEVER calls `select_conversation`,
          - NEVER performs `AXPress` or `AXSetAttributeValue`,
          - NEVER calls `_FocusGuard.restore()`.
        Inspects thread progress ONLY when the sidebar is already open and `conversation_id`
        is selected (or `conversation_id` is None and a row is selected), or when the sidebar
        is collapsed and the live window title matches one of `expected_titles`.
        """
        norm_cid = normalize_conversation_id(conversation_id) if conversation_id else None
        gemini_frontmost = bool(self.ax.is_pid_frontmost(self.pid))
        human_idle_sec = _ax_human_idle_seconds(self.ax)
        sidebar_open = self.is_sidebar_open_readonly()
        win_title = self.ax.attr_str(self.win, "AXTitle").strip()

        view_matches_target = False
        sidebar_row: Optional[Dict[str, Any]] = None
        captured_cid: Optional[str] = None
        progress: Optional[Dict[str, Any]] = None

        if sidebar_open:
            rows = self.list_sidebar_conversations()
            if norm_cid:
                sidebar_row = next((r for r in rows if r.get("conversation_id") == norm_cid), None)
                if sidebar_row and sidebar_row.get("selected"):
                    view_matches_target = True
            else:
                sel_row = next((r for r in rows if r.get("selected")), None)
                if sel_row:
                    sidebar_row = sel_row
                    captured_cid = str(sel_row["conversation_id"])
                    view_matches_target = True
        else:
            cleaned_titles = [
                t.strip()
                for t in expected_titles
                if t and t.strip() and t.strip().lower() != "gemini"
            ]
            if win_title and cleaned_titles:
                win_low = win_title.lower()
                if any(t.lower() in win_low or win_low in t.lower() for t in cleaned_titles):
                    view_matches_target = True

        if view_matches_target:
            progress = self.inspect_thread_progress(sidebar_row=sidebar_row)

        sb_desc = str(sidebar_row.get("description") or "") if sidebar_row else ""
        sidebar_ready = bool(
            (progress and progress.get("sidebar_ready"))
            or (sidebar_row and (sidebar_row.get("ready") or text_has_ready(sb_desc)))
        )
        sidebar_in_progress = bool(
            (progress and progress.get("sidebar_in_progress"))
            or (sidebar_row and (sidebar_row.get("in_progress") or text_has_in_progress(sb_desc)))
        )
        sidebar_needs_attention = bool(
            (progress and progress.get("sidebar_needs_attention"))
            or (sidebar_row and (sidebar_row.get("needs_attention") or text_has_needs_attention(sb_desc)))
        )
        attention_prompt = progress.get("attention_prompt") if isinstance(progress, dict) else None
        needs_attention = bool(
            sidebar_needs_attention
            or (isinstance(progress, dict) and progress.get("needs_attention"))
        )

        out: Dict[str, Any] = {
            "view_matches_target": view_matches_target,
            "gemini_frontmost": gemini_frontmost,
            "human_idle_sec": human_idle_sec,
            "sidebar_open": sidebar_open,
            "window_title": win_title,
            "progress": progress,
            "sidebar_row": sidebar_row,
            "sidebar_ready": sidebar_ready,
            "sidebar_in_progress": sidebar_in_progress,
            "sidebar_needs_attention": sidebar_needs_attention,
            "attention_prompt": attention_prompt,
            "needs_attention": needs_attention,
        }
        if captured_cid and not norm_cid:
            out["captured_conversation_id"] = captured_cid
        return out

    def click_start_research_if_present(self) -> bool:
        """Click `开始研究` / `Start research` inside `_FocusGuard` if present."""
        btn = self._find_button(labels=START_RESEARCH_LABELS)
        if not btn:
            return False
        with _acquire_focus_guard(self.ax, self.pid) as fg:
            try:
                if self.ax.attr_bool(btn, "AXEnabled") is False:
                    return False
                rc = self._perform_action(btn, "AXPress")
                return rc == kAXErrorSuccess
            finally:
                self.ax.release(btn)
                fg.restore(only_if_gemini_raised=True)

    def extract_finished_response(self, *, mode: str = "ask") -> Tuple[str, str]:
        """
        Capture the completed assistant response (or Deep Research report) using lossless
        `PasteboardGuard` + non-composer `AXTextArea` fallback.
        Returns `(markdown_text, extracted_via)`.
        """
        candidates: List[Tuple[str, str]] = []

        with _acquire_focus_guard(self.ax, self.pid) as fg:
            with PasteboardGuard() as pb_guard:
                # 1. For Deep Research: if an inline Canvas report chip (`打开` / `Open`) exists,
                #    try opening Canvas to capture full report markdown, then close Canvas if we opened it.
                if mode == "deep-research":
                    already_close = self._find_button(labels=CLOSE_CANVAS_LABELS)
                    we_opened_canvas = False
                    if already_close:
                        self.ax.release(already_close)
                    else:
                        open_btns: List[int] = []
                        _walk_collect(
                            self.ax,
                            self.win,
                            lambda e, r: _button_matches(
                                self.ax,
                                e,
                                r,
                                ids=ARTIFACT_OPEN_IDS,
                                labels=ARTIFACT_OPEN_LABELS,
                                help_substrs=ARTIFACT_OPEN_HELP_SUBSTRS,
                            ),
                            open_btns,
                            max_depth=16,
                        )
                        if open_btns:
                            last_open = open_btns[-1]
                            try:
                                if self._perform_action(last_open, "AXPress") == kAXErrorSuccess:
                                    we_opened_canvas = True
                                    time.sleep(0.25)
                            finally:
                                _release_all(self.ax, open_btns)

                    try:
                        c_btns: List[int] = []
                        _walk_collect(
                            self.ax,
                            self.win,
                            lambda e, r: _button_matches(
                                self.ax, e, r, ids=COPY_RESPONSE_IDS, labels=COPY_RESPONSE_LABELS
                            ),
                            c_btns,
                            max_depth=18,
                        )
                        try:
                            if c_btns:
                                prev_cc = pb_guard.current_change_count()
                                if self._perform_action(c_btns[-1], "AXPress") == kAXErrorSuccess:
                                    copied = pb_guard.wait_and_read_after(prev_cc, timeout_sec=1.0).strip()
                                    if copied:
                                        candidates.append(
                                            (copied, "canvas_copy_button" if we_opened_canvas else "copy_button")
                                        )
                        finally:
                            _release_all(self.ax, c_btns)

                        ta_text = self._read_non_composer_textareas()
                        if ta_text:
                            candidates.append((ta_text, "canvas_textarea" if we_opened_canvas else "ax_textarea"))
                    finally:
                        if we_opened_canvas:
                            close_btn = self._find_button(labels=CLOSE_CANVAS_LABELS)
                            if close_btn:
                                try:
                                    self._perform_action(close_btn, "AXPress")
                                    time.sleep(0.1)
                                finally:
                                    self.ax.release(close_btn)

                # 2. Press the last thread `copy-button` (`复制回答` / `Copy response`)
                thread_copy_btns: List[int] = []
                _walk_collect(
                    self.ax,
                    self.win,
                    lambda e, r: _button_matches(
                        self.ax, e, r, ids=COPY_RESPONSE_IDS, labels=COPY_RESPONSE_LABELS
                    ),
                    thread_copy_btns,
                    max_depth=18,
                )
                try:
                    if thread_copy_btns:
                        prev_cc = pb_guard.current_change_count()
                        if self._perform_action(thread_copy_btns[-1], "AXPress") == kAXErrorSuccess:
                            copied = pb_guard.wait_and_read_after(prev_cc, timeout_sec=1.0).strip()
                            if copied:
                                candidates.append((copied, "copy_button"))
                finally:
                    _release_all(self.ax, thread_copy_btns)

            # 3. Non-composer AXTextArea fallback
            ta_fallback = self._read_non_composer_textareas()
            if ta_fallback:
                candidates.append((ta_fallback, "ax_textarea"))

            fg.restore(only_if_gemini_raised=True)

        if not candidates:
            return "", "none"

        best_text, best_via = max(
            candidates,
            key=lambda item: (len(item[0]), 1 if "copy_button" in item[1] else 0),
        )
        return best_text, best_via

    def _read_non_composer_textareas(self) -> str:
        tas: List[int] = []
        _walk_collect(self.ax, self.win, lambda e, r: r == "AXTextArea", tas, max_depth=18)
        chunks: List[str] = []
        try:
            for ta in tas:
                desc = self.ax.attr_str(ta, "AXDescription")
                title = self.ax.attr_str(ta, "AXTitle")
                if is_composer_textarea(desc, title):
                    continue
                val = self.ax.attr_str(ta, "AXValue").strip()
                if val:
                    chunks.append(val)
        finally:
            _release_all(self.ax, tas)
        if not chunks:
            return ""
        if len(chunks) == 1:
            return chunks[0]
        longest = max(chunks, key=len)
        return longest if len(longest) > len(chunks[-1]) * 1.5 else chunks[-1]
