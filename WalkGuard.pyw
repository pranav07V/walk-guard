#!/usr/bin/env python3
"""
WalkGuard — Windows 11 Walk Reminder & Honesty Tracker
------------------------------------------------------
Reminds you to take a 15-minute walk every 30 minutes, monitors real Windows
keyboard/mouse activity to verify honest walking, waits for your return before
resetting the 30-minute work timer, and tracks everything in a GitHub-style
daily heatmap and honesty analytics dashboard.

Zero external dependencies beyond Python 3.11 standard library (uses Pillow if
available for crisp window icons, falls back gracefully otherwise).
"""

from __future__ import annotations

import csv
import ctypes
import datetime as dt
import math
import os
import platform
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:
    tk = None  # Allows headless unit testing of engine & storage on non-GUI hosts

IS_WINDOWS = platform.system() == "Windows"

if IS_WINDOWS:
    try:
        import winsound
    except ImportError:
        winsound = None
else:
    winsound = None


# =============================================================================
# Windows 11 Native Utilities (Idle Time, Dark Titlebar, DPI, Startup Shortcut)
# =============================================================================

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("dwTime", ctypes.c_uint),
    ]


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


def apply_win11_dark_titlebar(window: "tk.Misc") -> None:
    """Apply native Windows 11 dark title bar and rounded corners via DWM."""
    if not IS_WINDOWS:
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        if not hwnd:
            hwnd = window.winfo_id()
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win11 / Win10 20H1+)
        value = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 20, ctypes.byref(value), ctypes.sizeof(value)
        )
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2
        corner = ctypes.c_int(2)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner)
        )
    except Exception:
        pass


def get_system_idle_seconds() -> float:
    """Return seconds elapsed since the last keyboard or mouse input on Windows."""
    if not IS_WINDOWS:
        return 0.0
    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            # GetTickCount is 32-bit matching dwTime; handle 49.7-day wraparound cleanly
            tick = ctypes.windll.kernel32.GetTickCount()
            elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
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
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            p = Path(base) / "WalkGuard"
            p.mkdir(parents=True, exist_ok=True)
            return p
    p = Path.home() / ".walkguard"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_startup_shortcut_path() -> Optional[Path]:
    if not IS_WINDOWS:
        return None
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "WalkGuard.vbs"


def is_startup_enabled() -> bool:
    p = get_startup_shortcut_path()
    return bool(p and p.exists())


def set_startup_enabled(enable: bool) -> Tuple[bool, str]:
    """Create or remove a silent VBS launcher in the user's Windows Startup folder."""
    p = get_startup_shortcut_path()
    if p is None:
        return False, "Windows Startup folder is only available on Windows."
    try:
        if enable:
            script_path = Path(__file__).resolve()
            py_exe = Path(sys.executable)
            pyw_exe = py_exe.with_name("pythonw.exe")
            launcher_exe = str(pyw_exe if pyw_exe.exists() else py_exe)
            vbs = (
                'Set WshShell = CreateObject("WScript.Shell")\n'
                f'WshShell.Run """{launcher_exe}"" ""{script_path}""", 0, False\n'
            )
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(vbs, encoding="utf-8")
            return True, f"Added WalkGuard to Windows Startup ({p.name})."
        else:
            if p.exists():
                p.unlink()
            return True, "Removed WalkGuard from Windows Startup."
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
    demo_mode: bool = False

    def effective_work_seconds(self) -> int:
        return 12 if self.demo_mode else max(1, self.work_minutes) * 60

    def effective_walk_seconds(self) -> int:
        return 18 if self.demo_mode else max(1, self.walk_minutes) * 60

    def effective_snooze_seconds(self) -> int:
        return 10 if self.demo_mode else max(1, self.snooze_minutes) * 60

    def effective_grace_seconds(self) -> int:
        return 4 if self.demo_mode else max(0, self.grace_seconds)

    def effective_cheat_threshold_seconds(self) -> int:
        return 4 if self.demo_mode else max(3, self.cheat_threshold_seconds)


# Event outcome constants
OUTCOME_HONEST_WALK = "honest_walk"
OUTCOME_SELF_REPORTED_WALK = "self_reported_walk"
OUTCOME_BROKEN_PROMISE = "broken_promise"          # Said "I'll do it now" but used laptop
OUTCOME_SNOOZE_REQUESTED = "snooze_requested"      # Asked for +15m more time
OUTCOME_SNOOZE_DECLINED = "snooze_declined"        # After +15m snooze, said "No, I didn't"
OUTCOME_SKIPPED = "skipped"                        # Skipped directly at initial prompt
OUTCOME_UNDONE_WALK = "undone_walk"                # User honestly undid an auto-verified walk


