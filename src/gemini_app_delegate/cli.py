#!/usr/bin/env python3
"""
gemini-app-delegate — Universal cross-harness bridge to macOS native Gemini.app (Task Mode).

Works from any AI coding agent or shell (Claude Code, Codex, Antigravity, Cursor,
OpenCode, shell scripts) via either:
  1. Standalone CLI:  gemini-app-delegate <doctor|folders|run|status|wait|read|jobs> ...
  2. Stdio MCP mode:  gemini-app-delegate --mcp

Key guarantees:
  - Pure background AX via `cua-driver call` (`delivery_mode="background"`, element tokens only).
    Never calls `bring_to_front`, never moves the cursor, works across macOS Spaces.
  - Exclusive `flock` lock ONLY around the ~5-8s UI dispatch window; released immediately
    after clicking submit, allowing concurrent background Gemini.app tasks from multiple agents.
  - Least-privilege folder resolution: matches the deepest pre-authorized Connected Folder
    in Gemini.app; refuses mounting `~` unless `--allow-home` is explicitly passed.
  - Git hygiene: when placing `.gemini-handoff/` inside a git repo, appends `.gemini-handoff/`
    only to `.git/info/exclude` (never mutates tracked `.gitignore`).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import __version__

CACHE_DIR = Path.home() / ".cache" / "gemini-app-delegate"
JOBS_DIR = CACHE_DIR / "jobs"
LOCK_FILE = CACHE_DIR / "dispatch.lock"
FOLDERS_CACHE_FILE = CACHE_DIR / "folders_cache.json"
FOLDERS_CACHE_TTL_SEC = 600
GEMINI_APP_BUNDLE = Path("/Applications/Gemini.app")
SENTINEL_PREFIX = "<!-- GEMINI_DELEGATE_DONE:"
SENTINEL_SUFFIX = " -->"

# UI element identifiers and multilingual labels (zh-Hans & en) for macOS Gemini.app
SIDEBAR_TOGGLE_IDS = ("sidebar_toggle",)
SIDEBAR_TOGGLE_LABELS = ("打开/关闭边栏", "Toggle Sidebar", "Show Sidebar", "Hide Sidebar")
NEW_CHAT_LABELS = ("发起新对话", "New chat", "New Chat")
TASK_MODE_IDS = ("chat-input-mode-assign",)
TASK_MODE_LABELS = ("任务", "Task", "Tasks")
ASK_MODE_IDS = ("chat-input-mode-ask",)
FOLDER_BTN_LABELS = ("文件夹", "Folders", "Connected folders", "Folder")
SEND_BTN_IDS = ("send_button",)
SEND_BTN_LABELS = ("提交", "发送", "Submit", "Send")
STOP_BTN_IDS = ("stop_button",)
STOP_BTN_LABELS = ("停止回答", "Stop", "Stop responding")
REMOVE_BTN_LABELS = ("移除", "Remove")

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


class DelegateError(RuntimeError):
    """Structured operational error with machine-readable code and optional details."""

    def __init__(self, message: str, *, code: str = "DELEGATE_ERROR", details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


# ---------------------------------------------------------------------------
# Environment discovery & pure path/folder helpers
# ---------------------------------------------------------------------------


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
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return str(Path(cand))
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
        "Add the folder once in Gemini.app (Task -> Folders -> Add new folder...), "
        "or choose a workdir inside one of the authorized folders.",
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
) -> str:
    sentinel = make_sentinel(job_id)
    resolved_lang = detect_prompt_lang(prompt, lang)

    if resolved_lang == "zh":
        ctx_block = ""
        if context_files:
            lines = "\n".join(f"- `{p}`" for p in context_files)
            ctx_block = f"\n## 参考上下文文件\n{lines}\n"
        edit_policy = (
            f"- **允许直接修改工作目录 `{workdir}` 内的目标文件**（仅限任务明确要求修改的范围，禁止修改无关文件或运行破坏性 git 命令），"
            f"并在 `{result_file}` 中汇总改了哪些文件、核心变更与验证结果。"
            if direct_edit
            else f"- **只读分析工作目录 `{workdir}`**，将全部产出直接写入 `{result_file}`（或任务明确指定的输出路径），不要修改项目既有源码。"
        )
        return f"""# Delegated Task ({job_id})

