# WalkGuard — Windows 11 Walk Reminder & Honesty Tracker

A lightweight, zero-dependency Windows 11 desktop app (Python 3.11 + Tkinter + native Win32 APIs + SQLite) that reminds you to take a 15-minute walk every 30 minutes, verifies whether you actually stepped away from your laptop, waits for your return before resetting the 30-minute timer, and tracks every decision in a daily heatmap and honesty analytics dashboard.

## Quick Start (Windows 11)
1. Extract `WalkGuard_Win11.zip` to any folder you like.
2. Double-click **`Launch_WalkGuard.vbs`** (or double-click **`WalkGuard.pyw`** directly) — it runs with no console window.
3. Want to test the whole flow in ~30 seconds? Go to **History & Settings**, enable **Demo Mode (12s work / 18s walk / 10s snooze)**, and click **Save Settings** (or click **Test Reminder** on the Timer tab).

## How It Works
- **30-Minute Work Timer**: Counts down while you work, then pops up an always-on-top reminder.
- **"I'll Do It Now" (15-Minute Honesty Monitor)**:
  - Gives you a **20-second grace period** to stand up or lock your screen (`Win+L`).
  - Uses Windows' `GetLastInputInfo` API to monitor real keyboard/mouse usage. Accidental 1–2s mouse bumps are ignored, but **15+ seconds of active usage** flags a **Broken Promise** ("Said I'll do it, didn't") and asks if you want to restart the walk or reset the 30-minute timer.
  - Uses **wall-clock timestamps**, so locking your screen or putting your laptop to sleep still counts honestly.
  - Once 15 minutes pass cleanly, it enters **Awaiting Return** and waits until you actually come back to your laptop before resetting the 30-minute work timer.
- **"Later (+15 min)" (Snooze Tracking)**:
  - Logs your +15m request, reminds you after 15 minutes, and tracks whether you then walk, ask for another +15m, or say **No** (which logs it and resets the 30-minute work timer).
- **Knows when you're away or busy**:
  - **Locked screen (Win+L) or sleep**: the work timer stops; away for at least a walk's length counts as a break and a fresh timer starts when you're back.
  - **Idle with the screen unlocked**: reminders wait, and when you return it asks whether you took a walk, were away, or were here all along (reading / watching).
  - **Calls & presentations** (mic/camera in use, presentation mode, full-screen games): the timer keeps counting, but the reminder waits until it's over — then tells you how long you've been sitting.
  - **Working hours** (optional): no timer outside your hours; a fresh one starts when your day begins.
  - Unanswered reminders re-chime every few minutes while you're at the desk, and the timer survives restarts and reboots (even mid-walk).
- **Daily goal & weekly recap**: set a walks-per-day goal; get a notification when you hit it and a short summary of last week every Monday.
- **Daily Heatmap & Analytics**:
  - **26-week GitHub-style heatmap** with hover tooltips, click-to-inspect daily logs, and red dot indicators on days with broken promises.
  - **Honesty Analytics**: Honesty Rate %, Honest Walks, Said "Now" But Didn't (plus average time before caving), Snooze follow-through breakdown, 14-day bar chart, streaks, and one-click CSV export.
- **Data Storage**: Automatically saved in `%LOCALAPPDATA%\WalkGuard\walkguard.db`.
- **Windows 11 Startup**: Toggle **Run on Win11 Startup** inside **History & Settings**.
