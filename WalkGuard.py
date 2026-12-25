#!/usr/bin/env python3
"""
WalkGuard — Native Windows 11 Walk Reminder & Honesty Tracker
-------------------------------------------------------------
- Runs as a standalone Windows 11 desktop application (WalkGuard.exe).
- Stays minimized in the Windows 11 System Tray (notification area) while
  tracking your 30-minute work timer and 15-minute walk honesty monitor.
- Supports native Windows 11 Startup via HKCU\\...\\Run with --minimized.
- Pings native Windows 11 notifications + always-on-top action prompts.
- Tracks every honest walk, broken promise ("said I'll do it, didn't"), and
  +15m snooze outcome in a local SQLite database with a 26-week heatmap and
  honesty analytics dashboard.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import ctypes
import dataclasses
import datetime as dt
import hashlib
import json
import math
import os
import platform
import queue
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import traceback
import types
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import walkguard_updater as updates

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:
    tk = None

try:
    from PIL import Image, ImageDraw, ImageTk
except ImportError:
    Image = ImageDraw = ImageTk = None

try:
    import pystray
except ImportError:
    pystray = None

IS_WINDOWS = platform.system() == "Windows"

if IS_WINDOWS:
    try:
        import winsound
    except ImportError:
        winsound = None
    try:
        import winreg
    except ImportError:
        winreg = None
else:
    winsound = None
    winreg = None


APP_NAME = "WalkGuard"
# Raising this number and pushing to main is what publishes a new version (see README).
APP_VERSION = "1.1.0"
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
DATA_DIR_ENV = "WALKGUARD_DATA_DIR"  # Optional override (portable installs / testing)


def _instance_suffix() -> str:
    """Separate single-instance namespaces when a custom data dir is used."""
    override = os.environ.get(DATA_DIR_ENV)
    if not override:
        return ""
    return "_" + hashlib.sha1(override.encode("utf-8", "replace")).hexdigest()[:10]


MUTEX_NAME = "Local\\WalkGuard_Win11_SingleInstance_v1" + _instance_suffix()
SHOW_EVENT_NAME = "Local\\WalkGuard_Win11_ShowWindow_v1" + _instance_suffix()


# =============================================================================
# Windows 11 Native Utilities (Mutex, Idle Time, Dark Titlebar, DPI, Startup)
# =============================================================================

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("dwTime", ctypes.c_uint),
    ]


def _kernel32() -> Any:
    """kernel32 with reliable GetLastError semantics and pointer-sized handles."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    k32.CreateEventW.restype = ctypes.c_void_p
    k32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
    k32.OpenEventW.restype = ctypes.c_void_p
    k32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    k32.SetEvent.argtypes = [ctypes.c_void_p]
    k32.WaitForSingleObject.restype = ctypes.c_uint32
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.GetTickCount.restype = ctypes.c_uint32
    return k32


def acquire_single_instance_mutex() -> Tuple[bool, Any]:
    """Ensure only one instance of WalkGuard runs at a time on Windows."""
    if not IS_WINDOWS:
        return True, None
    try:
        kernel32 = _kernel32()
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        last_err = ctypes.get_last_error()
        ERROR_ALREADY_EXISTS = 183
        if last_err == ERROR_ALREADY_EXISTS:
            if handle:
                kernel32.CloseHandle(handle)
            return False, None
        return True, handle
    except Exception:
        return True, None


def signal_existing_instance() -> bool:
    """Ask the already-running WalkGuard to bring its window to the front."""
    if not IS_WINDOWS:
        return False
    try:
        kernel32 = _kernel32()
        EVENT_MODIFY_STATE = 0x0002
        handle = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, SHOW_EVENT_NAME)
        if not handle:
            return False
        try:
            return bool(kernel32.SetEvent(handle))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def create_show_event() -> Any:
    """Create the "show your window" event early, so a second launch can signal us while we load."""
    if not IS_WINDOWS:
        return None
    try:
        return _kernel32().CreateEventW(None, False, False, SHOW_EVENT_NAME)
    except Exception:
        return None


def close_handle(handle: Any) -> None:
    if IS_WINDOWS and handle:
        try:
            _kernel32().CloseHandle(handle)
        except Exception:
            pass


def become_or_signal_instance(timeout: float = 6.0) -> Tuple[bool, Any, bool]:
    """Become the running copy, or ask the existing one to show itself.

    Returns (acquired, mutex_handle, signalled). Keeps trying for a few seconds, because
    the other copy may be just starting (not listening yet) or just quitting.
    """
    deadline = time.monotonic() + timeout
    while True:
        acquired, handle = acquire_single_instance_mutex()
        if acquired:
            return True, handle, False
        if signal_existing_instance():
            return False, None, True
        if time.monotonic() >= deadline:
            return False, None, False
        time.sleep(0.2)


def start_show_request_listener(on_request: Callable[[], None]) -> Optional[threading.Event]:
    """Listen (in a daemon thread) for a second launch asking us to show the window."""
    if not IS_WINDOWS:
        return None
    try:
        kernel32 = _kernel32()
        handle = kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
        if not handle:
            return None
    except Exception:
        return None

    stop = threading.Event()

    def _loop() -> None:
        WAIT_OBJECT_0 = 0
        try:
            while not stop.is_set():
                if kernel32.WaitForSingleObject(handle, 500) == WAIT_OBJECT_0 and not stop.is_set():
                    on_request()
        finally:
            kernel32.CloseHandle(handle)

    threading.Thread(target=_loop, name="WalkGuardShowListener", daemon=True).start()
    return stop


def is_workstation_locked() -> bool:
    """True while the Windows lock screen (or another secure desktop) is showing."""
    if not IS_WINDOWS:
        return False
    try:
        user32 = ctypes.WinDLL("user32")  # private instance: don't alter shared windll prototypes
        user32.OpenInputDesktop.restype = ctypes.c_void_p
        user32.OpenInputDesktop.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        user32.SwitchDesktop.argtypes = [ctypes.c_void_p]
        user32.CloseDesktop.argtypes = [ctypes.c_void_p]
        DESKTOP_SWITCHDESKTOP = 0x0100
        hdesk = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
        if not hdesk:
            return True
        try:
            return not user32.SwitchDesktop(hdesk)
        finally:
            user32.CloseDesktop(hdesk)
    except Exception:
        return False


def presenting_kind() -> Optional[str]:
    """'presentation' (presentation mode), 'fullscreen' (exclusive D3D app, e.g. a game) or None."""
    if not IS_WINDOWS:
        return None
    try:
        state = ctypes.c_int(0)
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) != 0:
            return None
        # Deliberately not QUNS_BUSY (2): that's any full-screen window (e.g. a maximised IDE
        # in F11 mode), and hiding reminders there would defeat the app.
        QUNS_RUNNING_D3D_FULL_SCREEN, QUNS_PRESENTATION_MODE = 3, 4
        return {
            QUNS_RUNNING_D3D_FULL_SCREEN: "fullscreen", QUNS_PRESENTATION_MODE: "presentation",
        }.get(state.value)
    except Exception:
        return None


def is_user_presenting() -> bool:
    """True when a popup must not cover the screen or steal focus."""
    return presenting_kind() is not None


def enable_windows_dpi_awareness() -> None:
    """Enable per-monitor DPI awareness on Windows 11 for razor-sharp rendering."""
    if not IS_WINDOWS:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def set_windows_app_user_model_id() -> None:
    """Set explicit AppUserModelID so Windows 11 taskbar & notifications group cleanly."""
    if not IS_WINDOWS:
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("WalkGuard.Win11.App.1")
    except Exception:
        pass


def apply_win11_dark_titlebar(window: "tk.Misc") -> None:
    """Apply native Windows 11 dark title bar and rounded corners via DWM."""
    if not IS_WINDOWS:
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        if not hwnd:
            hwnd = window.winfo_id()
        value = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 20, ctypes.byref(value), ctypes.sizeof(value)
        )
        corner = ctypes.c_int(2)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner)
        )
    except Exception:
        pass


_CONSENT_STORE = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore"


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def running_exe_names() -> Optional[set]:
    """Lower-case exe names of running processes (None if they can't be listed)."""
    if not IS_WINDOWS:
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        TH32CS_SNAPPROCESS = 0x2
        INVALID = ctypes.c_void_p(-1).value
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID:
            return None
        names = set()
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                names.add(entry.szExeFile.lower())
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
        return names
    except Exception:
        return None


def _pretty_packaged_name(key: str) -> str:
    # "MicrosoftTeams_8wekyb3d8bbwe" -> "MicrosoftTeams"; "Microsoft.WindowsCamera_..." -> "WindowsCamera"
    base = key.split("_")[0]
    return base.split(".")[-1] or base


def apps_using_mic_or_camera() -> List[str]:
    """Apps Windows currently reports as using the microphone or camera.

    Windows records LastUsedTimeStart/Stop per app under ConsentStore; Stop == 0 means
    "in use right now". Desktop apps are double-checked against the running processes,
    because an app that crashed mid-call can leave its entry stuck "in use".
    """
    if not IS_WINDOWS or winreg is None:
        return []
    found: List[str] = []
    running: Optional[set] = None

    def _in_use(key_path: str) -> bool:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as k:
                start = winreg.QueryValueEx(k, "LastUsedTimeStart")[0]
                stop = winreg.QueryValueEx(k, "LastUsedTimeStop")[0]
            return bool(start) and not stop
        except OSError:
            return False

    def _subkeys(key_path: str) -> List[str]:
        out: List[str] = []
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as k:
                i = 0
                while True:
                    try:
                        out.append(winreg.EnumKey(k, i))
                    except OSError:
                        break
                    i += 1
        except OSError:
            pass
        return out

    for cap in ("microphone", "webcam"):
        cap_path = _CONSENT_STORE + "\\" + cap
        for sub in _subkeys(cap_path):
            if sub == "NonPackaged":
                np_path = cap_path + "\\NonPackaged"
                for exe_key in _subkeys(np_path):
                    if not _in_use(np_path + "\\" + exe_key):
                        continue
                    exe = exe_key.replace("#", "\\").rsplit("\\", 1)[-1]
                    if running is None:
                        running = running_exe_names() or set()
                    if running and exe.lower() not in running:
                        continue  # stale entry from an app that's no longer running
                    name = exe[:-4] if exe.lower().endswith(".exe") else exe
                    if name and name not in found:
                        found.append(name)
            elif _in_use(cap_path + "\\" + sub):
                name = _pretty_packaged_name(sub)
                if name and name not in found:
                    found.append(name)
    return found


def detect_busy_activity(ignore_apps: Optional[List[str]] = None) -> Optional[str]:
    """What's keeping you at the desk right now: 'call|<apps>', 'presentation|', 'fullscreen|', or None."""
    kind = presenting_kind()
    if kind:
        return kind + "|"
    ignore = [a.lower() for a in (ignore_apps or []) if a]
    apps = [a for a in apps_using_mic_or_camera() if not any(ig in a.lower() for ig in ignore)]
    if apps:
        return "call|" + ", ".join(apps[:2])
    return None


def describe_busy(label: Optional[str]) -> str:
    """'call|Teams' -> 'call (Teams)'; 'fullscreen|' -> 'full-screen app'."""
    if not label:
        return ""
    kind, _, apps = label.partition("|")
    if kind == "call":
        return f"call ({apps})" if apps else "call"
    return "full-screen app" if kind == "fullscreen" else "presentation"


try:
    _IDLE_K32: Any = _kernel32() if IS_WINDOWS else None
except Exception:
    _IDLE_K32 = None


def get_system_idle_seconds() -> float:
    """Return seconds elapsed since the last keyboard or mouse input on Windows."""
    if not IS_WINDOWS:
        return 0.0
    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            tick = _IDLE_K32.GetTickCount() if _IDLE_K32 is not None else ctypes.windll.kernel32.GetTickCount()
            # Both values are 32-bit tick counts that wrap every ~49.7 days.
            elapsed_ms = (int(tick) - int(lii.dwTime)) & 0xFFFFFFFF
            return elapsed_ms / 1000.0
    except Exception:
        pass
    return 0.0


def play_chime(kind: str = "remind") -> None:
    """Play a gentle native Windows chime."""
    if not IS_WINDOWS or winsound is None:
        return
    try:
        if kind == "remind":
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        elif kind == "caught":
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        elif kind == "success":
            winsound.MessageBeep(winsound.MB_OK)
    except Exception:
        pass


def get_app_data_dir() -> Path:
    """Return persistent local data directory for WalkGuard's SQLite DB."""
    override = os.environ.get(DATA_DIR_ENV)
    if override:
        p = Path(override)
        p.mkdir(parents=True, exist_ok=True)
        return p
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            p = Path(base) / APP_NAME
            p.mkdir(parents=True, exist_ok=True)
            return p
    p = Path.home() / ".walkguard"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_launch_command_for_startup() -> str:
    """Build the command registered in Windows Startup (with --minimized)."""
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        return f'"{exe_path}" --minimized'
    script_path = Path(__file__).resolve()
    py_exe = Path(sys.executable)
    pyw_exe = py_exe.with_name("pythonw.exe")
    launcher = pyw_exe if pyw_exe.exists() else py_exe
    return f'"{launcher}" "{script_path}" --minimized'


def _read_startup_command() -> Optional[str]:
    if not IS_WINDOWS or winreg is None:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_NAME)
            return str(val) if val else None
    except Exception:
        return None


def is_startup_enabled() -> bool:
    """Check HKCU\\...\\Run registry entry for Windows 11 Startup."""
    return _read_startup_command() is not None


def repair_startup_entry_if_moved() -> None:
    """If WalkGuard.exe was moved after enabling Startup, point the entry at the new location.

    Only done for the packaged .exe, so running the script from a dev checkout never
    rewrites the user's real Startup entry.
    """
    if not getattr(sys, "frozen", False) or os.environ.get(DATA_DIR_ENV):
        return  # a copy with its own data folder is not the one Windows starts
    current = _read_startup_command()
    if current is None:
        return
    expected = get_launch_command_for_startup()
    if current.strip().lower() != expected.strip().lower():
        set_startup_enabled(True)


def set_startup_enabled(enable: bool) -> Tuple[bool, str]:
    """Register or unregister WalkGuard in Windows 11 Startup (HKCU Run)."""
    if not IS_WINDOWS or winreg is None:
        return False, "Windows Startup is only available on Windows."
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enable:
                cmd = get_launch_command_for_startup()
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, cmd)
                return True, "WalkGuard will now start minimized in your system tray when Windows 11 boots."
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
                return True, "Removed WalkGuard from Windows 11 Startup."
    except Exception as exc:
        return False, f"Could not update Windows Startup: {exc}"


# =============================================================================
# Data Models & SQLite Persistence
# =============================================================================