- **Job ID**: `{job_id}`
- **Caller**: `{caller}`
- **Workdir**: `{workdir}`
- **Result File**: `{result_file}`
{ctx_block}
## 任务目标

{prompt.strip()}

## 执行约束（务必严格遵守）

{edit_policy}
- **禁止停下来反问澄清**：若存在非关键细节不确定，请采用最合理的默认方案直接完成，并在报告末尾列出假设。
- **善用内置免审批能力**：可直接读写已授权目录内的本地文件，使用离线 `bash`/`python3`/`swift`/`git`（以及 Homebrew 二进制），并可直接调用内置免审批的 `google:search` / `google:browse` 联网检索。
- **禁止触发终端联网审批阻塞**：不要在终端里发起会弹人工确认卡片的 `RequiresNetworkAccess: true` 网络请求（如 `curl`/`pip install`/`npm install`/`git push`）。如果某一步必须依赖宿主浏览器登录态、完整 `xcodebuild`/Simulator、或终端出网，请把所需步骤清楚写在报告的 `## Host Agent Follow-ups` 小节中，然后立即写回结果文件。
- **完成标记（必须包含）**：在全部工作完成并写完 `{result_file}` 后，请确保 `{result_file}` 的**最后一行**严格包含以下标记：

{sentinel}
"""

    ctx_block = ""
    if context_files:
        lines = "\n".join(f"- `{p}`" for p in context_files)
        ctx_block = f"\n## Context Files\n{lines}\n"
    edit_policy = (
        f"- **Direct edits permitted inside `{workdir}`**: edit only files strictly required by the task "
        f"(never run destructive git commands or touch unrelated files), and summarize all changed files in `{result_file}`."
        if direct_edit
        else f"- **Read-only analysis of `{workdir}`**: write all deliverables to `{result_file}` "
        "(or explicitly requested output paths) without modifying existing source files."
    )
    return f"""# Delegated Task ({job_id})

- **Job ID**: `{job_id}`
- **Caller**: `{caller}`
- **Workdir**: `{workdir}`
- **Result File**: `{result_file}`
{ctx_block}
## Task Objective

{prompt.strip()}

## Execution Constraints

{edit_policy}
- **Do not pause to ask clarifying questions**: pick sensible defaults, document any assumptions at the end of the report, and complete the task end-to-end.
- **Use approval-free capabilities**: read/write local files in the connected folder(s), run offline `bash`/`python3`/`swift`/`git` (and Homebrew tools in `/opt/homebrew/bin`), and use built-in approval-free `google:search` / `google:browse` when web research is needed.
- **Avoid terminal network approval prompts**: do not run commands that require `RequiresNetworkAccess: true` (such as `curl`, `pip install`, `npm install`, or `git push`), because interactive approval cards block unattended execution. If a step requires host browser login, full `xcodebuild`/Simulator, or terminal networking, list the exact handoff steps under `## Host Agent Follow-ups` and finish writing the result file.
- **Completion sentinel (required)**: once all work is complete, ensure the **final line** of `{result_file}` contains this exact marker:

