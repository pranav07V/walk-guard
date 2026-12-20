import datetime as dt
import importlib.machinery
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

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
        self.clock.advance(8 * 60 * 60)  # lid closed overnight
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