@dataclass
class AppSettings:
    work_minutes: int = 30
    walk_minutes: int = 15
    snooze_minutes: int = 15
    grace_seconds: int = 20
    cheat_threshold_seconds: int = 15
    sound_enabled: bool = True
    always_on_top_popups: bool = True
    minimize_to_tray: bool = True
    demo_mode: bool = False
    # Re-chime an unanswered reminder every N minutes while you're at the desk (0 = off).
    renag_minutes: int = 5
    # Walks per day to aim for (0 = no goal).
    daily_goal: int = 4
    # Hold reminders while the mic/camera is in use, or during a presentation / full-screen game.
    hold_during_calls: bool = True
    # Comma-separated app names whose mic/camera use should NOT count as a call.
    ignore_call_apps: str = ""
    # Record time away from the desk (lock / sleep / confirmed idle) in History.
    log_away_breaks: bool = True
    # Only run the work timer inside working hours.
    working_hours_enabled: bool = False
    work_day_start: str = "09:00"
    work_day_end: str = "18:00"
    weekdays_only: bool = True
    # Ask GitHub once a day whether a newer version exists (nothing is installed by itself).
    auto_update_check: bool = True

    def effective_work_seconds(self) -> int:
        return 12 if self.demo_mode else max(1, self.work_minutes) * 60

    def effective_walk_seconds(self) -> int:
        return 18 if self.demo_mode else max(1, self.walk_minutes) * 60

    def effective_snooze_seconds(self) -> int:
        return 10 if self.demo_mode else max(1, self.snooze_minutes) * 60

    def effective_grace_seconds(self) -> int:
        if self.demo_mode:
            return 4
        # Never longer than half the walk, or a short walk would "verify" while you type.
        return min(max(0, self.grace_seconds), self.effective_walk_seconds() // 2)

    def effective_cheat_threshold_seconds(self) -> int:
        if self.demo_mode:
            return 4
        return max(3, min(self.cheat_threshold_seconds, self.effective_walk_seconds() // 3))

    def clamped(self) -> "AppSettings":
        """Return a copy with every field valid: numbers in range, times as HH:MM."""
        values: Dict[str, Any] = {}
        for f in dataclasses.fields(AppSettings):
            v = getattr(self, f.name)
            default = f.default
            if f.name in SETTING_LIMITS:
                lo, hi = SETTING_LIMITS[f.name]
                try:
                    iv = int(v)
                except (TypeError, ValueError):
                    iv = int(default)
                values[f.name] = max(lo, min(hi, iv))
            elif isinstance(default, bool):
                values[f.name] = bool(v)
            elif f.name in ("work_day_start", "work_day_end"):
                values[f.name] = normalize_hhmm(v) or default
            else:
                values[f.name] = str(v if v is not None else default)
        return AppSettings(**values)

    def effective_renag_seconds(self) -> int:
        if self.renag_minutes <= 0:
            return 0
        return 15 if self.demo_mode else self.renag_minutes * 60

    def effective_hold_idle_seconds(self) -> int:
        """Idle this long when a reminder is due = nobody at the desk; hold the popup."""
        return min(120, max(5, self.effective_walk_seconds() // 3))

    def effective_busy_end_grace_seconds(self) -> int:
        """Mic/camera must stay off this long before a call counts as over."""
        return 3 if self.demo_mode else 10

    def ignored_call_apps(self) -> List[str]:
        return [a.strip().lower() for a in self.ignore_call_apps.split(",") if a.strip()]

    def is_outside_working_hours(self, when: dt.datetime) -> bool:
        if not self.working_hours_enabled:
            return False
        start = parse_hhmm(self.work_day_start)
        end = parse_hhmm(self.work_day_end)
        now_min = when.hour * 60 + when.minute
        shift_day = when.date()
        if start is None or end is None or start == end:
            outside = False  # round the clock
        elif start < end:
            outside = not (start <= now_min < end)
        else:
            # Window crosses midnight, e.g. 22:00 -> 06:00.
            outside = end <= now_min < start
            if now_min < end:
                shift_day -= dt.timedelta(days=1)  # early hours belong to last night's shift
        return outside or (self.weekdays_only and shift_day.weekday() >= 5)

    def next_work_start(self, when: dt.datetime) -> Optional[dt.datetime]:
        """When working hours next begin after `when` (None if hours are off)."""
        start = parse_hhmm(self.work_day_start)
        if not self.working_hours_enabled or start is None:
            return None
        if start == parse_hhmm(self.work_day_end):
            start = 0
        for offset in range(8):
            day = when.date() + dt.timedelta(days=offset)
            begin = dt.datetime.combine(day, dt.time(start // 60, start % 60))
            if begin > when and not (self.weekdays_only and day.weekday() >= 5):
                return begin
        return None

    # Human-friendly labels that stay correct in demo mode and with custom durations.
    def work_label(self) -> str:
        return fmt_duration_short(self.effective_work_seconds())

    def walk_label(self) -> str:
        return fmt_duration_short(self.effective_walk_seconds())

    def snooze_label(self) -> str:
        return fmt_duration_short(self.effective_snooze_seconds())


# (min, max) for each numeric setting — shared by the UI spinboxes and validation.
SETTING_LIMITS: Dict[str, Tuple[int, int]] = {
    "work_minutes": (1, 240),
    "walk_minutes": (1, 120),
    "snooze_minutes": (1, 120),
    "grace_seconds": (0, 300),
    "cheat_threshold_seconds": (3, 300),
    "renag_minutes": (0, 60),
    "daily_goal": (0, 24),
}


def parse_hhmm(value: Any) -> Optional[int]:
    """'9:05' / '09:05' -> minutes after midnight; None if invalid."""
    try:
        hh, mm = str(value).strip().split(":")
        h, m = int(hh), int(mm)
    except (ValueError, AttributeError):
        return None
    if 0 <= h <= 23 and 0 <= m <= 59:
        return h * 60 + m
    return None


def normalize_hhmm(value: Any) -> Optional[str]:
    mins = parse_hhmm(value)
    if mins is None:
        return None
    return f"{mins // 60:02d}:{mins % 60:02d}"


def fmt_duration_short(seconds: float) -> str:
    """12 -> '12s', 900 -> '15 min', 5400 -> '1h 30m'."""
    s = max(0, int(round(seconds)))
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m} min" if sec == 0 else f"{m}m {sec}s"
    h, m = divmod(m, 60)
    return f"{h}h" if m == 0 else f"{h}h {m}m"


def fmt_minutes(seconds: float) -> str:
    """Rounded to whole minutes, for durations like sitting time: '52 min', '1h 12m'."""
    s = max(0.0, float(seconds))
    if s < 60:
        return "under a minute"
    return fmt_duration_short(int(round(s / 60.0)) * 60)


def plural(n: int, one: str, many: Optional[str] = None) -> str:
    """1 -> '1 walk', 3 -> '3 walks'."""
    return f"{n} {one if n == 1 else (many or one + 's')}"


def fmt_away(seconds: int) -> str:
    s = max(0, int(seconds))
    m, sec = divmod(s, 60)
    if m >= 60:
        h, m = divmod(m, 60)
        return f"{h}h {m}m"
    return f"{m}m {sec}s"


OUTCOME_HONEST_WALK = "honest_walk"
OUTCOME_SELF_REPORTED_WALK = "self_reported_walk"
OUTCOME_BROKEN_PROMISE = "broken_promise"
OUTCOME_SNOOZE_REQUESTED = "snooze_requested"
OUTCOME_SNOOZE_DECLINED = "snooze_declined"
OUTCOME_SKIPPED = "skipped"
# Time away from the desk that wasn't a promised walk (lock, sleep, or confirmed idle).
# Shown in History & the heatmap tooltip, never counted in honesty stats or streaks.
OUTCOME_AWAY_BREAK = "away_break"


class WalkDatabase:
    """SQLite storage for walk sessions, snoozes, honesty analytics, and settings."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path else (get_app_data_dir() / "walkguard.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.recovered_backup: Optional[Path] = None
        try:
            self._init_db()
            with self._connect() as conn:
                row = conn.execute("PRAGMA quick_check").fetchone()
            if row is None or str(row[0]).lower() != "ok":
                raise sqlite3.DatabaseError("quick_check failed")
        except sqlite3.OperationalError:
            # Locked, read-only or disk full: the data is fine, so never set it aside.
            raise
        except sqlite3.DatabaseError:
            # Corrupted / non-SQLite file: keep it for the user, start fresh.
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = self.db_path.with_name(f"{self.db_path.stem}.corrupt-{stamp}{self.db_path.suffix}")
            os.replace(self.db_path, backup)
            for side in ("-journal", "-wal", "-shm"):
                side_path = Path(str(self.db_path) + side)
                if side_path.exists():
                    os.replace(side_path, Path(str(backup) + side))
            self.recovered_backup = backup
            self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Any:
        """Open a connection, commit on success / roll back on error, and ALWAYS close it.

        (sqlite3's own ``with conn:`` only commits — it leaves the file handle open,
        which leaks handles and keeps the DB file locked on Windows.)
        """
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    date_str TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    from_snooze INTEGER NOT NULL DEFAULT 0,
                    snooze_count INTEGER NOT NULL DEFAULT 0,
                    away_seconds INTEGER NOT NULL DEFAULT 0,
                    active_seconds INTEGER NOT NULL DEFAULT 0,
                    elapsed_seconds INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_date ON events(date_str)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

    def load_settings(self) -> AppSettings:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        data = {r["key"]: r["value"] for r in rows}
        values: Dict[str, Any] = {}
        for f in dataclasses.fields(AppSettings):
            if f.name not in data:
                continue
            raw = data[f.name]
            if isinstance(f.default, bool):
                values[f.name] = raw.strip().lower() in ("1", "true", "yes")
            elif isinstance(f.default, int):
                try:
                    values[f.name] = int(raw)
                except ValueError:
                    pass  # keep the default
            else:
                values[f.name] = raw
        return AppSettings(**values).clamped()

    def save_settings(self, s: AppSettings) -> None:
        s = s.clamped()
        pairs = []
        for f in dataclasses.fields(AppSettings):
            v = getattr(s, f.name)
            pairs.append((f.name, ("1" if v else "0") if isinstance(v, bool) else str(v)))
        self._set_many(pairs)

    # Internal key/value storage (runtime state, notification bookkeeping) shares the
    # settings table under a "__" prefix so it never collides with a setting name.
    def get_meta(self, key: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", ("__" + key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: Optional[str]) -> None:
        if value is None:
            with self._connect() as conn:
                conn.execute("DELETE FROM settings WHERE key = ?", ("__" + key,))
            return
        self._set_many([("__" + key, value)])

    def _set_many(self, pairs: List[Tuple[str, str]]) -> None:
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                pairs,
            )

    def log_event(
        self,
        outcome: str,
        *,
        from_snooze: bool = False,
        snooze_count: int = 0,
        away_seconds: int = 0,
        active_seconds: int = 0,
        elapsed_seconds: int = 0,
        notes: str = "",
        timestamp: Optional[dt.datetime] = None,
    ) -> int:
        now = timestamp or dt.datetime.now()
        created_at = now.isoformat(timespec="seconds")
        date_str = now.strftime("%Y-%m-%d")
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO events (
                    created_at, date_str, outcome, from_snooze, snooze_count,
                    away_seconds, active_seconds, elapsed_seconds, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    date_str,
                    outcome,
                    1 if from_snooze else 0,
                    int(snooze_count),
                    int(away_seconds),
                    int(active_seconds),
                    int(elapsed_seconds),
                    notes,
                ),
            )
            return int(cur.lastrowid)

    def update_event_away_seconds(self, event_id: int, away_seconds: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE events SET away_seconds = ? WHERE id = ?",
                (int(away_seconds), int(event_id)),
            )

    def convert_walk_to_undone(self, event_id: int) -> bool:
        # Zero the durations: an undone walk shouldn't count as walk minutes, and its
        # full-walk elapsed time would badly skew the "avg time before caving" stat.
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE events SET outcome = ?, notes = ?, away_seconds = 0, elapsed_seconds = 0 "
                "WHERE id = ? AND outcome IN (?, ?)",
                (
                    OUTCOME_BROKEN_PROMISE,
                    "Self-corrected: didn't actually walk (was idle at screen)",
                    int(event_id),
                    OUTCOME_HONEST_WALK,
                    OUTCOME_SELF_REPORTED_WALK,
                ),
            )
            return cur.rowcount > 0

    def get_daily_heatmap_data(
        self, days: int = 182, end_date: Optional[dt.date] = None
    ) -> Dict[str, Dict[str, int]]:
        end = end_date or dt.date.today()
        start = end - dt.timedelta(days=days - 1)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT date_str, outcome, COUNT(*) AS cnt, SUM(away_seconds) AS total_away
                FROM events
                WHERE date_str >= ? AND date_str <= ?
                GROUP BY date_str, outcome
                """,
                (start.isoformat(), end.isoformat()),
            ).fetchall()

        result: Dict[str, Dict[str, int]] = {}
        for r in rows:
            d = r["date_str"]
            bucket = result.setdefault(
                d,
                {
                    "honest_walks": 0,
                    "self_reported_walks": 0,
                    "broken_promises": 0,
                    "snoozes": 0,
                    "snooze_declined": 0,
                    "skipped": 0,
                    "away_breaks": 0,
                    "away_seconds": 0,
                },
            )
            o = r["outcome"]
            cnt = int(r["cnt"])
            away = int(r["total_away"] or 0)
            if o == OUTCOME_HONEST_WALK:
                bucket["honest_walks"] += cnt
                bucket["away_seconds"] += away
            elif o == OUTCOME_SELF_REPORTED_WALK:
                bucket["self_reported_walks"] += cnt
                bucket["away_seconds"] += away
            elif o == OUTCOME_BROKEN_PROMISE:
                bucket["broken_promises"] += cnt
            elif o == OUTCOME_SNOOZE_REQUESTED:
                bucket["snoozes"] += cnt
            elif o == OUTCOME_SNOOZE_DECLINED:
                bucket["snooze_declined"] += cnt
            elif o == OUTCOME_SKIPPED:
                bucket["skipped"] += cnt
            elif o == OUTCOME_AWAY_BREAK:
                bucket["away_breaks"] += cnt
        return result

    def get_analytics_summary(self, today: Optional[dt.date] = None) -> Dict[str, Any]:
        ref_today = today or dt.date.today()
        today_str = ref_today.isoformat()

        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY created_at DESC, id DESC").fetchall()

        totals: Dict[str, Any] = {
            "honest_walks": 0,
            "self_reported_walks": 0,
            "broken_promises": 0,
            "snoozes": 0,
            "snooze_then_walked": 0,
            "snooze_then_broken": 0,
            "snooze_declined": 0,
            "skipped": 0,
            "total_walk_minutes": 0.0,
            "today_honest_walks": 0,
            "today_broken_promises": 0,
            "today_snoozes": 0,
            "today_snooze_declined": 0,
            "today_walk_minutes": 0.0,
            "away_breaks": 0,
            "today_away_breaks": 0,
            "today_away_minutes": 0.0,
        }
        cave_elapsed_list: List[int] = []
        walk_dates: set[dt.date] = set()

        for r in rows:
            o = r["outcome"]
            d_str = r["date_str"]
            is_today = d_str == today_str
            from_snooze = bool(r["from_snooze"])
            away = int(r["away_seconds"] or 0)

            if o == OUTCOME_HONEST_WALK:
                totals["honest_walks"] += 1
                totals["total_walk_minutes"] += away / 60.0
                if from_snooze:
                    totals["snooze_then_walked"] += 1
                if is_today:
                    totals["today_honest_walks"] += 1
                    totals["today_walk_minutes"] += away / 60.0
                try:
                    walk_dates.add(dt.date.fromisoformat(d_str))
                except ValueError:
                    pass
            elif o == OUTCOME_SELF_REPORTED_WALK:
                totals["self_reported_walks"] += 1
                totals["total_walk_minutes"] += away / 60.0
                if from_snooze:
                    totals["snooze_then_walked"] += 1
                if is_today:
                    totals["today_honest_walks"] += 1
                    totals["today_walk_minutes"] += away / 60.0
                try:
                    walk_dates.add(dt.date.fromisoformat(d_str))
                except ValueError:
                    pass
            elif o == OUTCOME_BROKEN_PROMISE:
                totals["broken_promises"] += 1
                if from_snooze:
                    totals["snooze_then_broken"] += 1
                if is_today:
                    totals["today_broken_promises"] += 1
                if r["elapsed_seconds"]:
                    cave_elapsed_list.append(int(r["elapsed_seconds"]))
            elif o == OUTCOME_SNOOZE_REQUESTED:
                totals["snoozes"] += 1
                if is_today:
                    totals["today_snoozes"] += 1
            elif o == OUTCOME_SNOOZE_DECLINED:
                totals["snooze_declined"] += 1
                if is_today:
                    totals["today_snooze_declined"] += 1
            elif o == OUTCOME_SKIPPED:
                totals["skipped"] += 1
            elif o == OUTCOME_AWAY_BREAK:
                totals["away_breaks"] += 1
                if is_today:
                    totals["today_away_breaks"] += 1
                    totals["today_away_minutes"] += away / 60.0

        total_verified = totals["honest_walks"]
        commitments = total_verified + totals["broken_promises"]
        honesty_rate = (total_verified / commitments * 100.0) if commitments > 0 else 100.0
        avg_cave_min = (
            (sum(cave_elapsed_list) / len(cave_elapsed_list)) / 60.0
            if cave_elapsed_list
            else 0.0
        )

        current_streak = 0
        cursor = ref_today
        if cursor not in walk_dates and (cursor - dt.timedelta(days=1)) in walk_dates:
            cursor = cursor - dt.timedelta(days=1)
        while cursor in walk_dates:
            current_streak += 1
            cursor -= dt.timedelta(days=1)

        best_streak = 0
        if walk_dates:
            sorted_dates = sorted(walk_dates)
            run = 1
            best_streak = 1
            for i in range(1, len(sorted_dates)):
                if (sorted_dates[i] - sorted_dates[i - 1]).days == 1:
                    run += 1
                    best_streak = max(best_streak, run)
                else:
                    run = 1

        daily_14 = self.get_daily_heatmap_data(days=14, end_date=ref_today)
        chart_14: List[Dict[str, Any]] = []
        for offset in range(13, -1, -1):
            day = ref_today - dt.timedelta(days=offset)
            d_key = day.isoformat()
            b = daily_14.get(d_key, {})
            chart_14.append(
                {
                    "date": d_key,
                    "label": day.strftime("%d %b"),
                    "short": day.strftime("%d"),
                    "honest": b.get("honest_walks", 0) + b.get("self_reported_walks", 0),
                    "broken": b.get("broken_promises", 0),
                    "snooze_no": b.get("snooze_declined", 0) + b.get("skipped", 0),
                    "snoozes": b.get("snoozes", 0),
                }
            )

        totals.update(
            {
                "honesty_rate": round(honesty_rate, 1),
                "commitments": commitments,
                "avg_cave_minutes": round(avg_cave_min, 1),
                "current_streak": current_streak,
                "best_streak": best_streak,
                "chart_14": chart_14,
            }
        )
        return totals

    def get_recent_events(
        self, limit: int = 100, date_filter: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if date_filter:
                rows = conn.execute(
                    "SELECT * FROM events WHERE date_str = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                    (date_filter, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events ORDER BY created_at DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_period_summary(self, start: dt.date, end: dt.date, daily_goal: int = 0) -> Dict[str, Any]:
        """Totals for start..end inclusive (used for the weekly recap)."""
        days = (end - start).days + 1
        data = self.get_daily_heatmap_data(days=days, end_date=end)
        walks = sum(b["honest_walks"] + b["self_reported_walks"] for b in data.values())
        honest = sum(b["honest_walks"] for b in data.values())
        broken = sum(b["broken_promises"] for b in data.values())
        minutes = sum(b["away_seconds"] for b in data.values()) / 60.0
        goal_days = 0
        if daily_goal > 0:
            goal_days = sum(
                1 for b in data.values() if b["honest_walks"] + b["self_reported_walks"] >= daily_goal
            )
        commitments = honest + broken
        return {
            "walks": walks,
            "honest_walks": honest,
            "broken_promises": broken,
            "walk_minutes": minutes,
            "honesty_rate": (honest / commitments * 100.0) if commitments else None,
            "goal_days": goal_days,
            "days": days,
            "active_days": len(data),
        }

    def count_events(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])

    def export_csv(self, target_path: Path) -> int:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY created_at DESC, id DESC").fetchall()
        headers = [
            "id",
            "created_at",
            "date_str",
            "outcome",
            "from_snooze",
            "snooze_count",
            "away_seconds",
            "active_seconds",
            "elapsed_seconds",
            "notes",
        ]
        # utf-8-sig so Excel shows non-ASCII characters (e.g. in notes) correctly.
        with open(target_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            for r in rows:
                writer.writerow([r[h] for h in headers])
        return len(rows)


# =============================================================================
# Core Walk State Machine
# =============================================================================

STATE_WORK = "WORK"
STATE_PROMPT_INITIAL = "PROMPT_INITIAL"
STATE_SNOOZE = "SNOOZE"
STATE_PROMPT_AFTER_SNOOZE = "PROMPT_AFTER_SNOOZE"
STATE_WALK_MONITORING = "WALK_MONITORING"
STATE_AWAITING_RETURN = "AWAITING_RETURN"
STATE_CAUGHT = "CAUGHT"
# "You were idle with the screen unlocked — were you away?" is waiting for an answer.
STATE_PROMPT_AWAY = "PROMPT_AWAY"

ALL_STATES = (
    STATE_WORK, STATE_PROMPT_INITIAL, STATE_SNOOZE, STATE_PROMPT_AFTER_SNOOZE,
    STATE_WALK_MONITORING, STATE_AWAITING_RETURN, STATE_CAUGHT, STATE_PROMPT_AWAY,
)
TIMER_STATES = (STATE_WORK, STATE_SNOOZE)
PROMPT_STATES = (STATE_PROMPT_INITIAL, STATE_PROMPT_AFTER_SNOOZE)
DESK_STATES = TIMER_STATES + PROMPT_STATES
# A popup is open and nothing continues until it's answered.
ANSWER_STATES = PROMPT_STATES + (STATE_CAUGHT, STATE_PROMPT_AWAY)


class WalkEngine:
    """The reminder state machine. Pure logic: time, idle, lock and "busy" come from providers.

    Situations it handles while you're at (or away from) the desk:
      * Locked screen  -> the work timer stops (away time isn't desk time); locked & idle for a
                          walk's length = a break, and a fresh timer starts when you unlock.
      * Asleep         -> short sleep stops the timer; sleep >= a walk's length = a break.
      * Idle, unlocked -> can't tell reading from away, so on return it asks ("show_away_prompt").
      * Reminder due while nobody's at the desk -> held until you're back.
      * Busy (call / presentation) -> the timer keeps counting (it's still sitting), but the
                          reminder is held until it ends, then shown with how long you've sat.
      * Outside working hours -> the timer is off; a fresh one starts when hours begin.
    """

    # Gap between two ticks that can only mean the PC was asleep/hibernating
    # (the UI ticks every second; modal dialogs don't stop it).
    SLEEP_GAP_SECONDS = 60.0
    # Treat a backwards wall-clock jump larger than this as a clock change.
    CLOCK_BACKWARD_TOLERANCE = 2.0
    # Save the running state at least this often (and on every state change).
    AUTOSAVE_SECONDS = 30.0
    # A "call" this long is probably a stuck mic/camera entry: stop holding reminders for it.
    BUSY_MAX_HOLD_SECONDS = 4 * 3600.0
    # Away longer than this = done for the day, not "a break" (and nothing worth asking about).
    LONG_ABSENCE_SECONDS = 4 * 3600.0
    # Walk minutes credited per walk are capped: after a walk you may stay away for hours.
    WALK_CREDIT_CAP_SECONDS = 3600
    SNAPSHOT_VERSION = 1
    SNAPSHOT_FIELDS = (
        "state", "paused", "_pause_remaining", "phase_started_at", "phase_duration",
        "phase_end_at", "current_snooze_count", "active_seconds_during_walk",
        "last_walk_event_id", "seated_seconds", "_state_before_away", "last_away_info",
        "prompt_context", "_prompt_shown_at",
    )

    def __init__(
        self,
        db: WalkDatabase,
        settings: AppSettings,
        *,
        clock: Callable[[], float] = time.time,
        idle_provider: Callable[[], float] = get_system_idle_seconds,
        lock_provider: Optional[Callable[[], bool]] = None,
        busy_provider: Optional[Callable[[], Optional[str]]] = None,
        persist: bool = True,
    ) -> None:
        self.db = db
        self.settings = settings.clamped()
        self.clock = clock
        self.idle_provider = idle_provider
        if lock_provider is None:
            # Real lock detection only when using the real idle source (keeps tests deterministic).
            lock_provider = is_workstation_locked if idle_provider is get_system_idle_seconds else (lambda: False)
        self.lock_provider = lock_provider
        self.busy_provider: Callable[[], Optional[str]] = busy_provider or (lambda: None)
        self.persist = persist

        self.state: str = STATE_WORK
        self.paused: bool = False
        self._pause_remaining: float = 0.0

        now = self.clock()
        self.phase_started_at: float = now
        self.phase_duration: float = float(self.settings.effective_work_seconds())
        self.phase_end_at: float = now + self.phase_duration
        self.last_tick_at: float = now

        self.current_snooze_count: int = 0
        self.active_seconds_during_walk: float = 0.0
        self.last_walk_event_id: Optional[int] = None
        self.last_caught_info: Dict[str, Any] = {}
        self.last_return_info: Dict[str, Any] = {}
        self.last_away_info: Dict[str, Any] = {}
        self.last_busy_info: Dict[str, Any] = {}
        self.prompt_context: Dict[str, Any] = {}
        # Seconds at the desk since the last real break (spans snoozes; excludes lock/sleep).
        self.seated_seconds: float = 0.0
        self._state_before_away: str = STATE_WORK

        # Busy (call / presentation) session — independent of the work timer.
        self._busy_label: Optional[str] = None
        self._busy_started_at: float = 0.0
        self._busy_last_seen: float = 0.0

        self._off_hours: bool = False
        self._reset_desk_flags()

        self._last_save_at: float = float("-inf")
        self._last_save_sig: Any = None

    def _reset_desk_flags(self) -> None:
        self._away_break = False        # locked (or locked & idle) for >= a walk's length
        self._locked_now = False
        self._lock_started_at: Optional[float] = None
        self._maybe_away = False        # unlocked & idle >= a walk's length
        self._away_started_at = 0.0
        self._reminder_held: Optional[str] = None   # None | "idle" | "busy"
        self._prompt_shown_at = 0.0
        self._last_nag_at = 0.0

    # ------------------------------------------------------------------ settings

    def apply_settings(self, new_settings: AppSettings) -> None:
        new_settings = new_settings.clamped()
        old = self.settings
        old_demo = old.demo_mode
        self.db.save_settings(new_settings)
        self.settings = new_settings

        if (old.hold_during_calls, old.ignore_call_apps) != (
            new_settings.hold_during_calls, new_settings.ignore_call_apps
        ):
            # Re-detect from scratch, so a call that no longer counts isn't reported as "ended".
            self._busy_label = None
            self._reminder_held = None

        if old_demo != new_settings.demo_mode:
            if self.state in TIMER_STATES:
                self.start_work_timer()
                return
            if self.state != STATE_PROMPT_AWAY:
                return

        # Apply a changed work/snooze length to the timer that's already running,
        # keeping the time already elapsed (never touch a walk in progress).
        st = self._state_before_away if self.state == STATE_PROMPT_AWAY else self.state
        if st == STATE_WORK:
            self._resize_current_phase(float(new_settings.effective_work_seconds()))
        elif st == STATE_SNOOZE:
            self._resize_current_phase(float(new_settings.effective_snooze_seconds()))

    def _resize_current_phase(self, new_duration: float) -> None:
        if abs(new_duration - self.phase_duration) < 0.5:
            return
        now = self.clock()
        remaining = self._pause_remaining if self.paused else max(0.0, self.phase_end_at - now)
        elapsed = max(0.0, self.phase_duration - remaining)
        new_remaining = max(0.0, new_duration - elapsed)
        self.phase_duration = new_duration
        if self.paused:
            self._pause_remaining = new_remaining
        else:
            self.phase_end_at = now + new_remaining
            self.phase_started_at = self.phase_end_at - new_duration
        if new_remaining > 0:
            self._reminder_held = None  # no longer due

    def _shift_phase(self, seconds: float) -> None:
        """Push the running timer back: this time didn't count (locked, asleep, off hours)."""
        self.phase_started_at += seconds
        self.phase_end_at += seconds

    # ------------------------------------------------------------------ actions

    def start_work_timer(self) -> None:
        now = self.clock()
        self.state = STATE_WORK
        self.paused = False
        self._off_hours = False
        self._reset_desk_flags()
        self.current_snooze_count = 0
        self.active_seconds_during_walk = 0.0
        self.seated_seconds = 0.0
        self.prompt_context = {}
        self.phase_started_at = now
        self.phase_duration = float(self.settings.effective_work_seconds())
        self.phase_end_at = now + self.phase_duration
        self.last_tick_at = now

    def can_pause(self) -> bool:
        return self.state in TIMER_STATES

    def toggle_pause(self) -> bool:
        if not self.can_pause():
            return False
        now = self.clock()
        if not self.paused:
            self._pause_remaining = max(0.0, self.phase_end_at - now)
            self.paused = True
        else:
            self.phase_end_at = now + self._pause_remaining
            self.phase_started_at = self.phase_end_at - self.phase_duration
            self.paused = False
            self.last_tick_at = now
        return self.paused

    def is_walk_in_progress(self) -> bool:
        return self.state == STATE_WALK_MONITORING

    def _enter_prompt(self, state: str, held_for: Optional[str] = None) -> None:
        now = self.clock()
        self.state = state
        self.paused = False
        self._reminder_held = None
        self.phase_end_at = min(self.phase_end_at, now)  # the timer is done (stale if it was paused)
        self._prompt_shown_at = now
        self._last_nag_at = now
        busy = self.last_busy_info if held_for == "busy" else {}
        self.prompt_context = {
            "seated_seconds": int(self.seated_seconds),
            "held_for": held_for,
            "busy_label": busy.get("label"),
            "busy_seconds": int(busy.get("seconds", 0)),
        }

    def trigger_prompt_now(self) -> str:
        self._reset_desk_flags()
        if self.state not in (STATE_SNOOZE, STATE_PROMPT_AFTER_SNOOZE):
            self.current_snooze_count = 0
        self._enter_prompt(STATE_PROMPT_INITIAL)
        return "show_initial_prompt"

    def choose_walk_now(self) -> None:
        now = self.clock()
        self.state = STATE_WALK_MONITORING
        self.paused = False
        self._reset_desk_flags()
        self.active_seconds_during_walk = 0.0
        self.phase_started_at = now
        self.phase_duration = float(self.settings.effective_walk_seconds())
        self.phase_end_at = now + self.phase_duration
        self.last_tick_at = now
        self.last_walk_event_id = None

    def cancel_walk(self) -> bool:
        """End a walk early. It is logged as a broken promise (said 'now', didn't finish)."""
        if self.state != STATE_WALK_MONITORING:
            return False
        elapsed = max(0.0, self.clock() - self.phase_started_at)
        self.db.log_event(
            OUTCOME_BROKEN_PROMISE,
            from_snooze=self.current_snooze_count > 0,
            snooze_count=self.current_snooze_count,
            active_seconds=int(round(self.active_seconds_during_walk)),
            elapsed_seconds=int(elapsed),
            notes=f"Cancelled walk early ({fmt_away(int(elapsed))} in)",
        )
        self.start_work_timer()
        return True

    def choose_snooze_later(self) -> None:
        now = self.clock()
        self.current_snooze_count += 1
        self.db.log_event(
            OUTCOME_SNOOZE_REQUESTED,
            from_snooze=self.current_snooze_count > 1,
            snooze_count=self.current_snooze_count,
            notes=f"Requested +{self.settings.snooze_label()} extension (#{self.current_snooze_count})",
        )
        self.state = STATE_SNOOZE
        self.paused = False
        self._reset_desk_flags()   # sitting time keeps counting across snoozes
        self.phase_started_at = now
        self.phase_duration = float(self.settings.effective_snooze_seconds())
        self.phase_end_at = now + self.phase_duration
        self.last_tick_at = now

    def choose_skip_initial(self) -> None:
        self.db.log_event(
            OUTCOME_SKIPPED,
            from_snooze=False,
            snooze_count=0,
            notes="Skipped walk at initial reminder",
        )
        self.start_work_timer()

    def choose_snooze_declined(self) -> None:
        self.db.log_event(
            OUTCOME_SNOOZE_DECLINED,
            from_snooze=True,
            snooze_count=self.current_snooze_count,
            notes=(
                f"Asked for +{self.settings.snooze_label()} (x{self.current_snooze_count}), "
                "then declined walk"
            ),
        )
        self.start_work_timer()

    def choose_already_walked_during_snooze(self) -> None:
        self.db.log_event(
            OUTCOME_SELF_REPORTED_WALK,
            from_snooze=True,
            snooze_count=self.current_snooze_count,
            away_seconds=self.settings.effective_walk_seconds(),
            notes="Self-reported walking during snooze extension",
        )
        self.start_work_timer()

    def _walk_credit(self, seconds: float) -> int:
        cap = max(self.WALK_CREDIT_CAP_SECONDS, self.settings.effective_walk_seconds())
        return int(max(0.0, min(float(seconds), cap)))

    def _ask_if_away(self, away_seconds: float, before: str, *, unverified_walk: bool = False) -> str:
        now = self.clock()
        self.last_away_info = {
            "away_seconds": int(max(0.0, away_seconds)),
            "started_at": now - max(0.0, away_seconds),
            "unverified_walk": unverified_walk,
        }
        self._state_before_away = before
        self.state = STATE_PROMPT_AWAY
        self._prompt_shown_at = now
        self._last_nag_at = now
        return "show_away_prompt"

    def answer_away(self, kind: str) -> Optional[str]:
        """Answer "were you away?". kind: 'walk' | 'break' | 'here'.

        Returns an event for the UI when a reminder has to be (re)shown.
        """
        if self.state != STATE_PROMPT_AWAY:
            return None
        away = int(self.last_away_info.get("away_seconds", 0))
        if kind == "walk":
            self.db.log_event(
                OUTCOME_SELF_REPORTED_WALK,
                from_snooze=self.current_snooze_count > 0,
                snooze_count=self.current_snooze_count,
                away_seconds=self._walk_credit(away),
                notes=(
                    f"Self-reported: walked while WalkGuard was closed ({fmt_away(away)})"
                    if self.last_away_info.get("unverified_walk")
                    else f"Self-reported: walked while away ({fmt_away(away)}, screen unlocked)"
                ),
            )
            self.start_work_timer()
            return "walk_logged"
        if kind == "break":
            self._log_away_break(away, "Away from desk (confirmed on return)")
            self.start_work_timer()
            return None
        # "I was here": carry on exactly where we were; the idle time counted as desk time.
        prev = self._state_before_away if self._state_before_away in DESK_STATES else STATE_WORK
        self.state = prev
        self._maybe_away = False
        if prev in PROMPT_STATES:
            now = self.clock()
            self._prompt_shown_at = now
            self._last_nag_at = now
            return "show_initial_prompt" if prev == STATE_PROMPT_INITIAL else "show_snooze_prompt"
        return None

    def undo_last_walk(self) -> bool:
        if self.last_walk_event_id is None:
            return False
        changed = self.db.convert_walk_to_undone(self.last_walk_event_id)
        self.last_walk_event_id = None
        return changed

    def confirm_return_manually(self) -> Optional[Dict[str, Any]]:
        if self.state != STATE_AWAITING_RETURN:
            return None
        return self._complete_return(self.clock())

    def _complete_return(self, now: float) -> Dict[str, Any]:
        total_away = max(int(self.phase_duration), int(now - self.phase_started_at))
        if self.last_walk_event_id is not None:
            self.db.update_event_away_seconds(self.last_walk_event_id, self._walk_credit(total_away))
        info = {
            "away_seconds": total_away,
            "event_id": self.last_walk_event_id,
            "from_snooze": self.current_snooze_count > 0,
        }
        self.last_return_info = info
        self.start_work_timer()
        return info

    def _log_away_break(self, seconds: float, why: str) -> None:
        if not self.settings.log_away_breaks:
            return
        if seconds < min(60, self.settings.effective_walk_seconds()) or seconds > self.LONG_ABSENCE_SECONDS:
            return
        self.db.log_event(
            OUTCOME_AWAY_BREAK,
            away_seconds=int(seconds),
            notes=f"{why} — away {fmt_away(int(seconds))}",
        )

    # ------------------------------------------------------------------ queries

    def remaining_seconds(self) -> float:
        if self.paused:
            return max(0.0, self._pause_remaining)
        if self.state in (STATE_WORK, STATE_SNOOZE, STATE_WALK_MONITORING):
            return max(0.0, self.phase_end_at - self.clock())
        return 0.0

    def elapsed_seconds(self) -> float:
        if self.state in (STATE_WORK, STATE_SNOOZE, STATE_WALK_MONITORING, STATE_AWAITING_RETURN):
            if self.paused:
                return max(0.0, self.phase_duration - self._pause_remaining)
            return max(0.0, self.clock() - self.phase_started_at)
        return 0.0

    def progress_fraction(self) -> float:
        if self.state == STATE_AWAITING_RETURN:
            return 1.0
        if self.phase_duration <= 0:
            return 0.0
        rem = self.remaining_seconds()
        return min(1.0, max(0.0, 1.0 - (rem / self.phase_duration)))

    @property
    def on_natural_break(self) -> bool:
        return self._away_break

    @property
    def locked(self) -> bool:
        return self._locked_now

    @property
    def maybe_away(self) -> bool:
        return self._maybe_away

    @property
    def reminder_held(self) -> Optional[str]:
        return self._reminder_held

    @property
    def off_hours(self) -> bool:
        return self._off_hours

    @property
    def busy_label(self) -> Optional[str]:
        return self._busy_label

    def busy_seconds(self) -> float:
        if self._busy_label is None:
            return 0.0
        return max(0.0, self._busy_last_seen - self._busy_started_at)

    # ------------------------------------------------------------------ tick

    def tick(self) -> Optional[str]:
        now = self.clock()

        # Wall clock moved backwards (manual change / NTP correction): shift everything
        # so remaining times are unchanged instead of growing.
        if now < self.last_tick_at - self.CLOCK_BACKWARD_TOLERANCE:
            shift = self.last_tick_at - now
            self.phase_started_at -= shift
            self.phase_end_at -= shift
            self._away_started_at -= shift
            self._prompt_shown_at -= shift
            self._last_nag_at -= shift
            self._busy_started_at -= shift
            self._busy_last_seen -= shift
            if self._lock_started_at is not None:
                self._lock_started_at -= shift
            if "started_at" in self.last_away_info:
                self.last_away_info["started_at"] -= shift
            self.last_tick_at = now

        dt_sec = max(0.0, now - self.last_tick_at)
        self.last_tick_at = now
        try:
            return self._tick(now, dt_sec)
        finally:
            self.autosave(now)

    def _tick(self, now: float, dt_sec: float) -> Optional[str]:
        if self.paused:
            return None
        st = self.state
        s = self.settings

        if st == STATE_WALK_MONITORING:
            return self._tick_walk(now, dt_sec)

        if st == STATE_AWAITING_RETURN:
            # Input on the lock screen (a bumped desk, a cat) isn't being back yet.
            if self.idle_provider() < 2.0 and not self.lock_provider():
                self._complete_return(now)
                return "user_returned_reset_work"
            return None

        walk_s = s.effective_walk_seconds()

        # --- Asleep / hibernated (the tick loop couldn't run). ---
        if dt_sec >= self.SLEEP_GAP_SECONDS:
            self._busy_label = None  # a call can't have run through it; re-detect
            if dt_sec >= walk_s:
                self._log_away_break(now - self._break_started_at(now - dt_sec), "Laptop asleep")
                self.start_work_timer()
                return "natural_break_reset"
            if st in TIMER_STATES:
                self._shift_phase(dt_sec)  # a short nap isn't desk time either
            return None

        # --- Outside working hours: timer off; fresh start when hours begin. ---
        if s.is_outside_working_hours(dt.datetime.fromtimestamp(now)):
            if st in TIMER_STATES:
                self._off_hours = True
                self._shift_phase(dt_sec)
            return None
        if self._off_hours:
            self._off_hours = False
            if st in TIMER_STATES:
                self.start_work_timer()
                return "work_hours_started"

        idle = self.idle_provider()

        # --- Locked screen: the timer stops; long enough = a break. ---
        if self.lock_provider():
            self._locked_now = True
            if self._lock_started_at is None:
                self._lock_started_at = now
            if st in TIMER_STATES:
                self._shift_phase(dt_sec)
            # Time since locking counts too: a bumped mouse resets idle, not the break.
            away_since = min(self._lock_started_at, now - idle)
            if not self._away_break and now - away_since >= walk_s:
                self._away_break = True
                self._away_started_at = self._break_started_at(away_since)
            return None
        self._locked_now = False
        self._lock_started_at = None
        if self._away_break:
            if idle < 2.0:
                self._log_away_break(now - self._away_started_at, "Screen locked")
                self.start_work_timer()
                return "natural_break_reset"
            return None

        busy = self._update_busy(now)
        self.seated_seconds += dt_sec

        # --- Idle with the screen unlocked: could be away, could be reading. Ask on return. ---
        if st not in DESK_STATES:
            pass  # a "caught" or "were you away?" popup is already open
        elif busy:
            self._maybe_away = False  # sitting silently in a call isn't "away"
        else:
            if not self._maybe_away and idle >= walk_s:
                self._maybe_away = True
                self._away_started_at = now - idle
            if self._maybe_away:
                if idle >= 2.0:
                    return None  # still away: hold everything
                self._maybe_away = False
                away = now - self._away_started_at
                if away > self.LONG_ABSENCE_SECONDS:
                    self.start_work_timer()  # e.g. left on overnight: obviously away
                    return "natural_break_reset"
                return self._ask_if_away(away, st)

        # --- Reminder due. ---
        if st in TIMER_STATES and now >= self.phase_end_at:
            if busy:
                self._reminder_held = "busy"
                return None
            if idle >= s.effective_hold_idle_seconds():
                if self._reminder_held is None:
                    self._reminder_held = "idle"  # nobody at the desk: show it when they're back
                return None
            held = self._reminder_held
            if held == "busy" and self._busy_label is not None:
                held = None  # gave up on a stuck "call": it hasn't ended
            if st == STATE_WORK:
                self._enter_prompt(STATE_PROMPT_INITIAL, held)
                return "show_initial_prompt"
            self._enter_prompt(STATE_PROMPT_AFTER_SNOOZE, held)
            return "show_snooze_prompt"

        # --- Unanswered reminder while the user is clearly at the desk: nudge again. ---
        if st in ANSWER_STATES:
            renag = s.effective_renag_seconds()
            if (
                renag
                and not busy
                and idle < 60
                and now - max(self._prompt_shown_at, self._last_nag_at) >= renag
            ):
                self._last_nag_at = now
                return "renag"
        return None

    def _break_started_at(self, since: float) -> float:
        """Start of the break beginning at `since`, joined with an unanswered "were you away?"."""
        if self.state == STATE_PROMPT_AWAY:
            return min(since, float(self.last_away_info.get("started_at", since)))
        return since

    def _update_busy(self, now: float) -> bool:
        label: Optional[str] = None
        if self.settings.hold_during_calls:
            try:
                label = self.busy_provider()
            except Exception:
                label = None
        if label:
            if self._busy_label is None:
                self._busy_started_at = now
            self._busy_label = label
            self._busy_last_seen = now
        elif (
            self._busy_label is not None
            and now - self._busy_last_seen >= self.settings.effective_busy_end_grace_seconds()
        ):
            self.last_busy_info = {
                "label": self._busy_label,
                "seconds": int(self._busy_last_seen - self._busy_started_at),
            }
            self._busy_label = None
        if self._busy_label is None:
            return False
        # Safety valve for a stuck mic/camera entry: don't hold reminders forever.
        return now - self._busy_started_at <= self.BUSY_MAX_HOLD_SECONDS

    def _tick_walk(self, now: float, dt_sec: float) -> Optional[str]:
        elapsed = now - self.phase_started_at
        grace = self.settings.effective_grace_seconds()
        cheat_threshold = self.settings.effective_cheat_threshold_seconds()

        if now >= self.phase_end_at:
            # Normally logged within a second. After sleeping through the end, date the walk
            # to when it finished (maybe yesterday), not to when the lid was opened.
            overrun = now - self.phase_end_at
            finished = dt.datetime.now() - dt.timedelta(seconds=overrun) if overrun >= 60 else None
            self.last_walk_event_id = self.db.log_event(
                OUTCOME_HONEST_WALK,
                from_snooze=self.current_snooze_count > 0,
                snooze_count=self.current_snooze_count,
                away_seconds=self._walk_credit(elapsed),
                active_seconds=int(self.active_seconds_during_walk),
                elapsed_seconds=int(min(elapsed, self.phase_duration)) if finished else int(elapsed),
                notes="Honest walk verified (laptop stayed idle)",
                timestamp=finished,
            )
            self.state = STATE_AWAITING_RETURN
            return "walk_verified_waiting_return"

        if elapsed > grace and dt_sec <= 5.0:
            idle_sec = self.idle_provider()
            # Typing a password or bumping the mouse at the lock screen isn't using the laptop.
            if idle_sec < 2.0 and not self.lock_provider():
                self.active_seconds_during_walk += min(dt_sec, 1.5)
                if self.active_seconds_during_walk >= cheat_threshold:
                    self.db.log_event(
                        OUTCOME_BROKEN_PROMISE,
                        from_snooze=self.current_snooze_count > 0,
                        snooze_count=self.current_snooze_count,
                        away_seconds=0,
                        active_seconds=int(round(self.active_seconds_during_walk)),
                        elapsed_seconds=int(elapsed),
                        notes=(
                            f"Said 'I'll do it now' but used laptop "
                            f"({int(round(self.active_seconds_during_walk))}s active after "
                            f"{int(elapsed // 60)}m {int(elapsed % 60)}s)"
                        ),
                    )
                    self.last_caught_info = {
                        "active_seconds": int(round(self.active_seconds_during_walk)),
                        "elapsed_seconds": int(elapsed),
                        "from_snooze": self.current_snooze_count > 0,
                    }
                    self.state = STATE_CAUGHT
                    self._prompt_shown_at = now
                    self._last_nag_at = now
                    return "caught_using_laptop"
        return None

    # ------------------------------------------------------------------ persistence

    def autosave(self, now: Optional[float] = None, force: bool = False) -> None:
        """Best-effort save of the running state so a restart/reboot resumes it."""
        if not self.persist:
            return
        now = self.clock() if now is None else now
        # Deliberately excludes the timer values: those change every second while locked
        # (the timer is shifted), and the periodic save already keeps them fresh enough.
        sig = (self.state, self.paused, self.current_snooze_count, self.last_walk_event_id,
               self._state_before_away)
        if not force and sig == self._last_save_sig and abs(now - self._last_save_at) < self.AUTOSAVE_SECONDS:
            return
        snap = {f: getattr(self, f) for f in self.SNAPSHOT_FIELDS}
        snap["v"] = self.SNAPSHOT_VERSION
        snap["saved_at"] = now
        try:
            self.db.set_meta("engine_state", json.dumps(snap))
            self._last_save_sig = sig
            self._last_save_at = now
        except Exception:
            pass

    @classmethod
    def _valid_snapshot(cls, snap: Any) -> bool:
        """Every field present-and-sane, so a damaged save can't break the tick loop."""
        if not isinstance(snap, dict) or snap.get("v") != cls.SNAPSHOT_VERSION:
            return False
        if snap.get("state") not in ALL_STATES:
            return False

        def _num(key: str) -> bool:
            v = snap.get(key)
            return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

        numbers = (
            "saved_at", "_pause_remaining", "phase_started_at", "phase_duration", "phase_end_at",
            "current_snooze_count", "active_seconds_during_walk", "seated_seconds",
        )
        if not all(_num(k) for k in numbers):
            return False
        if not (isinstance(snap.get("last_away_info"), dict) and isinstance(snap.get("prompt_context"), dict)):
            return False
        if snap.get("last_walk_event_id") is not None and not _num("last_walk_event_id"):
            return False
        # No phase can have more time left than its own length. (Only the value in use is
        # checked: the other one is left over from before the pause / resume.)
        left = snap["_pause_remaining"] if snap.get("paused") else snap["phase_end_at"] - snap["saved_at"]
        return snap["phase_duration"] > 0 and left <= snap["phase_duration"] + 5.0

    def restore_saved_state(self) -> Optional[str]:
        """Resume where the last run left off. Returns an event for the UI, if any."""
        try:
            snap = json.loads(self.db.get_meta("engine_state") or "null")
        except (ValueError, sqlite3.Error):
            return None
        if not self._valid_snapshot(snap):
            return None
        st = snap["state"]
        now = self.clock()
        gap = now - float(snap["saved_at"])
        if gap < 0:
            # The clock was set back while we were closed: keep the remaining times.
            snap["phase_started_at"] += gap
            snap["phase_end_at"] += gap
            gap = 0.0

        def _load() -> None:
            for f in self.SNAPSHOT_FIELDS:
                if f in snap:
                    setattr(self, f, snap[f])
            self.paused = bool(self.paused)
            self.last_tick_at = now
            self._reset_desk_flags()
            self._prompt_shown_at = now
            self._last_nag_at = now

        if st == STATE_WALK_MONITORING:
            finished_while_closed = now >= snap["phase_end_at"] and gap >= self.SLEEP_GAP_SECONDS
            if not finished_while_closed:
                _load()  # still walking; the time the app was closed counts as away
                return "walk_resumed"
            away = now - float(snap["phase_started_at"])
            self.start_work_timer()
            if away > self.LONG_ABSENCE_SECONDS:
                return "natural_break_reset"
            # Nobody was watching the keyboard, so don't call it verified: ask.
            return self._ask_if_away(away, STATE_WORK, unverified_walk=True)
        if st == STATE_AWAITING_RETURN:
            _load()
            return "awaiting_return_resumed"

        # Closed for at least a walk's length (reboot, shutdown overnight): start fresh.
        if gap >= self.settings.effective_walk_seconds() or st == STATE_CAUGHT:
            self.start_work_timer()
            return "natural_break_reset" if st != STATE_CAUGHT else None

        _load()
        if self.state == STATE_PROMPT_AWAY:
            self.state = self._state_before_away if self._state_before_away in DESK_STATES else STATE_WORK
        if not self.paused:
            self.seated_seconds = float(self.seated_seconds) + gap
        if self.state == STATE_PROMPT_INITIAL:
            return "show_initial_prompt"
        if self.state == STATE_PROMPT_AFTER_SNOOZE:
            return "show_snooze_prompt"
        return None


# =============================================================================
# Modern Windows 11 Dark UI Palette & Icons
# =============================================================================

PALETTE = {
    "bg": "#0D1017",
    "surface": "#161B26",
    "surface_alt": "#1E2534",
    "border": "#283144",
    "text": "#ECF2FF",
    "muted": "#8B97B0",
    "accent": "#38BDF8",
    "green": "#22C55E",
    "amber": "#F59E0B",
    "red": "#EF4444",
    "purple": "#A78BFA",
    "heat_0": "#1C2230",
    "heat_1": "#0E4429",
    "heat_2": "#006D32",
    "heat_3": "#26A641",
    "heat_4": "#39D353",
}


def fmt_mmss(seconds: float) -> str:
    s = max(0, int(math.ceil(seconds)))
    m, sec = divmod(s, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{sec:02d}"
    return f"{m:02d}:{sec:02d}"


def _hex_to_rgba(hex_color: str) -> Tuple[int, int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 255)


def make_badge_pil_image(ring_hex: str = PALETTE["green"], size: int = 64) -> Any:
    if Image is None or ImageDraw is None:
        return None
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = max(2, size // 14)
    ring_w = max(3, size // 9)
    draw.ellipse(
        (pad, pad, size - pad, size - pad),
        fill=(18, 23, 34, 255),
        outline=_hex_to_rgba(ring_hex),
        width=ring_w,
    )
    inner = size // 3
    draw.ellipse(
        (inner, inner, size - inner, size - inner),
        fill=_hex_to_rgba(ring_hex),
    )
    return img


# =============================================================================
# Small UI helpers
# =============================================================================

def _mix_hex(a: str, b: str, t: float) -> str:
    """Blend colour a toward colour b by fraction t (0..1)."""
    ar, ag, ab, _ = _hex_to_rgba(a)
    br, bg_, bb, _ = _hex_to_rgba(b)
    t = max(0.0, min(1.0, t))
    return "#{:02X}{:02X}{:02X}".format(
        int(ar + (br - ar) * t), int(ag + (bg_ - ag) * t), int(ab + (bb - ab) * t)
    )


def _hover_color(base: str) -> str:
    return _mix_hex(base, "#FFFFFF", 0.12)


DARK_TEXT = "#0B0F17"


def _style_button(btn: "tk.Button", bg: str, fg: str) -> None:
    """Set a flat button's colours (and remember the base colour for hover)."""
    btn._wg_base_bg = bg  # type: ignore[attr-defined]
    btn.configure(
        bg=bg,
        fg=fg,
        activebackground=_hover_color(bg),
        activeforeground=fg,
        disabledforeground=_mix_hex(PALETTE["muted"], PALETTE["surface"], 0.35),
    )


def _bind_hover(btn: "tk.Button") -> None:
    def _enter(_e: Any) -> None:
        if str(btn.cget("state")) != "disabled":
            btn.configure(bg=_hover_color(getattr(btn, "_wg_base_bg", btn.cget("bg"))))

    def _leave(_e: Any) -> None:
        btn.configure(bg=getattr(btn, "_wg_base_bg", btn.cget("bg")))

    btn.bind("<Enter>", _enter, add="+")
    btn.bind("<Leave>", _leave, add="+")


def make_flat_button(
    parent: "tk.Misc",
    text: str,
    bg: str,
    fg: str,
    cmd: Callable[[], None],
    *,
    padx: int = 16,
    pady: int = 9,
    font: Tuple[str, int, str] = ("Segoe UI", 9, "bold"),
) -> "tk.Button":
    b = tk.Button(
        parent,
        text=text,
        relief="flat",
        bd=0,
        highlightthickness=2,  # invisible until focused with Tab
        highlightbackground=parent.cget("bg"),
        highlightcolor=PALETTE["text"],
        cursor="hand2",
        font=font,
        padx=padx,
        pady=max(0, pady - 2),
        command=cmd,
    )
    b.bind("<Return>", lambda _e: b.invoke())
    _style_button(b, bg, fg)
    _bind_hover(b)
    return b


def friendly_date(date_str: str) -> str:
    try:
        d = dt.date.fromisoformat(date_str)
    except ValueError:
        return date_str
    label = d.strftime("%a, %d %b %Y")
    today = dt.date.today()
    if d == today:
        return f"{label} (today)"
    if d == today - dt.timedelta(days=1):
        return f"{label} (yesterday)"
    return label


def clock_time(when: dt.datetime) -> str:
    return when.strftime("%H:%M")


def friendly_when(when: dt.datetime) -> str:
    """'09:00', '09:00 tomorrow' or '09:00 on Monday'."""
    days = (when.date() - dt.date.today()).days
    if days <= 0:
        return clock_time(when)
    return f"{clock_time(when)} tomorrow" if days == 1 else f"{clock_time(when)} on {when.strftime('%A')}"


def _log_path() -> Path:
    return get_app_data_dir() / "walkguard.log"


def log_error(text: str) -> None:
    """Append to %LOCALAPPDATA%\\WalkGuard\\walkguard.log (the .exe has no console)."""
    try:
        p = _log_path()
        if p.exists() and p.stat().st_size > 1_000_000:
            p.write_text("", encoding="utf-8")
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"[{dt.datetime.now().isoformat(timespec='seconds')}] {text.rstrip()}\n")
    except Exception:
        pass


# =============================================================================
# Sleek Always-On-Top Popup Dialogs
# =============================================================================

class WalkPopup(tk.Toplevel if tk else object):
    def __init__(
        self,
        parent: "tk.Tk",
        *,
        title: str,
        badge: str,
        badge_color: str,
        heading: str,
        body: str,
        buttons: List[Tuple[str, str, Callable[[], None]]],
        always_on_top: bool = True,
        take_focus: bool = True,
        scale: float = 1.0,
    ) -> None:
        super().__init__(parent)
        self.title(title)
        self.configure(bg=PALETTE["bg"])
        self.resizable(False, False)
        # Deliberately not closable from the title bar: the user must make a choice.
        self.protocol("WM_DELETE_WINDOW", lambda: None)
        self._chosen = False

        if always_on_top:
            self.attributes("-topmost", True)

        wrap = int(420 * scale)
        outer = tk.Frame(self, bg=PALETTE["surface"], highlightbackground=badge_color,
                         highlightcolor=badge_color, highlightthickness=1)
        outer.pack(fill="both", expand=True, padx=int(16 * scale), pady=int(16 * scale))

        tk.Label(
            outer,
            text=badge.upper(),
            bg=badge_color,
            fg=DARK_TEXT,
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=3,
        ).pack(anchor="w", padx=22, pady=(20, 10))

        tk.Label(
            outer,
            text=heading,
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=("Segoe UI", 15, "bold"),
            wraplength=wrap,
            justify="left",
        ).pack(anchor="w", padx=22, pady=(0, 8))

        tk.Label(
            outer,
            text=body,
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 10),
            wraplength=wrap,
            justify="left",
        ).pack(anchor="w", padx=22, pady=(0, 20))

        btn_frame = tk.Frame(outer, bg=PALETTE["surface"])
        btn_frame.pack(fill="x", padx=22, pady=(0, 20))

        for label, color, callback in buttons:
            fg = DARK_TEXT if color in (PALETTE["green"], PALETTE["amber"], PALETTE["accent"]) else PALETTE["text"]

            def _make_cmd(cb: Callable[[], None]) -> Callable[[], None]:
                def _run() -> None:
                    if self._chosen:  # guard against a fast double-click
                        return
                    self._chosen = True
                    self.destroy()
                    cb()
                return _run

            make_flat_button(
                btn_frame, label, color, fg, _make_cmd(callback),
                padx=14, pady=10, font=("Segoe UI", 10, "bold"),
            ).pack(fill="x", pady=4)

        self.update_idletasks()
        w = max(int(480 * scale), self.winfo_reqwidth())
        h = self.winfo_reqheight()
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - int(40 * scale))
        self.geometry(f"{w}x{h}+{x}+{y}")
        apply_win11_dark_titlebar(self)
        self.lift()
        if take_focus:
            self.focus_force()


# =============================================================================
# Main Windows 11 Application with Native System Tray & Notifications
# =============================================================================

class WalkGuardApp:
    def __init__(self, start_minimized: bool = False) -> None:
        set_windows_app_user_model_id()
        enable_windows_dpi_awareness()
        self.db = WalkDatabase()
        self.settings = self.db.load_settings()
        self._busy_cache: Tuple[float, Optional[str]] = (float("-inf"), None)
        self.engine = WalkEngine(self.db, self.settings, busy_provider=self._detect_busy)

        self.root = tk.Tk()
        self.root.report_callback_exception = self._on_tk_exception  # type: ignore[assignment]
        self.root.title("WalkGuard — Walk Reminder & Honesty Tracker")
        self.root.configure(bg=PALETTE["bg"])

        # Tk scales fonts for the monitor DPI but not pixel sizes, so scale those ourselves
        # (otherwise at 125–150% the window is too small for its text and the layout clips).
        try:
            self.scale = max(1.0, min(3.0, float(self.root.winfo_fpixels("1i")) / 96.0))
        except Exception:
            self.scale = 1.0
        self._size_and_center_main_window()

        self._icon_photo = None
        if ImageTk is not None:
            pil_img = make_badge_pil_image(PALETTE["green"], 64)
            if pil_img is not None:
                self._icon_photo = ImageTk.PhotoImage(pil_img)
                self.root.iconphoto(True, self._icon_photo)

        self._ui_queue: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self._active_popup: Optional[WalkPopup] = None
        self._mini_window: Optional[tk.Toplevel] = None
        self._mini_time_lbl: Optional[tk.Label] = None
        self._mini_state_lbl: Optional[tk.Label] = None
        self._selected_heatmap_date: Optional[str] = None
        self._current_tab: str = "timer"
        self._tray_icon: Any = None
        self._tray_last_color: str = ""
        self._tray_last_title: str = ""
        self._tray_last_menu_key: Tuple[Any, ...] = ()
        self._tray_notified_bg: bool = False
        self._quitting: bool = False
        self._last_render_date = dt.date.today()
        self._reported_errors: set = set()
        self._status_after_id: Optional[str] = None
        self._chart_after_id: Optional[str] = None
        self._heatmap_after_id: Optional[str] = None
        self._last_chart_rows: List[Dict[str, Any]] = []
        self._show_listener_stop: Optional[threading.Event] = None
        self.updater = updates.Updater(
            APP_VERSION, self.db.db_path.parent / "updates", self._post, self._render_update_state
        )
        self._update_result: Tuple[str, str] = ("", "")  # how the last update went: text, colour

        self._configure_ttk_styles()
        self._build_layout()
        apply_win11_dark_titlebar(self.root)

        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close_request)
        self.root.bind("<Unmap>", self._on_window_unmap)
        for idx, key in enumerate(("timer", "heatmap", "analytics", "history", "settings"), start=1):
            self.root.bind_all(f"<Control-Key-{idx}>", lambda _e, k=key: self._switch_tab(k))

        self._start_system_tray()
        self._show_listener_stop = start_show_request_listener(
            lambda: self._post(self._restore_from_tray)
        )
        repair_startup_entry_if_moved()
        # Pick up where the last run left off (timer, open reminder, walk in progress).
        restore_event = self.engine.restore_saved_state()
        self._refresh_all_views()
        if restore_event:
            self.root.after(500, lambda: self._handle_engine_event(restore_event))
        self.root.after(4000, self._maybe_weekly_summary)
        self._finish_last_update()
        self.root.after(20_000, self._auto_check_updates)

        if start_minimized and self._tray_icon is not None:
            self.root.withdraw()

        if self.db.recovered_backup is not None:
            self.root.after(
                600,
                lambda: messagebox.showwarning(
                    "WalkGuard",
                    "Your WalkGuard database was damaged and couldn't be opened, so a fresh one "
                    f"was started.\n\nThe old file was kept here:\n{self.db.recovered_backup}",
                ),
            )

        self._schedule_tick()
        self._drain_ui_queue()

    def _detect_busy(self) -> Optional[str]:
        """Call / presentation detection for the engine, cached (registry + process scan)."""
        now = time.monotonic()
        if now - self._busy_cache[0] < 3.0:
            return self._busy_cache[1]
        try:
            label = detect_busy_activity(self.settings.ignored_call_apps())
        except Exception:
            label = None
        self._busy_cache = (now, label)
        return label

    def px(self, value: float) -> int:
        return int(round(value * self.scale))

    def _size_and_center_main_window(self) -> None:
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w = min(self.px(980), int(sw * 0.95))
        h = min(self.px(700), sh - self.px(90))
        self.root.minsize(min(self.px(840), w), min(self.px(600), h))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - self.px(20))
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self._ring_size = max(self.px(220), min(self.px(300), int(h * 0.42)))

    # -------------------------------------------------------------------------
    # Thread-safe UI queue & error handling
    # -------------------------------------------------------------------------

    def _post(self, fn: Callable[[], None]) -> None:
        """Run fn on the Tk thread. Safe to call from the tray / listener threads."""
        if not self._quitting:
            self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        if self._quitting:
            return
        try:
            while True:
                fn = self._ui_queue.get_nowait()
                try:
                    fn()
                except Exception:
                    self._report_exception("Tray action failed")
        except queue.Empty:
            pass
        self.root.after(120, self._drain_ui_queue)

    def _on_tk_exception(self, exc: type, val: BaseException, tb: Any) -> None:
        log_error("".join(traceback.format_exception(exc, val, tb)))
        self._notify_error_once(f"{exc.__name__}: {val}")

    def _report_exception(self, context: str) -> None:
        log_error(f"{context}\n{traceback.format_exc()}")
        etype, val = sys.exc_info()[:2]
        self._notify_error_once(f"{context} — {getattr(etype, '__name__', 'Error')}: {val}")

    def _notify_error_once(self, summary: str) -> None:
        key = summary[:160]
        if key in self._reported_errors or self._quitting:
            return
        self._reported_errors.add(key)
        try:
            messagebox.showerror(
                "WalkGuard — Something went wrong",
                f"{summary}\n\nWalkGuard will keep running. Details were saved to:\n{_log_path()}",
            )
        except Exception:
            pass

    # -------------------------------------------------------------------------
    # Windows 11 System Tray & Native Notifications
    # -------------------------------------------------------------------------

    def _start_system_tray(self) -> None:
        if pystray is None or Image is None:
            return
        try:
            def _action(fn: Callable[[], None]) -> Callable[[Any, Any], None]:
                return lambda _icon, _item: self._post(fn)

            menu = pystray.Menu(
                pystray.MenuItem("Open WalkGuard", _action(self._restore_from_tray), default=True),
                pystray.MenuItem(
                    lambda _item: f"Walk Now ({self.settings.walk_label()} monitor)",
                    _action(self._on_manual_walk_now),
                    enabled=lambda _item: self.engine.state not in (STATE_WALK_MONITORING, STATE_AWAITING_RETURN),
                ),
                pystray.MenuItem(
                    lambda _item: "Resume Timer" if self.engine.paused else "Pause Timer",
                    _action(self._on_toggle_pause),
                    enabled=lambda _item: self.engine.can_pause(),
                ),
                pystray.MenuItem("Mini Timer Pill", _action(self._open_mini_mode)),
                pystray.MenuItem(
                    "Preview Reminder",
                    _action(self._on_test_prompt),
                    enabled=lambda _item: self.engine.state in TIMER_STATES,
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(
                    lambda _item: (
                        f"Update to {self.updater.release.version}…" if self.updater.release
                        else "Check for Updates"
                    ),
                    _action(self._on_tray_update),
                    enabled=lambda _item: not self.updater.busy,
                ),
                pystray.MenuItem("Quit WalkGuard", _action(self._quit_completely)),
            )
            self._tray_icon = pystray.Icon(
                APP_NAME, make_badge_pil_image(PALETTE["accent"], 64), "WalkGuard", menu
            )
            self._tray_last_color = PALETTE["accent"]
            threading.Thread(target=self._tray_icon.run, name="WalkGuardTray", daemon=True).start()
        except Exception:
            log_error(f"System tray unavailable\n{traceback.format_exc()}")
            self._tray_icon = None

    def _send_win11_notification(self, title: str, message: str) -> None:
        """Send a native Windows 11 notification via the system tray icon."""
        if self._tray_icon is None:
            return
        try:
            # Windows rejects anything longer than its fixed-size buffers.
            self._tray_icon.notify(message[:250], title[:60])
        except Exception:
            pass

    def _update_tray_status(self, tooltip: str, ring_color: str) -> None:
        if self._tray_icon is None:
            return
        try:
            tooltip = tooltip[:120]
            if tooltip != self._tray_last_title:
                self._tray_icon.title = tooltip
                self._tray_last_title = tooltip
            if ring_color != self._tray_last_color:
                img = make_badge_pil_image(ring_color, 64)
                if img is not None:
                    self._tray_icon.icon = img
                    self._tray_last_color = ring_color
            menu_key = (self.engine.state, self.engine.paused, self.settings.walk_label(),
                        self.updater.state, self.updater.release)
            if menu_key != self._tray_last_menu_key:
                self._tray_last_menu_key = menu_key
                self._tray_icon.update_menu()
        except Exception:
            pass

    def _hide_to_tray(self, notify_first_time: bool = True) -> None:
        if self._tray_icon is None:
            self.root.iconify()
            return
        self.root.withdraw()
        if notify_first_time and not self._tray_notified_bg:
            self._tray_notified_bg = True
            self._send_win11_notification(
                "WalkGuard is running in the background",
                "Your walk timer keeps running in the system tray. Right-click the tray icon to quit.",
            )

    def _restore_from_tray(self) -> None:
        if self._mini_window is not None:
            try:
                if self._mini_window.winfo_exists():
                    self._mini_window.destroy()
            except Exception:
                pass
            self._mini_window = None
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        # Briefly go topmost so Windows actually brings us in front of the active app.
        self.root.attributes("-topmost", True)
        self.root.after(200, lambda: self.root.attributes("-topmost", False))
        self.root.focus_force()
        self._refresh_all_views()

    def _on_window_unmap(self, event: Any) -> None:
        if (
            event.widget is self.root
            and self.settings.minimize_to_tray
            and self._tray_icon is not None
            and not self._quitting
        ):
            def _maybe_hide() -> None:
                if not self._quitting and self.root.state() == "iconic":
                    self._hide_to_tray(notify_first_time=True)
            self.root.after(10, _maybe_hide)

    def _on_window_close_request(self) -> None:
        if self.settings.minimize_to_tray and self._tray_icon is not None:
            self._hide_to_tray(notify_first_time=True)
        else:
            self._quit_completely()

    def _quit_completely(self) -> None:
        if self._quitting:
            return
        if self.engine.is_walk_in_progress():
            if not messagebox.askyesno(
                "Quit WalkGuard?",
                "A walk is being monitored right now. If you quit, it can't be verified — WalkGuard will "
                "pick it up (or ask you about it) next time it starts.\n\nQuit anyway?",
                icon="warning",
            ):
                return
        self._shut_down()

    def _shut_down(self) -> None:
        self._quitting = True
        self.engine.autosave(force=True)
        self._close_active_popup()
        if self._show_listener_stop is not None:
            self._show_listener_stop.set()
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None
        try:
            self.root.destroy()
        except Exception:
            pass

    # -------------------------------------------------------------------------
    # Layout & Styling
    # -------------------------------------------------------------------------

    def _configure_ttk_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "Dark.Treeview",
            background=PALETTE["surface"],
            foreground=PALETTE["text"],
            fieldbackground=PALETTE["surface"],
            borderwidth=0,
            bordercolor=PALETTE["surface"],
            lightcolor=PALETTE["surface"],
            darkcolor=PALETTE["surface"],
            rowheight=self.px(28),
            font=("Segoe UI", 9),
        )
        style.configure(
            "Dark.Treeview.Heading",
            background=PALETTE["surface_alt"],
            foreground=PALETTE["muted"],
            borderwidth=0,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "Dark.Treeview.Heading",
            background=[("active", PALETTE["border"])],
            foreground=[("active", PALETTE["text"])],
        )
        # clam draws a bright focus frame around a focused Treeview; keep it dark.
        style.layout("Dark.Treeview", [("Dark.Treeview.treearea", {"sticky": "nswe"})])
        style.map(
            "Dark.Treeview",
            background=[("selected", PALETTE["border"])],
            foreground=[("selected", PALETTE["text"])],
        )
        style.configure(
            "Dark.Vertical.TScrollbar",
            background=PALETTE["surface_alt"],
            troughcolor=PALETTE["surface"],
            bordercolor=PALETTE["surface"],
            lightcolor=PALETTE["surface_alt"],
            darkcolor=PALETTE["surface_alt"],
            arrowcolor=PALETTE["muted"],
            gripcount=0,
        )
        style.map("Dark.Vertical.TScrollbar", background=[("active", PALETTE["border"])])

    def _card(self, parent: tk.Misc) -> tk.Frame:
        return tk.Frame(
            parent,
            bg=PALETTE["surface"],
            highlightbackground=PALETTE["border"],
            highlightcolor=PALETTE["border"],  # frames use this when a child has focus
            highlightthickness=1,
        )

    def _section_label(self, parent: tk.Misc, text: str) -> tk.Label:
        return tk.Label(parent, text=text, bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 8, "bold"))

    def _build_layout(self) -> None:
        header = tk.Frame(self.root, bg=PALETTE["surface"], height=self.px(58))
        header.pack(fill="x")
        header.pack_propagate(False)

        left_h = tk.Frame(header, bg=PALETTE["surface"])
        left_h.pack(side="left", padx=20)
        tk.Label(
            left_h,
            text="WalkGuard",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=("Segoe UI", 14, "bold"),
        ).pack(side="left")

        self.header_status_pill = tk.Label(
            left_h,
            text="WORKING",
            bg=PALETTE["accent"],
            fg=DARK_TEXT,
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=3,
        )
        self.header_status_pill.pack(side="left", padx=12)

        self.demo_badge = tk.Label(
            left_h,
            text="DEMO MODE (FAST TIMERS)",
            bg=PALETTE["amber"],
            fg=DARK_TEXT,
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=3,
        )
        self._demo_badge_visible = False

        right_h = tk.Frame(header, bg=PALETTE["surface"])
        right_h.pack(side="right", padx=16)

        self.hide_tray_btn = make_flat_button(
            right_h, "Hide to Tray", PALETTE["surface_alt"], PALETTE["text"],
            lambda: self._hide_to_tray(notify_first_time=True), padx=12, pady=6,
        )
        if pystray is not None and Image is not None:
            self.hide_tray_btn.pack(side="right", padx=4)

        make_flat_button(
            right_h, "Mini Pill", PALETTE["surface_alt"], PALETTE["text"],
            self._open_mini_mode, padx=12, pady=6,
        ).pack(side="right", padx=4)

        # Appears only when a new version is out.
        self.header_update_btn = make_flat_button(
            right_h, "", PALETTE["green"], DARK_TEXT, self._show_update_card, padx=12, pady=6,
        )

        nav = tk.Frame(self.root, bg=PALETTE["bg"])
        nav.pack(fill="x", padx=20, pady=(12, 6))

        self.nav_buttons: Dict[str, tk.Button] = {}
        for idx, (key, label) in enumerate([
            ("timer", "Timer & Monitor"),
            ("heatmap", "Daily Heatmap"),
            ("analytics", "Honesty Analytics"),
            ("history", "History"),
            ("settings", "Settings"),
        ], start=1):
            btn = make_flat_button(
                nav, label, PALETTE["surface"], PALETTE["muted"],
                lambda k=key: self._switch_tab(k), padx=16, pady=8, font=("Segoe UI", 10, "bold"),
            )
            btn.pack(side="left", padx=(0, 8))
            self.nav_buttons[key] = btn
        tk.Label(
            nav, text="Ctrl+1–5 to switch tabs", bg=PALETTE["bg"],
            fg=_mix_hex(PALETTE["muted"], PALETTE["bg"], 0.35), font=("Segoe UI", 8)
        ).pack(side="right")

        self.content_area = tk.Frame(self.root, bg=PALETTE["bg"])
        self.content_area.pack(fill="both", expand=True, padx=20, pady=(6, 18))

        self.pages: Dict[str, tk.Frame] = {
            "timer": tk.Frame(self.content_area, bg=PALETTE["bg"]),
            "heatmap": tk.Frame(self.content_area, bg=PALETTE["bg"]),
            "analytics": tk.Frame(self.content_area, bg=PALETTE["bg"]),
            "history": tk.Frame(self.content_area, bg=PALETTE["bg"]),
            "settings": tk.Frame(self.content_area, bg=PALETTE["bg"]),
        }

        self._build_timer_page(self.pages["timer"])
        self._build_heatmap_page(self.pages["heatmap"])
        self._build_analytics_page(self.pages["analytics"])
        self._build_history_page(self.pages["history"])
        self._build_settings_page(self.pages["settings"])
        self._switch_tab("timer")

    def _switch_tab(self, key: str) -> None:
        self._current_tab = key
        for k, frame in self.pages.items():
            if k == key:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()
        for k, btn in self.nav_buttons.items():
            _style_button(
                btn,
                PALETTE["surface_alt"] if k == key else PALETTE["surface"],
                PALETTE["text"] if k == key else PALETTE["muted"],
            )
        if key == "heatmap":
            self._render_heatmap()
        elif key == "analytics":
            self._refresh_analytics()
        elif key == "history":
            self._refresh_history_table()
        elif key == "settings":
            self._refresh_startup_btn()

    def _make_tree(
        self, parent: tk.Misc, columns: List[Tuple[str, str, int]], padx: int
    ) -> ttk.Treeview:
        wrap = tk.Frame(parent, bg=PALETTE["surface"])
        wrap.pack(fill="both", expand=True, padx=padx, pady=(0, 14))
        tree = ttk.Treeview(
            wrap, columns=[c[0] for c in columns], show="headings", style="Dark.Treeview"
        )
        for col, title, width in columns:
            tree.heading(col, text=title, anchor="w")
            is_notes = col == "notes"
            tree.column(
                col, width=self.px(width), minwidth=self.px(min(width, 60)),
                anchor="w", stretch=is_notes,
            )
        sb = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview, style="Dark.Vertical.TScrollbar")
        tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        tree.tag_configure("empty", foreground=PALETTE["muted"])
        tree.tag_configure("bad", foreground="#FCA5A5")
        tree.tag_configure("good", foreground="#86EFAC")
        tree.tag_configure("info", foreground="#93C5FD")
        return tree

    @staticmethod
    def _outcome_tag(outcome: str) -> Tuple[str, ...]:
        if outcome in (OUTCOME_HONEST_WALK, OUTCOME_SELF_REPORTED_WALK):
            return ("good",)
        if outcome in (OUTCOME_BROKEN_PROMISE, OUTCOME_SNOOZE_DECLINED):
            return ("bad",)
        if outcome == OUTCOME_AWAY_BREAK:
            return ("info",)
        return ()

    def _build_timer_page(self, parent: tk.Frame) -> None:
        top_row = tk.Frame(parent, bg=PALETTE["bg"])
        top_row.pack(fill="both", expand=True)

        timer_card = self._card(top_row)
        timer_card.pack(side="left", fill="both", expand=True, padx=(0, 12))

        # Centre the ring + controls vertically; the banner sits underneath.
        center = tk.Frame(timer_card, bg=PALETTE["surface"])
        center.pack(fill="both", expand=True)
        center_inner = tk.Frame(center, bg=PALETTE["surface"])
        center_inner.place(relx=0.5, rely=0.5, anchor="center")
        center.configure(height=self._ring_size + self.px(130))
        center.bind("<Configure>", self._on_timer_area_resize)

        rs = self._ring_size
        self.ring_canvas = tk.Canvas(
            center_inner, width=rs, height=rs, bg=PALETTE["surface"], highlightthickness=0
        )
        self.ring_canvas.pack(pady=(0, 6))

        self.phase_subtitle = tk.Label(
            center_inner,
            text="",
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 10),
        )
        self.phase_subtitle.pack(pady=(0, 12))

        btn_row = tk.Frame(center_inner, bg=PALETTE["surface"])
        btn_row.pack(pady=(0, 4))

        self.pause_btn = make_flat_button(
            btn_row, "Pause", PALETTE["surface_alt"], PALETTE["text"], self._on_toggle_pause
        )
        self.pause_btn.pack(side="left", padx=5)

        self.reset_btn = make_flat_button(
            btn_row, "Reset Timer", PALETTE["surface_alt"], PALETTE["text"], self._on_reset_work
        )
        self.reset_btn.pack(side="left", padx=5)

        self.walk_now_btn = make_flat_button(
            btn_row, "Walk Now", PALETTE["green"], DARK_TEXT, self._on_primary_action
        )
        self.walk_now_btn.pack(side="left", padx=5)

        self.test_prompt_btn = make_flat_button(
            btn_row, "Preview Reminder", PALETTE["surface_alt"], PALETTE["text"], self._on_test_prompt
        )
        self.test_prompt_btn.pack(side="left", padx=5)
        self._btn_state_key: Tuple[Any, ...] = ()

        self.banner_frame = tk.Frame(timer_card, bg=PALETTE["surface_alt"])
        self.banner_close_btn = make_flat_button(
            self.banner_frame, "✕", PALETTE["surface_alt"], PALETTE["muted"], self._hide_banner, padx=8, pady=2
        )
        self.banner_close_btn.pack(side="right", padx=(0, 6), pady=6)
        self.banner_action_btn = make_flat_button(
            self.banner_frame, "I'm Back", PALETTE["green"], DARK_TEXT, self._on_banner_action, padx=10, pady=4
        )
        self.banner_action_btn.pack(side="right", padx=6, pady=6)
        self.banner_label = tk.Label(
            self.banner_frame,
            text="",
            bg=PALETTE["surface_alt"],
            fg=PALETTE["green"],
            font=("Segoe UI", 9, "bold"),
            justify="left",
            anchor="w",
        )
        self.banner_label.pack(side="left", fill="x", expand=True, padx=12, pady=8)
        self.banner_label.bind(
            "<Configure>", lambda e: self.banner_label.configure(wraplength=max(100, e.width - 4))
        )
        self._banner_mode: str = ""

        side_col = tk.Frame(top_row, bg=PALETTE["bg"], width=self.px(320))
        side_col.pack(side="right", fill="y")
        side_col.pack_propagate(False)

        mon_card = self._card(side_col)
        mon_card.pack(fill="x", pady=(0, 12))

        self._section_label(mon_card, "HONESTY MONITOR").pack(anchor="w", padx=16, pady=(14, 6))

        self.monitor_status_lbl = tk.Label(
            mon_card,
            text="",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=("Segoe UI", 9),
            wraplength=self.px(280),
            justify="left",
        )
        self.monitor_status_lbl.pack(anchor="w", padx=16, pady=(0, 10))

        self.idle_live_lbl = tk.Label(
            mon_card,
            text="",
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 9),
        )
        self.idle_live_lbl.pack(anchor="w", padx=16, pady=(0, 12))

        self.cheat_bar_canvas = tk.Canvas(
            mon_card, height=self.px(10), bg=PALETTE["surface_alt"], highlightthickness=0
        )
        today_card = self._card(side_col)
        today_card.pack(fill="both", expand=True)

        self._section_label(today_card, "TODAY AT A GLANCE").pack(anchor="w", padx=16, pady=(14, 10))

        self.today_stat_labels: Dict[str, tk.Label] = {}
        for key, label, color in [
            ("honest", "Walks", PALETTE["green"]),
            ("minutes", "Walk Minutes", PALETTE["accent"]),
            ("breaks", "Breaks Away from Desk", "#93C5FD"),
            ("broken", "Said 'Now', Didn't", PALETTE["red"]),
            ("snoozes", "Snoozed", PALETTE["amber"]),
            ("snooze_no", "Snoozed → Said No", PALETTE["red"]),
            ("streak", "Current Streak", PALETTE["purple"]),
        ]:
            row = tk.Frame(today_card, bg=PALETTE["surface"])
            row.pack(fill="x", padx=16, pady=5)
            tk.Label(row, text=label, bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 9)).pack(side="left")
            val_lbl = tk.Label(row, text="0", bg=PALETTE["surface"], fg=color, font=("Segoe UI", 11, "bold"))
            val_lbl.pack(side="right")
            self.today_stat_labels[key] = val_lbl

    def _on_timer_area_resize(self, event: Any) -> None:
        """Grow / shrink the ring with the window."""
        room = min(event.width - self.px(24), event.height - self.px(130))
        size = max(self.px(180), min(self.px(440), room))
        if abs(size - self._ring_size) >= 6:
            self._ring_size = size
            self.ring_canvas.configure(width=size, height=size)
            self._render_timer_ring()

    # -------------------------------------------------------------------------
    # Page 2: Daily Heatmap
    # -------------------------------------------------------------------------

    HEATMAP_HINT = "Hover a square to see that day's numbers. Click it to list its sessions below."

    def _build_heatmap_page(self, parent: tk.Frame) -> None:
        card = self._card(parent)
        card.pack(fill="x", pady=(0, 12))

        top = tk.Frame(card, bg=PALETTE["surface"])
        top.pack(fill="x", padx=20, pady=(16, 6))
        tk.Label(
            top,
            text="Daily Walk Heatmap (Last 26 Weeks)",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=("Segoe UI", 12, "bold"),
        ).pack(side="left")

        self.heatmap_streak_lbl = tk.Label(
            top, text="", bg=PALETTE["surface"], fg=PALETTE["green"], font=("Segoe UI", 10, "bold")
        )
        self.heatmap_streak_lbl.pack(side="right")

        self.heatmap_canvas = tk.Canvas(
            card, height=self.px(210), bg=PALETTE["surface"], highlightthickness=0, cursor="hand2"
        )
        self.heatmap_canvas.pack(fill="x", padx=20, pady=(6, 4))
        self.heatmap_canvas.bind("<Configure>", self._on_heatmap_resize)
        self.heatmap_canvas.bind("<Leave>", lambda _e: self.heatmap_tooltip_lbl.configure(
            text=self.HEATMAP_HINT, fg=PALETTE["muted"]))
        self._heatmap_size = (0, 0)
        parent.bind("<Configure>", lambda _e: self._on_heatmap_resize(
            types.SimpleNamespace(width=self.heatmap_canvas.winfo_width())))

        self.heatmap_tooltip_lbl = tk.Label(
            card,
            text=self.HEATMAP_HINT,
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 9),
            anchor="w",
        )
        self.heatmap_tooltip_lbl.pack(fill="x", padx=20, pady=(4, 14))

        detail_card = self._card(parent)
        detail_card.pack(fill="both", expand=True)

        d_top = tk.Frame(detail_card, bg=PALETTE["surface"])
        d_top.pack(fill="x", padx=20, pady=(14, 8))
        self.heatmap_day_title = tk.Label(
            d_top, text="", bg=PALETTE["surface"], fg=PALETTE["text"], font=("Segoe UI", 11, "bold")
        )
        self.heatmap_day_title.pack(side="left")
        self.heatmap_today_btn = make_flat_button(
            d_top, "Back to Today", PALETTE["surface_alt"], PALETTE["text"],
            self._on_heatmap_today, padx=10, pady=4,
        )

        self.day_tree = self._make_tree(
            detail_card,
            [
                ("time", "Time", 70),
                ("outcome", "Outcome", 190),
                ("away", "Away", 80),
                ("active", "Laptop Active", 100),
                ("notes", "Details", 360),
            ],
            padx=20,
        )

    def _on_heatmap_resize(self, event: Any) -> None:
        size = (event.width, self.pages["heatmap"].winfo_height())
        if abs(size[0] - self._heatmap_size[0]) < 4 and abs(size[1] - self._heatmap_size[1]) < 4:
            return
        self._heatmap_size = size
        if self._heatmap_after_id is not None:
            self.root.after_cancel(self._heatmap_after_id)
        self._heatmap_after_id = self.root.after(80, self._render_heatmap_if_visible)

    def _render_heatmap_if_visible(self) -> None:
        self._heatmap_after_id = None
        if self._current_tab == "heatmap":
            self._render_heatmap()

    def _render_heatmap(self) -> None:
        c = self.heatmap_canvas
        c.delete("all")

        today = dt.date.today()
        days_since_monday = today.weekday()
        start_date = today - dt.timedelta(days=25 * 7 + days_since_monday)
        total_days = (today - start_date).days + 1
        n_cols = (total_days + 6) // 7
        data = self.db.get_daily_heatmap_data(days=total_days + 2, end_date=today)
        summary = self.db.get_analytics_summary(today=today)

        self.heatmap_streak_lbl.configure(
            text=f"Streak: {summary['current_streak']}d   •   Best: {summary['best_streak']}d"
        )

        left_pad, top_pad = self.px(44), self.px(26)
        avail_w = max(self.px(300), (c.winfo_width() or self.px(700)) - left_pad - self.px(8))
        # Fill the width, but always leave room for a few rows of the day list below.
        page_h = self.pages["heatmap"].winfo_height()
        max_by_height = (page_h - self.px(355)) // 7 if page_h > 1 else self.px(26)
        pitch = max(self.px(14), min(self.px(38), avail_w // n_cols, max_by_height))
        cell_size = max(6, int(pitch * 0.82))
        legend_y = top_pad + 7 * pitch + self.px(14)
        wanted_h = legend_y + self.px(18)
        if abs(int(c.cget("height")) - wanted_h) > 2:
            c.configure(height=wanted_h)

        for idx, name in [(0, "Mon"), (2, "Wed"), (4, "Fri"), (6, "Sun")]:
            y = top_pad + idx * pitch + cell_size // 2
            c.create_text(left_pad - self.px(10), y, text=name, fill=PALETTE["muted"], font=("Segoe UI", 8), anchor="e")

        empty_stats = {
            "honest_walks": 0, "self_reported_walks": 0, "broken_promises": 0, "snoozes": 0,
            "snooze_declined": 0, "skipped": 0, "away_breaks": 0, "away_seconds": 0,
        }
        selected = self._selected_heatmap_date or today.isoformat()
        last_month = None
        for i in range(total_days):
            day = start_date + dt.timedelta(days=i)
            col, row = i // 7, i % 7
            x1 = left_pad + col * pitch
            y1 = top_pad + row * pitch
            x2, y2 = x1 + cell_size, y1 + cell_size

            if row == 0 and day.month != last_month:
                last_month = day.month
                c.create_text(x1, self.px(10), text=day.strftime("%b"), fill=PALETTE["muted"], font=("Segoe UI", 8), anchor="w")

            d_str = day.isoformat()
            stats = data.get(d_str, empty_stats)
            walks = stats["honest_walks"] + stats["self_reported_walks"]
            fill = (
                PALETTE["heat_0"] if walks == 0 else
                PALETTE["heat_1"] if walks <= 2 else
                PALETTE["heat_2"] if walks <= 4 else
                PALETTE["heat_3"] if walks <= 6 else
                PALETTE["heat_4"]
            )
            if d_str == selected:
                outline, width = PALETTE["text"], 2
            elif d_str == today.isoformat():
                outline, width = PALETTE["accent"], 1
            else:
                outline, width = PALETTE["surface"], 1
            tag = f"day_{d_str}"
            c.create_rectangle(x1, y1, x2, y2, fill=fill, outline=outline, width=width, tags=(tag,))
            if stats["broken_promises"] > 0:
                dot = max(3, self.px(4))
                c.create_oval(x2 - dot - 2, y1 + 2, x2 - 2, y1 + 2 + dot, fill=PALETTE["red"], outline="", tags=(tag,))

            # Bind on the tag so hovering/clicking the red dot works too.
            c.tag_bind(tag, "<Enter>", lambda _e, ds=d_str, st=stats: self._on_heatmap_hover(ds, st))
            c.tag_bind(tag, "<Button-1>", lambda _e, ds=d_str: self._on_heatmap_click(ds))

        lx = left_pad
        ly = legend_y
        sq = self.px(12)
        t = c.create_text(lx, ly + sq // 2, text="Less", fill=PALETTE["muted"], font=("Segoe UI", 8), anchor="w")
        x = c.bbox(t)[2] + self.px(6)
        for col_hex in [PALETTE["heat_0"], PALETTE["heat_1"], PALETTE["heat_2"], PALETTE["heat_3"], PALETTE["heat_4"]]:
            c.create_rectangle(x, ly, x + sq, ly + sq, fill=col_hex, outline="")
            x += sq + self.px(4)
        t = c.create_text(x + self.px(2), ly + sq // 2, text="More", fill=PALETTE["muted"], font=("Segoe UI", 8), anchor="w")
        x = c.bbox(t)[2] + self.px(24)
        c.create_oval(x, ly + sq // 2 - 3, x + 6, ly + sq // 2 + 3, fill=PALETTE["red"], outline="")
        c.create_text(x + self.px(10), ly + sq // 2, text="had a broken promise", fill=PALETTE["muted"], font=("Segoe UI", 8), anchor="w")

        self._load_day_sessions(selected)

    def _on_heatmap_hover(self, date_str: str, stats: Dict[str, int]) -> None:
        walks = stats["honest_walks"] + stats["self_reported_walks"]
        mins = int(round(stats["away_seconds"] / 60.0))
        self.heatmap_tooltip_lbl.configure(
            text=(
                f"{friendly_date(date_str)}   •   Walks: {walks} ({mins} min)   •   "
                f"Said 'Now', Didn't: {stats['broken_promises']}   •   "
                f"Snoozed: {stats['snoozes']}   •   Snoozed → No: {stats['snooze_declined']}   •   "
                f"Breaks: {stats.get('away_breaks', 0)}"
            ),
            fg=PALETTE["text"],
        )

    def _on_heatmap_click(self, date_str: str) -> None:
        self._selected_heatmap_date = date_str
        self._render_heatmap()

    def _on_heatmap_today(self) -> None:
        self._selected_heatmap_date = None
        self._render_heatmap()

    def _load_day_sessions(self, date_str: str) -> None:
        is_today = date_str == dt.date.today().isoformat()
        self.heatmap_day_title.configure(text=f"Sessions on {friendly_date(date_str)}")
        if is_today:
            self.heatmap_today_btn.pack_forget()
        else:
            self.heatmap_today_btn.pack(side="right")
        children = self.day_tree.get_children()
        if children:
            self.day_tree.delete(*children)
        events = self.db.get_recent_events(limit=500, date_filter=date_str)
        if not events:
            self.day_tree.insert(
                "", "end", values=("", "No activity recorded", "", "", ""), tags=("empty",)
            )
            return
        for ev in events:
            t = ev["created_at"].split("T")[-1][:5]
            self.day_tree.insert(
                "",
                "end",
                values=(
                    t,
                    self._pretty_outcome(ev["outcome"]),
                    fmt_away(ev["away_seconds"]) if ev["away_seconds"] else "—",
                    f"{ev['active_seconds']}s" if ev["active_seconds"] else "—",
                    ev["notes"],
                ),
                tags=self._outcome_tag(ev["outcome"]),
            )

    # -------------------------------------------------------------------------
    # Page 3: Honesty Analytics Dashboard
    # -------------------------------------------------------------------------

    def _build_analytics_page(self, parent: tk.Frame) -> None:
        kpi_row = tk.Frame(parent, bg=PALETTE["bg"])
        kpi_row.pack(fill="x", pady=(0, 12))

        self.kpi_values: Dict[str, Tuple[tk.Label, tk.Label]] = {}
        for idx, (key, title, color) in enumerate([
            ("honest", "VERIFIED WALKS", PALETTE["green"]),
            ("honesty_rate", "HONESTY RATE", PALETTE["accent"]),
            ("broken", "SAID 'NOW', DIDN'T", PALETTE["red"]),
            ("snoozes", "SNOOZES", PALETTE["amber"]),
        ]):
            card = self._card(kpi_row)
            kpi_row.columnconfigure(idx, weight=1, uniform="kpi")
            card.grid(row=0, column=idx, sticky="nsew", padx=(0 if idx == 0 else 8, 0))
            tk.Label(card, text=title, bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=14, pady=(12, 4))
            val = tk.Label(card, text="0", bg=PALETTE["surface"], fg=color, font=("Segoe UI", 22, "bold"))
            val.pack(anchor="w", padx=14)
            sub = tk.Label(card, text="", bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 8), justify="left", anchor="w")
            sub.pack(anchor="w", fill="x", padx=14, pady=(2, 12))
            sub.bind("<Configure>", lambda e, lbl=sub: lbl.configure(wraplength=max(60, e.width)))
            self.kpi_values[key] = (val, sub)

        # Packed from the bottom first, so a short window shrinks the chart, not this text.
        insight_card = self._card(parent)
        insight_card.pack(side="bottom", fill="x")

        chart_card = self._card(parent)
        chart_card.pack(fill="both", expand=True, pady=(0, 12))

        c_top = tk.Frame(chart_card, bg=PALETTE["surface"])
        c_top.pack(fill="x", padx=18, pady=(14, 4))
        tk.Label(
            c_top,
            text="Last 14 Days — Walks vs. Broken Promises vs. Snoozed/Declined",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left")

        self.bar_canvas = tk.Canvas(chart_card, height=self.px(150), bg=PALETTE["surface"], highlightthickness=0)
        self.bar_canvas.pack(fill="both", expand=True, padx=18, pady=(4, 10))
        self.bar_canvas.bind("<Configure>", self._on_chart_resize)

        self.insight_lbl = tk.Label(
            insight_card, text="", bg=PALETTE["surface"], fg=PALETTE["text"], font=("Segoe UI", 9),
            justify="left", anchor="w",
        )
        self.insight_lbl.pack(anchor="w", fill="x", padx=18, pady=12)
        self.insight_lbl.bind("<Configure>", lambda e: self.insight_lbl.configure(wraplength=max(200, e.width - 4)))

    def _refresh_analytics(self) -> None:
        s = self.db.get_analytics_summary()
        self.kpi_values["honest"][0].configure(text=str(s["honest_walks"]))
        self.kpi_values["honest"][1].configure(
            text=f"{s['total_walk_minutes']:.0f} total min  •  +{s['self_reported_walks']} self-reported"
        )
        if s["commitments"] > 0:
            self.kpi_values["honesty_rate"][0].configure(text=f"{s['honesty_rate']:.0f}%")
            self.kpi_values["honesty_rate"][1].configure(
                text=f"Kept {s['honest_walks']} of {plural(s['commitments'], 'promise')}"
            )
        else:
            self.kpi_values["honesty_rate"][0].configure(text="—")
            self.kpi_values["honesty_rate"][1].configure(text="No promised walks yet")
        self.kpi_values["broken"][0].configure(text=str(s["broken_promises"]))
        self.kpi_values["broken"][1].configure(
            text=(
                "No broken promises yet!" if s["broken_promises"] == 0 else
                f"Avg time before caving: {s['avg_cave_minutes']:.1f} min" if s["avg_cave_minutes"] > 0 else
                "Self-corrected after the walk"
            )
        )
        self.kpi_values["snoozes"][0].configure(text=str(s["snoozes"]))
        self.kpi_values["snoozes"][1].configure(
            text=f"Walked after: {s['snooze_then_walked']}  •  Said No: {s['snooze_declined']}"
        )
        if s["snoozes"] == 0 and s["skipped"] == 0:
            insight = "You haven't snoozed or skipped a walk yet. Nice."
        else:
            insight = (
                f"You asked for more time {plural(s['snoozes'], 'time')}: "
                f"walked after {s['snooze_then_walked']}, said No to {s['snooze_declined']}, "
                f"and broke {plural(s['snooze_then_broken'], 'promise')}. "
                f"Skipped outright: {s['skipped']}."
            )
        extra: List[str] = []
        goal = self.settings.daily_goal
        today = dt.date.today()
        week = self.db.get_period_summary(today - dt.timedelta(days=6), today, goal)
        if goal > 0:
            extra.append(f"Daily goal ({plural(goal, 'walk')}) met on {week['goal_days']} of the last 7 days.")
        if s["away_breaks"]:
            extra.append(f"Breaks away from the desk (not counted as walks): {s['away_breaks']}.")
        monday = today - dt.timedelta(days=today.weekday())
        last = self.db.get_period_summary(monday - dt.timedelta(days=7), monday - dt.timedelta(days=1), goal)
        if last["active_days"]:
            extra.append("Last week: " + self._week_summary_text(last, goal) + ".")
        self.insight_lbl.configure(text=insight + ("\n" + "  ".join(extra) if extra else ""))
        self._last_chart_rows = s["chart_14"]
        self._draw_14day_chart(self._last_chart_rows)

    def _on_chart_resize(self, _event: Any) -> None:
        if self._chart_after_id is not None:
            self.root.after_cancel(self._chart_after_id)
        self._chart_after_id = self.root.after(60, self._redraw_chart_after_resize)

    def _redraw_chart_after_resize(self) -> None:
        self._chart_after_id = None
        if self._last_chart_rows:
            self._draw_14day_chart(self._last_chart_rows)

    def _draw_14day_chart(self, rows: List[Dict[str, Any]]) -> None:
        c = self.bar_canvas
        c.delete("all")
        if not rows:
            return
        w = max(self.px(400), c.winfo_width())
        h = max(self.px(140), c.winfo_height())

        pad_l, pad_r, pad_t, pad_b = self.px(36), self.px(20), self.px(22), self.px(46)
        plot_w = w - pad_l - pad_r
        plot_h = h - pad_t - pad_b
        raw_max = max([0] + [max(r["honest"], r["broken"], r["snooze_no"]) for r in rows])
        # Round the axis up to a multiple of 3 so all 4 gridline labels are whole, distinct numbers.
        max_val = max(3, int(math.ceil(raw_max / 3.0)) * 3)

        for step in range(4):
            y = pad_t + plot_h * (step / 3.0)
            val = int(round(max_val * (1 - step / 3.0)))
            c.create_line(pad_l, y, w - pad_r, y, fill=PALETTE["border"], dash=(2, 4))
            c.create_text(pad_l - self.px(8), y, text=str(val), fill=PALETTE["muted"], font=("Segoe UI", 8), anchor="e")

        group_w = plot_w / len(rows)
        bar_w = max(self.px(4), min(self.px(14), (group_w - self.px(10)) / 3))
        today_key = dt.date.today().isoformat()

        for idx, r in enumerate(rows):
            gx = pad_l + idx * group_w + group_w / 2
            vals = [(r["honest"], PALETTE["green"]), (r["broken"], PALETTE["red"]), (r["snooze_no"], PALETTE["amber"])]
            start_x = gx - (bar_w * 3 + 4) / 2
            for b_idx, (v, color) in enumerate(vals):
                if v > 0:
                    bh = (v / max_val) * plot_h
                    x1 = start_x + b_idx * (bar_w + 2)
                    c.create_rectangle(x1, pad_t + plot_h - bh, x1 + bar_w, pad_t + plot_h, fill=color, outline="")
            is_today = r["date"] == today_key
            c.create_text(
                gx, pad_t + plot_h + self.px(14),
                text="Today" if is_today else (r["label"] if idx % 2 == 0 else r["short"]),
                fill=PALETTE["text"] if is_today else PALETTE["muted"],
                font=("Segoe UI", 8, "bold") if is_today else ("Segoe UI", 8),
            )

        ly, lx = h - self.px(10), pad_l
        for color, text in [
            (PALETTE["green"], "Walks"),
            (PALETTE["red"], "Said 'Now', Didn't"),
            (PALETTE["amber"], "Snoozed → No / Skipped"),
        ]:
            sq = self.px(5)
            c.create_rectangle(lx, ly - sq, lx + 2 * sq, ly + sq, fill=color, outline="")
            t = c.create_text(lx + self.px(15), ly, text=text, fill=PALETTE["muted"], font=("Segoe UI", 8), anchor="w")
            lx = c.bbox(t)[2] + self.px(22)

    # -------------------------------------------------------------------------
    # Pages 4 & 5: History, Settings
    # -------------------------------------------------------------------------

    SETTING_FIELDS = [
        ("work_minutes", "Work Interval (min)"),
        ("walk_minutes", "Walk Duration (min)"),
        ("snooze_minutes", "Snooze 'Later' (min)"),
        ("daily_goal", "Daily Walk Goal (0 = off)"),
        ("grace_seconds", "Start Grace (sec)"),
        ("cheat_threshold_seconds", "Allowed Activity (sec)"),
        ("renag_minutes", "Re-remind Every (min, 0 = off)"),
    ]
    BOOL_FIELDS = (
        "sound_enabled", "always_on_top_popups", "minimize_to_tray", "demo_mode",
        "hold_during_calls", "log_away_breaks", "working_hours_enabled", "weekdays_only",
        "auto_update_check",
    )

    def _build_history_page(self, parent: tk.Frame) -> None:
        hist_card = self._card(parent)
        hist_card.pack(fill="both", expand=True)

        h_top = tk.Frame(hist_card, bg=PALETTE["surface"])
        h_top.pack(fill="x", padx=18, pady=(12, 6))
        self._section_label(h_top, "ALL TRACKED EVENTS").pack(side="left")
        make_flat_button(
            h_top, "Export CSV", PALETTE["accent"], DARK_TEXT, self._on_export_csv, padx=12, pady=4
        ).pack(side="right")
        self.history_count_lbl = tk.Label(h_top, text="", bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 8))
        self.history_count_lbl.pack(side="right", padx=(0, 12))

        self.history_tree = self._make_tree(
            hist_card,
            [
                ("date", "Date", 95),
                ("time", "Time", 60),
                ("outcome", "Outcome", 200),
                ("away", "Away", 75),
                ("active", "Active", 65),
                ("notes", "Details", 360),
            ],
            padx=18,
        )

    def _spin_field(self, parent: tk.Misc, key: str, label: str, row: int, col: int) -> None:
        lo, hi = SETTING_LIMITS[key]
        var = tk.StringVar(value=str(getattr(self.settings, key)))
        cell = tk.Frame(parent, bg=PALETTE["surface"])
        cell.grid(row=row, column=col, sticky="w", padx=(0, 18), pady=(0, 8))
        tk.Label(cell, text=label, bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 8)).pack(anchor="w")
        box = tk.Frame(cell, bg=PALETTE["surface"])
        box.pack(anchor="w", pady=(3, 0))

        def _step(delta: int) -> None:
            try:
                v = int(var.get().strip())
            except ValueError:
                v = int(getattr(self.settings, key))
            var.set(str(max(lo, min(hi, v + delta))))

        def _stepper(text: str, delta: int) -> tk.Button:
            b = make_flat_button(
                box, text, PALETTE["surface_alt"], PALETTE["muted"], lambda: _step(delta), padx=8, pady=3
            )
            b.configure(takefocus=0, repeatdelay=400, repeatinterval=80)
            return b

        sb = self._entry(box, var, 5)
        sb.configure(justify="center")
        _stepper("−", -1).pack(side="left")
        sb.pack(side="left", fill="y", padx=1)
        _stepper("+", 1).pack(side="left")
        sb.bind("<Up>", lambda _e: _step(1))
        sb.bind("<Down>", lambda _e: _step(-1))
        var.trace_add("write", lambda *_a, k=key: self._on_setting_edited(k))
        self.setting_vars[key] = var
        self.setting_spinboxes[key] = sb

    def _entry(self, parent: tk.Misc, var: tk.StringVar, width: int) -> tk.Entry:
        e = tk.Entry(
            parent, textvariable=var, width=width, bg=PALETTE["surface_alt"], fg=PALETTE["text"],
            insertbackground=PALETTE["text"], selectbackground=PALETTE["accent"], selectforeground=DARK_TEXT,
            relief="flat", highlightthickness=1, highlightbackground=PALETTE["surface_alt"],
            highlightcolor=PALETTE["accent"], font=("Segoe UI", 10),
        )
        e.bind("<Return>", lambda _e: self._on_save_settings())
        return e

    def _check(self, parent: tk.Misc, text: str, key: str) -> tk.Checkbutton:
        var = tk.BooleanVar(value=bool(getattr(self.settings, key)))
        self.bool_vars[key] = var
        var.trace_add("write", lambda *_a: self._on_setting_edited())
        return tk.Checkbutton(
            parent, text=text, variable=var, bg=PALETTE["surface"], fg=PALETTE["text"],
            selectcolor=PALETTE["surface_alt"], activebackground=PALETTE["surface"],
            activeforeground=PALETTE["text"], highlightthickness=1, highlightbackground=PALETTE["surface"],
            highlightcolor=PALETTE["accent"], cursor="hand2", font=("Segoe UI", 9),
        )

    def _hint(self, parent: tk.Misc, text: str) -> tk.Label:
        lbl = tk.Label(
            parent, text=text, bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 8),
            justify="left", anchor="w",
        )
        lbl.bind("<Configure>", lambda e: lbl.configure(wraplength=max(200, e.width - 4)))
        return lbl

    def _make_scroll_area(self, parent: tk.Frame) -> tk.Frame:
        """A vertically scrollable area; the scrollbar only appears when it's needed."""
        wrap = tk.Frame(parent, bg=PALETTE["bg"])
        wrap.pack(fill="both", expand=True)
        canvas = tk.Canvas(wrap, bg=PALETTE["bg"], highlightthickness=0, yscrollincrement=self.px(20))
        bar = ttk.Scrollbar(wrap, orient="vertical", command=canvas.yview, style="Dark.Vertical.TScrollbar")
        canvas.configure(yscrollcommand=bar.set)
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas, bg=PALETTE["bg"])
        win = canvas.create_window(0, 0, window=inner, anchor="nw")

        def _overflows() -> bool:
            return inner.winfo_reqheight() > canvas.winfo_height()

        def _sync(_e: Any = None) -> None:
            canvas.itemconfigure(win, width=canvas.winfo_width())
            canvas.configure(scrollregion=(0, 0, canvas.winfo_width(), inner.winfo_reqheight()))
            if _overflows() and not bar.winfo_manager():
                bar.pack(side="right", fill="y", padx=(6, 0), before=canvas)
            elif not _overflows() and bar.winfo_manager():
                bar.pack_forget()
                canvas.yview_moveto(0)

        def _on_wheel(e: Any) -> None:
            if canvas.winfo_ismapped() and _overflows() and str(e.widget).startswith(str(wrap)):
                canvas.yview_scroll(int(-e.delta / 40), "units")

        def _on_focus(e: Any) -> None:
            # Tabbing to a field below the fold scrolls it into view.
            if not str(e.widget).startswith(str(inner)) or not _overflows():
                return
            top = e.widget.winfo_rooty() - inner.winfo_rooty()
            bottom = top + e.widget.winfo_height()
            view_top = canvas.canvasy(0)
            view_h = canvas.winfo_height()
            pad = self.px(24)
            if top - pad < view_top:
                canvas.yview_moveto(max(0, top - pad) / inner.winfo_reqheight())
            elif bottom + pad > view_top + view_h:
                canvas.yview_moveto((bottom + pad - view_h) / inner.winfo_reqheight())

        inner.bind("<Configure>", _sync)
        canvas.bind("<Configure>", _sync)
        self.root.bind_all("<MouseWheel>", _on_wheel, add="+")
        self.root.bind_all("<FocusIn>", _on_focus, add="+")
        self.settings_canvas = canvas
        return inner

    def _build_settings_page(self, parent: tk.Frame) -> None:
        self.setting_vars: Dict[str, tk.StringVar] = {}
        self.setting_spinboxes: Dict[str, tk.Widget] = {}
        self.bool_vars: Dict[str, tk.BooleanVar] = {}

        top = tk.Frame(parent, bg=PALETTE["bg"])
        top.pack(fill="x", pady=(0, 8))
        make_flat_button(
            top, "Save Settings", PALETTE["green"], DARK_TEXT, self._on_save_settings, padx=14, pady=6
        ).pack(side="left", padx=(0, 8))
        make_flat_button(
            top, "Restore Defaults", PALETTE["surface_alt"], PALETTE["text"], self._on_restore_defaults, padx=14, pady=6
        ).pack(side="left", padx=(0, 8))
        self.settings_status_lbl = tk.Label(
            top, text="", bg=PALETTE["bg"], fg=PALETTE["green"], font=("Segoe UI", 9, "bold"),
            justify="left", anchor="w",
        )
        self.settings_status_lbl.pack(side="left", fill="x", expand=True, padx=(8, 0))
        self.settings_status_lbl.bind("<Configure>", lambda e: self.settings_status_lbl.configure(
            wraplength=max(200, e.width - 4)))
        parent = self._make_scroll_area(parent)

        # --- Timers
        t_card = self._card(parent)
        t_card.pack(fill="x", pady=(0, 10))
        self._section_label(t_card, "TIMERS & GOAL").pack(anchor="w", padx=18, pady=(12, 8))
        grid = tk.Frame(t_card, bg=PALETTE["surface"])
        grid.pack(fill="x", padx=18)
        for col in range(4):
            grid.columnconfigure(col, uniform="fields")
        for idx, (key, label) in enumerate(self.SETTING_FIELDS):
            self._spin_field(grid, key, label, idx // 4, idx % 4)
        self._hint(
            t_card,
            "Start grace = time to stand up or lock your screen (Win+L) before monitoring starts.  "
            "Allowed activity = seconds of keyboard/mouse use tolerated during a walk.  "
            "Re-remind = nudge again if a reminder sits unanswered while you're at the desk.",
        ).pack(fill="x", padx=18, pady=(0, 12))

        # --- Situations
        r_card = self._card(parent)
        r_card.pack(fill="x", pady=(0, 10))
        self._section_label(r_card, "REMINDERS & SITUATIONS").pack(anchor="w", padx=18, pady=(12, 8))
        checks = tk.Frame(r_card, bg=PALETTE["surface"])
        checks.pack(fill="x", padx=18)
        for idx, (key, text) in enumerate([
            ("hold_during_calls", "Hold reminders during calls & presentations (mic / camera in use)"),
            ("log_away_breaks", "Record breaks away from the desk in History"),
            ("sound_enabled", "Sound alerts"),
            ("always_on_top_popups", "Always-on-top popups"),
            ("minimize_to_tray", "Keep running in the tray when minimized or closed"),
            ("demo_mode", "Demo mode (12s work / 18s walk)"),
        ]):
            self._check(checks, text, key).grid(row=idx // 2, column=idx % 2, sticky="w", padx=(0, 24), pady=2)
        ign = tk.Frame(r_card, bg=PALETTE["surface"])
        ign.pack(fill="x", padx=18, pady=(8, 0))
        tk.Label(ign, text="Not a call — ignore mic/camera use by:", bg=PALETTE["surface"], fg=PALETTE["muted"],
                 font=("Segoe UI", 9)).pack(side="left")
        self.var_ignore_apps = tk.StringVar(value=self.settings.ignore_call_apps)
        self.var_ignore_apps.trace_add("write", lambda *_a: self._on_setting_edited())
        self._entry(ign, self.var_ignore_apps, 34).pack(side="left", padx=(8, 0))
        self.call_detect_lbl = tk.Label(ign, text="", bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 8))
        self.call_detect_lbl.pack(side="left", padx=(10, 0))
        self._hint(
            r_card,
            "During a call the timer keeps counting (it's still sitting), but the reminder waits until the "
            "call ends, then tells you how long you've been sitting. Comma-separate app names, e.g. "
            "\"Discord, obs64\", for apps that keep the mic open when you're not in a call.",
        ).pack(fill="x", padx=18, pady=(6, 12))

        # --- Working hours
        h_card = self._card(parent)
        h_card.pack(fill="x", pady=(0, 10))
        self._section_label(h_card, "WORKING HOURS").pack(anchor="w", padx=18, pady=(12, 8))
        row = tk.Frame(h_card, bg=PALETTE["surface"])
        row.pack(fill="x", padx=18)
        self._check(row, "Only run the timer during working hours", "working_hours_enabled").pack(side="left")
        for key, label in (("work_day_start", "from"), ("work_day_end", "to")):
            tk.Label(row, text=label, bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 9)).pack(
                side="left", padx=(14, 6))
            var = tk.StringVar(value=getattr(self.settings, key))
            ent = self._entry(row, var, 6)
            ent.pack(side="left")
            var.trace_add("write", lambda *_a, k=key: self._on_setting_edited(k))
            self.setting_vars[key] = var
            self.setting_spinboxes[key] = ent
        self._check(row, "Weekdays only", "weekdays_only").pack(side="left", padx=(18, 0))
        self._hint(
            h_card,
            "Outside these hours there are no reminders and the timer is off; a fresh timer starts when "
            "your day begins. Use 24-hour HH:MM; overnight ranges like 22:00 → 06:00 work too.",
        ).pack(fill="x", padx=18, pady=(6, 12))

        # --- App
        a_card = self._card(parent)
        a_card.pack(fill="x")
        self._section_label(a_card, "APP, UPDATES & DATA").pack(anchor="w", padx=18, pady=(12, 8))
        u_row = tk.Frame(a_card, bg=PALETTE["surface"])
        u_row.pack(fill="x", padx=18)
        self.update_btn = make_flat_button(
            u_row, "Check for Updates", PALETTE["surface_alt"], PALETTE["text"], self._on_update_button,
            padx=14, pady=6,
        )
        self.update_btn.pack(side="right")
        self.whats_new_btn = make_flat_button(
            u_row, "What's New", PALETTE["surface_alt"], PALETTE["text"], self._on_whats_new, padx=14, pady=6,
        )
        u_text = tk.Frame(u_row, bg=PALETTE["surface"])
        u_text.pack(side="left", fill="x", expand=True)
        tk.Label(u_text, text=f"WalkGuard {APP_VERSION}", bg=PALETTE["surface"], fg=PALETTE["text"],
                 font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.update_status_lbl = self._hint(u_text, "")
        self.update_status_lbl.configure(font=("Segoe UI", 9))
        self.update_status_lbl.pack(fill="x")
        self._check(
            a_card, "Check for updates once a day (asks GitHub; nothing about you is sent)", "auto_update_check"
        ).pack(anchor="w", padx=18, pady=(8, 10))
        a_row = tk.Frame(a_card, bg=PALETTE["surface"])
        a_row.pack(fill="x", padx=18, pady=(0, 14))
        self.startup_btn = make_flat_button(
            a_row, "", PALETTE["surface_alt"], PALETTE["text"], self._on_toggle_startup, padx=14, pady=6
        )
        self._refresh_startup_btn()
        if IS_WINDOWS and winreg is not None:
            self.startup_btn.pack(side="left", padx=(0, 8))
        make_flat_button(
            a_row, "Open Data Folder", PALETTE["surface_alt"], PALETTE["text"], self._on_open_data_folder,
            padx=14, pady=6,
        ).pack(side="left")
        self._render_update_state()

    HISTORY_LIMIT = 500

    def _refresh_history_table(self) -> None:
        children = self.history_tree.get_children()
        if children:
            self.history_tree.delete(*children)
        events = self.db.get_recent_events(limit=self.HISTORY_LIMIT)
        total = self.db.count_events()
        if total > len(events):
            self.history_count_lbl.configure(text=f"Showing latest {len(events)} of {total} — use Export CSV for all")
        else:
            self.history_count_lbl.configure(text=plural(total, "event"))
        if not events:
            self.history_tree.insert(
                "", "end",
                values=("", "", "Nothing tracked yet", "", "", "Your walks, snoozes and skips will appear here."),
                tags=("empty",),
            )
            return
        for ev in events:
            parts = ev["created_at"].split("T")
            self.history_tree.insert(
                "",
                "end",
                values=(
                    parts[0],
                    parts[1][:5] if len(parts) > 1 else "",
                    self._pretty_outcome(ev["outcome"]),
                    fmt_away(ev["away_seconds"]) if ev["away_seconds"] else "—",
                    f"{ev['active_seconds']}s" if ev["active_seconds"] else "—",
                    ev["notes"],
                ),
                tags=self._outcome_tag(ev["outcome"]),
            )

    @staticmethod
    def _pretty_outcome(outcome: str) -> str:
        return {
            OUTCOME_HONEST_WALK: "Honest Walk ✓",
            OUTCOME_SELF_REPORTED_WALK: "Walk (Self-Reported)",
            OUTCOME_BROKEN_PROMISE: "Said 'Now', Didn't ✗",
            OUTCOME_SNOOZE_REQUESTED: "Snoozed (Asked for Later)",
            OUTCOME_SNOOZE_DECLINED: "Snoozed → Said No ✗",
            OUTCOME_SKIPPED: "Skipped Walk",
            OUTCOME_AWAY_BREAK: "Break (Away from Desk)",
        }.get(outcome, outcome)

    def _render_timer_ring(self) -> None:
        c = self.ring_canvas
        c.delete("all")
        size = self._ring_size
        k = size / 300.0
        cx = cy = size / 2
        r = 118 * k
        ring_w = max(6, int(round(14 * k)))
        st = self.engine.state
        s = self.settings
        ring_color = {
            STATE_WORK: PALETTE["accent"],
            STATE_SNOOZE: PALETTE["amber"],
            STATE_WALK_MONITORING: PALETTE["green"],
            STATE_AWAITING_RETURN: PALETTE["purple"],
            STATE_CAUGHT: PALETTE["red"],
            STATE_PROMPT_INITIAL: PALETTE["amber"],
            STATE_PROMPT_AFTER_SNOOZE: PALETTE["amber"],
        }.get(st, PALETTE["accent"])
        if self.engine.paused:
            ring_color = PALETTE["muted"]

        c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=PALETTE["surface_alt"], width=ring_w)

        e = self.engine
        busy_kind = (e.busy_label or "").partition("|")[0]
        busy_word = {"call": "CALL", "fullscreen": "FULL-SCREEN APP"}.get(busy_kind, "PRESENTATION")
        timer_state = st in TIMER_STATES
        if e.on_natural_break:
            main_txt, sub_txt = "AWAY", "ON A BREAK — TIMER RESTARTS ON RETURN"
        elif st == STATE_PROMPT_AWAY:
            main_txt, sub_txt = "BACK?", "TELL US HOW TO COUNT THAT TIME"
        elif timer_state and e.off_hours:
            main_txt, sub_txt = "OFF", "OUTSIDE WORKING HOURS"
        elif e.maybe_away:
            main_txt, sub_txt = "AWAY?", "WE'LL ASK WHEN YOU'RE BACK"
        elif timer_state and e.reminder_held == "busy":
            main_txt, sub_txt = "WALK DUE", f"WAITING FOR YOUR {busy_word} TO END"
        elif timer_state and e.reminder_held == "idle":
            main_txt, sub_txt = "WALK DUE", "SHOWS WHEN YOU'RE BACK"
        elif st == STATE_AWAITING_RETURN:
            main_txt, sub_txt = "DONE ✓", "WAITING FOR YOUR RETURN"
        elif st == STATE_CAUGHT:
            main_txt, sub_txt = "CAUGHT", "LAPTOP USED DURING WALK"
        elif st in (STATE_PROMPT_INITIAL, STATE_PROMPT_AFTER_SNOOZE):
            main_txt, sub_txt = "WALK?", "WAITING FOR YOUR CHOICE"
        else:
            main_txt = fmt_mmss(self.engine.remaining_seconds())
            sub_txt = (
                "PAUSED" if self.engine.paused else
                f"UNTIL REMINDER\n(HELD: {busy_word})" if (e.busy_label and timer_state) else
                "UNTIL WALK REMINDER" if st == STATE_WORK else
                f"SNOOZE (+{s.snooze_label()}) LEFT" if st == STATE_SNOOZE else
                "HONEST WALK MONITOR"
            )

        # Shrink the big number for hh:mm:ss so it stays inside the ring.
        main_pt = 34 if len(main_txt) <= 6 else 26
        main_pt = max(14, int(round(main_pt * (size / float(self.px(300))))))
        sub_pt = max(8, min(11, int(round(8 * size / float(self.px(300))))))
        c.create_text(cx, cy - 10 * k, text=main_txt, fill=PALETTE["text"], font=("Segoe UI", main_pt, "bold"))
        c.create_text(
            cx, cy + 20 * k, text=sub_txt, fill=PALETTE["muted"], font=("Segoe UI", sub_pt, "bold"),
            width=int(r * 1.55), justify="center", anchor="n",
        )

        pill_text = {
            STATE_WORK: "PAUSED" if self.engine.paused else "WORKING",
            STATE_SNOOZE: "PAUSED" if self.engine.paused else "SNOOZED",
            STATE_WALK_MONITORING: "WALK MONITORING",
            STATE_AWAITING_RETURN: "AWAITING RETURN",
            STATE_CAUGHT: "BROKEN PROMISE",
            STATE_PROMPT_INITIAL: "WALK REMINDER",
            STATE_PROMPT_AFTER_SNOOZE: "SNOOZE ENDED",
            STATE_PROMPT_AWAY: "WELCOME BACK",
        }.get(st, st)
        if e.on_natural_break:
            pill_text = "ON A BREAK"
        elif timer_state and e.off_hours:
            pill_text, ring_color = "OFF HOURS", PALETTE["muted"]
        elif e.maybe_away:
            pill_text, ring_color = "AWAY?", PALETTE["purple"]
        elif timer_state and e.reminder_held:
            pill_text, ring_color = "WALK DUE", PALETTE["amber"]
        elif e.busy_label and timer_state and not e.paused:
            pill_text = {"call": "IN A CALL", "fullscreen": "FULL SCREEN"}.get(busy_kind, "PRESENTING")
        if st == STATE_PROMPT_AWAY:
            ring_color = PALETTE["purple"]
        # Tk draws nothing for an arc of exactly 360°, so cap just below it.
        extent = max(-359.9, -360.0 * self.engine.progress_fraction())
        if extent <= -359.0:
            c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=ring_color, width=ring_w)  # no seam
        elif abs(extent) >= 1.0:
            c.create_arc(
                cx - r, cy - r, cx + r, cy + r,
                start=90, extent=extent, style="arc", outline=ring_color, width=ring_w,
            )
        self.header_status_pill.configure(text=pill_text, bg=ring_color)

        if s.demo_mode and not self._demo_badge_visible:
            self.demo_badge.pack(side="left", padx=4)
            self._demo_badge_visible = True
        elif not s.demo_mode and self._demo_badge_visible:
            self.demo_badge.pack_forget()
            self._demo_badge_visible = False

        self._update_action_buttons()

        tray_detail = main_txt if main_txt[0].isdigit() else ""
        self._update_tray_status(
            f"WalkGuard — {pill_text.title()}" + (f" ({tray_detail} left)" if tray_detail else ""),
            ring_color,
        )

        idle_s = int(get_system_idle_seconds())
        active_s = int(round(self.engine.active_seconds_during_walk))
        limit_s = s.effective_cheat_threshold_seconds()
        grace_s = s.effective_grace_seconds()

        # Default subtitle; the states below that need something else replace it.
        due = ""
        counting = not (e.paused or e.off_hours or e.reminder_held or e.maybe_away or e.locked)
        if st == STATE_WORK and counting and e.remaining_seconds() >= 60:
            due_at = dt.datetime.now() + dt.timedelta(seconds=e.remaining_seconds())
            due = f"   •   next around {clock_time(due_at)}"
        self.phase_subtitle.configure(text=f"Walk {s.walk_label()} every {s.work_label()}{due}")

        if st == STATE_WALK_MONITORING:
            el = int(self.engine.elapsed_seconds())
            if el < grace_s:
                self.monitor_status_lbl.configure(
                    text=f"Grace period ({grace_s - el}s left) — step away or lock your screen (Win+L)!",
                    fg=PALETTE["amber"],
                )
            else:
                self.monitor_status_lbl.configure(
                    text=f"Monitoring keyboard & mouse. Stay away for the full {s.walk_label()} to earn an honest walk.",
                    fg=PALETTE["green"],
                )
            self.phase_subtitle.configure(text=f"Step away — your next {s.work_label()} timer starts when you're back.")
            self.idle_live_lbl.configure(text=f"Laptop idle: {idle_s}s   •   Active during walk: {active_s}/{limit_s}s")
        elif st == STATE_AWAITING_RETURN:
            self.monitor_status_lbl.configure(
                text=f"{s.walk_label()} walk verified! Touch the mouse/keyboard or click 'I'm Back' to start your next timer.",
                fg=PALETTE["purple"],
            )
            self.phase_subtitle.configure(text="Honest walk logged ✓ — waiting for you to return.")
            self.idle_live_lbl.configure(text=f"Away for {fmt_away(int(self.engine.elapsed_seconds()))}")
        elif st == STATE_CAUGHT:
            self.monitor_status_lbl.configure(
                text="Keyboard/mouse use was detected during your walk. Choose what to do next in the popup.",
                fg=PALETTE["red"],
            )
            self.phase_subtitle.configure(text="Broken promise logged.")
            self.idle_live_lbl.configure(text=f"Active during walk: {active_s}/{limit_s}s")
        elif st == STATE_PROMPT_AWAY:
            self.monitor_status_lbl.configure(
                text="You were idle with the screen unlocked. Tell us in the popup whether you were away.",
                fg=PALETTE["purple"],
            )
            self.phase_subtitle.configure(text="Welcome back!")
            self.idle_live_lbl.configure(text=f"Idle for {fmt_away(int(e.last_away_info.get('away_seconds', 0)))}")
        elif timer_state and e.off_hours:
            self.monitor_status_lbl.configure(
                text=f"Outside working hours ({s.work_day_start}–{s.work_day_end}"
                + (", weekdays" if s.weekdays_only else "") + "). A fresh timer starts when your day begins.",
                fg=PALETTE["muted"],
            )
            nxt = s.next_work_start(dt.datetime.now())
            self.phase_subtitle.configure(text=f"Timer off until {friendly_when(nxt)}." if nxt else "Timer off.")
            self.idle_live_lbl.configure(text="")
        elif e.maybe_away:
            self.monitor_status_lbl.configure(
                text="No keyboard or mouse for a while. When you're back, we'll ask whether you were away.",
                fg=PALETTE["purple"],
            )
            self.idle_live_lbl.configure(text=f"Idle for {fmt_away(idle_s)}")
        elif timer_state and e.busy_label:
            held = " Your walk is due — it'll pop up when it ends." if e.reminder_held else ""
            self.monitor_status_lbl.configure(
                text=f"You're in a {describe_busy(e.busy_label)}"
                + (f" — {fmt_minutes(e.busy_seconds())} so far. " if e.busy_seconds() >= 60 else ". ") +
                f"Reminders wait until it's over; the timer keeps counting.{held}",
                fg=PALETTE["amber"],
            )
            self.idle_live_lbl.configure(
                text=f"Sitting for {fmt_minutes(e.seated_seconds)}" if e.seated_seconds >= 60 else "")
        elif timer_state and e.reminder_held == "idle":
            self.monitor_status_lbl.configure(
                text="Your walk is due. The reminder will pop up as soon as you're back at the keyboard.",
                fg=PALETTE["amber"],
            )
            self.idle_live_lbl.configure(text=f"Laptop idle: {idle_s}s")
        elif st == STATE_SNOOZE:
            self.monitor_status_lbl.configure(
                text=f"Snooze #{self.engine.current_snooze_count} active. We'll ask again when it ends.",
                fg=PALETTE["amber"],
            )
            self.phase_subtitle.configure(text="Extension active — your walk reminder is coming right back.")
            self.idle_live_lbl.configure(text=f"Sitting for {fmt_minutes(e.seated_seconds)}   •   Laptop idle: {idle_s}s")
        else:
            self.monitor_status_lbl.configure(
                text="Standby — activates automatically when you choose 'I'll do it now'.",
                fg=PALETTE["muted"],
            )
            if timer_state and e.seated_seconds >= 60:
                self.idle_live_lbl.configure(
                    text=f"Sitting for {fmt_minutes(e.seated_seconds)}   •   Laptop idle: {idle_s}s")
            else:
                self.idle_live_lbl.configure(text=f"Laptop idle: {idle_s}s")
        if hasattr(self, "call_detect_lbl"):
            self.call_detect_lbl.configure(
                text=f"Detected now: {describe_busy(e.busy_label)}" if e.busy_label else "")

        bc = self.cheat_bar_canvas
        bc.delete("all")
        show_bar = st in (STATE_WALK_MONITORING, STATE_CAUGHT)
        if show_bar != bool(bc.winfo_manager()):
            if show_bar:
                bc.pack(fill="x", padx=16, pady=(0, 14))
            else:
                bc.pack_forget()
        bar_w = max(1, bc.winfo_width())
        ratio = min(1.0, active_s / max(1, limit_s)) if st in (STATE_WALK_MONITORING, STATE_CAUGHT) else 0.0
        bar_col = PALETTE["green"] if ratio < 0.4 else (PALETTE["amber"] if ratio < 0.8 else PALETTE["red"])
        if ratio > 0:
            bc.create_rectangle(0, 0, int(bar_w * ratio), self.px(10), fill=bar_col, outline="")

        if self._mini_window is not None and self._mini_window.winfo_exists():
            if self._mini_time_lbl:
                self._mini_time_lbl.configure(text=main_txt, fg=ring_color)
            if self._mini_state_lbl:
                # "WALK DUE / WALK DUE" says nothing; say why instead.
                self._mini_state_lbl.configure(
                    text=pill_text if main_txt[0].isdigit() else sub_txt.replace("\n", " "))
                self._fit_mini_window()

    def _update_action_buttons(self) -> None:
        st = self.engine.state
        s = self.settings
        key = (st, self.engine.paused, s.work_label())
        if key == self._btn_state_key:
            return
        self._btn_state_key = key

        can_pause = self.engine.can_pause()
        self.pause_btn.configure(
            text="Resume" if self.engine.paused else "Pause",
            state="normal" if can_pause else "disabled",
        )
        # While walking, "End Walk Early" / "I'm Back" is the one way out — no ambiguous Reset.
        reset_ok = st not in (STATE_WALK_MONITORING, STATE_AWAITING_RETURN)
        self.reset_btn.configure(text=f"Reset {s.work_label()}", state="normal" if reset_ok else "disabled")
        _style_button(self.reset_btn, PALETTE["surface_alt"], PALETTE["text"] if reset_ok else PALETTE["muted"])

        if st == STATE_WALK_MONITORING:
            self.walk_now_btn.configure(text="End Walk Early")
            _style_button(self.walk_now_btn, PALETTE["surface_alt"], "#FCA5A5")
        elif st == STATE_AWAITING_RETURN:
            self.walk_now_btn.configure(text="I'm Back")
            _style_button(self.walk_now_btn, PALETTE["purple"], DARK_TEXT)
        else:
            self.walk_now_btn.configure(text="Walk Now")
            _style_button(self.walk_now_btn, PALETTE["green"], DARK_TEXT)

        can_preview = st in TIMER_STATES
        self.test_prompt_btn.configure(state="normal" if can_preview else "disabled")
        _style_button(
            self.test_prompt_btn, PALETTE["surface_alt"], PALETTE["text"] if can_preview else PALETTE["muted"]
        )
        _style_button(
            self.pause_btn,
            PALETTE["surface_alt"],
            PALETTE["text"] if can_pause else PALETTE["muted"],
        )

    def _refresh_today_snapshot(self) -> None:
        s = self.db.get_analytics_summary()
        goal = self.settings.daily_goal
        walks = s["today_honest_walks"]
        if goal > 0:
            self.today_stat_labels["honest"].configure(
                text=f"{walks} / {goal}" + ("  ✓" if walks >= goal else ""),
                fg=PALETTE["green"] if walks >= goal else PALETTE["text"],
            )
        else:
            self.today_stat_labels["honest"].configure(text=str(walks), fg=PALETTE["green"])
        self.today_stat_labels["minutes"].configure(text=f"{s['today_walk_minutes']:.0f}m")
        self.today_stat_labels["breaks"].configure(
            text=f"{s['today_away_breaks']}  ({s['today_away_minutes']:.0f}m)" if s["today_away_breaks"] else "0"
        )
        self.today_stat_labels["broken"].configure(text=str(s["today_broken_promises"]))
        self.today_stat_labels["snoozes"].configure(text=str(s["today_snoozes"]))
        self.today_stat_labels["snooze_no"].configure(text=str(s["today_snooze_declined"]))
        self.today_stat_labels["streak"].configure(text=f"{s['current_streak']}d")

    def _refresh_all_views(self) -> None:
        self._render_timer_ring()
        self._refresh_today_snapshot()
        if self._current_tab == "heatmap":
            self._render_heatmap()
        elif self._current_tab == "analytics":
            self._refresh_analytics()
        elif self._current_tab == "history":
            self._refresh_history_table()

    # -------------------------------------------------------------------------
    # Tick Loop & Popup / Notification Handlers
    # -------------------------------------------------------------------------

    def _schedule_tick(self) -> None:
        if self._quitting:
            return
        # Schedule the next tick first so an error (or an error dialog) can never stop the timer.
        self.root.after(1000, self._schedule_tick)
        try:
            event = self.engine.tick()
            if event:
                self._handle_engine_event(event)
            # Past midnight: "today" stats, streaks and the heatmap must roll over.
            today = dt.date.today()
            if today != self._last_render_date:
                self._last_render_date = today
                self._refresh_all_views()
                self._maybe_weekly_summary()
            self._render_timer_ring()
        except Exception:
            # e.g. a locked/full disk: report once, keep ticking (state is wall-clock based).
            self._report_exception("Timer update failed")

    def _close_active_popup(self) -> None:
        popup = self._active_popup
        self._active_popup = None
        if popup is not None:
            try:
                if popup.winfo_exists():
                    popup.destroy()
            except Exception:
                pass

    def _show_popup(self, **kwargs: Any) -> None:
        self._close_active_popup()
        presenting = is_user_presenting()
        # During a presentation / full-screen app, don't cover the screen or steal focus;
        # the popup waits behind it and the notification tells the user it's there.
        self._active_popup = WalkPopup(
            self.root,
            always_on_top=self.settings.always_on_top_popups and not presenting,
            take_focus=not presenting,
            scale=self.scale,
            **kwargs,
        )

    def _sitting_line(self) -> str:
        seated = int(self.engine.prompt_context.get("seated_seconds", 0))
        if seated >= 60:
            return f"You've been sitting for {fmt_minutes(seated)}."
        return f"You've been at your desk for {self.settings.work_label()}."

    def _held_intro(self) -> Tuple[Optional[str], str]:
        """(heading override, body intro) for a reminder that waited for a call or for you."""
        ctx = self.engine.prompt_context
        held = ctx.get("held_for")
        if held == "busy":
            kind = (ctx.get("busy_label") or "").partition("|")[0]
            lasted = int(ctx.get("busy_seconds", 0))
            lasted_txt = f"It lasted {fmt_minutes(lasted)}. " if lasted >= 60 else ""
            return (
                {
                    "call": "Your call just ended — time to stretch your legs!",
                    "fullscreen": "Good stopping point — time to stretch your legs!",
                }.get(kind, "Your presentation just ended — time to stretch your legs!"),
                f"We held your reminder so we wouldn't interrupt. {lasted_txt}{self._sitting_line()}",
            )
        if held == "idle":
            return ("Welcome back — your walk is due!", f"It came due while you were away. {self._sitting_line()}")
        return (None, self._sitting_line())

    def _handle_engine_event(self, event: str) -> None:
        s = self.settings
        if event == "show_initial_prompt":
            self._hide_banner()
            if s.sound_enabled:
                play_chime("remind")
            heading, intro = self._held_intro()
            heading = heading or f"Time for your {s.walk_label()} walk!"
            self._send_win11_notification(heading, f"{intro} Walk now or later?")
            self._show_popup(
                title="WalkGuard — Time to Walk!",
                badge="WALK REMINDER",
                badge_color=PALETTE["green"],
                heading=heading,
                body=(
                    f"{intro}\n\n"
                    f"• 'I'll do it now' watches keyboard & mouse for {s.walk_label()} to verify your walk "
                    f"(you get {s.effective_grace_seconds()}s to step away first).\n"
                    f"• 'Later' reminds you again in {s.snooze_label()}."
                ),
                buttons=[
                    ("I'll Do It Now  (Start Honesty Monitor)", PALETTE["green"], self._popup_walk_now),
                    (f"Later (+{s.snooze_label()})", PALETTE["amber"], self._popup_snooze),
                    (f"Skip This Walk  (Reset {s.work_label()} timer)", PALETTE["surface_alt"], self._popup_skip),
                ],
            )
            self._render_timer_ring()

        elif event == "show_snooze_prompt":
            self._hide_banner()
            if s.sound_enabled:
                play_chime("remind")
            heading, intro = self._held_intro()
            heading = heading or f"Your +{s.snooze_label()} extension is up!"
            self._send_win11_notification(heading, f"{intro} Ready to walk now?")
            self._show_popup(
                title="WalkGuard — Extension Up!",
                badge=f"SNOOZE #{self.engine.current_snooze_count} ENDED",
                badge_color=PALETTE["amber"],
                heading=heading,
                body=(
                    f"{intro}\n\nDid you get your walk in, or are you heading out now? "
                    f"If you say No, it's tracked honestly and your {s.work_label()} timer resets."
                ),
                buttons=[
                    (f"I'll Do It Now  (Start {s.walk_label()} Honesty Monitor)", PALETTE["green"], self._popup_walk_now),
                    (f"No, I Didn't  (Track & Reset {s.work_label()})", PALETTE["red"], self._popup_snooze_no),
                    (f"Need +{s.snooze_label()} More", PALETTE["amber"], self._popup_snooze),
                    ("Yes, I Already Walked During the Extension", PALETTE["accent"], self._popup_already_walked),
                ],
            )
            self._render_timer_ring()

        elif event == "show_away_prompt":
            self._hide_banner()
            info = self.engine.last_away_info
            away = int(info.get("away_seconds", 0))
            unverified = bool(info.get("unverified_walk"))
            self._show_popup(
                title="WalkGuard — Welcome back",
                badge="DID YOU WALK?" if unverified else "WERE YOU AWAY?",
                badge_color=PALETTE["purple"],
                heading=(
                    f"You started a walk {fmt_minutes(away)} ago." if unverified
                    else f"Welcome back! No keyboard or mouse for {fmt_minutes(away)}."
                ),
                body=(
                    "WalkGuard was closed when it finished, so it couldn't be verified. "
                    "How should this time count?"
                ) if unverified else (
                    "Your screen stayed unlocked, so WalkGuard can't tell whether you stepped away or "
                    "were reading / watching something. How should this time count?\n\n"
                    "Tip: lock your screen with Win+L when you leave and WalkGuard will know automatically."
                ),
                buttons=[
                    ("I Took a Walk  (log it as a walk)", PALETTE["green"], lambda: self._answer_away("walk")),
                    (f"I Was Away  (start a fresh {s.work_label()} timer)", PALETTE["accent"], lambda: self._answer_away("break")),
                    ("No, I Was Here  (keep my timer)", PALETTE["surface_alt"], lambda: self._answer_away("here")),
                ],
            )
            self._render_timer_ring()

        elif event == "renag":
            popup = self._active_popup
            if popup is None or not popup.winfo_exists():
                # The reminder window is gone (shouldn't happen) — bring it back.
                self._handle_engine_event({
                    STATE_PROMPT_INITIAL: "show_initial_prompt",
                    STATE_PROMPT_AFTER_SNOOZE: "show_snooze_prompt",
                    STATE_PROMPT_AWAY: "show_away_prompt",
                    STATE_CAUGHT: "caught_using_laptop",
                }.get(self.engine.state, ""))
                return
            if s.sound_enabled:
                play_chime("remind")
            if self.engine.state in PROMPT_STATES:
                self._send_win11_notification(
                    "Your walk is still waiting",
                    f"{self._sitting_line()} Pick an option in the WalkGuard reminder.",
                )
            else:
                self._send_win11_notification(
                    "WalkGuard is waiting for your answer",
                    "Your timer is on hold until you pick an option in the WalkGuard popup.",
                )
            try:
                popup.deiconify()
                popup.lift()
                if s.always_on_top_popups and not is_user_presenting():
                    popup.attributes("-topmost", True)
            except Exception:
                pass

        elif event == "caught_using_laptop":
            if s.sound_enabled:
                play_chime("caught")
            info = self.engine.last_caught_info
            mins_in = info.get("elapsed_seconds", 0) // 60
            secs_in = info.get("elapsed_seconds", 0) % 60
            act = info.get("active_seconds", 0)
            self._send_win11_notification(
                "WalkGuard — Caught at the keyboard!",
                f"Detected {act}s of laptop use during your walk. Logged under 'Said Now, Didn't'.",
            )
            self._refresh_all_views()
            self._show_popup(
                title="WalkGuard — Honesty Check",
                badge="BROKEN PROMISE LOGGED",
                badge_color=PALETTE["red"],
                heading="Caught at the keyboard during your walk!",
                body=(
                    f"Detected {act}s of laptop use {mins_in}m {secs_in}s into your walk.\n"
                    "Logged under 'Said I'll do it, didn't' in your honesty analytics.\n\n"
                    f"Want to step away now and restart the {s.walk_label()} walk?"
                ),
                buttons=[
                    (f"Restart {s.walk_label()} Walk Now", PALETTE["green"], self._popup_walk_now),
                    (f"Reset {s.work_label()} Work Timer", PALETTE["surface_alt"], self._popup_reset_work),
                ],
            )

        elif event == "walk_verified_waiting_return":
            if s.sound_enabled:
                play_chime("success")
            self._send_win11_notification(
                "Walk complete ✓",
                f"Nice! Your {s.walk_label()} walk is logged. Your next timer starts when you're back.",
            )
            self._show_banner(
                f"Honest walk verified ✓ — your {s.work_label()} timer starts when you return.",
                "I'm Back",
                "return",
                PALETTE["purple"],
            )
            self._refresh_all_views()
            self._check_daily_goal()

        elif event == "user_returned_reset_work":
            away_s = self.engine.last_return_info.get("away_seconds", 0)
            self._send_win11_notification(
                "Welcome back! Honest walk logged ✓",
                f"You were away {fmt_away(away_s)}. Your next {s.work_label()} timer has started.",
            )
            self._show_banner(
                f"Welcome back! Honest walk logged ({fmt_away(away_s)} away) — {s.work_label()} timer restarted.",
                "Actually, I didn't walk",
                "undo",
                PALETTE["green"],
            )
            self._refresh_all_views()

        elif event == "walk_logged":
            self._show_banner(
                f"Walk logged ✓ — fresh {s.work_label()} timer started.", "", "info", PALETTE["green"]
            )
            self._refresh_all_views()
            self._check_daily_goal()

        elif event == "natural_break_reset":
            self._close_active_popup()
            if s.is_outside_working_hours(dt.datetime.now()):
                self._hide_banner()  # no timer to announce
                self._refresh_all_views()
                return
            self._show_banner(
                f"Welcome back! You were away for a while, so your {s.work_label()} timer started fresh.",
                "",
                "info",
                PALETTE["accent"],
            )
            self._refresh_all_views()

        elif event == "work_hours_started":
            self._show_banner(
                f"Working hours have started — your {s.work_label()} timer is running.", "", "info", PALETTE["accent"]
            )
            self._refresh_all_views()

        elif event == "walk_resumed":
            self._show_banner(
                f"Picked up your walk in progress — {fmt_mmss(self.engine.remaining_seconds())} to go.",
                "", "info", PALETTE["green"],
            )
            self._refresh_all_views()

        elif event == "awaiting_return_resumed":
            self._show_banner(
                f"Your walk was logged ✓ — the {s.work_label()} timer starts when you're back.",
                "I'm Back", "return", PALETTE["purple"],
            )
            self._refresh_all_views()

    def _answer_away(self, kind: str) -> None:
        self._close_active_popup()
        ev = self.engine.answer_away(kind)
        if kind == "break":
            self._show_banner(
                f"Break noted — fresh {self.settings.work_label()} timer started.", "", "info", PALETTE["accent"]
            )
        self._refresh_all_views()
        if ev:
            self._handle_engine_event(ev)

    def _check_daily_goal(self) -> None:
        goal = self.settings.daily_goal
        if goal <= 0:
            return
        walks = self.db.get_analytics_summary()["today_honest_walks"]
        today = dt.date.today().isoformat()
        if walks >= goal and self.db.get_meta("goal_notified") != today:
            self.db.set_meta("goal_notified", today)
            if self.settings.sound_enabled:
                play_chime("success")
            self._send_win11_notification(
                "Daily goal reached 🎉", f"{plural(walks, 'walk')} today — your goal was {goal}. Nice work!"
            )

    @staticmethod
    def _week_summary_text(summary: Dict[str, Any], goal: int) -> str:
        parts = [f"{plural(summary['walks'], 'walk')} ({summary['walk_minutes']:.0f} min)"]
        if summary["honesty_rate"] is not None:
            parts.append(f"honesty {summary['honesty_rate']:.0f}%")
        if goal > 0:
            parts.append(f"goal met {summary['goal_days']}/7 days")
        return ", ".join(parts)

    def _maybe_weekly_summary(self) -> None:
        """Once per week (first run on/after Monday): a short recap of last week."""
        if self._quitting:
            return
        today = dt.date.today()
        monday = today - dt.timedelta(days=today.weekday())
        key = monday.isoformat()
        if self.db.get_meta("weekly_summary_for") == key:
            return
        self.db.set_meta("weekly_summary_for", key)
        prev = monday - dt.timedelta(days=7)
        goal = self.settings.daily_goal
        summary = self.db.get_period_summary(prev, prev + dt.timedelta(days=6), goal)
        if summary["active_days"] == 0:
            return
        self._send_win11_notification(
            "Your week in walks", "Last week: " + self._week_summary_text(summary, goal) + "."
        )

    def _show_banner(self, text: str, btn_text: str, mode: str, color: str) -> None:
        self._banner_mode = mode
        self.banner_label.configure(text=text, fg=color)
        if btn_text:
            self.banner_action_btn.configure(text=btn_text)
            if mode == "undo":
                _style_button(self.banner_action_btn, PALETTE["surface"], PALETTE["muted"])
            else:
                _style_button(self.banner_action_btn, PALETTE["green"], DARK_TEXT)
            self.banner_action_btn.pack(side="right", padx=6, pady=6, after=self.banner_close_btn)
        else:
            self.banner_action_btn.pack_forget()
        self.banner_frame.pack(fill="x", padx=18, pady=(0, 14))

    def _hide_banner(self) -> None:
        self._banner_mode = ""
        self.banner_frame.pack_forget()

    # -------------------------------------------------------------------------
    # Actions
    # -------------------------------------------------------------------------

    def _popup_walk_now(self) -> None:
        self._close_active_popup()
        self._hide_banner()
        self.engine.choose_walk_now()
        self._refresh_all_views()

    def _popup_snooze(self) -> None:
        self._close_active_popup()
        self._hide_banner()
        self.engine.choose_snooze_later()
        self._refresh_all_views()

    def _popup_skip(self) -> None:
        self._close_active_popup()
        self._hide_banner()
        self.engine.choose_skip_initial()
        self._refresh_all_views()

    def _popup_snooze_no(self) -> None:
        self._close_active_popup()
        self._hide_banner()
        self.engine.choose_snooze_declined()
        self._refresh_all_views()

    def _popup_already_walked(self) -> None:
        self._close_active_popup()
        self._hide_banner()
        self.engine.choose_already_walked_during_snooze()
        self._refresh_all_views()
        self._check_daily_goal()

    def _popup_reset_work(self) -> None:
        self._close_active_popup()
        self._hide_banner()
        self.engine.start_work_timer()
        self._refresh_all_views()

    def _confirm_end_walk(self) -> bool:
        return messagebox.askyesno(
            "End walk early?",
            "Ending the walk now logs it as \"Said 'now', didn't\" in your honesty stats "
            f"and restarts your {self.settings.work_label()} work timer.\n\nEnd the walk?",
            icon="warning",
        )

    def _on_toggle_pause(self) -> None:
        self.engine.toggle_pause()
        self._render_timer_ring()

    def _on_reset_work(self) -> None:
        st = self.engine.state
        if st == STATE_WALK_MONITORING:
            if not self._confirm_end_walk():
                return
            self.engine.cancel_walk()
            self._close_active_popup()
            self._hide_banner()
            self._refresh_all_views()
            return
        if st == STATE_AWAITING_RETURN:
            self._on_im_back()
            return
        # Any open reminder is now stale — close it so its buttons can't log a wrong outcome.
        self._close_active_popup()
        self._hide_banner()
        self.engine.start_work_timer()
        self._refresh_all_views()

    def _on_primary_action(self) -> None:
        st = self.engine.state
        if st == STATE_WALK_MONITORING:
            if self._confirm_end_walk():
                self.engine.cancel_walk()
                self._refresh_all_views()
        elif st == STATE_AWAITING_RETURN:
            self._on_im_back()
        else:
            self._on_manual_walk_now()

    def _on_manual_walk_now(self) -> None:
        if self.engine.state in (STATE_WALK_MONITORING, STATE_AWAITING_RETURN):
            return
        self._close_active_popup()
        self._hide_banner()
        self.engine.choose_walk_now()
        self._refresh_all_views()

    def _on_test_prompt(self) -> None:
        """Show what a reminder looks like. Nothing is logged and the timer keeps running."""
        if self.engine.state not in TIMER_STATES:
            return
        s = self.settings
        if s.sound_enabled:
            play_chime("remind")
        self._show_popup(
            title="WalkGuard — Reminder Preview",
            badge="PREVIEW",
            badge_color=PALETTE["accent"],
            heading=f"Time for your {s.walk_label()} walk!",
            body=(
                "This is what your walk reminder looks like. It's only a preview: 'Later' and 'Skip' "
                "just close it, nothing is recorded, and your timer keeps running.\n\n"
                "'I'll Do It Now' does start a real walk."
            ),
            buttons=[
                ("I'll Do It Now  (Start Honesty Monitor)", PALETTE["green"], self._popup_walk_now),
                (f"Later (+{s.snooze_label()})", PALETTE["amber"], self._close_active_popup),
                ("Skip This Walk", PALETTE["surface_alt"], self._close_active_popup),
            ],
        )

    def _on_im_back(self) -> None:
        if self.engine.confirm_return_manually() is not None:
            self._handle_engine_event("user_returned_reset_work")

    def _on_banner_action(self) -> None:
        if self._banner_mode == "return":
            self._on_im_back()
        elif self._banner_mode == "undo":
            if self.engine.undo_last_walk():
                self._hide_banner()
                self._refresh_all_views()
                messagebox.showinfo(
                    "WalkGuard",
                    "Thanks for being honest! That session now counts as \"Said I'll do it, didn't\".",
                )
            else:
                self._hide_banner()

    # ---- settings

    def _mark_setting_ok(self, key: str) -> None:
        sb = self.setting_spinboxes.get(key)
        if sb is not None:
            sb.configure(highlightbackground=PALETTE["surface_alt"])

    def _on_setting_edited(self, key: Optional[str] = None) -> None:
        if key:
            self._mark_setting_ok(key)
        if self._status_after_id is not None:
            self.root.after_cancel(self._status_after_id)
            self._status_after_id = None
        self._show_unsaved_state()

    def _has_unsaved_settings(self) -> bool:
        s = self.settings
        return (
            any(v.get().strip() != str(getattr(s, k)) for k, v in self.setting_vars.items())
            or any(bool(v.get()) != bool(getattr(s, k)) for k, v in self.bool_vars.items())
            or self.var_ignore_apps.get().strip() != s.ignore_call_apps
        )

    def _show_unsaved_state(self) -> None:
        self.settings_status_lbl.configure(
            text="Unsaved changes" if self._has_unsaved_settings() else "", fg=PALETTE["amber"]
        )

    def _flash_status(self, text: str, color: str, ms: int = 4000) -> None:
        self.settings_status_lbl.configure(text=text, fg=color)
        if self._status_after_id is not None:
            self.root.after_cancel(self._status_after_id)

        def _done() -> None:
            self._status_after_id = None
            self._show_unsaved_state()

        self._status_after_id = self.root.after(ms, _done)

    def _on_save_settings(self) -> None:
        values: Dict[str, Any] = {}
        errors: List[str] = []
        for key, label in self.SETTING_FIELDS:
            lo, hi = SETTING_LIMITS[key]
            raw = self.setting_vars[key].get().strip()
            try:
                v: Optional[int] = int(raw)
            except ValueError:
                v = None
            if v is None or not (lo <= v <= hi):
                errors.append(f"{label.split(' (')[0]}: {lo}–{hi}")
                self.setting_spinboxes[key].configure(highlightbackground=PALETTE["red"])
            else:
                values[key] = v
        for key, label in (("work_day_start", "Start time"), ("work_day_end", "End time")):
            norm = normalize_hhmm(self.setting_vars[key].get())
            if norm is None:
                errors.append(f"{label}: HH:MM")
                self.setting_spinboxes[key].configure(highlightbackground=PALETTE["red"])
            else:
                values[key] = norm
                self.setting_vars[key].set(norm)
        if (
            not errors
            and self.bool_vars["working_hours_enabled"].get()
            and values["work_day_start"] == values["work_day_end"]
        ):
            errors.append("Working hours: start and end are the same")
            for key in ("work_day_start", "work_day_end"):
                self.setting_spinboxes[key].configure(highlightbackground=PALETTE["red"])
        if errors:
            self._flash_status("Please fix: " + ";  ".join(errors), PALETTE["red"], ms=8000)
            return
        for key in self.BOOL_FIELDS:
            values[key] = bool(self.bool_vars[key].get())
        values["ignore_call_apps"] = ", ".join(
            a.strip() for a in self.var_ignore_apps.get().split(",") if a.strip()
        )

        new_s = AppSettings(**values).clamped()
        self.engine.apply_settings(new_s)
        self.settings = self.engine.settings
        self._busy_cache = (float("-inf"), None)
        self._btn_state_key = ()
        self._sync_settings_form()
        self._refresh_all_views()
        self._flash_status("Settings saved ✓", PALETTE["green"])

    def _fill_settings_form(self, src: AppSettings) -> None:
        for key, var in self.setting_vars.items():
            var.set(str(getattr(src, key)))
        for key, bvar in self.bool_vars.items():
            bvar.set(bool(getattr(src, key)))
        self.var_ignore_apps.set(src.ignore_call_apps)

    def _sync_settings_form(self) -> None:
        self._fill_settings_form(self.settings)  # show the values as actually stored

    def _on_restore_defaults(self) -> None:
        self._fill_settings_form(AppSettings())
        self._flash_status("Defaults filled in — click Save to apply.", PALETTE["amber"], ms=6000)

    def _refresh_startup_btn(self) -> None:
        self.startup_btn.configure(
            text="Don't start with Windows" if is_startup_enabled() else "Start with Windows (in the tray)"
        )

    def _on_toggle_startup(self) -> None:
        currently = is_startup_enabled()
        ok, msg = set_startup_enabled(not currently)
        self._refresh_startup_btn()
        if ok:
            self._flash_status(
                "Startup enabled ✓" if not currently else "Removed from Startup ✓", PALETTE["green"]
            )
        else:
            messagebox.showwarning("WalkGuard Startup", msg)

    def _on_export_csv(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Export WalkGuard Analytics to CSV",
            defaultextension=".csv",
            initialfile=f"walkguard_export_{dt.date.today().isoformat()}.csv",
            filetypes=[("CSV Files", "*.csv")],
        )
        if not path:
            return
        try:
            count = self.db.export_csv(Path(path))
        except PermissionError:
            messagebox.showerror(
                "Export Failed",
                f"Couldn't write to:\n{path}\n\nIf the file is open in Excel, close it and try again.",
            )
            return
        except OSError as exc:
            messagebox.showerror("Export Failed", f"Couldn't write to:\n{path}\n\n{exc}")
            return
        messagebox.showinfo("Export Complete", f"Exported {plural(count, 'tracked event')} to:\n{path}")

    def _on_open_data_folder(self) -> None:
        folder = self.db.db_path.parent
        try:
            if IS_WINDOWS:
                os.startfile(str(folder))  # type: ignore[attr-defined]
            else:
                messagebox.showinfo("WalkGuard Data", str(folder))
        except Exception:
            messagebox.showinfo("WalkGuard Data", f"Your data is stored in:\n{folder}")

    # ---- updates

    def _render_update_state(self) -> None:
        """Draw the updater's state: Settings card and header button."""
        u = self.updater
        version = u.release.version if u.release else ""
        text, color = self._update_result
        button, primary = "Check for Updates", False
        if u.state == updates.CHECKING:
            text, color, button = "Checking for updates…", PALETTE["muted"], "Checking…"
        elif u.state == updates.CURRENT:
            checked = (u.checked_at or dt.datetime.now()).strftime("%d %b, %H:%M")
            text, color = f"You have the latest version. Last checked: {checked}.", PALETTE["green"]
        elif u.state == updates.AVAILABLE:
            text, color, primary = f"Version {version} is available.", PALETTE["green"], True
            button = "Update and Restart" if updates.can_self_update() else "Open Download Page"
        elif u.state == updates.DOWNLOADING:
            text, color = f"Downloading version {version}… {u.percent}%", PALETTE["muted"]
            button = "Downloading…"
        elif u.state == updates.READY:
            text = f"Version {version} is downloaded. WalkGuard restarts to finish; your timer is kept."
            color, button, primary = PALETTE["green"], "Restart to Update", True
        elif u.state == updates.INSTALLING:
            text = f"Getting version {version} ready… Windows may scan it first, which can take a minute."
            color, button = PALETTE["muted"], "Updating…"
        if u.error:
            text, color = u.error, PALETTE["amber"]
        self.update_status_lbl.configure(text=text or "Updates are published on GitHub.", fg=color or PALETTE["muted"])
        self.update_btn.configure(text=button, state="disabled" if u.busy else "normal")
        if primary:
            _style_button(self.update_btn, PALETTE["green"], DARK_TEXT)
        else:
            _style_button(self.update_btn, PALETTE["surface_alt"], PALETTE["text"])
        if version:
            self.whats_new_btn.pack(side="right", padx=(0, 8), after=self.update_btn)
            self.header_update_btn.configure(text=f"Update to {version}")
            self.header_update_btn.pack(side="right", padx=4)
        else:
            self.whats_new_btn.pack_forget()
            self.header_update_btn.pack_forget()

    def _show_update_card(self) -> None:
        self._restore_from_tray()
        self._switch_tab("settings")
        self.root.update_idletasks()
        self.settings_canvas.yview_moveto(1.0)

    def _on_tray_update(self) -> None:
        self._show_update_card()
        if self.updater.release is None:
            self._on_update_button()

    def _on_whats_new(self) -> None:
        self._open_web_page(self.updater.release.page if self.updater.release else updates.RELEASES_PAGE)

    def _open_web_page(self, url: str) -> None:
        if not webbrowser.open(url):
            messagebox.showinfo("WalkGuard", f"Open this page in your browser:\n{url}")

    def _on_update_button(self) -> None:
        u = self.updater
        if u.state == updates.READY:
            self._install_update()
        elif u.state == updates.AVAILABLE:
            if updates.can_self_update():
                u.download(on_ready=self._on_update_downloaded)
            else:
                self._on_whats_new()
        else:
            self._update_result = ("", "")
            u.check(self._on_update_checked)

    def _on_update_checked(self, ok: bool) -> None:
        if ok:
            self.db.set_meta("last_update_check", str(time.time()))

    def _auto_check_updates(self) -> None:
        if self._quitting:
            return
        self.root.after(3600_000, self._auto_check_updates)
        if not self.settings.auto_update_check or self.updater.busy or self.updater.state == updates.READY:
            return
        try:
            since = time.time() - float(self.db.get_meta("last_update_check") or 0)
        except ValueError:
            since = -1.0
        if 0 <= since < updates.CHECK_INTERVAL_SECONDS:
            return  # (a negative age means the clock was set back: check again)

        def _done(ok: bool) -> None:
            self._on_update_checked(ok)
            release = self.updater.release
            # Mention each version once; after that the header button is enough.
            if release and self.db.get_meta("update_notified") != release.version:
                self.db.set_meta("update_notified", release.version)
                self._send_win11_notification(
                    f"WalkGuard {release.version} is available",
                    "Open WalkGuard and click the green Update button when it suits you.",
                )

        self.updater.check(_done, quiet=True)

    def _on_update_downloaded(self) -> None:
        # The user already asked for "Update and Restart", but never cut off something in progress.
        if (
            self.engine.state in TIMER_STATES
            and self._active_popup is None
            and not self._has_unsaved_settings()
        ):
            self._install_update()

    def _install_update(self) -> None:
        if self.engine.is_walk_in_progress():
            messagebox.showinfo("WalkGuard", "A walk is being monitored right now. Update when it's finished.")
            return
        if self._has_unsaved_settings() and not messagebox.askyesno(
            "Unsaved settings", "Your changed settings aren't saved yet and will be lost.\n\nUpdate anyway?",
            icon="warning",
        ):
            return
        if self.updater.release is None:
            return
        self.db.set_meta("update_pending", self.updater.release.version)

        def _done(started: bool) -> None:
            if started:
                self._shut_down()
            else:
                self.db.set_meta("update_pending", None)

        self.updater.install(_done)

    def _finish_last_update(self) -> None:
        """First start after an update: say how it went and clear the used installer."""
        pending = self.db.get_meta("update_pending")
        if pending is None:
            return
        self.db.set_meta("update_pending", None)
        if updates.is_newer(pending, APP_VERSION):
            log_error(f"Update to {pending} did not install; details in {self.updater.folder / 'install.log'}")
            title = f"WalkGuard {pending} wasn't installed"
            self._update_result = (f"The update to {pending} didn't finish. You can try again.", PALETTE["amber"])
            body = "You're still on the version you had. You can try again from Settings."
        else:
            updates.clean_downloads(self.updater.folder)
            title = f"WalkGuard is now version {APP_VERSION}"
            self._update_result = (f"Updated to {APP_VERSION} ✓", PALETTE["green"])
            body = "Your timer, settings and history were kept."
        self._render_update_state()
        self.root.after(1500, lambda: self._send_win11_notification(title, body))

    # ---- mini pill

    def _open_mini_mode(self) -> None:
        if self._mini_window is not None and self._mini_window.winfo_exists():
            self._mini_window.deiconify()
            self._mini_window.lift()
            return
        self.root.withdraw()
        mini = tk.Toplevel(self.root)
        mini.title("WalkGuard")
        mini.configure(bg=PALETTE["surface"])
        mini.attributes("-topmost", True)
        try:
            mini.attributes("-toolwindow", True)  # slim title bar, no extra taskbar button
        except Exception:
            pass
        mini.resizable(False, False)

        frame = tk.Frame(mini, bg=PALETTE["surface"], highlightbackground=PALETTE["border"],
                         highlightcolor=PALETTE["border"], highlightthickness=1)
        frame.pack(fill="both", expand=True)

        left = tk.Frame(frame, bg=PALETTE["surface"], cursor="hand2")
        left.pack(side="left", fill="both", expand=True, padx=12, pady=8)

        self._mini_time_lbl = tk.Label(
            left, text=fmt_mmss(self.engine.remaining_seconds()), bg=PALETTE["surface"],
            fg=PALETTE["accent"], font=("Segoe UI", 16, "bold"), cursor="hand2",
        )
        self._mini_time_lbl.pack(anchor="w")

        self._mini_state_lbl = tk.Label(
            left, text="WORKING", bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 7, "bold"), cursor="hand2",
        )
        self._mini_state_lbl.pack(anchor="w")
        for w in (left, self._mini_time_lbl, self._mini_state_lbl):
            w.bind("<Double-Button-1>", lambda _e: self._restore_from_tray())

        make_flat_button(
            frame, "Open", PALETTE["surface_alt"], PALETTE["text"], self._restore_from_tray, padx=10, pady=6
        ).pack(side="right", padx=10)

        mini.update_idletasks()
        w = max(self.px(220), mini.winfo_reqwidth())
        h = mini.winfo_reqheight()
        sw = mini.winfo_screenwidth()
        mini.geometry(f"{w}x{h}+{sw - w - self.px(24)}+{self.px(24)}")

        mini.protocol("WM_DELETE_WINDOW", self._restore_from_tray)
        apply_win11_dark_titlebar(mini)
        self._mini_window = mini
        self._render_timer_ring()

    def _fit_mini_window(self) -> None:
        """Widen the pill when its text needs it (never narrower than the default)."""
        mini = self._mini_window
        if mini is None:
            return
        want = max(self.px(220), mini.winfo_reqwidth())
        have = mini.winfo_width()
        if have > 1 and want != have:
            # Keep the right edge where the user put it.
            mini.geometry(f"{want}x{mini.winfo_reqheight()}+{mini.winfo_x() - (want - have)}+{mini.winfo_y()}")

    def run(self) -> None:
        self.root.mainloop()