{sentinel}
"""


def build_dispatch_prompt(task_file: Path, result_file: Path, lang: str) -> str:
    if lang == "zh":
        return (
            f"请直接读取 `{task_file}` 并严格按其中要求执行，最终将完整结果及结尾完成标记写入 `{result_file}`。"
            "无需反问，直接执行。"
        )
    return (
        f"Read `{task_file}` and execute all instructions directly. "
        f"Write the complete report ending with the required completion marker to `{result_file}`. "
        "Do not ask clarifying questions; proceed immediately."
    )


# ---------------------------------------------------------------------------
# cua-driver background AX client
# ---------------------------------------------------------------------------


class CuaClient:
    def __init__(self, binary: Optional[str] = None, session: Optional[str] = None):
        self.binary = resolve_cua_driver_bin(binary)
        self.session = session or f"gemini-delegate-{os.getpid()}-{secrets.token_hex(3)}"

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

    def find_gemini_window(self) -> Tuple[int, int, Dict[str, Any]]:
        res = self.call("list_windows", {"app": "Gemini"})
        windows = res.get("windows") if isinstance(res, dict) else None
        if not windows:
            raise DelegateError(
                "Gemini.app window not found. Open /Applications/Gemini.app so its main window exists.",
                code="GEMINI_WINDOW_NOT_FOUND",
            )
        layer0 = [w for w in windows if w.get("layer", 0) == 0]
        pool = layer0 or windows
        pool.sort(
            key=lambda w: float((w.get("bounds") or {}).get("w", 0)) * float((w.get("bounds") or {}).get("h", 0)),
            reverse=True,
        )
        win = pool[0]
        return int(win["pid"]), int(win["window_id"]), win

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
        return res

    def click_token(
        self,
        pid: int,
        window_id: int,
        token: str,
        *,
        action: Optional[str] = None,
        allow_ax_25204: bool = False,
    ) -> Any:
        args: Dict[str, Any] = {
            "pid": pid,
            "window_id": window_id,
            "element_token": token,
            "delivery_mode": "background",
        }
        if action:
            args["action"] = action
        try:
            return self.call("click", args)
        except DelegateError as exc:
            # macOS NSMenu popups frequently return -25204 from AXPress even though the menu opened cleanly.
            if allow_ax_25204 and "-25204" in str(exc):
                return {"warning": "ax_25204_ignored"}
            raise

    def type_into(self, pid: int, window_id: int, token: str, text: str) -> Any:
        return self.call(
            "type_text",
            {
                "pid": pid,
                "window_id": window_id,
                "element_token": token,
                "text": text,
                "delivery_mode": "background",
            },
        )


# ---------------------------------------------------------------------------
# Element matchers on cua-driver structured elements JSON
# ---------------------------------------------------------------------------


def _el_texts(el: Dict[str, Any]) -> Tuple[str, str, str, str]:
    return (
        str(el.get("identifier") or ""),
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


def find_folder_chip_button(elements: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Find either the initial '文件夹'/'Folders' button or an already-attached folder chip button
    (which sits immediately after '移除'/'Remove').
    """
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


# ---------------------------------------------------------------------------
# Lock & Job ledger persistence
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def dispatch_lock(timeout_sec: float = 60.0):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    fh = LOCK_FILE.open("a+")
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
                        f"Timed out waiting {timeout_sec}s for Gemini.app dispatch lock ({LOCK_FILE}).",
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


def save_job(meta: Dict[str, Any]) -> Path:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    path = JOBS_DIR / f"{meta['job_id']}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def load_job(job_id: str) -> Dict[str, Any]:
    path = JOBS_DIR / f"{job_id}.json"
    if not path.exists():
        raise DelegateError(f"Unknown job_id: {job_id}", code="JOB_NOT_FOUND")
    return json.loads(path.read_text(encoding="utf-8"))


