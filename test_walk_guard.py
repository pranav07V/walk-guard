import datetime as dt
import importlib.machinery
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

# Load WalkGuard.pyw as a module cleanly
MODULE_PATH = Path(__file__).resolve().parent / "WalkGuard.pyw"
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
        self.engine = wg.WalkEngine(
            self.db, self.settings, clock=self.clock, idle_provider=self.idle
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_honest_walk_and_wait_for_return_reset(self) -> None:
        # 30 mins of work -> initial prompt
        self.clock.advance(30 * 60)
        self.assertEqual(self.engine.tick(), "show_initial_prompt")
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
        self.clock.advance(30 * 60)
        self.assertEqual(self.engine.tick(), "show_initial_prompt")

        # User clicks "Later (+15 min)"
        self.engine.choose_snooze_later()
        self.assertEqual(self.engine.state, wg.STATE_SNOOZE)
        self.assertEqual(self.engine.current_snooze_count, 1)

        # 15 minutes pass -> post-snooze prompt
        self.clock.advance(15 * 60)
        self.assertEqual(self.engine.tick(), "show_snooze_prompt")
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
