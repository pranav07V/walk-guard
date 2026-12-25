import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Load WalkGuard.py as a module cleanly
MODULE_PATH = Path(__file__).resolve().parent / "WalkGuard.py"
loader = importlib.machinery.SourceFileLoader("walk_guard_mod", str(MODULE_PATH))
spec = importlib.util.spec_from_loader(loader.name, loader)
wg = importlib.util.module_from_spec(spec)
sys.modules[loader.name] = wg
loader.exec_module(wg)


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeIdle:
    def __init__(self, idle_seconds: float = 100.0) -> None:
        self.val = idle_seconds

    def __call__(self) -> float:
        return self.val


class TestWalkGuardEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = wg.WalkDatabase(Path(self.tmpdir.name) / "test.db")
        self.settings = wg.AppSettings(
            work_minutes=30,
            walk_minutes=15,
            snooze_minutes=15,
            grace_seconds=20,
            cheat_threshold_seconds=15,
        )
        self.clock = FakeClock()
        self.idle = FakeIdle(100.0)
        self.locked = False
        self.busy = None
        self.engine = self.make_engine()

    def make_engine(self, settings=None, persist=False):
        # Most tests don't need persistence; skipping it keeps the suite fast.
        return wg.WalkEngine(
            self.db, settings or self.settings, clock=self.clock, idle_provider=self.idle,
            lock_provider=lambda: self.locked, busy_provider=lambda: self.busy, persist=persist,
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def run_for(self, seconds: int):
        """Advance the fake clock one second at a time, like the real 1s UI tick.

        Returns the first non-None event (stopping there), or None.
        """
        for _ in range(int(seconds)):
            self.clock.advance(1)
            ev = self.engine.tick()
            if ev:
                return ev
        return None

    def test_honest_walk_and_wait_for_return_reset(self) -> None:
        # 30 mins of work -> initial prompt
        self.assertEqual(self.run_for(30 * 60), "show_initial_prompt")
        self.assertEqual(self.engine.state, wg.STATE_PROMPT_INITIAL)

        # User clicks "I'll do it now"
        self.engine.choose_walk_now()
        self.assertEqual(self.engine.state, wg.STATE_WALK_MONITORING)

        # Active during first 15s (within 20s grace period) -> must NOT trigger caught
        self.idle.val = 0.0
        for _ in range(15):
            self.clock.advance(1)
            self.assertIsNone(self.engine.tick())

        # User steps away (idle = 10s+) for the rest of the 15 minutes
        self.idle.val = 60.0
        self.clock.advance(15 * 60 - 15)
        self.assertEqual(self.engine.tick(), "walk_verified_waiting_return")
        self.assertEqual(self.engine.state, wg.STATE_AWAITING_RETURN)

        # User stays away 5 extra minutes (total 20m walk) -> still awaiting return
        self.clock.advance(5 * 60)
        self.assertIsNone(self.engine.tick())
        self.assertEqual(self.engine.state, wg.STATE_AWAITING_RETURN)

        # User returns and moves mouse -> resets to 30m work timer & updates away_seconds
        self.idle.val = 0.2
        self.clock.advance(1)
        self.assertEqual(self.engine.tick(), "user_returned_reset_work")
        self.assertEqual(self.engine.state, wg.STATE_WORK)
        self.assertAlmostEqual(self.engine.remaining_seconds(), 30 * 60, delta=2)

        summary = self.db.get_analytics_summary()
        self.assertEqual(summary["honest_walks"], 1)
        self.assertEqual(summary["broken_promises"], 0)
        self.assertEqual(summary["honesty_rate"], 100.0)
        self.assertGreaterEqual(summary["total_walk_minutes"], 19.9)

    def test_caught_using_laptop_broken_promise(self) -> None:
        self.engine.trigger_prompt_now()
        self.engine.choose_walk_now()

        # Pass 20s grace period
        self.idle.val = 30.0
        for _ in range(21):
            self.clock.advance(1)
            self.assertIsNone(self.engine.tick())

        # Accidental 3s mouse bump -> should NOT fail yet (threshold is 15s)
        self.idle.val = 0.1
        for _ in range(3):
            self.clock.advance(1)
            self.assertIsNone(self.engine.tick())

        # User actually stays at laptop typing for 12 more seconds -> hits 15s threshold
        caught_event = None
        for _ in range(13):
            self.clock.advance(1)
            ev = self.engine.tick()
            if ev:
                caught_event = ev
                break
        self.assertEqual(caught_event, "caught_using_laptop")
        self.assertEqual(self.engine.state, wg.STATE_CAUGHT)

        summary = self.db.get_analytics_summary()
        self.assertEqual(summary["broken_promises"], 1)
        self.assertEqual(summary["honest_walks"], 0)
        self.assertEqual(summary["honesty_rate"], 0.0)

    def test_snooze_later_then_declined_resets_30m(self) -> None:
        self.assertEqual(self.run_for(30 * 60), "show_initial_prompt")

        # User clicks "Later (+15 min)"
        self.engine.choose_snooze_later()
        self.assertEqual(self.engine.state, wg.STATE_SNOOZE)
        self.assertEqual(self.engine.current_snooze_count, 1)

        # 15 minutes pass -> post-snooze prompt
        self.assertEqual(self.run_for(15 * 60), "show_snooze_prompt")
        self.assertEqual(self.engine.state, wg.STATE_PROMPT_AFTER_SNOOZE)

        # User says "No, I didn't" -> tracked & resets to 30m work
        self.engine.choose_snooze_declined()
        self.assertEqual(self.engine.state, wg.STATE_WORK)
        self.assertAlmostEqual(self.engine.remaining_seconds(), 30 * 60, delta=2)

        summary = self.db.get_analytics_summary()
        self.assertEqual(summary["snoozes"], 1)
        self.assertEqual(summary["snooze_declined"], 1)

    def test_sleep_resume_counts_as_honest_walk(self) -> None:
        self.engine.trigger_prompt_now()
        self.engine.choose_walk_now()
        # Laptop sleeps for 16 minutes immediately after closing lid
        self.idle.val = 0.0  # Even if wake key triggers instant input at wake
        self.clock.advance(16 * 60)
        self.assertEqual(self.engine.tick(), "walk_verified_waiting_return")
        self.assertEqual(self.engine.state, wg.STATE_AWAITING_RETURN)

    def test_undo_walk_and_heatmap_and_csv(self) -> None:
        today = dt.date.today()
        ev_id = self.db.log_event(
            wg.OUTCOME_HONEST_WALK,
            away_seconds=900,
            timestamp=dt.datetime.combine(today, dt.time(10, 0)),
        )
        self.engine.last_walk_event_id = ev_id
        self.assertTrue(self.engine.undo_last_walk())

        hm = self.db.get_daily_heatmap_data(days=7, end_date=today)
        self.assertEqual(hm[today.isoformat()]["broken_promises"], 1)
        self.assertEqual(hm[today.isoformat()]["honest_walks"], 0)

        csv_path = Path(self.tmpdir.name) / "export.csv"
        count = self.db.export_csv(csv_path)
        self.assertEqual(count, 1)
        self.assertTrue(csv_path.exists())

    # ------------------------------------------------------------------ edge cases

    def test_undo_zeroes_durations_so_stats_are_not_skewed(self) -> None:
        ev_id = self.db.log_event(wg.OUTCOME_HONEST_WALK, away_seconds=900, elapsed_seconds=900)
        self.engine.last_walk_event_id = ev_id
        self.assertTrue(self.engine.undo_last_walk())
        s = self.db.get_analytics_summary()
        self.assertEqual(s["total_walk_minutes"], 0.0)
        self.assertEqual(s["avg_cave_minutes"], 0.0)
        # Undoing twice (or a stale id) is a no-op.
        self.engine.last_walk_event_id = ev_id
        self.assertFalse(self.engine.undo_last_walk())

    def test_cancel_walk_logs_broken_promise_and_restarts_work(self) -> None:
        self.engine.choose_walk_now()
        self.run_for(60)
        self.assertTrue(self.engine.cancel_walk())
        self.assertEqual(self.engine.state, wg.STATE_WORK)
        self.assertEqual(self.db.get_analytics_summary()["broken_promises"], 1)
        self.assertFalse(self.engine.cancel_walk())  # not walking any more

    def test_sleep_during_work_is_a_natural_break_not_a_reminder(self) -> None:
        self.run_for(10 * 60)
        self.clock.advance(60 * 60)  # lid closed over lunch
        self.assertEqual(self.engine.tick(), "natural_break_reset")
        self.assertEqual(self.engine.state, wg.STATE_WORK)
        self.assertAlmostEqual(self.engine.remaining_seconds(), 30 * 60, delta=2)
        # Logged as a break (not a walk), so it never affects honesty stats.
        events = self.db.get_recent_events()
        self.assertEqual([e["outcome"] for e in events], [wg.OUTCOME_AWAY_BREAK])
        self.assertEqual(self.db.get_analytics_summary()["honest_walks"], 0)

    def test_short_sleep_does_not_count_as_desk_time(self) -> None:
        self.run_for(10 * 60)
        before = self.engine.remaining_seconds()
        self.clock.advance(5 * 60)  # 5 min nap: shorter than a walk
        self.assertIsNone(self.engine.tick())
        self.assertAlmostEqual(self.engine.remaining_seconds(), before, delta=2)

    def test_locked_and_idle_break_resets_on_return(self) -> None:
        locked = {"v": False}
        engine = wg.WalkEngine(
            self.db, self.settings, clock=self.clock, idle_provider=self.idle,
            lock_provider=lambda: locked["v"],
        )
        self.engine = engine
        self.idle.val = 0.0
        self.run_for(25 * 60)
        # User locks the screen and leaves for lunch: no reminder fires at the empty desk.
        locked["v"] = True
        for i in range(60 * 60):
            self.clock.advance(1)
            self.idle.val = float(i + 1)
            self.assertIsNone(engine.tick())
        self.assertTrue(engine.on_natural_break)
        # Back: unlock + input -> fresh work timer.
        locked["v"] = False
        self.idle.val = 0.0
        self.assertEqual(self.run_for(1), "natural_break_reset")
        self.assertAlmostEqual(engine.remaining_seconds(), 30 * 60, delta=2)

    def test_short_lock_pauses_the_work_timer(self) -> None:
        self.idle.val = 0.0
        self.run_for(28 * 60)
        self.locked = True
        self.idle.val = 300.0  # 5 min coffee: not long enough to count as a break
        self.assertIsNone(self.run_for(5 * 60))
        self.locked = False
        self.idle.val = 0.0
        # The 5 locked minutes didn't count: ~2 minutes still left, then the reminder.
        self.assertIsNone(self.run_for(60))
        self.assertAlmostEqual(self.engine.remaining_seconds(), 60, delta=3)
        self.assertEqual(self.run_for(70), "show_initial_prompt")

    # ---- idle with the screen unlocked: ask on return

    def go_idle(self, seconds):
        """Simulate nobody touching the PC for `seconds` (idle grows each tick)."""
        start = self.idle.val
        for i in range(int(seconds)):
            self.clock.advance(1)
            self.idle.val = start + i + 1
            ev = self.engine.tick()
            if ev:
                return ev
        return None

    def test_unlocked_idle_holds_reminder_and_asks_on_return(self) -> None:
        self.idle.val = 0.0
        self.run_for(20 * 60)
        # Walk off without locking, for 25 min. The reminder (due at 30) must not pop.
        self.assertIsNone(self.go_idle(25 * 60))
        self.assertTrue(self.engine.maybe_away)
        self.idle.val = 0.0
        self.assertEqual(self.run_for(1), "show_away_prompt")
        self.assertEqual(self.engine.state, wg.STATE_PROMPT_AWAY)
        self.assertAlmostEqual(self.engine.last_away_info["away_seconds"], 25 * 60, delta=3)

    def test_away_answer_break_restarts_timer_and_logs_break(self) -> None:
        self.idle.val = 0.0
        self.run_for(10 * 60)
        self.go_idle(20 * 60)
        self.idle.val = 0.0
        self.assertEqual(self.run_for(1), "show_away_prompt")
        self.assertIsNone(self.engine.answer_away("break"))
        self.assertEqual(self.engine.state, wg.STATE_WORK)
        self.assertAlmostEqual(self.engine.remaining_seconds(), 30 * 60, delta=2)
        self.assertEqual(self.db.get_analytics_summary()["away_breaks"], 1)

    def test_away_answer_walk_logs_self_reported_walk(self) -> None:
        self.idle.val = 0.0
        self.go_idle(20 * 60)
        self.idle.val = 0.0
        self.run_for(1)
        self.assertEqual(self.engine.answer_away("walk"), "walk_logged")
        s = self.db.get_analytics_summary()
        self.assertEqual(s["self_reported_walks"], 1)
        self.assertEqual(s["honest_walks"], 0)  # not verified, so no honesty credit

    def test_away_answer_here_keeps_timer_and_shows_due_reminder(self) -> None:
        # e.g. reading or watching a video without touching the mouse
        self.idle.val = 0.0
        self.run_for(10 * 60)
        self.go_idle(25 * 60)  # reminder came due at 30 min while "away"
        self.idle.val = 0.0
        self.assertEqual(self.run_for(1), "show_away_prompt")
        self.assertIsNone(self.engine.answer_away("here"))
        self.assertEqual(self.run_for(1), "show_initial_prompt")
        # Sitting time includes the idle stretch, since the user said they were here.
        self.assertGreaterEqual(self.engine.prompt_context["seated_seconds"], 35 * 60 - 5)

    def test_away_answer_here_reshows_open_prompt(self) -> None:
        self.idle.val = 0.0
        self.assertEqual(self.run_for(30 * 60), "show_initial_prompt")
        self.go_idle(20 * 60)
        self.idle.val = 0.0
        self.assertEqual(self.run_for(1), "show_away_prompt")
        self.assertEqual(self.engine.answer_away("here"), "show_initial_prompt")
        self.assertEqual(self.engine.state, wg.STATE_PROMPT_INITIAL)

    def test_reminder_held_while_briefly_idle_then_shown(self) -> None:
        self.idle.val = 0.0
        self.run_for(28 * 60)
        # Stepped away for 5 min (less than a walk): reminder due at 30 is held...
        self.assertIsNone(self.go_idle(5 * 60))
        self.assertEqual(self.engine.reminder_held, "idle")
        # ...and appears the moment they're back.
        self.idle.val = 0.0
        self.assertEqual(self.run_for(1), "show_initial_prompt")

    # ---- calls / presentations

    def test_call_holds_reminder_then_prompts_with_call_length(self) -> None:
        self.idle.val = 0.0
        self.run_for(20 * 60)
        self.busy = "call|Teams"
        self.idle.val = 900.0  # silent listener: idle, but in a call -> NOT away
        self.assertIsNone(self.run_for(40 * 60))
        self.assertEqual(self.engine.reminder_held, "busy")
        self.assertFalse(self.engine.maybe_away)
        self.assertEqual(self.engine.busy_label, "call|Teams")
        # Call ends: after the short grace period the reminder appears with context.
        self.busy = None
        self.idle.val = 0.0
        ev = self.run_for(30)
        self.assertEqual(ev, "show_initial_prompt")
        ctx = self.engine.prompt_context
        self.assertEqual(ctx["held_for"], "busy")
        self.assertEqual(ctx["busy_label"], "call|Teams")
        self.assertAlmostEqual(ctx["busy_seconds"], 40 * 60, delta=5)
        self.assertGreaterEqual(ctx["seated_seconds"], 60 * 60)

    def test_brief_mic_drop_does_not_end_call(self) -> None:
        self.idle.val = 0.0
        self.run_for(29 * 60)
        self.busy = "call|Zoom"
        self.run_for(5 * 60)
        self.busy = None
        self.assertIsNone(self.run_for(3))  # within grace -> still treated as in the call
        self.busy = "call|Zoom"
        self.assertIsNone(self.run_for(60))
        self.assertEqual(self.engine.reminder_held, "busy")

    def test_hold_during_calls_can_be_turned_off(self) -> None:
        self.engine = self.make_engine(wg.AppSettings(**{**self.settings.__dict__, "hold_during_calls": False}))
        self.idle.val = 0.0
        self.busy = "call|Teams"
        self.assertEqual(self.run_for(30 * 60), "show_initial_prompt")

    def test_stuck_call_stops_holding_after_max(self) -> None:
        self.idle.val = 0.0
        self.busy = "call|Stuck"
        ev = self.run_for(int(wg.WalkEngine.BUSY_MAX_HOLD_SECONDS) + 10)
        self.assertEqual(ev, "show_initial_prompt")

    # ---- re-nag, working hours

    def test_unanswered_reminder_renags_only_when_present(self) -> None:
        self.idle.val = 0.0
        self.assertEqual(self.run_for(30 * 60), "show_initial_prompt")
        self.assertEqual(self.run_for(5 * 60), "renag")
        self.idle.val = 120.0  # not at the desk -> no nagging an empty room
        self.assertIsNone(self.run_for(6 * 60))

    def test_working_hours_turn_timer_off_and_restart_fresh(self) -> None:
        import time as _t
        base = _t.mktime(dt.datetime(2026, 12, 21, 17, 50).timetuple())  # a Monday
        self.clock.t = base
        st = wg.AppSettings(**{**self.settings.__dict__, "working_hours_enabled": True,
                               "work_day_start": "09:00", "work_day_end": "18:00"})
        self.engine = self.make_engine(st)
        self.idle.val = 0.0
        self.run_for(9 * 60)       # 17:59
        self.assertFalse(self.engine.off_hours)
        self.assertIsNone(self.run_for(2 * 60))  # 18:01: off, no reminder at 18:20
        self.assertTrue(self.engine.off_hours)
        self.assertIsNone(self.run_for(30 * 60))
        # Next morning (laptop left on): fresh timer at 09:00.
        self.clock.t = _t.mktime(dt.datetime(2026, 12, 22, 8, 59, 30).timetuple())
        self.engine.last_tick_at = self.clock.t
        self.assertEqual(self.run_for(60), "work_hours_started")
        self.assertAlmostEqual(self.engine.remaining_seconds(), 30 * 60, delta=40)

    def test_working_hours_overnight_and_weekend(self) -> None:
        st = wg.AppSettings(working_hours_enabled=True, work_day_start="22:00",
                            work_day_end="06:00", weekdays_only=False)
        self.assertFalse(st.is_outside_working_hours(dt.datetime(2026, 12, 21, 23, 0)))
        self.assertFalse(st.is_outside_working_hours(dt.datetime(2026, 12, 21, 5, 59)))
        self.assertTrue(st.is_outside_working_hours(dt.datetime(2026, 12, 21, 12, 0)))
        wk = wg.AppSettings(working_hours_enabled=True)
        self.assertTrue(wk.is_outside_working_hours(dt.datetime(2026, 12, 19, 10, 0)))  # Saturday
        self.assertEqual(wg.AppSettings(work_day_start="25:99").clamped().work_day_start, "09:00")
        self.assertEqual(wg.normalize_hhmm("9:5"), "09:05")

    # ---- persistence

    def test_restart_resumes_work_timer(self) -> None:
        e1 = self.make_engine(persist=True)
        self.idle.val = 0.0
        self.engine = e1
        self.run_for(12 * 60)
        e1.autosave(force=True)
        self.clock.advance(5)  # app restarted
        e2 = self.make_engine(persist=True)
        self.assertIsNone(e2.restore_saved_state())
        self.assertAlmostEqual(e2.remaining_seconds(), 18 * 60 - 5, delta=3)

    def test_restart_resumes_walk_in_progress(self) -> None:
        e1 = self.make_engine(persist=True)
        e1.choose_walk_now()
        e1.autosave(force=True)
        self.clock.advance(3 * 60)  # Windows Update reboot mid-walk
        e2 = self.make_engine(persist=True)
        self.assertEqual(e2.restore_saved_state(), "walk_resumed")
        self.assertEqual(e2.state, wg.STATE_WALK_MONITORING)
        self.engine = e2
        self.idle.val = 500.0
        self.assertEqual(self.run_for(13 * 60), "walk_verified_waiting_return")

    def test_restart_after_long_gap_starts_fresh(self) -> None:
        e1 = self.make_engine(persist=True)
        self.engine = e1
        self.idle.val = 0.0
        self.run_for(20 * 60)
        e1.autosave(force=True)
        self.clock.advance(10 * 3600)  # shut down overnight
        e2 = self.make_engine(persist=True)
        self.assertEqual(e2.restore_saved_state(), "natural_break_reset")
        self.assertAlmostEqual(e2.remaining_seconds(), 30 * 60, delta=2)

    def test_restart_reshows_open_prompt_and_ignores_garbage(self) -> None:
        e1 = self.make_engine(persist=True)
        e1.trigger_prompt_now()
        e1.autosave(force=True)
        e2 = self.make_engine(persist=True)
        self.assertEqual(e2.restore_saved_state(), "show_initial_prompt")
        self.db.set_meta("engine_state", "{not json")
        self.assertIsNone(self.make_engine(persist=True).restore_saved_state())

    # ---- goal / weekly summary

    def test_period_summary_counts_goal_days(self) -> None:
        monday = dt.date(2026, 12, 14)
        for day, n in [(0, 4), (1, 2), (2, 5)]:
            for k in range(n):
                self.db.log_event(wg.OUTCOME_HONEST_WALK, away_seconds=900,
                                  timestamp=dt.datetime.combine(monday + dt.timedelta(days=day), dt.time(9 + k)))
        self.db.log_event(wg.OUTCOME_BROKEN_PROMISE, timestamp=dt.datetime.combine(monday, dt.time(18)))
        self.db.log_event(wg.OUTCOME_AWAY_BREAK, away_seconds=3600, timestamp=dt.datetime.combine(monday, dt.time(13)))
        s = self.db.get_period_summary(monday, monday + dt.timedelta(days=6), daily_goal=4)
        self.assertEqual(s["walks"], 11)
        self.assertEqual(s["goal_days"], 2)
        self.assertAlmostEqual(s["honesty_rate"], 11 / 12 * 100)
        self.assertAlmostEqual(s["walk_minutes"], 11 * 15)  # breaks don't count as walk minutes

    def test_clock_moved_backwards_keeps_remaining_time(self) -> None:
        self.run_for(10 * 60)
        before = self.engine.remaining_seconds()
        self.clock.advance(-3600)
        self.assertIsNone(self.engine.tick())
        self.assertAlmostEqual(self.engine.remaining_seconds(), before, delta=2)

    def test_changing_work_length_applies_to_running_timer(self) -> None:
        self.run_for(10 * 60)
        new = wg.AppSettings(**{**self.settings.__dict__, "work_minutes": 45})
        self.engine.apply_settings(new)
        self.assertAlmostEqual(self.engine.remaining_seconds(), 35 * 60, delta=2)
        # Shorter than time already worked -> reminder on the next tick.
        new = wg.AppSettings(**{**self.settings.__dict__, "work_minutes": 5})
        self.engine.apply_settings(new)
        self.assertEqual(self.run_for(1), "show_initial_prompt")

    def test_changing_work_length_while_paused(self) -> None:
        self.run_for(10 * 60)
        self.engine.toggle_pause()
        new = wg.AppSettings(**{**self.settings.__dict__, "work_minutes": 60})
        self.engine.apply_settings(new)
        self.assertTrue(self.engine.paused)
        self.assertAlmostEqual(self.engine.remaining_seconds(), 50 * 60, delta=2)

    def test_settings_are_clamped_and_bad_values_ignored(self) -> None:
        with self.db._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
                [("work_minutes", "abc"), ("walk_minutes", "-4"), ("grace_seconds", "99999")],
            )
        s = self.db.load_settings()
        self.assertEqual(s.work_minutes, 30)
        self.assertEqual(s.walk_minutes, 1)
        self.assertEqual(s.grace_seconds, wg.SETTING_LIMITS["grace_seconds"][1])

    def test_corrupt_database_is_backed_up_and_replaced(self) -> None:
        bad = Path(self.tmpdir.name) / "bad.db"
        bad.write_bytes(b"this is not a sqlite database" * 100)
        db = wg.WalkDatabase(bad)
        self.assertIsNotNone(db.recovered_backup)
        self.assertTrue(db.recovered_backup.exists())
        db.log_event(wg.OUTCOME_SKIPPED)
        self.assertEqual(db.count_events(), 1)

    def test_test_reminder_resets_stale_snooze_count(self) -> None:
        self.engine.trigger_prompt_now()
        self.engine.choose_snooze_later()
        self.engine.choose_snooze_declined()
        self.engine.trigger_prompt_now()
        self.assertEqual(self.engine.current_snooze_count, 0)

    def test_duration_labels(self) -> None:
        self.assertEqual(wg.fmt_duration_short(12), "12s")
        self.assertEqual(wg.fmt_duration_short(15 * 60), "15 min")
        self.assertEqual(wg.fmt_duration_short(90 * 60), "1h 30m")
        demo = wg.AppSettings(demo_mode=True)
        self.assertEqual(demo.walk_label(), "18s")


    # ---- walk credit: hours away from the laptop aren't hours of walking

    def with_settings(self, **changes):
        return wg.AppSettings(**{**self.settings.__dict__, **changes})

    def test_overnight_absence_after_a_walk_is_not_all_walk_minutes(self) -> None:
        self.engine.choose_walk_now()
        self.assertEqual(self.run_for(15 * 60), "walk_verified_waiting_return")
        self.clock.advance(14 * 3600)  # went home after the walk
        self.idle.val = 0.0
        self.assertEqual(self.engine.tick(), "user_returned_reset_work")
        self.assertEqual(self.db.get_analytics_summary()["total_walk_minutes"], 60)
        self.assertGreater(self.engine.last_return_info["away_seconds"], 14 * 3600)

    def test_walk_finished_during_sleep_is_dated_when_it_finished(self) -> None:
        self.engine.choose_walk_now()
        self.clock.advance(3 * 86400)  # lid closed on the way out, opened 3 days later
        self.assertEqual(self.engine.tick(), "walk_verified_waiting_return")
        ev = self.db.get_recent_events()[0]
        self.assertLess(ev["date_str"], (dt.date.today() - dt.timedelta(days=1)).isoformat())
        self.assertLessEqual(ev["away_seconds"], 3600)

    def test_overnight_sleep_is_not_logged_as_a_break(self) -> None:
        self.run_for(60)
        self.clock.advance(10 * 3600)
        self.assertEqual(self.engine.tick(), "natural_break_reset")
        self.assertEqual(self.db.count_events(), 0)

    def test_overnight_unlocked_idle_starts_fresh_without_asking(self) -> None:
        self.idle.val = 0.0
        self.run_for(60)
        self.idle.val = 1000.0
        self.run_for(1)
        self.assertTrue(self.engine.maybe_away)
        for _ in range(20):  # 15 h, in steps short enough not to look like sleep
            self.engine._away_started_at -= 45 * 60
        self.idle.val = 0.0
        self.assertEqual(self.run_for(1), "natural_break_reset")
        self.assertEqual(self.engine.state, wg.STATE_WORK)

    # ---- walks: lock screen, short walks

    def test_input_on_the_lock_screen_is_not_cheating_or_a_return(self) -> None:
        self.engine.choose_walk_now()
        self.run_for(30)
        self.locked = True
        self.idle.val = 0.0  # something resting on the mouse
        self.assertEqual(self.run_for(15 * 60), "walk_verified_waiting_return")
        self.assertIsNone(self.run_for(10))  # still at the lock screen: not back yet
        self.locked = False
        self.assertEqual(self.run_for(1), "user_returned_reset_work")

    def test_short_walk_cannot_be_swallowed_by_grace_or_allowance(self) -> None:
        self.engine = self.make_engine(
            self.with_settings(walk_minutes=1, grace_seconds=300, cheat_threshold_seconds=300))
        self.engine.choose_walk_now()
        self.idle.val = 0.0  # typing the whole time
        self.assertEqual(self.run_for(60), "caught_using_laptop")

    # ---- popups that are left unanswered

    def _get_caught(self) -> None:
        self.engine.choose_walk_now()
        self.idle.val = 0.0
        self.assertEqual(self.run_for(60), "caught_using_laptop")

    def test_unanswered_caught_popup_renags_and_recovers_after_a_break(self) -> None:
        self._get_caught()
        self.assertEqual(self.run_for(5 * 60), "renag")
        self.clock.advance(3600)
        self.assertEqual(self.engine.tick(), "natural_break_reset")
        self.assertEqual(self.engine.state, wg.STATE_WORK)

    def test_unanswered_away_popup_then_locked_break_counts_it_all_once(self) -> None:
        self.idle.val = 0.0
        self.run_for(60)
        self.go_idle(16 * 60)
        self.idle.val = 0.0
        self.assertEqual(self.run_for(1), "show_away_prompt")
        self.locked = True
        self.assertIsNone(self.go_idle(20 * 60))
        self.locked = False
        self.idle.val = 0.0
        self.assertEqual(self.run_for(1), "natural_break_reset")
        events = self.db.get_recent_events()
        self.assertEqual([e["outcome"] for e in events], [wg.OUTCOME_AWAY_BREAK])
        self.assertAlmostEqual(events[0]["away_seconds"], 36 * 60, delta=5)

    def test_bumped_mouse_does_not_hide_a_long_locked_break(self) -> None:
        self.idle.val = 0.0
        self.run_for(28 * 60)
        self.locked = True
        for _ in range(4):  # locked for 40 min, desk bumped every 10
            self.idle.val = 0.0
            self.assertIsNone(self.go_idle(10 * 60))
        self.locked = False
        self.idle.val = 0.0
        self.assertEqual(self.run_for(1), "natural_break_reset")

    # ---- calls

    def test_stuck_call_is_not_reported_as_just_ended(self) -> None:
        self.idle.val = 0.0
        self.busy = "call|Stuck"
        self.assertEqual(
            self.run_for(int(wg.WalkEngine.BUSY_MAX_HOLD_SECONDS) + 10), "show_initial_prompt")
        self.assertIsNone(self.engine.prompt_context["held_for"])

    def test_turning_off_call_hold_mid_call_does_not_claim_it_ended(self) -> None:
        self.idle.val = 0.0
        self.busy = "call|Teams"
        self.run_for(31 * 60)
        self.assertEqual(self.engine.reminder_held, "busy")
        self.engine.apply_settings(self.with_settings(hold_during_calls=False))
        self.assertEqual(self.run_for(1), "show_initial_prompt")
        self.assertIsNone(self.engine.prompt_context["held_for"])

    def test_longer_interval_clears_a_held_reminder(self) -> None:
        self.idle.val = 0.0
        self.busy = "call|Teams"
        self.run_for(31 * 60)
        self.engine.apply_settings(self.with_settings(work_minutes=60))
        self.assertIsNone(self.engine.reminder_held)
        self.assertGreater(self.engine.remaining_seconds(), 28 * 60)

    # ---- working hours

    def test_overnight_shift_belongs_to_the_day_it_started(self) -> None:
        st = wg.AppSettings(working_hours_enabled=True, work_day_start="22:00",
                            work_day_end="06:00", weekdays_only=True)
        self.assertFalse(st.is_outside_working_hours(dt.datetime(2026, 12, 19, 2, 0)))  # Fri night -> Sat 02:00
        self.assertTrue(st.is_outside_working_hours(dt.datetime(2026, 12, 21, 2, 0)))   # Sun night -> Mon 02:00
        self.assertTrue(st.is_outside_working_hours(dt.datetime(2026, 12, 19, 23, 0)))  # Sat 23:00

    def test_next_work_start(self) -> None:
        st = wg.AppSettings(working_hours_enabled=True)
        nxt = st.next_work_start
        self.assertEqual(nxt(dt.datetime(2026, 12, 21, 7, 0)), dt.datetime(2026, 12, 21, 9, 0))
        self.assertEqual(nxt(dt.datetime(2026, 12, 18, 19, 0)), dt.datetime(2026, 12, 21, 9, 0))  # Fri -> Mon

    # ---- persistence: bad clocks and bad data

    def _snapshot(self, **changes):
        e1 = self.make_engine(persist=True)
        e1.autosave(force=True)
        snap = json.loads(self.db.get_meta("engine_state"))
        snap.update(changes)
        self.db.set_meta("engine_state", json.dumps(snap))

    def test_restart_after_clock_was_set_back_keeps_a_sane_timer(self) -> None:
        self._snapshot()
        self.clock.advance(-86400)
        e2 = self.make_engine(persist=True)
        e2.restore_saved_state()
        self.assertLessEqual(e2.remaining_seconds(), 30 * 60)

    def test_restart_ignores_snapshots_with_bad_values(self) -> None:
        for bad in ({"phase_end_at": None}, {"phase_end_at": "soon"}, {"phase_duration": float("nan")},
                    {"current_snooze_count": "x"}, {"last_away_info": [1]}, {"prompt_context": None},
                    {"phase_end_at": 9e15}):
            with self.subTest(bad=bad):
                self._snapshot(**bad)
                e2 = self.make_engine(persist=True)
                e2.restore_saved_state()
                e2.tick()
                self.assertEqual(e2.state, wg.STATE_WORK)
                self.assertLessEqual(e2.remaining_seconds(), 30 * 60)

    def test_restart_accepts_saves_with_leftover_pause_values(self) -> None:
        # Paused early in a 60 min timer, resumed, then switched to 5 min and paused again.
        e = self.make_engine(self.with_settings(work_minutes=60), persist=True)
        e.toggle_pause()
        e.toggle_pause()
        e.apply_settings(self.with_settings(work_minutes=5))
        for paused in (False, True):
            with self.subTest(paused=paused):
                if paused:
                    e.toggle_pause()
                    e.apply_settings(self.with_settings(work_minutes=3))
                e.autosave(force=True)
                e2 = self.make_engine(e.settings, persist=True)
                e2.restore_saved_state()
                self.assertEqual(e2.paused, paused)
                self.assertAlmostEqual(e2.remaining_seconds(), e.remaining_seconds(), delta=1)
                self.assertEqual(e2.phase_duration, e.phase_duration)

    def test_walk_that_ended_while_app_was_closed_is_asked_about_not_verified(self) -> None:
        e1 = self.make_engine(persist=True)
        e1.choose_walk_now()
        e1.autosave(force=True)
        self.clock.advance(20 * 60)  # app closed; nobody was watching the keyboard
        e2 = self.make_engine(persist=True)
        self.assertEqual(e2.restore_saved_state(), "show_away_prompt")
        self.assertEqual(self.db.get_analytics_summary()["honest_walks"], 0)
        self.assertEqual(e2.answer_away("walk"), "walk_logged")
        self.assertEqual(self.db.get_analytics_summary()["self_reported_walks"], 1)

    def test_autosave_keeps_working_after_clock_moves_back(self) -> None:
        e = self.make_engine(persist=True)
        self.engine = e
        self.run_for(5)
        self.clock.advance(-7200)
        self.run_for(40)
        saved_at = json.loads(self.db.get_meta("engine_state"))["saved_at"]
        self.assertLess(abs(self.clock() - saved_at), 31)

    # ---- database

    def test_locked_database_is_not_mistaken_for_corruption(self) -> None:
        self.db.log_event(wg.OUTCOME_SKIPPED)
        path = self.db.db_path
        with mock.patch.object(wg.WalkDatabase, "_init_db",
                               side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                wg.WalkDatabase(path)
        self.assertEqual(list(path.parent.glob("*.corrupt-*")), [])
        self.assertEqual(wg.WalkDatabase(path).count_events(), 1)

    def test_events_in_the_same_second_list_newest_first(self) -> None:
        when = dt.datetime(2026, 12, 21, 10, 0, 0)
        ids = [self.db.log_event(wg.OUTCOME_SKIPPED, timestamp=when) for _ in range(5)]
        self.assertEqual([e["id"] for e in self.db.get_recent_events()], ids[::-1])
        self.assertEqual([e["id"] for e in self.db.get_recent_events(date_filter="2026-12-21")], ids[::-1])



class TestWalkGuardApp(unittest.TestCase):
    """Drives the real window (no tray, no sound, throwaway data folder)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmpdir.cleanup)
        for p in (
            mock.patch.dict(os.environ, {wg.DATA_DIR_ENV: cls.tmpdir.name}),
            mock.patch.object(wg, "pystray", None),
            mock.patch.object(wg, "play_chime", lambda *_a: None),
            mock.patch.object(wg, "presenting_kind", lambda: "presentation"),  # popups never steal focus
            mock.patch.object(wg, "apps_using_mic_or_camera", lambda: []),
            mock.patch.object(wg, "start_show_request_listener", lambda _cb: None),
            mock.patch.object(wg.updates, "fetch_latest", lambda _v: None),  # never the network
            mock.patch.object(wg.messagebox, "askyesno", lambda *_a, **_k: True),
        ):
            p.start()
            cls.addClassCleanup(p.stop)
        try:
            cls.app = wg.WalkGuardApp()
        except wg.tk.TclError as exc:
            raise unittest.SkipTest(f"no display: {exc}")
        cls.app.root.withdraw()
        cls.addClassCleanup(cls.app._quit_completely)
        cls.errors = []
        cls.app._notify_error_once = cls.errors.append

    def setUp(self) -> None:
        self.app._close_active_popup()
        self.idle = 0.0
        self.engine = self.app.engine
        self.engine.idle_provider = lambda: self.idle
        self.engine.lock_provider = lambda: False
        self.engine.busy_provider = lambda: None
        self.app._fill_settings_form(wg.AppSettings())
        self.app._on_save_settings()
        self.engine.start_work_timer()
        with self.app.db._connect() as conn:
            conn.execute("DELETE FROM events")

    def tearDown(self) -> None:
        self.app.root.update_idletasks()
        self.assertEqual(self.errors, [])

    def popup_buttons(self):
        found = []

        def walk(w):
            for child in w.winfo_children():
                if isinstance(child, wg.tk.Button):
                    found.append(child)
                walk(child)
        walk(self.app._active_popup)
        return found

    def test_every_tab_renders_in_every_state(self) -> None:
        for state in wg.ALL_STATES:
            self.engine.state = state
            for tab in self.app.pages:
                with self.subTest(state=state, tab=tab):
                    self.app._switch_tab(tab)
                    self.app._render_timer_ring()
        self.app._switch_tab("timer")

    def test_preview_records_nothing_and_keeps_the_timer(self) -> None:
        end = self.engine.phase_end_at
        self.app._on_test_prompt()
        self.popup_buttons()[1].invoke()  # "Later"
        self.assertIsNone(self.app._active_popup)
        self.assertEqual(self.engine.state, wg.STATE_WORK)
        self.assertEqual(self.engine.phase_end_at, end)
        self.assertEqual(self.app.db.count_events(), 0)

    def test_every_answer_popup_can_be_reopened_and_answered(self) -> None:
        cases = {
            wg.STATE_PROMPT_INITIAL: 3, wg.STATE_PROMPT_AFTER_SNOOZE: 4,
            wg.STATE_PROMPT_AWAY: 3, wg.STATE_CAUGHT: 2,
        }
        self.assertEqual(set(cases), set(wg.ANSWER_STATES))
        for state, n_buttons in cases.items():
            for i in range(n_buttons):
                with self.subTest(state=state, button=i):
                    self.engine.start_work_timer()
                    self.engine.state = state
                    self.app._close_active_popup()
                    self.app._handle_engine_event("renag")  # window lost: must come back
                    self.popup_buttons()[i].invoke()
                    self.assertNotIn(self.engine.state, wg.ANSWER_STATES)

    def test_settings_form_validates_and_tracks_unsaved_changes(self) -> None:
        app = self.app
        self.assertFalse(app._has_unsaved_settings())
        app.setting_vars["work_minutes"].set("45")
        self.assertTrue(app._has_unsaved_settings())
        for key, bad in (("work_minutes", "0"), ("walk_minutes", "abc"), ("work_day_start", "25:00")):
            with self.subTest(key=key):
                app._fill_settings_form(wg.AppSettings())
                app.setting_vars[key].set(bad)
                app._on_save_settings()
                self.assertEqual(app.settings, wg.AppSettings())
        app._fill_settings_form(wg.AppSettings(work_minutes=45, ignore_call_apps=" Discord ,, obs64 "))
        app._on_save_settings()
        self.assertEqual(app.settings.work_minutes, 45)
        self.assertEqual(app.db.load_settings().ignore_call_apps, "Discord, obs64")
        self.assertFalse(app._has_unsaved_settings())

    def test_identical_working_hours_are_rejected(self) -> None:
        self.app._fill_settings_form(
            wg.AppSettings(working_hours_enabled=True, work_day_start="09:00", work_day_end="9:00"))
        self.app._on_save_settings()
        self.assertFalse(self.app.settings.working_hours_enabled)

    # ---- updates

    RELEASE = wg.updates.Release("99.0.0", "https://example.invalid", 1, "0" * 64)

    def offer_update(self, state=None):
        app = self.app
        self.addCleanup(lambda: (app.updater._set(state=wg.updates.IDLE, release=None, installer=None, error="")))
        app.updater._set(state=state or wg.updates.AVAILABLE, release=self.RELEASE,
                         installer=Path(self.tmpdir.name) / "setup.exe")
        return app

    def test_update_card_and_header_follow_the_updater(self) -> None:
        app = self.app
        self.assertEqual(app.header_update_btn.winfo_manager(), "")
        self.offer_update()
        self.assertEqual(app.header_update_btn.cget("text"), "Update to 99.0.0")
        self.assertEqual(app.header_update_btn.winfo_manager(), "pack")
        self.assertEqual(app.update_btn.cget("text"), "Open Download Page")  # running from source
        for state in (wg.updates.CHECKING, wg.updates.DOWNLOADING, wg.updates.INSTALLING):
            app.updater._set(state=state)
            self.assertEqual(app.update_btn.cget("state"), "disabled")
        app.updater._set(state=wg.updates.AVAILABLE, error="No internet")
        self.assertEqual(app.update_status_lbl.cget("text"), "No internet")
        self.assertEqual(app.update_btn.cget("state"), "normal")

    def test_finished_download_never_interrupts(self) -> None:
        app = self.offer_update(wg.updates.READY)
        with mock.patch.object(app, "_install_update") as install:
            for state in (wg.STATE_WALK_MONITORING, wg.STATE_AWAITING_RETURN) + wg.ANSWER_STATES:
                self.engine.state = state
                app._on_update_downloaded()
            self.engine.start_work_timer()
            app.setting_vars["work_minutes"].set("45")
            app._on_update_downloaded()
            install.assert_not_called()
            app._fill_settings_form(app.settings)
            app._on_update_downloaded()
            install.assert_called_once()

    def test_install_quits_only_if_the_installer_started(self) -> None:
        for started in (False, True):
            with self.subTest(started=started):
                app = self.offer_update(wg.updates.READY)
                with mock.patch.object(app.updater, "install", lambda done: done(started)), \
                        mock.patch.object(app, "_shut_down") as shut_down:
                    app._install_update()
                self.assertEqual(shut_down.called, started)
                self.assertEqual(app.db.get_meta("update_pending"), "99.0.0" if started else None)
        app.db.set_meta("update_pending", None)

    def test_first_start_after_an_update_says_how_it_went(self) -> None:
        app = self.app
        folder = app.updater.folder
        folder.mkdir(exist_ok=True)
        used = folder / "WalkGuard-Setup-1.0.0.exe"
        for pending, words, kept in (("99.0.0", "didn't finish", True), (wg.APP_VERSION, "Updated to", False)):
            with self.subTest(pending=pending):
                used.write_bytes(b"x")
                app.db.set_meta("update_pending", pending)
                app._finish_last_update()
                self.assertIn(words, app.update_status_lbl.cget("text"))
                self.assertEqual(used.exists(), kept)
                self.assertIsNone(app.db.get_meta("update_pending"))
        app._update_result = ("", "")

    def test_background_check_runs_once_a_day_and_notifies_once(self) -> None:
        app = self.offer_update()
        checks, notes = [], []

        def fake_check(done, quiet=False):
            checks.append(quiet)
            done(True)

        with mock.patch.object(app.updater, "check", fake_check), \
                mock.patch.object(app, "_send_win11_notification", lambda *a: notes.append(a)):
            app.db.set_meta("last_update_check", None)
            app._auto_check_updates()
            app._auto_check_updates()  # just checked
            self.assertEqual((checks, len(notes)), ([True], 1))
            for last in ("0", "9999999999999", "garbage"):  # long ago, clock set back, damaged
                app.db.set_meta("last_update_check", last)
                app._auto_check_updates()
            self.assertEqual((len(checks), len(notes)), (4, 1))
            app.settings.auto_update_check = False
            app.db.set_meta("last_update_check", None)
            app._auto_check_updates()
            self.assertEqual(len(checks), 4)


class TestSingleInstance(unittest.TestCase):
    def test_second_launch_waits_for_a_copy_that_is_still_starting(self) -> None:
        signals = iter([False, False, True])
        with mock.patch.object(wg, "acquire_single_instance_mutex", lambda: (False, None)), \
                mock.patch.object(wg, "signal_existing_instance", lambda: next(signals)):
            self.assertEqual(wg.become_or_signal_instance(5), (False, None, True))

    def test_second_launch_takes_over_from_a_copy_that_is_quitting(self) -> None:
        mutex = iter([(False, None), (True, "handle")])
        with mock.patch.object(wg, "acquire_single_instance_mutex", lambda: next(mutex)), \
                mock.patch.object(wg, "signal_existing_instance", lambda: False):
            self.assertEqual(wg.become_or_signal_instance(5), (True, "handle", False))

    def test_gives_up_when_the_other_copy_never_answers(self) -> None:
        with mock.patch.object(wg, "acquire_single_instance_mutex", lambda: (False, None)), \
                mock.patch.object(wg, "signal_existing_instance", lambda: False):
            self.assertEqual(wg.become_or_signal_instance(0.3), (False, None, False))



if __name__ == "__main__":
    unittest.main(verbosity=2)