def list_all_jobs(limit: int = 20) -> List[Dict[str, Any]]:
    if not JOBS_DIR.exists():
        return []
    files = sorted(JOBS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    out: List[Dict[str, Any]] = []
    for p in files[:limit]:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def _read_cached_folders() -> List[Dict[str, str]]:
    if not FOLDERS_CACHE_FILE.exists():
        return []
    try:
        cached = json.loads(FOLDERS_CACHE_FILE.read_text(encoding="utf-8"))
        return cached.get("folders", [])
    except Exception:
        return []


def _write_cached_folders(clean: List[Dict[str, str]]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    FOLDERS_CACHE_FILE.write_text(
        json.dumps({"updated_at": time.time(), "folders": clean}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Core UI operations (run under short-lived dispatch_lock)
# ---------------------------------------------------------------------------


def _dismiss_open_menu_if_any(cua: CuaClient, pid: int, window_id: int) -> None:
    try:
        state = cua.get_elements(
            pid,
            window_id,
            max_depth=6,
            max_elements=80,
            timeout_ms=3000,
            query="AXMenu",
        )
        menu = find_element(state["elements"], roles=("AXMenu",))
        if menu:
            cua.click_token(pid, window_id, menu["element_token"], action="AXCancel", allow_ax_25204=True)
            time.sleep(0.3)
    except Exception:
        pass


def _prepare_new_task_view(cua: CuaClient, pid: int, window_id: int) -> Tuple[bool, List[Dict[str, Any]]]:
    """
    Open a brand-new Task Mode conversation with sidebar collapsed (~26 AX nodes).
    Returns `(sidebar_was_open, elements_after_task_mode)`.
    """
    _dismiss_open_menu_if_any(cua, pid, window_id)
    state = cua.get_elements(
        pid,
        window_id,
        max_depth=6,
        max_elements=180,
        timeout_ms=4000,
        query="打开/关闭边栏|Toggle Sidebar|Show Sidebar|Hide Sidebar|sidebar_toggle|发起新对话|New chat|New Chat|chat-input-mode-assign|AXOutline",
    )
    els = state["elements"]
    new_chat_btn = find_element(els, roles=("AXButton",), labels=NEW_CHAT_LABELS)
    sidebar_toggle = find_element(els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)
    sidebar_was_open = new_chat_btn is not None or find_element(els, roles=("AXOutline",)) is not None

    if not sidebar_was_open:
        if not sidebar_toggle:
            full = cua.get_elements(pid, window_id, max_depth=12, max_elements=150, timeout_ms=4000)
            sidebar_toggle = find_element(
                full["elements"], roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS
            )
        if not sidebar_toggle:
            raise DelegateError(
                "Could not locate Gemini.app sidebar toggle button. "
                "Make sure Gemini.app is on its Gemini Chat/Task view (not Antigravity view).",
                code="UI_ELEMENT_MISSING",
            )
        cua.click_token(pid, window_id, sidebar_toggle["element_token"])
        time.sleep(0.45)
        state = cua.get_elements(
            pid,
            window_id,
            max_depth=6,
            max_elements=180,
            timeout_ms=4000,
            query="打开/关闭边栏|Toggle Sidebar|Show Sidebar|Hide Sidebar|sidebar_toggle|发起新对话|New chat|New Chat",
        )
        els = state["elements"]
        new_chat_btn = find_element(els, roles=("AXButton",), labels=NEW_CHAT_LABELS)
        sidebar_toggle = find_element(els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)

    if not new_chat_btn:
        raise DelegateError(
            "Could not find 'New chat' / '发起新对话' button in Gemini.app sidebar.",
            code="NEW_CHAT_BTN_MISSING",
        )

    cua.click_token(pid, window_id, new_chat_btn["element_token"])
    time.sleep(0.45)

    if sidebar_toggle:
        st2 = cua.get_elements(
            pid,
            window_id,
            max_depth=6,
            max_elements=120,
            timeout_ms=4000,
            query="打开/关闭边栏|Toggle Sidebar|Show Sidebar|Hide Sidebar|sidebar_toggle",
        )
        sb = find_element(st2["elements"], roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)
        if sb:
            cua.click_token(pid, window_id, sb["element_token"])
            time.sleep(0.45)

    collapsed = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)
    c_els = collapsed["elements"]
    task_btn = find_element(c_els, roles=("AXButton",), ids=TASK_MODE_IDS, labels=TASK_MODE_LABELS)
    if not task_btn:
        raise DelegateError(
            "Could not find Task Mode button ('任务' / 'Task') on the new conversation screen. "
            "Verify your Google account & region support Gemini Mac app Task Mode.",
            code="TASK_MODE_BTN_MISSING",
        )

    if not find_folder_chip_button(c_els):
        cua.click_token(pid, window_id, task_btn["element_token"])
        time.sleep(0.45)
        collapsed = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)
        c_els = collapsed["elements"]

    if not find_folder_chip_button(c_els):
        raise DelegateError(
            "Switched to Task Mode, but the Connected Folders button ('文件夹' / 'Folders') did not appear.",
            code="FOLDER_BTN_MISSING",
        )
    return sidebar_was_open, c_els


def _restore_sidebar(cua: CuaClient, pid: int, window_id: int, sidebar_was_open: bool) -> None:
    if not sidebar_was_open:
        return
    try:
        state = cua.get_elements(
            pid,
            window_id,
            max_depth=8,
            max_elements=120,
            timeout_ms=3000,
            query="打开/关闭边栏|Toggle Sidebar|Show Sidebar|Hide Sidebar|sidebar_toggle|发起新对话|New chat|New Chat",
        )
        els = state["elements"]
        if find_element(els, roles=("AXButton",), labels=NEW_CHAT_LABELS):
            return
        sb = find_element(els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)
        if sb:
            cua.click_token(pid, window_id, sb["element_token"])
    except Exception:
        pass


def _open_folder_menu_items(
    cua: CuaClient, pid: int, window_id: int, els: List[Dict[str, Any]], attempts: int = 3
) -> List[Dict[str, Any]]:
    """Open the Connected Folders menu and parse it, retrying with a growing wait.

    The menu renders asynchronously; a single 0.35s read raced with window
    animations and produced spurious FOLDER_MENU_EMPTY errors.
    """
    for attempt in range(1, attempts + 1):
        folder_btn = find_folder_chip_button(els)
        if folder_btn is None:
            break
        cua.click_token(pid, window_id, folder_btn["element_token"], allow_ax_25204=True)
        time.sleep(0.35 * attempt)
        menu_state = cua.get_elements(pid, window_id, max_depth=14, max_elements=250, timeout_ms=5000)
        items = parse_folder_menu_items(menu_state["elements"])
        if items:
            return items
        _dismiss_open_menu_if_any(cua, pid, window_id)
        time.sleep(0.4)
        els = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)["elements"]
    return []


def read_authorized_folders(cua: CuaClient, *, force_refresh: bool = False) -> List[Dict[str, str]]:
    if not force_refresh and FOLDERS_CACHE_FILE.exists():
        try:
            cached = json.loads(FOLDERS_CACHE_FILE.read_text(encoding="utf-8"))
            if time.time() - float(cached.get("updated_at", 0)) < FOLDERS_CACHE_TTL_SEC:
                return cached.get("folders", [])
        except Exception:
            pass

    pid, window_id, _ = cua.find_gemini_window()
    with dispatch_lock():
        sidebar_was_open = False
        try:
            sidebar_was_open, els = _prepare_new_task_view(cua, pid, window_id)
            items = _open_folder_menu_items(cua, pid, window_id, els)
            clean = [{"name": it["name"], "path": it["path"], "resolved_path": it["resolved_path"]} for it in items]
            _write_cached_folders(clean)
            return clean
        finally:
            _dismiss_open_menu_if_any(cua, pid, window_id)
            _restore_sidebar(cua, pid, window_id, sidebar_was_open)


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
) -> Dict[str, Any]:
    resolved_lang = detect_prompt_lang(prompt, lang)
    cached_folders = _read_cached_folders()
    default_root = choose_default_handoff_root(cached_folders)
    effective_workdir = workdir.resolve() if workdir else default_root
    effective_workdir.mkdir(parents=True, exist_ok=True)

    job_id = make_job_id()
    is_dedicated_handoff = workdir is None or effective_workdir == default_root
    if is_dedicated_handoff:
        job_dir = effective_workdir / job_id
    else:
        job_dir = effective_workdir / ".gemini-handoff" / job_id
        ensure_git_local_exclude(effective_workdir, ".gemini-handoff/")

    job_dir.mkdir(parents=True, exist_ok=True)
    task_file = job_dir / "task.md"
    final_result_file = result_file.resolve() if result_file else (job_dir / "result.md")
    final_result_file.parent.mkdir(parents=True, exist_ok=True)

    required_paths: List[Path] = [effective_workdir, task_file.parent, final_result_file.parent] + [
        p.resolve() for p in extra_folders
    ]

    task_md = build_task_markdown(
        job_id=job_id,
        prompt=prompt,
        workdir=effective_workdir,
        result_file=final_result_file,
        context_files=context_files,
        direct_edit=direct_edit,
        caller=caller,
        lang=resolved_lang,
    )
    task_file.write_text(task_md, encoding="utf-8")

    short_prompt = build_dispatch_prompt(task_file, final_result_file, resolved_lang)

    pid, window_id, _ = cua.find_gemini_window()
    mounted_folders: List[Dict[str, str]] = []
    window_title = ""

    with dispatch_lock():
        sidebar_was_open = False
        try:
            sidebar_was_open, els = _prepare_new_task_view(cua, pid, window_id)

            live_items = _open_folder_menu_items(cua, pid, window_id, els)
            if not live_items:
                raise DelegateError("Could not read Connected Folders menu items from Gemini.app.", code="FOLDER_MENU_EMPTY")

            _write_cached_folders(
                [{"name": it["name"], "path": it["path"], "resolved_path": it["resolved_path"]} for it in live_items]
            )

            unique_needed: List[Dict[str, Any]] = []
            seen_resolved: set[str] = set()
            for rp in required_paths:
                matched = resolve_authorized_folder(rp, live_items, allow_home=allow_home)
                if matched["resolved_path"] not in seen_resolved:
                    seen_resolved.add(matched["resolved_path"])
                    unique_needed.append(matched)

            first = unique_needed[0]
            cua.click_token(pid, window_id, first["element_token"])
            mounted_folders.append({"name": first["name"], "path": first["path"], "resolved_path": first["resolved_path"]})
            time.sleep(0.4)

            for extra in unique_needed[1:]:
                st = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)
                fbtn = find_folder_chip_button(st["elements"])
                if not fbtn:
                    raise DelegateError("Lost folder chip button while attaching extra folder.", code="FOLDER_CHIP_MISSING")
                cua.click_token(pid, window_id, fbtn["element_token"], allow_ax_25204=True)
                time.sleep(0.35)
                mst = cua.get_elements(pid, window_id, max_depth=14, max_elements=250, timeout_ms=5000)
                mitems = parse_folder_menu_items(mst["elements"])
                target_item = next((m for m in mitems if m["resolved_path"] == extra["resolved_path"]), None)
                if not target_item:
                    raise DelegateError(f"Extra folder disappeared from menu: {extra['path']}", code="EXTRA_FOLDER_MISSING")
                cua.click_token(pid, window_id, target_item["element_token"])
                mounted_folders.append(
                    {"name": target_item["name"], "path": target_item["path"], "resolved_path": target_item["resolved_path"]}
                )
                time.sleep(0.4)

            st = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)
            textarea = find_element(st["elements"], roles=("AXTextArea",))
            if not textarea:
                raise DelegateError("Could not find Task Mode AXTextArea input box.", code="TEXTAREA_MISSING")
            cua.type_into(pid, window_id, textarea["element_token"], short_prompt)
            time.sleep(0.35)

            st_send = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)
            send_btn = find_element(st_send["elements"], roles=("AXButton",), ids=SEND_BTN_IDS, labels=SEND_BTN_LABELS)
            if not send_btn:
                raise DelegateError("Inserted prompt, but submit button did not appear.", code="SEND_BTN_MISSING")
            cua.click_token(pid, window_id, send_btn["element_token"])
            time.sleep(1.2)

            st_after = cua.get_elements(pid, window_id, max_depth=12, max_elements=150, timeout_ms=5000)
            win_el = find_element(st_after["elements"], roles=("AXWindow",))
            window_title = str((win_el or {}).get("title") or (win_el or {}).get("label") or "")
            started = find_element(st_after["elements"], roles=("AXButton",), ids=STOP_BTN_IDS, labels=STOP_BTN_LABELS) is not None
        finally:
            _dismiss_open_menu_if_any(cua, pid, window_id)
            _restore_sidebar(cua, pid, window_id, sidebar_was_open)

    meta: Dict[str, Any] = {
        "job_id": job_id,
        "status": "running" if started else "dispatched",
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
        "window_title": window_title,
        "sentinel": make_sentinel(job_id),
    }
    save_job(meta)
    return meta


