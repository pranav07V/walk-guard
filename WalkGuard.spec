# -*- mode: python ; coding: utf-8 -*-
# Built by packaging/build.py. A folder build (not one file) starts in about a second,
# because nothing has to be unpacked first; the installer turns it into a single download.

a = Analysis(
    ['WalkGuard.py'],
    pathex=[SPECPATH],
    datas=[],
    hiddenimports=[],
    excludes=['numpy', 'unittest', 'pydoc', 'test'],
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='WalkGuard',
    console=False,
    upx=False,  # packed files are slower to start and upset antivirus tools
    icon=['WalkGuard.ico'],
    version='build/version_info.txt',
)
coll = COLLECT(exe, a.binaries, a.datas, name='WalkGuard', upx=False)
