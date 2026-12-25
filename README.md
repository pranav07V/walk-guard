# WalkGuard — Windows 11 Walk Reminder & Honesty Tracker

A lightweight Windows 11 desktop app (Python 3.11 + Tkinter + native Win32 APIs + SQLite) that reminds you to take a 15-minute walk every 30 minutes, verifies whether you actually stepped away from your laptop, waits for your return before resetting the 30-minute timer, and tracks every decision in a daily heatmap and honesty analytics dashboard.

## Install
1. Download **[WalkGuard-Setup.exe](https://github.com/pranav07V/walk-guard/releases/latest/download/WalkGuard-Setup.exe)** and run it. It installs for your user only, so no admin rights are needed.
   Windows may say *"Windows protected your PC"* because the installer isn't code-signed: click **More info → Run anyway**.
2. Start WalkGuard from the Start menu. To have it start with Windows, click **Start with Windows** at the bottom of **Settings**.
3. Want to test the whole flow in ~30 seconds? In **Settings**, enable **Demo mode (12s work / 18s walk)** and click **Save Settings**. To just see what a reminder looks like, click **Preview Reminder** on the Timer tab — previews are never recorded.

Uninstall it like any app, from Windows Settings → Apps. Your walk history stays in `%LOCALAPPDATA%\WalkGuard`; delete that folder too if you don't want it.

## Updates
WalkGuard asks GitHub once a day whether a newer version is out (you can turn this off in **Settings**; nothing about you is sent). When there is one, a green **Update** button appears: one click downloads it, checks it against GitHub's SHA-256 for the file, installs it and restarts with your timer, settings and history intact. Nothing is installed without that click, and a failed update puts the previous version back.

## How It Works
- **30-Minute Work Timer**: Counts down while you work, then pops up an always-on-top reminder.
- **"I'll Do It Now" (15-Minute Honesty Monitor)**:
  - Gives you a **20-second grace period** to stand up or lock your screen (`Win+L`).
  - Uses Windows' `GetLastInputInfo` API to monitor real keyboard/mouse usage. Accidental 1–2s mouse bumps are ignored, but **15+ seconds of active usage** flags a **Broken Promise** ("Said I'll do it, didn't") and asks if you want to restart the walk or reset the 30-minute timer.
  - Uses **wall-clock timestamps**, so locking your screen or putting your laptop to sleep still counts honestly. A single walk is credited with at most 60 minutes, so going home after one doesn't log 14 hours of walking.
  - Once 15 minutes pass cleanly, it enters **Awaiting Return** and waits until you actually come back to your laptop before resetting the 30-minute work timer.
- **"Later (+15 min)" (Snooze Tracking)**:
  - Logs your +15m request, reminds you after 15 minutes, and tracks whether you then walk, ask for another +15m, or say **No** (which logs it and resets the 30-minute work timer).
- **Knows when you're away or busy**:
  - **Locked screen (Win+L) or sleep**: the work timer stops; away for at least a walk's length counts as a break and a fresh timer starts when you're back. (More than 4 hours is the end of your day, not a break, so it isn't logged.)
  - **Idle with the screen unlocked**: reminders wait, and when you return it asks whether you took a walk, were away, or were here all along (reading / watching).
  - **Calls & presentations** (mic/camera in use, presentation mode, full-screen games): the timer keeps counting, but the reminder waits until it's over — then tells you how long you've been sitting.
  - **Working hours** (optional): no timer outside your hours; a fresh one starts when your day begins.
  - Unanswered reminders re-chime every few minutes while you're at the desk, and the timer survives restarts and reboots. If a walk ends while the app is closed it can't be verified, so you're asked about it.
- **Daily goal & weekly recap**: set a walks-per-day goal; get a notification when you hit it and a short summary of last week every Monday.
- **Daily Heatmap & Analytics**:
  - **26-week GitHub-style heatmap** with hover tooltips, click-to-inspect daily logs, and red dot indicators on days with broken promises.
  - **Honesty Analytics**: Honesty Rate %, Honest Walks, Said "Now" But Didn't (plus average time before caving), Snooze follow-through breakdown, 14-day bar chart, streaks, and one-click CSV export.
- **Data Storage**: Automatically saved in `%LOCALAPPDATA%\WalkGuard\walkguard.db`.
- **Windows 11 Startup**: Toggle **Start with Windows** at the bottom of **Settings**.

## Development
- **Run from source** (Python 3.11): `python -m pip install -r requirements.txt`, then double-click `Launch_WalkGuard.vbs` or `WalkGuard.pyw`.
- **Tests**: `python -m unittest`
- **Release a new version**: raise `APP_VERSION` in `WalkGuard.py` and push to `main`. GitHub runs the tests, builds the installer, tries installing and starting it, and publishes the release; installed copies then offer the update. A push that doesn't change the version only runs the tests.
- **Test build on your own PC** (optional): run `Build_WalkGuard_Exe.bat`. The result is `dist\WalkGuard\WalkGuard.exe`, plus the installer if [Inno Setup 6](https://jrsoftware.org/isinfo.php) is installed.
