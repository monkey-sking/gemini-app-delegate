#!/usr/bin/env python3
"""Unit tests and public-repo hygiene guardrails for gemini-app-delegate."""

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

from unittest import mock

from gemini_app_delegate import cli as gad  # noqa: E402
from gemini_app_delegate import native_ax  # noqa: E402


class TestFolderResolution(unittest.TestCase):
    def setUp(self):
        self.home = Path.home().resolve()
        self.authorized = [
            {"name": "user", "path": "~"},
            {"name": "dev", "path": "~/dev"},
            {"name": "my-app", "path": "~/dev/my-app"},
            {"name": "Downloads", "path": "~/Downloads"},
            {"name": "Applications", "path": "/Applications"},
        ]

    def test_picks_narrowest_subfolder(self):
        target = self.home / "dev" / "my-app" / "docs" / "design"
        matched = gad.resolve_authorized_folder(target, self.authorized)
        self.assertEqual(matched["name"], "my-app")

    def test_falls_back_to_parent_when_sibling(self):
        target = self.home / "dev" / "other-project"
        matched = gad.resolve_authorized_folder(target, self.authorized)
        self.assertEqual(matched["name"], "dev")

    def test_refuses_home_by_default(self):
        target = self.home / "unlisted-folder"
        with self.assertRaises(gad.DelegateError) as ctx:
            gad.resolve_authorized_folder(target, self.authorized, allow_home=False)
        self.assertEqual(ctx.exception.code, "HOME_MOUNT_REFUSED")

    def test_allows_home_when_explicit(self):
        target = self.home / "unlisted-folder"
        matched = gad.resolve_authorized_folder(target, self.authorized, allow_home=True)
        self.assertEqual(matched["name"], "user")

    def test_rejects_outside_path(self):
        with self.assertRaises(gad.DelegateError) as ctx:
            gad.resolve_authorized_folder(Path("/var/tmp/not-authorized"), self.authorized)
        self.assertEqual(ctx.exception.code, "FOLDER_NOT_AUTHORIZED")

    def test_choose_default_handoff_prefers_authorized_non_home_root(self):
        orig = os.environ.pop("GEMINI_DELEGATE_HANDOFF_DIR", None)
        try:
            picked = gad.choose_default_handoff_root([{"name": "Downloads", "path": "~/Downloads"}])
            self.assertEqual(picked, (self.home / "Downloads" / "gemini-handoff").resolve())
        finally:
            if orig is not None:
                os.environ["GEMINI_DELEGATE_HANDOFF_DIR"] = orig


class TestGitExcludeSentinelAndLang(unittest.TestCase):
    def test_git_local_exclude_is_idempotent_and_leaves_gitignore_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            self.assertFalse((repo / ".gitignore").exists())
            self.assertTrue(gad.ensure_git_local_exclude(repo, ".gemini-handoff/"))
            self.assertFalse(gad.ensure_git_local_exclude(repo, ".gemini-handoff/"))
            self.assertFalse((repo / ".gitignore").exists())
            excl = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertEqual(excl.splitlines().count(".gemini-handoff/"), 1)

    def test_sentinel_roundtrip(self):
        jid = "gem-20261209-120000-abcdef"
        body = "# Report\n\nAll good.\n\n" + gad.make_sentinel(jid) + "\n"
        self.assertTrue(gad.has_sentinel(body, jid))
        self.assertFalse(gad.has_sentinel(body, "gem-other"))
        stripped = gad.strip_sentinel(body, jid)
        self.assertNotIn("GEMINI_DELEGATE_DONE", stripped)
        self.assertIn("All good.", stripped)

    def test_bilingual_prompt_detection(self):
        self.assertEqual(gad.detect_prompt_lang("Audit this repository"), "en")
        self.assertEqual(gad.detect_prompt_lang("帮我调研这份文档"), "zh")
        self.assertEqual(gad.detect_prompt_lang("帮我调研", "en"), "en")


