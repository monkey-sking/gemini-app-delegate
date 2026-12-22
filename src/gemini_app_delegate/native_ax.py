"""
Pure-Python stdlib (`ctypes`) macOS Accessibility fast path for Gemini.app.

Why this exists alongside `cua-driver`:
  - Gemini.app's Connected Folders button (`ConnectedFolderInputChip`) has AX role
    `AXButton` (not `AXPopUpButton` / `AXMenuButton`) and pops up a custom
    `ConnectedFolderNSMenu` synchronously inside AppKit's `NSEventTrackingRunLoopMode`.
  - Synchronous `AXUIElementPerformAction(AXPress)` therefore blocks until the
    AX messaging timeout expires (~3.5s) and returns `kAXErrorCannotComplete` (-25204),
    leaving the menu frozen on screen and prone to focus-loss dismissal (`FOLDER_MENU_EMPTY`).
  - Firing `AXPress(folder_btn)` on a worker thread while the main thread immediately
    polls `AXMenu` (skipping heavy `AXOutline`/`AXMenuBar` subtrees) and calls
    `AXPress(target_menu_item)` closes the menu in ~70-100ms and unblocks the worker
    thread cleanly with `kAXErrorSuccess` (0) in ~0.33s — with zero external dependencies.

When unavailable (non-macOS, caller process lacks Accessibility TCC, Gemini.app window
is on another macOS Space where `AXWindows` is empty, or `GEMINI_DELEGATE_DISABLE_NATIVE_AX=1`),
callers transparently fall back to the `cua-driver` backend.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

kCFStringEncodingUTF8 = 0x08000100
kAXErrorSuccess = 0
kAXErrorCannotComplete = -25204

# Subtrees that contain hundreds of unrelated items (chat history outline, top menu bar).
_SKIP_ROLES = frozenset({"AXOutline", "AXMenuBar"})


class NativeAXUnavailable(RuntimeError):
    """Raised when the native macOS Accessibility fast path cannot operate on this target."""


class _RetryableMenuError(RuntimeError):
    """Internal marker for transient menu-click failures that are safe to retry."""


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

        self.cf.CFDictionaryGetValue.argtypes = [c_void_p, c_void_p]
        self.cf.CFDictionaryGetValue.restype = c_void_p

        self.cf.CFNumberGetValue.argtypes = [c_void_p, ctypes.c_int, c_void_p]
        self.cf.CFNumberGetValue.restype = c_bool

        self.objc.objc_getClass.argtypes = [ctypes.c_char_p]
        self.objc.objc_getClass.restype = c_void_p
        self.objc.sel_registerName.argtypes = [ctypes.c_char_p]
        self.objc.sel_registerName.restype = c_void_p
        self._msg_id_i = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_int32)(("objc_msgSend", self.objc))
        self._msg_bool_ulong = ctypes.CFUNCTYPE(c_bool, c_void_p, c_void_p, ctypes.c_ulong)(("objc_msgSend", self.objc))
        self._cls_ns_running_app = self.objc.objc_getClass(b"NSRunningApplication")
        self._sel_running_app_for_pid = self.objc.sel_registerName(b"runningApplicationWithProcessIdentifier:")
        self._sel_activate_with_options = self.objc.sel_registerName(b"activateWithOptions:")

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

        self.str_tid = self.cf.CFStringGetTypeID()
        self.arr_tid = self.cf.CFArrayGetTypeID()
        self.bool_tid = self.cf.CFBooleanGetTypeID()
        self._const_strings: Dict[str, int] = {}
        self._const_lock = threading.Lock()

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

    def is_pid_frontmost(self, pid: int) -> bool:
        if pid <= 0:
            return False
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
        """Hand keyboard focus back to `pid` via public NSRunningApplication.activateWithOptions:."""
        if pid <= 0 or not self._cls_ns_running_app:
            return False
        nsapp = self._msg_id_i(self._cls_ns_running_app, self._sel_running_app_for_pid, int(pid))
        if not nsapp:
            return False
        # NSApplicationActivateIgnoringOtherApps = 1 << 1 = 2
        return bool(self._msg_bool_ulong(nsapp, self._sel_activate_with_options, 2))


class _FocusGuard:
    """
    Captures the user's frontmost app and layer-0 window stack above Gemini.app right before
    opening `ConnectedFolderNSMenu`, then immediately restores z-order + keyboard focus once
    the menu closes — without yanking focus if the user switched to a third app meanwhile.
    """

    def __init__(self, ax: _AXLib, gemini_pid: int) -> None:
        self.ax = ax
        self.gemini_pid = int(gemini_pid)
        self.prior_front_pid: int = -1
        self._prior_app: Optional[int] = None
        self._prior_win: Optional[int] = None
        # Non-frontmost windows that were strictly above Gemini, top-to-bottom: [(app_ref, win_ref)]
        self._above_windows: List[Tuple[int, int]] = []
        self._capture()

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

    def restore(self, *, only_if_gemini_raised: bool = False) -> bool:
        if self.prior_front_pid <= 0:
            return False
        try:
            if only_if_gemini_raised:
                top = self.ax.layer0_windows(limit=2)
                gemini_on_top = bool(top and top[0][1] == self.gemini_pid)
                if not gemini_on_top and not self.ax.is_pid_frontmost(self.gemini_pid):
                    return False

            # Never yank the user away if they deliberately switched to a third app during the menu blink.
            prior_is_front = self.ax.is_pid_frontmost(self.prior_front_pid)
            gemini_is_front = self.ax.is_pid_frontmost(self.gemini_pid)
            if not prior_is_front and not gemini_is_front:
                # Only demote Gemini if it is sitting on top of the user's newly chosen third app.
                top = self.ax.layer0_windows(limit=4)
                if top and top[0][1] == self.gemini_pid:
                    new_front = self.ax.get_frontmost_pid(top)
                    if new_front > 0 and new_front != self.gemini_pid:
                        new_app, new_win = self._capture_app_window(new_front, prefer_focused=True)
                        try:
                            if new_win:
                                self.ax.perform_action(new_win, "AXRaise")
                            self.ax.activate_pid(new_front)
                        finally:
                            self.ax.release(new_win)
                            self.ax.release(new_app)
                return False

            # Restore non-frontmost windows that were strictly above Gemini (bottom-to-top, no activation).
            for _, win_ref in reversed(self._above_windows):
                try:
                    self.ax.perform_action(win_ref, "AXRaise")
                except Exception:
                    pass

            # Restore the user's frontmost window to z=0 and hand keyboard focus straight back.
            if self._prior_win:
                self.ax.perform_action(self._prior_win, "AXRaise")
            self.ax.activate_pid(self.prior_front_pid)
            return True
        except Exception:
            return False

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
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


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
    ids: Tuple[str, ...] = (),
    labels: Tuple[str, ...] = (),
) -> bool:
    if role != "AXButton":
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
    return False


def _poll_until(fn: Callable[[], Optional[Any]], *, timeout_sec: float, interval_sec: float = 0.025) -> Optional[Any]:
    deadline = time.monotonic() + timeout_sec
    while True:
        res = fn()
        if res is not None:
            return res
        if time.monotonic() >= deadline:
            return None
        time.sleep(interval_sec)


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
        sidebar_toggle_ids: Tuple[str, ...],
        sidebar_toggle_labels: Tuple[str, ...],
        new_chat_labels: Tuple[str, ...],
        task_mode_ids: Tuple[str, ...],
        task_mode_labels: Tuple[str, ...],
        folder_btn_labels: Tuple[str, ...],
        send_btn_ids: Tuple[str, ...],
        send_btn_labels: Tuple[str, ...],
        stop_btn_ids: Tuple[str, ...],
        stop_btn_labels: Tuple[str, ...],
        remove_btn_labels: Tuple[str, ...],
    ) -> None:
        self.pid = int(pid)
        self.sidebar_toggle_ids = sidebar_toggle_ids
        self.sidebar_toggle_labels = sidebar_toggle_labels
        self.new_chat_labels = new_chat_labels
        self.task_mode_ids = task_mode_ids
        self.task_mode_labels = task_mode_labels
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
            raise NativeAXUnavailable("Gemini.app has no AXWindows on the current macOS Space.")

        chosen: Optional[int] = None
        try:
            standard = [w for w in windows if ax.attr_str(w, "AXSubrole") == "AXStandardWindow"]
            pool = standard or windows
            # Prefer a window that actually hosts the Gemini chat controls (ignores mini-chat popovers).
            for w in pool:
                marker = _walk_find(
                    ax,
                    w,
                    lambda e, r: _button_matches(
                        ax,
                        e,
                        r,
                        ids=self.sidebar_toggle_ids + self.task_mode_ids,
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
    def win(self) -> int:
        assert self._win is not None
        return self._win

    def dismiss_open_menu_if_any(self) -> bool:
        menu = _walk_find(self.ax, self.win, lambda e, r: r == "AXMenu", max_depth=12)
        if not menu:
            return False
        try:
            self.ax.perform_action(menu, "AXCancel")
            time.sleep(0.06)
            return True
        finally:
            self.ax.release(menu)

    def _find_button(self, *, ids: Tuple[str, ...] = (), labels: Tuple[str, ...] = ()) -> Optional[int]:
        return _walk_find(
            self.ax,
            self.win,
            lambda e, r: _button_matches(self.ax, e, r, ids=ids, labels=labels),
            max_depth=14,
        )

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
            self.ax.perform_action(rem, "AXPress")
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

    def _is_clean_new_conversation(self) -> bool:
        """Return True iff Gemini.app is already on a fresh, empty, non-running conversation."""
        task_btn = self._find_button(ids=self.task_mode_ids, labels=self.task_mode_labels)
        if not task_btn:
            return False
        self.ax.release(task_btn)
        stop_btn = self._find_button(ids=self.stop_btn_ids, labels=self.stop_btn_labels)
        if stop_btn:
            self.ax.release(stop_btn)
            return False
        ta = _walk_find(self.ax, self.win, lambda e, r: r == "AXTextArea", max_depth=14)
        if not ta:
            return False
        try:
            draft = self.ax.attr_str(ta, "AXValue").strip()
            return draft == ""
        finally:
            self.ax.release(ta)

    def prepare_new_task_view(self) -> bool:
        """
        Open a brand-new Task Mode view WITHOUT collapsing an already-open sidebar.
        Returns `we_opened_sidebar` (True iff sidebar was originally closed and we opened it
        temporarily to click 'New chat', so `restore_sidebar` should close it again).
        """
        self.dismiss_open_menu_if_any()
        we_opened_sidebar = False

        if not self._is_clean_new_conversation():
            new_chat = self._find_button(labels=self.new_chat_labels)
            if not new_chat:
                for attempt in range(2):
                    sb = self._find_button(ids=self.sidebar_toggle_ids, labels=self.sidebar_toggle_labels)
                    if not sb:
                        raise NativeAXUnavailable("Could not locate Gemini.app sidebar toggle button via native AX.")
                    try:
                        self.ax.perform_action(sb, "AXPress")
                    finally:
                        self.ax.release(sb)
                    we_opened_sidebar = True
                    new_chat = _poll_until(
                        lambda: self._find_button(labels=self.new_chat_labels),
                        timeout_sec=0.7 if attempt == 0 else 1.2,
                        interval_sec=0.03,
                    )
                    if new_chat:
                        break

            if not new_chat:
                raise NativeAXUnavailable("Could not locate 'New chat' button via native AX.")

            try:
                self.ax.perform_action(new_chat, "AXPress")
            finally:
                self.ax.release(new_chat)

        # Wait until the new-conversation mode switcher (`任务`/`Task`) is rendered.
        task_btn = _poll_until(
            lambda: self._find_button(ids=self.task_mode_ids, labels=self.task_mode_labels),
            timeout_sec=2.0,
            interval_sec=0.03,
        )
        if not task_btn:
            raise RuntimeError("TASK_MODE_BTN_MISSING")

        try:
            chip, _, has_rem = self.find_folder_chip()
            if chip:
                self.ax.release(chip)
            else:
                self.ax.perform_action(task_btn, "AXPress")
                found_chip = _poll_until(
                    lambda: self._poll_folder_chip_present(),
                    timeout_sec=2.0,
                    interval_sec=0.03,
                )
                if not found_chip:
                    raise RuntimeError("FOLDER_BTN_MISSING")
                _, _, has_rem = found_chip
        finally:
            self.ax.release(task_btn)

        if has_rem:
            self._detach_existing_folders_if_any()

        return we_opened_sidebar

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
            new_chat = self._find_button(labels=self.new_chat_labels)
            if not new_chat:
                return
            self.ax.release(new_chat)
            sb = self._find_button(ids=self.sidebar_toggle_ids, labels=self.sidebar_toggle_labels)
            if sb:
                try:
                    self.ax.perform_action(sb, "AXPress")
                finally:
                    self.ax.release(sb)
                # Let the sidebar close animation settle before releasing dispatch_lock.
                _poll_until(
                    lambda: True if not self._has_new_chat_btn() else None,
                    timeout_sec=0.45,
                    interval_sec=0.03,
                )
        except Exception:
            pass

    def _has_new_chat_btn(self) -> bool:
        btn = self._find_button(labels=self.new_chat_labels)
        if btn:
            self.ax.release(btn)
            return True
        return False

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
        """
        Open `ConnectedFolderNSMenu` asynchronously on a worker thread so the main thread
        can inspect and act on the menu immediately (eliminating the ~3.5s `-25204` hang).

        `handler(menu_ref, entries)` MUST either press a menu item or call `AXCancel` on
        `menu_ref` (if `handler` raises or leaves the menu open, this wrapper cancels it
        before joining the worker thread).
        """
        last_err: Optional[Exception] = None
        for attempt in range(1, attempts + 1):
            fbtn, _, _ = self.find_folder_chip()
            if not fbtn:
                raise RuntimeError("FOLDER_CHIP_MISSING")

            # Snapshot the user's current frontmost window stack right before opening NSMenu.
            with _FocusGuard(self.ax, self.pid) as focus_guard:
                # Retain an extra reference exclusively for the worker thread.
                self.ax.retain(fbtn)
                press_done = threading.Event()
                press_rc: Dict[str, int] = {}

                def _open_worker() -> None:
                    try:
                        self.ax.set_timeout(fbtn, 1.5)
                        press_rc["rc"] = self.ax.perform_action(fbtn, "AXPress")
                    finally:
                        self.ax.release(fbtn)
                        press_done.set()

                worker = threading.Thread(target=_open_worker, daemon=True)
                worker.start()

                menu: Optional[int] = None
                entries: List[Tuple[Dict[str, str], int]] = []
                handler_succeeded = False
                try:
                    t_open = time.monotonic()
                    deadline = t_open + (1.2 + 0.3 * attempt)
                    while time.monotonic() < deadline:
                        # Poll tightly (10ms) for the first 300ms so NSMenu is dismissed as fast as possible.
                        time.sleep(0.01 if (time.monotonic() - t_open) < 0.3 else 0.02)
                        if menu is None:
                            menu = _walk_find(self.ax, self.win, lambda e, r: r == "AXMenu", max_depth=12)
                        if menu is not None:
                            entries = self._collect_menu_folder_entries(menu)
                            if entries:
                                break
                        if press_done.is_set() and menu is None:
                            # Worker finished without opening a menu; give one final check then retry.
                            menu = _walk_find(self.ax, self.win, lambda e, r: r == "AXMenu", max_depth=12)
                            if menu is not None:
                                entries = self._collect_menu_folder_entries(menu)
                            break

                    if menu is not None and entries:
                        try:
                            res = handler(menu, entries)
                            handler_succeeded = True
                            # Restore user's window stack & keyboard focus immediately (before worker.join!).
                            focus_guard.restore(only_if_gemini_raised=False)
                            return res
                        except Exception:
                            # Ensure the popup never remains open on semantic or click errors.
                            try:
                                self.ax.perform_action(menu, "AXCancel")
                            except Exception:
                                pass
                            focus_guard.restore(only_if_gemini_raised=False)
                            raise
                except _RetryableMenuError as exc:
                    last_err = exc
                except Exception as exc:
                    last_err = exc
                    # Propagate caller-raised semantic errors immediately (don't retry).
                    if menu is not None and entries:
                        raise
                finally:
                    _release_all(self.ax, [mi for _, mi in entries])
                    if menu is not None:
                        # Only cancel before joining if the handler did NOT already select/close the menu;
                        # calling AXCancel right after AXPress(menuItem) could race with selection.
                        if not handler_succeeded and not press_done.is_set():
                            still_open = _walk_find(self.ax, self.win, lambda e, r: r == "AXMenu", max_depth=12)
                            if still_open:
                                try:
                                    self.ax.perform_action(still_open, "AXCancel")
                                finally:
                                    self.ax.release(still_open)
                        self.ax.release(menu)
                    worker.join(timeout=2.0)
                    if not handler_succeeded:
                        # Final sweep in case a popup stayed open after worker exit.
                        dangling = _walk_find(self.ax, self.win, lambda e, r: r == "AXMenu", max_depth=12)
                        if dangling:
                            try:
                                self.ax.perform_action(dangling, "AXCancel")
                            finally:
                                self.ax.release(dangling)
                    # Safety sweep after menu teardown in case AppKit re-raised Gemini on exit.
                    focus_guard.restore(only_if_gemini_raised=True)
                    self.ax.release(fbtn)

            time.sleep(0.12)

        if last_err is not None:
            raise last_err
        raise RuntimeError("FOLDER_MENU_EMPTY")

    def read_authorized_folders(self) -> List[Dict[str, str]]:
        """Read all Connected Folder entries and immediately cancel the menu (~0.25s total)."""

        def _read(menu: int, entries: List[Tuple[Dict[str, str], int]]) -> List[Dict[str, str]]:
            folders = [dict(info) for info, _ in entries]
            self.ax.perform_action(menu, "AXCancel")
            return folders

        return self._with_open_folder_menu(_read, attempts=2)

    def mount_folders(
        self,
        resolve_targets: Callable[[List[Dict[str, str]]], List[Dict[str, str]]],
    ) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
        """
        Open the Connected Folders menu, resolve required least-privilege folder(s) via
        `resolve_targets(live_folders)`, mount each one with post-mount chip verification,
        and return `(live_folders, mounted_folders)`.
        """
        live_folders: List[Dict[str, str]] = []
        targets: List[Dict[str, str]] = []
        mounted: List[Dict[str, str]] = []

        # Step 1: Open once, read all live folders, resolve required targets, and click the first!
        def _pick_first(menu: int, entries: List[Tuple[Dict[str, str], int]]) -> Dict[str, str]:
            nonlocal live_folders, targets
            live_folders = [dict(info) for info, _ in entries]
            targets = resolve_targets(live_folders)
            if not targets:
                self.ax.perform_action(menu, "AXCancel")
                raise RuntimeError("NO_TARGET_FOLDERS")
            want = targets[0]["resolved_path"]
            for info, mi in entries:
                if info["resolved_path"] == want:
                    rc = self.ax.perform_action(mi, "AXPress")
                    if rc != kAXErrorSuccess:
                        self.ax.perform_action(menu, "AXCancel")
                        raise _RetryableMenuError(f"AXPress on folder item returned {rc}")
                    return dict(info)
            self.ax.perform_action(menu, "AXCancel")
            raise RuntimeError(f"Target folder disappeared from menu: {want}")

        first_mounted = self._with_open_folder_menu(_pick_first, attempts=2)

        # Verify first folder chip actually mounted (`移除`/`Remove` button + non-placeholder chip label).
        chip_after_first = _poll_until(
            lambda: self._verify_chip_mounted(prev_label=None, require_remove=True),
            timeout_sec=1.5,
            interval_sec=0.025,
        )
        if chip_after_first is None:
            # Retry once if the click didn't stick.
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

        # Step 2: Mount any additional requested folders (`--folder`), verifying chip label changes each time.
        for extra in targets[1:]:
            want = extra["resolved_path"]

            def _pick_extra(menu: int, entries: List[Tuple[Dict[str, str], int]]) -> Dict[str, str]:
                for info, mi in entries:
                    if info["resolved_path"] == want:
                        rc = self.ax.perform_action(mi, "AXPress")
                        if rc != kAXErrorSuccess:
                            self.ax.perform_action(menu, "AXCancel")
                            raise _RetryableMenuError(f"AXPress on extra folder item returned {rc}")
                        return dict(info)
                self.ax.perform_action(menu, "AXCancel")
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

    def insert_prompt_and_submit(self, prompt: str) -> Tuple[str, bool]:
        """
        Insert `prompt` into Task Mode `AXTextArea`, click `send_button`, and wait briefly
        for `stop_button` to appear. Returns `(window_title, started)`.
        """
        with _FocusGuard(self.ax, self.pid) as focus_guard:
            ta = _walk_find(self.ax, self.win, lambda e, r: r == "AXTextArea", max_depth=14)
            if not ta:
                raise RuntimeError("TEXTAREA_MISSING")
            try:
                rc = self.ax.set_str_attr(ta, "AXValue", prompt)
                if rc != kAXErrorSuccess:
                    # Fallback to AXSelectedText if AXValue is rejected.
                    rc = self.ax.set_str_attr(ta, "AXSelectedText", prompt)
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
                rc_send = self.ax.perform_action(send_btn, "AXPress")
                if rc_send != kAXErrorSuccess:
                    raise RuntimeError(f"SEND_CLICK_FAILED:{rc_send}")
            finally:
                self.ax.release(send_btn)
                focus_guard.restore(only_if_gemini_raised=True)

            # Wait up to 1.5s for stop_button to appear (returns immediately once streaming starts).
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
