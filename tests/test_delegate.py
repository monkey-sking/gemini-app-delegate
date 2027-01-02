#!/usr/bin/env python3
"""Unit tests and public-repo hygiene guardrails for gemini-app-delegate v0.4.0."""

import contextlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

# Prevent offline unit tests from broadcasting mock emails to live peer-bus feeds.
os.environ.setdefault("GEMINI_DELEGATE_PEER_BUS_SYNC", "0")

from gemini_app_delegate import __version__  # noqa: E402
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
    def test_version_is_0_4_0(self):
        self.assertEqual(__version__, "0.4.0")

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


class TestCliParserAndGuardrails(unittest.TestCase):
    def test_cli_parser_defaults_preserve_v0_1_0_and_v0_2_0_contract(self):
        parser = gad.build_parser()
        args = parser.parse_args(["run", "--prompt", "hello"])
        self.assertEqual(args.mode, "task")
        self.assertIsNone(args.model)
        self.assertIsNone(args.thinking)
        self.assertIsNone(args.account)
        self.assertEqual(args.quota_threshold, 95)
        self.assertFalse(args.force_switch)
        self.assertTrue(args.failover)
        self.assertTrue(args.auto_confirm)
        self.assertEqual(args.plan_confirm_timeout, 45.0)
        self.assertFalse(args.direct)
        self.assertTrue(args.wait)

    def test_cli_parser_new_v0_2_0_and_v0_3_0_flags_and_subcommands(self):
        parser = gad.build_parser()
        args_ask = parser.parse_args(
            [
                "run",
                "--mode",
                "ask",
                "--model",
                "neon",
                "--thinking",
                "high",
                "--account",
                "auto",
                "--quota-threshold",
                "90",
                "--force-switch",
                "--no-failover",
                "--prompt",
                "Analyze tradeoff",
                "--no-wait",
            ]
        )
        self.assertEqual(args_ask.mode, "ask")
        self.assertEqual(args_ask.model, "neon")
        self.assertEqual(args_ask.thinking, "high")
        self.assertEqual(args_ask.account, "auto")
        self.assertEqual(args_ask.quota_threshold, 90)
        self.assertTrue(args_ask.force_switch)
        self.assertFalse(args_ask.failover)
        self.assertFalse(args_ask.wait)

        args_dr = parser.parse_args(
            [
                "run",
                "--mode",
                "deep-research",
                "--model",
                "carbon",
                "--no-auto-confirm",
                "--plan-confirm-timeout",
                "12.5",
                "--prompt",
                "Survey CRDT engines",
            ]
        )
        self.assertEqual(args_dr.mode, "deep-research")
        self.assertEqual(args_dr.model, "carbon")
        self.assertFalse(args_dr.auto_confirm)
        self.assertEqual(args_dr.plan_confirm_timeout, 12.5)

        args_models_default = parser.parse_args(["models"])
        self.assertEqual(args_models_default.mode, "ask")
        args_models_task = parser.parse_args(["models", "--mode", "task", "--json"])
        self.assertEqual(args_models_task.mode, "task")
        self.assertTrue(args_models_task.json)

        # Accounts subcommands
        a_ls = parser.parse_args(["accounts", "list", "--refresh", "--json"])
        self.assertEqual(a_ls.accounts_cmd, "list")
        self.assertTrue(a_ls.refresh)
        self.assertTrue(a_ls.json)

        a_qt = parser.parse_args(["accounts", "quota", "--refresh", "--json"])
        self.assertEqual(a_qt.accounts_cmd, "quota")
        self.assertTrue(a_qt.refresh)

        a_sw = parser.parse_args(["accounts", "switch", "user-a@example.com", "--force", "--json"])
        self.assertEqual(a_sw.accounts_cmd, "switch")
        self.assertEqual(a_sw.email, "user-a@example.com")
        self.assertTrue(a_sw.force)

        a_sc = parser.parse_args(["accounts", "scan", "--force", "--json"])
        self.assertEqual(a_sc.accounts_cmd, "scan")
        self.assertTrue(a_sc.force)

        a_st = parser.parse_args(["accounts", "set-tier", "user-a@example.com", "ultra", "--priority", "1", "--json"])
        self.assertEqual(a_st.accounts_cmd, "set-tier")
        self.assertEqual(a_st.email, "user-a@example.com")
        self.assertEqual(a_st.tier, "ultra")
        self.assertEqual(a_st.priority, 1)

        a_cf = parser.parse_args(
            ["accounts", "config", "--quota-threshold", "92", "--auto-switch", "on", "--prefer-highest-tier", "off"]
        )
        self.assertEqual(a_cf.accounts_cmd, "config")
        self.assertEqual(a_cf.quota_threshold, 92)
        self.assertEqual(a_cf.auto_switch, "on")
        self.assertEqual(a_cf.prefer_highest_tier, "off")

    def test_validation_rejects_direct_outside_task_mode(self):
        for bad_mode in ("ask", "deep-research"):
            with self.assertRaises(gad.DelegateError) as ctx:
                gad.validate_mode_options(mode=bad_mode, direct_edit=True, thinking=None)
            self.assertEqual(ctx.exception.code, "DIRECT_EDIT_REQUIRES_TASK_MODE")

    def test_validation_rejects_thinking_in_task_or_deep_research_mode(self):
        for bad_mode in ("task", "deep-research"):
            with self.assertRaises(gad.DelegateError) as ctx:
                gad.validate_mode_options(mode=bad_mode, direct_edit=False, thinking="high")
            self.assertEqual(ctx.exception.code, "THINKING_LEVEL_UNSUPPORTED")

        gad.validate_mode_options(mode="ask", direct_edit=False, thinking="high")

    def test_validation_rejects_out_of_range_quota_threshold(self):
        for bad_q in (0, -5, 101):
            with self.assertRaises(gad.DelegateError) as ctx:
                gad.validate_mode_options(mode="task", quota_threshold=bad_q)
            self.assertEqual(ctx.exception.code, "INVALID_QUOTA_THRESHOLD")


class TestModelPopoverParsingAndMatching(unittest.TestCase):
    def test_zh_hans_ask_mode_popover_parsing_and_matching(self):
        raw_buttons = [
            {"label": "自动、根据需求调整回答", "enabled": True, "selected": False},
            {"label": "日常帮助、Helium", "enabled": True, "selected": False},
            {"label": "更深入的分析、Neon", "enabled": True, "selected": False},
            {"label": "代码和复杂工作、Carbon", "enabled": True, "selected": True},
            {"label": "思考等级", "value": "高", "enabled": True, "selected": False},
        ]
        parsed = native_ax.parse_model_popover_snapshot(raw_buttons, trigger_description="Carbon 高，选择模型")
        self.assertEqual([m["key"] for m in parsed["models"]], ["auto", "helium", "neon", "carbon"])
        self.assertTrue(all(m["enabled"] and not m["quota_reached"] for m in parsed["models"]))
        self.assertEqual(parsed["selected_model"], "carbon")
        self.assertTrue(parsed["thinking_supported"])
        self.assertEqual(parsed["thinking_level"], "high")
        self.assertEqual(parsed["thinking_options"], ["low", "medium", "high"])

        self.assertEqual(native_ax.match_requested_model(parsed["models"], "auto")["key"], "auto")
        self.assertEqual(native_ax.match_requested_model(parsed["models"], "自动")["key"], "auto")
        self.assertEqual(native_ax.match_requested_model(parsed["models"], "NEON")["key"], "neon")
        self.assertEqual(native_ax.match_requested_model(parsed["models"], "更深入的分析")["key"], "neon")
        self.assertIsNone(native_ax.match_requested_model(parsed["models"], "nonexistent-model"))

    def test_en_popover_and_task_mode_without_thinking(self):
        raw_en = [
            {"label": "Auto, adjusts response to needs", "enabled": True, "selected": True},
            {"label": "Everyday help, Helium", "enabled": True, "selected": False},
            {"label": "Hydrogen", "enabled": True, "selected": False},
            {"label": "Deeper analysis, Neon", "enabled": True, "selected": False},
            {"label": "Thinking level", "value": "Medium, balanced depth", "enabled": True, "selected": False},
        ]
        parsed_en = native_ax.parse_model_popover_snapshot(raw_en, trigger_description="Auto, Choose model")
        self.assertEqual([m["key"] for m in parsed_en["models"]], ["auto", "helium", "hydrogen", "neon"])
        self.assertEqual(parsed_en["selected_model"], "auto")
        self.assertTrue(parsed_en["thinking_supported"])
        self.assertEqual(parsed_en["thinking_level"], "medium")

        raw_task = [
            {"label": "日常帮助、Helium", "enabled": True, "selected": False},
            {"label": "更深入的分析、Neon", "enabled": True, "selected": False},
            {"label": "代码和复杂工作、Carbon", "enabled": True, "selected": False},
        ]
        parsed_task = native_ax.parse_model_popover_snapshot(raw_task, trigger_description="Neon，选择模型")
        self.assertFalse(parsed_task["thinking_supported"])
        self.assertEqual(parsed_task["thinking_options"], [])
        self.assertEqual(parsed_task["selected_model"], "neon")

    def test_thinking_option_matching_bilingual(self):
        self.assertTrue(native_ax.match_thinking_option("低、快速、高效", "low"))
        self.assertTrue(native_ax.match_thinking_option("中、深度适中", "medium"))
        self.assertTrue(native_ax.match_thinking_option("高、超级详尽", "high"))
        self.assertTrue(native_ax.match_thinking_option("Low, fast and efficient", "low"))
        self.assertTrue(native_ax.match_thinking_option("Medium", "medium"))
        self.assertTrue(native_ax.match_thinking_option("High, comprehensive", "high"))
        self.assertFalse(native_ax.match_thinking_option("高、超级详尽", "low"))

    def test_unknown_model_maps_to_model_not_available_with_available_list(self):
        err = gad._map_native_runtime_error(
            RuntimeError("MODEL_NOT_AVAILABLE:auto,helium,neon,carbon"),
            requested_model="ultra-99",
        )
        self.assertEqual(err.code, "MODEL_NOT_AVAILABLE")
        self.assertEqual(err.details["requested_model"], "ultra-99")
        self.assertEqual(err.details["available_models"], ["auto", "helium", "neon", "carbon"])


class TestWave2UsageLimitsTierAndRouter(unittest.TestCase):
    def test_usage_limits_parser_zh_hans_and_en(self):
        ref_dt = datetime(2026, 12, 27, 14, 20, 0, tzinfo=timezone.utc)

        zh_texts = [
            "用量限额",
            "更新时间：3 分钟前",
            "当前用量",
            "已使用 30%",
            "重置时间：17:52",
            "每周限额",
            "已使用 65%",
            "重置时间：12月29日15:52",
            "使用 AI 点数",
            "剩余点数：0",
        ]
        zh_parsed = native_ax.parse_usage_limits_texts(zh_texts, now_dt=ref_dt)
        self.assertEqual(zh_parsed["current_used_pct"], 30)
        self.assertEqual(zh_parsed["current_resets_at"], "重置时间：17:52")
        self.assertEqual(zh_parsed["current_resets_at_iso"], "2026-12-27T17:52:00+00:00")
        self.assertEqual(zh_parsed["weekly_used_pct"], 65)
        self.assertEqual(zh_parsed["weekly_resets_at"], "重置时间：12月29日15:52")
        self.assertEqual(zh_parsed["weekly_resets_at_iso"], "2026-12-29T15:52:00+00:00")
        self.assertEqual(zh_parsed["credits_remaining"], 0)
        self.assertEqual(zh_parsed["updated_label"], "更新时间：3 分钟前")
        self.assertFalse(gad.is_quota_exhausted(zh_parsed, threshold=95))

        en_texts = [
            "Usage limits",
            "Updated just now",
            "Current usage",
            "85% used",
            "Resets at 5:52 PM",
            "Weekly limit",
            "100% used",
            "Resets Dec 29 at 3:52 PM",
            "Use AI credits",
            "0 credits remaining",
        ]
        en_parsed = native_ax.parse_usage_limits_texts(en_texts, now_dt=ref_dt)
        self.assertEqual(en_parsed["current_used_pct"], 85)
        self.assertEqual(en_parsed["current_resets_at"], "Resets at 5:52 PM")
        self.assertEqual(en_parsed["current_resets_at_iso"], "2026-12-27T17:52:00+00:00")
        self.assertEqual(en_parsed["weekly_used_pct"], 100)
        self.assertEqual(en_parsed["weekly_resets_at"], "Resets Dec 29 at 3:52 PM")
        self.assertEqual(en_parsed["weekly_resets_at_iso"], "2026-12-29T15:52:00+00:00")
        self.assertEqual(en_parsed["credits_remaining"], 0)
        self.assertEqual(en_parsed["updated_label"], "Updated just now")
        self.assertTrue(gad.is_quota_exhausted(en_parsed, threshold=95))

        # Non-zero AI credits prevent quota_exhausted even at 100% base usage
        en_with_credits = dict(en_parsed, credits_remaining=250)
        self.assertFalse(gad.is_quota_exhausted(en_with_credits, threshold=95))

    def test_tier_detection_cascade_ax_ocr_banner_and_override(self):
        # 1. Pure AX strings
        self.assertEqual(
            native_ax.detect_tier_from_signals(ax_texts=["常规", "Google AI Ultra"]),
            ("ultra", "ax"),
        )
        self.assertEqual(
            native_ax.detect_tier_from_signals(ax_texts=["Subscription", "Google AI Pro"]),
            ("pro", "ax"),
        )
        self.assertEqual(
            native_ax.detect_tier_from_signals(ax_texts=["Plan", "Google AI Plus"]),
            ("plus", "ax"),
        )
        self.assertEqual(
            native_ax.detect_tier_from_signals(ax_texts=["Plan", "Free"]),
            ("free", "ax"),
        )

        # 2. Vision OCR bottom-left pill
        self.assertEqual(
            native_ax.detect_tier_from_signals(ocr_text="Some Name | Ultra | + • dev"),
            ("ultra", "vision_ocr"),
        )
        self.assertEqual(
            native_ax.detect_tier_from_signals(ocr_text="Name | Pro"),
            ("pro", "vision_ocr"),
        )
        self.assertEqual(
            native_ax.detect_tier_from_signals(ocr_text="Studio User | Plus | Settings"),
            ("plus", "vision_ocr"),
        )

        # 3. Free upgrade banner heuristic
        self.assertEqual(
            native_ax.detect_tier_from_signals(ax_texts=["升级即可为 Gemini 分配任务"]),
            ("free", "upgrade_banner"),
        )
        self.assertEqual(
            native_ax.detect_tier_from_signals(has_upgrade_banner=True),
            ("free", "upgrade_banner"),
        )

        # 4. User override takes highest precedence over conflicting OCR/AX
        self.assertEqual(
            native_ax.detect_tier_from_signals(
                user_override="ultra",
                ax_texts=["Google AI Pro"],
                ocr_text="Name | Pro",
            ),
            ("ultra", "override"),
        )

    def test_account_router_ranking_tie_breakers_cooldown_idle_upgrade_and_all_exhausted(self):
        now_ts = 1_800_000_000.0
        emails = [
            "free-1@example.com",
            "pro-heavy@example.com",
            "pro-light@example.com",
            "pro-vip@example.com",
            "ultra-main@example.com",
            "plus-1@example.com",
            "unknown-1@example.com",
        ]
        state = {
            "active_account": "pro-light@example.com",
            "accounts": {
                "ultra-main@example.com": {
                    "tier": "ultra",
                    "quota": {"current_used_pct": 40, "weekly_used_pct": 55, "credits_remaining": 0},
                },
                "pro-vip@example.com": {
                    "tier": "pro",
                    "quota": {"current_used_pct": 70, "weekly_used_pct": 70, "credits_remaining": 0},
                },
                "pro-light@example.com": {
                    "tier": "pro",
                    "quota": {"current_used_pct": 10, "weekly_used_pct": 25, "credits_remaining": 0},
                },
                "pro-heavy@example.com": {
                    "tier": "pro",
                    "quota": {"current_used_pct": 80, "weekly_used_pct": 60, "credits_remaining": 0},
                },
                "plus-1@example.com": {
                    "tier": "plus",
                    "quota": {"current_used_pct": 15, "weekly_used_pct": 20, "credits_remaining": 0},
                },
                "free-1@example.com": {"tier": "free"},
                "unknown-1@example.com": {"tier": "unknown"},
            },
        }
        config = {
            "accounts": {
                # Priority tie-breaker within Pro tier: pro-vip (priority=1) beats pro-light (default 100)
                "pro-vip@example.com": {"tier": "pro", "priority": 1},
            }
        }

        ranked = gad.rank_accounts(emails, state=state, config=config, quota_threshold=95, now_ts=now_ts)
        self.assertEqual(
            [r["email"] for r in ranked],
            [
                "ultra-main@example.com",
                "pro-vip@example.com",
                "pro-light@example.com",
                "pro-heavy@example.com",
                "plus-1@example.com",
                "free-1@example.com",
                "unknown-1@example.com",
            ],
        )

        # Policy: prefer_highest_tier_when_idle=True switches Pro -> Ultra automatically when idle!
        idle_choice = gad.choose_account_for_dispatch(
            ranked,
            active_account="pro-light@example.com",
            requested_account="auto",
            has_active_tasks=False,
            prefer_highest_tier_when_idle=True,
        )
        self.assertEqual(idle_choice["target_account"], "ultra-main@example.com")
        self.assertTrue(idle_choice["requires_switch"])

        # When another task is actively running on current eligible Pro account, keep dispatching on Pro safely!
        busy_choice = gad.choose_account_for_dispatch(
            ranked,
            active_account="pro-light@example.com",
            requested_account="auto",
            has_active_tasks=True,
            prefer_highest_tier_when_idle=True,
        )
        self.assertEqual(busy_choice["target_account"], "pro-light@example.com")
        self.assertFalse(busy_choice["requires_switch"])

        # Put Ultra in active cooldown -> router automatically skips Ultra and picks pro-vip!
        state["accounts"]["ultra-main@example.com"]["cooldown_until"] = now_ts + 1800
        ranked_cd = gad.rank_accounts(emails, state=state, config=config, quota_threshold=95, now_ts=now_ts)
        cd_choice = gad.choose_account_for_dispatch(
            ranked_cd,
            active_account="ultra-main@example.com",
            requested_account="auto",
            has_active_tasks=False,
            prefer_highest_tier_when_idle=True,
        )
        self.assertEqual(cd_choice["target_account"], "pro-vip@example.com")
        self.assertTrue(cd_choice["requires_switch"])

        # ALL_ACCOUNTS_EXHAUSTED: never silently fall back to an exhausted/downgraded weak account!
        exhausted_state = {
            "active_account": "user-a@example.com",
            "accounts": {
                "user-a@example.com": {
                    "tier": "ultra",
                    "cooldown_until": now_ts + 900,
                    "quota": {
                        "current_used_pct": 100,
                        "current_resets_at_ts": now_ts + 900,
                        "weekly_used_pct": 80,
                        "credits_remaining": 0,
                    },
                },
                "user-b@example.com": {
                    "tier": "pro",
                    "quota": {
                        "current_used_pct": 96,
                        "current_resets_at_ts": now_ts + 600,
                        "weekly_used_pct": 50,
                        "credits_remaining": 0,
                    },
                },
            },
        }
        ranked_ex = gad.rank_accounts(
            ["user-a@example.com", "user-b@example.com"],
            state=exhausted_state,
            config={},
            quota_threshold=95,
            now_ts=now_ts,
        )
        with self.assertRaises(gad.DelegateError) as ctx:
            gad.choose_account_for_dispatch(
                ranked_ex,
                active_account="user-a@example.com",
                requested_account="auto",
                has_active_tasks=False,
            )
        self.assertEqual(ctx.exception.code, "ALL_ACCOUNTS_EXHAUSTED")
        self.assertEqual(ctx.exception.details["next_reset_at_ts"], now_ts + 600)
        self.assertEqual(ctx.exception.details["next_reset_account"], "user-b@example.com")


class TestWave2SilentDowngradeSafetyLockAndFailover(unittest.TestCase):
    def test_silent_downgrade_popover_and_composer_banner_detection(self):
        raw_buttons = [
            {"label": "日常帮助、Helium", "enabled": True, "selected": True},
            {"label": "更深入的分析、Neon，已达到上限", "enabled": True, "selected": False},
            {"label": "代码和复杂工作、Carbon", "enabled": False, "selected": False},
            {"label": "Hydrogen — Limit reached", "enabled": True, "selected": False},
        ]
        parsed = native_ax.parse_model_popover_snapshot(raw_buttons, trigger_description="Helium，选择模型")
        by_key = {m["key"]: m for m in parsed["models"]}
        self.assertEqual(set(by_key.keys()), {"helium", "neon", "carbon", "hydrogen"})
        self.assertFalse(by_key["helium"]["quota_reached"])
        self.assertTrue(by_key["neon"]["quota_reached"])
        self.assertTrue(by_key["carbon"]["quota_reached"])
        self.assertFalse(by_key["carbon"]["enabled"])
        self.assertTrue(by_key["hydrogen"]["quota_reached"])

        # Native error mapping preserves MODEL_QUOTA_EXHAUSTED
        mapped = gad._map_native_runtime_error(
            RuntimeError("MODEL_QUOTA_EXHAUSTED:carbon:代码和复杂工作、Carbon，已达到上限"),
            requested_model="carbon",
        )
        self.assertEqual(mapped.code, "MODEL_QUOTA_EXHAUSTED")
        self.assertEqual(mapped.details["model"], "carbon")

        # Composer quota banner detection (Layer 3)
        self.assertIsNotNone(native_ax.detect_composer_quota_banner(["您已达到 Carbon 模型上限，直到 17:52"]))
        self.assertIsNotNone(native_ax.detect_composer_quota_banner(["Responses use Helium until 5:52 PM"]))
        self.assertIsNotNone(native_ax.detect_composer_quota_banner(["You've reached your usage limit"]))
        # Normal UI chrome does NOT false-positive
        self.assertIsNone(native_ax.detect_composer_quota_banner(["问问 Gemini", "Carbon，选择模型", "文件夹"]))

    def test_active_task_safety_lock_blocks_switch_unless_forced(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            orig_cache, orig_state, orig_lock = gad.CACHE_DIR, gad.ACCOUNTS_STATE_FILE, gad.LOCK_FILE
            try:
                gad.CACHE_DIR = Path(td)
                gad.ACCOUNTS_STATE_FILE = Path(td) / "accounts_state.json"
                gad.LOCK_FILE = Path(td) / "dispatch.lock"

                disc_sequence = [
                    {"active_account": "user-a@example.com", "accounts": ["user-a@example.com", "user-b@example.com"]},
                ]
                busy_tasks = {
                    "has_active_task": True,
                    "has_stop_button": True,
                    "active_conversations": [
                        {"conversation_id": "c_busy1", "description": "Refactoring auth，进行中", "selected": True}
                    ],
                    "total_visible_conversations": 3,
                }

                with mock.patch.object(cua, "find_gemini_window", return_value=(111, 222, {"on_current_space": True})), \
                     mock.patch("gemini_app_delegate.cli._discover_accounts_unlocked", side_effect=disc_sequence), \
                     mock.patch("gemini_app_delegate.cli._inspect_active_tasks_unlocked", return_value=busy_tasks):
                    with self.assertRaises(gad.DelegateError) as ctx:
                        gad._switch_account_unlocked(cua, "user-b@example.com", force=False)

                self.assertEqual(ctx.exception.code, "ACCOUNT_SWITCH_BLOCKED_BY_ACTIVE_TASK")
                self.assertEqual(
                    ctx.exception.details["active_conversations"][0]["conversation_id"],
                    "c_busy1",
                )

                # With force=True (or when idle), switch proceeds, re-discovers new PID after restart, and verifies active email!
                class FakeSwitchNative:
                    def __enter__(self):
                        return self
                    def __exit__(self, *args):
                        pass
                    def trigger_account_switch(self, want):
                        return {"already_active": False, "previous_account": "user-a@example.com"}

                with mock.patch.object(
                    cua,
                    "find_gemini_window",
                    side_effect=[(111, 222, {"on_current_space": True}), (333, 444, {"on_current_space": True})],
                ), mock.patch(
                    "gemini_app_delegate.cli._discover_accounts_unlocked",
                    side_effect=[
                        {"active_account": "user-a@example.com", "accounts": ["user-a@example.com", "user-b@example.com"]},
                        {"active_account": "user-b@example.com", "accounts": ["user-a@example.com", "user-b@example.com"]},
                    ],
                ), mock.patch(
                    "gemini_app_delegate.cli._inspect_active_tasks_unlocked", return_value=busy_tasks
                ), mock.patch(
                    "gemini_app_delegate.cli._can_use_native_ax", return_value=True
                ), mock.patch(
                    "gemini_app_delegate.cli._make_native_session", return_value=FakeSwitchNative()
                ), mock.patch(
                    "gemini_app_delegate.native_ax.confirm_switch_dialog_if_present", return_value=True
                ), mock.patch(
                    "gemini_app_delegate.native_ax.is_account_switch_loading_native", return_value=False
                ), mock.patch("gemini_app_delegate.cli.time.sleep"):
                    new_pid, new_wid, _, summary = gad._switch_account_unlocked(
                        cua, "user-b@example.com", force=True
                    )

                self.assertEqual(new_pid, 333)
                self.assertEqual(new_wid, 444)
                self.assertTrue(summary["switched"])
                self.assertEqual(summary["active_account"], "user-b@example.com")
            finally:
                gad.CACHE_DIR, gad.ACCOUNTS_STATE_FILE, gad.LOCK_FILE = orig_cache, orig_state, orig_lock

    def test_per_account_folders_cache_isolation_and_legacy_backwards_compatibility(self):
        with tempfile.TemporaryDirectory() as td:
            orig_cache, orig_fc, orig_st = gad.CACHE_DIR, gad.FOLDERS_CACHE_FILE, gad.ACCOUNTS_STATE_FILE
            try:
                gad.CACHE_DIR = Path(td)
                gad.FOLDERS_CACHE_FILE = Path(td) / "folders_cache.json"
                gad.ACCOUNTS_STATE_FILE = Path(td) / "accounts_state.json"

                # 1. Legacy v0.1.0/v0.2.0 flat cache format works seamlessly
                legacy_folders = [{"name": "legacy-dev", "path": "~/dev", "resolved_path": "/tmp/dev"}]
                gad.FOLDERS_CACHE_FILE.write_text(
                    json.dumps({"updated_at": time.time(), "folders": legacy_folders}),
                    encoding="utf-8",
                )
                self.assertEqual(gad._read_cached_folders(), legacy_folders)
                self.assertEqual(gad._read_cached_folders(account="user-a@example.com"), legacy_folders)

                # 2. Writing per-account caches isolates user-a and user-b cleanly
                folders_a = [{"name": "proj-a", "path": "~/dev/proj-a", "resolved_path": "/tmp/proj-a"}]
                folders_b = [{"name": "proj-b", "path": "~/Downloads", "resolved_path": "/tmp/Downloads"}]
                gad._write_cached_folders(folders_a, account="user-a@example.com")
                gad._write_cached_folders(folders_b, account="user-b@example.com")

                self.assertEqual(gad._read_cached_folders(account="user-a@example.com"), folders_a)
                self.assertEqual(gad._read_cached_folders(account="user-b@example.com"), folders_b)
                # Unknown account C does not leak B's folders once by_account is populated
                self.assertEqual(gad._read_cached_folders(account="user-c@example.com"), [])
            finally:
                gad.CACHE_DIR, gad.FOLDERS_CACHE_FILE, gad.ACCOUNTS_STATE_FILE = orig_cache, orig_fc, orig_st

    def test_dispatch_auto_failover_when_primary_account_hits_model_quota_exhausted(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache = gad.CACHE_DIR
            orig_jobs = gad.JOBS_DIR
            orig_lock = gad.LOCK_FILE
            orig_state = gad.ACCOUNTS_STATE_FILE
            orig_cfg = gad.ACCOUNTS_CONFIG_FILE
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.JOBS_DIR = gad.CACHE_DIR / "jobs"
                gad.LOCK_FILE = gad.CACHE_DIR / "dispatch.lock"
                gad.ACCOUNTS_STATE_FILE = gad.CACHE_DIR / "accounts_state.json"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"

                now_ts = time.time()
                gad.save_accounts_state(
                    {
                        "active_account": "ultra-user@example.com",
                        "known_accounts": ["ultra-user@example.com", "pro-user@example.com"],
                        "accounts": {
                            "ultra-user@example.com": {
                                "email": "ultra-user@example.com",
                                "tier": "ultra",
                                "tier_source": "vision_ocr",
                                "quota": {
                                    "current_used_pct": 50,
                                    "weekly_used_pct": 60,
                                    "credits_remaining": 0,
                                    "fetched_at": now_ts,
                                },
                            },
                            "pro-user@example.com": {
                                "email": "pro-user@example.com",
                                "tier": "pro",
                                "tier_source": "vision_ocr",
                                "quota": {
                                    "current_used_pct": 20,
                                    "weekly_used_pct": 30,
                                    "credits_remaining": 0,
                                    "fetched_at": now_ts,
                                },
                            },
                        },
                    }
                )

                attempted_accounts = []

                def fake_single_dispatch(cua_arg, pid, wid, win_info, **kwargs):
                    acct = kwargs["active_account"]
                    attempted_accounts.append(acct)
                    if acct == "ultra-user@example.com":
                        raise gad.DelegateError(
                            "Carbon limit reached in popover",
                            code="MODEL_QUOTA_EXHAUSTED",
                            details={"model": "carbon"},
                        )
                    return {
                        "backend": "native_ax",
                        "mounted_folders": [],
                        "model_selection_info": {"selected_model": "carbon", "thinking_level": "high"},
                        "window_title": "Gemini",
                        "started": True,
                        "conversation_id": "c_failover_ok",
                        "active_account": acct,
                    }

                with mock.patch.object(cua, "find_gemini_window", return_value=(101, 202, {"on_current_space": True})), \
                     mock.patch(
                         "gemini_app_delegate.cli._discover_accounts_unlocked",
                         return_value={
                             "active_account": "ultra-user@example.com",
                             "accounts": ["ultra-user@example.com", "pro-user@example.com"],
                         },
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._inspect_active_tasks_unlocked",
                         return_value={"has_active_task": False, "has_stop_button": False, "active_conversations": []},
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._switch_account_unlocked",
                         return_value=(
                             303,
                             404,
                             {"on_current_space": True},
                             {
                                 "switched": True,
                                 "active_account": "pro-user@example.com",
                                 "accounts": ["ultra-user@example.com", "pro-user@example.com"],
                             },
                         ),
                     ) as m_switch, \
                     mock.patch(
                         "gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked",
                         side_effect=fake_single_dispatch,
                     ):
                    meta = gad.dispatch_task(
                        cua,
                        prompt="Analyze kernel memory ordering",
                        workdir=td_path,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="codex",
                        mode="ask",
                        model="carbon",
                        thinking="high",
                        account="auto",
                    )

                self.assertEqual(attempted_accounts, ["ultra-user@example.com", "pro-user@example.com"])
                m_switch.assert_called_once()
                self.assertEqual(meta["account"], "pro-user@example.com")
                self.assertEqual(meta["account_tier"], "pro")
                self.assertEqual(meta["conversation_id"], "c_failover_ok")
                self.assertEqual(len(meta["failover_history"]), 1)
                self.assertEqual(meta["failover_history"][0]["account"], "ultra-user@example.com")
                self.assertEqual(meta["failover_history"][0]["code"], "MODEL_QUOTA_EXHAUSTED")

                # Verify ultra-user was placed into cooldown in accounts_state.json
                saved_st = gad.load_accounts_state()
                self.assertGreater(
                    saved_st["accounts"]["ultra-user@example.com"]["cooldown_until"],
                    now_ts,
                )
            finally:
                gad.CACHE_DIR = orig_cache
                gad.JOBS_DIR = orig_jobs
                gad.LOCK_FILE = orig_lock
                gad.ACCOUNTS_STATE_FILE = orig_state
                gad.ACCOUNTS_CONFIG_FILE = orig_cfg


class TestDeepResearchMenuAndInlineContext(unittest.TestCase):
    def test_deep_research_menu_finder_and_composer_verification(self):
        menu_elements = [
            {"role": "AXMenu", "element_token": "s1:10"},
            {"role": "AXMenuItem", "title": "文件", "enabled": True, "element_token": "s1:11"},
            {"role": "AXMenuItem", "title": "更多工具", "enabled": True, "element_token": "s1:12"},
            {"role": "AXMenu", "element_token": "s1:13"},
            {"role": "AXMenuItem", "id": "didSelect", "title": "Deep Research", "enabled": True, "element_token": "s1:14"},
            {"role": "AXMenuItem", "id": "didSelect", "title": "学习辅导", "enabled": True, "element_token": "s1:15"},
        ]
        found = gad.find_deep_research_menu_item(menu_elements)
        self.assertIsNotNone(found)
        self.assertEqual(found["element_token"], "s1:14")

        els_zh_placeholder = [{"role": "AXTextArea", "description": "你想研究什么？", "element_token": "s2:1"}]
        els_en_placeholder = [{"role": "AXTextArea", "description": "What do you want to research?", "element_token": "s2:2"}]
        els_remove_chip = [
            {"role": "AXButton", "description": "移除工具", "element_token": "s2:3"},
            {"role": "AXTextArea", "description": "问问 Gemini", "element_token": "s2:4"},
        ]
        els_plain_ask = [{"role": "AXTextArea", "description": "问问 Gemini", "element_token": "s2:5"}]

        self.assertTrue(gad.is_cua_deep_research_active(els_zh_placeholder))
        self.assertTrue(gad.is_cua_deep_research_active(els_en_placeholder))
        self.assertTrue(gad.is_cua_deep_research_active(els_remove_chip))
        self.assertFalse(gad.is_cua_deep_research_active(els_plain_ask))

    def test_context_file_inlining_truncation_and_missing_error(self):
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            f1 = wd / "spec.md"
            f2 = wd / "big.txt"
            f1.write_text("Spec summary line", encoding="utf-8")
            f2.write_text("A" * 500, encoding="utf-8")

            prompt, info = gad.build_inline_prompt_with_context(
                "Compare against spec",
                [str(f1), str(f2)],
                workdir=wd,
                budget_chars=120,
                lang="en",
            )
            self.assertIn("### Context File: `spec.md`", prompt)
            self.assertIn("Spec summary line", prompt)
            self.assertIn("### Context File: `big.txt`", prompt)
            self.assertIn("TRUNCATED", prompt)
            self.assertTrue(info["truncated"])
            self.assertLessEqual(info["context_chars"], 120)

            with self.assertRaises(gad.DelegateError) as ctx:
                gad.build_inline_prompt_with_context("Hello", [str(wd / "missing.md")], workdir=wd)
            self.assertEqual(ctx.exception.code, "CONTEXT_FILE_NOT_FOUND")


class TestDeepResearchLifecycleAndPasteboardPreservation(unittest.TestCase):
    def test_pasteboard_guard_snapshots_and_restores_all_items_losslessly(self):
        class FakePasteboard:
            def __init__(self):
                self._cc = 7
                self._items = [
                    [
                        ("public.utf8-plain-text", b"user secret clipboard"),
                        ("public.png", b"\x89PNG\r\n\x1a\nBINARYIMAGE"),
                    ]
                ]
                self._current_text = "user secret clipboard"
                self.restored_payload = None

            def change_count(self):
                return self._cc

            def snapshot(self):
                return self._cc, [list(it) for it in self._items]

            def simulate_copy_click(self, new_markdown: str):
                self._cc += 1
                self._current_text = new_markdown
                self._items = [[("public.utf8-plain-text", new_markdown.encode("utf-8"))]]

            def read_utf8(self):
                return self._current_text

            def restore(self, saved):
                self._cc += 1
                self._items = saved
                self.restored_payload = saved
                for uti, raw in saved[0]:
                    if uti == "public.utf8-plain-text":
                        self._current_text = raw.decode("utf-8")

        fake_pb = FakePasteboard()
        with native_ax.PasteboardGuard(pb=fake_pb) as guard:
            prev = guard.current_change_count()
            fake_pb.simulate_copy_click("# Deep Research Final Report\n\nSection 1...")
            captured = guard.wait_and_read_after(prev, timeout_sec=0.5)

        self.assertEqual(captured, "# Deep Research Final Report\n\nSection 1...")
        self.assertEqual(fake_pb.read_utf8(), "user secret clipboard")
        self.assertIsNotNone(fake_pb.restored_payload)
        self.assertEqual(
            fake_pb.restored_payload[0][1],
            ("public.png", b"\x89PNG\r\n\x1a\nBINARYIMAGE"),
        )

    def test_deep_research_two_stage_state_machine_lazy_cid_capture_and_result_extraction(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache, orig_jobs, orig_lock = gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE
            try:
                gad.CACHE_DIR = td_path
                gad.JOBS_DIR = td_path / "jobs"
                gad.LOCK_FILE = td_path / "dispatch.lock"

                job_id = "gem-20261227-000001-drtest"
                res_file = td_path / "result.md"
                task_file = td_path / "task.md"
                task_file.write_text("# Audit", encoding="utf-8")

                # Start with conversation_id=None to verify v0.3.0 lazy conversation_id persistence!
                meta_manual = {
                    "job_id": job_id,
                    "mode": "deep-research",
                    "status": "awaiting_plan",
                    "caller": "codex",
                    "created_ts": time.time(),
                    "workdir": str(td_path),
                    "task_file": str(task_file),
                    "result_file": str(res_file),
                    "conversation_id": None,
                    "auto_confirm": False,
                    "plan_confirmed": False,
                }
                gad.save_job(meta_manual)

                with mock.patch(
                    "gemini_app_delegate.cli._sync_single_ui_step",
                    return_value={
                        "action": "awaiting_confirmation",
                        "status": "awaiting_plan_confirmation",
                        "ui_hint": "Research Plan ready",
                        "captured_conversation_id": "c_lazy_captured_777",
                    },
                ):
                    st_manual = gad.inspect_job_status(job_id)
                self.assertEqual(st_manual["status"], "awaiting_plan_confirmation")
                self.assertFalse(st_manual["plan_confirmed"])
                self.assertEqual(st_manual["conversation_id"], "c_lazy_captured_777")
                self.assertEqual(gad.load_job(job_id)["conversation_id"], "c_lazy_captured_777")

                meta_auto = dict(meta_manual, auto_confirm=True, status="awaiting_plan", conversation_id="c_dr123")
                gad.save_job(meta_auto)

                step_sequence = [
                    {"action": "confirmed_plan", "status": "researching", "ui_hint": "Start research clicked"},
                    {
                        "action": "generating",
                        "is_generating": True,
                        "progress_phase": "正在研究网站…",
                        "ui_hint": "正在研究网站…",
                    },
                    {
                        "action": "extracted",
                        "markdown": "# Deep Research Synthesis\n\nVerified findings with citations.",
                        "extracted_via": "canvas_copy_button",
                    },
                ]
                with mock.patch("gemini_app_delegate.cli._sync_single_ui_step", side_effect=step_sequence):
                    s1 = gad.inspect_job_status(job_id)
                    self.assertEqual(s1["status"], "researching")
                    self.assertTrue(s1["plan_confirmed"])

                    s2 = gad.inspect_job_status(job_id)
                    self.assertEqual(s2["status"], "researching")
                    self.assertEqual(s2["ui_hint"], "正在研究网站…")

                    s3 = gad.inspect_job_status(job_id)
                    self.assertEqual(s3["status"], "completed")
                    self.assertTrue(s3["sentinel_found"])
                    self.assertEqual(s3["extracted_via"], "canvas_copy_button")

                disk_raw = res_file.read_text(encoding="utf-8")
                self.assertTrue(gad.has_sentinel(disk_raw, job_id))
                read_out = gad.read_job_result(job_id)
                self.assertEqual(
                    read_out["content"],
                    "# Deep Research Synthesis\n\nVerified findings with citations.\n",
                )
                self.assertNotIn("GEMINI_DELEGATE_DONE", read_out["content"])
            finally:
                gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE = orig_cache, orig_jobs, orig_lock

    def test_task_mode_inspect_job_status_remains_lock_free(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache, orig_jobs, orig_lock = gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE
            try:
                gad.CACHE_DIR = td_path
                gad.JOBS_DIR = td_path / "jobs"
                gad.LOCK_FILE = td_path / "dispatch.lock"

                jid = "gem-20261227-000002-task"
                res_file = td_path / "result.md"
                res_file.write_text(f"# Done\n\n{gad.make_sentinel(jid)}\n", encoding="utf-8")
                gad.save_job(
                    {
                        "job_id": jid,
                        "mode": "task",
                        "status": "running",
                        "created_ts": time.time(),
                        "workdir": str(td_path),
                        "task_file": str(td_path / "task.md"),
                        "result_file": str(res_file),
                    }
                )
                with mock.patch("gemini_app_delegate.cli._sync_single_ui_step") as m_sync:
                    info = gad.inspect_job_status(jid, check_ui=False)
                m_sync.assert_not_called()
                self.assertEqual(info["status"], "completed")
                self.assertTrue(info["sentinel_found"])
            finally:
                gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE = orig_cache, orig_jobs, orig_lock


class TestMcpProtocolAndRepoHygiene(unittest.TestCase):
    def test_mcp_initialize_and_tools_list_includes_v0_3_0_accounts_and_schema(self):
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
        self.assertEqual(lines[0]["result"]["serverInfo"]["version"], "0.4.0")

        tools_by_name = {t["name"]: t for t in lines[1]["result"]["tools"]}
        expected_tools = {
            "gemini_app_folders",
            "gemini_app_add_folder",
            "gemini_app_models",
            "gemini_app_accounts",
            "gemini_app_display",
            "gemini_app_switch_account",
            "gemini_app_delegate",
            "gemini_app_status",
            "gemini_app_wait",
            "gemini_app_respond",
            "gemini_app_read_result",
            "gemini_app_jobs",
            "gemini_app_doctor",
        }
        self.assertEqual(set(tools_by_name.keys()), expected_tools)

        resp_schema = tools_by_name["gemini_app_respond"]["inputSchema"]
        self.assertEqual(resp_schema["required"], ["job_id"])
        self.assertIn("continue", resp_schema["properties"]["action"]["enum"])
        self.assertIn("stop", resp_schema["properties"]["action"]["enum"])

        add_folder_schema = tools_by_name["gemini_app_add_folder"]["inputSchema"]
        self.assertEqual(add_folder_schema["required"], ["path"])
        self.assertEqual(add_folder_schema["properties"]["allow_home"]["default"], False)

        acct_props = tools_by_name["gemini_app_accounts"]["inputSchema"]["properties"]
        self.assertEqual(
            acct_props["action"]["enum"],
            ["list", "quota", "scan", "init", "set_tier", "config"],
        )
        self.assertEqual(acct_props["virtual_display_mode"]["enum"], ["off", "auto", "persistent"])

        disp_props = tools_by_name["gemini_app_display"]["inputSchema"]["properties"]
        self.assertEqual(disp_props["action"]["enum"], ["status", "on", "off"])
        self.assertEqual(disp_props["action"]["default"], "status")
        self.assertEqual(disp_props["width"]["default"], 1440)
        self.assertEqual(disp_props["height"]["default"], 900)

        sw_schema = tools_by_name["gemini_app_switch_account"]["inputSchema"]
        self.assertEqual(sw_schema["required"], ["email"])
        self.assertEqual(sw_schema["properties"]["force"]["default"], False)

        delegate_props = tools_by_name["gemini_app_delegate"]["inputSchema"]["properties"]
        self.assertEqual(delegate_props["mode"]["enum"], ["task", "ask", "deep-research"])
        self.assertEqual(delegate_props["mode"]["default"], "task")
        self.assertIn("model", delegate_props)
        self.assertEqual(delegate_props["thinking"]["enum"], ["low", "medium", "high"])
        self.assertIn("account", delegate_props)
        self.assertEqual(delegate_props["quota_threshold"]["default"], 95)
        self.assertEqual(delegate_props["force_switch"]["default"], False)
        self.assertEqual(delegate_props["failover"]["default"], True)
        self.assertEqual(delegate_props["auto_authorize_folder"]["default"], False)
        self.assertEqual(delegate_props["auto_confirm"]["default"], True)
        self.assertEqual(delegate_props["plan_confirm_timeout"]["default"], 45)
        self.assertEqual(delegate_props["virtual_display"]["enum"], ["off", "auto", "persistent"])

    def test_no_hardcoded_personal_paths_in_repo(self):
        user_path_re = re.compile(r"/Users/[a-zA-Z0-9._-]+/")
        email_re = re.compile(
            r"[a-zA-Z0-9._%+-]+@(?!users\.noreply\.github\.com|example\.com)[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"
        )
        skip_dir_names = {".git", "__pycache__", ".gemini-handoff", ".venv", "venv", "build", "dist"}

        candidate_files = []
        git_proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if git_proc.returncode == 0 and git_proc.stdout.strip():
            for rel in git_proc.stdout.splitlines():
                if rel.strip():
                    candidate_files.append((REPO_ROOT / rel.strip()).resolve())
        else:
            candidate_files = [p.resolve() for p in REPO_ROOT.rglob("*") if p.is_file()]

        checked_count = 0
        for path in candidate_files:
            if not path.is_file():
                continue
            rel_parts = path.relative_to(REPO_ROOT).parts
            if any(part in skip_dir_names or part.endswith(".egg-info") for part in rel_parts):
                continue
            if path == Path(__file__).resolve():
                continue
            checked_count += 1
            text = path.read_text(encoding="utf-8", errors="ignore")
            self.assertIsNone(user_path_re.search(text), f"Hardcoded macOS user path found in {path}")
            self.assertIsNone(email_re.search(text), f"Personal email found in {path}")

        self.assertGreaterEqual(checked_count, 6)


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
        self.assertEqual(gad._map_native_runtime_error(RuntimeError("ASK_MODE_BTN_MISSING")).code, "ASK_MODE_BTN_MISSING")
        self.assertEqual(gad._map_native_runtime_error(RuntimeError("DEEP_RESEARCH_TOOL_MISSING")).code, "DEEP_RESEARCH_TOOL_MISSING")
        self.assertEqual(gad._map_native_runtime_error(RuntimeError("THINKING_LEVEL_UNSUPPORTED")).code, "THINKING_LEVEL_UNSUPPORTED")
        self.assertEqual(gad._map_native_runtime_error(RuntimeError("FOLDER_MOUNT_UNVERIFIED:~/dev")).code, "FOLDER_MOUNT_UNVERIFIED")
        self.assertEqual(gad._map_native_runtime_error(RuntimeError("EXTRA_FOLDER_MISSING:~/Downloads")).code, "EXTRA_FOLDER_MISSING")
        self.assertEqual(
            gad._map_native_runtime_error(RuntimeError("MODEL_QUOTA_EXHAUSTED:neon:limit")).code,
            "MODEL_QUOTA_EXHAUSTED",
        )

    def test_read_authorized_folders_falls_back_when_native_ax_unavailable(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            orig_cache, orig_lock, orig_folders, orig_state = (
                gad.CACHE_DIR,
                gad.LOCK_FILE,
                gad.FOLDERS_CACHE_FILE,
                gad.ACCOUNTS_STATE_FILE,
            )
            try:
                gad.CACHE_DIR = Path(td)
                gad.LOCK_FILE = Path(td) / "dispatch.lock"
                gad.FOLDERS_CACHE_FILE = Path(td) / "folders_cache.json"
                gad.ACCOUNTS_STATE_FILE = Path(td) / "accounts_state.json"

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
                gad.CACHE_DIR, gad.LOCK_FILE, gad.FOLDERS_CACHE_FILE, gad.ACCOUNTS_STATE_FILE = (
                    orig_cache,
                    orig_lock,
                    orig_folders,
                    orig_state,
                )

    def test_dispatch_ask_mode_skips_connected_folder_mount_and_records_conversation_id(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache, orig_jobs, orig_lock, orig_state, orig_cfg = (
                gad.CACHE_DIR,
                gad.JOBS_DIR,
                gad.LOCK_FILE,
                gad.ACCOUNTS_STATE_FILE,
                gad.ACCOUNTS_CONFIG_FILE,
            )
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.JOBS_DIR = gad.CACHE_DIR / "jobs"
                gad.LOCK_FILE = gad.CACHE_DIR / "dispatch.lock"
                gad.ACCOUNTS_STATE_FILE = gad.CACHE_DIR / "accounts_state.json"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"

                ctx_file = td_path / "notes.md"
                ctx_file.write_text("Key constraint: zero third-party deps.", encoding="utf-8")

                class FakeNativeAskSession:
                    def __init__(self):
                        self.mount_called = False
                        self.selected_args = None
                        self.submitted_prompt = None
                        self.capture_timeout = None

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        pass

                    def _find_account_menu_button(self):
                        return None

                    def ensure_sidebar_open(self):
                        return True

                    def list_sidebar_conversations(self):
                        return [{"conversation_id": "c_old001", "selected": False, "in_progress": False}]

                    def prepare_new_view(self, mode="task"):
                        self.prepared_mode = mode
                        return False

                    def check_composer_quota_banner(self):
                        return None

                    def mount_folders(self, *args):
                        self.mount_called = True
                        return [], []

                    def select_model(self, model, thinking=None, **kwargs):
                        self.selected_args = (model, thinking)
                        return {"selected_model": "neon", "thinking_level": "high", "selector_description": "Neon 高"}

                    def insert_prompt_and_submit(self, prompt):
                        self.submitted_prompt = prompt
                        return ("Gemini", True)

                    def capture_new_conversation_id(self, before_ids, timeout_sec=5.0):
                        self.before_ids = list(before_ids)
                        self.capture_timeout = timeout_sec
                        return ("c_new999", False)

                    def dismiss_open_popover_if_any(self):
                        return False

                    def dismiss_open_menu_if_any(self):
                        return False

                    def restore_sidebar(self, we_opened):
                        self.restored_sidebar = we_opened

                fake_nax = FakeNativeAskSession()
                with mock.patch.object(cua, "find_gemini_window", return_value=(123, 456, {"on_current_space": True})), \
                     mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True), \
                     mock.patch("gemini_app_delegate.cli._make_native_session", return_value=fake_nax):
                    meta = gad.dispatch_task(
                        cua,
                        prompt="Review constraints and suggest edge cases",
                        workdir=td_path,
                        extra_folders=[],
                        context_files=[str(ctx_file)],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="claude-code",
                        mode="ask",
                        model="neon",
                        thinking="high",
                    )

                self.assertFalse(fake_nax.mount_called)
                self.assertEqual(fake_nax.prepared_mode, "ask")
                self.assertEqual(fake_nax.selected_args, ("neon", "high"))
                self.assertEqual(fake_nax.before_ids, ["c_old001"])
                self.assertEqual(fake_nax.capture_timeout, 5.0)
                self.assertIn("zero third-party deps", fake_nax.submitted_prompt)
                self.assertEqual(meta["mode"], "ask")
                self.assertEqual(meta["model"], "neon")
                self.assertEqual(meta["thinking"], "high")
                self.assertEqual(meta["conversation_id"], "c_new999")
                self.assertEqual(meta["mounted_folders"], [])
            finally:
                (
                    gad.CACHE_DIR,
                    gad.JOBS_DIR,
                    gad.LOCK_FILE,
                    gad.ACCOUNTS_STATE_FILE,
                    gad.ACCOUNTS_CONFIG_FILE,
                ) = (orig_cache, orig_jobs, orig_lock, orig_state, orig_cfg)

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
            fake_ax.front_pid = 99
            fake_ax.windows = [(4, 99), (1, 10), (2, 20), (3, 30)]
            self.assertTrue(guard.restore(only_if_gemini_raised=False))

        self.assertEqual(
            actions,
            [("AXRaise", 3001), ("AXRaise", 2001), ("ACTIVATE", 10), ("AXRaise", 1001)],
        )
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

        ax1 = FakeAX(front_pid=99, windows=[(4, 99), (1, 10)])
        with native_ax._FocusGuard(ax1, gemini_pid=99) as g1:
            self.assertEqual(g1.prior_front_pid, -1)
            self.assertFalse(g1.restore())
        self.assertEqual(actions, [])

        ax2 = FakeAX(front_pid=10, windows=[(1, 10), (4, 99)])
        with native_ax._FocusGuard(ax2, gemini_pid=99) as g2:
            ax2.front_pid = 55
            ax2.windows = [(5, 55), (1, 10), (4, 99)]
            self.assertFalse(g2.restore(only_if_gemini_raised=False))
        self.assertEqual(actions, [])


class TestPopoverAndCuaAutomationIdRegressions(unittest.TestCase):
    def test_cua_automation_id_and_depth_bounded_popover_extraction(self):
        elements = [
            {"role": "AXButton", "depth": 2, "label": "Carbon，选择模型", "element_token": "s2:178"},
            {"role": "AXPopover", "depth": 3, "element_token": "s2:180"},
            {"role": "AXButton", "depth": 4, "description": "日常帮助、Helium", "element_token": "s2:181"},
            {"role": "AXButton", "depth": 4, "description": "更深入的分析、Neon", "element_token": "s2:182"},
            {"role": "AXButton", "depth": 4, "description": "代码和复杂工作、Carbon", "selected": True, "element_token": "s2:183"},
            {"role": "AXButton", "depth": 4, "description": "思考等级", "value": "高", "element_token": "s2:184"},
            {"role": "AXPopover", "depth": 5, "element_token": "s2:185"},
            {"role": "AXButton", "depth": 6, "description": "低、快速、高效", "element_token": "s2:186"},
            # Sibling composer controls outside the popover (depth <= 3) must NOT bleed in
            {"role": "AXButton", "depth": 2, "automation_id": "mic_button", "description": "使用麦克风 (⌘D)", "element_token": "s2:187"},
            {"role": "AXButton", "depth": 2, "automation_id": "chat-input-mode-ask", "description": "对话", "element_token": "s2:188"},
        ]
        msel = gad.find_model_selector_button(elements)
        self.assertIsNotNone(msel)
        self.assertEqual(msel["element_token"], "s2:178")
        ask_btn = gad.find_element(elements, roles=("AXButton",), ids=gad.ASK_MODE_IDS)
        self.assertIsNotNone(ask_btn)
        self.assertEqual(ask_btn["element_token"], "s2:188")

        btns = gad.extract_cua_popover_buttons(elements)
        labels = [b["label"] for b in btns]
        self.assertEqual(labels, ["低、快速、高效"])

        top_only = [el for el in elements if el["element_token"] not in ("s2:185", "s2:186")]
        top_btns = gad.extract_cua_popover_buttons(top_only)
        self.assertEqual(
            [b["label"] for b in top_btns],
            ["日常帮助、Helium", "更深入的分析、Neon", "代码和复杂工作、Carbon", "思考等级"],
        )

    def test_native_collect_direct_popover_buttons_enters_popover_root(self):
        tree = {
            1: ("AXPopover", "", "", "", False, True, [2]),
            2: ("AXGroup", "", "", "", False, True, [3, 4, 5]),
            3: ("AXButton", "更深入的分析、Neon", "", "", False, True, []),
            4: ("AXButton", "代码和复杂工作、Carbon", "", "", True, True, []),
            5: ("AXButton", "思考等级", "", "高", False, True, [6]),
            6: ("AXPopover", "", "", "", False, True, [7]),
            7: ("AXButton", "低、快速、高效", "", "", False, True, []),
        }

        class FakeAX:
            def attr_str(self, el, name):
                role, desc, title, val, _, _, _ = tree[el]
                return {"AXRole": role, "AXDescription": desc, "AXTitle": title, "AXValue": val}.get(name, "")

            def attr_bool(self, el, name):
                _, _, _, _, sel, en, _ = tree[el]
                return {"AXSelected": sel, "AXEnabled": en}.get(name)

            def attr_children(self, el, name="AXChildren"):
                return list(tree[el][6])

            def retain(self, el):
                pass

            def release(self, el):
                pass

        sess = gad._make_native_session(123)
        sess._ax = FakeAX()
        recs = sess._collect_direct_popover_buttons(1)
        self.assertEqual([r["label"] for r in recs], ["更深入的分析、Neon", "代码和复杂工作、Carbon", "思考等级"])


class TestIdleUnknownAccountAutoProbe(unittest.TestCase):
    def test_auto_account_probes_unknown_accounts_when_idle_on_non_ultra_and_stops_on_first_ultra(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache, orig_lock = gad.CACHE_DIR, gad.LOCK_FILE
            orig_jobs, orig_state, orig_cfg = gad.JOBS_DIR, gad.ACCOUNTS_STATE_FILE, gad.ACCOUNTS_CONFIG_FILE
            orig_folders = gad.FOLDERS_CACHE_FILE
            try:
                gad.CACHE_DIR = td_path
                gad.LOCK_FILE = td_path / "dispatch.lock"
                gad.JOBS_DIR = td_path / "jobs"
                gad.ACCOUNTS_STATE_FILE = td_path / "accounts_state.json"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "accounts_config.json"
                gad.FOLDERS_CACHE_FILE = td_path / "folders_cache.json"

                # Start idle on a Pro account while two sibling accounts are unscanned ("unknown"):
                # user-b is a healthy Ultra, user-c is Pro (should NOT even be probed due to early-stop!)
                gad.update_accounts_state_observation(
                    active_account="pro-a@example.com",
                    discovered_accounts=["pro-a@example.com", "ultra-b@example.com", "pro-c@example.com"],
                    tier="pro",
                    tier_source="vision_ocr",
                )

                switched_to = []

                def fake_switch(_cua, target_email, *, force=False):
                    switched_to.append(target_email)
                    return 200, 300, {"on_current_space": True}, {"active_account": target_email}

                def fake_quota(_cua, _pid, _wid, _win, *, force_refresh=False):
                    return {"current_used_pct": 20, "weekly_used_pct": 15, "credits_remaining": 0, "fetched_at": time.time()}

                def fake_tier(_cua, _pid, _wid, _win, *, active_email=None, **kw):
                    if active_email == "ultra-b@example.com":
                        return "ultra", "vision_ocr", []
                    return "pro", "vision_ocr", []

                dispatched_on = []

                def fake_attempt(_cua, _pid, _wid, _win, **kw):
                    dispatched_on.append(kw.get("active_account"))
                    return {
                        "backend": "native_ax",
                        "mounted_folders": [],
                        "window_title": "Gemini",
                        "started": True,
                        "conversation_id": "c_auto_ultra",
                        "model_selection_info": {"selected_model": "neon"},
                        "active_account": kw.get("active_account"),
                    }

                with mock.patch.object(cua, "find_gemini_window", return_value=(100, 200, {"on_current_space": True})), \
                     mock.patch.object(cua, "end_session"), \
                     mock.patch("gemini_app_delegate.cli._discover_accounts_unlocked", return_value={"active_account": "pro-a@example.com", "accounts": ["pro-a@example.com", "ultra-b@example.com", "pro-c@example.com"]}), \
                     mock.patch("gemini_app_delegate.cli._inspect_active_tasks_unlocked", return_value={"has_active_task": False, "has_stop_button": False, "active_conversations": []}), \
                     mock.patch("gemini_app_delegate.cli._switch_account_unlocked", side_effect=fake_switch), \
                     mock.patch("gemini_app_delegate.cli._read_usage_limits_unlocked", side_effect=fake_quota), \
                     mock.patch("gemini_app_delegate.cli._detect_active_account_tier_unlocked", side_effect=fake_tier), \
                     mock.patch("gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked", side_effect=fake_attempt):
                    meta = gad.dispatch_task(
                        cua,
                        prompt="Hello",
                        workdir=td_path,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="test",
                        mode="ask",
                        account="auto",
                    )

                self.assertEqual(switched_to, ["ultra-b@example.com"])
                self.assertEqual(dispatched_on, ["ultra-b@example.com"])
                self.assertEqual(meta["account"], "ultra-b@example.com")
                self.assertEqual(meta["account_tier"], "ultra")
            finally:
                gad.CACHE_DIR, gad.LOCK_FILE = orig_cache, orig_lock
                gad.JOBS_DIR, gad.ACCOUNTS_STATE_FILE, gad.ACCOUNTS_CONFIG_FILE = orig_jobs, orig_state, orig_cfg
                gad.FOLDERS_CACHE_FILE = orig_folders

    def test_auto_account_skips_idle_probe_when_already_on_ultra_or_active_tasks_running(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_state, orig_cfg = gad.ACCOUNTS_STATE_FILE, gad.ACCOUNTS_CONFIG_FILE
            try:
                gad.ACCOUNTS_STATE_FILE = td_path / "accounts_state.json"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "accounts_config.json"
                state = gad.update_accounts_state_observation(
                    active_account="ultra-a@example.com",
                    discovered_accounts=["ultra-a@example.com", "unknown-b@example.com"],
                    tier="ultra",
                    tier_source="vision_ocr",
                )
                with mock.patch("gemini_app_delegate.cli._switch_account_unlocked") as m_sw:
                    pid, wid, win, email, _ = gad._probe_unknown_accounts_when_idle_unlocked(
                        cua,
                        100,
                        200,
                        {"on_current_space": True},
                        cur_active="ultra-a@example.com",
                        signed_in=["ultra-a@example.com", "unknown-b@example.com"],
                        state=state,
                        config=gad._default_accounts_config(),
                        quota_threshold=95,
                    )
                m_sw.assert_not_called()
                self.assertEqual(email, "ultra-a@example.com")
            finally:
                gad.ACCOUNTS_STATE_FILE, gad.ACCOUNTS_CONFIG_FILE = orig_state, orig_cfg


class TestWave3FoldersAddConcurrencyAndWorkdirRouting(unittest.TestCase):
    def test_cli_folders_add_accounts_init_and_path_validation_guardrails(self):
        parser = gad.build_parser()

        # Backwards-compatible `folders --workdir ... --refresh --json`
        f_list = parser.parse_args(["folders", "--workdir", "~/dev/app", "--refresh", "--json"])
        self.assertEqual(f_list.folders_action, "list")
        self.assertIsNone(f_list.folder_path)
        self.assertEqual(f_list.workdir, "~/dev/app")
        self.assertTrue(f_list.refresh)
        self.assertTrue(f_list.json)

        # New `folders add <path> [--allow-home] [--account ...]`
        f_add = parser.parse_args(
            ["folders", "add", "~/dev/app", "--allow-home", "--account", "user-a@example.com", "--json"]
        )
        self.assertEqual(f_add.folders_action, "add")
        self.assertEqual(f_add.folder_path, "~/dev/app")
        self.assertTrue(f_add.allow_home)
        self.assertEqual(f_add.account, "user-a@example.com")

        # `accounts init` defaults and flags
        a_init_def = parser.parse_args(["accounts", "init"])
        self.assertEqual(a_init_def.accounts_cmd, "init")
        self.assertFalse(a_init_def.scan)
        self.assertTrue(a_init_def.pin_tiers)
        self.assertIsNone(a_init_def.auto_switch)

        a_init_flags = parser.parse_args(
            [
                "accounts",
                "init",
                "--scan",
                "--no-pin-tiers",
                "--auto-switch",
                "on",
                "--auto-authorize-folders",
                "on",
                "--quota-threshold",
                "90",
                "--force",
                "--json",
            ]
        )
        self.assertTrue(a_init_flags.scan)
        self.assertFalse(a_init_flags.pin_tiers)
        self.assertEqual(a_init_flags.auto_switch, "on")
        self.assertEqual(a_init_flags.auto_authorize_folders, "on")
        self.assertEqual(a_init_flags.quota_threshold, 90)
        self.assertTrue(a_init_flags.force)

        # `accounts config --auto-authorize-folders` & `run --auto-authorize-folder`
        a_cfg = parser.parse_args(["accounts", "config", "--auto-authorize-folders", "on"])
        self.assertEqual(a_cfg.auto_authorize_folders, "on")
        r_def = parser.parse_args(["run", "--prompt", "hi"])
        self.assertFalse(r_def.auto_authorize_folder)
        r_auto = parser.parse_args(["run", "--auto-authorize-folder", "--prompt", "hi"])
        self.assertTrue(r_auto.auto_authorize_folder)

        # Path validation errors
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            missing_dir = td_path / "does-not-exist"
            reg_file = td_path / "notes.txt"
            reg_file.write_text("hello", encoding="utf-8")
            valid_dir = td_path / "project-alpha"
            valid_dir.mkdir()

            with self.assertRaises(gad.DelegateError) as c1:
                gad.validate_authorizable_folder_path(missing_dir)
            self.assertEqual(c1.exception.code, "FOLDER_PATH_NOT_FOUND")

            with self.assertRaises(gad.DelegateError) as c2:
                gad.validate_authorizable_folder_path(reg_file)
            self.assertEqual(c2.exception.code, "FOLDER_PATH_NOT_DIR")

            with self.assertRaises(gad.DelegateError) as c3:
                gad.validate_authorizable_folder_path(Path("/"))
            self.assertEqual(c3.exception.code, "ROOT_MOUNT_REFUSED")

            with self.assertRaises(gad.DelegateError) as c4:
                gad.validate_authorizable_folder_path(Path.home(), allow_home=False)
            self.assertEqual(c4.exception.code, "HOME_MOUNT_REFUSED")

            self.assertEqual(
                gad.validate_authorizable_folder_path(Path.home(), allow_home=True),
                Path.home().resolve(),
            )
            self.assertEqual(
                gad.validate_authorizable_folder_path(valid_dir),
                valid_dir.resolve(),
            )

            # Off-Space guardrails in `add_authorized_folder`
            cua = gad.CuaClient(binary="/usr/bin/true")
            orig_cache = gad.CACHE_DIR
            try:
                gad.CACHE_DIR = td_path / "cache"
                existing_entry = {
                    "name": "project-alpha",
                    "path": str(valid_dir.resolve()),
                    "resolved_path": str(valid_dir.resolve()),
                }
                # Off-Space + already authorized -> succeeds idempotently without open-panel
                with mock.patch.object(
                    cua, "find_gemini_window", return_value=(100, 200, {"on_current_space": False})
                ), mock.patch(
                    "gemini_app_delegate.cli._discover_accounts_unlocked",
                    return_value={"active_account": "user-a@example.com", "accounts": ["user-a@example.com"]},
                ), mock.patch(
                    "gemini_app_delegate.cli._read_folders_for_current_account_unlocked",
                    return_value=[existing_entry],
                ):
                    res_idem = gad.add_authorized_folder(cua, valid_dir)
                self.assertTrue(res_idem["already_authorized"])
                self.assertFalse(res_idem["added"])

                # Off-Space + NOT yet authorized -> raises OPEN_PANEL_REQUIRES_CURRENT_SPACE
                other_dir = td_path / "project-beta"
                other_dir.mkdir()
                with mock.patch.object(
                    cua, "find_gemini_window", return_value=(100, 200, {"on_current_space": False})
                ), mock.patch(
                    "gemini_app_delegate.cli._discover_accounts_unlocked",
                    return_value={"active_account": "user-a@example.com", "accounts": ["user-a@example.com"]},
                ), mock.patch(
                    "gemini_app_delegate.cli._read_folders_for_current_account_unlocked",
                    return_value=[existing_entry],
                ):
                    with self.assertRaises(gad.DelegateError) as c_space:
                        gad.add_authorized_folder(cua, other_dir)
                self.assertEqual(c_space.exception.code, "OPEN_PANEL_REQUIRES_CURRENT_SPACE")
            finally:
                gad.CACHE_DIR = orig_cache

    def test_open_panel_pure_ax_navigation_happy_path_idempotency_and_error_cancel_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            root_dir = Path(td).resolve()
            target_dir = root_dir / "workspace" / "subproj"
            target_dir.mkdir(parents=True)
            hidden_dir = root_dir / "workspace" / ".secret-dir"
            hidden_dir.mkdir(parents=True)

            class FakeOpenPanelHarness:
                def __init__(self, *, pre_authorized=False, listview_entries=None):
                    self.pre_authorized = pre_authorized
                    self.listview_entries = listview_entries or {
                        "TempRoot": ["workspace"],
                        "workspace": ["subproj"],
                    }
                    self.panel_open = False
                    self.where_val = "Other"
                    self.selected_leaf = None
                    self.ok_pressed = False
                    self.cancel_pressed = False
                    self.authorized_after_ok = False
                    self._build_tree()

                def _build_tree(self):
                    self.app_svc = mock.MagicMock()
                    self.app_svc.AXUIElementCreateApplication.side_effect = lambda p: p * 10

                def layer0_windows(self, *, limit=20):
                    return [(1, 99)]

                def get_frontmost_pid(self, windows=None):
                    return 99

                def is_pid_frontmost(self, pid):
                    return True

                def set_timeout(self, el, seconds):
                    return 0

                def retain(self, el):
                    return el

                def release(self, el):
                    return None

                def activate_pid(self, pid):
                    return True

                def _current_lv_names(self):
                    return list(self.listview_entries.get(self.where_val, []))

                def attr_str(self, el, name):
                    if el == 100:
                        return {"AXRole": "AXWindow", "AXIdentifier": "open-panel"}.get(name, "")
                    if el == 40:
                        return {"AXRole": "AXMenu"}.get(name, "")
                    if el == 41:
                        p = str(target_dir)
                        return {"AXRole": "AXMenuItem", "AXTitle": target_dir.name, "AXValue": p}.get(name, "")
                    if el == 42:
                        return {"AXRole": "AXMenuItem", "AXTitle": "添加新文件夹…", "AXIdentifier": "onTap:"}.get(name, "")
                    if el == 110:
                        return {
                            "AXRole": "AXPopUpButton",
                            "AXIdentifier": "where popup",
                            "AXValue": self.where_val,
                        }.get(name, "")
                    if el == 120:
                        return {"AXRole": "AXOutline", "AXIdentifier": "Sidebar"}.get(name, "")
                    if el == 121:
                        return {"AXRole": "AXRow"}.get(name, "")
                    if el == 122:
                        return {"AXRole": "AXTextField", "AXValue": "TempRoot"}.get(name, "")
                    if el == 130:
                        return {"AXRole": "AXOutline", "AXIdentifier": "ListView"}.get(name, "")
                    if el == 140:
                        return {"AXRole": "AXButton", "AXIdentifier": "OKButton", "AXTitle": "打开"}.get(name, "")
                    if el == 141:
                        return {"AXRole": "AXButton", "AXIdentifier": "CancelButton", "AXTitle": "取消"}.get(name, "")
                    if 200 <= el < 300:
                        return {"AXRole": "AXRow"}.get(name, "")
                    if 300 <= el < 400:
                        return {"AXRole": "AXCell"}.get(name, "")
                    if 400 <= el < 500:
                        idx = el - 400
                        names = self._current_lv_names()
                        val = names[idx] if 0 <= idx < len(names) else ""
                        return {"AXRole": "AXTextField", "AXValue": val}.get(name, "")
                    return ""

                def attr_bool(self, el, name):
                    if name == "AXEnabled":
                        return True
                    return False

                def attr_children(self, el, name="AXChildren"):
                    if el == 10 and name == "AXWindows":
                        return [20, 100] if self.panel_open else [20]
                    if el == 40:
                        items = [42]
                        if self.pre_authorized or self.authorized_after_ok:
                            items.insert(0, 41)
                        return items
                    if el == 100:
                        return [110, 120, 130, 140, 141]
                    if el == 120 and name in ("AXRows", "AXChildren"):
                        return [121]
                    if el == 121:
                        return [122]
                    if el == 130 and name in ("AXRows", "AXChildren"):
                        names = self._current_lv_names()
                        return [200 + i for i in range(len(names))]
                    if 200 <= el < 300:
                        return [300 + (el - 200)]
                    if 300 <= el < 400:
                        return [400 + (el - 300)]
                    return []

                def set_bool_attr(self, el, name, val):
                    if el == 121 and name == "AXSelected" and val:
                        self.where_val = "TempRoot"
                        return 0
                    if 200 <= el < 300 and name == "AXSelected" and val:
                        idx = el - 200
                        names = self._current_lv_names()
                        if 0 <= idx < len(names):
                            self.selected_leaf = names[idx]
                            return 0
                    return 0

                def perform_action(self, el, action):
                    if el == 42 and action == "AXPress":
                        self.panel_open = True
                        return 0
                    if 400 <= el < 500 and action == "AXOpen":
                        idx = el - 400
                        names = self._current_lv_names()
                        if 0 <= idx < len(names):
                            self.where_val = names[idx]
                        return 0
                    if el == 140 and action == "AXPress":
                        self.ok_pressed = True
                        self.panel_open = False
                        self.authorized_after_ok = True
                        return 0
                    if el == 141 and action == "AXPress":
                        self.cancel_pressed = True
                        self.panel_open = False
                        return 0
                    return 0

            def _bind_session(fake_ax):
                sess = gad._make_native_session(99)
                sess._ax = fake_ax
                sess._app = 10
                sess._win = 20
                sess.prepare_new_view = lambda mode="task": False
                sess.restore_sidebar = lambda we_opened: None
                sess.dismiss_open_menu_if_any = lambda: False
                sess.dismiss_open_popover_if_any = lambda: False
                sess._detach_existing_folders_if_any = lambda: False
                sess.find_folder_chip = lambda: (30, None, "文件夹")

                def _fake_with_menu(find_btn, missing_code, empty_code, collect_fn, cleanup_fn, on_open_fn, attempts=2):
                    entries = collect_fn(40)
                    try:
                        return on_open_fn(40, entries)
                    finally:
                        cleanup_fn(entries)

                sess._with_open_button_menu = _fake_with_menu
                sess.read_authorized_folders = lambda: (
                    [{"name": target_dir.name, "path": str(target_dir), "resolved_path": str(target_dir)}]
                    if (fake_ax.pre_authorized or fake_ax.authorized_after_ok)
                    else []
                )
                return sess

            with mock.patch(
                "gemini_app_delegate.native_ax._open_panel_candidate_roots",
                return_value=[(root_dir, ("TempRoot",))],
            ):
                # 1. Idempotent short-circuit when already authorized
                ax_idem = FakeOpenPanelHarness(pre_authorized=True)
                sess_idem = _bind_session(ax_idem)
                res_idem = sess_idem.authorize_folder_via_open_panel(target_dir)
                self.assertTrue(res_idem["already_authorized"])
                self.assertFalse(res_idem["added"])
                self.assertFalse(ax_idem.panel_open)
                self.assertFalse(ax_idem.ok_pressed)

                # 2. Happy-path multi-segment descent -> leaf enter/select -> OKButton -> verified
                ax_ok = FakeOpenPanelHarness(pre_authorized=False)
                sess_ok = _bind_session(ax_ok)
                res_ok = sess_ok.authorize_folder_via_open_panel(target_dir)
                self.assertFalse(res_ok["already_authorized"])
                self.assertTrue(res_ok["added"])
                self.assertEqual(res_ok["target_path"], str(target_dir))
                self.assertTrue(ax_ok.where_val == "subproj" or ax_ok.selected_leaf == "subproj")
                self.assertTrue(ax_ok.ok_pressed)
                self.assertFalse(ax_ok.panel_open)

                # 3. Hidden dot-directory raises FOLDER_HIDDEN_IN_OPEN_PANEL and presses CancelButton!
                ax_hid = FakeOpenPanelHarness(
                    pre_authorized=False,
                    listview_entries={"TempRoot": ["workspace"], "workspace": ["subproj"]},
                )
                sess_hid = _bind_session(ax_hid)
                with mock.patch("gemini_app_delegate.native_ax._poll_until", side_effect=lambda fn, **kw: fn()):
                    with self.assertRaises(RuntimeError) as ctx_hid:
                        sess_hid.authorize_folder_via_open_panel(hidden_dir)
                self.assertTrue(str(ctx_hid.exception).startswith("FOLDER_HIDDEN_IN_OPEN_PANEL:.secret-dir:"))
                self.assertTrue(ax_hid.cancel_pressed)
                self.assertFalse(ax_hid.panel_open)

                # 4. Missing normal segment in open-panel raises OPEN_PANEL_SEGMENT_NOT_FOUND and presses CancelButton!
                ax_miss = FakeOpenPanelHarness(
                    pre_authorized=False,
                    listview_entries={"TempRoot": []},
                )
                sess_miss = _bind_session(ax_miss)
                with mock.patch("gemini_app_delegate.native_ax._poll_until", side_effect=lambda fn, **kw: fn()):
                    with self.assertRaises(RuntimeError) as ctx_miss:
                        sess_miss.authorize_folder_via_open_panel(target_dir)
                self.assertTrue(str(ctx_miss.exception).startswith("OPEN_PANEL_SEGMENT_NOT_FOUND:workspace:"))
                self.assertTrue(ax_miss.cancel_pressed)
                self.assertFalse(ax_miss.panel_open)

    def test_switch_lease_waits_for_restarting_gemini_window_and_fails_fast_without_lease(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            orig_cache = gad.CACHE_DIR
            try:
                gad.CACHE_DIR = Path(td)
                # Without active switch lease, GEMINI_WINDOW_NOT_FOUND fails immediately
                with mock.patch.object(
                    cua,
                    "find_gemini_window",
                    side_effect=gad.DelegateError("no window", code="GEMINI_WINDOW_NOT_FOUND"),
                ) as m_find_no_lease:
                    with self.assertRaises(gad.DelegateError) as ctx:
                        gad._find_gemini_window_waiting_lease(cua, timeout_sec=2.0, poll_interval=0.01)
                self.assertEqual(ctx.exception.code, "GEMINI_WINDOW_NOT_FOUND")
                self.assertEqual(m_find_no_lease.call_count, 1)

                # With active switch lease, transient GEMINI_WINDOW_NOT_FOUND waits until window reappears
                now_ts = time.time()
                lease_path = gad._write_switch_lease(
                    from_account="user-a@example.com",
                    target_account="user-b@example.com",
                    ttl_sec=35.0,
                    now_ts=now_ts,
                )
                self.assertTrue(lease_path.exists())
                active_lease = gad._read_active_switch_lease(now_ts=now_ts + 5.0)
                self.assertIsNotNone(active_lease)
                self.assertEqual(active_lease["target_account"], "user-b@example.com")

                with mock.patch.object(
                    cua,
                    "find_gemini_window",
                    side_effect=[
                        gad.DelegateError("restarting 1", code="GEMINI_WINDOW_NOT_FOUND"),
                        gad.DelegateError("restarting 2", code="GEMINI_WINDOW_NOT_FOUND"),
                        (777, 888, {"on_current_space": True}),
                    ],
                ) as m_find_leased:
                    pid, wid, _ = gad._find_gemini_window_waiting_lease(
                        cua, timeout_sec=2.0, poll_interval=0.01
                    )
                self.assertEqual((pid, wid), (777, 888))
                self.assertEqual(m_find_leased.call_count, 3)

                # Expired lease auto-cleans and returns None
                self.assertIsNone(gad._read_active_switch_lease(now_ts=now_ts + 40.0))
                self.assertFalse(lease_path.exists())
            finally:
                gad.CACHE_DIR = orig_cache

    def test_in_flight_registry_blocks_concurrent_account_switch_and_prunes_on_sentinel_or_stale(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache = gad.CACHE_DIR
            try:
                gad.CACHE_DIR = td_path / "cache"
                res_active = td_path / "active_result.md"
                res_done = td_path / "done_result.md"
                res_stale = td_path / "stale_result.md"

                now_ts = time.time()
                jid_active = "gem-20261227-100001-active"
                jid_done = "gem-20261227-100002-done"
                jid_stale = "gem-20261227-100003-stale"

                res_done.write_text(f"Finished\n{gad.make_sentinel(jid_done)}\n", encoding="utf-8")

                gad._register_in_flight_job(
                    job_id=jid_active,
                    account="user-a@example.com",
                    mode="task",
                    caller="claude-code",
                    workdir=str(td_path),
                    result_file=str(res_active),
                    sentinel=gad.make_sentinel(jid_active),
                    started_at=now_ts - 15,
                )
                gad._register_in_flight_job(
                    job_id=jid_done,
                    account="user-a@example.com",
                    mode="task",
                    caller="codex",
                    workdir=str(td_path),
                    result_file=str(res_done),
                    sentinel=gad.make_sentinel(jid_done),
                    started_at=now_ts - 30,
                )
                gad._register_in_flight_job(
                    job_id=jid_stale,
                    account="user-a@example.com",
                    mode="task",
                    caller="antigravity",
                    workdir=str(td_path),
                    result_file=str(res_stale),
                    sentinel=gad.make_sentinel(jid_stale),
                    started_at=now_ts - (gad.IN_FLIGHT_STALE_SEC + 100),
                )

                # Lazy pruning removes sentinel-complete and >7200s stale jobs, leaving only jid_active!
                live_jobs = gad._load_active_in_flight_jobs(account="user-a@example.com", now_ts=now_ts)
                self.assertEqual([j["job_id"] for j in live_jobs], [jid_active])

                # Even if UI reports 0 active sidebar rows and no stop_button, in_flight.json blocks switching!
                class IdleUINative:
                    def __enter__(self):
                        return self
                    def __exit__(self, *args):
                        pass
                    def inspect_active_tasks(self):
                        return {
                            "has_active_task": False,
                            "has_stop_button": False,
                            "active_conversations": [],
                            "total_visible_conversations": 4,
                        }

                with mock.patch.object(cua, "find_gemini_window", return_value=(111, 222, {"on_current_space": True})), \
                     mock.patch(
                         "gemini_app_delegate.cli._discover_accounts_unlocked",
                         return_value={
                             "active_account": "user-a@example.com",
                             "accounts": ["user-a@example.com", "user-b@example.com"],
                         },
                     ), \
                     mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True), \
                     mock.patch("gemini_app_delegate.cli._make_native_session", return_value=IdleUINative()):
                    with self.assertRaises(gad.DelegateError) as ctx_blk:
                        gad._switch_account_unlocked(cua, "user-b@example.com", force=False)

                self.assertEqual(ctx_blk.exception.code, "ACCOUNT_SWITCH_BLOCKED_BY_ACTIVE_TASK")
                self.assertEqual(
                    [j["job_id"] for j in ctx_blk.exception.details["in_flight_jobs"]],
                    [jid_active],
                )

                # Once jid_active completes via inspect_job_status, it is pruned cleanly
                res_active.write_text(f"# Report\n{gad.make_sentinel(jid_active)}\n", encoding="utf-8")
                gad.save_job(
                    {
                        "job_id": jid_active,
                        "mode": "task",
                        "status": "running",
                        "created_ts": now_ts - 15,
                        "workdir": str(td_path),
                        "task_file": str(td_path / "task.md"),
                        "result_file": str(res_active),
                    }
                )
                st_done = gad.inspect_job_status(jid_active, check_ui=False)
                self.assertEqual(st_done["status"], "completed")
                self.assertEqual(gad._load_active_in_flight_jobs(account="user-a@example.com"), [])
            finally:
                gad.CACHE_DIR = orig_cache

    def test_accounts_init_vision_ocr_no_badge_free_tier_and_peer_bus_sync(self):
        # 1. Vision OCR no-badge Free tier detection
        self.assertEqual(
            native_ax.detect_tier_from_signals(ocr_text="Studio Member | + • Settings"),
            ("free", "vision_ocr_no_badge"),
        )
        self.assertEqual(
            native_ax.detect_tier_from_signals(ocr_text=" | • + "),
            ("unknown", "unknown"),
        )

        # 2. `init_accounts_config` pins discovered non-unknown tiers and enables auto_switch
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache, orig_cfg = gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"
                gad.save_accounts_state(
                    {
                        "active_account": "ultra-1@example.com",
                        "known_accounts": [
                            "ultra-1@example.com",
                            "free-1@example.com",
                            "unscanned@example.com",
                        ],
                        "accounts": {
                            "ultra-1@example.com": {"tier": "ultra", "tier_source": "vision_ocr"},
                            "free-1@example.com": {"tier": "free", "tier_source": "vision_ocr_no_badge"},
                            "unscanned@example.com": {"tier": "unknown", "tier_source": "unknown"},
                        },
                    }
                )

                init_out = gad.init_accounts_config(
                    cua,
                    scan=False,
                    pin_tiers=True,
                    auto_authorize_folders=True,
                    quota_threshold=92,
                )
                self.assertTrue(init_out["ok"])
                self.assertEqual(
                    init_out["pinned_tiers"],
                    {"ultra-1@example.com": "ultra", "free-1@example.com": "free"},
                )
                saved_cfg = gad.load_accounts_config()
                self.assertTrue(saved_cfg["auto_switch"])
                self.assertTrue(saved_cfg["auto_authorize_folders"])
                self.assertEqual(saved_cfg["quota_threshold"], 92)
                self.assertEqual(saved_cfg["accounts"]["ultra-1@example.com"]["tier"], "ultra")
                self.assertEqual(saved_cfg["accounts"]["free-1@example.com"]["tier"], "free")
                self.assertNotIn("unscanned@example.com", saved_cfg["accounts"])

                # 3. Optional best-effort `peer-bus` event emission
                with mock.patch("gemini_app_delegate.cli.shutil.which", return_value=None):
                    self.assertFalse(gad._maybe_emit_peer_bus_event("Switched account", workdir=td_path))

                with mock.patch.dict(os.environ, {"GEMINI_DELEGATE_PEER_BUS_SYNC": "0"}), \
                     mock.patch("gemini_app_delegate.cli.shutil.which", return_value="/usr/local/bin/peer-bus"):
                    self.assertFalse(gad._maybe_emit_peer_bus_event("Disabled sync", workdir=td_path))

                with mock.patch.dict(os.environ, {"GEMINI_DELEGATE_PEER_BUS_SYNC": "1"}), \
                     mock.patch("gemini_app_delegate.cli.shutil.which", return_value="/usr/local/bin/peer-bus"), \
                     mock.patch(
                         "gemini_app_delegate.cli.subprocess.run",
                         return_value=mock.MagicMock(returncode=0),
                     ) as m_run:
                    emitted = gad._maybe_emit_peer_bus_event("Failover to pro", workdir=td_path)
                self.assertTrue(emitted)
                m_run.assert_called_once()
                cmd_sent = m_run.call_args[0][0]
                self.assertEqual(cmd_sent[:2], ["/usr/local/bin/peer-bus", "broadcast"])
                self.assertEqual(cmd_sent[2], "[FYI|NO_REPLY] gemini-app-delegate: Failover to pro")
                self.assertEqual(m_run.call_args[1]["cwd"], str(td_path))
            finally:
                gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE = orig_cache, orig_cfg

    def test_atomic_dual_ledger_workdir_aware_ranking_cooldown_free_failover_and_auto_authorize(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            proj_dir = td_path / "team-repo"
            proj_dir.mkdir()
            other_dir = td_path / "other-repo"
            other_dir.mkdir()

            orig_cache, orig_cfg = gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"

                # 1. Atomic dual-ledger consistency: writing 6 cached folders immediately syncs accounts_state.json
                six_folders = [
                    {
                        "name": f"dir-{i}",
                        "path": str(td_path / f"dir-{i}"),
                        "resolved_path": str((td_path / f"dir-{i}").resolve()),
                    }
                    for i in range(5)
                ] + [
                    {
                        "name": "team-repo",
                        "path": str(proj_dir),
                        "resolved_path": str(proj_dir),
                    }
                ]
                gad._write_cached_folders(six_folders, account="ultra-auth@example.com")
                gad._write_cached_folders(
                    [{"name": "other-repo", "path": str(other_dir), "resolved_path": str(other_dir)}],
                    account="ultra-noauth@example.com",
                )

                st_synced = gad.load_accounts_state()
                self.assertEqual(
                    st_synced["accounts"]["ultra-auth@example.com"]["authorized_folders_count"],
                    6,
                )
                self.assertIsNotNone(st_synced["accounts"]["ultra-auth@example.com"].get("folders_updated_at"))
                self.assertEqual(
                    len(gad._read_all_cached_folders_by_account()["ultra-auth@example.com"]),
                    6,
                )

                # 2. Workdir-aware ranking among equal-tier accounts: True > None > False
                now_ts = time.time()
                for em in ("ultra-noauth@example.com", "ultra-unscanned@example.com", "ultra-auth@example.com"):
                    gad.update_accounts_state_observation(
                        active_account=em,
                        discovered_accounts=[
                            "ultra-noauth@example.com",
                            "ultra-unscanned@example.com",
                            "ultra-auth@example.com",
                        ],
                        tier="ultra",
                        tier_source="vision_ocr",
                        quota={"current_used_pct": 25, "weekly_used_pct": 30, "credits_remaining": 0, "fetched_at": now_ts},
                    )
                ranked_wd = gad.rank_accounts(
                    ["ultra-noauth@example.com", "ultra-unscanned@example.com", "ultra-auth@example.com"],
                    state=gad.load_accounts_state(),
                    config=gad.load_accounts_config(),
                    quota_threshold=95,
                    now_ts=now_ts,
                    required_paths=[proj_dir],
                )
                self.assertEqual(
                    [(r["email"], r["workdir_authorized"]) for r in ranked_wd],
                    [
                        ("ultra-auth@example.com", True),
                        ("ultra-unscanned@example.com", None),
                        ("ultra-noauth@example.com", False),
                    ],
                )

                # 3. Cooldown-free FOLDER_NOT_AUTHORIZED failover (Ultra lacks folder -> fails over to Pro WITHOUT cooldown)
                gad.save_accounts_state(
                    {
                        "active_account": "ultra-1@example.com",
                        "known_accounts": ["ultra-1@example.com", "pro-1@example.com"],
                        "accounts": {
                            "ultra-1@example.com": {
                                "email": "ultra-1@example.com",
                                "tier": "ultra",
                                "tier_source": "vision_ocr",
                                "quota": {"current_used_pct": 10, "weekly_used_pct": 20, "credits_remaining": 0, "fetched_at": now_ts},
                            },
                            "pro-1@example.com": {
                                "email": "pro-1@example.com",
                                "tier": "pro",
                                "tier_source": "vision_ocr",
                                "quota": {"current_used_pct": 15, "weekly_used_pct": 25, "credits_remaining": 0, "fetched_at": now_ts},
                            },
                        },
                    }
                )
                if gad._resolve_folders_cache_file().exists():
                    gad._resolve_folders_cache_file().unlink()

                attempts_failover = []

                def fake_dispatch_folder_failover(cua_arg, pid, wid, win_info, **kwargs):
                    acct = kwargs["active_account"]
                    attempts_failover.append(acct)
                    if acct == "ultra-1@example.com":
                        raise gad.DelegateError("Folder missing on ultra-1", code="FOLDER_NOT_AUTHORIZED")
                    return {
                        "backend": "native_ax",
                        "mounted_folders": [{"name": "team-repo", "path": str(proj_dir), "resolved_path": str(proj_dir)}],
                        "model_selection_info": {"selected_model": "neon"},
                        "window_title": "Gemini",
                        "started": True,
                        "conversation_id": "c_pro_folder_ok",
                        "active_account": acct,
                    }

                with mock.patch.object(cua, "find_gemini_window", return_value=(101, 202, {"on_current_space": True})), \
                     mock.patch(
                         "gemini_app_delegate.cli._discover_accounts_unlocked",
                         return_value={
                             "active_account": "ultra-1@example.com",
                             "accounts": ["ultra-1@example.com", "pro-1@example.com"],
                         },
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._inspect_active_tasks_unlocked",
                         return_value={"has_active_task": False, "has_stop_button": False, "active_conversations": []},
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._switch_account_unlocked",
                         return_value=(
                             303,
                             404,
                             {"on_current_space": True},
                             {
                                 "switched": True,
                                 "active_account": "pro-1@example.com",
                                 "accounts": ["ultra-1@example.com", "pro-1@example.com"],
                             },
                         ),
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked",
                         side_effect=fake_dispatch_folder_failover,
                     ):
                    meta_fo = gad.dispatch_task(
                        cua,
                        prompt="Audit repo",
                        workdir=proj_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="codex",
                        mode="task",
                        account="auto",
                        auto_authorize_folder=False,
                    )

                self.assertEqual(attempts_failover, ["ultra-1@example.com", "pro-1@example.com"])
                self.assertEqual(meta_fo["account"], "pro-1@example.com")
                self.assertEqual(meta_fo["failover_history"][0]["code"], "FOLDER_NOT_AUTHORIZED")
                st_after_fo = gad.load_accounts_state()
                self.assertIsNone(st_after_fo["accounts"]["ultra-1@example.com"].get("cooldown_until"))
                gad._prune_in_flight_job(meta_fo["job_id"])

                # 4. `auto_authorize_folder=True` authorizes on Ultra and succeeds on retry without downgrading to Pro!
                auth_calls = []
                dispatch_calls_auto = []

                def fake_dispatch_then_succeed(cua_arg, pid, wid, win_info, **kwargs):
                    acct = kwargs["active_account"]
                    dispatch_calls_auto.append(acct)
                    if len(dispatch_calls_auto) == 1:
                        raise gad.DelegateError("Folder missing on ultra-1", code="FOLDER_NOT_AUTHORIZED")
                    return {
                        "backend": "native_ax",
                        "mounted_folders": [{"name": "team-repo", "path": str(proj_dir), "resolved_path": str(proj_dir)}],
                        "model_selection_info": {"selected_model": "carbon"},
                        "window_title": "Gemini",
                        "started": True,
                        "conversation_id": "c_ultra_auto_auth_ok",
                        "active_account": acct,
                    }

                def fake_auth_single(cua_arg, pid, wid, win_info, cand_path, *, allow_home, account_email):
                    auth_calls.append((account_email, str(cand_path)))
                    new_f = [{"name": cand_path.name, "path": str(cand_path), "resolved_path": str(cand_path)}]
                    gad._write_cached_folders(new_f, account=account_email)
                    return {
                        "added": True,
                        "already_authorized": False,
                        "target_path": str(cand_path),
                        "account": account_email,
                        "folders": new_f,
                    }

                with mock.patch.object(cua, "find_gemini_window", return_value=(101, 202, {"on_current_space": True})), \
                     mock.patch(
                         "gemini_app_delegate.cli._discover_accounts_unlocked",
                         return_value={
                             "active_account": "ultra-1@example.com",
                             "accounts": ["ultra-1@example.com", "pro-1@example.com"],
                         },
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._inspect_active_tasks_unlocked",
                         return_value={"has_active_task": False, "has_stop_button": False, "active_conversations": []},
                     ), \
                     mock.patch("gemini_app_delegate.cli._switch_account_unlocked") as m_sw_unneeded, \
                     mock.patch(
                         "gemini_app_delegate.cli._authorize_single_folder_unlocked",
                         side_effect=fake_auth_single,
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked",
                         side_effect=fake_dispatch_then_succeed,
                     ):
                    meta_aa = gad.dispatch_task(
                        cua,
                        prompt="Implement wave 3",
                        workdir=proj_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        model="carbon",
                        account="auto",
                        auto_authorize_folder=True,
                    )

                m_sw_unneeded.assert_not_called()
                self.assertEqual(auth_calls, [("ultra-1@example.com", str(proj_dir))])
                self.assertEqual(dispatch_calls_auto, ["ultra-1@example.com", "ultra-1@example.com"])
                self.assertEqual(meta_aa["account"], "ultra-1@example.com")
                self.assertEqual(meta_aa["account_tier"], "ultra")
                self.assertEqual(len(meta_aa["auto_authorized_folders"]), 1)
                gad._prune_in_flight_job(meta_aa["job_id"])
            finally:
                gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE = orig_cache, orig_cfg

    def test_mcp_handle_tool_v0_4_0_add_folder_accounts_init_and_auto_authorize(self):
        fake_cua = gad.CuaClient(binary="/usr/bin/true")
        with mock.patch("gemini_app_delegate.cli.CuaClient", return_value=fake_cua), mock.patch(
            "gemini_app_delegate.cli.add_authorized_folder",
            return_value={"ok": True, "added": True, "already_authorized": False},
        ) as m_add, mock.patch(
            "gemini_app_delegate.cli.init_accounts_config",
            return_value={"ok": True, "pinned_tiers": {"user-a@example.com": "ultra"}},
        ) as m_init, mock.patch(
            "gemini_app_delegate.cli.dispatch_task",
            return_value={"job_id": "gem-mcp-test", "status": "running"},
        ) as m_disp:
            out_add = gad._handle_mcp_tool(
                "gemini_app_add_folder",
                {"path": "~/dev/my-app", "allow_home": False, "account": "user-a@example.com"},
            )
            self.assertTrue(out_add["added"])
            m_add.assert_called_once()
            self.assertEqual(m_add.call_args[0][1], "~/dev/my-app")
            self.assertEqual(m_add.call_args[1]["account"], "user-a@example.com")

            out_init = gad._handle_mcp_tool(
                "gemini_app_accounts",
                {"action": "init", "scan": True, "pin_tiers": True, "auto_switch": True},
            )
            self.assertTrue(out_init["ok"])
            m_init.assert_called_once()
            self.assertTrue(m_init.call_args[1]["scan"])
            self.assertTrue(m_init.call_args[1]["auto_switch"])

            out_del = gad._handle_mcp_tool(
                "gemini_app_delegate",
                {"prompt": "Test", "auto_authorize_folder": True, "wait": False},
            )
            self.assertEqual(out_del["job_id"], "gem-mcp-test")
            self.assertTrue(m_disp.call_args[1]["auto_authorize_folder"])


class TestLazyQuotaSessionFocusGuardAndOpenPanelHardening(unittest.TestCase):
    def test_lazy_quota_policy_skips_settings_popup_on_normal_dispatch_and_refreshes_only_when_needed(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache, orig_cfg = gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"

                # Default config has lazy_quota_check=True
                cfg = gad.load_accounts_config()
                self.assertTrue(cfg["lazy_quota_check"])

                # Adaptive TTL curve: <50% -> 1800s, 50-79% -> 900s, >=80% -> 300s
                self.assertEqual(gad._quota_cache_ttl_for_pct(14), gad.QUOTA_LOW_WATER_TTL_SEC)
                self.assertEqual(gad._quota_cache_ttl_for_pct(65), gad.QUOTA_MID_WATER_TTL_SEC)
                self.assertEqual(gad._quota_cache_ttl_for_pct(85), gad.QUOTA_CACHE_TTL_SEC)

                now = time.time()

                # 1. Lazy mode + stale low-usage cache (14%, 35 min old) -> ZERO Settings popup!
                st_low = {
                    "active_account": "ultra@example.com",
                    "known_accounts": ["ultra@example.com"],
                    "accounts": {
                        "ultra@example.com": {
                            "email": "ultra@example.com",
                            "tier": "ultra",
                            "quota": {"current_used_pct": 14, "weekly_used_pct": 0, "credits_remaining": 0, "fetched_at": now - 2100},
                        }
                    },
                }
                with mock.patch("gemini_app_delegate.cli._read_usage_limits_unlocked") as m_read:
                    q, _ = gad._ensure_fresh_quota_for_account_unlocked(
                        cua, 10, 20, {"on_current_space": True},
                        active_email="ultra@example.com",
                        state=st_low,
                        config=cfg,
                        quota_threshold=95,
                        force_live=False,
                        lazy=True,
                    )
                m_read.assert_not_called()
                self.assertEqual(q["current_used_pct"], 14)

                # 2. Lazy mode + no cached quota at all -> ZERO Settings popup (Layers 2/3 guard dispatch)
                st_empty = {"active_account": "ultra@example.com", "known_accounts": ["ultra@example.com"], "accounts": {}}
                with mock.patch("gemini_app_delegate.cli._read_usage_limits_unlocked") as m_read_empty:
                    q_none, _ = gad._ensure_fresh_quota_for_account_unlocked(
                        cua, 10, 20, {"on_current_space": True},
                        active_email="ultra@example.com",
                        state=st_empty,
                        config=cfg,
                        quota_threshold=95,
                        force_live=False,
                        lazy=True,
                    )
                m_read_empty.assert_not_called()
                self.assertIsNone(q_none)

                # 3. Lazy mode + high-water (>=80%) AND stale (>300s) -> DOES refresh live
                st_high = {
                    "active_account": "ultra@example.com",
                    "known_accounts": ["ultra@example.com"],
                    "accounts": {
                        "ultra@example.com": {
                            "email": "ultra@example.com",
                            "tier": "ultra",
                            "quota": {"current_used_pct": 85, "weekly_used_pct": 40, "credits_remaining": 0, "fetched_at": now - 400},
                        }
                    },
                }
                live_payload = {"current_used_pct": 88, "weekly_used_pct": 42, "credits_remaining": 0, "fetched_at": now}
                with mock.patch("gemini_app_delegate.cli._read_usage_limits_unlocked", return_value=live_payload) as m_read_hi:
                    q_hi, _ = gad._ensure_fresh_quota_for_account_unlocked(
                        cua, 10, 20, {"on_current_space": True},
                        active_email="ultra@example.com",
                        state=st_high,
                        config=cfg,
                        quota_threshold=95,
                        force_live=False,
                        lazy=True,
                    )
                m_read_hi.assert_called_once()
                self.assertEqual(q_hi["current_used_pct"], 88)

                # 4. Lazy mode + previously exhausted whose cooldown has expired -> DOES refresh live to confirm reset
                st_recovered = {
                    "active_account": "ultra@example.com",
                    "known_accounts": ["ultra@example.com"],
                    "accounts": {
                        "ultra@example.com": {
                            "email": "ultra@example.com",
                            "tier": "ultra",
                            "cooldown_until": now - 60,
                            "quota": {"current_used_pct": 100, "weekly_used_pct": 50, "credits_remaining": 0, "fetched_at": now - 100},
                        }
                    },
                }
                reset_payload = {"current_used_pct": 0, "weekly_used_pct": 50, "credits_remaining": 0, "fetched_at": now}
                with mock.patch("gemini_app_delegate.cli._read_usage_limits_unlocked", return_value=reset_payload) as m_read_rec:
                    q_rec, _ = gad._ensure_fresh_quota_for_account_unlocked(
                        cua, 10, 20, {"on_current_space": True},
                        active_email="ultra@example.com",
                        state=st_recovered,
                        config=cfg,
                        quota_threshold=95,
                        force_live=False,
                        lazy=True,
                    )
                m_read_rec.assert_called_once()
                self.assertTrue(m_read_rec.call_args[1]["force_refresh"])
                self.assertEqual(q_rec["current_used_pct"], 0)

                # 5. Non-lazy (`lazy=False, force_live=False`) respects adaptive 30m TTL at low usage,
                #    whereas explicit `--check-quota` (`force_live=True`) forces a live refresh!
                st_low_20m = {
                    "active_account": "ultra@example.com",
                    "known_accounts": ["ultra@example.com"],
                    "accounts": {
                        "ultra@example.com": {
                            "email": "ultra@example.com",
                            "tier": "ultra",
                            "quota": {"current_used_pct": 20, "weekly_used_pct": 10, "credits_remaining": 0, "fetched_at": now - 1200},
                        }
                    },
                }
                with mock.patch("gemini_app_delegate.cli._read_usage_limits_unlocked") as m_read_ttl:
                    q_ttl, _ = gad._ensure_fresh_quota_for_account_unlocked(
                        cua, 10, 20, {"on_current_space": True},
                        active_email="ultra@example.com",
                        state=st_low_20m,
                        config=cfg,
                        quota_threshold=95,
                        force_live=False,
                        lazy=False,
                    )
                m_read_ttl.assert_not_called()
                self.assertEqual(q_ttl["current_used_pct"], 20)

                forced_payload = {"current_used_pct": 22, "weekly_used_pct": 11, "credits_remaining": 0, "fetched_at": now}
                with mock.patch("gemini_app_delegate.cli._read_usage_limits_unlocked", return_value=forced_payload) as m_forced:
                    q_forced, _ = gad._ensure_fresh_quota_for_account_unlocked(
                        cua, 10, 20, {"on_current_space": True},
                        active_email="ultra@example.com",
                        state=st_low_20m,
                        config=cfg,
                        quota_threshold=95,
                        force_live=True,
                        lazy=False,
                    )
                m_forced.assert_called_once()
                self.assertTrue(m_forced.call_args[1]["force_refresh"])
                self.assertEqual(q_forced["current_used_pct"], 22)

                # 6. CLI `--lazy-quota off` & MCP `lazy_quota_check=False` config roundtrip
                parser = gad.build_parser()
                cf_args = parser.parse_args(["accounts", "config", "--lazy-quota", "off"])
                self.assertEqual(cf_args.lazy_quota, "off")
                upd = gad.update_or_inspect_accounts_config(lazy_quota_check=False)
                self.assertFalse(upd["config"]["lazy_quota_check"])
                self.assertFalse(gad.load_accounts_config()["lazy_quota_check"])
            finally:
                gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE = orig_cache, orig_cfg

    def test_dispatch_layer2_exhaustion_with_stale_cache_fetches_exact_reset_ts_and_fails_over(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            orig_cache, orig_cfg = gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"
                now = time.time()
                exact_reset = round(now + 2400, 3)

                gad.save_accounts_state(
                    {
                        "active_account": "ultra@example.com",
                        "known_accounts": ["ultra@example.com", "pro@example.com"],
                        "accounts": {
                            "ultra@example.com": {
                                "email": "ultra@example.com",
                                "tier": "ultra",
                                "quota": {"current_used_pct": 14, "weekly_used_pct": 0, "credits_remaining": 0, "fetched_at": now - 2000},
                            },
                            "pro@example.com": {
                                "email": "pro@example.com",
                                "tier": "pro",
                                "quota": {"current_used_pct": 10, "weekly_used_pct": 5, "credits_remaining": 0, "fetched_at": now - 2000},
                            },
                        },
                    }
                )

                def fake_dispatch(cua_arg, pid, wid, win_info, **kw):
                    if kw["active_account"] == "ultra@example.com":
                        raise gad.DelegateError("Carbon reached limit", code="MODEL_QUOTA_EXHAUSTED")
                    return {
                        "backend": "native_ax",
                        "mounted_folders": [],
                        "model_selection_info": {"selected_model": "carbon"},
                        "window_title": "Gemini",
                        "started": True,
                        "conversation_id": "c_lazy_failover",
                        "active_account": kw["active_account"],
                    }

                exact_live_q = {
                    "current_used_pct": 100,
                    "current_resets_at_ts": exact_reset,
                    "weekly_used_pct": 15,
                    "credits_remaining": 0,
                    "fetched_at": now,
                }
                with mock.patch.object(cua, "find_gemini_window", return_value=(101, 202, {"on_current_space": True})), \
                     mock.patch(
                         "gemini_app_delegate.cli._discover_accounts_unlocked",
                         return_value={"active_account": "ultra@example.com", "accounts": ["ultra@example.com", "pro@example.com"]},
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._inspect_active_tasks_unlocked",
                         return_value={"has_active_task": False, "has_stop_button": False, "active_conversations": []},
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._read_usage_limits_unlocked",
                         return_value=exact_live_q,
                     ) as m_live_q, \
                     mock.patch(
                         "gemini_app_delegate.cli._switch_account_unlocked",
                         return_value=(
                             303,
                             404,
                             {"on_current_space": True},
                             {"switched": True, "active_account": "pro@example.com", "accounts": ["ultra@example.com", "pro@example.com"]},
                         ),
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked",
                         side_effect=fake_dispatch,
                     ):
                    meta = gad.dispatch_task(
                        cua,
                        prompt="Review state machine",
                        workdir=td_path,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="ask",
                        model="carbon",
                        account="auto",
                    )

                # Called ONCE ONLY on exhaustion to grab exact reset timestamp (never pre-dispatch on ultra or pro!)
                m_live_q.assert_called_once()
                self.assertEqual(meta["account"], "pro@example.com")
                st_after = gad.load_accounts_state()
                self.assertEqual(st_after["accounts"]["ultra@example.com"]["cooldown_until"], exact_reset)
                gad._prune_in_flight_job(meta["job_id"])
            finally:
                gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE = orig_cache, orig_cfg

    def test_session_focus_guard_borrows_outer_prior_pid_catches_relative_z_order_and_bounces(self):
        actions = []
        released = []

        class FakeAppSvc:
            def AXUIElementCreateApplication(self, pid):
                return pid * 100

        class FakeAX:
            def __init__(self):
                self.app_svc = FakeAppSvc()
                self.front_pid = 10
                # Always-on-top overlay (777) sits at z=0; user app (10) at z=1; Gemini (99) at z=2
                self.windows = [(900, 777), (1, 10), (4, 99)]
                self._bounce_once = False

            def is_trusted(self):
                return True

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
                self.front_pid = pid
                if pid == 10 and self._bounce_once:
                    self._bounce_once = False
                    # Simulate AppKit re-raising Gemini on the next tick after window close
                    self.front_pid = 99
                    self.windows = [(900, 777), (4, 99), (1, 10)]
                elif pid == 10:
                    self.windows = [(900, 777), (1, 10), (4, 99)]
                return True

            def release(self, ref):
                if ref:
                    released.append(ref)

        fake_ax = FakeAX()
        with mock.patch("gemini_app_delegate.native_ax._get_ax", return_value=fake_ax):
            with native_ax.session_focus_guard(99) as outer_fg:
                self.assertIsNotNone(outer_fg)
                self.assertEqual(outer_fg.prior_front_pid, 10)

                # Simulate step 1 AX mutation transiently raising Gemini to frontmost
                with outer_fg.mutating_op():
                    fake_ax.front_pid = 99
                    fake_ax.windows = [(900, 777), (4, 99), (1, 10)]

                # Nested _acquire_focus_guard MUST borrow outer guard (NOT lose prior_front_pid == 10!)
                with native_ax._acquire_focus_guard(fake_ax, 99) as inner_fg:
                    self.assertEqual(inner_fg.prior_front_pid, 10)
                    # Relative z-order check catches Gemini at z=1 (behind overlay 777, above user 10)!
                    fake_ax.front_pid = 10  # Even if keyboard focus returned, Gemini window is still above user!
                    self.assertTrue(inner_fg.restore(only_if_gemini_raised=True))

                # Inner exit must NOT release outer guard's AX handles
                self.assertEqual(released, [])

                # Simulate account switch restarting Gemini with new PID 199
                native_ax.update_active_focus_guard_pid(199)
                self.assertEqual(outer_fg.gemini_pid, 199)
                fake_ax.front_pid = 199
                fake_ax.windows = [(900, 777), (8, 199), (1, 10)]
                self.assertTrue(native_ax.restore_active_focus_guard(only_if_gemini_raised=True))
                self.assertEqual(fake_ax.front_pid, 10)

                # Simulate AppKit bounce-back after window close
                native_ax.update_active_focus_guard_pid(99)
                fake_ax.front_pid = 99
                fake_ax._bounce_once = True
                self.assertTrue(outer_fg.restore_after_window_close(settle_sec=0.08, interval_sec=0.02))
                self.assertEqual(fake_ax.front_pid, 10)

        # Outer exit cleanly releases handles
        self.assertIn(1000, released)
        self.assertIn(1001, released)

    def test_open_panel_localized_aliases_home_pivot_and_consent_sheet_delayed_detach(self):
        # 1. Localized macOS folder aliases & bidi stripping
        self.assertIn("文稿", native_ax._macos_folder_display_aliases("Documents"))
        self.assertIn("Documents", native_ax._macos_folder_display_aliases("文稿"))
        self.assertIn("下载", native_ax._macos_folder_display_aliases("Downloads"))
        self.assertEqual(native_ax._strip_bidi_isolates("\u2068MyFolder\u2069"), "MyFolder")

        # 2. Structured error mappings for consent sheet failures
        self.assertEqual(
            gad._map_native_runtime_error(RuntimeError("FOLDER_NOT_ALLOWED_BY_GEMINI:/System")).code,
            "FOLDER_NOT_ALLOWED_BY_GEMINI",
        )
        self.assertEqual(
            gad._map_native_runtime_error(RuntimeError("FOLDER_AUTHORIZE_PATH_MISMATCH:/tmp/x")).code,
            "FOLDER_AUTHORIZE_PATH_MISMATCH",
        )
        self.assertEqual(
            gad._map_native_runtime_error(RuntimeError("FOLDER_ALLOW_SHEET_STUCK:/tmp/x")).code,
            "FOLDER_ALLOW_SHEET_STUCK",
        )

        # 3. Full NSOpenPanel run exercising:
        #    - Home-subdir Sidebar pivot (open-panel starts in `/Applications`, Home not in Sidebar)
        #    - OKButton returning -25204 on synchronous panel teardown
        #    - Consent AXSheet with "允许" returning -25204
        #    - Delayed auto-attach chip detached on verification retry
        home = Path.home().resolve()
        with tempfile.TemporaryDirectory(dir=str(home)) as td:
            td_rel = Path(td).resolve()
            leaf_dir = td_rel / "sub-proj"
            leaf_dir.mkdir(parents=True)
            td_name = td_rel.name

            class PivotAndConsentAX:
                def __init__(self):
                    self.app_svc = mock.MagicMock()
                    self.app_svc.AXUIElementCreateApplication.side_effect = lambda p: p * 10
                    self.panel_open = False
                    self.sheet_open = False
                    self.where_val = "应用程序"
                    self.where_popup_open = False
                    self.ok_pressed = False
                    self.allow_pressed = False
                    self.detach_count = 0
                    self.read_attempt = 0

                def layer0_windows(self, *, limit=20):
                    return [(1, 99)]

                def get_frontmost_pid(self, windows=None):
                    return 99

                def is_pid_frontmost(self, pid):
                    return True

                def set_timeout(self, el, seconds):
                    return 0

                def retain(self, el):
                    return el

                def release(self, el):
                    return None

                def activate_pid(self, pid):
                    return True

                def _lv_items(self):
                    if self.where_val == home.name:
                        return [td_name]
                    if self.where_val == td_name:
                        return ["sub-proj"]
                    return []

                def attr_str(self, el, name):
                    if el == 20:
                        return {"AXRole": "AXWindow"}.get(name, "")
                    if el == 100:
                        return {"AXRole": "AXWindow", "AXIdentifier": "open-panel"}.get(name, "")
                    if el == 40:
                        return {"AXRole": "AXMenu"}.get(name, "")
                    if el == 42:
                        return {"AXRole": "AXMenuItem", "AXTitle": "添加新文件夹…"}.get(name, "")
                    if el == 110:
                        return {"AXRole": "AXPopUpButton", "AXIdentifier": "where popup", "AXValue": self.where_val}.get(name, "")
                    if el == 111:
                        return {"AXRole": "AXMenu"}.get(name, "")
                    if el == 112:
                        return {"AXRole": "AXMenuItem", "AXTitle": "下载"}.get(name, "")
                    if el == 113:
                        return {"AXRole": "AXMenuItem", "AXTitle": home.name}.get(name, "")
                    if el == 114:
                        return {"AXRole": "AXMenuItem", "AXTitle": "用户"}.get(name, "")
                    if el == 115:
                        return {"AXRole": "AXMenuItem", "AXTitle": "Macintosh HD"}.get(name, "")
                    if el == 120:
                        return {"AXRole": "AXOutline", "AXIdentifier": "Sidebar"}.get(name, "")
                    if el == 121:
                        return {"AXRole": "AXRow"}.get(name, "")
                    if el == 122:
                        return {"AXRole": "AXTextField", "AXValue": "下载"}.get(name, "")
                    if el == 130:
                        return {"AXRole": "AXOutline", "AXIdentifier": "ListView"}.get(name, "")
                    if el == 140:
                        return {"AXRole": "AXButton", "AXIdentifier": "OKButton", "AXTitle": "选择文件夹"}.get(name, "")
                    if el == 141:
                        return {"AXRole": "AXButton", "AXIdentifier": "CancelButton", "AXTitle": "取消"}.get(name, "")
                    if el == 600:
                        return {"AXRole": "AXSheet"}.get(name, "")
                    if el == 601:
                        return {"AXRole": "AXStaticText", "AXValue": f"要允许 Gemini 访问\u2068{leaf_dir}\u2069中的文件吗？"}.get(name, "")
                    if el == 602:
                        return {"AXRole": "AXButton", "AXIdentifier": "action-button-1", "AXDescription": "允许"}.get(name, "")
                    if 200 <= el < 300:
                        return {"AXRole": "AXRow"}.get(name, "")
                    if 300 <= el < 400:
                        return {"AXRole": "AXCell"}.get(name, "")
                    if 400 <= el < 500:
                        items = self._lv_items()
                        idx = el - 400
                        return {"AXRole": "AXTextField", "AXValue": items[idx] if 0 <= idx < len(items) else ""}.get(name, "")
                    return ""

                def attr_bool(self, el, name):
                    if name == "AXEnabled":
                        return True
                    return False

                def attr_children(self, el, name="AXChildren"):
                    if el == 10 and name == "AXWindows":
                        return [20, 100] if self.panel_open else [20]
                    if el == 20:
                        return [600] if self.sheet_open else []
                    if el == 40:
                        return [42]
                    if el == 100:
                        return [110, 120, 130, 140, 141]
                    if el == 110:
                        return [111] if self.where_popup_open else []
                    if el == 111:
                        if self.where_val == "下载":
                            return [112, 113, 114, 115]
                        return [115]
                    if el == 120 and name in ("AXRows", "AXChildren"):
                        return [121]
                    if el == 121:
                        return [122]
                    if el == 130 and name in ("AXRows", "AXChildren"):
                        return [200 + i for i in range(len(self._lv_items()))]
                    if 200 <= el < 300:
                        return [300 + (el - 200)]
                    if 300 <= el < 400:
                        return [400 + (el - 300)]
                    if el == 600:
                        return [601, 602]
                    return []

                def set_bool_attr(self, el, name, val):
                    if el == 121 and name == "AXSelected" and val:
                        self.where_val = "下载"
                        return 0
                    return 0

                def perform_action(self, el, action):
                    if el == 42 and action == "AXPress":
                        self.panel_open = True
                        return 0
                    if el == 110 and action == "AXPress":
                        self.where_popup_open = True
                        return 0
                    if el == 113 and action == "AXPress":
                        self.where_val = home.name
                        self.where_popup_open = False
                        return 0
                    if el == 111 and action == "AXCancel":
                        self.where_popup_open = False
                        return 0
                    if 400 <= el < 500 and action == "AXOpen":
                        items = self._lv_items()
                        idx = el - 400
                        if 0 <= idx < len(items):
                            self.where_val = items[idx]
                        return 0
                    if el == 140 and action == "AXPress":
                        self.ok_pressed = True
                        self.panel_open = False
                        self.sheet_open = True
                        return -25204  # Simulate synchronous XPC teardown code
                    if el == 602 and action == "AXPress":
                        self.allow_pressed = True
                        self.sheet_open = False
                        return -25204  # Simulate synchronous sheet teardown code
                    return 0

            fake_ax = PivotAndConsentAX()
            sess = gad._make_native_session(99)
            sess._ax = fake_ax
            sess._app = 10
            sess._win = 20
            sess.prepare_new_view = lambda mode="task": False
            sess.restore_sidebar = lambda we_opened: None
            sess.dismiss_open_menu_if_any = lambda: False
            sess.dismiss_open_popover_if_any = lambda: False
            sess.find_folder_chip = lambda: (30, "文件夹", False)

            def _fake_detach():
                fake_ax.detach_count += 1

            def _fake_read_folders():
                fake_ax.read_attempt += 1
                # Simulate delayed auto-attach hiding item on attempt 1, then appearing on attempt 2 after detach
                if fake_ax.read_attempt == 1:
                    return []
                return [{"name": "sub-proj", "path": str(leaf_dir), "resolved_path": str(leaf_dir)}]

            def _fake_with_menu(find_btn, missing_code, empty_code, collect_fn, cleanup_fn, on_open_fn, attempts=2):
                entries = collect_fn(40)
                try:
                    return on_open_fn(40, entries)
                finally:
                    cleanup_fn(entries)

            sess._detach_existing_folders_if_any = _fake_detach
            sess.read_authorized_folders = _fake_read_folders
            sess._with_open_button_menu = _fake_with_menu

            res = sess.authorize_folder_via_open_panel(leaf_dir)
            self.assertTrue(res["added"])
            self.assertTrue(fake_ax.ok_pressed)
            self.assertTrue(fake_ax.allow_pressed)
            self.assertGreaterEqual(fake_ax.detach_count, 2)
            self.assertEqual(res["target_path"], str(leaf_dir))

    def test_p0_cooldown_expired_account_recovers_end_to_end_and_lazy_off_honors_explicit_account(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            orig_cache, orig_cfg = gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"
                now = time.time()

                # 1. P0-1: Ultra hit 100% earlier, cooldown_until has NOW EXPIRED while Pro is active.
                #    rank_accounts() MUST mark Ultra eligible + needs_quota_recheck=True,
                #    switch idle Pro -> Ultra, and confirm live reset via force_refresh=True!
                gad.save_accounts_state(
                    {
                        "active_account": "pro@example.com",
                        "known_accounts": ["ultra@example.com", "pro@example.com"],
                        "accounts": {
                            "ultra@example.com": {
                                "email": "ultra@example.com",
                                "tier": "ultra",
                                "cooldown_until": now - 120,
                                "cooldown_reason": "quota_threshold_reached",
                                "quota": {
                                    "current_used_pct": 100,
                                    "current_resets_at_ts": now - 120,
                                    "weekly_used_pct": 40,
                                    "credits_remaining": 0,
                                    "fetched_at": now - 3600,
                                },
                            },
                            "pro@example.com": {
                                "email": "pro@example.com",
                                "tier": "pro",
                                "quota": {"current_used_pct": 10, "weekly_used_pct": 5, "credits_remaining": 0, "fetched_at": now - 300},
                            },
                        },
                    }
                )
                ranked_rec = gad.rank_accounts(
                    ["ultra@example.com", "pro@example.com"],
                    state=gad.load_accounts_state(),
                    config=gad.load_accounts_config(),
                    quota_threshold=95,
                    now_ts=now,
                )
                self.assertEqual(ranked_rec[0]["email"], "ultra@example.com")
                self.assertTrue(ranked_rec[0]["eligible"])
                self.assertTrue(ranked_rec[0]["needs_quota_recheck"])

                fresh_reset_q = {
                    "current_used_pct": 0,
                    "weekly_used_pct": 40,
                    "credits_remaining": 0,
                    "fetched_at": now,
                }
                with mock.patch.object(cua, "find_gemini_window", return_value=(101, 202, {"on_current_space": True})), \
                     mock.patch(
                         "gemini_app_delegate.cli._discover_accounts_unlocked",
                         return_value={"active_account": "pro@example.com", "accounts": ["ultra@example.com", "pro@example.com"]},
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._inspect_active_tasks_unlocked",
                         return_value={"has_active_task": False, "has_stop_button": False, "active_conversations": []},
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._switch_account_unlocked",
                         return_value=(
                             303,
                             404,
                             {"on_current_space": True},
                             {"switched": True, "active_account": "ultra@example.com", "accounts": ["ultra@example.com", "pro@example.com"]},
                         ),
                     ) as m_sw_back, \
                     mock.patch(
                         "gemini_app_delegate.cli._read_usage_limits_unlocked",
                         return_value=fresh_reset_q,
                     ) as m_recheck, \
                     mock.patch(
                         "gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked",
                         return_value={
                             "backend": "native_ax",
                             "mounted_folders": [],
                             "model_selection_info": {"selected_model": "neon"},
                             "window_title": "Gemini",
                             "started": True,
                             "conversation_id": "c_ultra_recovered",
                             "active_account": "ultra@example.com",
                         },
                     ):
                    meta_rec = gad.dispatch_task(
                        cua,
                        prompt="Check recovery",
                        workdir=td_path,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="ask",
                        model="neon",
                        account="auto",
                    )
                m_sw_back.assert_called_once()
                m_recheck.assert_called_once()
                self.assertTrue(m_recheck.call_args[1]["force_refresh"])
                self.assertEqual(meta_rec["account"], "ultra@example.com")
                st_rec_after = gad.load_accounts_state()
                self.assertIsNone(st_rec_after["accounts"]["ultra@example.com"].get("cooldown_until"))
                self.assertEqual(st_rec_after["accounts"]["ultra@example.com"]["quota"]["current_used_pct"], 0)
                gad._prune_in_flight_job(meta_rec["job_id"])

                # 2. P1-1: `--lazy-quota off` MUST be honored even when explicit `--account <email>` is passed!
                gad.update_or_inspect_accounts_config(lazy_quota_check=False)
                gad.save_accounts_state(
                    {
                        "active_account": "ultra@example.com",
                        "known_accounts": ["ultra@example.com"],
                        "accounts": {
                            "ultra@example.com": {
                                "email": "ultra@example.com",
                                "tier": "ultra",
                                "quota": {"current_used_pct": 10, "weekly_used_pct": 5, "credits_remaining": 0, "fetched_at": now - 3600},
                            }
                        },
                    }
                )
                with mock.patch.object(cua, "find_gemini_window", return_value=(101, 202, {"on_current_space": True})), \
                     mock.patch(
                         "gemini_app_delegate.cli._discover_accounts_unlocked",
                         return_value={"active_account": "ultra@example.com", "accounts": ["ultra@example.com"]},
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._inspect_active_tasks_unlocked",
                         return_value={"has_active_task": False, "has_stop_button": False, "active_conversations": []},
                     ), \
                     mock.patch(
                         "gemini_app_delegate.cli._read_usage_limits_unlocked",
                         return_value={"current_used_pct": 12, "weekly_used_pct": 6, "credits_remaining": 0, "fetched_at": now},
                     ) as m_non_lazy, \
                     mock.patch(
                         "gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked",
                         return_value={
                             "backend": "native_ax",
                             "mounted_folders": [],
                             "model_selection_info": {"selected_model": "neon"},
                             "window_title": "Gemini",
                             "started": True,
                             "conversation_id": "c_explicit_non_lazy",
                             "active_account": "ultra@example.com",
                         },
                     ):
                    meta_nl = gad.dispatch_task(
                        cua,
                        prompt="Check explicit non-lazy",
                        workdir=td_path,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="ask",
                        account="ultra@example.com",
                    )
                m_non_lazy.assert_called_once()
                gad._prune_in_flight_job(meta_nl["job_id"])
            finally:
                gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE = orig_cache, orig_cfg

    def test_p1_consent_sheet_rejects_same_leaf_different_parent_and_disclosing_stops_at_sibling_level(self):
        with tempfile.TemporaryDirectory() as td:
            root_dir = Path(td).resolve()
            want_dir = root_dir / "dev" / "app"
            wrong_dir = root_dir / "other" / "app"
            want_dir.mkdir(parents=True)
            wrong_dir.mkdir(parents=True)

            # 1. P1-5: Consent AXSheet displaying full path `/.../other/app` while requesting `/.../dev/app`
            #    MUST reject with FOLDER_AUTHORIZE_PATH_MISMATCH and press Cancel!
            class MismatchSheetAX:
                def __init__(self):
                    self.app_svc = mock.MagicMock()
                    self.app_svc.AXUIElementCreateApplication.side_effect = lambda p: p * 10
                    self.panel_open = False
                    self.sheet_open = False
                    self.where_val = "TempRoot"
                    self.cancel_sheet_pressed = False
                    self.allow_pressed = False

                def layer0_windows(self, *, limit=20):
                    return [(1, 99)]

                def get_frontmost_pid(self, windows=None):
                    return 99

                def is_pid_frontmost(self, pid):
                    return True

                def set_timeout(self, el, seconds):
                    return 0

                def retain(self, el):
                    return el

                def release(self, el):
                    return None

                def activate_pid(self, pid):
                    return True

                def _lv(self):
                    if self.where_val == "TempRoot":
                        return ["dev"]
                    if self.where_val == "dev":
                        return ["app"]
                    return []

                def attr_str(self, el, name):
                    if el == 20:
                        return {"AXRole": "AXWindow"}.get(name, "")
                    if el == 100:
                        return {"AXRole": "AXWindow", "AXIdentifier": "open-panel"}.get(name, "")
                    if el == 40:
                        return {"AXRole": "AXMenu"}.get(name, "")
                    if el == 42:
                        return {"AXRole": "AXMenuItem", "AXTitle": "Add new folder..."}.get(name, "")
                    if el == 110:
                        return {"AXRole": "AXPopUpButton", "AXIdentifier": "where popup", "AXValue": self.where_val}.get(name, "")
                    if el == 120:
                        return {"AXRole": "AXOutline", "AXIdentifier": "Sidebar"}.get(name, "")
                    if el == 121:
                        return {"AXRole": "AXRow"}.get(name, "")
                    if el == 122:
                        return {"AXRole": "AXTextField", "AXValue": "TempRoot"}.get(name, "")
                    if el == 130:
                        return {"AXRole": "AXOutline", "AXIdentifier": "ListView"}.get(name, "")
                    if el == 140:
                        return {"AXRole": "AXButton", "AXIdentifier": "OKButton", "AXTitle": "Open"}.get(name, "")
                    if el == 141:
                        return {"AXRole": "AXButton", "AXIdentifier": "CancelButton", "AXTitle": "Cancel"}.get(name, "")
                    if el == 600:
                        return {"AXRole": "AXSheet"}.get(name, "")
                    if el == 601:
                        return {"AXRole": "AXStaticText", "AXValue": f"Allow Gemini to access files in {wrong_dir}?"}.get(name, "")
                    if el == 602:
                        return {"AXRole": "AXButton", "AXIdentifier": "action-button-1", "AXDescription": "Allow"}.get(name, "")
                    if el == 603:
                        return {"AXRole": "AXButton", "AXIdentifier": "action-button-2", "AXDescription": "Cancel"}.get(name, "")
                    if 200 <= el < 300:
                        return {"AXRole": "AXRow"}.get(name, "")
                    if 300 <= el < 400:
                        return {"AXRole": "AXCell"}.get(name, "")
                    if 400 <= el < 500:
                        items = self._lv()
                        idx = el - 400
                        return {"AXRole": "AXTextField", "AXValue": items[idx] if 0 <= idx < len(items) else ""}.get(name, "")
                    return ""

                def attr_bool(self, el, name):
                    return True if name == "AXEnabled" else False

                def attr_children(self, el, name="AXChildren"):
                    if el == 10 and name == "AXWindows":
                        return [20, 100] if self.panel_open else [20]
                    if el == 20:
                        return [600] if self.sheet_open else []
                    if el == 40:
                        return [42]
                    if el == 100:
                        return [110, 120, 130, 140, 141]
                    if el == 120 and name in ("AXRows", "AXChildren"):
                        return [121]
                    if el == 121:
                        return [122]
                    if el == 130 and name in ("AXRows", "AXChildren"):
                        return [200 + i for i in range(len(self._lv()))]
                    if 200 <= el < 300:
                        return [300 + (el - 200)]
                    if 300 <= el < 400:
                        return [400 + (el - 300)]
                    if el == 600:
                        return [601, 602, 603]
                    return []

                def set_bool_attr(self, el, name, val):
                    return 0

                def perform_action(self, el, action):
                    if el == 42 and action == "AXPress":
                        self.panel_open = True
                        return 0
                    if 400 <= el < 500 and action == "AXOpen":
                        items = self._lv()
                        idx = el - 400
                        if 0 <= idx < len(items):
                            self.where_val = items[idx]
                        return 0
                    if el == 140 and action == "AXPress":
                        self.panel_open = False
                        self.sheet_open = True
                        return 0
                    if el == 603 and action == "AXPress":
                        self.cancel_sheet_pressed = True
                        self.sheet_open = False
                        return 0
                    if el == 602 and action == "AXPress":
                        self.allow_pressed = True
                        self.sheet_open = False
                        return 0
                    return 0

            mm_ax = MismatchSheetAX()
            sess = gad._make_native_session(99)
            sess._ax = mm_ax
            sess._app = 10
            sess._win = 20
            sess.prepare_new_view = lambda mode="task": False
            sess.restore_sidebar = lambda we_opened: None
            sess.dismiss_open_menu_if_any = lambda: False
            sess.dismiss_open_popover_if_any = lambda: False
            sess.find_folder_chip = lambda: (30, "Folders", False)
            sess._with_open_button_menu = lambda f, m, e, col, rel, on_open, attempts=2: on_open(40, col(40))

            with mock.patch(
                "gemini_app_delegate.native_ax._open_panel_candidate_roots",
                return_value=[(root_dir, ("TempRoot",))],
            ):
                with self.assertRaises(RuntimeError) as ctx_mm:
                    sess.authorize_folder_via_open_panel(want_dir)
            self.assertTrue(str(ctx_mm.exception).startswith("FOLDER_AUTHORIZE_PATH_MISMATCH:"))
            self.assertTrue(mm_ax.cancel_sheet_pressed)
            self.assertFalse(mm_ax.allow_pressed)

            # 2. P1-6: `_find_listview_row_by_name` stops scanning when `AXDisclosureLevel <= parent_level`
            #    so an empty `proj-a` (level 0) never bleeds into sibling `proj-b/docs` (level 0 -> level 1)!
            class LevelScopedAX:
                # Rows: 200='proj-a'(lvl=0), 201='proj-b'(lvl=0), 202='docs'(lvl=1)
                def attr_str(self, el, name):
                    if el == 130:
                        return {"AXRole": "AXOutline", "AXIdentifier": "ListView"}.get(name, "")
                    if el in (200, 201, 202):
                        return {"AXRole": "AXRow"}.get(name, "")
                    if el == 300:
                        return {"AXRole": "AXTextField", "AXValue": "proj-a"}.get(name, "")
                    if el == 301:
                        return {"AXRole": "AXTextField", "AXValue": "proj-b"}.get(name, "")
                    if el == 302:
                        return {"AXRole": "AXTextField", "AXValue": "docs"}.get(name, "")
                    return ""

                def attr_int(self, el, name):
                    if name == "AXDisclosureLevel":
                        return {200: 0, 201: 0, 202: 1}.get(el)
                    return None

                def attr_children(self, el, name="AXChildren"):
                    if el == 100:
                        return [130]
                    if el == 130 and name in ("AXRows", "AXChildren"):
                        return [200, 201, 202]
                    if el in (200, 201, 202) and name == "AXChildren":
                        return [el + 100]
                    return []

                def retain(self, el):
                    return el

                def release(self, el):
                    return None

            lvl_sess = gad._make_native_session(99)
            lvl_sess._ax = LevelScopedAX()
            # Searching under proj-a (idx=0, level=0) starting at min_row_index=1 must stop at proj-b (level=0)
            self.assertIsNone(
                lvl_sess._find_listview_row_by_name(100, "docs", min_row_index=1, parent_disclosure_level=0)
            )
            # Searching under proj-b (idx=1, level=0) starting at min_row_index=2 finds docs (level=1)
            hit_b = lvl_sess._find_listview_row_by_name(100, "docs", min_row_index=2, parent_disclosure_level=0)
            self.assertIsNotNone(hit_b)
            self.assertEqual(hit_b[0], 202)

    def test_derive_task_title_and_dispatch_prompt_heading_cli_and_mcp(self):
        wd = Path("/tmp/my-awesome-repo")
        # Auto-derived zh prompt strips paths & polite prefixes and prefixes [project]
        t_zh = gad.derive_task_title(
            "请对当前 /tmp/my-awesome-repo 未提交工作区代码做一次严格审查。\n第二行详情",
            workdir=wd,
        )
        self.assertTrue(t_zh.startswith("[my-awesome-repo] "))
        self.assertIn("未提交工作区代码做一次严格审查", t_zh)
        self.assertNotIn("/tmp/", t_zh)

        # Auto-derived markdown heading prompt
        t_md = gad.derive_task_title(
            "# Settings Layout Redesign\nPlease update all rows.",
            workdir=Path("/tmp/ProjectA"),
        )
        self.assertEqual(t_md, "[ProjectA] Settings Layout Redesign")

        # Explicit title adds project tag once if not already present
        t_exp = gad.derive_task_title("long prompt body", workdir=wd, explicit_title="Fix FocusGuard race")
        self.assertEqual(t_exp, "[my-awesome-repo] Fix FocusGuard race")
        t_exp2 = gad.derive_task_title("long prompt body", workdir=wd, explicit_title="[my-awesome-repo] Already tagged")
        self.assertEqual(t_exp2, "[my-awesome-repo] Already tagged")

        # build_dispatch_prompt puts title cleanly on line 1 (backwards-compatible when omitted)
        dp_with = gad.build_dispatch_prompt(Path("/tmp/t.md"), Path("/tmp/r.md"), "zh", title=t_exp)
        self.assertTrue(dp_with.startswith("[my-awesome-repo] Fix FocusGuard race\n\n请直接读取"))
        dp_plain = gad.build_dispatch_prompt(Path("/tmp/t.md"), Path("/tmp/r.md"), "en")
        self.assertTrue(dp_plain.startswith("Read `/tmp/t.md`"))

        # CLI `--title` and MCP `title` wiring
        parser = gad.build_parser()
        r_args = parser.parse_args(["run", "--title", "Audit Quota Router", "--prompt", "Inspect code"])
        self.assertEqual(r_args.title, "Audit Quota Router")

        fake_cua = gad.CuaClient(binary="/usr/bin/true")
        with mock.patch("gemini_app_delegate.cli.CuaClient", return_value=fake_cua), mock.patch(
            "gemini_app_delegate.cli.dispatch_task",
            return_value={"job_id": "gem-title-test", "title": "[app] Audit Quota Router", "status": "running"},
        ) as m_disp:
            out_mcp = gad._handle_mcp_tool(
                "gemini_app_delegate",
                {"prompt": "Inspect code", "title": "Audit Quota Router", "wait": False},
            )
        self.assertEqual(out_mcp["title"], "[app] Audit Quota Router")
        self.assertEqual(m_disp.call_args[1]["title"], "Audit Quota Router")


class TestCrossSpaceMenuReuseAndConcurrencyLimit(unittest.TestCase):
    def test_find_open_menu_searches_app_windows_children_and_skips_menubar(self):
        # Window 20 (self.win) has NO AXMenu; popup AXWindow 30 under AXApplication hosts AXMenu 31;
        # AXMenuBar 50 contains AXMenu 51 which MUST ALWAYS be skipped.
        tree = {
            10: ("AXApplication", "", "", [], [20, 30], [20, 30, 50]),
            20: ("AXWindow", "", "Gemini", [], [], []),
            30: ("AXWindow", "AXSystemFloatingWindow", "", [], [], [31]),
            31: ("AXMenu", "", "", [], [], [32]),
            32: ("AXMenuItem", "", "ProjectA", "~/dev/ProjectA", [], []),
            50: ("AXMenuBar", "", "", [], [], [51]),
            51: ("AXMenu", "", "", [], [], [52]),
            52: ("AXMenuItem", "", "File", "", [], []),
        }

        class CrossWindowMenuAX:
            def attr_str(self, el, name):
                role, subrole, title, val, _, _ = tree[el]
                return {"AXRole": role, "AXSubrole": subrole, "AXTitle": title, "AXValue": val}.get(name, "")

            def attr_children(self, el, name="AXChildren"):
                if name == "AXWindows":
                    return list(tree[el][4])
                return list(tree[el][5])

            def attr_raw(self, el, name):
                return None

            def retain(self, el):
                return el

            def release(self, el):
                return None

            def equal(self, a, b):
                return a == b

        sess = gad._make_native_session(99)
        sess._ax = CrossWindowMenuAX()
        sess._app = 10
        sess._win = 20

        menu = sess.find_open_menu()
        self.assertEqual(menu, 31)

        # Also verify direct AXApplication.AXChildren menu discovery when AXWindows only has self.win
        tree[10] = ("AXApplication", "", "", [], [20], [50, 20, 60])
        tree[60] = ("AXMenu", "", "", [], [], [61])
        tree[61] = ("AXMenuItem", "", "ProjectA", "~/dev/ProjectA", [], [])
        self.assertEqual(sess.find_open_menu(), 60)

        # Verify menubar AXMenu 51 is never returned when no popup menu exists
        tree[10] = ("AXApplication", "", "", [], [20], [50, 20])
        self.assertIsNone(sess.find_open_menu())

        # Verify trigger-nested AXMenu is found immediately
        tree[70] = ("AXMenuButton", "", "Folders", "", [], [71])
        tree[71] = ("AXMenu", "", "", [], [], [72])
        tree[72] = ("AXMenuItem", "", "ProjectA", "~/dev/ProjectA", [], [])
        self.assertEqual(sess.find_open_menu(trigger=70), 71)

    def test_with_open_button_menu_recovers_from_transient_empty_menu_shell(self):
        # First poll returns empty AXMenu 80; second poll returns populated AXMenu 31 in sibling AXWindow 30.
        class TransientEmptyAX:
            def __init__(self):
                self.polls = 0
                self.released = []
                self.cancelled = []

            def set_timeout(self, el, sec):
                return 0

            def retain(self, el):
                return el

            def release(self, el):
                self.released.append(el)

            def attr_str(self, el, name):
                if el == 99:
                    return {"AXRole": "AXButton"}.get(name, "")
                if el in (80, 31):
                    return {"AXRole": "AXMenu"}.get(name, "")
                return ""

            def attr_children(self, el, name="AXChildren"):
                return []

            def perform_action(self, el, action):
                if el == 99 and action == "AXPress":
                    time.sleep(0.05)
                    return 0
                if action == "AXCancel":
                    self.cancelled.append(el)
                return 0

        fake_ax = TransientEmptyAX()
        sess = gad._make_native_session(99)
        sess._ax = fake_ax
        sess._app = 10
        sess._win = 20

        def _fake_find_menu(*, trigger=None):
            fake_ax.polls += 1
            return 80 if fake_ax.polls == 1 else 31

        sess.find_open_menu = _fake_find_menu
        with mock.patch("gemini_app_delegate.native_ax._acquire_focus_guard") as m_fg:
            m_fg.return_value.__enter__.return_value = mock.MagicMock()
            res = sess._with_open_button_menu(
                lambda: 99,
                "MISSING",
                "EMPTY",
                lambda m: [("ProjectA", 32)] if m == 31 else [],
                lambda entries: None,
                lambda m, entries: (m, entries[0][0]),
                attempts=1,
            )
        self.assertEqual(res, (31, "ProjectA"))
        self.assertIn(80, fake_ax.released)

    def test_cua_read_open_menu_elements_scans_sibling_popup_windows(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        main_els = [{"role": "AXWindow", "title": "Gemini"}, {"role": "AXButton", "label": "文件夹", "element_token": "s1:1"}]
        popup_els = [
            {"role": "AXMenu", "element_token": "p1:1"},
            {"role": "AXMenuItem", "title": "ProjectA", "value": "~/dev/ProjectA", "enabled": True, "element_token": "p1:2"},
        ]

        def fake_get_elements(pid, wid, **kwargs):
            if wid == 200:
                return {"elements": main_els, "truncated": False}
            if wid == 300:
                return {"elements": popup_els, "truncated": False}
            return {"elements": [], "truncated": False}

        with mock.patch.object(cua, "get_elements", side_effect=fake_get_elements), mock.patch.object(
            cua,
            "call",
            return_value={
                "windows": [
                    {"pid": 100, "window_id": 200, "layer": 0},
                    {"pid": 100, "window_id": 300, "layer": 101},
                ]
            },
        ):
            els, menu_wid, checked = gad._cua_read_open_menu_elements(cua, 100, 200)

        self.assertEqual(menu_wid, 300)
        self.assertEqual(checked, [300])
        items = gad.parse_folder_menu_items(els)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "ProjectA")

    def test_list_sidebar_conversations_reads_inline_and_skips_empty_and_duplicates(self):
        class VirtualSidebarAX:
            def __init__(self):
                self.node_calls = {}

            def attr_str(self, el, name):
                # Simulate virtualized button 11 losing its AXIdentifier if queried a second time
                self.node_calls[(el, name)] = self.node_calls.get((el, name), 0) + 1
                if el == 20:
                    return {"AXRole": "AXWindow"}.get(name, "")
                if el == 21:
                    return {"AXRole": "AXOutline"}.get(name, "")
                if el == 11:
                    if name == "AXIdentifier":
                        return "sidebar.conversation.c_live1" if self.node_calls[(el, name)] == 1 else ""
                    return {"AXRole": "AXButton", "AXDescription": "“ProjectA 审查”，进行中"}.get(name, "")
                if el == 12:
                    return {
                        "AXRole": "AXButton",
                        "AXIdentifier": "sidebar.conversation.c_live1",
                        "AXDescription": "duplicate",
                    }.get(name, "")
                if el == 13:
                    return {"AXRole": "AXButton", "AXIdentifier": "sidebar.conversation.   "}.get(name, "")
                if el == 14:
                    return {
                        "AXRole": "AXButton",
                        "AXIdentifier": "sidebar.conversation.c_idle2",
                        "AXDescription": "ProjectA 文档整理",
                    }.get(name, "")
                return ""

            def attr_bool(self, el, name):
                return el == 14 if name == "AXSelected" else False

            def attr_children(self, el, name="AXChildren"):
                if el == 20:
                    return [21]
                if el == 21:
                    return [11, 12, 13, 14]
                return []

            def release(self, el):
                return None

        sess = gad._make_native_session(99)
        sess._ax = VirtualSidebarAX()
        sess._win = 20
        rows = sess.list_sidebar_conversations()
        self.assertEqual([r["conversation_id"] for r in rows], ["c_live1", "c_idle2"])
        self.assertTrue(rows[0]["in_progress"])
        self.assertFalse(rows[1]["in_progress"])
        self.assertTrue(rows[1]["selected"])

    def test_reuse_verification_helpers_and_native_verify_reused_conversation(self):
        auth = [
            {"name": "ProjectA", "path": "~/dev/ProjectA", "resolved_path": str(Path("~/dev/ProjectA").expanduser().resolve())},
            {"name": "ProjectB", "path": "~/dev/ProjectB", "resolved_path": str(Path("~/dev/ProjectB").expanduser().resolve())},
            {"name": "plan", "path": "~/dev/plan", "resolved_path": str(Path("~/dev/plan").expanduser().resolve())},
            {"name": "dev", "path": "~/dev", "resolved_path": str(Path("~/dev").expanduser().resolve())},
        ]
        project_a = Path("~/dev/ProjectA").expanduser().resolve()

        # Generic title allowed; conflicting sibling project blocked; substring false positive ("explanation") ignored
        self.assertIsNone(native_ax.detect_conflicting_project_in_title("Gemini - 任务文件执行与结果输出", project_a, auth))
        self.assertIsNone(native_ax.detect_conflicting_project_in_title("Gemini - Architecture explanation", project_a, auth))
        self.assertIsNone(native_ax.detect_conflicting_project_in_title("Gemini - ProjectA V2 review", project_a, auth))
        self.assertEqual(native_ax.detect_conflicting_project_in_title("Gemini - ProjectB 音频模块开发", project_a, auth), "ProjectB")

        # Chip matching
        self.assertEqual(native_ax.folder_chip_matches_workdir("ProjectA", "ProjectA", True, project_a, auth), (True, "ProjectA"))
        self.assertEqual(native_ax.folder_chip_matches_workdir("dev", "dev", True, project_a, auth), (True, "dev"))
        self.assertEqual(native_ax.folder_chip_matches_workdir("文件夹", "", False, project_a, auth), (False, "not_mounted"))
        self.assertEqual(native_ax.folder_chip_matches_workdir("ProjectB", "ProjectB", True, project_a, auth), (False, "mismatch:ProjectB"))

        # Native verify_reused_conversation blocks wrong title, wrong folder, missing chip, and busy thread
        sess = gad._make_native_session(99)
        sess._win = 20

        def _make_fake_ax(win_title, chip_help, has_stop=False):
            ax = mock.MagicMock()
            ax.attr_str.side_effect = lambda el, attr: (
                win_title if (el == 20 and attr == "AXTitle") else (chip_help if attr == "AXHelp" else "")
            )
            ax.release.return_value = None
            return ax

        sess._ax = _make_fake_ax("Gemini - 任务文件执行与结果输出", "ProjectA")
        sess.select_conversation = lambda cid: (
            True,
            {"conversation_id": "c_ok", "description": "ProjectA 任务", "in_progress": False, "_switched": False},
            False,
        )
        sess.find_folder_chip = lambda: (55, "ProjectA", True)
        sess._find_button = lambda **kw: None
        ok_res = sess.verify_reused_conversation(
            "sidebar.conversation.c_ok", mode="task", target_workdir=project_a, authorized_folders=auth
        )
        self.assertEqual(ok_res["conversation_id"], "c_ok")
        self.assertEqual(ok_res["matched_chip"], "ProjectA")

        # Wrong project title
        sess._ax = _make_fake_ax("Gemini - ProjectB 音频加固", "ProjectA")
        with self.assertRaises(RuntimeError) as ctx_t:
            sess.verify_reused_conversation("c_ok", mode="task", target_workdir=project_a, authorized_folders=auth)
        self.assertTrue(str(ctx_t.exception).startswith("REUSE_TITLE_PROJECT_MISMATCH:c_ok:ProjectB:"))

        # Wrong folder chip
        sess._ax = _make_fake_ax("Gemini - ProjectA 任务", "ProjectB")
        sess.find_folder_chip = lambda: (55, "ProjectB", True)
        with self.assertRaises(RuntimeError) as ctx_f:
            sess.verify_reused_conversation("c_ok", mode="task", target_workdir=project_a, authorized_folders=auth)
        self.assertEqual(str(ctx_f.exception), "REUSE_FOLDER_MISMATCH:c_ok:mismatch:ProjectB")

        # No folder chip mounted
        sess.find_folder_chip = lambda: (55, "文件夹", False)
        with self.assertRaises(RuntimeError) as ctx_nm:
            sess.verify_reused_conversation("c_ok", mode="task", target_workdir=project_a, authorized_folders=auth)
        self.assertEqual(str(ctx_nm.exception), "REUSE_FOLDER_NOT_MOUNTED:c_ok")

        # Busy thread (stop_button visible)
        sess.find_folder_chip = lambda: (55, "ProjectA", True)
        sess._find_button = lambda **kw: 77
        with self.assertRaises(RuntimeError) as ctx_b:
            sess.verify_reused_conversation("c_ok", mode="task", target_workdir=project_a, authorized_folders=auth)
        self.assertEqual(str(ctx_b.exception), "CONVERSATION_BUSY:c_ok")

    def test_concurrency_limit_preflight_blocks_before_filling_composer(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            orig_cache, orig_cfg = gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"

                busy_rows = [
                    {"conversation_id": f"c_run{i}", "description": f"任务 {i}，进行中", "selected": i == 0, "in_progress": True}
                    for i in range(15)
                ]

                class FullNativeSession:
                    def __init__(self):
                        self.prep_called = False
                        self.submit_called = False

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        pass

                    def _find_account_menu_button(self):
                        return None

                    def ensure_sidebar_open(self):
                        return True

                    def list_sidebar_conversations(self):
                        return busy_rows

                    def prepare_new_view(self, mode="task"):
                        self.prep_called = True
                        return False

                    def insert_prompt_and_submit(self, prompt):
                        self.submit_called = True
                        return ("Gemini", True)

                    def dismiss_open_popover_if_any(self):
                        return False

                    def dismiss_open_menu_if_any(self):
                        return False

                    def restore_sidebar(self, we_opened):
                        self.restored_sidebar = we_opened

                fake_nax = FullNativeSession()
                with mock.patch.object(cua, "find_gemini_window", return_value=(123, 456, {"on_current_space": True})), \
                     mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True), \
                     mock.patch("gemini_app_delegate.cli._make_native_session", return_value=fake_nax):
                    with self.assertRaises(gad.DelegateError) as ctx:
                        gad.dispatch_task(
                            cua,
                            prompt="Should fail fast",
                            workdir=td_path,
                            extra_folders=[],
                            context_files=[],
                            result_file=None,
                            direct_edit=False,
                            allow_home=False,
                            caller="test",
                            mode="task",
                        )

                self.assertEqual(gad.DEFAULT_MAX_CONCURRENT_TASKS, 15)
                self.assertEqual(ctx.exception.code, "CONCURRENCY_LIMIT_REACHED")
                self.assertEqual(ctx.exception.details["active_count"], 15)
                self.assertEqual(ctx.exception.details["max_concurrent"], 15)
                self.assertEqual(ctx.exception.details["stage"], "preflight")
                self.assertIn("15 concurrent running tasks", str(ctx.exception))
                self.assertFalse(fake_nax.prep_called)
                self.assertFalse(fake_nax.submit_called)
                self.assertTrue(fake_nax.restored_sidebar)
                self.assertEqual(gad._load_active_in_flight_jobs(), [])

                # 5 active tasks must pass the default limit (15), while accounts.json override=4 still blocks.
                five_rows = busy_rows[:5]
                gad._raise_if_concurrency_limit_reached(
                    five_rows,
                    max_concurrent=gad._resolve_max_concurrent(None, gad.load_accounts_config()),
                    account=None,
                    mode="task",
                )
                gad.ACCOUNTS_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
                gad.ACCOUNTS_CONFIG_FILE.write_text(json.dumps({"max_concurrent_tasks": 4}), encoding="utf-8")
                self.assertEqual(gad._resolve_max_concurrent(None, gad.load_accounts_config()), 4)
                with self.assertRaises(gad.DelegateError) as ctx_override:
                    gad._raise_if_concurrency_limit_reached(
                        five_rows,
                        max_concurrent=gad._resolve_max_concurrent(None, gad.load_accounts_config()),
                        account=None,
                        mode="task",
                    )
                self.assertEqual(ctx_override.exception.code, "CONCURRENCY_LIMIT_REACHED")
                self.assertEqual(ctx_override.exception.details["max_concurrent"], 4)
                # Explicit --max-concurrent 0 bypasses even when active >= configured cap
                gad._raise_if_concurrency_limit_reached(
                    busy_rows,
                    max_concurrent=gad._resolve_max_concurrent(0, gad.load_accounts_config()),
                    account=None,
                    mode="task",
                )
            finally:
                gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE = orig_cache, orig_cfg

    def test_cross_space_folder_menu_empty_falls_back_to_safe_idle_reuse_and_cli_mcp_flags(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            proj_dir = td_path / "ProjectA"
            proj_dir.mkdir(parents=True)
            orig_cache, orig_cfg = gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"
                gad._write_cached_folders(
                    [{"name": "ProjectA", "path": str(proj_dir), "resolved_path": str(proj_dir)}]
                )

                sb_els = [
                    {
                        "role": "AXButton",
                        "identifier": "sidebar.conversation.c_idle_project_a",
                        "description": "ProjectA 之前的任务",
                        "selected": True,
                        "element_token": "s1:10",
                    },
                    {"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s1:11"},
                ]
                reused_els = [
                    {"role": "AXWindow", "title": "Gemini - ProjectA 任务"},
                    {
                        "role": "AXButton",
                        "identifier": "sidebar.conversation.c_idle_project_a",
                        "description": "ProjectA 之前的任务",
                        "selected": True,
                        "element_token": "s1:10",
                    },
                    {"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s1:11"},
                    {"role": "AXButton", "label": "移除", "element_token": "s2:1"},
                    {"role": "AXButton", "label": "ProjectA", "help": "ProjectA", "element_token": "s2:2"},
                    {"role": "AXTextArea", "description": "分配任务", "element_token": "s2:3"},
                ]
                send_els = list(reused_els) + [
                    {"role": "AXButton", "identifier": "send_button", "label": "提交", "enabled": True, "element_token": "s2:4"}
                ]
                after_els = [
                    {"role": "AXWindow", "title": "Gemini - ProjectA 任务"},
                    {"role": "AXButton", "identifier": "stop_button", "label": "停止回答", "element_token": "s3:1"},
                ]

                get_seq = iter([sb_els, reused_els, send_els, after_els])

                def fake_get_elements(pid, wid, **kwargs):
                    try:
                        return {"elements": next(get_seq)}
                    except StopIteration:
                        return {"elements": after_els}

                # Off-Space: native_ax skipped; CUA _cua_mount_folders raises FOLDER_MENU_EMPTY ->
                # falls back safely to idle verified same-directory thread `c_idle_project_a`!
                with mock.patch.object(
                    cua, "find_gemini_window", return_value=(100, 200, {"on_current_space": False, "is_on_screen": False})
                ), mock.patch.object(cua, "get_elements", side_effect=fake_get_elements), mock.patch.object(
                    cua, "type_into"
                ) as m_type, mock.patch.object(cua, "click_token") as m_click, mock.patch(
                    "gemini_app_delegate.cli._prepare_new_view", return_value=(True, reused_els)
                ), mock.patch(
                    "gemini_app_delegate.cli._cua_mount_folders",
                    side_effect=gad.DelegateError("empty menu", code="FOLDER_MENU_EMPTY"),
                ), mock.patch("gemini_app_delegate.cli._dismiss_open_menu_if_any"), mock.patch(
                    "gemini_app_delegate.cli._dismiss_open_popover_if_any"
                ), mock.patch("gemini_app_delegate.cli._restore_sidebar"):
                    meta = gad.dispatch_task(
                        cua,
                        prompt="Continue ProjectA fix",
                        workdir=proj_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                    )

                self.assertEqual(meta["backend"], "cua_driver")
                self.assertTrue(meta["reused_conversation"])
                self.assertEqual(meta["reuse_reason"], "folder_menu_empty_fallback")
                self.assertEqual(meta["conversation_id"], "c_idle_project_a")
                self.assertEqual(meta["mounted_folders"][0]["name"], "ProjectA")
                m_type.assert_called_once()
                m_click.assert_called_once()
                gad._prune_in_flight_job(meta["job_id"])

                # CLI & MCP flags wiring
                parser = gad.build_parser()
                args = parser.parse_args(
                    ["run", "--reuse-conversation", "c_idle_project_a", "--max-concurrent", "0", "--prompt", "Hi"]
                )
                self.assertEqual(args.reuse_conversation, "c_idle_project_a")
                self.assertEqual(args.max_concurrent, 0)

                fake_cua = gad.CuaClient(binary="/usr/bin/true")
                with mock.patch("gemini_app_delegate.cli.CuaClient", return_value=fake_cua), mock.patch(
                    "gemini_app_delegate.cli.dispatch_task",
                    return_value={"job_id": "gem-reuse-mcp", "status": "running"},
                ) as m_disp:
                    out_mcp = gad._handle_mcp_tool(
                        "gemini_app_delegate",
                        {"prompt": "Hi", "reuse_conversation": "auto", "max_concurrent": 0, "wait": False},
                    )
                self.assertEqual(out_mcp["job_id"], "gem-reuse-mcp")
                self.assertEqual(m_disp.call_args[1]["reuse_conversation"], "auto")
                self.assertEqual(m_disp.call_args[1]["max_concurrent"], 0)
            finally:
                gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE = orig_cache, orig_cfg

    def test_native_folder_menu_empty_degrades_to_cua_and_submit_missing_maps_concurrency(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            orig_cache, orig_cfg = gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"

                class MenuEmptyNative:
                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        pass

                    def _find_account_menu_button(self):
                        return None

                    def ensure_sidebar_open(self):
                        return False

                    def list_sidebar_conversations(self):
                        return [{"conversation_id": "c_1", "description": "Idle", "in_progress": False}]

                    def prepare_new_view(self, mode="task"):
                        return False

                    def check_composer_quota_banner(self):
                        return None

                    def mount_folders(self, *args):
                        raise RuntimeError("FOLDER_MENU_EMPTY")

                    def dismiss_open_popover_if_any(self):
                        return False

                    def dismiss_open_menu_if_any(self):
                        return False

                    def restore_sidebar(self, we_opened):
                        pass

                sb_els = [{"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s1:1"}]
                comp_els = [{"role": "AXTextArea", "description": "分配任务", "element_token": "s2:1"}]
                send_els = comp_els + [
                    {"role": "AXButton", "identifier": "send_button", "label": "提交", "enabled": True, "element_token": "s2:2"}
                ]
                after_els = [
                    {"role": "AXWindow", "title": "Gemini"},
                    {"role": "AXButton", "identifier": "stop_button", "label": "停止回答", "element_token": "s3:1"},
                ]
                seq = iter([sb_els, send_els, after_els, sb_els])
                with mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True), \
                     mock.patch("gemini_app_delegate.cli._make_native_session", return_value=MenuEmptyNative()), \
                     mock.patch.object(cua, "get_elements", side_effect=lambda *a, **k: {"elements": next(seq, after_els)}), \
                     mock.patch.object(cua, "type_into"), \
                     mock.patch.object(cua, "click_token"), \
                     mock.patch("gemini_app_delegate.cli._prepare_new_view", return_value=(True, comp_els)), \
                     mock.patch(
                         "gemini_app_delegate.cli._cua_mount_folders",
                         return_value=([{"name": "proj", "path": str(td_path), "resolved_path": str(td_path)}], [{"name": "proj", "path": str(td_path), "resolved_path": str(td_path)}], comp_els),
                     ), \
                     mock.patch("gemini_app_delegate.cli._dismiss_open_menu_if_any"), \
                     mock.patch("gemini_app_delegate.cli._dismiss_open_popover_if_any"), \
                     mock.patch("gemini_app_delegate.cli._restore_sidebar"):
                    res = gad._attempt_single_account_ui_dispatch_unlocked(
                        cua,
                        100,
                        200,
                        {"on_current_space": True},
                        mode="task",
                        model=None,
                        thinking=None,
                        composer_prompt="Test",
                        required_paths=[td_path],
                        allow_home=False,
                        active_account=None,
                        guard_silent_downgrade=False,
                        target_workdir=td_path,
                    )
                self.assertEqual(res["backend"], "cua_driver")

                # Race condition: 14 running at preflight, then 15 running when SEND_BTN_MISSING occurs
                class SubmitRaceNative:
                    def __init__(self, pre_cnt=14, post_cnt=15):
                        self.list_calls = 0
                        self.pre_cnt = pre_cnt
                        self.post_cnt = post_cnt

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        pass

                    def _find_account_menu_button(self):
                        return None

                    def ensure_sidebar_open(self):
                        return False

                    def list_sidebar_conversations(self):
                        self.list_calls += 1
                        cnt = self.pre_cnt if self.list_calls == 1 else self.post_cnt
                        return [
                            {"conversation_id": f"c_{i}", "description": f"任务 {i}，进行中", "in_progress": True}
                            for i in range(cnt)
                        ]

                    def prepare_new_view(self, mode="task"):
                        return False

                    def check_composer_quota_banner(self):
                        return None

                    def mount_folders(self, *args):
                        return [], []

                    def insert_prompt_and_submit(self, prompt):
                        raise RuntimeError("SEND_BTN_MISSING")

                    def dismiss_open_popover_if_any(self):
                        return False

                    def dismiss_open_menu_if_any(self):
                        return False

                    def restore_sidebar(self, we_opened):
                        pass

                with mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True), \
                     mock.patch("gemini_app_delegate.cli._make_native_session", return_value=SubmitRaceNative()):
                    with self.assertRaises(gad.DelegateError) as ctx_race:
                        gad._attempt_single_account_ui_dispatch_unlocked(
                            cua,
                            100,
                            200,
                            {"on_current_space": True},
                            mode="task",
                            model=None,
                            thinking=None,
                            composer_prompt="Test",
                            required_paths=[td_path],
                            allow_home=False,
                            active_account=None,
                            guard_silent_downgrade=False,
                            target_workdir=td_path,
                        )
                self.assertEqual(ctx_race.exception.code, "CONCURRENCY_LIMIT_REACHED")
                self.assertEqual(ctx_race.exception.details["active_count"], 15)
                self.assertEqual(ctx_race.exception.details["max_concurrent"], 15)
                self.assertEqual(ctx_race.exception.details["stage"], "submit_btn_hidden_or_disabled")

                # When active count is still below 15, SEND_BTN_MISSING must propagate unchanged.
                with mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True), \
                     mock.patch("gemini_app_delegate.cli._make_native_session", return_value=SubmitRaceNative(pre_cnt=5, post_cnt=5)):
                    with self.assertRaises(gad.DelegateError) as ctx_send:
                        gad._attempt_single_account_ui_dispatch_unlocked(
                            cua,
                            100,
                            200,
                            {"on_current_space": True},
                            mode="task",
                            model=None,
                            thinking=None,
                            composer_prompt="Test",
                            required_paths=[td_path],
                            allow_home=False,
                            active_account=None,
                            guard_silent_downgrade=False,
                            target_workdir=td_path,
                        )
                self.assertEqual(ctx_send.exception.code, "SEND_BTN_MISSING")
            finally:
                gad.CACHE_DIR, gad.ACCOUNTS_CONFIG_FILE = orig_cache, orig_cfg



class TestUsernotedNotificationWatcherAndParser(unittest.TestCase):
    def test_parse_usernoted_notification_line_local_formats_dnd_apns_and_removals(self):
        # 1. Standard local `c_<hex>` pipeline line
        line_pipeline = (
            '2026-12-28 13:21:50.065 Df usernoted[991:2c22cc1] [com.apple.unc:application] '
            '<NotificationRecord app:"com.google.GeminiMacOS" ident:"01BB-AE13" '
            'req:"c_511a42c3638c70e9" uuid:"0619C3F0" source:"39198C53" alertStyle:"banner" '
            'dismissAfterDefaultAction:true> successfully processed by pipeline, scheduled for delivery.'
        )
        ev1 = gad.parse_usernoted_notification_line(line_pipeline)
        self.assertIsNotNone(ev1)
        self.assertEqual(ev1["req"], "c_511a42c3638c70e9")
        self.assertEqual(ev1["uuid"], "0619C3F0")
        self.assertEqual(ev1["alert_style"], "banner")
        self.assertIsNotNone(ev1["log_ts"])

        # 2. Composite local `c_<hex>:r_<hex>` under Focus/DND (`Delivering ... without presenting`) & `alertStyle:"none"`
        line_composite_dnd = (
            '2026-12-28 13:45:12.412 Df usernoted[991:2c22cc9] [com.apple.unc:application] '
            'Delivering <NotificationRecord app:"com.google.GeminiMacOS" ident:"77AA-11FF" '
            'req:"c_98af10bc22:r_44de9901aa" uuid:"AB990011" alertStyle:"none"> without presenting'
        )
        ev2 = gad.parse_usernoted_notification_line(line_composite_dnd)
        self.assertIsNotNone(ev2)
        self.assertEqual(ev2["req"], "c_98af10bc22:r_44de9901aa")
        self.assertEqual(ev2["uuid"], "AB990011")
        self.assertEqual(ev2["alert_style"], "none")

        # 3. Foreground `Presenting <NotificationRecord ...>` (`askBeforePresenting: true`)
        line_presenting = (
            '2026-12-28 14:01:02.100 Df usernoted[991:2c22cd0] [com.apple.unc:application] '
            'Presenting <NotificationRecord app:"com.google.GeminiMacOS" ident:"12CD-34EF" '
            'req:"c_deadbeef0011:r_cafe1234" uuid:"FF001122" alertStyle:"banner"> as banner'
        )
        ev3 = gad.parse_usernoted_notification_line(line_presenting)
        self.assertIsNotNone(ev3)
        self.assertEqual(ev3["req"], "c_deadbeef0011:r_cafe1234")

        # 4. APNs push lines and random 8-4-4-4-12 UUID reqs MUST be rejected
        line_apns_push = (
            '2026-12-28 14:02:00.001 Df usernoted[991:2c22cd1] [com.apple.unc:push] '
            'Delivering <NotificationRecord app:"com.google.GeminiMacOS" req:"c_511a42c3638c70e9" uuid:"11">'
        )
        line_apns_uuid = (
            '2026-12-28 14:02:00.005 Df usernoted[991:2c22cd1] [com.apple.unc:application] '
            'Delivering <NotificationRecord app:"com.google.GeminiMacOS" ident:"9999" '
            'req:"3E4B290B-F576-4C41-B207-85C5AC4AE230" uuid:"99AA88BB" alertStyle:"none"> without presenting'
        )
        self.assertIsNone(gad.parse_usernoted_notification_line(line_apns_push))
        self.assertIsNone(gad.parse_usernoted_notification_line(line_apns_uuid))

        # 5. `_removeDelivered` and `_removeDisplayed` and unrelated apps MUST be rejected
        line_rem_deliv = (
            '2026-12-28 14:03:00.000 Df usernoted[991:11] [com.apple.unc:application] '
            '_removeDelivered: Presenting <NotificationRecord app:"com.google.GeminiMacOS" req:"c_1234" uuid:"22">'
        )
        line_rem_disp = (
            '2026-12-28 14:03:01.000 Df usernoted[991:11] [com.apple.unc:application] '
            '_removeDisplayed: Delivering <NotificationRecord app:"com.google.GeminiMacOS" req:"c_1234" uuid:"22">'
        )
        line_other_app = (
            '2026-12-28 14:03:02.000 Df usernoted[991:11] [com.apple.unc:application] '
            'Delivering <NotificationRecord app:"com.example.OtherApp" req:"c_1234" uuid:"22">'
        )
        self.assertIsNone(gad.parse_usernoted_notification_line(line_rem_deliv))
        self.assertIsNone(gad.parse_usernoted_notification_line(line_rem_disp))
        self.assertIsNone(gad.parse_usernoted_notification_line(line_other_app))

    def test_watcher_deduplicates_disjoint_req_ids_gracefully_degrades_when_sandboxed_and_cleans_up_proc(self):
        import io

        class FakeProc:
            def __init__(self, stdout_text="", stderr_text="", poll_rc=None):
                self.stdout = io.StringIO(stdout_text)
                self.stderr = io.StringIO(stderr_text)
                self._poll_rc = poll_rc
                self.returncode = poll_rc if poll_rc is not None else 0
                self.terminated = False
                self.killed = False
                self.waited = False

            def poll(self):
                return self._poll_rc

            def terminate(self):
                self.terminated = True
                self._poll_rc = -15
                self.returncode = -15

            def wait(self, timeout=None):
                self.waited = True
                return self.returncode

            def kill(self):
                self.killed = True
                self._poll_rc = -9
                self.returncode = -9

        # Case A: Stream emits 3 lines for the SAME `(req, uuid)` whose `req` does NOT match AX `conv_id`.
        # Watcher MUST wake once as an edge-triggered hint (never filtering by conv_id!) and terminate cleanly.
        burst_lines = "\n".join(
            [
                '2026-12-28 14:10:00.100 Df usernoted[991:1] [com.apple.unc:application] '
                '<NotificationRecord app:"com.google.GeminiMacOS" ident:"A1" req:"c_98af10bc2201:r_44de9901aa" uuid:"U100" alertStyle:"banner"> '
                'successfully processed by pipeline, scheduled for delivery.',
                '2026-12-28 14:10:00.105 Df usernoted[991:1] [com.apple.unc:application] '
                'Delivering <NotificationRecord app:"com.google.GeminiMacOS" ident:"A1" req:"c_98af10bc2201:r_44de9901aa" uuid:"U100" alertStyle:"banner">',
                '2026-12-28 14:10:00.110 Df usernoted[991:1] [com.apple.unc:application] '
                'Presenting <NotificationRecord app:"com.google.GeminiMacOS" ident:"A1" req:"c_98af10bc2201:r_44de9901aa" uuid:"U100" alertStyle:"banner"> as banner',
                "",
            ]
        )
        fake_stream_proc = FakeProc(stdout_text=burst_lines, stderr_text="", poll_rc=None)
        with (
            mock.patch("sys.platform", "darwin"),
            mock.patch("os.path.exists", return_value=True),
            mock.patch("os.access", return_value=True),
            mock.patch("subprocess.Popen", return_value=fake_stream_proc),
        ):
            with gad.UsernotedNotificationWatcher() as watcher:
                self.assertTrue(watcher.available)
                ev = watcher.wait_for_wakeup(0.2)
                self.assertIsNotNone(ev)
                self.assertEqual(ev["req"], "c_98af10bc2201:r_44de9901aa")
                # Duplicate lines with identical (req, uuid) were deduplicated!
                self.assertIsNone(watcher.wait_for_wakeup(0.02))
            self.assertTrue(fake_stream_proc.terminated)
            self.assertTrue(fake_stream_proc.waited)

        # Case B: Seatbelt sandbox blocks `/usr/bin/log` -> silent `available=False` + doctor reports cleanly
        sandboxed_proc = FakeProc(stdout_text="", stderr_text="log: Cannot run while sandboxed\n", poll_rc=1)
        with (
            mock.patch("sys.platform", "darwin"),
            mock.patch("os.path.exists", return_value=True),
            mock.patch("os.access", return_value=True),
            mock.patch("subprocess.Popen", return_value=sandboxed_proc),
        ):
            with gad.UsernotedNotificationWatcher() as watcher_sb:
                self.assertFalse(watcher_sb.available)
                self.assertEqual(watcher_sb.backfill(time.time()), 0)

        with (
            mock.patch("sys.platform", "darwin"),
            mock.patch("os.path.exists", return_value=True),
            mock.patch("os.access", return_value=True),
            mock.patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=[gad.LOG_BINARY], returncode=1, stdout="", stderr="log: Cannot run while sandboxed\n"
                ),
            ),
        ):
            ready, detail = gad.probe_usernoted_log_watch()
            self.assertFalse(ready)
            self.assertIn("sandboxed", detail)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache = gad.CACHE_DIR
            try:
                gad.CACHE_DIR = td_path
                with (
                    mock.patch("gemini_app_delegate.cli.resolve_cua_driver_bin", return_value=None),
                    mock.patch("gemini_app_delegate.cli.probe_usernoted_log_watch", return_value=(False, "sandboxed")),
                    mock.patch("gemini_app_delegate.native_ax.is_trusted", return_value=True),
                ):
                    fake_cua = gad.CuaClient(binary=None)
                    doc = gad.run_doctor(fake_cua)
                self.assertFalse(doc["usernoted_log_watch_ready"])
                self.assertEqual(doc["usernoted_log_watch_detail"], "sandboxed")
            finally:
                gad.CACHE_DIR = orig_cache


class TestDeepResearchPersistentStartButtonAndDynamicProgress(unittest.TestCase):
    def test_dynamic_progress_regex_matches_website_counts_and_report_generation(self):
        self.assertEqual(
            native_ax.match_deep_research_progress_phase("正在研究 214 个网站…"),
            "正在研究 214 个网站…",
        )
        self.assertEqual(
            native_ax.match_deep_research_progress_phase("Researching 214 websites..."),
            "Researching 214 websites...",
        )
        self.assertEqual(
            native_ax.match_deep_research_progress_phase("正在生成您的报告..."),
            "正在生成您的报告...",
        )
        self.assertEqual(
            native_ax.match_deep_research_progress_phase("Generating your report..."),
            "Generating your report...",
        )
        self.assertTrue(
            bool(native_ax._DEEP_RESEARCH_PLAN_LOADING_RE.search("正在加载研究计划…"))
        )
        self.assertFalse(
            bool(native_ax._DEEP_RESEARCH_PLAN_LOADING_RE.search("正在研究 214 个网站…"))
        )
        self.assertIsNone(native_ax.match_deep_research_progress_phase("普通的已完成研究正文段落"))

    def test_persistent_start_research_button_never_reclicked_during_generation_or_when_report_ready(self):
        class FakeInnerAX:
            def is_pid_frontmost(self, pid):
                return False

            def human_idle_seconds(self):
                return 30.0

        class FakeDRNativeSession:
            def __init__(self, progress_dict, extracted_md="# Sample Research Report\n\nComplete synthesis."):
                self.ax = FakeInnerAX()
                self._progress = progress_dict
                self._extracted_md = extracted_md
                self.start_clicks = 0
                self.extract_calls = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def is_sidebar_open_readonly(self):
                return True

            def list_sidebar_conversations(self):
                return [
                    {
                        "conversation_id": "c_sample_dr01",
                        "description": "sample-research，准备就绪",
                        "selected": True,
                        "in_progress": False,
                        "ready": True,
                    }
                ]

            def select_conversation(self, cid):
                return True, self.list_sidebar_conversations()[0], False

            def inspect_thread_progress(self, *, sidebar_row=None):
                return dict(self._progress)

            def click_start_research_if_present(self):
                self.start_clicks += 1
                return True

            def extract_finished_response(self, *, mode="deep-research"):
                self.extract_calls += 1
                return self._extracted_md, "canvas_copy_button"

            def restore_sidebar(self, we_opened):
                pass

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache, orig_jobs, orig_lock = gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE
            try:
                gad.CACHE_DIR = td_path
                gad.JOBS_DIR = td_path / "jobs"
                gad.LOCK_FILE = td_path / "dispatch.lock"

                base_meta = {
                    "job_id": "gem-20261228-000101-dr",
                    "title": "sample-research",
                    "mode": "deep-research",
                    "status": "awaiting_plan",
                    "account": "user@example.com",
                    "conversation_id": "c_sample_dr01",
                    "workdir": str(td_path / "project-a"),
                    "task_file": str(td_path / "task.md"),
                    "result_file": str(td_path / "result.md"),
                    "auto_confirm": True,
                    "plan_confirmed": False,
                    "created_ts": time.time(),
                }

                # Stage 1: Plan ready (`has_start_research=True`, `copy_button_count=1`, `is_generating=False`) -> clicks ONCE
                s_plan = FakeDRNativeSession(
                    {
                        "has_start_research": True,
                        "has_stop_button": False,
                        "sidebar_in_progress": False,
                        "sidebar_ready": False,
                        "progress_phase": None,
                        "is_plan_loading": False,
                        "copy_button_count": 1,
                        "has_copy_button": True,
                        "has_open_canvas": False,
                        "is_generating": False,
                    }
                )
                with (
                    mock.patch.object(gad.CuaClient, "end_session"),
                    mock.patch("gemini_app_delegate.cli._find_gemini_window_waiting_lease", return_value=(99, 1, {"on_current_space": True})),
                    mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True),
                    mock.patch("gemini_app_delegate.cli._make_native_session", return_value=s_plan),
                    mock.patch("gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()),
                ):
                    r1 = gad._sync_single_ui_step(base_meta, auto_confirm=True, allow_extract=True)
                self.assertEqual(r1["action"], "confirmed_plan")
                self.assertEqual(r1["plan_copy_button_count"], 1)
                self.assertEqual(s_plan.start_clicks, 1)
                self.assertEqual(s_plan.extract_calls, 0)
                gad._persist_deep_research_step_meta(base_meta, r1)
                self.assertTrue(base_meta["plan_confirmed"])
                self.assertEqual(base_meta["plan_copy_button_count"], 1)

                # Stage 2: Generating (`正在研究 214 个网站…`) while `has_start_research=True` stays persistent!
                # Even if `plan_confirmed` were False (e.g. user clicked manually), `is_generating` wins & infers confirmation.
                unconfirmed_meta = dict(base_meta, plan_confirmed=False)
                s_gen = FakeDRNativeSession(
                    {
                        "has_start_research": True,
                        "has_stop_button": False,
                        "sidebar_in_progress": False,
                        "sidebar_ready": False,
                        "progress_phase": "正在研究 214 个网站…",
                        "is_plan_loading": False,
                        "copy_button_count": 1,
                        "has_copy_button": True,
                        "has_open_canvas": False,
                        "is_generating": True,
                    }
                )
                with (
                    mock.patch.object(gad.CuaClient, "end_session"),
                    mock.patch("gemini_app_delegate.cli._find_gemini_window_waiting_lease", return_value=(99, 1, {"on_current_space": True})),
                    mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True),
                    mock.patch("gemini_app_delegate.cli._make_native_session", return_value=s_gen),
                    mock.patch("gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()),
                ):
                    r2 = gad._sync_single_ui_step(unconfirmed_meta, auto_confirm=True, allow_extract=True)
                self.assertEqual(r2["action"], "generating")
                self.assertTrue(r2.get("inferred_plan_confirmed"))
                self.assertEqual(s_gen.start_clicks, 0)

                # Stage 3: Final report ready (`has_open_canvas=True` or `copy_button_count=2 > 1`) while `has_start_research=True` STILL enabled!
                s_done = FakeDRNativeSession(
                    {
                        "has_start_research": True,
                        "has_stop_button": False,
                        "sidebar_in_progress": False,
                        "sidebar_ready": True,
                        "progress_phase": None,
                        "is_plan_loading": False,
                        "copy_button_count": 2,
                        "has_copy_button": True,
                        "has_open_canvas": True,
                        "is_generating": False,
                    }
                )
                with (
                    mock.patch.object(gad.CuaClient, "end_session"),
                    mock.patch("gemini_app_delegate.cli._find_gemini_window_waiting_lease", return_value=(99, 1, {"on_current_space": True})),
                    mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True),
                    mock.patch("gemini_app_delegate.cli._make_native_session", return_value=s_done),
                    mock.patch("gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()),
                ):
                    r3 = gad._sync_single_ui_step(base_meta, auto_confirm=True, allow_extract=True)
                self.assertEqual(r3["action"], "extracted")
                self.assertEqual(s_done.start_clicks, 0)
                self.assertEqual(s_done.extract_calls, 1)
                self.assertIn("Sample Research Report", r3["markdown"])
            finally:
                gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE = orig_cache, orig_jobs, orig_lock


class TestCausalityFocusGuardAndMacOS27IdleImmunity(unittest.TestCase):
    def test_human_idle_seconds_takes_min_of_combined_session_and_iokit_hid(self):
        ax_stub = native_ax._AXLib.__new__(native_ax._AXLib)
        ax_stub._iokit_hid_idle_seconds = lambda: 0.04
        ax_stub._cg_combined_idle_seconds = lambda: 59899.0
        self.assertAlmostEqual(ax_stub.human_idle_seconds(), 0.04, places=3)

        ax_stub._iokit_hid_idle_seconds = lambda: None
        ax_stub._cg_combined_idle_seconds = lambda: 4.25
        self.assertAlmostEqual(ax_stub.human_idle_seconds(), 4.25, places=3)

    def test_causality_focus_guard_readonly_user_switch_disarm_and_causal_ax_restore(self):
        actions = []

        class FakeAppSvc:
            def AXUIElementCreateApplication(self, pid):
                return pid * 100

        class CausalityFakeAX:
            def __init__(self):
                self.app_svc = FakeAppSvc()
                self.front_pid = 10  # User's IDE
                self.windows = [(1, 10), (4, 99)]
                self.idle_sec = 12.0
                self.ticks = 500

            def is_trusted(self):
                return True

            def layer0_windows(self, *, limit=20):
                return self.windows[:limit]

            def get_frontmost_pid(self, windows=None):
                return self.front_pid

            def is_pid_frontmost(self, pid):
                return pid == self.front_pid

            def human_idle_seconds(self):
                return self.idle_sec

            def input_event_counter_sum(self):
                return self.ticks

            def set_timeout(self, el, seconds):
                return 0

            def attr_raw(self, el, name):
                return el + 1

            def perform_action(self, el, action):
                actions.append((action, el))
                return 0

            def activate_pid(self, pid):
                actions.append(("ACTIVATE", pid))
                self.front_pid = pid
                return True

            def release(self, ref):
                pass

        # 1. Pure read-only session (`_has_mutated == False`): even if user manually switches to Gemini (99),
        #    exiting `session_focus_guard` MUST NEVER restore focus back to 10!
        ax_ro = CausalityFakeAX()
        with mock.patch("gemini_app_delegate.native_ax._get_ax", return_value=ax_ro):
            with native_ax.session_focus_guard(99) as fg_ro:
                ax_ro.front_pid = 99
                ax_ro.windows = [(4, 99), (1, 10)]
                self.assertFalse(fg_ro._has_mutated)
        self.assertEqual(actions, [])
        self.assertEqual(ax_ro.front_pid, 99)

        # 2. User manually switches into Gemini BEFORE a mutating_op runs (`pre_front == gemini_pid`) -> permanently disarmed!
        ax_pre = CausalityFakeAX()
        with native_ax._FocusGuard(ax_pre, gemini_pid=99) as fg_pre:
            ax_pre.front_pid = 99
            ax_pre.windows = [(4, 99), (1, 10)]
            with fg_pre.mutating_op():
                pass
            self.assertTrue(fg_pre._disarmed_by_user)
            self.assertFalse(fg_pre.restore(only_if_gemini_raised=True))
            self.assertFalse(fg_pre.restore(only_if_gemini_raised=False))
        self.assertEqual(actions, [])

        # 3. User clicks / presses ⌘Tab into Gemini DURING a mutating_op (`post_ticks != pre_ticks`) -> disarmed!
        ax_mid = CausalityFakeAX()
        with native_ax._FocusGuard(ax_mid, gemini_pid=99) as fg_mid:
            with fg_mid.mutating_op():
                ax_mid.ticks += 1
                ax_mid.idle_sec = 0.03
                ax_mid.front_pid = 99
                ax_mid.windows = [(4, 99), (1, 10)]
            self.assertTrue(fg_mid._disarmed_by_user)
            self.assertFalse(fg_mid.restore(only_if_gemini_raised=True))
        self.assertEqual(actions, [])

        # 4. True background AX focus steal (zero input ticks change, `idle_sec >= 0.20`, Gemini jumped to front) -> restored!
        ax_steal = CausalityFakeAX()
        with native_ax._FocusGuard(ax_steal, gemini_pid=99) as fg_steal:
            with fg_steal.mutating_op():
                ax_steal.front_pid = 99
                ax_steal.windows = [(4, 99), (1, 10)]
            self.assertTrue(fg_steal._caused_focus_steal)
            self.assertFalse(fg_steal._disarmed_by_user)
            self.assertTrue(fg_steal.restore(only_if_gemini_raised=True))
        self.assertEqual(actions, [("ACTIVATE", 10), ("AXRaise", 1001)])

        # 5. `restore_after_window_close` breaks immediately when user input ticks change during settle loop
        actions.clear()
        ax_close = CausalityFakeAX()
        with native_ax._FocusGuard(ax_close, gemini_pid=99) as fg_close:
            with fg_close.mutating_op():
                ax_close.front_pid = 99
                ax_close.windows = [(4, 99), (1, 10)]

            orig_activate = ax_close.activate_pid

            def _activate_then_user_types(pid):
                res = orig_activate(pid)
                # User immediately presses key and focuses Gemini right after initial restore
                ax_close.ticks += 2
                ax_close.idle_sec = 0.01
                ax_close.front_pid = 99
                ax_close.windows = [(4, 99), (1, 10)]
                return res

            ax_close.activate_pid = _activate_then_user_types
            fg_close.restore_after_window_close(only_if_gemini_raised=True, settle_sec=0.12, interval_sec=0.02)
        # Only the 1st initial restore fired; settle loop exited immediately without yanking user back!
        self.assertEqual(actions, [("ACTIVATE", 10), ("AXRaise", 1001)])
        self.assertEqual(ax_close.front_pid, 99)


class TestForegroundDeferAndPassiveReadonlyProbe(unittest.TestCase):
    def test_probe_passive_readonly_performs_zero_mutations_and_foreground_user_defers_switch(self):
        class StrictReadonlyAX:
            def __init__(self, frontmost=True, idle_sec=0.4):
                self.frontmost = frontmost
                self.idle_sec = idle_sec

            def is_pid_frontmost(self, pid):
                return self.frontmost

            def human_idle_seconds(self):
                return self.idle_sec

            def attr_str(self, el, name):
                if name == "AXTitle":
                    return "project-a discussion"
                return ""

            def perform_action(self, *args, **kwargs):
                raise AssertionError("probe_passive_readonly MUST NEVER call perform_action!")

            def set_str_attr(self, *args, **kwargs):
                raise AssertionError("probe_passive_readonly MUST NEVER call set_str_attr!")

            def set_bool_attr(self, *args, **kwargs):
                raise AssertionError("probe_passive_readonly MUST NEVER call set_bool_attr!")

            def release(self, ref):
                pass

        sess = native_ax.NativeGeminiSession.__new__(native_ax.NativeGeminiSession)
        sess.pid = 99
        sess._ax = StrictReadonlyAX(frontmost=True, idle_sec=0.4)
        sess._win = 1
        sess.new_chat_labels = ("发起新对话", "New chat")
        sess.ensure_sidebar_open = lambda: (_ for _ in ()).throw(
            AssertionError("probe_passive_readonly MUST NEVER call ensure_sidebar_open!")
        )
        sess.select_conversation = lambda cid: (_ for _ in ()).throw(
            AssertionError("probe_passive_readonly MUST NEVER call select_conversation!")
        )
        sess.is_sidebar_open_readonly = lambda: True
        sess.list_sidebar_conversations = lambda: [
            {
                "conversation_id": "c_user_viewing_other",
                "description": "User active chat",
                "selected": True,
                "in_progress": False,
                "ready": False,
            },
            {
                "conversation_id": "c_bg_target",
                "description": "project-a，准备就绪",
                "selected": False,
                "in_progress": False,
                "ready": True,
            },
        ]

        probe = sess.probe_passive_readonly("c_bg_target", expected_titles=("project-a",))
        self.assertFalse(probe["view_matches_target"])
        self.assertTrue(probe["gemini_frontmost"])
        self.assertTrue(probe["sidebar_ready"])
        self.assertIsNone(probe["progress"])

        # Now verify `_sync_single_ui_step` returns `deferred_user_active` without calling `select_conversation`
        # while the user is viewing `c_user_viewing_other` in foreground Gemini.app, and extracts once user leaves!
        class DeferThenExtractSession:
            def __init__(self):
                self.ax = StrictReadonlyAX(frontmost=True, idle_sec=0.2)
                self.selected_cid = "c_user_viewing_other"
                self.select_calls = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def is_sidebar_open_readonly(self):
                return True

            def list_sidebar_conversations(self):
                return [
                    {
                        "conversation_id": "c_user_viewing_other",
                        "description": "Other thread",
                        "selected": self.selected_cid == "c_user_viewing_other",
                        "in_progress": False,
                        "ready": False,
                    },
                    {
                        "conversation_id": "c_bg_target",
                        "description": "project-a",
                        "selected": self.selected_cid == "c_bg_target",
                        "in_progress": False,
                        "ready": True,
                    },
                ]

            def probe_passive_readonly(self, cid, *, expected_titles=()):
                return {
                    "view_matches_target": self.selected_cid == cid,
                    "gemini_frontmost": self.ax.frontmost,
                    "human_idle_sec": self.ax.idle_sec,
                    "progress": None,
                    "sidebar_row": self.list_sidebar_conversations()[1],
                    "sidebar_ready": True,
                }

            def select_conversation(self, cid):
                if self.ax.frontmost:
                    raise AssertionError("MUST NOT switch conversations while user is active in foreground Gemini!")
                prev = self.selected_cid
                self.selected_cid = cid
                self.select_calls.append(cid)
                return True, {"conversation_id": cid, "selected": True, "in_progress": False, "_switched": prev != cid}, False

            def inspect_thread_progress(self, *, sidebar_row=None):
                return {
                    "has_start_research": False,
                    "has_stop_button": False,
                    "sidebar_in_progress": False,
                    "sidebar_ready": True,
                    "progress_phase": None,
                    "is_plan_loading": False,
                    "copy_button_count": 1,
                    "has_copy_button": True,
                    "has_open_canvas": False,
                    "is_generating": False,
                }

            def extract_finished_response(self, *, mode="ask"):
                return "Background answer for project-a.", "copy_button"

            def restore_sidebar(self, we_opened):
                pass

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache, orig_jobs, orig_lock = gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE
            try:
                gad.CACHE_DIR = td_path
                gad.JOBS_DIR = td_path / "jobs"
                gad.LOCK_FILE = td_path / "dispatch.lock"
                meta = {
                    "job_id": "gem-20261228-000202-ask",
                    "title": "project-a",
                    "mode": "ask",
                    "status": "running",
                    "account": "user@example.com",
                    "conversation_id": "c_bg_target",
                    "workdir": str(td_path),
                    "task_file": str(td_path / "task.md"),
                    "result_file": str(td_path / "result.md"),
                    "created_ts": time.time(),
                }
                live_sess = DeferThenExtractSession()
                with (
                    mock.patch.object(gad.CuaClient, "end_session"),
                    mock.patch("gemini_app_delegate.cli._find_gemini_window_waiting_lease", return_value=(99, 1, {"on_current_space": True})),
                    mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True),
                    mock.patch("gemini_app_delegate.cli._make_native_session", return_value=live_sess),
                    mock.patch("gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()),
                ):
                    # 1. Foreground on another chat -> immediately yields `deferred_user_active`
                    d1 = gad._sync_single_ui_step(meta, auto_confirm=True, allow_extract=True)
                    self.assertEqual(d1["action"], "deferred_user_active")
                    self.assertEqual(live_sess.select_calls, [])

                    # 2. Foreground on SAME chat (`c_bg_target`), but user is actively typing (`idle_sec < 2.5`) -> yields extraction!
                    live_sess.selected_cid = "c_bg_target"
                    live_sess.ax.idle_sec = 0.3
                    d2 = gad._sync_single_ui_step(meta, auto_confirm=True, allow_extract=True)
                    self.assertEqual(d2["action"], "deferred_user_active")

                    # 3. User switches away from Gemini (`frontmost = False`) from `c_user_viewing_other` ->
                    #    switches to `c_bg_target`, extracts, AND restores previous conversation `c_user_viewing_other`!
                    live_sess.selected_cid = "c_user_viewing_other"
                    live_sess.ax.frontmost = False
                    live_sess.ax.idle_sec = 5.0
                    d3 = gad._sync_single_ui_step(meta, auto_confirm=True, allow_extract=True)
                    self.assertEqual(d3["action"], "extracted")
                    self.assertEqual(d3["markdown"], "Background answer for project-a.")
                    self.assertEqual(live_sess.select_calls, ["c_bg_target", "c_user_viewing_other"])
            finally:
                gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE = orig_cache, orig_jobs, orig_lock


class TestEventDrivenWaitForJobAndBackfillRace(unittest.TestCase):
    def test_wait_for_job_backfill_race_wakeup_and_deferred_foreground_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_cache, orig_jobs, orig_lock, orig_inf = (
                gad.CACHE_DIR,
                gad.JOBS_DIR,
                gad.LOCK_FILE,
                gad.IN_FLIGHT_FILE,
            )
            try:
                gad.CACHE_DIR = td_path
                gad.JOBS_DIR = td_path / "jobs"
                gad.LOCK_FILE = td_path / "dispatch.lock"
                gad.IN_FLIGHT_FILE = td_path / "in_flight.json"

                # Scenario 1: Task mode NEVER spawns UsernotedNotificationWatcher
                jid_task = "gem-20261228-000301-task"
                res_task = td_path / "res_task.md"
                res_task.write_text("Task result\n\n" + gad.make_sentinel(jid_task) + "\n", encoding="utf-8")
                gad.save_job(
                    {
                        "job_id": jid_task,
                        "mode": "task",
                        "status": "running",
                        "account": "user@example.com",
                        "workdir": str(td_path),
                        "task_file": str(td_path / "t.md"),
                        "result_file": str(res_task),
                        "created_ts": time.time(),
                    }
                )
                with mock.patch("gemini_app_delegate.cli.UsernotedNotificationWatcher") as m_watcher:
                    done_task = gad.wait_for_job(jid_task, timeout_sec=2.0, poll_interval=0.05)
                m_watcher.assert_not_called()
                self.assertEqual(done_task["status"], "completed")

                # Scenario 2: Backfill race condition + foreground deferral -> immediate extraction once user leaves Gemini!
                # Also verifies an old notification prior to `anchor_ts - 3.0` is ignored while a fresh notification
                # with a completely disjoint `req:"c_9911aa:r_8822bb"` wakes `wait_for_job` for AX `c_ax_conv_42`.
                now_dt = datetime.now().astimezone()
                anchor_ts = now_dt.timestamp()
                stale_ts_str = datetime.fromtimestamp(anchor_ts - 15.0).astimezone().strftime("%Y-%m-%d %H:%M:%S.100")
                fresh_ts_str = datetime.fromtimestamp(anchor_ts - 1.0).astimezone().strftime("%Y-%m-%d %H:%M:%S.500")

                backfill_stdout = "\n".join(
                    [
                        f'{stale_ts_str} Df usernoted[991:1] [com.apple.unc:application] '
                        'Delivering <NotificationRecord app:"com.google.GeminiMacOS" ident:"OLD" req:"c_stale001" uuid:"U_OLD" alertStyle:"banner">',
                        f'{fresh_ts_str} Df usernoted[991:1] [com.apple.unc:application] '
                        'Delivering <NotificationRecord app:"com.google.GeminiMacOS" ident:"NEW" req:"c_9911aa:r_8822bb" uuid:"U_NEW" alertStyle:"none"> without presenting',
                        "",
                    ]
                )

                jid_ask = "gem-20261228-000302-ask"
                res_ask = td_path / "res_ask.md"
                gad.save_job(
                    {
                        "job_id": jid_ask,
                        "title": "sample-research",
                        "mode": "ask",
                        "status": "running",
                        "account": "user@example.com",
                        "conversation_id": "c_ax_conv_42",
                        "workdir": str(td_path),
                        "task_file": str(td_path / "t2.md"),
                        "result_file": str(res_ask),
                        "created_ts": anchor_ts,
                    }
                )

                # First wakeup hits `deferred_user_active` (user in Gemini); next passive probe sees user left Gemini -> extracts!
                probe_seq = iter(
                    [
                        # Initial passive probe before watcher starts: target not currently visible
                        {"available": True, "view_matches_target": False, "gemini_frontmost": True, "human_idle_sec": 0.1},
                        # First deferred passive probe: user still frontmost in Gemini on another chat
                        {"available": True, "view_matches_target": False, "gemini_frontmost": True, "human_idle_sec": 0.2},
                        # Second deferred passive probe: user switched back to IDE (`gemini_frontmost=False`)!
                        {"available": True, "view_matches_target": False, "gemini_frontmost": False, "human_idle_sec": 0.5},
                    ]
                )
                sync_calls = []

                def _fake_sync(meta_arg, **kwargs):
                    sync_calls.append(len(sync_calls) + 1)
                    if len(sync_calls) == 1:
                        return {
                            "action": "deferred_user_active",
                            "ui_hint": "deferred_user_active: user active in Gemini.app",
                        }
                    return {
                        "action": "extracted",
                        "markdown": "Final answer captured after backfill + foreground yield.",
                        "extracted_via": "copy_button",
                    }

                import io

                class IdleStreamProc:
                    def __init__(self):
                        self.stdout = io.StringIO("")
                        self.stderr = io.StringIO("")
                        self.returncode = None

                    def poll(self):
                        return self.returncode

                    def terminate(self):
                        self.returncode = -15

                    def wait(self, timeout=None):
                        return -15

                    def kill(self):
                        self.returncode = -9

                with (
                    mock.patch("sys.platform", "darwin"),
                    mock.patch("os.path.exists", return_value=True),
                    mock.patch("os.access", return_value=True),
                    mock.patch("subprocess.Popen", return_value=IdleStreamProc()),
                    mock.patch(
                        "subprocess.run",
                        return_value=subprocess.CompletedProcess(
                            args=[gad.LOG_BINARY], returncode=0, stdout=backfill_stdout, stderr=""
                        ),
                    ),
                    mock.patch("gemini_app_delegate.cli._probe_job_passive_readonly", side_effect=lambda m: next(probe_seq)),
                    mock.patch("gemini_app_delegate.cli._sync_single_ui_step", side_effect=_fake_sync),
                ):
                    t0 = time.monotonic()
                    done_ask = gad.wait_for_job(jid_ask, timeout_sec=5.0, poll_interval=0.05)
                    elapsed_wait = time.monotonic() - t0

                self.assertEqual(done_ask["status"], "completed")
                self.assertEqual(len(sync_calls), 2)
                self.assertLess(elapsed_wait, 1.5)
                self.assertIn("Final answer captured after backfill", res_ask.read_text(encoding="utf-8"))
            finally:
                (
                    gad.CACHE_DIR,
                    gad.JOBS_DIR,
                    gad.LOCK_FILE,
                    gad.IN_FLIGHT_FILE,
                ) = (orig_cache, orig_jobs, orig_lock, orig_inf)


class TestCrossSpaceVirtualDisplayAndAsyncMenuWave(unittest.TestCase):
    def test_cua_list_windows_every_layer_and_popup_menu_cleanup(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        calls = []

        def fake_call(tool, payload=None, **kwargs):
            calls.append((tool, dict(payload or {})))
            if tool == "list_windows" and payload == {"pid": 4242}:
                return {
                    "windows": [
                        {"pid": 4242, "window_id": 500, "layer": 0},
                        {"pid": 4242, "window_id": 501, "layer": 103, "kind": "overlay"},
                        {"pid": 4242, "window_id": 502, "layer": 101},
                        {"pid": 4242, "window_id": 503, "layer": 101, "kind": "window_sharing_indicator"},
                        {"pid": 9999, "window_id": 504, "layer": 101},
                    ]
                }
            return {}

        def fake_get_elements(pid, wid, **kwargs):
            if wid == 502:
                return {
                    "elements": [
                        {"role": "AXMenu", "element_token": "m:1"},
                        {
                            "role": "AXMenuItem",
                            "title": "my-app",
                            "value": "~/dev/my-app",
                            "enabled": True,
                            "element_token": "m:2",
                        },
                    ],
                    "truncated": False,
                }
            return {"elements": [], "truncated": False}

        with mock.patch.object(cua, "call", side_effect=fake_call), mock.patch.object(
            cua, "get_elements", side_effect=fake_get_elements
        ):
            wins = gad._cua_list_windows_every_layer(cua, 4242)
            self.assertEqual(len(wins), 5)
            els, menu_wid, checked = gad._cua_read_open_menu_elements(cua, 4242, 500)

        self.assertEqual(calls[0], ("list_windows", {"pid": 4242}))
        self.assertEqual(menu_wid, 502)
        # Layer-101 popup window (502) has priority 0, scanned before layer-103 (501) and main window (500);
        # window_sharing_indicator (503) and other PID (504) are ignored.
        self.assertEqual(checked, [502])
        self.assertEqual(gad.parse_folder_menu_items(els)[0]["name"], "my-app")

        # Fallback to {"app": "Gemini"} when {"pid": pid} raises or returns malformed data.
        fb_calls = []

        def fake_call_fallback(tool, payload=None, **kwargs):
            fb_calls.append((tool, dict(payload or {})))
            if payload == {"pid": 4242}:
                raise gad.DelegateError("pid query unsupported", code="CUA_CALL_FAILED")
            if payload == {"app": "Gemini"}:
                return {"windows": [{"pid": 4242, "window_id": 500, "layer": 0}]}
            return {}

        with mock.patch.object(cua, "call", side_effect=fake_call_fallback):
            fb_wins = gad._cua_list_windows_every_layer(cua, 4242)
        self.assertEqual(fb_calls, [("list_windows", {"pid": 4242}), ("list_windows", {"app": "Gemini"})])
        self.assertEqual([w["window_id"] for w in fb_wins], [500])

        # Verify _cua_mount_folders dismisses separate layer-101 popup menu_window_id if resolve_targets raises.
        dismissed_wids = []
        with mock.patch(
            "gemini_app_delegate.cli._open_folder_menu_items",
            return_value=[
                {
                    "name": "other-app",
                    "path": "~/dev/other-app",
                    "resolved_path": "/tmp/other-app",
                    "element_token": "m:9",
                    "menu_window_id": 502,
                }
            ],
        ), mock.patch(
            "gemini_app_delegate.cli._dismiss_open_menu_if_any",
            side_effect=lambda _c, _p, wid, **kw: dismissed_wids.append(wid),
        ):
            with self.assertRaises(gad.DelegateError) as ctx_unauth:
                gad._cua_mount_folders(
                    cua,
                    4242,
                    500,
                    [],
                    lambda _items: (_ for _ in ()).throw(
                        gad.DelegateError("missing folder", code="FOLDER_NOT_AUTHORIZED")
                    ),
                )
        self.assertEqual(ctx_unauth.exception.code, "FOLDER_NOT_AUTHORIZED")
        self.assertEqual(dismissed_wids, [502])

    def test_open_folder_menu_items_concurrent_async_poll_and_user_busy_retry(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        chip_els = [{"role": "AXButton", "label": "文件夹", "element_token": "chip:1"}]
        menu_opened_evt = gad.threading.Event()
        click_released_evt = gad.threading.Event()

        def blocking_click_token(pid, wid, tok, **kwargs):
            menu_opened_evt.set()
            # Simulate AppKit NSEventTrackingRunLoopMode holding AXPress for 0.45s before -25204 timeout.
            click_released_evt.wait(timeout=0.45)
            return {"ax_error": -25204, "ignored": True}

        def concurrent_read_menu(cua_arg, pid_arg, wid_arg):
            if not menu_opened_evt.is_set():
                return ([], wid_arg, [wid_arg])
            return (
                [
                    {"role": "AXMenu", "element_token": "p:1"},
                    {
                        "role": "AXMenuItem",
                        "title": "alpha-repo",
                        "value": "~/dev/alpha-repo",
                        "enabled": True,
                        "element_token": "p:2",
                    },
                ],
                777,
                [777],
            )

        with mock.patch.object(cua, "click_token", side_effect=blocking_click_token), mock.patch(
            "gemini_app_delegate.cli._cua_read_open_menu_elements", side_effect=concurrent_read_menu
        ):
            t0 = time.monotonic()
            items = gad._open_folder_menu_items(
                cua, 100, 200, chip_els, attempts=1, poll_timeout_sec=1.0, poll_interval_sec=0.02
            )
            elapsed = time.monotonic() - t0
            click_released_evt.set()
            cua.cleanup_pending_menu_clicks(timeout=0.5)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "alpha-repo")
        self.assertEqual(items[0]["menu_window_id"], 777)
        # Must return as soon as the menu appears without waiting 0.45s for click_token to finish!
        self.assertLess(elapsed, 0.30)

        # Scenario B: Transient user_busy payload + user_busy exception retry -> succeeds on 3rd click.
        busy_attempts = {"count": 0}

        def flaky_busy_click(pid, wid, tok, **kwargs):
            busy_attempts["count"] += 1
            if busy_attempts["count"] == 1:
                return {"status": "user_busy"}
            if busy_attempts["count"] == 2:
                raise gad.DelegateError("cua user_busy", code="CUA_CALL_FAILED", details={"stderr": "user_busy"})
            return {"ok": True}

        def menu_on_third(cua_arg, pid_arg, wid_arg):
            if busy_attempts["count"] < 3:
                return ([], wid_arg, [wid_arg])
            return (
                [
                    {"role": "AXMenu", "element_token": "p:1"},
                    {
                        "role": "AXMenuItem",
                        "title": "beta-repo",
                        "value": "~/dev/beta-repo",
                        "enabled": True,
                        "element_token": "p:3",
                    },
                ],
                778,
                [778],
            )

        with mock.patch.object(cua, "click_token", side_effect=flaky_busy_click), mock.patch.object(
            cua, "get_elements", return_value={"elements": chip_els}
        ), mock.patch(
            "gemini_app_delegate.cli._cua_read_open_menu_elements", side_effect=menu_on_third
        ), mock.patch("gemini_app_delegate.cli.CUA_USER_BUSY_RETRY_DELAY_SEC", 0.01):
            recovered = gad._open_folder_menu_items(
                cua, 100, 200, chip_els, attempts=1, poll_timeout_sec=0.5, poll_interval_sec=0.01
            )
        self.assertEqual(busy_attempts["count"], 3)
        self.assertEqual(recovered[0]["name"], "beta-repo")

        # Scenario C: Exhausting CUA_USER_BUSY_MAX_RETRIES raises CUA_USER_BUSY cleanly.
        with mock.patch.object(
            cua, "click_token", return_value={"status": "user_busy"}
        ), mock.patch.object(
            cua, "get_elements", return_value={"elements": chip_els}
        ), mock.patch(
            "gemini_app_delegate.cli._cua_read_open_menu_elements", return_value=([], 200, [200])
        ), mock.patch("gemini_app_delegate.cli.CUA_USER_BUSY_RETRY_DELAY_SEC", 0.01):
            with self.assertRaises(gad.DelegateError) as ctx_busy:
                gad._open_folder_menu_items(
                    cua, 100, 200, chip_els, attempts=1, poll_timeout_sec=0.2, poll_interval_sec=0.01
                )
        self.assertEqual(ctx_busy.exception.code, "CUA_USER_BUSY")

    def test_find_reuse_candidates_parent_mount_narrowest_first_and_cross_space_zero_menu_reuse(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            fake_home = td_path / "fake-home"
            broad_root = fake_home / "workspace"
            mid_parent = broad_root / "suite"
            target_proj = mid_parent / "service-alpha"
            sibling_proj = mid_parent / "service-beta"
            for p in (target_proj, sibling_proj):
                p.mkdir(parents=True)

            orig_cache, orig_jobs, orig_cfg = gad.CACHE_DIR, gad.JOBS_DIR, gad.ACCOUNTS_CONFIG_FILE
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.JOBS_DIR = gad.CACHE_DIR / "jobs"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"

                now = time.time()
                # 1. Home-mounted job must NEVER match non-home target_proj.
                gad.save_job(
                    {
                        "job_id": "gem-home-only",
                        "mode": "task",
                        "status": "completed",
                        "conversation_id": "c_home",
                        "workdir": str(fake_home / "notes"),
                        "mounted_folders": [{"name": "fake-home", "path": str(fake_home), "resolved_path": str(fake_home)}],
                        "created_ts": now - 10,
                    }
                )
                # 2. Disjoint historical sibling job (used to enrich anti-cross-contamination conflict detection!).
                gad.save_job(
                    {
                        "job_id": "gem-sibling-beta",
                        "mode": "task",
                        "status": "completed",
                        "conversation_id": "c_beta_hist",
                        "workdir": str(sibling_proj),
                        "mounted_folders": [{"name": "suite", "path": str(mid_parent), "resolved_path": str(mid_parent)}],
                        "created_ts": now - 9,
                    }
                )
                # 3. Parent-mounted thread contaminated by sibling project name in title -> MUST be rejected!
                gad.save_job(
                    {
                        "job_id": "gem-contaminated",
                        "title": "[service-beta] Refactor audio pipeline",
                        "mode": "task",
                        "status": "completed",
                        "conversation_id": "c_contaminated",
                        "workdir": str(mid_parent),
                        "mounted_folders": [{"name": "suite", "path": str(mid_parent), "resolved_path": str(mid_parent)}],
                        "created_ts": now - 8,
                    }
                )
                # 4. Broader parent mount (`broad_root`).
                gad.save_job(
                    {
                        "job_id": "gem-broad-parent",
                        "title": "Workspace maintenance",
                        "mode": "task",
                        "status": "completed",
                        "conversation_id": "c_broad",
                        "workdir": str(broad_root),
                        "mounted_folders": [
                            {"name": "workspace", "path": str(broad_root), "resolved_path": str(broad_root)}
                        ],
                        "created_ts": now - 5,
                    }
                )
                # 5. Narrower parent mount (`mid_parent`) -> MUST rank ahead of `c_broad` even though slightly older!
                gad.save_job(
                    {
                        "job_id": "gem-narrow-parent",
                        "title": "Suite shared helpers",
                        "mode": "task",
                        "status": "completed",
                        "conversation_id": "c_narrow",
                        "workdir": str(mid_parent),
                        "mounted_folders": [{"name": "suite", "path": str(mid_parent), "resolved_path": str(mid_parent)}],
                        "created_ts": now - 7,
                    }
                )
                # 6. Exact workdir match -> MUST rank #1.
                gad.save_job(
                    {
                        "job_id": "gem-exact-alpha",
                        "title": "[service-alpha] Initial bootstrap",
                        "mode": "task",
                        "status": "completed",
                        "conversation_id": "c_exact",
                        "workdir": str(target_proj),
                        "mounted_folders": [{"name": "suite", "path": str(mid_parent), "resolved_path": str(mid_parent)}],
                        "created_ts": now - 20,
                    }
                )

                sidebar_rows = [
                    {"conversation_id": "c_home", "description": "Home notes", "in_progress": False},
                    {"conversation_id": "c_contaminated", "description": "Suite task", "in_progress": False},
                    {"conversation_id": "c_broad", "description": "Workspace maintenance", "in_progress": False},
                    {"conversation_id": "c_narrow", "description": "Suite shared helpers", "in_progress": False},
                    {"conversation_id": "c_exact", "description": "service-alpha bootstrap", "in_progress": False},
                ]

                with mock.patch("pathlib.Path.home", return_value=fake_home):
                    enriched = gad._enrich_folders_from_job_history([], target_workdir=target_proj)
                    enriched_paths = {item["resolved_path"] for item in enriched}
                    self.assertIn(str(mid_parent), enriched_paths)
                    self.assertIn(str(sibling_proj), enriched_paths)

                    cands = gad._find_reuse_candidates(target_proj, sidebar_rows, authorized_folders=[])
                self.assertEqual(cands, ["c_exact", "c_narrow", "c_broad"])

                # End-to-end cross-Space (`on_current_space=False`) + `FOLDER_MENU_EMPTY` with ONLY parent-mounted `c_narrow`
                # idle in sidebar and empty `folders_cache.json`: succeeds with zero menu items and zero virtual display!
                sb_els = [
                    {
                        "role": "AXButton",
                        "identifier": "sidebar.conversation.c_narrow",
                        "description": "Suite shared helpers",
                        "selected": True,
                        "element_token": "s1:1",
                    },
                    {"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s1:2"},
                ]
                reused_els = [
                    {"role": "AXWindow", "title": "Gemini - Suite shared helpers"},
                    {
                        "role": "AXButton",
                        "identifier": "sidebar.conversation.c_narrow",
                        "description": "Suite shared helpers",
                        "selected": True,
                        "element_token": "s1:1",
                    },
                    {"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s1:2"},
                    {"role": "AXButton", "label": "移除", "element_token": "s2:1"},
                    {"role": "AXButton", "label": "suite", "help": str(mid_parent), "element_token": "s2:2"},
                    {"role": "AXTextArea", "description": "分配任务", "element_token": "s2:3"},
                ]
                send_els = list(reused_els) + [
                    {"role": "AXButton", "identifier": "send_button", "label": "提交", "enabled": True, "element_token": "s2:4"}
                ]
                after_els = [
                    {"role": "AXWindow", "title": "Gemini - Suite shared helpers"},
                    {"role": "AXButton", "identifier": "stop_button", "label": "停止回答", "element_token": "s3:1"},
                ]
                seq = iter([sb_els, reused_els, send_els, after_els])

                with mock.patch("pathlib.Path.home", return_value=fake_home), mock.patch.object(
                    cua, "find_gemini_window", return_value=(100, 200, {"on_current_space": False, "is_on_screen": False})
                ), mock.patch.object(
                    cua, "get_elements", side_effect=lambda *a, **kw: {"elements": next(seq, after_els)}
                ), mock.patch.object(cua, "type_into") as m_type, mock.patch.object(
                    cua, "click_token"
                ) as m_click, mock.patch.object(cua, "create_agent_display") as m_vd_create, mock.patch(
                    "gemini_app_delegate.cli._prepare_new_view", return_value=(True, reused_els)
                ), mock.patch(
                    "gemini_app_delegate.cli._cua_mount_folders",
                    side_effect=gad.DelegateError("empty off-space menu", code="FOLDER_MENU_EMPTY"),
                ), mock.patch("gemini_app_delegate.cli._dismiss_open_menu_if_any"), mock.patch(
                    "gemini_app_delegate.cli._dismiss_open_popover_if_any"
                ), mock.patch("gemini_app_delegate.cli._restore_sidebar"):
                    meta = gad.dispatch_task(
                        cua,
                        prompt="Update service-alpha inside parent mount",
                        workdir=target_proj,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        virtual_display="auto",
                    )

                self.assertTrue(meta["reused_conversation"])
                self.assertEqual(meta["reuse_reason"], "folder_menu_empty_fallback")
                self.assertEqual(meta["conversation_id"], "c_narrow")
                self.assertEqual(meta["mounted_folders"][0]["resolved_path"], str(mid_parent))
                m_vd_create.assert_not_called()
                m_type.assert_called_once()
                m_click.assert_called_once()
                gad._prune_in_flight_job(meta["job_id"])
            finally:
                gad.CACHE_DIR, gad.JOBS_DIR, gad.ACCOUNTS_CONFIG_FILE = orig_cache, orig_jobs, orig_cfg

    def test_virtual_display_lifecycle_mcp_keepalive_mirror_guard_and_modes(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            proj_dir = td_path / "my-app"
            proj_dir.mkdir(parents=True)
            orig_cache, orig_jobs, orig_cfg, orig_vd, orig_lock, orig_inf = (
                gad.CACHE_DIR,
                gad.JOBS_DIR,
                gad.ACCOUNTS_CONFIG_FILE,
                gad.VIRTUAL_DISPLAY_STATE_FILE,
                gad.LOCK_FILE,
                gad.IN_FLIGHT_FILE,
            )
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.JOBS_DIR = gad.CACHE_DIR / "jobs"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"
                gad.VIRTUAL_DISPLAY_STATE_FILE = gad.CACHE_DIR / "virtual_display.json"
                gad.LOCK_FILE = gad.CACHE_DIR / "dispatch.lock"
                gad.IN_FLIGHT_FILE = gad.CACHE_DIR / "in_flight.json"

                # 1. Mirrored virtual display guard (`(0, 0)` origin regression #9185): immediate removal + error.
                cua_mirror = gad.CuaClient(binary="/usr/bin/true", session=gad.DEFAULT_AGENT_DISPLAY_SESSION)
                with mock.patch.object(cua_mirror, "list_agent_displays", return_value=[]), mock.patch.object(
                    cua_mirror,
                    "create_agent_display",
                    return_value={"display_id": 99, "x": 0, "y": 0, "width": 1440, "height": 900},
                ), mock.patch.object(
                    cua_mirror,
                    "find_gemini_window",
                    return_value=(100, 200, {"bounds": {"x": 80, "y": 80, "w": 1200, "h": 820}, "on_current_space": False}),
                ), mock.patch.object(cua_mirror, "remove_agent_display") as m_rm_mirror:
                    with self.assertRaises(gad.DelegateError) as ctx_mir:
                        gad.enable_virtual_display(cua_mirror)
                self.assertEqual(ctx_mir.exception.code, "VIRTUAL_DISPLAY_MIRRORED_UNSAFE")
                m_rm_mirror.assert_called_once_with(99, session=gad.DEFAULT_AGENT_DISPLAY_SESSION)

                # 2. Keepalive spawn helper + loop exit behavior.
                self.assertIsNone(gad._start_virtual_display_keepalive_process("/usr/bin/true"))
                fake_popen_proc = mock.MagicMock(pid=54321)
                with mock.patch("subprocess.Popen", return_value=fake_popen_proc) as m_popen:
                    ka_pid = gad._start_virtual_display_keepalive_process("/opt/homebrew/bin/cua-driver", session="custom-vd")
                self.assertEqual(ka_pid, 54321)
                m_popen.assert_called_once()

                gad.save_virtual_display_state({"active": True, "session": "custom-vd", "keepalive_pid": os.getpid()})
                ka_list_calls = []

                def fake_ka_list(*, session=None):
                    ka_list_calls.append(session)
                    # Mark inactive after first heartbeat so the loop exits cleanly on next tick.
                    gad.save_virtual_display_state({"active": False, "session": "custom-vd"})
                    return [{"display_id": 7, "x": 1728, "y": 0, "width": 1440, "height": 900}]

                with mock.patch("time.sleep"), mock.patch.object(
                    cua_mirror, "list_agent_displays", side_effect=fake_ka_list
                ):
                    rc = gad._run_virtual_display_keepalive_loop(cua_mirror, session="custom-vd", interval_sec=5.0)
                self.assertEqual(rc, 0)
                self.assertEqual(ka_list_calls, ["custom-vd"])

                # 3. `display on | status | off` + custom session preservation + MCP `gemini_app_display`.
                cua_custom = gad.CuaClient(binary="/usr/bin/true", session="custom-vd")
                ext_disp = {"display_id": 77, "x": 1728, "y": 0, "width": 1440, "height": 900}
                win_state = {"bounds": {"x": 100, "y": 90, "w": 1180, "h": 800}, "on_current_space": False, "is_on_screen": False}

                def fake_set_frame(pid, wid, x, y, w, h, *, session=None):
                    win_state["bounds"] = {"x": x, "y": y, "w": w, "h": h}
                    win_state["on_current_space"] = x >= 1728
                    win_state["is_on_screen"] = x >= 1728
                    return {"ok": True}

                with mock.patch.object(cua_custom, "list_agent_displays", side_effect=[[], [ext_disp], [ext_disp]]), mock.patch.object(
                    cua_custom, "create_agent_display", return_value=ext_disp
                ) as m_create_vd, mock.patch.object(
                    cua_custom, "find_gemini_window", side_effect=lambda: (100, 200, dict(win_state))
                ), mock.patch.object(
                    cua_custom, "set_window_frame", side_effect=fake_set_frame
                ) as m_set_frame, mock.patch.object(
                    cua_custom, "remove_agent_display", return_value={"ok": True}
                ) as m_remove_vd, mock.patch.object(
                    cua_custom, "call", return_value={"ok": True}
                ) as m_raw_call, mock.patch(
                    "gemini_app_delegate.cli._start_virtual_display_keepalive_process", return_value=65432
                ), mock.patch(
                    "gemini_app_delegate.cli._is_pid_alive", return_value=True
                ), mock.patch(
                    "gemini_app_delegate.cli._stop_virtual_display_keepalive_process", return_value=True
                ) as m_stop_ka:
                    on_res = gad.enable_virtual_display(cua_custom, session="custom-vd", spawn_keepalive=True)
                    self.assertTrue(on_res["active"])
                    self.assertEqual(on_res["display_id"], 77)
                    self.assertEqual(on_res["keepalive_pid"], 65432)
                    self.assertTrue(on_res["gemini_window"]["on_virtual_display"])
                    # Custom active display session MUST NOT be destroyed by end_session during `on` or `status`!
                    self.assertEqual(m_raw_call.call_count, 0)

                    st_res = gad.inspect_virtual_display_status(cua_custom, session="custom-vd")
                    self.assertTrue(st_res["active"])
                    self.assertTrue(st_res["keepalive_running"])
                    self.assertTrue(st_res["gemini_window"]["on_virtual_display"])
                    self.assertEqual(m_raw_call.call_count, 0)

                    off_res = gad.disable_virtual_display(cua_custom, session="custom-vd")
                    self.assertFalse(off_res["active"])
                    self.assertTrue(off_res["restored_window"])
                    self.assertTrue(off_res["stopped_keepalive"])
                    self.assertEqual(off_res["removed_display_ids"], [77])
                    m_stop_ka.assert_called_once_with(65432)
                    m_remove_vd.assert_called_once_with(77, session="custom-vd")
                    self.assertEqual(win_state["bounds"], {"x": 100.0, "y": 90.0, "w": 1180.0, "h": 800.0})
                    self.assertEqual(m_create_vd.call_count, 1)
                    self.assertEqual(m_set_frame.call_count, 2)

                with mock.patch("gemini_app_delegate.cli.enable_virtual_display", return_value={"ok": True, "action": "on"}) as m_mcp_on, mock.patch(
                    "gemini_app_delegate.cli.inspect_virtual_display_status", return_value={"ok": True, "action": "status"}
                ) as m_mcp_st, mock.patch(
                    "gemini_app_delegate.cli.disable_virtual_display", return_value={"ok": True, "action": "off"}
                ) as m_mcp_off:
                    self.assertEqual(gad._handle_mcp_tool("gemini_app_display", {"action": "on"})["action"], "on")
                    self.assertEqual(gad._handle_mcp_tool("gemini_app_display", {})["action"], "status")
                    self.assertEqual(gad._handle_mcp_tool("gemini_app_display", {"action": "off"})["action"], "off")
                    m_mcp_on.assert_called_once()
                    m_mcp_st.assert_called_once()
                    m_mcp_off.assert_called_once()
                    with self.assertRaises(gad.DelegateError) as ctx_bad_act:
                        gad._handle_mcp_tool("gemini_app_display", {"action": "bogus"})
                    self.assertEqual(ctx_bad_act.exception.code, "INVALID_ACTION")

                # 4. Dispatch `virtual_display_mode` policies: same-Space invariant vs cross-Space `off` / `auto` / `persistent`.
                cua_disp = gad.CuaClient(binary="/usr/bin/true")
                sb_empty = [{"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s1:1"}]
                comp_els = [{"role": "AXTextArea", "description": "分配任务", "element_token": "s2:1"}]
                send_els = comp_els + [
                    {"role": "AXButton", "identifier": "send_button", "label": "提交", "enabled": True, "element_token": "s2:2"}
                ]
                after_els = [
                    {"role": "AXWindow", "title": "Gemini - my-app"},
                    {"role": "AXButton", "identifier": "stop_button", "label": "停止回答", "element_token": "s3:1"},
                    {"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s1:1"},
                    {
                        "role": "AXButton",
                        "identifier": "sidebar.conversation.c_vd_new",
                        "description": "my-app task",
                        "selected": True,
                        "element_token": "s3:2",
                    },
                ]

                # 4a. Same-Space (`on_current_space=True`) + `virtual_display='auto'` -> NEVER triggers virtual display!
                with mock.patch.object(
                    cua_disp,
                    "find_gemini_window",
                    return_value=(100, 200, {"on_current_space": True, "is_on_screen": True, "bounds": {"x": 50, "y": 50, "w": 1200, "h": 800}}),
                ), mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=False), mock.patch.object(
                    cua_disp, "get_elements", return_value={"elements": sb_empty}
                ), mock.patch("gemini_app_delegate.cli._prepare_new_view", return_value=(False, comp_els)), mock.patch(
                    "gemini_app_delegate.cli._cua_mount_folders",
                    side_effect=gad.DelegateError("empty same-space menu", code="FOLDER_MENU_EMPTY"),
                ), mock.patch.object(cua_disp, "list_agent_displays") as m_same_list, mock.patch.object(
                    cua_disp, "create_agent_display"
                ) as m_same_create, mock.patch("gemini_app_delegate.cli._dismiss_open_menu_if_any"), mock.patch(
                    "gemini_app_delegate.cli._dismiss_open_popover_if_any"
                ), mock.patch("gemini_app_delegate.cli._restore_sidebar"):
                    with self.assertRaises(gad.DelegateError) as ctx_same:
                        gad.dispatch_task(
                            cua_disp,
                            prompt="Same-space task",
                            workdir=proj_dir,
                            extra_folders=[],
                            context_files=[],
                            result_file=None,
                            direct_edit=False,
                            allow_home=False,
                            caller="antigravity",
                            mode="task",
                            virtual_display="auto",
                        )
                self.assertEqual(ctx_same.exception.code, "FOLDER_MENU_EMPTY")
                m_same_list.assert_not_called()
                m_same_create.assert_not_called()

                # 4b. Cross-Space (`on_current_space=False`) + `virtual_display='off'` -> 1-step actionable hint, zero virtual display.
                with mock.patch.object(
                    cua_disp,
                    "find_gemini_window",
                    return_value=(100, 200, {"on_current_space": False, "is_on_screen": False, "bounds": {"x": 50, "y": 50, "w": 1200, "h": 800}}),
                ), mock.patch.object(cua_disp, "get_elements", return_value={"elements": sb_empty}), mock.patch(
                    "gemini_app_delegate.cli._prepare_new_view", return_value=(False, comp_els)
                ), mock.patch(
                    "gemini_app_delegate.cli._cua_mount_folders",
                    side_effect=gad.DelegateError("empty cross-space menu", code="FOLDER_MENU_EMPTY"),
                ), mock.patch.object(cua_disp, "create_agent_display") as m_off_create, mock.patch(
                    "gemini_app_delegate.cli._dismiss_open_menu_if_any"
                ), mock.patch("gemini_app_delegate.cli._dismiss_open_popover_if_any"), mock.patch(
                    "gemini_app_delegate.cli._restore_sidebar"
                ):
                    with self.assertRaises(gad.DelegateError) as ctx_off:
                        gad.dispatch_task(
                            cua_disp,
                            prompt="Cross-space off mode",
                            workdir=proj_dir,
                            extra_folders=[],
                            context_files=[],
                            result_file=None,
                            direct_edit=False,
                            allow_home=False,
                            caller="antigravity",
                            mode="task",
                            virtual_display="off",
                        )
                self.assertEqual(ctx_off.exception.code, "FOLDER_MENU_EMPTY")
                self.assertIn("gemini-app-delegate display on", str(ctx_off.exception))
                self.assertIn("--virtual-display auto", str(ctx_off.exception))
                self.assertEqual(ctx_off.exception.details["virtual_display_mode"], "off")
                m_off_create.assert_not_called()

                # 4c. Cross-Space (`on_current_space=False`) + `virtual_display='auto'` -> Layer 3 rescue succeeds and cleans up in `finally`!
                mount_attempts = {"n": 0}

                def mount_succeeds_after_vd(*args, **kwargs):
                    mount_attempts["n"] += 1
                    if mount_attempts["n"] == 1:
                        raise gad.DelegateError("off-space menu empty", code="FOLDER_MENU_EMPTY")
                    return (
                        [{"name": "my-app", "path": str(proj_dir), "resolved_path": str(proj_dir)}],
                        [{"name": "my-app", "path": str(proj_dir), "resolved_path": str(proj_dir)}],
                        comp_els,
                    )

                auto_seq = iter([sb_empty, send_els, after_els])
                frame_moves = []
                with mock.patch.object(
                    cua_disp,
                    "find_gemini_window",
                    return_value=(100, 200, {"on_current_space": False, "is_on_screen": False, "bounds": {"x": 60, "y": 70, "w": 1200, "h": 820}}),
                ), mock.patch.object(
                    cua_disp, "get_elements", side_effect=lambda *a, **kw: {"elements": next(auto_seq, after_els)}
                ), mock.patch("gemini_app_delegate.cli._prepare_new_view", return_value=(False, comp_els)), mock.patch(
                    "gemini_app_delegate.cli._cua_mount_folders", side_effect=mount_succeeds_after_vd
                ), mock.patch("gemini_app_delegate.native_ax.is_fullscreen_video_active", return_value=(False, None)), mock.patch.object(
                    cua_disp, "list_agent_displays", return_value=[]
                ), mock.patch.object(
                    cua_disp, "create_agent_display", return_value=ext_disp
                ) as m_auto_create, mock.patch.object(
                    cua_disp, "set_window_frame", side_effect=lambda pid, wid, x, y, w, h, **kw: frame_moves.append((x, y, w, h))
                ), mock.patch.object(cua_disp, "remove_agent_display") as m_auto_rm, mock.patch.object(
                    cua_disp, "type_into"
                ), mock.patch.object(cua_disp, "click_token"), mock.patch.object(cua_disp, "call"), mock.patch(
                    "gemini_app_delegate.cli._dismiss_open_menu_if_any"
                ), mock.patch("gemini_app_delegate.cli._dismiss_open_popover_if_any"), mock.patch(
                    "gemini_app_delegate.cli._restore_sidebar"
                ):
                    meta_auto = gad.dispatch_task(
                        cua_disp,
                        prompt="Cross-space auto rescue",
                        workdir=proj_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        virtual_display="auto",
                    )

                self.assertEqual(mount_attempts["n"], 2)
                m_auto_create.assert_called_once()
                m_auto_rm.assert_called_once_with(77, session=gad.DEFAULT_AGENT_DISPLAY_SESSION)
                # First move parks onto virtual display (x >= 1728), second move in `finally` restores (60.0, 70.0, 1200.0, 820.0).
                self.assertEqual(len(frame_moves), 2)
                self.assertGreaterEqual(frame_moves[0][0], 1728)
                self.assertEqual(frame_moves[1], (60.0, 70.0, 1200.0, 820.0))
                self.assertEqual(meta_auto["conversation_id"], "c_vd_new")
                self.assertEqual(meta_auto["virtual_display_rescue"]["mode"], "auto")
                self.assertTrue(meta_auto["virtual_display_rescue"]["ephemeral_cleaned_up"])
                gad._prune_in_flight_job(meta_auto["job_id"])

                # 4d. Cross-Space (`on_current_space=False`) + `virtual_display='persistent'` -> parks and persists `virtual_display.json`!
                mount_attempts["n"] = 0
                pers_seq = iter([sb_empty, send_els, after_els])
                pers_moves = []
                with mock.patch.object(
                    cua_disp,
                    "find_gemini_window",
                    return_value=(100, 200, {"on_current_space": False, "is_on_screen": False, "bounds": {"x": 60, "y": 70, "w": 1200, "h": 820}}),
                ), mock.patch.object(
                    cua_disp, "get_elements", side_effect=lambda *a, **kw: {"elements": next(pers_seq, after_els)}
                ), mock.patch("gemini_app_delegate.cli._prepare_new_view", return_value=(False, comp_els)), mock.patch(
                    "gemini_app_delegate.cli._cua_mount_folders", side_effect=mount_succeeds_after_vd
                ), mock.patch.object(cua_disp, "list_agent_displays", return_value=[]), mock.patch.object(
                    cua_disp, "create_agent_display", return_value=ext_disp
                ), mock.patch.object(
                    cua_disp, "set_window_frame", side_effect=lambda pid, wid, x, y, w, h, **kw: pers_moves.append((x, y, w, h))
                ), mock.patch.object(cua_disp, "remove_agent_display") as m_pers_rm, mock.patch.object(
                    cua_disp, "type_into"
                ), mock.patch.object(cua_disp, "click_token"), mock.patch.object(cua_disp, "call"), mock.patch(
                    "gemini_app_delegate.cli._dismiss_open_menu_if_any"
                ), mock.patch("gemini_app_delegate.cli._dismiss_open_popover_if_any"), mock.patch(
                    "gemini_app_delegate.cli._restore_sidebar"
                ):
                    meta_pers = gad.dispatch_task(
                        cua_disp,
                        prompt="Cross-space persistent rescue",
                        workdir=proj_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        virtual_display="persistent",
                    )

                m_pers_rm.assert_not_called()
                self.assertEqual(len(pers_moves), 1)
                self.assertFalse(meta_pers["virtual_display_rescue"]["ephemeral_cleaned_up"])
                saved_vd_state = gad.load_virtual_display_state()
                self.assertTrue(saved_vd_state["active"])
                self.assertEqual(saved_vd_state["display_id"], 77)
                gad._prune_in_flight_job(meta_pers["job_id"])
            finally:
                (
                    gad.CACHE_DIR,
                    gad.JOBS_DIR,
                    gad.ACCOUNTS_CONFIG_FILE,
                    gad.VIRTUAL_DISPLAY_STATE_FILE,
                    gad.LOCK_FILE,
                    gad.IN_FLIGHT_FILE,
                ) = (orig_cache, orig_jobs, orig_cfg, orig_vd, orig_lock, orig_inf)


class TestWave5VideoAssertionAppLeaseInProcessAXFocusAndQuotaReset(unittest.TestCase):
    def test_bonus_quota_reset_timestamp_popover_parsing_and_exhaustion_failover_signal(self):
        # 1. Exact Chinese & English live popover snapshots where Carbon / Neon names were replaced by reset copy.
        zh_buttons = [
            {"label": "日常帮助、Helium", "enabled": True, "selected": True, "_ref": 11},
            {"label": "更深入的分析、用量限额重置时间：12月28日 20:06", "enabled": False, "selected": False, "_ref": 12},
            {"label": "代码和复杂工作、用量限额重置时间：12月28日 20:06", "enabled": False, "selected": False, "_ref": 13},
        ]
        parsed_zh = native_ax.parse_model_popover_snapshot(zh_buttons, trigger_description="Helium，选择模型")
        self.assertEqual([m["key"] for m in parsed_zh["models"]], ["helium", "neon", "carbon"])
        self.assertNotIn("06", [m["key"] for m in parsed_zh["models"]])
        carbon_zh = native_ax.match_requested_model(parsed_zh["models"], "carbon")
        neon_zh = native_ax.match_requested_model(parsed_zh["models"], "neon")
        self.assertIsNotNone(carbon_zh)
        self.assertIsNotNone(neon_zh)
        self.assertEqual(carbon_zh["name"], "Carbon")
        self.assertFalse(carbon_zh["enabled"])
        self.assertTrue(carbon_zh["quota_reached"])
        self.assertTrue(neon_zh["quota_reached"])

        en_buttons = [
            {"label": "Everyday help, Helium", "enabled": True, "selected": True},
            {"label": "Deeper analysis, Usage limit resets Dec 28, 8:06 PM", "enabled": True, "selected": False},
            {"label": "Coding & complex work, Limit resets at 20:06", "enabled": False, "selected": False},
        ]
        parsed_en = native_ax.parse_model_popover_snapshot(en_buttons, trigger_description="Helium, Choose model")
        self.assertEqual([m["key"] for m in parsed_en["models"]], ["helium", "neon", "carbon"])
        self.assertTrue(parsed_en["models"][1]["quota_reached"])
        self.assertTrue(parsed_en["models"][2]["quota_reached"])

        # 2. End-to-end `NativeGeminiSession.select_model('carbon')` raises `MODEL_QUOTA_EXHAUSTED:carbon:...`
        #    (which maps to `DelegateError(code='MODEL_QUOTA_EXHAUSTED')`, NOT `MODEL_NOT_AVAILABLE`).
        class DummyQuotaAX:
            def release(self, ref):
                pass

        sess = native_ax.NativeGeminiSession.__new__(native_ax.NativeGeminiSession)
        sess.pid = 88
        sess._ax = DummyQuotaAX()
        sess.dismiss_open_popover_if_any = lambda: False
        sess._open_model_popover = lambda: (999, "Helium，选择模型")
        sess._collect_direct_popover_buttons = lambda pop: [dict(b) for b in zh_buttons]

        class NoopFG:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def restore(self, **kw):
                return False

        with mock.patch("gemini_app_delegate.native_ax._acquire_focus_guard", return_value=NoopFG()):
            with self.assertRaises(RuntimeError) as ctx_rt:
                sess.select_model("carbon", mode="task")
        self.assertTrue(str(ctx_rt.exception).startswith("MODEL_QUOTA_EXHAUSTED:carbon:"))
        mapped_err = gad._map_native_runtime_error(ctx_rt.exception, requested_model="carbon")
        self.assertEqual(mapped_err.code, "MODEL_QUOTA_EXHAUSTED")

    def test_p0_3_iokit_display_sleep_assertion_and_virtual_display_hotplug_guard(self):
        # 1. `_AXLib.is_display_sleep_prevented` + `is_fullscreen_video_active` filtering logic
        ax_stub = native_ax._AXLib.__new__(native_ax._AXLib)

        # System daemon (`WindowServer`) without `AssertionOnBehalfOfPID` or non-display sleep assertion -> ignored
        ax_stub._copy_assertions_by_process_dict = lambda: {
            "120": [
                {
                    "AssertType": "PreventUserIdleDisplaySleep",
                    "AssertLevel": 255,
                    "Process Name": "WindowServer",
                    "AssertName": "com.apple.windowserver.idle",
                }
            ],
            "450": [
                {
                    "AssertType": "PreventUserIdleSystemSleep",
                    "AssertLevel": 255,
                    "Process Name": "cloudd",
                    "AssertName": "Background sync",
                }
            ],
        }
        ax_stub._query_active_space_ids_and_fullscreen = lambda: ({10}, [])
        self.assertEqual(ax_stub.is_display_sleep_prevented(), (False, None))
        self.assertEqual(ax_stub.is_fullscreen_video_active(), (False, None))

        # Desktop IDE holding `NoDisplaySleepAssertion` while SkyLight confirms NO active type==4 Fullscreen Space -> False
        ax_stub._copy_assertions_by_process_dict = lambda: {
            "9901": [
                {
                    "AssertType": "NoDisplaySleepAssertion",
                    "AssertLevel": 255,
                    "Process Name": "SampleIDE",
                    "AssertName": "Electron",
                }
            ]
        }
        ax_stub._query_active_space_ids_and_fullscreen = lambda: ({10}, [])
        self.assertTrue(ax_stub.is_display_sleep_prevented()[0])
        self.assertEqual(ax_stub.is_fullscreen_video_active(), (False, None))

        # When SkyLight space topology is unavailable (empty active_spaces), conservatively fall back to assertion-only
        ax_stub._query_active_space_ids_and_fullscreen = lambda: (set(), [])
        self.assertTrue(ax_stub.is_fullscreen_video_active()[0])

        # Real video playback (`IINA` holding `NoDisplaySleepAssertion` + SkyLight `type == 4` Space)
        ax_stub._copy_assertions_by_process_dict = lambda: {
            "8812": [
                {
                    "AssertType": "NoDisplaySleepAssertion",
                    "AssertLevel": 255,
                    "Process Name": "IINA",
                    "AssertName": "Playing video",
                }
            ]
        }
        ax_stub._query_active_space_ids_and_fullscreen = lambda: (
            {404},
            [{"space_id": 404, "display_uuid": "MAIN-UUID", "pid": 8812, "owner": "IINA"}],
        )
        prev_ok, prev_reason = ax_stub.is_display_sleep_prevented()
        self.assertTrue(prev_ok)
        self.assertIn("IINA", prev_reason)
        fs_ok, fs_reason = ax_stub.is_fullscreen_video_active()
        self.assertTrue(fs_ok)
        self.assertIn("fullscreen_space=IINA", fs_reason)

        # 2. `cli.py` refuses cold-creating an ephemeral virtual display in `auto` mode during active fullscreen video,
        #    while allowing reuse of an existing virtual display or explicit `persistent` mode!
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            proj_dir = td_path / "video-safe-app"
            proj_dir.mkdir(parents=True)
            orig_cache, orig_jobs, orig_cfg, orig_vd, orig_lock, orig_inf = (
                gad.CACHE_DIR,
                gad.JOBS_DIR,
                gad.ACCOUNTS_CONFIG_FILE,
                gad.VIRTUAL_DISPLAY_STATE_FILE,
                gad.LOCK_FILE,
                gad.IN_FLIGHT_FILE,
            )
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.JOBS_DIR = gad.CACHE_DIR / "jobs"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"
                gad.VIRTUAL_DISPLAY_STATE_FILE = gad.CACHE_DIR / "virtual_display.json"
                gad.LOCK_FILE = gad.CACHE_DIR / "dispatch.lock"
                gad.IN_FLIGHT_FILE = gad.CACHE_DIR / "in_flight.json"

                cua_disp = gad.CuaClient(binary="/usr/bin/true")
                ext_disp = {"display_id": 77, "x": 1728, "y": 0, "width": 1440, "height": 900}
                sb_empty = [{"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s1:1"}]
                comp_els = [{"role": "AXTextArea", "description": "分配任务", "element_token": "s2:1"}]
                send_els = comp_els + [
                    {"role": "AXButton", "identifier": "send_button", "label": "提交", "enabled": True, "element_token": "s2:2"}
                ]
                after_els = [
                    {"role": "AXWindow", "title": "Gemini - video-safe-app"},
                    {"role": "AXButton", "identifier": "stop_button", "label": "停止回答", "element_token": "s3:1"},
                    {"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s1:1"},
                    {"role": "AXButton", "identifier": "sidebar.conversation.c_vid_ok", "description": "video task", "selected": True, "element_token": "s3:2"},
                ]

                # Case A: `virtual_display='auto'` + `existing_vds=[]` + `is_fullscreen_video_active=True` -> SKIPPED!
                with mock.patch.object(
                    cua_disp,
                    "find_gemini_window",
                    return_value=(100, 200, {"on_current_space": False, "is_on_screen": False, "bounds": {"x": 60, "y": 70, "w": 1200, "h": 820}}),
                ), mock.patch.object(
                    cua_disp, "get_elements", return_value={"elements": sb_empty}
                ), mock.patch("gemini_app_delegate.cli._prepare_new_view", return_value=(False, comp_els)), mock.patch(
                    "gemini_app_delegate.cli._cua_mount_folders",
                    side_effect=gad.DelegateError("off-space menu empty", code="FOLDER_MENU_EMPTY"),
                ), mock.patch.object(cua_disp, "list_agent_displays", return_value=[]), mock.patch.object(
                    cua_disp, "create_agent_display"
                ) as m_cold_create, mock.patch(
                    "gemini_app_delegate.native_ax.is_fullscreen_video_active",
                    return_value=(True, "IINA (NoDisplaySleepAssertion: Playing video)"),
                ), mock.patch("gemini_app_delegate.cli._dismiss_open_menu_if_any"), mock.patch(
                    "gemini_app_delegate.cli._dismiss_open_popover_if_any"
                ), mock.patch("gemini_app_delegate.cli._restore_sidebar"):
                    with self.assertRaises(gad.DelegateError) as ctx_vid:
                        gad.dispatch_task(
                            cua_disp,
                            prompt="Should not cold hotplug during fullscreen movie",
                            workdir=proj_dir,
                            extra_folders=[],
                            context_files=[],
                            result_file=None,
                            direct_edit=False,
                            allow_home=False,
                            caller="antigravity",
                            mode="task",
                            virtual_display="auto",
                            failover=False,
                        )
                self.assertEqual(ctx_vid.exception.code, "FULLSCREEN_VIDEO_ACTIVE_DISPLAY_HOTPLUG_SKIPPED")
                self.assertIn("gemini-app-delegate display on", str(ctx_vid.exception))
                self.assertIn("--virtual-display persistent", str(ctx_vid.exception))
                self.assertIn("--reuse-conversation auto", str(ctx_vid.exception))
                m_cold_create.assert_not_called()

                # Case B: `virtual_display='auto'` + `existing_vds=[ext_disp]` (reused!) + video active -> ALLOWED without cold create!
                mount_cnt = {"n": 0}

                def mount_after_park(*args, **kwargs):
                    mount_cnt["n"] += 1
                    if mount_cnt["n"] == 1:
                        raise gad.DelegateError("off-space menu empty", code="FOLDER_MENU_EMPTY")
                    return (
                        [{"name": "video-safe-app", "path": str(proj_dir), "resolved_path": str(proj_dir)}],
                        [{"name": "video-safe-app", "path": str(proj_dir), "resolved_path": str(proj_dir)}],
                        comp_els,
                    )

                reused_seq = iter([sb_empty, send_els, after_els])
                with mock.patch.object(
                    cua_disp,
                    "find_gemini_window",
                    return_value=(100, 200, {"on_current_space": False, "is_on_screen": False, "bounds": {"x": 60, "y": 70, "w": 1200, "h": 820}}),
                ), mock.patch.object(
                    cua_disp, "get_elements", side_effect=lambda *a, **kw: {"elements": next(reused_seq, after_els)}
                ), mock.patch("gemini_app_delegate.cli._prepare_new_view", return_value=(False, comp_els)), mock.patch(
                    "gemini_app_delegate.cli._cua_mount_folders", side_effect=mount_after_park
                ), mock.patch.object(cua_disp, "list_agent_displays", return_value=[ext_disp]), mock.patch.object(
                    cua_disp, "create_agent_display"
                ) as m_reuse_create, mock.patch.object(cua_disp, "set_window_frame"), mock.patch.object(
                    cua_disp, "remove_agent_display"
                ) as m_reuse_rm, mock.patch.object(cua_disp, "type_into"), mock.patch.object(
                    cua_disp, "click_token"
                ), mock.patch.object(cua_disp, "call"), mock.patch(
                    "gemini_app_delegate.native_ax.is_fullscreen_video_active",
                    return_value=(True, "IINA (NoDisplaySleepAssertion)"),
                ), mock.patch("gemini_app_delegate.cli._dismiss_open_menu_if_any"), mock.patch(
                    "gemini_app_delegate.cli._dismiss_open_popover_if_any"
                ), mock.patch("gemini_app_delegate.cli._restore_sidebar"):
                    meta_reused_vd = gad.dispatch_task(
                        cua_disp,
                        prompt="Reuse existing virtual display safely",
                        workdir=proj_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        virtual_display="auto",
                    )
                m_reuse_create.assert_not_called()
                m_reuse_rm.assert_not_called()
                self.assertTrue(meta_reused_vd["virtual_display_rescue"]["reused_existing_display"])
                gad._prune_in_flight_job(meta_reused_vd["job_id"])
            finally:
                (
                    gad.CACHE_DIR,
                    gad.JOBS_DIR,
                    gad.ACCOUNTS_CONFIG_FILE,
                    gad.VIRTUAL_DISPLAY_STATE_FILE,
                    gad.LOCK_FILE,
                    gad.IN_FLIGHT_FILE,
                ) = (orig_cache, orig_jobs, orig_cfg, orig_vd, orig_lock, orig_inf)

    def test_p0_2_app_lease_unix_socket_hello_begin_renew_end_and_silent_degradation(self):
        # Short `/tmp` socket path to stay well within macOS 104-byte `sun_path` limit.
        # When running on a normal macOS host, binds a real filesystem `AF_UNIX` listening socket;
        # when running inside a Seatbelt sandbox that blocks `bind()` (`EPERM`), transparently spawns
        # real `socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)` streams on the same protocol handler.
        sock_dir = Path(tempfile.mkdtemp(prefix="gad-lease-", dir="/tmp"))
        sock_path = sock_dir / "ai-protection.sock"
        received_messages = []
        stop_evt = threading.Event()
        response_code = {"code": "accepted"}
        workers = []

        def handle_conn(conn: socket.socket):
            buf = b""
            welcomed = False
            session_holder = ""
            try:
                conn.settimeout(1.0)
                while not stop_evt.is_set():
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        msg = json.loads(line.decode("utf-8"))
                        received_messages.append(msg)
                        if not welcomed:
                            if msg.get("action") == "session.hello" and msg.get("protocolVersion") == 1:
                                welcomed = True
                                session_holder = msg.get("holderId", "")
                                conn.sendall(b'{"action":"session.ready","protocolVersion":1}\n')
                            else:
                                conn.sendall(b'{"action":"session.error","code":"invalid_handshake","message":"bad"}\n')
                                return
                        else:
                            req_id = msg.get("requestId", "")
                            if msg.get("holderId") != session_holder:
                                conn.sendall(b'{"action":"session.error","code":"holder_id_mismatch","message":"mismatch"}\n')
                                return
                            reply = {
                                "requestId": req_id,
                                "code": response_code["code"],
                                "effectiveLeaseSeconds": msg.get("leaseSeconds"),
                            }
                            conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv_thread = None
        use_socketpair_fallback = False
        try:
            srv.bind(str(sock_path))
            srv.listen(8)
            srv.settimeout(0.1)
        except PermissionError:
            srv.close()
            srv = None
            use_socketpair_fallback = True
            sock_path.touch()

        if srv is not None:
            def server_loop():
                while not stop_evt.is_set():
                    try:
                        c, _ = srv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    t = threading.Thread(target=handle_conn, args=(c,), daemon=True)
                    t.start()
                    workers.append(t)

            srv_thread = threading.Thread(target=server_loop, daemon=True)
            srv_thread.start()

        def make_socketpair_conn(_path: Path) -> socket.socket:
            client_end, server_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            t = threading.Thread(target=handle_conn, args=(server_end,), daemon=True)
            t.start()
            workers.append(t)
            return client_end

        orig_cache, orig_jobs, orig_inf, orig_client = (
            gad.CACHE_DIR,
            gad.JOBS_DIR,
            gad.IN_FLIGHT_FILE,
            gad._APP_LEASE_CLIENT,
        )
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td).resolve()
                gad.CACHE_DIR = td_path / "cache"
                gad.JOBS_DIR = gad.CACHE_DIR / "jobs"
                gad.IN_FLIGHT_FILE = gad.CACHE_DIR / "in_flight.json"
                res_file = td_path / "result.md"

                with mock.patch.dict(os.environ, {gad.APP_LEASE_SOCKET_ENV: str(sock_path)}, clear=False):
                    test_client = gad.AppLeaseClient()
                    if use_socketpair_fallback:
                        test_client._connect_unix_socket = make_socketpair_conn
                    gad._APP_LEASE_CLIENT = test_client

                    # 1. `_register_in_flight_job` -> `session.hello` + `lease.begin`
                    gad._register_in_flight_job(
                        job_id="gem-lease-01",
                        account="acct@example.com",
                        mode="task",
                        caller="antigravity",
                        workdir=str(td_path),
                        result_file=str(res_file),
                        sentinel=gad.make_sentinel("gem-lease-01"),
                    )
                    # 2. `wait_for_job` (> 900s simulated monotonic jump) -> `lease.renew` on the same authenticated holder!
                    gad.save_job(
                        {
                            "job_id": "gem-lease-01",
                            "mode": "task",
                            "status": "running",
                            "created_ts": time.time(),
                            "result_file": str(res_file),
                            "sentinel": gad.make_sentinel("gem-lease-01"),
                        }
                    )
                    fake_clock = {"t": 1000.0}

                    def fake_monotonic():
                        return fake_clock["t"]

                    def fake_sleep(sec):
                        # Jump > 900s on first sleep to trigger periodic `lease.renew`, then write sentinel!
                        if fake_clock["t"] < 1950.0:
                            fake_clock["t"] += 905.0
                        else:
                            res_file.write_text(f"Done\n{gad.make_sentinel('gem-lease-01')}\n", encoding="utf-8")
                            fake_clock["t"] += 1.0

                    with mock.patch("gemini_app_delegate.cli.time.monotonic", side_effect=fake_monotonic), mock.patch(
                        "gemini_app_delegate.cli.time.sleep", side_effect=fake_sleep
                    ):
                        done_info = gad.wait_for_job("gem-lease-01", timeout_sec=3600.0, poll_interval=1.0)
                    self.assertEqual(done_info["status"], "completed")

                    actions_seen = [m.get("action") for m in received_messages]
                    self.assertEqual(actions_seen[0], "session.hello")
                    self.assertIn("lease.begin", actions_seen)
                    self.assertIn("lease.renew", actions_seen)
                    self.assertEqual(actions_seen[-1], "lease.end")

                    hello_msg = received_messages[0]
                    self.assertEqual(hello_msg["holderId"], "gemini-app-delegate:gem-lease-01")
                    self.assertEqual(hello_msg["clientName"], "gemini-app-delegate")
                    self.assertEqual(hello_msg["pid"], os.getpid())

                    begin_msg = next(m for m in received_messages if m.get("action") == "lease.begin")
                    self.assertEqual(begin_msg["appKey"], "com.google.GeminiMacOS")
                    self.assertEqual(begin_msg["leaseSeconds"], 1800)

                    # 3. `not_entitled` + `"off"` + missing socket degrade 100% silently without raising!
                    response_code["code"] = "not_entitled"
                    resp_ne = test_client.begin_lease("gem-lease-ne")
                    self.assertEqual(resp_ne.get("code"), "not_entitled")
                    test_client.close_all()

                with mock.patch.dict(os.environ, {gad.APP_LEASE_SOCKET_ENV: "off"}, clear=False):
                    off_client = gad.AppLeaseClient()
                    self.assertIsNone(off_client.resolve_socket_path())
                    self.assertIsNone(off_client.begin_lease("gem-off"))

                missing_client = gad.AppLeaseClient(socket_path=td_path / "nonexistent.sock")
                self.assertIsNone(missing_client.begin_lease("gem-missing"))
        finally:
            stop_evt.set()
            if srv is not None:
                try:
                    srv.close()
                except Exception:
                    pass
            if srv_thread is not None:
                srv_thread.join(timeout=1.0)
            for w in workers:
                w.join(timeout=0.5)
            shutil.rmtree(sock_dir, ignore_errors=True)
            gad.CACHE_DIR, gad.JOBS_DIR, gad.IN_FLIGHT_FILE, gad._APP_LEASE_CLIENT = (
                orig_cache,
                orig_jobs,
                orig_inf,
                orig_client,
            )

    def test_p1_1_window_id_o1_match_and_in_process_passive_probe_zero_cua_fork(self):
        # 1. `NativeGeminiSession.__enter__` O(1) exact `window_id` match skips 10-level subtree `_walk_find`!
        class O1FakeAppSvc:
            def AXUIElementCreateApplication(self, pid):
                return 500

        class O1FakeAX:
            def __init__(self):
                self.app_svc = O1FakeAppSvc()
                self.retained = []
                self.released = []

            def is_trusted(self):
                return True

            def set_timeout(self, el, sec):
                return 0

            def attr_children(self, el, attr="AXWindows"):
                return [501, 502]

            def window_id_for_element(self, w):
                return {501: 9001, 502: 9002}.get(w)

            def retain(self, ref):
                self.retained.append(ref)
                return ref

            def release(self, ref):
                self.released.append(ref)

        fake_ax = O1FakeAX()
        with mock.patch("gemini_app_delegate.native_ax._get_ax", return_value=fake_ax), mock.patch(
            "gemini_app_delegate.native_ax.is_screen_locked", return_value=False
        ), mock.patch(
            "gemini_app_delegate.native_ax._walk_find",
            side_effect=AssertionError("O(1) window_id match MUST NOT fall back to _walk_find!"),
        ):
            sess = gad._make_native_session(77, window_id=9002)
            with sess as entered:
                self.assertEqual(entered.win, 502)

        # 2. `_probe_job_passive_readonly` uses pure in-process fast path when `(gemini_pid, window_id)` is live,
        #    performing ZERO `CuaClient` instantiations or subprocess calls, and transparently falls back if stale!
        gad._clear_cached_gemini_window()

        class FastReadonlySession:
            def __init__(self, pid, window_id=None):
                self.pid = pid
                self.window_id = window_id

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def probe_passive_readonly(self, cid, *, expected_titles=()):
                return {
                    "view_matches_target": True,
                    "gemini_frontmost": False,
                    "human_idle_sec": 18.0,
                    "sidebar_open": True,
                    "window_title": "Fast Probe",
                    "progress": {"has_stop_button": True},
                    "sidebar_row": {"conversation_id": cid, "selected": True},
                    "sidebar_ready": False,
                    "sidebar_in_progress": True,
                }

        meta_fast = {
            "job_id": "gem-fast-probe",
            "conversation_id": "c_fast_123",
            "title": "Fast Probe",
            "gemini_pid": os.getpid(),
            "window_id": 4242,
        }
        opened_args = []

        def fake_make_session(pid, *, window_id=None):
            opened_args.append((pid, window_id))
            return FastReadonlySession(pid, window_id=window_id)

        with mock.patch(
            "gemini_app_delegate.cli.CuaClient",
            side_effect=AssertionError("In-process fast path MUST NOT instantiate CuaClient!"),
        ), mock.patch("gemini_app_delegate.native_ax.is_trusted", return_value=True), mock.patch(
            "gemini_app_delegate.native_ax.is_window_on_current_space", return_value=True
        ), mock.patch("gemini_app_delegate.cli._make_native_session", side_effect=fake_make_session):
            probe_res = gad._probe_job_passive_readonly(meta_fast)

        self.assertTrue(probe_res["available"])
        self.assertTrue(probe_res["in_process_fast_path"])
        self.assertTrue(probe_res["sidebar_in_progress"])
        self.assertEqual(opened_args, [(os.getpid(), 4242)])

        # When PID is dead or SkyLight returns None, transparently falls back to `cua.find_gemini_window()`!
        class FallbackCua:
            def __init__(self):
                self.find_calls = 0

            def find_gemini_window(self):
                self.find_calls += 1
                return (os.getpid(), 5353, {"on_current_space": True})

            def end_session(self):
                pass

        fb_cua = FallbackCua()
        meta_stale = {"job_id": "gem-stale", "conversation_id": "c_fast_123", "gemini_pid": 999999, "window_id": 1111}
        with mock.patch("gemini_app_delegate.cli.CuaClient", return_value=fb_cua), mock.patch(
            "gemini_app_delegate.cli._is_pid_alive", side_effect=lambda p: p == os.getpid()
        ), mock.patch("gemini_app_delegate.native_ax.is_trusted", return_value=True), mock.patch(
            "gemini_app_delegate.cli._make_native_session", side_effect=fake_make_session
        ):
            fb_res = gad._probe_job_passive_readonly(meta_stale)

        self.assertTrue(fb_res["available"])
        self.assertEqual(fb_cua.find_calls, 1)
        self.assertEqual(meta_stale["window_id"], 5353)
        gad._clear_cached_gemini_window()

    def test_p1_2_focus_guard_multi_window_restore_activates_before_axmain_and_axraise(self):
        events = []

        class MultiWinAppSvc:
            def AXUIElementCreateApplication(self, pid):
                return pid * 100

        class MultiWinAX:
            def __init__(self):
                self.app_svc = MultiWinAppSvc()
                self.front_pid = 10
                self.windows = [(1, 10), (2, 20), (4, 99)]

            def layer0_windows(self, *, limit=20):
                return self.windows[:limit]

            def get_frontmost_pid(self, windows=None):
                return self.front_pid

            def is_pid_frontmost(self, pid):
                return pid == self.front_pid

            def set_timeout(self, el, sec):
                return 0

            def attr_raw(self, el, name):
                return el + 1

            def activate_pid(self, pid):
                events.append(("ACTIVATE", pid))
                self.front_pid = pid
                return True

            def set_bool_attr(self, el, name, val):
                events.append(("SET_BOOL", el, name, val))
                return 0

            def perform_action(self, el, action):
                events.append((action, el))
                return 0

            def release(self, ref):
                pass

        ax = MultiWinAX()
        with native_ax._FocusGuard(ax, gemini_pid=99) as fg:
            ax.front_pid = 99
            ax.windows = [(4, 99), (1, 10), (2, 20)]
            self.assertTrue(fg.restore(only_if_gemini_raised=False))

        self.assertEqual(
            events,
            [
                ("AXRaise", 2001),
                ("ACTIVATE", 10),
                ("SET_BOOL", 1001, "AXMain", True),
                ("AXRaise", 1001),
            ],
        )

    def test_review_fixes_cua_driver_assertion_filter_app_lease_pipeline_handoff_focus_and_vd_cleanup(self):
        # 1. `cua-driver` self-assertion MUST NOT falsely trigger `is_display_sleep_prevented` / `is_fullscreen_video_active`!
        ax_stub = native_ax._AXLib.__new__(native_ax._AXLib)
        ax_stub._copy_assertions_by_process_dict = lambda: {
            "5689": [
                {
                    "AssertType": "PreventUserIdleDisplaySleep",
                    "AssertLevel": 255,
                    "Process Name": "cua-driver",
                    "AssertName": "Cua Driver: an agent is working on this Mac",
                }
            ]
        }
        ax_stub._query_active_space_ids_and_fullscreen = lambda: (
            {404},
            [{"space_id": 404, "display_uuid": "MAIN-UUID", "pid": 2294, "owner": "Terminal"}],
        )
        self.assertEqual(ax_stub.is_display_sleep_prevented(), (False, None))
        self.assertEqual(ax_stub.is_fullscreen_video_active(), (False, None))

        # 2. `AppLeaseClient._recv_ndjson` preserves pipelined NDJSON frames (e.g. `lease.can_close.request` + reply in 1 packet)
        #    and `_prune_in_flight_job` hands off Aion lease to remaining active sibling jobs!
        server_received: list[dict] = []

        def pipelined_server(conn: socket.socket):
            buf = b""
            welcomed = False
            try:
                conn.settimeout(1.5)
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        msg = json.loads(line.decode("utf-8"))
                        server_received.append(msg)
                        if not welcomed:
                            welcomed = True
                            conn.sendall(b'{"action":"session.ready","protocolVersion":1}\n')
                        elif msg.get("action") == "lease.begin":
                            # Send a pipelined `lease.can_close.request` + `lease.begin` reply in ONE sendall!
                            cc = json.dumps(
                                {
                                    "action": "lease.can_close.request",
                                    "requestId": "cc-req-1",
                                    "holderId": msg["holderId"],
                                    "appKey": msg["appKey"],
                                }
                            )
                            rep = json.dumps(
                                {
                                    "requestId": msg["requestId"],
                                    "code": "accepted",
                                    "effectiveLeaseSeconds": msg.get("leaseSeconds"),
                                }
                            )
                            conn.sendall((cc + "\n" + rep + "\n").encode("utf-8"))
                        elif msg.get("action") == "lease.can_close.reply":
                            conn.sendall(
                                (json.dumps({"requestId": msg["requestId"], "code": "accepted"}) + "\n").encode("utf-8")
                            )
                        else:
                            conn.sendall(
                                (json.dumps({"requestId": msg["requestId"], "code": "accepted"}) + "\n").encode("utf-8")
                            )
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        workers: list[threading.Thread] = []
        orig_cache, orig_inf, orig_client = gad.CACHE_DIR, gad.IN_FLIGHT_FILE, gad._APP_LEASE_CLIENT
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td).resolve()
                fake_sock = td_path / "ai-protection.sock"
                fake_sock.touch()
                gad.CACHE_DIR = td_path / "cache"
                gad.IN_FLIGHT_FILE = gad.CACHE_DIR / "in_flight.json"

                def make_sp(_path: Path) -> socket.socket:
                    c_end, s_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                    t = threading.Thread(target=pipelined_server, args=(s_end,), daemon=True)
                    t.start()
                    workers.append(t)
                    return c_end

                client = gad.AppLeaseClient(socket_path=fake_sock, timeout_sec=1.0)
                client._connect_unix_socket = make_sp
                gad._APP_LEASE_CLIENT = client

                resp = client.begin_lease("job-pipe-1")
                self.assertIsNotNone(resp)
                self.assertEqual(resp.get("code"), "accepted")
                self.assertTrue(any(m.get("action") == "lease.can_close.reply" for m in server_received))
                client.close_all()

                # Overlapping in-flight jobs: pruning job-A immediately re-acquires lease for job-B!
                lease_calls: list[tuple[str, str]] = []
                with mock.patch.object(
                    gad._APP_LEASE_CLIENT,
                    "begin_lease",
                    side_effect=lambda jid, **kw: lease_calls.append(("begin", jid)) or {"code": "accepted"},
                ), mock.patch.object(
                    gad._APP_LEASE_CLIENT,
                    "end_lease",
                    side_effect=lambda jid: lease_calls.append(("end", jid)) or {"code": "accepted"},
                ):
                    gad._register_in_flight_job(
                        job_id="job-A",
                        account="a@example.com",
                        mode="task",
                        caller="antigravity",
                        workdir=str(td_path),
                        result_file=str(td_path / "a.md"),
                        sentinel="<!-- DONE:A -->",
                    )
                    gad._register_in_flight_job(
                        job_id="job-B",
                        account="a@example.com",
                        mode="task",
                        caller="antigravity",
                        workdir=str(td_path),
                        result_file=str(td_path / "b.md"),
                        sentinel="<!-- DONE:B -->",
                    )
                    lease_calls.clear()
                    gad._prune_in_flight_job("job-A")
                    self.assertEqual(lease_calls, [("end", "job-A"), ("begin", "job-B")])
                    lease_calls.clear()
                    gad._prune_in_flight_job("job-B")
                    self.assertEqual(lease_calls, [("end", "job-B")])
        finally:
            for w in workers:
                w.join(timeout=0.5)
            gad.CACHE_DIR, gad.IN_FLIGHT_FILE, gad._APP_LEASE_CLIENT = orig_cache, orig_inf, orig_client

        # 3. Delayed async AppKit raise between `mutating_op` #1 and #2 (zero human input) MUST NOT falsely disarm!
        fg_actions: list[tuple] = []

        class DelayedStealAppSvc:
            def AXUIElementCreateApplication(self, pid):
                return pid * 100

        class DelayedStealAX:
            def __init__(self):
                self.app_svc = DelayedStealAppSvc()
                self.front_pid = 10
                self.windows = [(1, 10), (4, 99)]
                self.ticks = 50
                self.idle_sec = 5.0

            def is_trusted(self):
                return True

            def layer0_windows(self, *, limit=20):
                return self.windows[:limit]

            def get_frontmost_pid(self, windows=None):
                return self.front_pid

            def is_pid_frontmost(self, pid):
                return pid == self.front_pid

            def human_idle_seconds(self):
                return self.idle_sec

            def input_event_counter_sum(self):
                return self.ticks

            def set_timeout(self, el, sec):
                return 0

            def attr_raw(self, el, name):
                return el + 1

            def activate_pid(self, pid):
                fg_actions.append(("ACTIVATE", pid))
                self.front_pid = pid
                return True

            def perform_action(self, el, action):
                fg_actions.append((action, el))
                return 0

            def release(self, ref):
                pass

        # 3a. Async AppKit raise after mutating_op #1 with ZERO input -> recognized as causal steal and restored!
        ax_delayed = DelayedStealAX()
        with mock.patch("gemini_app_delegate.native_ax._get_ax", return_value=ax_delayed):
            with native_ax.session_focus_guard(99) as fg_d:
                with fg_d.mutating_op():
                    pass  # AXPress returned before AppKit raised Gemini
                # 40ms later, AppKit raises Gemini asynchronously with ZERO human input!
                ax_delayed.front_pid = 99
                ax_delayed.windows = [(4, 99), (1, 10)]
                with fg_d.mutating_op():
                    pass
                self.assertFalse(fg_d._disarmed_by_user)
                self.assertTrue(fg_d._caused_focus_steal)
        self.assertEqual(fg_actions, [("ACTIVATE", 10), ("AXRaise", 1001)])

        # 3b. Real human switch between mutating_op #1 and #2 (`ticks` incremented) -> disarms and NEVER bounces!
        fg_actions.clear()
        ax_human = DelayedStealAX()
        with mock.patch("gemini_app_delegate.native_ax._get_ax", return_value=ax_human):
            with native_ax.session_focus_guard(99) as fg_h:
                with fg_h.mutating_op():
                    pass
                ax_human.ticks += 1
                ax_human.front_pid = 99
                ax_human.windows = [(4, 99), (1, 10)]
                with fg_h.mutating_op():
                    pass
                self.assertTrue(fg_h._disarmed_by_user)
        self.assertEqual(fg_actions, [])
        self.assertEqual(ax_human.front_pid, 99)

        # 3c. `CuaClient.set_window_frame` brackets with `active_focus_guard_mutating_op` so `session_focus_guard` restores!
        fg_actions.clear()
        ax_cua = DelayedStealAX()
        cua_fg = gad.CuaClient(binary="/usr/bin/true")

        def fake_cua_frame(tool, args=None, **kw):
            ax_cua.front_pid = 99
            ax_cua.windows = [(4, 99), (1, 10)]
            return {"ok": True}

        with mock.patch("gemini_app_delegate.native_ax._get_ax", return_value=ax_cua), mock.patch.object(
            cua_fg, "call", side_effect=fake_cua_frame
        ):
            with native_ax.session_focus_guard(99):
                cua_fg.set_window_frame(99, 200, 1768, 36, 1200, 820)
        self.assertEqual(fg_actions, [("ACTIVATE", 10), ("AXRaise", 1001)])

        # 4. `enable_virtual_display` cleans up newly created display if `find_gemini_window` fails!
        cua_leak = gad.CuaClient(binary="/usr/bin/true", session=gad.DEFAULT_AGENT_DISPLAY_SESSION)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            orig_lock, orig_vd = gad.LOCK_FILE, gad.VIRTUAL_DISPLAY_STATE_FILE
            try:
                gad.LOCK_FILE = td_path / "dispatch.lock"
                gad.VIRTUAL_DISPLAY_STATE_FILE = td_path / "virtual_display.json"
                with mock.patch.object(cua_leak, "list_agent_displays", return_value=[]), mock.patch.object(
                    cua_leak,
                    "create_agent_display",
                    return_value={"display_id": 88, "x": 1728, "y": 0, "width": 1440, "height": 900},
                ), mock.patch.object(
                    cua_leak,
                    "find_gemini_window",
                    side_effect=gad.DelegateError("no window", code="GEMINI_WINDOW_NOT_FOUND"),
                ), mock.patch.object(cua_leak, "remove_agent_display") as m_rm_leak:
                    with self.assertRaises(gad.DelegateError) as ctx_leak:
                        gad.enable_virtual_display(cua_leak)
                self.assertEqual(ctx_leak.exception.code, "GEMINI_WINDOW_NOT_FOUND")
                m_rm_leak.assert_called_once_with(88, session=gad.DEFAULT_AGENT_DISPLAY_SESSION)
            finally:
                gad.LOCK_FILE, gad.VIRTUAL_DISPLAY_STATE_FILE = orig_lock, orig_vd


class TestNeedsAttentionDetectionAndRespond(unittest.TestCase):
    def test_parse_attention_prompt_backup_limit_localized_badges_and_false_positive_guards(self):
        # 1. Exact live Gemini.app AX snapshot for `"Backup can’t be completed"` (100,000-file backup limit)
        live_buttons = [
            {"identifier": "sidebar_toggle", "label": "打开/关闭边栏", "enabled": True},
            {"identifier": "tab_stop_model_selector", "label": "Carbon，选择模型", "enabled": True},
            {"identifier": "tab_stop_停止", "label": "停止", "enabled": True},
            {"identifier": "tab_stop_继续", "label": "继续", "enabled": True},
        ]
        live_texts = [
            {"role": "AXGroup", "description": "Backup can’t be completed"},
            {
                "role": "AXStaticText",
                "value": "“dev” is over the 100,000-file backup limit\n\nTo back up files, connect a smaller folder with just the files Gemini needs. You can also continue without a backup.",
            },
            {"role": "AXStaticText", "value": "Manage alerts for failed backups in Settings"},
        ]
        live_links = [{"role": "AXLink", "identifier": "gemini://settings/tasks", "description": "Settings"}]
        sb_zh = {
            "conversation_id": "c_backup_1",
            "description": "“DemoTask”，需要注意",
            "needs_attention": True,
        }
        parsed = native_ax.parse_attention_prompt_snapshot(
            live_buttons, live_texts, live_links, sidebar_row=sb_zh
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["kind"], "backup_limit")
        self.assertEqual(parsed["title"], "Backup can’t be completed")
        self.assertIn("100,000-file backup limit", parsed["message"])
        self.assertEqual(parsed["settings_url"], "gemini://settings/tasks")
        self.assertEqual(parsed["available_actions"], ["stop", "continue"])
        self.assertEqual(parsed["source"], "inline_card")
        self.assertEqual(native_ax.match_attention_button(parsed["buttons"], action="continue")["identifier"], "tab_stop_继续")
        self.assertEqual(native_ax.match_attention_button(parsed["buttons"], action="stop")["identifier"], "tab_stop_停止")
        self.assertEqual(native_ax.match_attention_button(parsed["buttons"], button="继续")["action"], "continue")

        # 2. Localized sidebar badge helpers (`zh_CN`, `en`, `zh_TW`)
        self.assertTrue(native_ax.text_has_needs_attention("“DemoTask”，需要注意"))
        self.assertTrue(native_ax.text_has_needs_attention("DemoTask, Needs attention"))
        self.assertTrue(native_ax.text_has_needs_attention("DemoTask, needs attention"))
        self.assertTrue(native_ax.text_has_needs_attention("「DemoTask」，需要處理"))
        self.assertFalse(native_ax.text_has_needs_attention("“DemoTask”，进行中"))
        self.assertTrue(native_ax.text_has_ready("「DemoTask」，已有結果"))

        # 3. False-positive guards: Deep Research `tab_stop_开始研究` & `tab_stop_model_selector` MUST NOT trigger attention!
        normal_btns = [
            {"identifier": "tab_stop_model_selector", "label": "Carbon，选择模型", "enabled": True},
            {"identifier": "tab_stop_开始研究", "label": "开始研究", "enabled": True},
            {"identifier": "tab_stop_Start research", "label": "Start research", "enabled": True},
            {"identifier": "send_button", "label": "提交", "enabled": True},
        ]
        self.assertIsNone(native_ax.parse_attention_prompt_snapshot(normal_btns, [], [], sidebar_row=None))

        # 4. Network / permission approval card classification
        perm_prompt = native_ax.parse_attention_prompt_snapshot(
            [
                {"identifier": "tab_stop_Deny", "label": "Deny", "enabled": True},
                {"identifier": "tab_stop_Allow", "label": "Allow", "enabled": True},
                {"identifier": "tab_stop_Always allow", "label": "Always allow", "enabled": True},
            ],
            [
                {"role": "AXGroup", "description": "Allow Gemini to use example.com?"},
                {"role": "AXStaticText", "value": "Gemini wants to access network access for this task."},
            ],
            [],
        )
        self.assertIsNotNone(perm_prompt)
        self.assertEqual(perm_prompt["kind"], "network_access")
        self.assertEqual(perm_prompt["available_actions"], ["deny", "allow", "always_allow"])
        self.assertEqual(native_ax.match_attention_button(perm_prompt["buttons"], action="always_allow")["label"], "Always allow")

        # 5. `_find_reuse_candidates` skips `needs_attention` rows so paused tasks are never hijacked!
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td).resolve() / "sample-app"
            proj.mkdir()
            cands = gad._find_reuse_candidates(
                proj,
                [
                    {
                        "conversation_id": "c_paused",
                        "description": "“sample-app 任务”，需要注意",
                        "in_progress": False,
                        "needs_attention": True,
                    }
                ],
                [],
            )
            self.assertEqual(cands, [])

    def test_wait_for_job_task_mode_detects_needs_attention_and_respond_unblocks_or_stops(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            orig_cache, orig_jobs, orig_lock, orig_inf = (
                gad.CACHE_DIR,
                gad.JOBS_DIR,
                gad.LOCK_FILE,
                gad.IN_FLIGHT_FILE,
            )
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.JOBS_DIR = gad.CACHE_DIR / "jobs"
                gad.LOCK_FILE = gad.CACHE_DIR / "dispatch.lock"
                gad.IN_FLIGHT_FILE = gad.CACHE_DIR / "in_flight.json"

                jid = "gem-20261229-082500-att001"
                res_file = td_path / "result.md"
                gad.save_job(
                    {
                        "job_id": jid,
                        "title": "[dev] Cross-repo sync",
                        "mode": "task",
                        "status": "running",
                        "caller": "antigravity",
                        "account": "acct@example.com",
                        "workdir": str(td_path),
                        "task_file": str(td_path / "task.md"),
                        "result_file": str(res_file),
                        "conversation_id": "c_att_live_1",
                        "created_ts": time.time(),
                        "sentinel": gad.make_sentinel(jid),
                    }
                )
                gad._register_in_flight_job(
                    job_id=jid,
                    account="acct@example.com",
                    mode="task",
                    caller="antigravity",
                    workdir=str(td_path),
                    result_file=str(res_file),
                    sentinel=gad.make_sentinel(jid),
                )

                backup_prompt = {
                    "kind": "backup_limit",
                    "title": "Backup can’t be completed",
                    "message": "“dev” is over the 100,000-file backup limit",
                    "settings_url": "gemini://settings/tasks",
                    "buttons": [
                        {"action": "stop", "label": "停止", "identifier": "tab_stop_停止", "enabled": True},
                        {"action": "continue", "label": "继续", "identifier": "tab_stop_继续", "enabled": True},
                    ],
                    "available_actions": ["stop", "continue"],
                    "sidebar_needs_attention": True,
                    "source": "inline_card",
                }

                # 1. `wait_for_job` in Task Mode detects `sidebar_needs_attention` passively (WITHOUT spawning
                #    UsernotedNotificationWatcher!), enriches full prompt card, keeps job in `in_flight.json`,
                #    and exits CLI `wait` with `EXIT_NEEDS_ATTENTION` (3)!
                passive_sidebar_only = {
                    "available": True,
                    "view_matches_target": False,
                    "gemini_frontmost": False,
                    "human_idle_sec": 20.0,
                    "sidebar_open": True,
                    "sidebar_needs_attention": True,
                    "needs_attention": True,
                    "attention_prompt": None,
                    "sidebar_row": {
                        "conversation_id": "c_att_live_1",
                        "description": "“Cross-repo sync”，需要注意",
                        "selected": False,
                        "in_progress": False,
                        "needs_attention": True,
                    },
                }
                with mock.patch("gemini_app_delegate.cli.UsernotedNotificationWatcher") as m_watcher, mock.patch(
                    "gemini_app_delegate.cli._probe_job_passive_readonly", return_value=passive_sidebar_only
                ), mock.patch(
                    "gemini_app_delegate.cli._inspect_job_attention_details",
                    return_value={"needs_attention": True, "attention_prompt": backup_prompt, "ui_hint": "needs_attention: Backup can’t be completed"},
                ):
                    waited = gad.wait_for_job(jid, timeout_sec=5.0, poll_interval=0.05)

                m_watcher.assert_not_called()
                self.assertEqual(waited["status"], "needs_attention")
                self.assertTrue(waited["attention_required"])
                self.assertEqual(waited["attention_prompt"]["kind"], "backup_limit")
                self.assertEqual(waited["attention_prompt"]["available_actions"], ["stop", "continue"])
                self.assertTrue(any("--action continue --wait" in c for c in waited["suggested_commands"]))
                # Job MUST remain in `in_flight.json` while paused so sibling agents cannot switch accounts!
                self.assertTrue(any(j["job_id"] == jid for j in gad._load_active_in_flight_jobs()))

                # CLI `wait` exit code MUST be `EXIT_NEEDS_ATTENTION` (3), halting `&&` / `set -e` pipelines!
                buf_out = io.StringIO()
                with mock.patch("gemini_app_delegate.cli.wait_for_job", return_value=waited), contextlib.redirect_stdout(buf_out):
                    rc_wait = gad.main(["wait", jid])
                self.assertEqual(rc_wait, gad.EXIT_NEEDS_ATTENTION)

                # 2. `respond_to_job(..., action="continue", wait=True)` clicks `继续` via native AX, restores
                #    previous conversation, marks running, and resumes `wait_for_job` until sentinel completes!
                class FakeRespondSession:
                    def __init__(self):
                        self.selected_history = []
                        self.clicked = []
                        self.ax = mock.MagicMock()
                        self.ax.is_pid_frontmost.return_value = False

                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        pass

                    def is_sidebar_open_readonly(self):
                        return True

                    def list_sidebar_conversations(self):
                        return [
                            {"conversation_id": "c_prev_other", "selected": True, "in_progress": False, "needs_attention": False},
                            {"conversation_id": "c_att_live_1", "selected": False, "in_progress": False, "needs_attention": True},
                        ]

                    def select_conversation(self, cid):
                        self.selected_history.append(cid)
                        return True, {"conversation_id": cid, "selected": True, "needs_attention": cid == "c_att_live_1", "_switched": True}, False

                    def click_attention_prompt_button(self, *, action=None, button=None, sidebar_row=None, verify_timeout_sec=1.5):
                        self.clicked.append((action, button))
                        if action == "continue":
                            # Simulate task resuming and finishing immediately after Continue
                            res_file.write_text(f"Completed!\n{gad.make_sentinel(jid)}\n", encoding="utf-8")
                            return {
                                "already_resolved": False,
                                "clicked_action": "continue",
                                "clicked_label": "继续",
                                "clicked_identifier": "tab_stop_继续",
                                "prompt_dismissed": True,
                                "resumed_generating": True,
                                "attention_prompt": backup_prompt,
                            }
                        return {
                            "already_resolved": False,
                            "clicked_action": "stop",
                            "clicked_label": "停止",
                            "clicked_identifier": "tab_stop_停止",
                            "prompt_dismissed": True,
                            "resumed_generating": False,
                            "attention_prompt": backup_prompt,
                        }

                    def restore_sidebar(self, we_opened):
                        pass

                fake_sess = FakeRespondSession()
                cua_resp = gad.CuaClient(binary="/usr/bin/true")
                with mock.patch.object(
                    cua_resp, "find_gemini_window", return_value=(77, 99, {"on_current_space": True})
                ), mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True), mock.patch(
                    "gemini_app_delegate.cli._open_native_session", return_value=fake_sess
                ), mock.patch("gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()):
                    res_cont = gad.respond_to_job(cua_resp, jid, action="continue", wait=True, timeout_sec=5.0, poll_interval=0.05)

                self.assertEqual(fake_sess.clicked, [("continue", None)])
                self.assertEqual(fake_sess.selected_history, ["c_att_live_1", "c_prev_other"])
                self.assertEqual(res_cont["status"], "completed")
                self.assertEqual(res_cont["attention_response"]["clicked_action"], "continue")
                self.assertEqual(res_cont["attention_response"]["clicked_label"], "继续")

                # 3. `respond_to_job(..., action="stop")` via CUA fallback marks `stopped` & prunes `in_flight.json`,
                #    and MCP `gemini_app_respond` is registered as the 13th MCP tool!
                jid2 = "gem-20261229-082501-att002"
                gad.save_job(
                    {
                        "job_id": jid2,
                        "title": "[dev] Stop test",
                        "mode": "task",
                        "status": "needs_attention",
                        "caller": "antigravity",
                        "account": "acct@example.com",
                        "workdir": str(td_path),
                        "task_file": str(td_path / "task2.md"),
                        "result_file": str(td_path / "result2.md"),
                        "conversation_id": "c_att_cua_2",
                        "created_ts": time.time(),
                        "sentinel": gad.make_sentinel(jid2),
                        "attention_prompt": backup_prompt,
                    }
                )
                gad._register_in_flight_job(
                    job_id=jid2,
                    account="acct@example.com",
                    mode="task",
                    caller="antigravity",
                    workdir=str(td_path),
                    result_file=str(td_path / "result2.md"),
                    sentinel=gad.make_sentinel(jid2),
                )
                cua_els_before = [
                    {"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s1:0"},
                    {
                        "role": "AXButton",
                        "identifier": "sidebar.conversation.c_att_cua_2",
                        "description": "“Stop test”，需要注意",
                        "selected": True,
                        "element_token": "s1:1",
                    },
                    {"role": "AXGroup", "description": "Backup can’t be completed"},
                    {"role": "AXStaticText", "value": "“dev” is over the 100,000-file backup limit"},
                    {"role": "AXButton", "identifier": "tab_stop_停止", "description": "停止", "enabled": True, "element_token": "s1:stop"},
                    {"role": "AXButton", "identifier": "tab_stop_继续", "description": "继续", "enabled": True, "element_token": "s1:cont"},
                ]
                cua_els_after = [
                    {"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s2:0"},
                ]
                cua_seq = iter([cua_els_before, cua_els_before, cua_els_after])
                cua_clicks = []
                with mock.patch.object(
                    cua_resp, "find_gemini_window", return_value=(77, 99, {"on_current_space": False})
                ), mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=False), mock.patch.object(
                    cua_resp, "disable_cursor_overlay"
                ), mock.patch.object(
                    cua_resp, "get_elements", side_effect=lambda *a, **kw: {"elements": next(cua_seq, cua_els_after)}
                ), mock.patch.object(
                    cua_resp, "click_token", side_effect=lambda pid, wid, tok, **kw: cua_clicks.append(tok) or {"ok": True}
                ), mock.patch("gemini_app_delegate.cli._restore_sidebar"), mock.patch(
                    "gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()
                ):
                    res_stop = gad.respond_to_job(cua_resp, jid2, action="stop")

                self.assertEqual(cua_clicks, ["s1:stop"])
                self.assertEqual(res_stop["status"], "stopped")
                self.assertEqual(res_stop["backend"], "cua")
                self.assertEqual(res_stop["clicked_action"], "stop")
                self.assertFalse(any(j["job_id"] == jid2 for j in gad._load_active_in_flight_jobs()))

                self.assertEqual(len(gad.MCP_TOOLS), 13)
                self.assertIn("gemini_app_respond", [t["name"] for t in gad.MCP_TOOLS])
                with mock.patch("gemini_app_delegate.cli.respond_to_job", return_value={"ok": True, "status": "running"}) as m_mcp_resp:
                    mcp_out = gad._handle_mcp_tool("gemini_app_respond", {"job_id": jid2, "action": "continue", "wait": False})
                self.assertTrue(mcp_out["ok"])
                m_mcp_resp.assert_called_once()
            finally:
                gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE, gad.IN_FLIGHT_FILE = (
                    orig_cache,
                    orig_jobs,
                    orig_lock,
                    orig_inf,
                )

    def test_stalled_unflagged_sidebar_row_and_account_mismatch_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            jid = "gem-20270102-203000-flag01"
            meta = {
                "job_id": jid,
                "title": "Stalled Unflagged Task",
                "mode": "task",
                "status": "running",
                "account": "8caifei@gmail.com",
                "conversation_id": "c_stalled_flag_1",
                "workdir": str(troot),
                "result_file": str(troot / "result.md"),
                "sentinel": f"<!-- GEMINI_DELEGATE_DONE:{jid} -->",
            }
            approval_prompt = {
                "kind": "command_approval",
                "title": "Allow Gemini to run command?",
                "message": "Run swift test",
                "buttons": [
                    {"action": "deny", "label": "不允许", "identifier": "tab_stop_deny", "enabled": True},
                    {"action": "allow", "label": "允许", "identifier": "tab_stop_allow", "enabled": True},
                ],
                "available_actions": ["deny", "allow"],
                "sidebar_needs_attention": False,
                "source": "inline_card",
            }
            stalled_probe = {
                "available": True,
                "view_matches_target": False,
                "gemini_frontmost": False,
                "human_idle_sec": 30.0,
                "sidebar_open": True,
                "sidebar_needs_attention": False,
                "needs_attention": False,
                "attention_prompt": None,
                "sidebar_row": {
                    "conversation_id": "c_stalled_flag_1",
                    "description": "Stalled Unflagged Task",
                    "selected": False,
                    "in_progress": False,
                    "ready": False,
                    "needs_attention": False,
                },
            }
            with mock.patch("gemini_app_delegate.cli.JOBS_DIR", troot / "jobs"), mock.patch(
                "gemini_app_delegate.cli._probe_job_passive_readonly", return_value=stalled_probe
            ), mock.patch(
                "gemini_app_delegate.cli._inspect_job_attention_details",
                return_value={
                    "needs_attention": True,
                    "attention_prompt": approval_prompt,
                    "ui_hint": "needs_attention: Allow Gemini to run command?",
                },
            ) as m_inspect, mock.patch("gemini_app_delegate.cli._maybe_emit_peer_bus_event"):
                gad.save_job(meta)
                att, did_bg = gad._check_task_attention_for_wait(jid, allow_bg_peek=True)
                self.assertTrue(did_bg)
                self.assertIsNotNone(att)
                self.assertEqual(att["status"], "needs_attention")
                self.assertEqual(att["attention_prompt"]["kind"], "command_approval")
                m_inspect.assert_called_once()
                self.assertFalse(m_inspect.call_args.kwargs.get("only_if_needs_attention", True))

            # Verify expanded Chinese/English approval suffixes
            self.assertTrue(native_ax.text_has_needs_attention("“Task”，等待批准"))
            self.assertTrue(native_ax.text_has_needs_attention("“Task”，需要确认"))
            self.assertTrue(native_ax.text_has_needs_attention("Task, requires approval"))

            # Verify multi-account mismatch surfaces explicit ui_hint & emits peer-bus warning once
            mismatch_probe = {
                "available": True,
                "view_matches_target": False,
                "gemini_frontmost": False,
                "sidebar_open": True,
                "sidebar_needs_attention": False,
                "needs_attention": False,
                "sidebar_row": None,
            }
            meta2 = dict(meta, job_id="gem-20270102-203001-acct02", account="delgercalumpita@gmail.com")
            with mock.patch("gemini_app_delegate.cli.JOBS_DIR", troot / "jobs"), mock.patch(
                "gemini_app_delegate.cli._probe_job_passive_readonly", return_value=mismatch_probe
            ), mock.patch(
                "gemini_app_delegate.cli.load_accounts_state", return_value={"active_account": "8caifei@gmail.com"}
            ), mock.patch("gemini_app_delegate.cli._maybe_emit_peer_bus_event") as m_bus:
                gad.save_job(meta2)
                att2, _ = gad._check_task_attention_for_wait(meta2["job_id"], allow_bg_peek=False)
                self.assertIsNone(att2)
                saved2 = gad.load_job(meta2["job_id"])
                self.assertIn("account_mismatch", saved2.get("ui_hint", ""))
                self.assertTrue(saved2.get("_account_mismatch_notified"))
                m_bus.assert_called_once()

    def test_deep_research_plan_card_never_hijacked_by_needs_attention(self):
        # 1. Exact live Deep Research plan card buttons (`修改方案` / `修改计划` / `Edit plan` +
        #    `不使用 Deep Research，再试一次` / `Try again without Deep Research` + `开始研究`),
        #    virtual display `tab_stop_virtual_display_*`, and unmapped custom `tab_stop_*` pairs
        #    without sidebar badge or semantic action MUST NOT trigger `needs_attention`!
        dr_plan_buttons = [
            {"identifier": "tab_stop_开始研究", "label": "开始研究", "enabled": True},
            {"identifier": "tab_stop_修改方案", "label": "修改方案", "enabled": True},
            {"identifier": "tab_stop_不使用 Deep Research，再试一次", "label": "不使用 Deep Research，再试一次", "enabled": True},
        ]
        dr_plan_texts = [
            {"role": "AXGroup", "description": "这是我拟定的方案。如果你需要进行任何改动，请在我开始研究前告诉我。"},
            {"role": "AXStaticText", "value": "Sample research plan: when a user wants to compare pricing tiers."},
        ]
        self.assertIsNone(native_ax.parse_attention_prompt_snapshot(dr_plan_buttons, dr_plan_texts, [], sidebar_row=None))

        dr_en_tw_buttons = [
            {"identifier": "tab_stop_Start research", "label": "Start research", "enabled": True},
            {"identifier": "tab_stop_Edit plan", "label": "Edit plan", "enabled": True},
            {"identifier": "tab_stop_Try again without Deep Research", "label": "Try again without Deep Research", "enabled": True},
            {"identifier": "tab_stop_修改计划", "label": "修改计划", "enabled": True},
            {"identifier": "tab_stop_停用 Deep Research 後再試一次", "label": "停用 Deep Research 後再試一次", "enabled": True},
            {"identifier": "tab_stop_virtual_display_full_screen", "label": "Full screen", "enabled": True},
            {"identifier": "tab_stop_virtual_display_take_control", "label": "Take control", "enabled": True},
            {"identifier": "tab_stop_CustomChipA", "label": "CustomChipA", "enabled": True},
            {"identifier": "tab_stop_CustomChipB", "label": "CustomChipB", "enabled": True},
        ]
        self.assertIsNone(native_ax.parse_attention_prompt_snapshot(dr_en_tw_buttons, dr_plan_texts, [], sidebar_row=None))

        # Genuine attention card STILL detected even if Deep Research plan buttons persist in scrollback!
        mixed_btns = dr_plan_buttons + [
            {"identifier": "tab_stop_停止", "label": "停止", "enabled": True},
            {"identifier": "tab_stop_继续", "label": "继续", "enabled": True},
        ]
        mixed_sb = {"conversation_id": "c_dr_att", "description": "“Research”，需要注意", "needs_attention": True}
        mixed_parsed = native_ax.parse_attention_prompt_snapshot(mixed_btns, [], [], sidebar_row=mixed_sb)
        self.assertIsNotNone(mixed_parsed)
        self.assertEqual([b["identifier"] for b in mixed_parsed["buttons"]], ["tab_stop_停止", "tab_stop_继续"])
        self.assertEqual(mixed_parsed["available_actions"], ["stop", "continue"])

        # 2. `NativeGeminiSession.inspect_thread_progress` skips `inspect_attention_prompt` when
        #    `has_start_research=True` and `sidebar_needs_attention=False`, and STILL checks when
        #    `sidebar_needs_attention=True`.
        sess = object.__new__(native_ax.NativeGeminiSession)
        sess._ax = mock.MagicMock()
        sess._ax.attr_bool.return_value = True
        sess._win = 101
        sess.stop_btn_ids = ("stop_button",)
        sess.stop_btn_labels = ("停止生成",)

        def fake_find_btn(*, ids=(), labels=(), help_substrs=()):
            if labels == native_ax.START_RESEARCH_LABELS:
                return 201
            return None

        with mock.patch.object(sess, "_find_button", side_effect=fake_find_btn), \
             mock.patch("gemini_app_delegate.native_ax._walk_collect"), \
             mock.patch.object(sess, "inspect_attention_prompt", return_value={"kind": "action_required"}) as m_insp:
            prog_plan = sess.inspect_thread_progress(sidebar_row={"conversation_id": "c1", "description": "“Plan”", "needs_attention": False})
            self.assertTrue(prog_plan["has_start_research"])
            self.assertFalse(prog_plan["needs_attention"])
            self.assertIsNone(prog_plan["attention_prompt"])
            m_insp.assert_not_called()

            prog_sb_att = sess.inspect_thread_progress(sidebar_row={"conversation_id": "c1", "description": "“Plan”，需要注意", "needs_attention": True})
            self.assertTrue(prog_sb_att["has_start_research"])
            self.assertTrue(prog_sb_att["needs_attention"])
            self.assertIsNotNone(prog_sb_att["attention_prompt"])
            m_insp.assert_called_once()

        # 3. `_sync_single_ui_step` (native AX) + `inspect_job_status` self-healing:
        #    Even if a stale `needs_attention` status existed on a Deep Research job, auto_confirm
        #    clicks `开始研究`, clears `attention_prompt`, and transitions to `researching`!
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            orig_cache, orig_jobs, orig_lock, orig_inf = (
                gad.CACHE_DIR,
                gad.JOBS_DIR,
                gad.LOCK_FILE,
                gad.IN_FLIGHT_FILE,
            )
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.JOBS_DIR = gad.CACHE_DIR / "jobs"
                gad.LOCK_FILE = gad.CACHE_DIR / "dispatch.lock"
                gad.IN_FLIGHT_FILE = gad.CACHE_DIR / "in_flight.json"

                jid = "gem-20261229-101000-drfix1"
                gad.save_job(
                    {
                        "job_id": jid,
                        "title": "Sample DR pricing research",
                        "mode": "deep-research",
                        "status": "needs_attention",
                        "plan_confirmed": False,
                        "auto_confirm": True,
                        "caller": "antigravity",
                        "workdir": str(td_path),
                        "task_file": str(td_path / "task.md"),
                        "result_file": str(td_path / "result.md"),
                        "conversation_id": "c_dr_fix_1",
                        "created_ts": time.time(),
                        "sentinel": gad.make_sentinel(jid),
                        "attention_prompt": {"kind": "action_required", "title": "stale"},
                    }
                )

                class FakeDRNativeSession:
                    def __init__(self, prog_payload):
                        self._prog = prog_payload
                        self.clicked_start = 0
                        self.ax = mock.MagicMock()
                        self.ax.is_pid_frontmost.return_value = False

                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        pass

                    def is_sidebar_open_readonly(self):
                        return True

                    def list_sidebar_conversations(self):
                        return [{"conversation_id": "c_dr_fix_1", "selected": True, "in_progress": False, "needs_attention": False}]

                    def inspect_thread_progress(self, *, sidebar_row=None):
                        return dict(self._prog)

                    def click_start_research_if_present(self):
                        self.clicked_start += 1
                        return True

                    def restore_sidebar(self, we_opened):
                        pass

                # Even if a caller/mock returned spurious inline `needs_attention=True` without sidebar badge,
                # unconfirmed Deep Research plan confirmation MUST still take priority and click `开始研究`!
                fake_dr_sess = FakeDRNativeSession(
                    {
                        "has_start_research": True,
                        "has_stop_button": False,
                        "sidebar_in_progress": False,
                        "sidebar_ready": False,
                        "sidebar_needs_attention": False,
                        "attention_prompt": {"kind": "action_required", "source": "inline_card", "buttons": []},
                        "needs_attention": True,
                        "progress_phase": None,
                        "is_plan_loading": False,
                        "copy_button_count": 1,
                        "has_copy_button": True,
                        "has_open_canvas": False,
                        "is_generating": False,
                    }
                )
                with mock.patch("gemini_app_delegate.cli._find_gemini_window_waiting_lease", return_value=(77, 99, {"on_current_space": True})), \
                     mock.patch("gemini_app_delegate.cli._can_use_native_ax", return_value=True), \
                     mock.patch("gemini_app_delegate.cli._open_native_session", return_value=fake_dr_sess), \
                     mock.patch("gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()):
                    st_info = gad.inspect_job_status(jid, check_ui=False, sync_ui=True)

                self.assertEqual(fake_dr_sess.clicked_start, 1)
                self.assertEqual(st_info["status"], "researching")
                self.assertTrue(st_info["plan_confirmed"])
                self.assertNotIn("attention_prompt", gad.load_job(jid))

                # 4. `_cua_inspect_and_sync_thread` (CUA fallback) with exact live Deep Research plan card
                #    elements MUST click `tab_stop_开始研究`, NOT return `needs_attention`!
                cua_dr = gad.CuaClient(binary="/usr/bin/true")
                cua_plan_els = [
                    {"role": "AXButton", "identifier": "new_chat", "label": "发起新对话", "element_token": "s1:0"},
                    {
                        "role": "AXButton",
                        "identifier": "sidebar.conversation.c_dr_cua_1",
                        "description": "“Sample DR”",
                        "selected": True,
                        "element_token": "s1:1",
                    },
                    {"role": "AXGroup", "description": "这是我拟定的方案。如果你需要进行任何改动，请在我开始研究前告诉我。"},
                    {"role": "AXButton", "identifier": "tab_stop_开始研究", "description": "开始研究", "enabled": True, "element_token": "s1:start"},
                    {"role": "AXButton", "identifier": "tab_stop_修改方案", "description": "修改方案", "enabled": True, "element_token": "s1:edit"},
                    {
                        "role": "AXButton",
                        "identifier": "tab_stop_不使用 Deep Research，再试一次",
                        "description": "不使用 Deep Research，再试一次",
                        "enabled": True,
                        "element_token": "s1:escape",
                    },
                ]
                cua_dr_clicks = []
                with mock.patch.object(cua_dr, "disable_cursor_overlay"), \
                     mock.patch.object(cua_dr, "get_elements", return_value={"elements": cua_plan_els}), \
                     mock.patch.object(cua_dr, "click_token", side_effect=lambda pid, wid, tok, **kw: cua_dr_clicks.append(tok) or {"ok": True}), \
                     mock.patch("gemini_app_delegate.cli._restore_sidebar"):
                    cua_step = gad._cua_inspect_and_sync_thread(
                        cua_dr,
                        77,
                        99,
                        conversation_id="c_dr_cua_1",
                        mode="deep-research",
                        auto_confirm=True,
                        allow_extract=True,
                        meta={"plan_confirmed": False},
                    )
                self.assertEqual(cua_step["action"], "confirmed_plan")
                self.assertEqual(cua_step["status"], "researching")
                self.assertEqual(cua_dr_clicks, ["s1:start"])
            finally:
                gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE, gad.IN_FLIGHT_FILE = (
                    orig_cache,
                    orig_jobs,
                    orig_lock,
                    orig_inf,
                )

    def test_settings_window_skipped_in_find_gemini_window_native_o1_fast_path_and_bounds_width_height(self):
        # 1. `CuaClient.find_gemini_window` uses `width`/`height` (real cua-driver schema!) AND skips
        #    Settings window (`title='常规'`, `700x600`, `z_index=0`) in favor of main window (`1595x900`, `z_index=1`).
        cua = gad.CuaClient(binary="/usr/bin/true")
        windows_payload = {
            "windows": [
                {
                    "pid": 764,
                    "window_id": 5001,
                    "layer": 0,
                    "z_index": 0,
                    "title": "常规",
                    "bounds": {"x": 500.0, "y": 200.0, "width": 700.0, "height": 600.0},
                    "on_current_space": True,
                },
                {
                    "pid": 764,
                    "window_id": 96,
                    "layer": 0,
                    "z_index": 1,
                    "title": "",
                    "bounds": {"x": 325.0, "y": 147.0, "width": 1595.0, "height": 900.0},
                    "on_current_space": True,
                },
            ]
        }
        with mock.patch.object(cua, "call", return_value=windows_payload):
            pid, wid, win = cua.find_gemini_window()
        self.assertEqual((pid, wid), (764, 96))
        self.assertEqual(win["bounds"]["width"], 1595.0)

        # Even if Settings window were somehow larger, Settings title still loses to non-Settings main window!
        bigger_settings = {
            "windows": [
                {
                    "pid": 764,
                    "window_id": 5002,
                    "layer": 0,
                    "title": "Usage limits",
                    "bounds": {"x": 0.0, "y": 0.0, "width": 2000.0, "height": 1200.0},
                },
                {
                    "pid": 764,
                    "window_id": 96,
                    "layer": 0,
                    "title": "Gemini - Work",
                    "bounds": {"x": 100.0, "y": 100.0, "width": 1100.0, "height": 800.0},
                },
            ]
        }
        with mock.patch.object(cua, "call", return_value=bigger_settings):
            _, wid2, _ = cua.find_gemini_window()
        self.assertEqual(wid2, 96)

        # 2. `NativeGeminiSession.__enter__` O(1) `window_id` fast path MUST reject a Settings window
        #    (both by `SETTINGS_WINDOW_TITLES` and by `settings_search_field`) and select the real chat window!
        class SettingsRejectAppSvc:
            def AXUIElementCreateApplication(self, pid):
                return 800

        class SettingsRejectAX:
            def __init__(self, settings_title: str):
                self.app_svc = SettingsRejectAppSvc()
                self.settings_title = settings_title

            def is_trusted(self):
                return True

            def set_timeout(self, el, sec):
                return 0

            def attr_children(self, el, attr="AXWindows"):
                if el == 800 and attr == "AXWindows":
                    return [801, 802]
                if el == 801:
                    return [811]
                if el == 802:
                    return [821]
                return []

            def window_id_for_element(self, w):
                return {801: 5001, 802: 96}.get(w)

            def attr_str(self, el, attr):
                if el == 801:
                    if attr == "AXTitle":
                        return self.settings_title
                    if attr == "AXSubrole":
                        return "AXStandardWindow"
                if el == 802:
                    if attr == "AXTitle":
                        return "Gemini - Chat"
                    if attr == "AXSubrole":
                        return "AXStandardWindow"
                if el == 811:
                    if attr == "AXRole":
                        return "AXTextField"
                    if attr == "AXIdentifier":
                        return "settings_search_field"
                if el == 821:
                    if attr == "AXRole":
                        return "AXButton"
                    if attr == "AXIdentifier":
                        return "sidebar_toggle"
                return ""

            def retain(self, ref):
                return ref

            def release(self, ref):
                pass

        # 2a. Known Settings title ('常规') rejected cleanly
        ax_zh = SettingsRejectAX("常规")
        with mock.patch("gemini_app_delegate.native_ax._get_ax", return_value=ax_zh), mock.patch(
            "gemini_app_delegate.native_ax.is_screen_locked", return_value=False
        ):
            with gad._make_native_session(764, window_id=5001) as sess_zh:
                self.assertEqual(sess_zh.win, 802)

        # 2b. Unlisted locale Settings title ('Allgemein') still rejected via `settings_search_field`!
        ax_de = SettingsRejectAX("Allgemein")
        with mock.patch("gemini_app_delegate.native_ax._get_ax", return_value=ax_de), mock.patch(
            "gemini_app_delegate.native_ax.is_screen_locked", return_value=False
        ):
            with gad._make_native_session(764, window_id=5001) as sess_de:
                self.assertEqual(sess_de.win, 802)

        # 3. Virtual display mirror guard & bounds preservation work with real cua-driver `width`/`height` bounds!
        cua_mir = gad.CuaClient(binary="/usr/bin/true", session=gad.DEFAULT_AGENT_DISPLAY_SESSION)
        with mock.patch.object(cua_mir, "remove_agent_display") as m_rm:
            with self.assertRaises(gad.DelegateError) as ctx_m:
                gad._verify_extended_virtual_display_not_mirrored(
                    cua_mir,
                    {"display_id": 77, "x": 0, "y": 0, "width": 1440, "height": 900},
                    orig_bounds={"x": 325.0, "y": 147.0, "width": 1595.0, "height": 900.0},
                    created_now=True,
                    session=gad.DEFAULT_AGENT_DISPLAY_SESSION,
                )
        self.assertEqual(ctx_m.exception.code, "VIRTUAL_DISPLAY_MIRRORED_UNSAFE")
        m_rm.assert_called_once_with(77, session=gad.DEFAULT_AGENT_DISPLAY_SESSION)


class TestLayer2AndLayer3AutoContextSkillsSyncBack(unittest.TestCase):
    def test_layer2_auto_context_mirror_refresh_recall_redaction_and_git_exclude(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            repo_dir = td_path / "sample-repo"
            repo_dir.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
            (repo_dir / "dirty.txt").write_text("untracked\n", encoding="utf-8")

            mirror_dir = td_path / "_agent-context"
            mirror_dir.mkdir()
            mirror_readme = mirror_dir / "README.md"
            mirror_readme.write_text("# Mirror\n", encoding="utf-8")
            mirror_boot = mirror_dir / "BOOTSTRAP.md"
            mirror_boot.write_text("# Mirror Bootstrap\n", encoding="utf-8")
            # Force README mtime > 5 min old so refresh triggers
            old_ts = time.time() - 400.0
            os.utime(mirror_readme, (old_ts, old_ts))

            sync_script = td_path / "sync-gemini-context.sh"
            sync_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            sync_script.chmod(0o755)

            amh_boot = td_path / "BOOTSTRAP.md"
            amh_boot.write_text(
                "Durable rule\nLeaked token sk-1234567890abcdefghijklmnop\n",
                encoding="utf-8",
            )

            orig_attrs = (
                gad.CACHE_DIR,
                gad.JOBS_DIR,
                gad.LOCK_FILE,
                gad.IN_FLIGHT_FILE,
                gad.ACCOUNTS_CONFIG_FILE,
                gad.SYNC_GEMINI_CONTEXT_SCRIPT,
                gad.AGENT_CONTEXT_DIR,
                gad.AMH_BOOTSTRAP_FILE,
            )
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.JOBS_DIR = gad.CACHE_DIR / "jobs"
                gad.LOCK_FILE = gad.CACHE_DIR / "dispatch.lock"
                gad.IN_FLIGHT_FILE = gad.CACHE_DIR / "in_flight.json"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"
                gad.SYNC_GEMINI_CONTEXT_SCRIPT = sync_script
                gad.AGENT_CONTEXT_DIR = mirror_dir
                gad.AMH_BOOTSTRAP_FILE = amh_boot

                gad._write_cached_folders(
                    [{"name": "sample-repo", "path": str(repo_dir), "resolved_path": str(repo_dir)}],
                    account="acct@example.com",
                )
                gad.save_accounts_state(
                    {"active_account": "acct@example.com", "accounts": {"acct@example.com": {"tier": "ultra"}}}
                )

                called_cmds = []
                real_subproc_run = subprocess.run

                def fake_subproc_run(cmd, **kwargs):
                    called_cmds.append(list(cmd))
                    cmd_str = " ".join(str(x) for x in cmd)
                    if "rev-parse" in cmd:
                        return real_subproc_run(cmd, **kwargs)
                    if "sync-gemini-context.sh" in cmd_str:
                        return mock.MagicMock(returncode=0, stdout="SYNC_OK\n", stderr="")
                    if "capture" in cmd and "recall" in cmd:
                        return mock.MagicMock(
                            returncode=0,
                            stdout="- [project] Keep lock scope tight ghp_abcdefghijklmnopqrstuvwxyz12\n",
                            stderr="",
                        )
                    if "status" in cmd and "--short" in cmd:
                        return mock.MagicMock(returncode=0, stdout="?? dirty.txt\n", stderr="")
                    if "roster" in cmd:
                        return mock.MagicMock(
                            returncode=0,
                            stdout="Peer Roster — 1 conversation:\n  - peer1 | WORKING | sample-repo | src/app.py\n",
                            stderr="",
                        )
                    return mock.MagicMock(returncode=0, stdout="", stderr="")

                def fake_which(bin_name):
                    if bin_name == "ai-memory-hub":
                        return "/opt/homebrew/bin/ai-memory-hub"
                    if bin_name == "peer-bus":
                        return "/usr/local/bin/peer-bus"
                    return None

                fake_attempt = {
                    "backend": "native_ax",
                    "mounted_folders": [{"name": "sample-repo", "path": str(repo_dir), "resolved_path": str(repo_dir)}],
                    "model_selection_info": {"selected_model": "carbon"},
                    "window_title": "Gemini",
                    "started": True,
                    "conversation_id": "c_autoctx_1",
                    "active_account": "acct@example.com",
                }
                with mock.patch.object(cua, "find_gemini_window", return_value=(11, 22, {"on_current_space": True})), \
                     mock.patch("gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()), \
                     mock.patch("gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked", return_value=fake_attempt), \
                     mock.patch("gemini_app_delegate.cli.shutil.which", side_effect=fake_which), \
                     mock.patch("gemini_app_delegate.cli.subprocess.run", side_effect=fake_subproc_run):
                    meta = gad.dispatch_task(
                        cua,
                        prompt="Audit concurrency boundaries",
                        workdir=repo_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        auto_context=True,
                    )

                self.assertTrue(meta["auto_context"])
                ctx_dir = Path(meta["context_dir"])
                self.assertTrue(ctx_dir.is_dir())
                self.assertIn(".gemini-handoff", str(ctx_dir))
                # Git hygiene: .git/info/exclude updated, .gitignore untouched
                self.assertFalse((repo_dir / ".gitignore").exists())
                excl = (repo_dir / ".git" / "info" / "exclude").read_text(encoding="utf-8")
                self.assertIn(".gemini-handoff/", excl)

                # Refresh script + recall + git status + peer-bus roster all ran
                self.assertTrue(any("sync-gemini-context.sh" in str(c[0]) for c in called_cmds))
                self.assertTrue(any(c[:3] == ["/opt/homebrew/bin/ai-memory-hub", "capture", "recall"] for c in called_cmds))
                self.assertTrue(any("roster" in c for c in called_cmds))

                amh_text = (ctx_dir / "amh-recall.md").read_text(encoding="utf-8")
                self.assertIn("Keep lock scope tight", amh_text)
                self.assertIn("Durable rule", amh_text)
                self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz12", amh_text)
                self.assertNotIn("sk-1234567890abcdefghijklmnop", amh_text)
                self.assertIn("[REDACTED:", amh_text)

                live_text = (ctx_dir / "workspace-live-state.md").read_text(encoding="utf-8")
                self.assertIn("?? dirty.txt", live_text)
                self.assertIn("peer1 | WORKING | sample-repo", live_text)

                task_text = Path(meta["task_file"]).read_text(encoding="utf-8")
                self.assertIn("workspace-live-state.md", task_text)
                self.assertIn("amh-recall.md", task_text)

                # When mirror is fresh and parent folder covers `_agent-context`, no refresh & BOOTSTRAP is referenced (not duplicated)
                now_ts = time.time()
                os.utime(mirror_readme, (now_ts, now_ts))
                gad._write_cached_folders(
                    [{"name": "parent", "path": str(td_path), "resolved_path": str(td_path)}],
                    account="acct@example.com",
                )
                called_cmds.clear()
                with mock.patch.object(cua, "find_gemini_window", return_value=(11, 22, {"on_current_space": True})), \
                     mock.patch("gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()), \
                     mock.patch("gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked", return_value=fake_attempt), \
                     mock.patch("gemini_app_delegate.cli.shutil.which", side_effect=fake_which), \
                     mock.patch("gemini_app_delegate.cli.subprocess.run", side_effect=fake_subproc_run):
                    meta_mounted = gad.dispatch_task(
                        cua,
                        prompt="Second check",
                        workdir=repo_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        auto_context=True,
                    )
                self.assertFalse(any("sync-gemini-context.sh" in str(c[0]) for c in called_cmds))
                amh_mounted = (Path(meta_mounted["context_dir"]) / "amh-recall.md").read_text(encoding="utf-8")
                self.assertIn("Mounted via shared `_agent-context`", amh_mounted)
                self.assertNotIn("Durable rule", amh_mounted)

                # `--no-auto-context` (`auto_context=False`) skips all Layer 2A files & commands
                called_cmds.clear()
                with mock.patch.object(cua, "find_gemini_window", return_value=(11, 22, {"on_current_space": True})), \
                     mock.patch("gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()), \
                     mock.patch("gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked", return_value=fake_attempt), \
                     mock.patch("gemini_app_delegate.cli.shutil.which", side_effect=fake_which), \
                     mock.patch("gemini_app_delegate.cli.subprocess.run", side_effect=fake_subproc_run):
                    meta_off = gad.dispatch_task(
                        cua,
                        prompt="No context check mentioning skill://ignored-skill",
                        workdir=repo_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        auto_context=False,
                    )
                self.assertFalse(meta_off["auto_context"])
                self.assertNotIn("context_dir", meta_off)
                self.assertFalse((Path(meta_off["job_dir"]) / "context").exists())
                self.assertFalse(any("sync-gemini-context.sh" in str(c[0]) for c in called_cmds))
                self.assertFalse(any("recall" in c for c in called_cmds))
                self.assertFalse(any("roster" in c for c in called_cmds))
                self.assertFalse(any("--short" in c for c in called_cmds))

                # Fail-open on subprocess timeouts
                os.utime(mirror_readme, (old_ts, old_ts))
                with mock.patch.object(cua, "find_gemini_window", return_value=(11, 22, {"on_current_space": True})), \
                     mock.patch("gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()), \
                     mock.patch("gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked", return_value=fake_attempt), \
                     mock.patch("gemini_app_delegate.cli.shutil.which", side_effect=fake_which), \
                     mock.patch(
                         "gemini_app_delegate.cli.subprocess.run",
                         side_effect=subprocess.TimeoutExpired(cmd="timeout", timeout=2.0),
                     ):
                    meta_to = gad.dispatch_task(
                        cua,
                        prompt="Timeout resilience",
                        workdir=repo_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        auto_context=True,
                    )
                self.assertTrue(Path(meta_to["context_dir"]).is_dir())
            finally:
                (
                    gad.CACHE_DIR,
                    gad.JOBS_DIR,
                    gad.LOCK_FILE,
                    gad.IN_FLIGHT_FILE,
                    gad.ACCOUNTS_CONFIG_FILE,
                    gad.SYNC_GEMINI_CONTEXT_SCRIPT,
                    gad.AGENT_CONTEXT_DIR,
                    gad.AMH_BOOTSTRAP_FILE,
                ) = orig_attrs

    def test_layer2_skill_packaging_prompt_scan_and_fail_closed_guards(self):
        cua = gad.CuaClient(binary="/usr/bin/true")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            repo_dir = td_path / "repo"
            repo_dir.mkdir()
            orgn_skills = td_path / "organon_skills"
            agents_skills = td_path / "agents_skills"
            (orgn_skills / "ui-craft" / "references").mkdir(parents=True)
            (orgn_skills / "ui-craft" / "SKILL.md").write_text("# UI Craft\nUse shared design tokens.\n", encoding="utf-8")
            (orgn_skills / "ui-craft" / "references" / "checklist.md").write_text("# Checklist\n- Contrast\n", encoding="utf-8")
            (orgn_skills / "ui-craft" / "references" / "helper.py").write_text("print('ignore non-md')\n", encoding="utf-8")

            (agents_skills / "scanned-skill").mkdir(parents=True)
            (agents_skills / "scanned-skill" / "SKILL.md").write_text("# Scanned Skill\n", encoding="utf-8")

            (orgn_skills / "secret-skill").mkdir(parents=True)
            (orgn_skills / "secret-skill" / "SKILL.md").write_text(
                "# Bad\n-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----\n",
                encoding="utf-8",
            )

            (orgn_skills / "huge-skill").mkdir(parents=True)
            (orgn_skills / "huge-skill" / "SKILL.md").write_text("x" * (gad.SKILL_MAX_FILE_BYTES + 10), encoding="utf-8")

            orig_attrs = (
                gad.CACHE_DIR,
                gad.JOBS_DIR,
                gad.LOCK_FILE,
                gad.IN_FLIGHT_FILE,
                gad.ACCOUNTS_CONFIG_FILE,
                gad.ORGANON_SKILLS_DIR,
                gad.AGENTS_SKILLS_DIR,
            )
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.JOBS_DIR = gad.CACHE_DIR / "jobs"
                gad.LOCK_FILE = gad.CACHE_DIR / "dispatch.lock"
                gad.IN_FLIGHT_FILE = gad.CACHE_DIR / "in_flight.json"
                gad.ACCOUNTS_CONFIG_FILE = td_path / "config" / "accounts.json"
                gad.ORGANON_SKILLS_DIR = orgn_skills
                gad.AGENTS_SKILLS_DIR = agents_skills

                gad._write_cached_folders(
                    [{"name": "repo", "path": str(repo_dir), "resolved_path": str(repo_dir)}],
                    account="acct@example.com",
                )
                gad.save_accounts_state(
                    {"active_account": "acct@example.com", "accounts": {"acct@example.com": {"tier": "ultra"}}}
                )

                fake_attempt = {
                    "backend": "native_ax",
                    "mounted_folders": [{"name": "repo", "path": str(repo_dir), "resolved_path": str(repo_dir)}],
                    "model_selection_info": {"selected_model": "carbon"},
                    "window_title": "Gemini",
                    "started": True,
                    "conversation_id": "c_skill_1",
                    "active_account": "acct@example.com",
                }
                with mock.patch.object(cua, "find_gemini_window", return_value=(11, 22, {"on_current_space": True})), \
                     mock.patch("gemini_app_delegate.native_ax.session_focus_guard", return_value=contextlib.nullcontext()), \
                     mock.patch("gemini_app_delegate.cli._attempt_single_account_ui_dispatch_unlocked", return_value=fake_attempt), \
                     mock.patch("gemini_app_delegate.cli._collect_auto_context_snapshots", return_value={"amh_recall_md": "", "workspace_live_state_md": ""}), \
                     mock.patch("gemini_app_delegate.cli._maybe_refresh_agent_context_mirror"):
                    meta = gad.dispatch_task(
                        cua,
                        prompt="Apply skill://scanned-skill and ignore skill://nonexistent-prose-ref.",
                        workdir=repo_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        auto_context=True,
                        skills=["ui-craft"],
                    )

                self.assertEqual(meta["packaged_skills"], ["ui-craft", "scanned-skill"])
                sk_root = Path(meta["context_dir"]) / "skills"
                self.assertTrue((sk_root / "ui-craft" / "SKILL.md").is_file())
                self.assertTrue((sk_root / "ui-craft" / "references" / "checklist.md").is_file())
                # Non-.md files MUST NOT be copied
                self.assertFalse((sk_root / "ui-craft" / "references" / "helper.py").exists())
                self.assertTrue((sk_root / "scanned-skill" / "SKILL.md").is_file())

                task_md = Path(meta["task_file"]).read_text(encoding="utf-8")
                self.assertIn("ui-craft/SKILL.md", task_md)
                self.assertIn("ui-craft/references/checklist.md", task_md)
                self.assertIn("scanned-skill/SKILL.md", task_md)

                # Fail-closed on secret in skill
                with self.assertRaises(gad.DelegateError) as ctx_sec:
                    gad.dispatch_task(
                        cua,
                        prompt="Run",
                        workdir=repo_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        skills=["secret-skill"],
                    )
                self.assertEqual(ctx_sec.exception.code, "SKILL_SECRET_DETECTED")

                # Fail-closed on oversized skill
                with self.assertRaises(gad.DelegateError) as ctx_sz:
                    gad.dispatch_task(
                        cua,
                        prompt="Run",
                        workdir=repo_dir,
                        extra_folders=[],
                        context_files=[],
                        result_file=None,
                        direct_edit=False,
                        allow_home=False,
                        caller="antigravity",
                        mode="task",
                        skills=["huge-skill"],
                    )
                self.assertEqual(ctx_sz.exception.code, "SKILL_SIZE_LIMIT_EXCEEDED")

                # Fail-closed on missing explicit skill & invalid path traversal name
                with self.assertRaises(gad.DelegateError) as ctx_miss:
                    gad.resolve_skill_payloads(["does-not-exist"], "hi")
                self.assertEqual(ctx_miss.exception.code, "SKILL_NOT_FOUND")
                with self.assertRaises(gad.DelegateError) as ctx_inv:
                    gad.resolve_skill_payloads(["../escape"], "hi")
                self.assertEqual(ctx_inv.exception.code, "INVALID_SKILL_NAME")
            finally:
                (
                    gad.CACHE_DIR,
                    gad.JOBS_DIR,
                    gad.LOCK_FILE,
                    gad.IN_FLIGHT_FILE,
                    gad.ACCOUNTS_CONFIG_FILE,
                    gad.ORGANON_SKILLS_DIR,
                    gad.AGENTS_SKILLS_DIR,
                ) = orig_attrs

    def test_layer3_idempotent_sync_back_and_cli_mcp_wiring(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            repo_dir = td_path / "sample-app"
            repo_dir.mkdir()
            orig_attrs = (gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE, gad.IN_FLIGHT_FILE)
            try:
                gad.CACHE_DIR = td_path / "cache"
                gad.JOBS_DIR = gad.CACHE_DIR / "jobs"
                gad.LOCK_FILE = gad.CACHE_DIR / "dispatch.lock"
                gad.IN_FLIGHT_FILE = gad.CACHE_DIR / "in_flight.json"

                # 1. `wait_for_job` triggers sync-back once; subsequent `read_job_result` is idempotent
                jid1 = "gem-20261229-090001-sync01"
                res1 = td_path / "result1.md"
                decisions = [
                    {"fact": "Use shared design tokens in Settings", "kind": "project", "project": "sample-app"},
                    {"fact": "Always run smoke build", "kind": "workflow"},
                    {"fact": "Do NOT leak Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig", "kind": "project"},
                ]
                res1.write_text(
                    "# Done\n\nAll good.\n\n"
                    f"<!-- AMH_DECISIONS_JSON {json.dumps(decisions, ensure_ascii=False)} -->\n\n"
                    f"{gad.make_sentinel(jid1)}\n",
                    encoding="utf-8",
                )
                gad.save_job(
                    {
                        "job_id": jid1,
                        "title": "[sample-app] Settings polish",
                        "mode": "task",
                        "status": "running",
                        "caller": "antigravity",
                        "workdir": str(repo_dir),
                        "task_file": str(td_path / "task1.md"),
                        "result_file": str(res1),
                        "created_ts": time.time(),
                        "sentinel": gad.make_sentinel(jid1),
                    }
                )

                recorded_calls = []

                def fake_run(cmd, **kwargs):
                    recorded_calls.append(list(cmd))
                    return mock.MagicMock(returncode=0, stdout="ok\n", stderr="")

                def fake_which(name):
                    if name == "peer-bus":
                        return "/usr/local/bin/peer-bus"
                    if name == "ai-memory-hub":
                        return "/opt/homebrew/bin/ai-memory-hub"
                    return None

                with mock.patch.dict(os.environ, {"GEMINI_DELEGATE_PEER_BUS_SYNC": "1"}), \
                     mock.patch("gemini_app_delegate.cli.shutil.which", side_effect=fake_which), \
                     mock.patch("gemini_app_delegate.cli.subprocess.run", side_effect=fake_run):
                    wait_out = gad.wait_for_job(jid1, timeout_sec=5.0, poll_interval=0.05)
                    read_out = gad.read_job_result(jid1)

                self.assertEqual(wait_out["status"], "completed")
                self.assertTrue(wait_out["synced_back"])
                self.assertTrue(read_out["synced_back"])
                meta_after = gad.load_job(jid1)
                self.assertTrue(meta_after["synced_back"])
                self.assertEqual(meta_after["sync_back"]["amh_decisions_found"], 3)
                self.assertEqual(meta_after["sync_back"]["amh_recorded"], 2)
                self.assertEqual(meta_after["sync_back"]["amh_skipped_secrets"], 1)

                # Exactly 1 peer-bus broadcast + 2 ai-memory-hub record calls (none repeated on read!)
                pb_calls = [c for c in recorded_calls if c[0] == "/usr/local/bin/peer-bus"]
                amh_calls = [c for c in recorded_calls if c[0] == "/opt/homebrew/bin/ai-memory-hub"]
                self.assertEqual(len(pb_calls), 1)
                self.assertIn("[FYI|NO_REPLY]", pb_calls[0][2])
                self.assertEqual(len(amh_calls), 2)
                self.assertEqual(amh_calls[0][1:], ["record", "Use shared design tokens in Settings", "--source", "gemini", "--kind", "project", "--project", "sample-app"])
                self.assertEqual(amh_calls[1][1:], ["record", "Always run smoke build", "--source", "gemini", "--kind", "workflow", "--project", "sample-app"])

                # 2. Direct `read_job_result` without prior `wait_for_job` triggers sync-back once even if JSON is malformed
                jid2 = "gem-20261229-090002-sync02"
                res2 = td_path / "result2.md"
                res2.write_text(
                    "# Report\n\n<!-- AMH_DECISIONS_JSON {bad json -->\n" + gad.make_sentinel(jid2) + "\n",
                    encoding="utf-8",
                )
                gad.save_job(
                    {
                        "job_id": jid2,
                        "title": "[sample-app] Malformed block test",
                        "mode": "task",
                        "status": "running",
                        "caller": "antigravity",
                        "workdir": str(repo_dir),
                        "task_file": str(td_path / "task2.md"),
                        "result_file": str(res2),
                        "created_ts": time.time(),
                        "sentinel": gad.make_sentinel(jid2),
                    }
                )
                recorded_calls.clear()
                with mock.patch.dict(os.environ, {"GEMINI_DELEGATE_PEER_BUS_SYNC": "1"}), \
                     mock.patch("gemini_app_delegate.cli.shutil.which", side_effect=fake_which), \
                     mock.patch("gemini_app_delegate.cli.subprocess.run", side_effect=fake_run):
                    r2_first = gad.read_job_result(jid2)
                    r2_second = gad.read_job_result(jid2)

                self.assertTrue(r2_first["synced_back"])
                self.assertTrue(r2_second["synced_back"])
                self.assertEqual(len(recorded_calls), 1)  # Only 1 peer-bus broadcast, 0 crash on malformed JSON
                self.assertIn("json_decode_error", gad.load_job(jid2)["sync_back"]["amh_parse_error"])

                # 3. CLI `--auto-context`, `--no-auto-context`, `--skill` and MCP `auto_context`, `skills` wiring
                parser = gad.build_parser()
                args_def = parser.parse_args(["run", "--prompt", "Hi"])
                self.assertTrue(args_def.auto_context)
                self.assertEqual(args_def.skills, [])

                args_custom = parser.parse_args(
                    ["run", "--no-auto-context", "--skill", "a", "--skill", "b", "--prompt", "Hi"]
                )
                self.assertFalse(args_custom.auto_context)
                self.assertEqual(args_custom.skills, ["a", "b"])

                del_tool = next(t for t in gad.MCP_TOOLS if t["name"] == "gemini_app_delegate")
                self.assertIn("auto_context", del_tool["inputSchema"]["properties"])
                self.assertIn("skills", del_tool["inputSchema"]["properties"])

                fake_cua = gad.CuaClient(binary="/usr/bin/true")
                with mock.patch("gemini_app_delegate.cli.CuaClient", return_value=fake_cua), \
                     mock.patch("gemini_app_delegate.cli.dispatch_task", return_value={"job_id": "j_mcp"}) as m_disp:
                    gad._handle_mcp_tool(
                        "gemini_app_delegate",
                        {"prompt": "Test", "auto_context": False, "skills": ["ui-craft"]},
                    )
                self.assertFalse(m_disp.call_args.kwargs["auto_context"])
                self.assertEqual(m_disp.call_args.kwargs["skills"], ["ui-craft"])
            finally:
                gad.CACHE_DIR, gad.JOBS_DIR, gad.LOCK_FILE, gad.IN_FLIGHT_FILE = orig_attrs


class TestScreenLockAndNightMode(unittest.TestCase):
    def test_is_cua_state_screen_locked_and_get_elements_raises_screen_locked(self):
        locked_payload = {
            "app_name": "Gemini",
            "elements": [],
            "ax_enumeration": {"ax_window_count": 0, "children_count": 2, "windows_count": 1},
            "background_input": {
                "exact_window": {"pid": 100, "window_id": 200, "status": "screen_locked"},
                "routes": [
                    {"route": "accessibility", "status": "refused", "reason": "screen_locked"},
                    {"route": "window_pointer", "status": "refused", "reason": "screen_locked"},
                ],
            },
        }
        self.assertTrue(gad.is_cua_state_screen_locked(locked_payload))
        routes_only_locked = {
            "elements": [],
            "ax_enumeration": {"ax_window_count": 0},
            "background_input": {
                "exact_window": {"pid": 100, "window_id": 200, "status": "unavailable"},
                "routes": [{"route": "accessibility", "status": "refused", "reason": "screen_locked"}],
            },
        }
        self.assertTrue(gad.is_cua_state_screen_locked(routes_only_locked))
        self.assertFalse(gad.is_cua_state_screen_locked({"elements": [{"role": "AXButton"}]}))

        cua = gad.CuaClient(binary="/usr/bin/true")
        lock_state = {
            "supported": True,
            "locked": True,
            "locked_at_ts": 1798555064.0,
            "locked_at_iso": "2026-12-29T22:37:44+08:00",
            "secure_input_pid": 418,
        }
        with mock.patch.object(cua, "call", return_value=locked_payload), \
             mock.patch("gemini_app_delegate.native_ax.get_screen_lock_state", return_value=lock_state):
            with self.assertRaises(gad.DelegateError) as ctx:
                cua.get_elements(100, 200)
        self.assertEqual(ctx.exception.code, "SCREEN_LOCKED")
        self.assertEqual(ctx.exception.details["secure_input_pid"], 418)
        self.assertEqual(ctx.exception.details["ax_window_count"], 0)
        self.assertEqual(ctx.exception.details["cua_exact_window_status"], "screen_locked")

    def test_native_session_and_fallback_helpers_surface_screen_locked(self):
        # ScreenLockedError must NOT be a subclass of NativeAXUnavailable so fallback blocks do not swallow it
        self.assertFalse(issubclass(native_ax.ScreenLockedError, native_ax.NativeAXUnavailable))
        with mock.patch("gemini_app_delegate.native_ax.is_screen_locked", return_value=True):
            sess = gad._make_native_session(12345)
            with self.assertRaises(native_ax.ScreenLockedError):
                sess.__enter__()

        lock_state = {"supported": True, "locked": True, "locked_at_ts": 100.0, "locked_at_iso": "2026-01-01T00:01:40+00:00", "secure_input_pid": 99}
        with mock.patch("gemini_app_delegate.native_ax.get_screen_lock_state", return_value=lock_state):
            mapped = gad._map_native_runtime_error(native_ax.ScreenLockedError("SCREEN_LOCKED"))
        self.assertEqual(mapped.code, "SCREEN_LOCKED")

        cua = gad.CuaClient(binary="/usr/bin/true")
        with mock.patch.object(cua, "get_elements", return_value={"elements": []}), \
             mock.patch("gemini_app_delegate.native_ax.is_screen_locked", return_value=True), \
             mock.patch("gemini_app_delegate.native_ax.get_screen_lock_state", return_value=lock_state):
            with self.assertRaises(gad.DelegateError) as ctx1:
                gad._cua_ensure_sidebar_open(cua, 1, 2)
            self.assertEqual(ctx1.exception.code, "SCREEN_LOCKED")
            with self.assertRaises(gad.DelegateError) as ctx2:
                gad._prepare_new_view(cua, 1, 2)
            self.assertEqual(ctx2.exception.code, "SCREEN_LOCKED")

        with mock.patch.object(cua, "find_gemini_window") as m_find, \
             mock.patch("gemini_app_delegate.native_ax.get_screen_lock_state", return_value=lock_state), \
             mock.patch("gemini_app_delegate.cli.inspect_night_mode_status", return_value={"active": False}):
            doc = gad.run_doctor(cua)
        self.assertFalse(doc["ok"])
        self.assertTrue(doc["screen_locked"])
        self.assertEqual(doc["error_code"], "SCREEN_LOCKED")
        m_find.assert_not_called()

    def test_night_mode_refuses_locked_and_manages_caffeinate_and_brightness(self):
        with tempfile.TemporaryDirectory() as td:
            orig_cache, orig_nm = gad.CACHE_DIR, gad.NIGHT_MODE_STATE_FILE
            try:
                gad.CACHE_DIR = Path(td)
                gad.NIGHT_MODE_STATE_FILE = Path(td) / "night_mode.json"

                # 1. Refuses cleanly when screen is locked (never spawns caffeinate -u)
                with mock.patch(
                    "gemini_app_delegate.native_ax.get_screen_lock_state",
                    return_value={"supported": True, "locked": True, "locked_at_ts": None, "locked_at_iso": None, "secure_input_pid": 418},
                ), mock.patch("gemini_app_delegate.cli._start_managed_caffeinate") as m_start:
                    with self.assertRaises(gad.DelegateError) as ctx:
                        gad.enable_night_mode(dim=True)
                    self.assertEqual(ctx.exception.code, "SCREEN_LOCKED")
                    m_start.assert_not_called()

                # 2. Spawns caffeinate -d -i (never -u) and dims/restores controllable displays
                fake_proc = mock.MagicMock(pid=54321)
                displays = [
                    {"display_id": 1, "builtin": True, "main": False, "asleep": False, "can_change_brightness": True, "brightness": 0.55},
                    {"display_id": 3, "builtin": False, "main": True, "asleep": False, "can_change_brightness": True, "brightness": 0.8},
                    {"display_id": 7, "builtin": False, "main": False, "asleep": False, "can_change_brightness": False, "brightness": None},
                ]
                with mock.patch(
                    "gemini_app_delegate.native_ax.get_screen_lock_state",
                    return_value={"supported": True, "locked": False},
                ), mock.patch(
                    "gemini_app_delegate.cli.Path.is_file", return_value=True
                ), mock.patch(
                    "gemini_app_delegate.cli.subprocess.Popen", return_value=fake_proc
                ) as m_popen, mock.patch(
                    "gemini_app_delegate.cli._start_night_wake_watcher", return_value=65432
                ) as m_wake_start, mock.patch(
                    "gemini_app_delegate.cli._read_screen_lock_policy", return_value="screenLock delay is immediate"
                ), mock.patch(
                    "gemini_app_delegate.native_ax.get_display_brightness_states", return_value=displays
                ), mock.patch(
                    "gemini_app_delegate.native_ax.set_display_brightness", return_value=True
                ) as m_set_br:
                    res_on = gad.enable_night_mode(dim=True, source="display")

                cmd_launched = m_popen.call_args.args[0]
                self.assertEqual(cmd_launched, [gad.CAFFEINATE_BIN, "-d", "-i"])
                self.assertNotIn("-u", cmd_launched)
                self.assertTrue(res_on["wake_on_input"])
                self.assertEqual(res_on["wake_watcher_pid"], 65432)
                m_wake_start.assert_called_once()
                self.assertEqual(res_on["saved_brightness"], {"1": 0.55, "3": 0.8})
                self.assertEqual(m_set_br.call_args_list, [mock.call(1, 0.0), mock.call(3, 0.0)])
                self.assertTrue(any("External monitors" in w for w in res_on["warnings"]))
                self.assertTrue(any("pmset displaysleepnow" in w for w in res_on["warnings"]))

                # 3. `only_if_source="cli"` skips stopping night mode started by `display`
                skip_res = gad.disable_night_mode(only_if_source="cli")
                self.assertTrue(skip_res["skipped"])

                # 4. Never kills non-caffeinate PID if recycled
                with mock.patch("gemini_app_delegate.cli._is_pid_alive", return_value=True), \
                     mock.patch("gemini_app_delegate.cli.subprocess.run", return_value=mock.MagicMock(returncode=0, stdout="/usr/bin/python3\n")), \
                     mock.patch("gemini_app_delegate.cli.os.kill") as m_kill:
                    self.assertFalse(gad._stop_managed_caffeinate(54321))
                    m_kill.assert_not_called()

                # 5. Restores brightness and stops verified caffeinate PID on matching source
                with mock.patch("gemini_app_delegate.cli._is_caffeinate_pid_alive", return_value=True), \
                     mock.patch("gemini_app_delegate.cli.os.kill") as m_kill, \
                     mock.patch("gemini_app_delegate.native_ax.set_display_brightness", return_value=True) as m_restore:
                    res_off = gad.disable_night_mode(only_if_source="display")
                import signal
                self.assertTrue(res_off["stopped_caffeinate"])
                self.assertEqual(
                    m_kill.call_args_list,
                    [mock.call(54321, signal.SIGTERM), mock.call(65432, 0)],
                )
                self.assertEqual(m_restore.call_args_list, [mock.call(1, 0.55), mock.call(3, 0.8)])
            finally:
                gad.CACHE_DIR, gad.NIGHT_MODE_STATE_FILE = orig_cache, orig_nm

    def test_wait_for_screen_unlock_and_cli_parser(self):
        states = [
            {"supported": True, "locked": True},
            {"supported": True, "locked": True},
            {"supported": True, "locked": False},
        ]
        with mock.patch("gemini_app_delegate.native_ax.get_screen_lock_state", side_effect=states), \
             mock.patch("gemini_app_delegate.cli.time.sleep"), \
             mock.patch("gemini_app_delegate.cli.enable_night_mode", return_value={"active": True}) as m_nm:
            out = gad.wait_for_screen_unlock(timeout_sec=10.0, poll_interval=0.5, ensure_night=True)
        self.assertTrue(out["unlocked"])
        self.assertEqual(out["polls"], 3)
        m_nm.assert_called_once_with(dim=False, source="wait-unlock")

        with mock.patch(
            "gemini_app_delegate.native_ax.get_screen_lock_state",
            return_value={"supported": True, "locked": True},
        ), mock.patch("gemini_app_delegate.cli.time.sleep"):
            with self.assertRaises(gad.DelegateError) as ctx:
                gad.wait_for_screen_unlock(timeout_sec=0.05, poll_interval=0.5)
        self.assertEqual(ctx.exception.code, "SCREEN_LOCK_WAIT_TIMEOUT")

        parser = gad.build_parser()
        a_night = parser.parse_args(["night", "on", "--dim", "--json"])
        self.assertEqual(a_night.cmd, "night")
        self.assertEqual(a_night.night_action, "on")
        self.assertTrue(a_night.dim)
        self.assertIsNone(a_night.wake_on_input)

        a_night_nw = parser.parse_args(["night", "on", "--dim", "--no-wake-on-input", "--grace-sec", "60"])
        self.assertFalse(a_night_nw.wake_on_input)
        self.assertEqual(a_night_nw.grace_sec, 60.0)

        a_wu = parser.parse_args(["wait-unlock", "--timeout", "120", "--poll-interval", "2", "--ensure-night"])
        self.assertEqual(a_wu.cmd, "wait-unlock")
        self.assertEqual(a_wu.timeout, 120.0)
        self.assertTrue(a_wu.ensure_night)

        a_disp = parser.parse_args(["display", "on", "--night-mode", "--dim"])
        self.assertTrue(a_disp.night_mode)
        self.assertTrue(a_disp.dim)

        a_run = parser.parse_args(["run", "--night-mode", "--prompt", "hi"])
        self.assertTrue(a_run.night_mode)

    def test_night_wake_watch_arms_after_idle_and_restores_on_human_input(self):
        with tempfile.TemporaryDirectory() as td:
            orig_cache, orig_nm = gad.CACHE_DIR, gad.NIGHT_MODE_STATE_FILE
            try:
                gad.CACHE_DIR = Path(td)
                gad.NIGHT_MODE_STATE_FILE = Path(td) / "night_mode.json"
                gad.save_night_mode_state(
                    {
                        "active": True,
                        "session_token": "tok-abc",
                        "source": "cli",
                        "caffeinate_pid": 99999,
                        "wake_on_input": True,
                        "saved_brightness": {"1": 0.5, "3": 0.8},
                    }
                )
                # 0.5s (user still walking away) -> 12.0s (armed!) -> 12.5s -> 0.2s (human moved mouse -> restore!)
                idle_seq = [0.5, 12.0, 12.5, 0.2]
                with mock.patch("gemini_app_delegate.native_ax.get_hid_idle_seconds", side_effect=idle_seq), \
                     mock.patch("gemini_app_delegate.cli.time.sleep"), \
                     mock.patch("gemini_app_delegate.cli._is_caffeinate_pid_alive", return_value=False), \
                     mock.patch("gemini_app_delegate.native_ax.set_display_brightness", return_value=True) as m_br:
                    rc = gad._run_night_wake_watch_loop(token="tok-abc", grace_sec=30.0, poll_interval=0.1)

                self.assertEqual(rc, 0)
                self.assertEqual(m_br.call_args_list, [mock.call(1, 0.5), mock.call(3, 0.8)])
                self.assertFalse(gad.load_night_mode_state()["active"])

                # Token mismatch leaves active session untouched
                gad.save_night_mode_state({"active": True, "session_token": "tok-new", "saved_brightness": {"1": 0.5}})
                skip = gad.disable_night_mode(only_if_token="tok-old")
                self.assertTrue(skip["skipped"])
                self.assertEqual(skip["reason"], "token_mismatch")
                self.assertTrue(gad.load_night_mode_state()["active"])
            finally:
                gad.CACHE_DIR, gad.NIGHT_MODE_STATE_FILE = orig_cache, orig_nm


if __name__ == "__main__":
    unittest.main()