class TestMenuParsingAndLock(unittest.TestCase):
    def test_parse_folder_menu_items(self):
        elements = [
            {"role": "AXMenu", "element_token": "s1:20"},
            {"role": "AXMenuItem", "title": "my-app", "value": "~/dev/my-app", "enabled": True, "element_token": "s1:36"},
            {"role": "AXMenuItem", "title": "Add new folder...", "value": "", "enabled": True, "element_token": "s1:49"},
            {"role": "AXMenuItem", "title": "disabled", "value": "~/Desktop", "enabled": False, "element_token": "s1:50"},
        ]
        items = gad.parse_folder_menu_items(elements)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "my-app")
        self.assertEqual(items[0]["element_token"], "s1:36")

    def test_find_element_role_only_and_english_labels(self):
        elements = [
            {"role": "AXMenu", "element_token": "s1:1"},
            {"role": "AXButton", "label": "Task", "element_token": "s1:2"},
            {"role": "AXButton", "label": "Folders", "element_token": "s1:3"},
            {"role": "AXButton", "label": "Submit", "element_token": "s1:4"},
        ]
        self.assertEqual(gad.find_element(elements, roles=("AXMenu",))["element_token"], "s1:1")
        self.assertEqual(gad.find_element(elements, roles=("AXButton",), labels=gad.TASK_MODE_LABELS)["element_token"], "s1:2")
        self.assertEqual(gad.find_folder_chip_button(elements)["element_token"], "s1:3")
        self.assertEqual(gad.find_element(elements, roles=("AXButton",), labels=gad.SEND_BTN_LABELS)["element_token"], "s1:4")

    def test_dispatch_lock_serializes_callers(self):
        order = []
        with tempfile.TemporaryDirectory() as td:
            orig_cache, orig_lock = gad.CACHE_DIR, gad.LOCK_FILE
            try:
                gad.CACHE_DIR = Path(td)
                gad.LOCK_FILE = Path(td) / "dispatch.lock"

                def worker(tag, hold):
                    with gad.dispatch_lock(timeout_sec=5):
                        order.append(f"enter:{tag}")
                        time.sleep(hold)
                        order.append(f"exit:{tag}")

                t1 = threading.Thread(target=worker, args=("A", 0.3))
                t2 = threading.Thread(target=worker, args=("B", 0.05))
                t1.start()
                time.sleep(0.05)
                t2.start()
                t1.join()
                t2.join()
            finally:
                gad.CACHE_DIR, gad.LOCK_FILE = orig_cache, orig_lock
        self.assertEqual(order, ["enter:A", "exit:A", "enter:B", "exit:B"])


