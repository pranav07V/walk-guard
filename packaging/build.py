#!/usr/bin/env python3
"""Build WalkGuard: dist/WalkGuard/ (the app) and dist/WalkGuard-Setup.exe (the installer).

    python packaging/build.py                app, plus the installer if Inno Setup is installed
    python packaging/build.py --installer    fail if the installer can't be built (used for releases)
    python packaging/build.py --version      print the version and exit
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

VERSION_INFO = """VSVersionInfo(
  ffi=FixedFileInfo(filevers={t}, prodvers={t}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('FileDescription', 'WalkGuard'),
      StringStruct('FileVersion', '{v}'),
      StringStruct('InternalName', 'WalkGuard'),
      StringStruct('OriginalFilename', 'WalkGuard.exe'),
      StringStruct('ProductName', 'WalkGuard'),
      StringStruct('ProductVersion', '{v}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""


def app_version() -> str:
    source = (ROOT / "WalkGuard.py").read_text(encoding="utf-8")
    m = re.search(r'^APP_VERSION = "(\d+\.\d+\.\d+)"$', source, re.MULTILINE)
    if m is None:
        sys.exit('WalkGuard.py must contain a line like: APP_VERSION = "1.2.3"')
    return m[1]


def find_inno_setup() -> "str | None":
    candidates = [shutil.which("ISCC")]
    for base in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        if os.environ.get(base):
            folder = Path(os.environ[base])
            candidates.append(str((folder / "Programs" if base == "LOCALAPPDATA" else folder)
                                  / "Inno Setup 6" / "ISCC.exe"))
    return next((c for c in candidates if c and Path(c).exists()), None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--installer", action="store_true")
    parser.add_argument("--version", action="store_true")
    args = parser.parse_args()
    version = app_version()
    if args.version:
        print(version)
        return

    iscc = find_inno_setup()
    if args.installer and iscc is None:
        sys.exit("Inno Setup 6 is needed to build the installer: https://jrsoftware.org/isdl.php")

    (ROOT / "build").mkdir(exist_ok=True)
    numbers = tuple(int(n) for n in version.split(".")) + (0,)
    (ROOT / "build" / "version_info.txt").write_text(VERSION_INFO.format(t=numbers, v=version), encoding="utf-8")
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--log-level=WARN",
                    "WalkGuard.spec"], cwd=ROOT, check=True)
    exe = ROOT / "dist" / "WalkGuard" / "WalkGuard.exe"
    subprocess.run([str(exe), "--self-test"], check=True, timeout=120)
    print(f"WalkGuard {version}: {exe}")

    if iscc is None:
        print("Installer skipped (Inno Setup 6 isn't installed). GitHub builds it for releases.")
        return
    subprocess.run([iscc, "/Q", f"/DAppVersion={version}", str(ROOT / "packaging" / "WalkGuard.iss")], check=True)
    print(f"Installer: {ROOT / 'dist' / 'WalkGuard-Setup.exe'}")


if __name__ == "__main__":
    main()