class WalkDatabase:
    """SQLite storage for walk sessions, snoozes, honesty analytics, and settings."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path else (get_app_data_dir() / "walkguard.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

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
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_events_date ON events(date_str)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

    # --- Settings ---

    def load_settings(self) -> AppSettings:
        defaults = AppSettings()
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        data = {r["key"]: r["value"] for r in rows}

        def _int(k: str, d: int) -> int:
            try:
                return int(data[k])
            except Exception:
                return d

        def _bool(k: str, d: bool) -> bool:
            if k not in data:
                return d
            return data[k].lower() in ("1", "true", "yes")

        return AppSettings(
            work_minutes=_int("work_minutes", defaults.work_minutes),
            walk_minutes=_int("walk_minutes", defaults.walk_minutes),
            snooze_minutes=_int("snooze_minutes", defaults.snooze_minutes),
            grace_seconds=_int("grace_seconds", defaults.grace_seconds),
            cheat_threshold_seconds=_int("cheat_threshold_seconds", defaults.cheat_threshold_seconds),
            sound_enabled=_bool("sound_enabled", defaults.sound_enabled),
            always_on_top_popups=_bool("always_on_top_popups", defaults.always_on_top_popups),
            demo_mode=_bool("demo_mode", defaults.demo_mode),
        )

    def save_settings(self, s: AppSettings) -> None:
        pairs = {
            "work_minutes": str(s.work_minutes),
            "walk_minutes": str(s.walk_minutes),
            "snooze_minutes": str(s.snooze_minutes),
            "grace_seconds": str(s.grace_seconds),
            "cheat_threshold_seconds": str(s.cheat_threshold_seconds),
            "sound_enabled": "1" if s.sound_enabled else "0",
            "always_on_top_popups": "1" if s.always_on_top_popups else "0",
            "demo_mode": "1" if s.demo_mode else "0",
        }
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                list(pairs.items()),
            )

    # --- Logging Events ---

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

    def convert_walk_to_undone(self, event_id: int) -> None:
        """If user honestly says 'Actually I didn't walk', flip it to broken_promise."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE events SET outcome = ?, notes = ? WHERE id = ?",
                (
                    OUTCOME_BROKEN_PROMISE,
                    "Self-corrected: didn't actually walk (was idle at screen)",
                    int(event_id),
                ),
            )

    # --- Queries for Heatmap & Analytics ---

    def get_daily_heatmap_data(
        self, days: int = 182, end_date: Optional[dt.date] = None
    ) -> Dict[str, Dict[str, int]]:
        """Return per-day counts for the last `days` days keyed by YYYY-MM-DD."""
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
        return result

    def get_analytics_summary(self, today: Optional[dt.date] = None) -> Dict[str, Any]:
        """Compute comprehensive honesty, snooze, streak, and 14-day breakdown stats."""
        ref_today = today or dt.date.today()
        today_str = ref_today.isoformat()

        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY created_at DESC").fetchall()

        totals = {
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

        # Honesty rate: of the times you said "I'll do it now", how often did you actually walk?
        total_verified_walks = totals["honest_walks"]
        commitments = total_verified_walks + totals["broken_promises"]
        honesty_rate = (total_verified_walks / commitments * 100.0) if commitments > 0 else 100.0

        # Average minutes before caving on broken promises
        avg_cave_min = (
            (sum(cave_elapsed_list) / len(cave_elapsed_list)) / 60.0
            if cave_elapsed_list
            else 0.0
        )

        # Streaks (consecutive days with >= 1 walk)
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

        # 14-day daily chart data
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
                    "SELECT * FROM events WHERE date_str = ? ORDER BY created_at DESC LIMIT ?",
                    (date_filter, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def export_csv(self, target_path: Path) -> int:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY created_at DESC").fetchall()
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
        with open(target_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            for r in rows:
                writer.writerow([r[h] for h in headers])
        return len(rows)


# =============================================================================
# Core Walk State Machine (Pure Logic — Independently Testable)
# =============================================================================

STATE_WORK = "WORK"
STATE_PROMPT_INITIAL = "PROMPT_INITIAL"
STATE_SNOOZE = "SNOOZE"
STATE_PROMPT_AFTER_SNOOZE = "PROMPT_AFTER_SNOOZE"
STATE_WALK_MONITORING = "WALK_MONITORING"
STATE_AWAITING_RETURN = "AWAITING_RETURN"
STATE_CAUGHT = "CAUGHT"


class WalkEngine:
    """
    Deterministic, wall-clock-resilient state machine for WalkGuard.
    Handles:
      - 30m work timer → reminder prompt
      - "Later" → 15m snooze → post-snooze prompt → walk / no (reset 30m) / snooze again
      - "I'll do it now" → 15m honesty monitor (grace period + active input detection)
      - Sleep / screen-lock resilience via wall-clock timestamps
      - Wait for user return after 15m walk before resetting 30m work timer
    """

    def __init__(
        self,
        db: WalkDatabase,
        settings: AppSettings,
        *,
        clock: Callable[[], float] = time.time,
        idle_provider: Callable[[], float] = get_system_idle_seconds,
    ) -> None:
        self.db = db
        self.settings = settings
        self.clock = clock
        self.idle_provider = idle_provider

        self.state: str = STATE_WORK
        self.paused: bool = False
        self._pause_remaining: float = 0.0

        self.phase_started_at: float = self.clock()
        self.phase_duration: float = float(self.settings.effective_work_seconds())
        self.phase_end_at: float = self.phase_started_at + self.phase_duration

        # Tracking across a single walk cycle
        self.current_snooze_count: int = 0
        self.active_seconds_during_walk: float = 0.0
        self.last_tick_at: float = self.clock()
        self.last_walk_event_id: Optional[int] = None
        self.last_caught_info: Dict[str, Any] = {}
        self.last_return_info: Dict[str, Any] = {}

    def apply_settings(self, new_settings: AppSettings) -> None:
        old_demo = self.settings.demo_mode
        self.settings = new_settings
        self.db.save_settings(new_settings)
        # If demo mode toggled while in WORK or SNOOZE, reset current timer cleanly
        if old_demo != new_settings.demo_mode and self.state in (STATE_WORK, STATE_SNOOZE):
            self.start_work_timer()

    def start_work_timer(self) -> None:
        now = self.clock()
        self.state = STATE_WORK
        self.paused = False
        self.current_snooze_count = 0
        self.active_seconds_during_walk = 0.0
        self.phase_started_at = now
        self.phase_duration = float(self.settings.effective_work_seconds())
        self.phase_end_at = now + self.phase_duration
        self.last_tick_at = now

    def toggle_pause(self) -> bool:
        if self.state not in (STATE_WORK, STATE_SNOOZE):
            return False
        now = self.clock()
        if not self.paused:
            self._pause_remaining = max(0.0, self.phase_end_at - now)
            self.paused = True
        else:
            self.phase_end_at = now + self._pause_remaining
            self.paused = False
            self.last_tick_at = now
        return self.paused

    def trigger_prompt_now(self) -> str:
        """Manually trigger the walk reminder prompt (great for testing or early walk)."""
        self.paused = False
        self.state = STATE_PROMPT_INITIAL
        return "show_initial_prompt"

    def choose_walk_now(self) -> None:
        """User clicked 'I'll do it now' — start 15-min laptop usage monitoring."""
        now = self.clock()
        self.state = STATE_WALK_MONITORING
        self.paused = False
        self.active_seconds_during_walk = 0.0
        self.phase_started_at = now
        self.phase_duration = float(self.settings.effective_walk_seconds())
        self.phase_end_at = now + self.phase_duration
        self.last_tick_at = now
        self.last_walk_event_id = None

    def choose_snooze_later(self) -> None:
        """User clicked 'Later (+15 min)' — log snooze request & start 15m snooze timer."""
        now = self.clock()
        self.current_snooze_count += 1
        self.db.log_event(
            OUTCOME_SNOOZE_REQUESTED,
            from_snooze=self.current_snooze_count > 1,
            snooze_count=self.current_snooze_count,
            notes=f"Requested +{self.settings.snooze_minutes}m extension (#{self.current_snooze_count})",
        )
        self.state = STATE_SNOOZE
        self.paused = False
        self.phase_started_at = now
        self.phase_duration = float(self.settings.effective_snooze_seconds())
        self.phase_end_at = now + self.phase_duration
        self.last_tick_at = now

    def choose_skip_initial(self) -> None:
        """User skipped directly from the initial reminder."""
        self.db.log_event(
            OUTCOME_SKIPPED,
            from_snooze=False,
            snooze_count=0,
            notes="Skipped walk at initial reminder",
        )
        self.start_work_timer()

    def choose_snooze_declined(self) -> None:
        """After 15m snooze, user said 'No, I didn't' — log it and reset 30m work timer."""
        self.db.log_event(
            OUTCOME_SNOOZE_DECLINED,
            from_snooze=True,
            snooze_count=self.current_snooze_count,
            notes=f"Asked for +{self.settings.snooze_minutes}m (x{self.current_snooze_count}), then declined walk",
        )
        self.start_work_timer()

    def choose_already_walked_during_snooze(self) -> None:
        """After 15m snooze, user says they already walked during that window."""
        self.db.log_event(
            OUTCOME_SELF_REPORTED_WALK,
            from_snooze=True,
            snooze_count=self.current_snooze_count,
            away_seconds=self.settings.effective_walk_seconds(),
            notes="Self-reported walking during snooze extension",
        )
        self.start_work_timer()

    def undo_last_walk(self) -> bool:
        """User honestly corrects an auto-verified walk (e.g., watched a video hands-free)."""
        if self.last_walk_event_id is not None:
            self.db.convert_walk_to_undone(self.last_walk_event_id)
            self.last_walk_event_id = None
            return True
        return False

    def confirm_return_manually(self) -> Optional[Dict[str, Any]]:
        """User manually clicks 'I'm Back' while in AWAITING_RETURN."""
        if self.state != STATE_AWAITING_RETURN:
            return None
        return self._complete_return(self.clock())

    def _complete_return(self, now: float) -> Dict[str, Any]:
        total_away = max(int(self.phase_duration), int(now - self.phase_started_at))
        if self.last_walk_event_id is not None:
            self.db.update_event_away_seconds(self.last_walk_event_id, total_away)
        info = {
            "away_seconds": total_away,
            "event_id": self.last_walk_event_id,
            "from_snooze": self.current_snooze_count > 0,
        }
        self.last_return_info = info
        self.start_work_timer()
        return info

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

    def tick(self) -> Optional[str]:
        """
        Advance the state machine by one tick (called ~1/sec).
        Returns an UI event string when a dialog/notification should fire:
          - 'show_initial_prompt'
          - 'show_snooze_prompt'
          - 'caught_using_laptop'
          - 'walk_verified_waiting_return'
          - 'user_returned_reset_work'
        """
        now = self.clock()
        dt_sec = max(0.0, now - self.last_tick_at)
        self.last_tick_at = now

        if self.paused:
            return None

        if self.state == STATE_WORK:
            if now >= self.phase_end_at:
                self.state = STATE_PROMPT_INITIAL
                return "show_initial_prompt"
            return None

        if self.state == STATE_SNOOZE:
            if now >= self.phase_end_at:
                self.state = STATE_PROMPT_AFTER_SNOOZE
                return "show_snooze_prompt"
            return None

        if self.state == STATE_WALK_MONITORING:
            elapsed = now - self.phase_started_at
            grace = self.settings.effective_grace_seconds()
            cheat_threshold = self.settings.effective_cheat_threshold_seconds()

            # Check if wall-clock walk target reached (handles sleep/hibernate seamlessly!)
            if now >= self.phase_end_at:
                self.last_walk_event_id = self.db.log_event(
                    OUTCOME_HONEST_WALK,
                    from_snooze=self.current_snooze_count > 0,
                    snooze_count=self.current_snooze_count,
                    away_seconds=int(elapsed),
                    active_seconds=int(self.active_seconds_during_walk),
                    elapsed_seconds=int(elapsed),
                    notes="Honest walk verified (laptop stayed idle)",
                )
                self.state = STATE_AWAITING_RETURN
                return "walk_verified_waiting_return"

            # After grace period, monitor real keyboard/mouse activity
            # Ignore huge dt_sec spikes (>5s) caused by system sleep/resume — that was idle!
            if elapsed > grace and dt_sec <= 5.0:
                idle_sec = self.idle_provider()
                if idle_sec < 2.0:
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
                        return "caught_using_laptop"
            return None

        if self.state == STATE_AWAITING_RETURN:
            # Wait for real keyboard/mouse input to detect user returning to laptop
            idle_sec = self.idle_provider()
            if idle_sec < 2.0:
                self._complete_return(now)
                return "user_returned_reset_work"
            return None

        return None


# =============================================================================
# Modern Windows 11 Dark UI Palette & Helpers
# =============================================================================

PALETTE = {
    "bg": "#0D1017",
    "surface": "#161B26",
    "surface_alt": "#1E2534",
    "border": "#283144",
    "text": "#ECF2FF",
    "muted": "#8B97B0",
    "accent": "#38BDF8",      # Sky blue (Work timer)
    "green": "#22C55E",       # Emerald (Honest walk)
    "green_dim": "#14532D",
    "amber": "#F59E0B",       # Amber (Snooze / Later)
    "red": "#EF4444",         # Coral red (Broken promise / Declined)
    "purple": "#A78BFA",      # Violet (Awaiting return)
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


def _create_app_icon_photo() -> Optional["tk.PhotoImage"]:
    """Generate a crisp in-memory emerald ring icon using Pillow if installed."""
    try:
        from PIL import Image, ImageDraw, ImageTk

        size = 64
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.ellipse((4, 4, size - 4, size - 4), fill=(22, 27, 38, 255), outline=(34, 197, 94, 255), width=5)
        draw.ellipse((20, 20, size - 20, size - 20), fill=(56, 189, 248, 255))
        return ImageTk.PhotoImage(img)
    except Exception:
        return None


# =============================================================================
# Sleek Always-On-Top Popup Dialogs
# =============================================================================

class WalkPopup(tk.Toplevel if tk else object):
    """Centered, dark-styled Windows 11 popup for reminders, caught alerts, and return."""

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
    ) -> None:
        super().__init__(parent)
        self.title(title)
        self.configure(bg=PALETTE["bg"])
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", lambda: None)  # Force an intentional choice

        if always_on_top:
            self.attributes("-topmost", True)

        outer = tk.Frame(self, bg=PALETTE["surface"], highlightbackground=badge_color, highlightthickness=1)
        outer.pack(fill="both", expand=True, padx=16, pady=16)

        tk.Label(
            outer,
            text=badge.upper(),
            bg=badge_color,
            fg="#0B0F17",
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
            wraplength=420,
            justify="left",
        ).pack(anchor="w", padx=22, pady=(0, 8))

        tk.Label(
            outer,
            text=body,
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 10),
            wraplength=420,
            justify="left",
        ).pack(anchor="w", padx=22, pady=(0, 20))

        btn_frame = tk.Frame(outer, bg=PALETTE["surface"])
        btn_frame.pack(fill="x", padx=22, pady=(0, 20))

        for label, color, callback in buttons:
            fg = "#0B0F17" if color in (PALETTE["green"], PALETTE["amber"], PALETTE["accent"]) else PALETTE["text"]

            def _make_cmd(cb: Callable[[], None]) -> Callable[[], None]:
                def _run() -> None:
                    self.destroy()
                    cb()
                return _run

            b = tk.Button(
                btn_frame,
                text=label,
                bg=color,
                fg=fg,
                activebackground=color,
                activeforeground=fg,
                relief="flat",
                bd=0,
                cursor="hand2",
                font=("Segoe UI", 10, "bold"),
                padx=14,
                pady=10,
                command=_make_cmd(callback),
            )
            b.pack(fill="x", pady=4)

        self.update_idletasks()
        w = max(480, self.winfo_reqwidth())
        h = self.winfo_reqheight()
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        x = (sw - w) // 2
        y = (sh - h) // 2 - 40
        self.geometry(f"{w}x{h}+{x}+{y}")
        apply_win11_dark_titlebar(self)
        self.lift()
        self.focus_force()


# =============================================================================
# Main Windows 11 Application
# =============================================================================

class WalkGuardApp:
    def __init__(self) -> None:
        enable_windows_dpi_awareness()
        self.db = WalkDatabase()
        self.settings = self.db.load_settings()
        self.engine = WalkEngine(self.db, self.settings)

        self.root = tk.Tk()
        self.root.title("WalkGuard — Walk Reminder & Honesty Tracker")
        self.root.configure(bg=PALETTE["bg"])
        self.root.geometry("960x680")
        self.root.minsize(840, 600)

        self._icon_photo = _create_app_icon_photo()
        if self._icon_photo:
            self.root.iconphoto(True, self._icon_photo)

        self._active_popup: Optional[WalkPopup] = None
        self._mini_window: Optional[tk.Toplevel] = None
        self._mini_time_lbl: Optional[tk.Label] = None
        self._mini_state_lbl: Optional[tk.Label] = None
        self._selected_heatmap_date: Optional[str] = None
        self._heatmap_cells: List[Tuple[int, str, Dict[str, int]]] = []
        self._current_tab: str = "timer"

        self._configure_ttk_styles()
        self._build_layout()
        apply_win11_dark_titlebar(self.root)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._refresh_all_views()
        self._schedule_tick()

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
            rowheight=28,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Dark.Treeview.Heading",
            background=PALETTE["surface_alt"],
            foreground=PALETTE["muted"],
            borderwidth=0,
            font=("Segoe UI", 9, "bold"),
        )
        style.map("Dark.Treeview", background=[("selected", PALETTE["border"])])

    def _build_layout(self) -> None:
        # Top Header
        header = tk.Frame(self.root, bg=PALETTE["surface"], height=58)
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
            fg="#0B0F17",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=3,
        )
        self.header_status_pill.pack(side="left", padx=12)

        self.demo_badge = tk.Label(
            left_h,
            text="DEMO MODE (FAST TIMERS)",
            bg=PALETTE["amber"],
            fg="#0B0F17",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=3,
        )

        right_h = tk.Frame(header, bg=PALETTE["surface"])
        right_h.pack(side="right", padx=16)

        self._make_btn(
            right_h,
            "Mini Pill Mode",
            PALETTE["surface_alt"],
            PALETTE["text"],
            self._open_mini_mode,
            padx=12,
            pady=6,
        ).pack(side="right", padx=4)

        # Navigation Bar
        nav = tk.Frame(self.root, bg=PALETTE["bg"])
        nav.pack(fill="x", padx=20, pady=(12, 6))

        self.nav_buttons: Dict[str, tk.Button] = {}
        tabs = [
            ("timer", "Timer & Monitor"),
            ("heatmap", "Daily Heatmap"),
            ("analytics", "Honesty Analytics"),
            ("history", "History & Settings"),
        ]
        for key, label in tabs:
            btn = tk.Button(
                nav,
                text=label,
                bg=PALETTE["surface"],
                fg=PALETTE["muted"],
                activebackground=PALETTE["surface_alt"],
                activeforeground=PALETTE["text"],
                relief="flat",
                bd=0,
                cursor="hand2",
                font=("Segoe UI", 10, "bold"),
                padx=16,
                pady=8,
                command=lambda k=key: self._switch_tab(k),
            )
            btn.pack(side="left", padx=(0, 8))
            self.nav_buttons[key] = btn

        # Content Stack
        self.content_area = tk.Frame(self.root, bg=PALETTE["bg"])
        self.content_area.pack(fill="both", expand=True, padx=20, pady=(6, 18))

        self.pages: Dict[str, tk.Frame] = {
            "timer": tk.Frame(self.content_area, bg=PALETTE["bg"]),
            "heatmap": tk.Frame(self.content_area, bg=PALETTE["bg"]),
            "analytics": tk.Frame(self.content_area, bg=PALETTE["bg"]),
            "history": tk.Frame(self.content_area, bg=PALETTE["bg"]),
        }

        self._build_timer_page(self.pages["timer"])
        self._build_heatmap_page(self.pages["heatmap"])
        self._build_analytics_page(self.pages["analytics"])
        self._build_history_settings_page(self.pages["history"])

        self._switch_tab("timer")

    def _make_btn(
        self,
        parent: tk.Misc,
        text: str,
        bg: str,
        fg: str,
        cmd: Callable[[], None],
        padx: int = 16,
        pady: int = 9,
    ) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            bg=bg,
            fg=fg,
            activebackground=bg,
            activeforeground=fg,
            relief="flat",
            bd=0,
            cursor="hand2",
            font=("Segoe UI", 9, "bold"),
            padx=padx,
            pady=pady,
            command=cmd,
        )

    def _switch_tab(self, key: str) -> None:
        self._current_tab = key
        for k, frame in self.pages.items():
            if k == key:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()
        for k, btn in self.nav_buttons.items():
            if k == key:
                btn.configure(bg=PALETTE["surface_alt"], fg=PALETTE["text"])
            else:
                btn.configure(bg=PALETTE["surface"], fg=PALETTE["muted"])

        if key == "heatmap":
            self._render_heatmap()
        elif key == "analytics":
            self._refresh_analytics()
        elif key == "history":
            self._refresh_history_table()

    # -------------------------------------------------------------------------
    # Page 1: Timer & Honesty Monitor
    # -------------------------------------------------------------------------

    def _build_timer_page(self, parent: tk.Frame) -> None:
        top_row = tk.Frame(parent, bg=PALETTE["bg"])
        top_row.pack(fill="both", expand=True)

        # Left: Circular Timer Card
        timer_card = tk.Frame(
            top_row,
            bg=PALETTE["surface"],
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
        )
        timer_card.pack(side="left", fill="both", expand=True, padx=(0, 12))

        self.ring_canvas = tk.Canvas(
            timer_card,
            width=300,
            height=300,
            bg=PALETTE["surface"],
            highlightthickness=0,
        )
        self.ring_canvas.pack(pady=(24, 8))

        self.phase_subtitle = tk.Label(
            timer_card,
            text="Next walk reminder in 30:00",
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 10),
        )
        self.phase_subtitle.pack(pady=(0, 14))

        # Action Buttons
        btn_row = tk.Frame(timer_card, bg=PALETTE["surface"])
        btn_row.pack(pady=(0, 16))

        self.pause_btn = self._make_btn(
            btn_row, "Pause", PALETTE["surface_alt"], PALETTE["text"], self._on_toggle_pause
        )
        self.pause_btn.pack(side="left", padx=5)

        self.reset_btn = self._make_btn(
            btn_row, "Reset 30m", PALETTE["surface_alt"], PALETTE["text"], self._on_reset_work
        )
        self.reset_btn.pack(side="left", padx=5)

        self.walk_now_btn = self._make_btn(
            btn_row, "Walk Now", PALETTE["green"], "#0B0F17", self._on_manual_walk_now
        )
        self.walk_now_btn.pack(side="left", padx=5)

        self.test_prompt_btn = self._make_btn(
            btn_row, "Test Reminder", PALETTE["accent"], "#0B0F17", self._on_test_prompt
        )
        self.test_prompt_btn.pack(side="left", padx=5)

        # Return / Undo Banner (shown conditionally)
        self.banner_frame = tk.Frame(timer_card, bg=PALETTE["surface_alt"])
        self.banner_label = tk.Label(
            self.banner_frame,
            text="",
            bg=PALETTE["surface_alt"],
            fg=PALETTE["green"],
            font=("Segoe UI", 9, "bold"),
        )
        self.banner_label.pack(side="left", padx=12, pady=8)
        self.banner_action_btn = self._make_btn(
            self.banner_frame,
            "I'm Back",
            PALETTE["green"],
            "#0B0F17",
            self._on_banner_action,
            padx=10,
            pady=4,
        )
        self.banner_action_btn.pack(side="right", padx=10, pady=6)
        self._banner_mode: str = ""

        # Right: Live Honesty Monitor & Today's Stats
        side_col = tk.Frame(top_row, bg=PALETTE["bg"], width=320)
        side_col.pack(side="right", fill="y")
        side_col.pack_propagate(False)

        # Honesty Monitor Card
        mon_card = tk.Frame(
            side_col,
            bg=PALETTE["surface"],
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
        )
        mon_card.pack(fill="x", pady=(0, 12))

        tk.Label(
            mon_card,
            text="HONESTY MONITOR",
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w", padx=16, pady=(14, 6))

        self.monitor_status_lbl = tk.Label(
            mon_card,
            text="Standby — activates when you click 'I'll do it now'",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=("Segoe UI", 9),
            wraplength=280,
            justify="left",
        )
        self.monitor_status_lbl.pack(anchor="w", padx=16, pady=(0, 10))

        self.idle_live_lbl = tk.Label(
            mon_card,
            text="Laptop idle: 0s  |  Active during walk: 0s",
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 9),
        )
        self.idle_live_lbl.pack(anchor="w", padx=16, pady=(0, 8))

        self.cheat_bar_canvas = tk.Canvas(
            mon_card, width=284, height=10, bg=PALETTE["surface_alt"], highlightthickness=0
        )
        self.cheat_bar_canvas.pack(padx=16, pady=(0, 14))

        # Today Snapshot Card
        today_card = tk.Frame(
            side_col,
            bg=PALETTE["surface"],
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
        )
        today_card.pack(fill="both", expand=True)

        tk.Label(
            today_card,
            text="TODAY AT A GLANCE",
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w", padx=16, pady=(14, 10))

        self.today_stat_labels: Dict[str, tk.Label] = {}
        stat_rows = [
            ("honest", "Honest Walks", PALETTE["green"]),
            ("minutes", "Walk Minutes", PALETTE["accent"]),
            ("broken", "Said 'Now', Didn't", PALETTE["red"]),
            ("snoozes", "Asked for +15m", PALETTE["amber"]),
            ("snooze_no", "Snoozed → Said No", PALETTE["red"]),
            ("streak", "Current Streak", PALETTE["purple"]),
        ]
        for key, label, color in stat_rows:
            row = tk.Frame(today_card, bg=PALETTE["surface"])
            row.pack(fill="x", padx=16, pady=5)
            tk.Label(
                row,
                text=label,
                bg=PALETTE["surface"],
                fg=PALETTE["muted"],
                font=("Segoe UI", 9),
            ).pack(side="left")
            val_lbl = tk.Label(
                row,
                text="0",
                bg=PALETTE["surface"],
                fg=color,
                font=("Segoe UI", 11, "bold"),
            )
            val_lbl.pack(side="right")
            self.today_stat_labels[key] = val_lbl

    # -------------------------------------------------------------------------
    # Page 2: GitHub-Style Daily Heatmap
    # -------------------------------------------------------------------------

    def _build_heatmap_page(self, parent: tk.Frame) -> None:
        card = tk.Frame(
            parent,
            bg=PALETTE["surface"],
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
        )
        card.pack(fill="x", pady=(0, 12))

        top = tk.Frame(card, bg=PALETTE["surface"])
        top.pack(fill="x", padx=20, pady=(16, 6))
        tk.Label(
            top,
            text="Daily Honest Walk Heatmap (Last 26 Weeks)",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=("Segoe UI", 12, "bold"),
        ).pack(side="left")

        self.heatmap_streak_lbl = tk.Label(
            top,
            text="Streak: 0d  |  Best: 0d",
            bg=PALETTE["surface"],
            fg=PALETTE["green"],
            font=("Segoe UI", 10, "bold"),
        )
        self.heatmap_streak_lbl.pack(side="right")

        self.heatmap_canvas = tk.Canvas(
            card, height=190, bg=PALETTE["surface"], highlightthickness=0
        )
        self.heatmap_canvas.pack(fill="x", padx=20, pady=(6, 4))

        self.heatmap_tooltip_lbl = tk.Label(
            card,
            text="Hover any square to inspect that day's walks, snoozes, and broken promises. Click a square to filter details below.",
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 9),
        )
        self.heatmap_tooltip_lbl.pack(anchor="w", padx=20, pady=(4, 14))

        # Selected Day Breakdown Card
        detail_card = tk.Frame(
            parent,
            bg=PALETTE["surface"],
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
        )
        detail_card.pack(fill="both", expand=True)

        d_top = tk.Frame(detail_card, bg=PALETTE["surface"])
        d_top.pack(fill="x", padx=20, pady=(14, 8))
        self.heatmap_day_title = tk.Label(
            d_top,
            text="Today's Sessions",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=("Segoe UI", 11, "bold"),
        )
        self.heatmap_day_title.pack(side="left")

        self.day_tree = ttk.Treeview(
            detail_card,
            columns=("time", "outcome", "away", "active", "notes"),
            show="headings",
            style="Dark.Treeview",
        )
        for col, title, width in [
            ("time", "Time", 90),
            ("outcome", "Outcome", 170),
            ("away", "Away", 80),
            ("active", "Laptop Active", 100),
            ("notes", "Details", 380),
        ]:
            self.day_tree.heading(col, text=title)
            self.day_tree.column(col, width=width, anchor="w")
        self.day_tree.pack(fill="both", expand=True, padx=20, pady=(0, 14))

    def _render_heatmap(self) -> None:
        c = self.heatmap_canvas
        c.delete("all")
        self._heatmap_cells.clear()

        today = dt.date.today()
        # Align start to Monday 25 weeks ago so columns are clean Mon..Sun weeks
        days_since_monday = today.weekday()
        start_date = today - dt.timedelta(days=25 * 7 + days_since_monday)
        total_days = (today - start_date).days + 1
        data = self.db.get_daily_heatmap_data(days=total_days + 2, end_date=today)
        summary = self.db.get_analytics_summary(today=today)

        self.heatmap_streak_lbl.configure(
            text=f"Streak: {summary['current_streak']}d  |  Best: {summary['best_streak']}d"
        )

        cell_size = 18
        gap = 4
        left_pad = 44
        top_pad = 26

        # Day-of-week labels
        for idx, name in [(0, "Mon"), (2, "Wed"), (4, "Fri")]:
            y = top_pad + idx * (cell_size + gap) + cell_size // 2
            c.create_text(
                left_pad - 10,
                y,
                text=name,
                fill=PALETTE["muted"],
                font=("Segoe UI", 8),
                anchor="e",
            )

        last_month = None
        for i in range(total_days):
            day = start_date + dt.timedelta(days=i)
            col = i // 7
            row = i % 7
            x1 = left_pad + col * (cell_size + gap)
            y1 = top_pad + row * (cell_size + gap)
            x2 = x1 + cell_size
            y2 = y1 + cell_size

            if row == 0 and day.month != last_month:
                last_month = day.month
                c.create_text(
                    x1,
                    10,
                    text=day.strftime("%b"),
                    fill=PALETTE["muted"],
                    font=("Segoe UI", 8),
                    anchor="w",
                )

            d_str = day.isoformat()
            stats = data.get(
                d_str,
                {
                    "honest_walks": 0,
                    "self_reported_walks": 0,
                    "broken_promises": 0,
                    "snoozes": 0,
                    "snooze_declined": 0,
                    "skipped": 0,
                    "away_seconds": 0,
                },
            )
            walks = stats["honest_walks"] + stats["self_reported_walks"]
            if walks == 0:
                fill = PALETTE["heat_0"]
            elif walks <= 2:
                fill = PALETTE["heat_1"]
            elif walks <= 4:
                fill = PALETTE["heat_2"]
            elif walks <= 6:
                fill = PALETTE["heat_3"]
            else:
                fill = PALETTE["heat_4"]

            outline = PALETTE["accent"] if d_str == today.isoformat() else PALETTE["bg"]
            rect_id = c.create_rectangle(
                x1, y1, x2, y2, fill=fill, outline=outline, width=1
            )
            # Subtle red corner dot if there was a broken promise that day
            if stats["broken_promises"] > 0:
                c.create_oval(
                    x2 - 5, y1 + 2, x2 - 2, y1 + 5, fill=PALETTE["red"], outline=""
                )

            c.tag_bind(
                rect_id,
                "<Enter>",
                lambda _e, ds=d_str, st=stats: self._on_heatmap_hover(ds, st),
            )
            c.tag_bind(
                rect_id,
                "<Button-1>",
                lambda _e, ds=d_str: self._on_heatmap_click(ds),
            )
            self._heatmap_cells.append((rect_id, d_str, stats))

        # Legend at bottom-right
        lx = left_pad
        ly = top_pad + 7 * (cell_size + gap) + 12
        c.create_text(lx, ly + 6, text="Less", fill=PALETTE["muted"], font=("Segoe UI", 8), anchor="w")
        for idx, col_hex in enumerate(
            [PALETTE["heat_0"], PALETTE["heat_1"], PALETTE["heat_2"], PALETTE["heat_3"], PALETTE["heat_4"]]
        ):
            bx = lx + 34 + idx * 16
            c.create_rectangle(bx, ly, bx + 12, ly + 12, fill=col_hex, outline="")
        c.create_text(lx + 118, ly + 6, text="More", fill=PALETTE["muted"], font=("Segoe UI", 8), anchor="w")
        c.create_oval(lx + 168, ly + 4, lx + 174, ly + 10, fill=PALETTE["red"], outline="")
        c.create_text(
            lx + 180,
            ly + 6,
            text="= had a broken promise",
            fill=PALETTE["muted"],
            font=("Segoe UI", 8),
            anchor="w",
        )

        target_day = self._selected_heatmap_date or today.isoformat()
        self._load_day_sessions(target_day)

    def _on_heatmap_hover(self, date_str: str, stats: Dict[str, int]) -> None:
        walks = stats["honest_walks"] + stats["self_reported_walks"]
        mins = int(round(stats["away_seconds"] / 60.0))
        self.heatmap_tooltip_lbl.configure(
            text=(
                f"{date_str}  •  Honest Walks: {walks} ({mins} min)  •  "
                f"Said 'Now' & Didn't: {stats['broken_promises']}  •  "
                f"Snoozed (+15m): {stats['snoozes']}  •  Snoozed → No: {stats['snooze_declined']}"
            ),
            fg=PALETTE["text"],
        )

    def _on_heatmap_click(self, date_str: str) -> None:
        self._selected_heatmap_date = date_str
        self._load_day_sessions(date_str)

    def _load_day_sessions(self, date_str: str) -> None:
        self.heatmap_day_title.configure(text=f"Sessions on {date_str}")
        for item in self.day_tree.get_children():
            self.day_tree.delete(item)
        events = self.db.get_recent_events(limit=100, date_filter=date_str)
        for ev in events:
            t = ev["created_at"].split("T")[-1][:5]
            self.day_tree.insert(
                "",
                "end",
                values=(
                    t,
                    self._pretty_outcome(ev["outcome"]),
                    f"{ev['away_seconds'] // 60}m {ev['away_seconds'] % 60}s" if ev["away_seconds"] else "—",
                    f"{ev['active_seconds']}s" if ev["active_seconds"] else "—",
                    ev["notes"],
                ),
            )

    # -------------------------------------------------------------------------
    # Page 3: Honesty Analytics Dashboard
    # -------------------------------------------------------------------------

    def _build_analytics_page(self, parent: tk.Frame) -> None:
        # KPI Cards Row
        kpi_row = tk.Frame(parent, bg=PALETTE["bg"])
        kpi_row.pack(fill="x", pady=(0, 12))

        self.kpi_values: Dict[str, Tuple[tk.Label, tk.Label]] = {}
        kpis = [
            ("honest", "HONEST WALKS", PALETTE["green"]),
            ("honesty_rate", "HONESTY RATE", PALETTE["accent"]),
            ("broken", "SAID 'NOW', DIDN'T", PALETTE["red"]),
            ("snoozes", "ASKED FOR +15M", PALETTE["amber"]),
        ]
        for idx, (key, title, color) in enumerate(kpis):
            card = tk.Frame(
                kpi_row,
                bg=PALETTE["surface"],
                highlightbackground=PALETTE["border"],
                highlightthickness=1,
            )
            card.pack(side="left", fill="both", expand=True, padx=(0 if idx == 0 else 8, 0))
            tk.Label(
                card,
                text=title,
                bg=PALETTE["surface"],
                fg=PALETTE["muted"],
                font=("Segoe UI", 8, "bold"),
            ).pack(anchor="w", padx=14, pady=(12, 4))
            val = tk.Label(
                card,
                text="0",
                bg=PALETTE["surface"],
                fg=color,
                font=("Segoe UI", 22, "bold"),
            )
            val.pack(anchor="w", padx=14)
            sub = tk.Label(
                card,
                text="",
                bg=PALETTE["surface"],
                fg=PALETTE["muted"],
                font=("Segoe UI", 8),
            )
            sub.pack(anchor="w", padx=14, pady=(2, 12))
            self.kpi_values[key] = (val, sub)

        # 14-Day Bar Chart Card
        chart_card = tk.Frame(
            parent,
            bg=PALETTE["surface"],
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
        )
        chart_card.pack(fill="both", expand=True, pady=(0, 12))

        c_top = tk.Frame(chart_card, bg=PALETTE["surface"])
        c_top.pack(fill="x", padx=18, pady=(14, 4))
        tk.Label(
            c_top,
            text="Last 14 Days — Honest Walks vs. Broken Promises vs. Snoozed/Declined",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left")

        self.bar_canvas = tk.Canvas(
            chart_card, height=220, bg=PALETTE["surface"], highlightthickness=0
        )
        self.bar_canvas.pack(fill="both", expand=True, padx=18, pady=(4, 10))

        # Snooze & Honesty Insight Strip
        insight_card = tk.Frame(
            parent,
            bg=PALETTE["surface"],
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
        )
        insight_card.pack(fill="x")

        self.insight_lbl = tk.Label(
            insight_card,
            text="",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=("Segoe UI", 9),
            justify="left",
            wraplength=860,
        )
        self.insight_lbl.pack(anchor="w", padx=18, pady=12)

    def _refresh_analytics(self) -> None:
        s = self.db.get_analytics_summary()

        self.kpi_values["honest"][0].configure(text=str(s["honest_walks"]))
        self.kpi_values["honest"][1].configure(
            text=f"{s['total_walk_minutes']:.0f} total min  •  {s['self_reported_walks']} self-reported"
        )

        self.kpi_values["honesty_rate"][0].configure(text=f"{s['honesty_rate']:.0f}%")
        self.kpi_values["honesty_rate"][1].configure(
            text=f"Streak: {s['current_streak']}d  •  Best: {s['best_streak']}d"
        )

        self.kpi_values["broken"][0].configure(text=str(s["broken_promises"]))
        cave_txt = (
            f"Avg cave time: {s['avg_cave_minutes']:.1f} min"
            if s["broken_promises"] > 0
            else "No broken promises yet!"
        )
        self.kpi_values["broken"][1].configure(text=cave_txt)

        self.kpi_values["snoozes"][0].configure(text=str(s["snoozes"]))
        self.kpi_values["snoozes"][1].configure(
            text=f"Walked after: {s['snooze_then_walked']}  •  Said No: {s['snooze_declined']}"
        )

        self.insight_lbl.configure(
            text=(
                f"Snooze Follow-Through: You asked for +15m extra time {s['snoozes']} time(s) — "
                f"ended up walking {s['snooze_then_walked']} time(s), "
                f"said 'No' when re-prompted {s['snooze_declined']} time(s), "
                f"and broke your walk promise after snoozing {s['snooze_then_broken']} time(s). "
                f"Direct skips: {s['skipped']}."
            )
        )

        self._draw_14day_chart(s["chart_14"])

    def _draw_14day_chart(self, rows: List[Dict[str, Any]]) -> None:
        c = self.bar_canvas
        c.delete("all")
        c.update_idletasks()
        w = max(700, c.winfo_width())
        h = max(200, c.winfo_height())

        pad_l, pad_r, pad_t, pad_b = 36, 20, 22, 42
        plot_w = w - pad_l - pad_r
        plot_h = h - pad_t - pad_b

        max_val = max(
            [1] + [max(r["honest"], r["broken"], r["snooze_no"]) for r in rows]
        )

        # Horizontal gridlines
        for step in range(4):
            y = pad_t + plot_h * (step / 3.0)
            val = int(round(max_val * (1 - step / 3.0)))
            c.create_line(pad_l, y, w - pad_r, y, fill=PALETTE["border"], dash=(2, 4))
            c.create_text(
                pad_l - 8, y, text=str(val), fill=PALETTE["muted"], font=("Segoe UI", 8), anchor="e"
            )

        group_w = plot_w / len(rows)
        bar_w = max(6, min(14, (group_w - 10) / 3))

        for idx, r in enumerate(rows):
            gx = pad_l + idx * group_w + group_w / 2
            vals = [
                (r["honest"], PALETTE["green"]),
                (r["broken"], PALETTE["red"]),
                (r["snooze_no"], PALETTE["amber"]),
            ]
            start_x = gx - (bar_w * 3 + 4) / 2
            for b_idx, (v, color) in enumerate(vals):
                bh = (v / max_val) * plot_h if max_val > 0 else 0
                x1 = start_x + b_idx * (bar_w + 2)
                y1 = pad_t + plot_h - bh
                x2 = x1 + bar_w
                y2 = pad_t + plot_h
                if v > 0:
                    c.create_rectangle(x1, y1, x2, y2, fill=color, outline="")
            c.create_text(
                gx,
                pad_t + plot_h + 14,
                text=r["label"] if idx % 2 == 0 else r["short"],
                fill=PALETTE["muted"],
                font=("Segoe UI", 8),
            )

        # Legend
        ly = h - 10
        legend_items = [
            (PALETTE["green"], "Honest Walks"),
            (PALETTE["red"], "Said 'Now', Used Laptop"),
            (PALETTE["amber"], "Snoozed → No / Skipped"),
        ]
        lx = pad_l
        for color, text in legend_items:
            c.create_rectangle(lx, ly - 5, lx + 10, ly + 5, fill=color, outline="")
            c.create_text(lx + 15, ly, text=text, fill=PALETTE["muted"], font=("Segoe UI", 8), anchor="w")
            lx += 165

    # -------------------------------------------------------------------------
    # Page 4: History & Settings
    # -------------------------------------------------------------------------

    def _build_history_settings_page(self, parent: tk.Frame) -> None:
        # Top: Settings Card
        set_card = tk.Frame(
            parent,
            bg=PALETTE["surface"],
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
        )
        set_card.pack(fill="x", pady=(0, 12))

        tk.Label(
            set_card,
            text="SETTINGS & WINDOWS 11 INTEGRATION",
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w", padx=18, pady=(12, 8))

        grid = tk.Frame(set_card, bg=PALETTE["surface"])
        grid.pack(fill="x", padx=18, pady=(0, 8))

        self.var_work = tk.IntVar(value=self.settings.work_minutes)
        self.var_walk = tk.IntVar(value=self.settings.walk_minutes)
        self.var_snooze = tk.IntVar(value=self.settings.snooze_minutes)
        self.var_grace = tk.IntVar(value=self.settings.grace_seconds)
        self.var_cheat = tk.IntVar(value=self.settings.cheat_threshold_seconds)
        self.var_sound = tk.BooleanVar(value=self.settings.sound_enabled)
        self.var_topmost = tk.BooleanVar(value=self.settings.always_on_top_popups)
        self.var_demo = tk.BooleanVar(value=self.settings.demo_mode)

        fields = [
            ("Work Interval (min)", self.var_work, 1, 180),
            ("Walk Duration (min)", self.var_walk, 1, 90),
            ("Snooze 'Later' (min)", self.var_snooze, 1, 60),
            ("Start Grace (sec)", self.var_grace, 0, 120),
            ("Activity Cheat Limit (sec)", self.var_cheat, 3, 120),
        ]
        for idx, (lbl, var, lo, hi) in enumerate(fields):
            col = tk.Frame(grid, bg=PALETTE["surface"])
            col.pack(side="left", padx=(0 if idx == 0 else 14, 0))
            tk.Label(col, text=lbl, bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 8)).pack(anchor="w")
            tk.Spinbox(
                col,
                from_=lo,
                to=hi,
                textvariable=var,
                width=7,
                bg=PALETTE["surface_alt"],
                fg=PALETTE["text"],
                buttonbackground=PALETTE["border"],
                insertbackground=PALETTE["text"],
                relief="flat",
                font=("Segoe UI", 10),
            ).pack(anchor="w", pady=(3, 0))

        toggles = tk.Frame(set_card, bg=PALETTE["surface"])
        toggles.pack(fill="x", padx=18, pady=(4, 12))

        for txt, var in [
            ("Sound Alerts", self.var_sound),
            ("Always-on-Top Popups", self.var_topmost),
            ("Demo Mode (12s work / 18s walk / 10s snooze)", self.var_demo),
        ]:
            tk.Checkbutton(
                toggles,
                text=txt,
                variable=var,
                bg=PALETTE["surface"],
                fg=PALETTE["text"],
                selectcolor=PALETTE["surface_alt"],
                activebackground=PALETTE["surface"],
                activeforeground=PALETTE["text"],
                font=("Segoe UI", 9),
            ).pack(side="left", padx=(0, 16))

        btn_bar = tk.Frame(set_card, bg=PALETTE["surface"])
        btn_bar.pack(fill="x", padx=18, pady=(0, 14))

        self._make_btn(
            btn_bar, "Save Settings", PALETTE["green"], "#0B0F17", self._on_save_settings, padx=14, pady=6
        ).pack(side="left", padx=(0, 8))

        self.startup_btn = self._make_btn(
            btn_bar,
            "Disable Win11 Startup" if is_startup_enabled() else "Run on Win11 Startup",
            PALETTE["surface_alt"],
            PALETTE["text"],
            self._on_toggle_startup,
            padx=14,
            pady=6,
        )
        self.startup_btn.pack(side="left", padx=(0, 8))

        self._make_btn(
            btn_bar, "Export CSV", PALETTE["accent"], "#0B0F17", self._on_export_csv, padx=14, pady=6
        ).pack(side="right")

        # Bottom: Full History Table
        hist_card = tk.Frame(
            parent,
            bg=PALETTE["surface"],
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
        )
        hist_card.pack(fill="both", expand=True)

        tk.Label(
            hist_card,
            text="ALL TRACKED EVENTS",
            bg=PALETTE["surface"],
            fg=PALETTE["muted"],
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w", padx=18, pady=(12, 6))

        self.history_tree = ttk.Treeview(
            hist_card,
            columns=("date", "time", "outcome", "away", "active", "notes"),
            show="headings",
            style="Dark.Treeview",
        )
        for col, title, width in [
            ("date", "Date", 95),
            ("time", "Time", 70),
            ("outcome", "Outcome", 165),
            ("away", "Away", 75),
            ("active", "Active", 65),
            ("notes", "Details", 380),
        ]:
            self.history_tree.heading(col, text=title)
            self.history_tree.column(col, width=width, anchor="w")
        self.history_tree.pack(fill="both", expand=True, padx=18, pady=(0, 14))

    def _refresh_history_table(self) -> None:
        for item in self.history_tree.get_children():
            self.history_tree.delete(item)
        for ev in self.db.get_recent_events(limit=200):
            parts = ev["created_at"].split("T")
            d_str = parts[0]
            t_str = parts[1][:5] if len(parts) > 1 else ""
            self.history_tree.insert(
                "",
                "end",
                values=(
                    d_str,
                    t_str,
                    self._pretty_outcome(ev["outcome"]),
                    f"{ev['away_seconds'] // 60}m {ev['away_seconds'] % 60}s" if ev["away_seconds"] else "—",
                    f"{ev['active_seconds']}s" if ev["active_seconds"] else "—",
                    ev["notes"],
                ),
            )

    @staticmethod
    def _pretty_outcome(outcome: str) -> str:
        mapping = {
            OUTCOME_HONEST_WALK: "Honest Walk ✓",
            OUTCOME_SELF_REPORTED_WALK: "Walk (Self-Reported)",
            OUTCOME_BROKEN_PROMISE: "Said 'Now', Used Laptop ✗",
            OUTCOME_SNOOZE_REQUESTED: "Asked for +15m Later",
            OUTCOME_SNOOZE_DECLINED: "Snoozed → Said No ✗",
            OUTCOME_SKIPPED: "Skipped Walk",
        }
        return mapping.get(outcome, outcome)

    # -------------------------------------------------------------------------
    # Rendering Timer Ring & Live Status
    # -------------------------------------------------------------------------

    def _render_timer_ring(self) -> None:
        c = self.ring_canvas
        c.delete("all")

        cx, cy, r = 150, 150, 118
        st = self.engine.state
        color_map = {
            STATE_WORK: PALETTE["accent"],
            STATE_SNOOZE: PALETTE["amber"],
            STATE_WALK_MONITORING: PALETTE["green"],
            STATE_AWAITING_RETURN: PALETTE["purple"],
            STATE_CAUGHT: PALETTE["red"],
            STATE_PROMPT_INITIAL: PALETTE["amber"],
            STATE_PROMPT_AFTER_SNOOZE: PALETTE["amber"],
        }
        ring_color = color_map.get(st, PALETTE["accent"])

        # Track circle
        c.create_oval(
            cx - r, cy - r, cx + r, cy + r, outline=PALETTE["surface_alt"], width=14
        )

        # Progress arc
        frac = self.engine.progress_fraction()
        extent = -360.0 * frac
        if abs(extent) >= 1.0:
            c.create_arc(
                cx - r,
                cy - r,
                cx + r,
                cy + r,
                start=90,
                extent=extent,
                style="arc",
                outline=ring_color,
                width=14,
            )

        # Center text
        if st == STATE_AWAITING_RETURN:
            main_txt = "DONE ✓"
            sub_txt = "Waiting for your return"
        elif st == STATE_CAUGHT:
            main_txt = "CAUGHT"
            sub_txt = "Laptop used during walk"
        elif st in (STATE_PROMPT_INITIAL, STATE_PROMPT_AFTER_SNOOZE):
            main_txt = "WALK?"
            sub_txt = "Waiting for your choice"
        else:
            main_txt = fmt_mmss(self.engine.remaining_seconds())
            if self.engine.paused:
                sub_txt = "PAUSED"
            elif st == STATE_WORK:
                sub_txt = "UNTIL WALK REMINDER"
            elif st == STATE_SNOOZE:
                sub_txt = f"SNOOZE (+{self.settings.snooze_minutes}m) LEFT"
            else:
                sub_txt = "HONEST WALK MONITOR"

        c.create_text(
            cx, cy - 10, text=main_txt, fill=PALETTE["text"], font=("Segoe UI", 34, "bold")
        )
        c.create_text(
            cx, cy + 28, text=sub_txt, fill=PALETTE["muted"], font=("Segoe UI", 9, "bold")
        )

        # Update header pill & subtitle
        pill_text = {
            STATE_WORK: "PAUSED" if self.engine.paused else "WORKING",
            STATE_SNOOZE: "SNOOZED (+15M)",
            STATE_WALK_MONITORING: "WALK MONITORING",
            STATE_AWAITING_RETURN: "AWAITING RETURN",
            STATE_CAUGHT: "BROKEN PROMISE",
            STATE_PROMPT_INITIAL: "WALK REMINDER",
            STATE_PROMPT_AFTER_SNOOZE: "SNOOZE ENDED",
        }.get(st, st)
        self.header_status_pill.configure(text=pill_text, bg=ring_color)

        if self.settings.demo_mode:
            self.demo_badge.pack(side="left", padx=4)
        else:
            self.demo_badge.pack_forget()

        self.pause_btn.configure(text="Resume" if self.engine.paused else "Pause")

        # Honesty monitor panel live update
        idle_s = int(get_system_idle_seconds())
        active_s = int(round(self.engine.active_seconds_during_walk))
        limit_s = self.settings.effective_cheat_threshold_seconds()
        grace_s = self.settings.effective_grace_seconds()

        if st == STATE_WALK_MONITORING:
            el = int(self.engine.elapsed_seconds())
            if el < grace_s:
                self.monitor_status_lbl.configure(
                    text=f"Grace period ({grace_s - el}s left) — step away or lock your screen (Win+L)!",
                    fg=PALETTE["amber"],
                )
            else:
                self.monitor_status_lbl.configure(
                    text="Actively monitoring laptop usage! Stay away for the full timer to earn an Honest Walk.",
                    fg=PALETTE["green"],
                )
            self.phase_subtitle.configure(
                text="Step away from your laptop — we'll reset to 30m after you return."
            )
        elif st == STATE_AWAITING_RETURN:
            self.monitor_status_lbl.configure(
                text="15-minute walk verified! Touch mouse/keyboard or click 'I'm Back' to start your next 30m timer.",
                fg=PALETTE["purple"],
            )
            self.phase_subtitle.configure(text="Honest walk logged ✓ — waiting for you to return.")
        elif st == STATE_SNOOZE:
            self.monitor_status_lbl.configure(
                text=f"Snooze #{self.engine.current_snooze_count} active. We'll ask again when the timer ends.",
                fg=PALETTE["amber"],
            )
            self.phase_subtitle.configure(text="Extension active — walk reminder coming right back.")
        else:
            self.monitor_status_lbl.configure(
                text="Standby — activates automatically when you choose 'I'll do it now'.",
                fg=PALETTE["muted"],
            )
            self.phase_subtitle.configure(
                text=f"Walk {self.settings.walk_minutes}m every {self.settings.work_minutes}m"
            )

        self.idle_live_lbl.configure(
            text=f"Laptop idle: {idle_s}s  |  Active during walk: {active_s}/{limit_s}s"
        )

        # Cheat progress bar
        bc = self.cheat_bar_canvas
        bc.delete("all")
        ratio = min(1.0, active_s / max(1, limit_s))
        bar_col = PALETTE["green"] if ratio < 0.4 else (PALETTE["amber"] if ratio < 0.8 else PALETTE["red"])
        bc.create_rectangle(0, 0, int(284 * ratio), 10, fill=bar_col, outline="")

        # Mini pill window update
        if self._mini_window and self._mini_window.winfo_exists():
            if self._mini_time_lbl:
                self._mini_time_lbl.configure(text=main_txt, fg=ring_color)
            if self._mini_state_lbl:
                self._mini_state_lbl.configure(text=pill_text)

    def _refresh_today_snapshot(self) -> None:
        s = self.db.get_analytics_summary()
        self.today_stat_labels["honest"].configure(text=str(s["today_honest_walks"]))
        self.today_stat_labels["minutes"].configure(text=f"{s['today_walk_minutes']:.0f}m")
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
    # Tick Loop & Popup Handlers
    # -------------------------------------------------------------------------

    def _schedule_tick(self) -> None:
        event = self.engine.tick()
        if event:
            self._handle_engine_event(event)
        self._render_timer_ring()
        self.root.after(1000, self._schedule_tick)

    def _close_active_popup(self) -> None:
        if self._active_popup and self._active_popup.winfo_exists():
            try:
                self._active_popup.destroy()
            except Exception:
                pass
        self._active_popup = None

    def _handle_engine_event(self, event: str) -> None:
        topmost = self.settings.always_on_top_popups
        if event == "show_initial_prompt":
            if self.settings.sound_enabled:
                play_chime("remind")
            self._close_active_popup()
            self._active_popup = WalkPopup(
                self.root,
                title="WalkGuard — Time to Walk!",
                badge="WALK REMINDER",
                badge_color=PALETTE["green"],
                heading=f"Time for your {self.settings.walk_minutes}-minute walk!",
                body=(
                    f"You've been at your desk for {self.settings.work_minutes} minutes.\n\n"
                    "• 'I'll do it now' monitors laptop usage for 15 mins to verify your honest walk.\n"
                    f"• 'Later (+{self.settings.snooze_minutes}m)' reminds you again in {self.settings.snooze_minutes} mins."
                ),
                buttons=[
                    ("I'll Do It Now  (Start Honesty Monitor)", PALETTE["green"], self._popup_walk_now),
                    (f"Later (+{self.settings.snooze_minutes} min)", PALETTE["amber"], self._popup_snooze),
                    ("Skip This Walk  (Reset 30m)", PALETTE["surface_alt"], self._popup_skip),
                ],
                always_on_top=topmost,
            )

        elif event == "show_snooze_prompt":
            if self.settings.sound_enabled:
                play_chime("remind")
            self._close_active_popup()
            self._active_popup = WalkPopup(
                self.root,
                title="WalkGuard — Extension Up!",
                badge=f"SNOOZE #{self.engine.current_snooze_count} ENDED",
                badge_color=PALETTE["amber"],
                heading=f"Your +{self.settings.snooze_minutes}-minute extension is up!",
                body=(
                    "Did you get your walk in, or are you heading out now?\n"
                    "If you say No, we'll track it honestly and reset your 30-minute timer."
                ),
                buttons=[
                    ("I'll Do It Now  (Start 15m Honesty Monitor)", PALETTE["green"], self._popup_walk_now),
                    ("No, I Didn't  (Track & Reset 30m)", PALETTE["red"], self._popup_snooze_no),
                    (f"Need +{self.settings.snooze_minutes} More Mins", PALETTE["amber"], self._popup_snooze),
                    ("Yes, I Already Walked During Those 15m", PALETTE["accent"], self._popup_already_walked),
                ],
                always_on_top=topmost,
            )

        elif event == "caught_using_laptop":
            if self.settings.sound_enabled:
                play_chime("caught")
            info = self.engine.last_caught_info
            mins_in = info.get("elapsed_seconds", 0) // 60
            secs_in = info.get("elapsed_seconds", 0) % 60
            act = info.get("active_seconds", 0)
            self._refresh_all_views()
            self._close_active_popup()
            self._active_popup = WalkPopup(
                self.root,
                title="WalkGuard — Honesty Check",
                badge="BROKEN PROMISE LOGGED",
                badge_color=PALETTE["red"],
                heading="Caught at the keyboard during your walk!",
                body=(
                    f"Detected {act}s of laptop usage {mins_in}m {secs_in}s into your walk.\n"
                    "Logged under 'Said I'll do it, didn't' in your honesty analytics.\n\n"
                    "Want to step away now and restart the 15-min walk?"
                ),
                buttons=[
                    ("Restart 15m Walk Now", PALETTE["green"], self._popup_walk_now),
                    ("Reset 30m Work Timer", PALETTE["surface_alt"], self._popup_reset_work),
                ],
                always_on_top=topmost,
            )

        elif event == "walk_verified_waiting_return":
            self._show_banner(
                "Honest walk verified ✓ — 30m timer will start when you return.",
                "I'm Back",
                "return",
                PALETTE["purple"],
            )
            self._refresh_all_views()

        elif event == "user_returned_reset_work":
            if self.settings.sound_enabled:
                play_chime("success")
            away_s = self.engine.last_return_info.get("away_seconds", 0)
            self._show_banner(
                f"Welcome back! Honest walk logged ({away_s // 60}m {away_s % 60}s away) — 30m timer restarted.",
                "Actually I didn't walk",
                "undo",
                PALETTE["green"],
            )
            self._refresh_all_views()

    def _show_banner(self, text: str, btn_text: str, mode: str, color: str) -> None:
        self._banner_mode = mode
        self.banner_label.configure(text=text, fg=color)
        self.banner_action_btn.configure(
            text=btn_text,
            bg=PALETTE["surface"] if mode == "undo" else PALETTE["green"],
            fg=PALETTE["muted"] if mode == "undo" else "#0B0F17",
        )
        self.banner_frame.pack(fill="x", padx=18, pady=(0, 14))

    def _hide_banner(self) -> None:
        self._banner_mode = ""
        self.banner_frame.pack_forget()

    # -------------------------------------------------------------------------
    # User Actions
    # -------------------------------------------------------------------------

    def _popup_walk_now(self) -> None:
        self._hide_banner()
        self.engine.choose_walk_now()
        self._refresh_all_views()

    def _popup_snooze(self) -> None:
        self._hide_banner()
        self.engine.choose_snooze_later()
        self._refresh_all_views()

    def _popup_skip(self) -> None:
        self._hide_banner()
        self.engine.choose_skip_initial()
        self._refresh_all_views()

    def _popup_snooze_no(self) -> None:
        self._hide_banner()
        self.engine.choose_snooze_declined()
        self._refresh_all_views()

    def _popup_already_walked(self) -> None:
        self._hide_banner()
        self.engine.choose_already_walked_during_snooze()
        self._refresh_all_views()

    def _popup_reset_work(self) -> None:
        self._hide_banner()
        self.engine.start_work_timer()
        self._refresh_all_views()

    def _on_toggle_pause(self) -> None:
        self.engine.toggle_pause()
        self._render_timer_ring()

    def _on_reset_work(self) -> None:
        self._hide_banner()
        self.engine.start_work_timer()
        self._render_timer_ring()

    def _on_manual_walk_now(self) -> None:
        self._hide_banner()
        self.engine.choose_walk_now()
        self._render_timer_ring()

    def _on_test_prompt(self) -> None:
        ev = self.engine.trigger_prompt_now()
        self._handle_engine_event(ev)

    def _on_banner_action(self) -> None:
        if self._banner_mode == "return":
            self.engine.confirm_return_manually()
            self._handle_engine_event("user_returned_reset_work")
        elif self._banner_mode == "undo":
            if self.engine.undo_last_walk():
                self._hide_banner()
                self._refresh_all_views()
                messagebox.showinfo(
                    "WalkGuard",
                    "Thanks for being honest! Updated that session to 'Said I'll do it, didn't'.",
                )

    def _on_save_settings(self) -> None:
        new_s = AppSettings(
            work_minutes=max(1, int(self.var_work.get())),
            walk_minutes=max(1, int(self.var_walk.get())),
            snooze_minutes=max(1, int(self.var_snooze.get())),
            grace_seconds=max(0, int(self.var_grace.get())),
            cheat_threshold_seconds=max(3, int(self.var_cheat.get())),
            sound_enabled=bool(self.var_sound.get()),
            always_on_top_popups=bool(self.var_topmost.get()),
            demo_mode=bool(self.var_demo.get()),
        )
        self.settings = new_s
        self.engine.apply_settings(new_s)
        self._refresh_all_views()
        messagebox.showinfo("WalkGuard", "Settings saved!")

    def _on_toggle_startup(self) -> None:
        currently = is_startup_enabled()
        ok, msg = set_startup_enabled(not currently)
        self.startup_btn.configure(
            text="Disable Win11 Startup" if is_startup_enabled() else "Run on Win11 Startup"
        )
        if ok:
            messagebox.showinfo("WalkGuard Startup", msg)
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
        count = self.db.export_csv(Path(path))
        messagebox.showinfo("Export Complete", f"Exported {count} tracked events to:\n{path}")

    # -------------------------------------------------------------------------
    # Floating Mini Pill Mode
    # -------------------------------------------------------------------------

    def _open_mini_mode(self) -> None:
        if self._mini_window and self._mini_window.winfo_exists():
            self._mini_window.lift()
            return
        self.root.withdraw()
        mini = tk.Toplevel(self.root)
        mini.title("WalkGuard")
        mini.configure(bg=PALETTE["surface"])
        mini.attributes("-topmost", True)
        mini.resizable(False, False)

        sw = mini.winfo_screenwidth()
        mini.geometry(f"220x74+{sw - 244}+24")

        frame = tk.Frame(mini, bg=PALETTE["surface"], highlightbackground=PALETTE["border"], highlightthickness=1)
        frame.pack(fill="both", expand=True)

        left = tk.Frame(frame, bg=PALETTE["surface"])
        left.pack(side="left", padx=12, pady=8)

        self._mini_time_lbl = tk.Label(
            left, text=fmt_mmss(self.engine.remaining_seconds()), bg=PALETTE["surface"], fg=PALETTE["accent"], font=("Segoe UI", 16, "bold")
        )
        self._mini_time_lbl.pack(anchor="w")

        self._mini_state_lbl = tk.Label(
            left, text="WORKING", bg=PALETTE["surface"], fg=PALETTE["muted"], font=("Segoe UI", 7, "bold")
        )
        self._mini_state_lbl.pack(anchor="w")

        self._make_btn(
            frame, "Open", PALETTE["surface_alt"], PALETTE["text"], self._close_mini_mode, padx=10, pady=6
        ).pack(side="right", padx=10)

        mini.protocol("WM_DELETE_WINDOW", self._close_mini_mode)
        apply_win11_dark_titlebar(mini)
        self._mini_window = mini
        self._render_timer_ring()

    def _close_mini_mode(self) -> None:
        if self._mini_window and self._mini_window.winfo_exists():
            self._mini_window.destroy()
        self._mini_window = None
        self.root.deiconify()
        self.root.lift()

    def _on_close(self) -> None:
        self._close_active_popup()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    if tk is None:
        print("Tkinter is not available in this Python environment.", file=sys.stderr)
        sys.exit(1)
    app = WalkGuardApp()
    app.run()


if __name__ == "__main__":
    main()