# ---------------------------------------------------------------------------
# Lock-free status, wait, read, doctor
# ---------------------------------------------------------------------------


def inspect_job_status(job_id: str, *, check_ui: bool = False) -> Dict[str, Any]:
    meta = load_job(job_id)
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

    status = meta.get("status", "running")
    if sentinel_found:
        status = "completed"
    elif exists and size > 0 and (time.time() - mtime) >= 20.0:
        status = "completed_no_sentinel"

    ui_hint: Optional[str] = None
    if check_ui and status not in ("completed", "completed_no_sentinel"):
        try:
            cua = CuaClient()
            pid, window_id, _ = cua.find_gemini_window()
            # Declare UI use: never read the window while another harness is dispatching.
            with dispatch_lock(timeout_sec=3.0):
                st = cua.get_elements(
                    pid,
                    window_id,
                    max_depth=6,
                    max_elements=140,
                    timeout_ms=3000,
                    query="进行中|准备就绪|In progress|Ready|回答了|task.md|stop_button",
                )
            labels = [str(e.get("label") or "") for e in st["elements"] if e.get("label")]
            ui_hint = " | ".join(labels[:8])
        except DelegateError as exc:
            ui_hint = "ui_check_skipped: dispatch in progress" if exc.code == "LOCK_TIMEOUT" else f"ui_check_error: {exc}"
        except Exception as exc:
            ui_hint = f"ui_check_error: {exc}"

    if status != meta.get("status"):
        meta["status"] = status
        if status.startswith("completed") and "completed_at" not in meta:
            meta["completed_at"] = datetime.now(timezone.utc).isoformat()
        save_job(meta)

    return {
        "job_id": job_id,
        "status": status,
        "caller": meta.get("caller"),
        "elapsed_sec": elapsed,
        "workdir": meta.get("workdir"),
        "task_file": meta.get("task_file"),
        "result_file": meta.get("result_file"),
        "mounted_folders": meta.get("mounted_folders", []),
        "result_exists": exists,
        "result_bytes": size,
        "sentinel_found": sentinel_found,
        "preview": preview,
        "ui_hint": ui_hint,
    }