def self_test() -> int:
    """Used by the release build: 0 if everything the packaged app needs is really in it."""
    global SHOW_EVENT_NAME
    SHOW_EVENT_NAME += "_selftest"  # never talk to a copy that is really running
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        os.environ[DATA_DIR_ENV] = tmp
        try:
            if Image is None or ImageTk is None or pystray is None:
                raise RuntimeError("Pillow or pystray is missing")
            ssl.create_default_context()
            app = WalkGuardApp(start_minimized=True)
            app.root.update()
            app._quit_completely()
            if _log_path().exists():
                raise RuntimeError(_log_path().read_text(encoding="utf-8"))
        except Exception:
            print(traceback.format_exc(), file=sys.stderr)
            return 1
    return 0


def main() -> None:
    # A --noconsole build has no stdout/stderr; anything writing there would crash.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")

    parser = argparse.ArgumentParser(description="WalkGuard Windows 11 App")
    parser.add_argument("--minimized", action="store_true", help="Start minimized in system tray")
    parser.add_argument("--self-test", action="store_true", help="Check that this build works, then exit")
    args, _ = parser.parse_known_args()

    if tk is None:
        print("Tkinter is not available in this Python environment.", file=sys.stderr)
        sys.exit(1)

    if args.self_test:
        sys.exit(self_test())

    enable_windows_dpi_awareness()
    acquired, mutex_handle, signalled = become_or_signal_instance()
    if not acquired:
        # The running copy brings itself to the front; only explain if it didn't react.
        if signalled:
            return
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo(
            "WalkGuard Already Running",
            "WalkGuard is already running in your system tray (bottom-right, near the clock).",
        )
        root.destroy()
        return

    show_event = create_show_event()
    try:
        app = WalkGuardApp(start_minimized=args.minimized)
        close_handle(show_event)  # the app's own listener holds it from here on
        show_event = None
        app.run()
    except Exception:
        log_error(f"Fatal error\n{traceback.format_exc()}")
        try:
            r = tk.Tk()
            r.withdraw()
            messagebox.showerror(
                "WalkGuard couldn't start",
                f"{sys.exc_info()[1]}\n\nDetails were saved to:\n{_log_path()}",
            )
            r.destroy()
        except Exception:
            pass
    finally:
        close_handle(show_event)
        close_handle(mutex_handle)


if __name__ == "__main__":
    main()
