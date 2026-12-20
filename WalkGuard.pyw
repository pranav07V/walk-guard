#!/usr/bin/env python3
"""
WalkGuard launcher (no console window).

All of the app lives in WalkGuard.py — this file only starts it, so double-clicking
WalkGuard.pyw or using Launch_WalkGuard.vbs always runs the current version.
"""

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

APP_PATH = Path(__file__).resolve().with_name("WalkGuard.py")


def _show_error(message: str) -> None:
    # pythonw has no console, so report problems in a dialog.
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("WalkGuard couldn't start", message)
        root.destroy()
    except Exception:
        pass


def main() -> None:
    if not APP_PATH.exists():
        _show_error(f"WalkGuard.py was not found next to this launcher:\n{APP_PATH.parent}")
        return
    # Load by explicit path: on Windows a plain "import WalkGuard" can resolve to this
    # .pyw file itself, since .pyw is also an importable source suffix there.
    loader = importlib.machinery.SourceFileLoader("walkguard_app", str(APP_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module  # required for its dataclasses to resolve
    try:
        loader.exec_module(module)
    except Exception as exc:
        _show_error(f"Couldn't load WalkGuard.py:\n{type(exc).__name__}: {exc}")
        return
    module.main()


if __name__ == "__main__":
    main()