def wait_for_job(job_id: str, *, timeout_sec: float = 600.0, poll_interval: float = 5.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    while True:
        info = inspect_job_status(job_id, check_ui=False)
        if info["status"] in ("completed", "completed_no_sentinel"):
            return info
        if time.monotonic() >= deadline:
            info = inspect_job_status(job_id, check_ui=True)
            info["status"] = "timeout"
            meta = load_job(job_id)
            meta["status"] = "timeout"
            save_job(meta)
            return info
        time.sleep(max(1.0, poll_interval))


def read_job_result(job_id: str) -> Dict[str, Any]:
    info = inspect_job_status(job_id, check_ui=False)
    result_path = Path(info["result_file"])
    if not result_path.exists():
        raise DelegateError(
            f"Result file does not exist yet for job {job_id}: {result_path} (current status: {info['status']})",
            code="RESULT_NOT_READY",
            details=info,
        )
    raw = result_path.read_text(encoding="utf-8", errors="replace")
    info["content"] = strip_sentinel(raw, job_id)
    return info


def run_doctor(cua: CuaClient) -> Dict[str, Any]:
    next_steps: List[str] = []
    cached_folders = _read_cached_folders()
    report: Dict[str, Any] = {
        "version": __version__,
        "cua_driver_bin": cua.binary,
        "cua_driver_found": bool(cua.binary),
        "gemini_app_installed": GEMINI_APP_BUNDLE.exists(),
        "default_handoff_root": str(choose_default_handoff_root(cached_folders)),
        "jobs_dir": str(JOBS_DIR),
        "lock_file": str(LOCK_FILE),
        "gemini_window": None,
        "cached_folders_count": len(cached_folders),
        "cached_folders": [f["path"] for f in cached_folders],
        "ok": False,
        "next_steps": next_steps,
    }

    if not cua.binary:
        next_steps.append("Install cua-driver: brew install --cask cuadriver  (or: curl -fsSL https://cua.ai/driver/install.sh | bash)")
        next_steps.append("Grant Accessibility permission: cua-driver permissions grant")
    if not GEMINI_APP_BUNDLE.exists():
        next_steps.append("Install the native macOS Gemini app from https://gemini.google/mac")

    if cua.binary:
        try:
            pid, wid, win = cua.find_gemini_window()
            report["gemini_window"] = {
                "pid": pid,
                "window_id": wid,
                "on_current_space": win.get("on_current_space"),
                "is_on_screen": win.get("is_on_screen"),
            }
            report["ok"] = True
        except DelegateError as exc:
            report["error"] = str(exc)
            next_steps.append("Open /Applications/Gemini.app so its main window is available.")
            next_steps.append("If Accessibility permission is missing, run: cua-driver permissions grant")

    if report["ok"] and not cached_folders:
        next_steps.append("Discover your pre-authorized Connected Folders: gemini-app-delegate folders --refresh")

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
        "name": "gemini_app_delegate",
        "description": (
            "Delegate a task to macOS native Gemini.app (Task Mode, separate Gemini App quota). "
            "Runs 100% in the background via Accessibility without stealing focus or switching Spaces. "
            "Best for deep web research, long docs/copywriting, offline Python/Swift/Node batch work, "
            "image rendering, and scoped repo drafts. Not suitable for host browser automation, "
            "full xcodebuild/Simulator, or unattended terminal networking (curl/git push)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["prompt"],
            "properties": {
                "prompt": {"type": "string", "description": "Detailed task instructions for Gemini.app."},
                "workdir": {
                    "type": "string",
                    "description": "Local working directory inside an authorized folder. Omit to use the default handoff root.",
                },
                "extra_folders": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional extra pre-authorized folders to attach (e.g. ['~/Downloads']).",
                },
                "context_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional file paths inside workdir/attached folders for Gemini.app to read.",
                },
                "result_file": {"type": "string", "description": "Optional explicit path for result.md inside an attached folder."},
                "direct_edit": {
                    "type": "boolean",
                    "description": "If true, permits Gemini.app to edit files directly in workdir.",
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
        "description": "Check status of a delegated Gemini.app job (lock-free filesystem check, optional UI hint).",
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
        "description": "Wait until a delegated Gemini.app job writes result.md (or times out).",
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
        "description": "Diagnose cua-driver, Gemini.app window availability, and cached pre-authorized folders.",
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

    if name == "gemini_app_delegate":
        workdir = expand_real_path(args["workdir"]) if args.get("workdir") else None
        extra = [expand_real_path(p) for p in (args.get("extra_folders") or [])]
        result_file = expand_real_path(args["result_file"]) if args.get("result_file") else None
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
        description="Zero-focus-stealing CLI & MCP bridge to macOS native Gemini.app (Task Mode).",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--mcp", action="store_true", help="Run as a stdio JSON-RPC MCP server.")
    sub = p.add_subparsers(dest="cmd")

    p_doc = sub.add_parser("doctor", help="Check cua-driver, Gemini.app window, and folder cache.")
    p_doc.add_argument("--json", action="store_true")

    p_fol = sub.add_parser("folders", help="List pre-authorized Connected Folders in Gemini.app.")
    p_fol.add_argument("--workdir", help="Resolve which pre-authorized folder matches this path.")
    p_fol.add_argument("--refresh", action="store_true", help="Force live UI refresh from Gemini.app.")
    p_fol.add_argument("--allow-home", action="store_true", help="Allow matching '~' if no narrower folder fits.")
    p_fol.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="Dispatch a task to Gemini.app Task Mode in the background.")
    p_run.add_argument("--prompt", help="Task prompt text (use '-' to read stdin).")
    p_run.add_argument("--prompt-file", help="Path to a file containing the task prompt.")
    p_run.add_argument("--workdir", help="Working directory inside an authorized folder.")
    p_run.add_argument("--folder", action="append", default=[], help="Extra pre-authorized folder(s) to mount.")
    p_run.add_argument("--context-file", action="append", default=[], help="Reference file(s) for Gemini.app to read.")
    p_run.add_argument("--result-file", help="Explicit output result.md path inside an attached folder.")
    p_run.add_argument("--direct", action="store_true", help="Allow direct edits to project files inside workdir.")
    p_run.add_argument("--allow-home", action="store_true", help="Explicitly permit mounting '~' if needed.")
    p_run.add_argument("--caller", help="Calling agent/harness label (claude-code, codex, antigravity, cursor, etc.).")
    p_run.add_argument("--lang", choices=("auto", "en", "zh"), default="auto", help="Task prompt template language.")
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

    p_wt = sub.add_parser("wait", help="Wait for a previously dispatched job to finish.")
    p_wt.add_argument("job_id")
    p_wt.add_argument("--timeout", type=float, default=600.0)
    p_wt.add_argument("--poll-interval", type=float, default=5.0)
    p_wt.add_argument("--json", action="store_true")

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
            folders = read_authorized_folders(cua, force_refresh=args.refresh)
            out: Dict[str, Any] = {"folders": folders}
            if args.workdir:
                out["matched"] = resolve_authorized_folder(
                    expand_real_path(args.workdir),
                    folders,
                    allow_home=args.allow_home,
                )
            _emit(out)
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
            )
            if not args.wait:
                _emit(meta)
                return 0
            final = wait_for_job(meta["job_id"], timeout_sec=args.timeout, poll_interval=args.poll_interval)
            _emit(final)
            return 0 if final["status"].startswith("completed") else 1

        if args.cmd == "status":
            _emit(inspect_job_status(args.job_id, check_ui=args.check_ui))
            return 0

        if args.cmd == "wait":
            final = wait_for_job(args.job_id, timeout_sec=args.timeout, poll_interval=args.poll_interval)
            _emit(final)
            return 0 if final["status"].startswith("completed") else 1

        if args.cmd == "read":
            res = read_job_result(args.job_id)
            _emit(res if args.json else res["content"])
            return 0

        if args.cmd == "jobs":
            _emit({"jobs": list_all_jobs(limit=args.limit)})
            return 0

    except DelegateError as exc:
        err = {"ok": False, "code": exc.code, "error": str(exc), "details": exc.details}
        print(json.dumps(err, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
