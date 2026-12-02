# -*- mode: python ; coding: utf-8 -*-
import os
from PyInstaller.utils.hooks import collect_all

# The shared script folder (import_studio_mod baker + its deps). ⚠ FOUND BY WALKING UP, NOT BY
# COUNTING '..'. It used to be <root>/Tools two levels above this spec; it is now
# <root>/scripts/python and the launcher itself moved down into apps/python/, so a hand-counted
# relative path was wrong in two places at once. A build with the wrong path still SUCCEEDS -- it
# just silently omits the baker, and declarative mods then fail at runtime in the released exe.
def _find_shared(start):
    d = start
    for _ in range(7):
        for cand in (os.path.join(d, 'scripts', 'python'), os.path.join(d, 'Tools')):
            if os.path.isdir(cand):
                return os.path.abspath(cand)
        p = os.path.dirname(d)
        if p == d:
            break
        d = p
    raise SystemExit('spec: cannot find scripts/python (or Tools) above %s' % start)

_tools = _find_shared(SPECPATH)

datas = []
binaries = []
hiddenimports = []
# PIL is needed by the studio-mod baker (DXT texture encoding); bundle it so a frozen launcher can
# bake declarative (studio) mods in-process without a system Python install on the user's machine.
for _pkg in ('webview', 'frida', 'PIL'):
    _d, _b, _h = collect_all(_pkg)
    datas += _d; binaries += _b; hiddenimports += _h
# keyboard is pure-Python — hidden import is enough.  The three studio-baker modules live in Tools/
# (added to pathex below) — bundling them fixes "No module named 'import_studio_mod'" for users who
# have no Python/Tools folder next to the released launcher.
hiddenimports += ['keyboard', 'runtime_hooks', 'dev_console',
                  'import_studio_mod', 'level_chunk_finder', 'sword_material_split',
                  'texmod_inject', 'tpf_reader', 'import_tex',
                  # shared with the Mod Studio: one skeleton/update implementation
                  'app_update']
# External runtime/ beside the .exe is loaded at runtime (--run-hooks). Also
# bundle copies so a fresh install has them; see HiroInvisMod RUNTIME_DIR.
_runtime_files = [
    'runtime/runtime_hooks.py',
    'runtime/dev_console.py',
    'runtime/dev_console.js',
    'runtime/dev_console_overlay.py',
    'runtime/dev_console_draw.c',
    'runtime/daynight_night_mips.bin',
    'runtime/tpf_hash_db.json',
]
for _sf in _runtime_files:
    datas += [(_sf, 'runtime')]
# Release notes ship with the build so a fresh install has the history; they are written out
# beside the exe only when missing, because from then on they are the user's to edit.
import glob as _glob
for _cl in _glob.glob(os.path.join(SPECPATH, 'changelog', '*.md')):
    datas += [(_cl, 'changelog')]


a = Analysis(
    ['HiroInvisMod.py'],
    pathex=['runtime', _tools],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='Mini Ninjas Magic Mod Launcher',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='logo/logo.ico',
)