class TestMcpProtocolAndRepoHygiene(unittest.TestCase):
    def test_mcp_initialize_and_tools_list(self):
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ]
        stdin_data = "\n".join(json.dumps(r) for r in reqs) + "\n"
        env = dict(os.environ, PYTHONPATH=str(SRC_DIR))
        proc = subprocess.run(
            [sys.executable, "-m", "gemini_app_delegate.cli", "--mcp"],
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
            env=env,
        )
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "gemini-app-delegate")
        tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
        self.assertIn("gemini_app_delegate", tool_names)
        self.assertIn("gemini_app_folders", tool_names)

    def test_no_hardcoded_personal_paths_in_repo(self):
        user_path_re = re.compile(r"/Users/[a-zA-Z0-9._-]+/")
        email_re = re.compile(r"[a-zA-Z0-9._%+-]+@(?!users\.noreply\.github\.com|example\.com)[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
        for path in REPO_ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            if path == Path(__file__).resolve():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            self.assertIsNone(user_path_re.search(text), f"Hardcoded macOS user path found in {path}")
            self.assertIsNone(email_re.search(text), f"Personal email found in {path}")


class TestFolderOptimizationAndRouting(unittest.TestCase):
    def test_post_action_wait_downgrades_gracefully_for_older_cua_driver(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        calls = []

        def fake_call(tool, args=None, *, timeout=25.0):
            calls.append((tool, dict(args or {})))
            if "post_action_wait" in (args or {}):
                raise gad.DelegateError("unknown field `post_action_wait`", code="CUA_CALL_FAILED")
            return {"ok": True}

        with mock.patch.object(cua, "call", side_effect=fake_call):
            res1 = cua.click_token(100, 200, "s00000001:1")
            res2 = cua.click_token(100, 200, "s00000001:2")

        self.assertEqual(res1, {"ok": True})
        self.assertEqual(res2, {"ok": True})
        self.assertFalse(cua._supports_post_action_wait)
        self.assertIn("post_action_wait", calls[0][1])
        self.assertNotIn("post_action_wait", calls[1][1])
        self.assertNotIn("post_action_wait", calls[2][1])

    def test_open_folder_menu_escalates_max_elements_on_truncation(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        get_calls = []

        def fake_get_elements(pid, wid, *, max_depth=14, max_elements=250, timeout_ms=5000, query=None):
            get_calls.append({"max_elements": max_elements, "query": query})
            if max_elements == gad.MENU_READ_MAX_ELEMENTS:
                return {"elements": [{"role": "AXMenu", "element_token": "s1:10"}], "truncated": True}
            return {
                "elements": [
                    {"role": "AXMenu", "element_token": "s2:10"},
                    {"role": "AXMenuItem", "title": "my-app", "value": "~/dev/my-app", "enabled": True, "element_token": "s2:15"},
                ],
                "truncated": False,
            }

        els = [{"role": "AXButton", "label": "文件夹", "element_token": "s0:6"}]
        with mock.patch.object(cua, "click_token", return_value={"warning": "ax_25204_ignored"}), \
             mock.patch.object(cua, "get_elements", side_effect=fake_get_elements), \
             mock.patch("gemini_app_delegate.cli.time.sleep"):
            items = gad._open_folder_menu_items(cua, 100, 200, els, attempts=1)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "my-app")
        self.assertEqual([c["max_elements"] for c in get_calls], [gad.MENU_READ_MAX_ELEMENTS, gad.MENU_READ_FALLBACK_MAX_ELEMENTS])
        self.assertTrue(all(c["query"] is None for c in get_calls))

    def test_dismiss_open_menu_skips_ipc_when_existing_snapshot_has_no_menu(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with mock.patch.object(cua, "get_elements") as m_get, mock.patch.object(cua, "click_token") as m_click:
            gad._dismiss_open_menu_if_any(cua, 100, 200, existing_elements=[{"role": "AXButton", "label": "文件夹"}])
        m_get.assert_not_called()
        m_click.assert_not_called()

    def test_cua_mount_folders_retries_unverified_first_mount_and_mounts_extra(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        menu_items_1 = [
            {"name": "my-app", "path": "~/dev/my-app", "resolved_path": "/tmp/my-app", "element_token": "s1:17"},
            {"name": "Downloads", "path": "~/Downloads", "resolved_path": "/tmp/Downloads", "element_token": "s1:18"},
        ]
        menu_items_2 = [
            {"name": "my-app", "path": "~/dev/my-app", "resolved_path": "/tmp/my-app", "element_token": "s2:17"},
            {"name": "Downloads", "path": "~/Downloads", "resolved_path": "/tmp/Downloads", "element_token": "s2:18"},
        ]
        menu_items_3 = [
            {"name": "my-app", "path": "~/dev/my-app", "resolved_path": "/tmp/my-app", "element_token": "s3:17"},
            {"name": "Downloads", "path": "~/Downloads", "resolved_path": "/tmp/Downloads", "element_token": "s3:18"},
        ]
        unmounted_els = [{"role": "AXButton", "label": "文件夹", "element_token": "s1:6"}]
        mounted_1_els = [
            {"role": "AXButton", "label": "移除", "element_token": "s2:5"},
            {"role": "AXButton", "label": "my-app", "element_token": "s2:6"},
        ]
        mounted_2_els = [
            {"role": "AXButton", "label": "移除", "element_token": "s3:5"},
            {"role": "AXButton", "label": "my-app +1", "element_token": "s3:6"},
        ]

        clicked = []
        with mock.patch("gemini_app_delegate.cli._open_folder_menu_items", side_effect=[menu_items_1, menu_items_2, menu_items_3]), \
             mock.patch("gemini_app_delegate.cli._cua_verify_folder_mounted", side_effect=[(None, unmounted_els), ("my-app", mounted_1_els), ("my-app +1", mounted_2_els)]), \
             mock.patch.object(cua, "click_token", side_effect=lambda pid, wid, tok, **kw: clicked.append(tok)):
            live, mounted, cur_els = gad._cua_mount_folders(
                cua, 100, 200, unmounted_els, lambda items: [items[0], items[1]]
            )

        self.assertEqual(len(live), 2)
        self.assertEqual([m["name"] for m in mounted], ["my-app", "Downloads"])
        self.assertEqual(clicked, ["s1:17", "s2:17", "s3:18"])
        self.assertEqual(cur_els, mounted_2_els)

    def test_can_use_native_ax_respects_space_and_disable_env(self):
        self.assertFalse(gad._can_use_native_ax({"on_current_space": False}))
        with mock.patch.dict(os.environ, {"GEMINI_DELEGATE_DISABLE_NATIVE_AX": "1"}):
            self.assertFalse(native_ax.is_trusted())
            self.assertFalse(gad._can_use_native_ax({"on_current_space": True}))

    def test_map_native_runtime_error_preserves_machine_codes(self):
        self.assertEqual(gad._map_native_runtime_error(RuntimeError("FOLDER_MENU_EMPTY")).code, "FOLDER_MENU_EMPTY")
        self.assertEqual(gad._map_native_runtime_error(RuntimeError("TASK_MODE_BTN_MISSING")).code, "TASK_MODE_BTN_MISSING")
        self.assertEqual(gad._map_native_runtime_error(RuntimeError("FOLDER_MOUNT_UNVERIFIED:~/dev")).code, "FOLDER_MOUNT_UNVERIFIED")
        self.assertEqual(gad._map_native_runtime_error(RuntimeError("EXTRA_FOLDER_MISSING:~/Downloads")).code, "EXTRA_FOLDER_MISSING")

    def test_read_authorized_folders_falls_back_when_native_ax_unavailable(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            orig_cache, orig_lock, orig_folders = gad.CACHE_DIR, gad.LOCK_FILE, gad.FOLDERS_CACHE_FILE
            try:
                gad.CACHE_DIR = Path(td)
                gad.LOCK_FILE = Path(td) / "dispatch.lock"
                gad.FOLDERS_CACHE_FILE = Path(td) / "folders_cache.json"

                class FailingNative:
                    def __enter__(self):
                        raise native_ax.NativeAXUnavailable("off-space")
                    def __exit__(self, *args):
                        pass

                cua_items = [{"name": "dev", "path": "~/dev", "resolved_path": "/tmp/dev", "element_token": "s1:9"}]
                with mock.patch.object(cua, "find_gemini_window", return_value=(123, 456, {"on_current_space": True})), \
                     mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True), \
                     mock.patch("gemini_app_delegate.cli._make_native_session", return_value=FailingNative()), \
                     mock.patch("gemini_app_delegate.cli._prepare_new_task_view", return_value=(False, [])), \
                     mock.patch("gemini_app_delegate.cli._open_folder_menu_items", return_value=cua_items), \
                     mock.patch("gemini_app_delegate.cli._dismiss_open_menu_if_any"), \
                     mock.patch("gemini_app_delegate.cli._restore_sidebar"), \
                     mock.patch.object(cua, "end_session") as m_end:
                    folders = gad.read_authorized_folders(cua, force_refresh=True)

                self.assertEqual(len(folders), 1)
                self.assertEqual(folders[0]["name"], "dev")
                m_end.assert_called_once()
            finally:
                gad.CACHE_DIR, gad.LOCK_FILE, gad.FOLDERS_CACHE_FILE = orig_cache, orig_lock, orig_folders

    def test_focus_guard_restores_stack_bottom_to_top_and_releases_refs(self):
        actions = []
        released = []

        class FakeAppSvc:
            def AXUIElementCreateApplication(self, pid):
                return pid * 100

        class FakeAX:
            def __init__(self):
                self.app_svc = FakeAppSvc()
                self.front_pid = 10
                self.windows = [(1, 10), (2, 20), (3, 30), (4, 99)]

            def layer0_windows(self, *, limit=20):
                return self.windows[:limit]

            def get_frontmost_pid(self, windows=None):
                return self.front_pid

            def is_pid_frontmost(self, pid):
                return pid == self.front_pid

            def set_timeout(self, el, seconds):
                return 0

            def attr_raw(self, el, name):
                return el + 1

            def perform_action(self, el, action):
                actions.append((action, el))
                return 0

            def activate_pid(self, pid):
                actions.append(("ACTIVATE", pid))
                return True

            def release(self, ref):
                if ref:
                    released.append(ref)

        fake_ax = FakeAX()
        with native_ax._FocusGuard(fake_ax, gemini_pid=99) as guard:
            self.assertEqual(guard.prior_front_pid, 10)
            # Simulate Gemini temporarily jumping to frontmost
            fake_ax.front_pid = 99
            fake_ax.windows = [(4, 99), (1, 10), (2, 20), (3, 30)]
            self.assertTrue(guard.restore(only_if_gemini_raised=False))

        # Bottom-to-top non-frontmost windows (30, then 20), then frontmost window (10) + activate(10)
        self.assertEqual(
            actions,
            [("AXRaise", 3001), ("AXRaise", 2001), ("AXRaise", 1001), ("ACTIVATE", 10)],
        )
        # All retained app & window refs released on context exit
        self.assertEqual(set(released), {1000, 1001, 2000, 2001, 3000, 3001})

    def test_focus_guard_noop_when_gemini_already_frontmost_or_user_switched_apps(self):
        actions = []

        class FakeAppSvc:
            def AXUIElementCreateApplication(self, pid):
                return pid * 100

        class FakeAX:
            def __init__(self, front_pid, windows):
                self.app_svc = FakeAppSvc()
                self.front_pid = front_pid
                self.windows = windows

            def layer0_windows(self, *, limit=20):
                return self.windows[:limit]

            def get_frontmost_pid(self, windows=None):
                return self.front_pid

            def is_pid_frontmost(self, pid):
                return pid == self.front_pid

            def set_timeout(self, el, seconds):
                return 0

            def attr_raw(self, el, name):
                return el + 1

            def perform_action(self, el, action):
                actions.append((action, el))
                return 0

            def activate_pid(self, pid):
                actions.append(("ACTIVATE", pid))
                return True

            def release(self, ref):
                pass

        # Case 1: Gemini itself is already frontmost -> guard does nothing
        ax1 = FakeAX(front_pid=99, windows=[(4, 99), (1, 10)])
        with native_ax._FocusGuard(ax1, gemini_pid=99) as g1:
            self.assertEqual(g1.prior_front_pid, -1)
            self.assertFalse(g1.restore())
        self.assertEqual(actions, [])

        # Case 2: User switched to a 3rd app (pid=55) while menu was open -> do NOT yank back to pid=10!
        ax2 = FakeAX(front_pid=10, windows=[(1, 10), (4, 99)])
        with native_ax._FocusGuard(ax2, gemini_pid=99) as g2:
            ax2.front_pid = 55
            ax2.windows = [(5, 55), (1, 10), (4, 99)]
            self.assertFalse(g2.restore(only_if_gemini_raised=False))
        self.assertEqual(actions, [])


if __name__ == "__main__":
    unittest.main()
