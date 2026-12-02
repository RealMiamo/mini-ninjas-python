# -*- mode: python ; coding: utf-8 -*-
# Self-contained build spec for the Mini Ninjas Mod Studio.
# Build (developer only) from this folder:
#     pyinstaller --noconfirm --distpath .. --workpath build mod_studio.spec
# Produces ..\Mini Ninjas Mod Studio.exe — ONE self-contained exe that bundles Python and every
# dependency, so END USERS DO NOT NEED PYTHON (or anything else) installed.
import os
here = SPECPATH


# ⚠ FOUND BY WALKING UP, NOT BY COUNTING '..'. The shared scripts moved from <root>/Tools to
# <root>/scripts/python and the studio moved down into apps/python/, so the old
# '../../../Tools' was wrong twice over. A wrong pathex does NOT fail the build -- it produces an
# exe that is missing app_update and the PRP package, which only shows up when the Level Editor or
# the updater is used.
def _find_shared(start):
    d = start
    for _ in range(8):
        for cand in (os.path.join(d, 'scripts', 'python'), os.path.join(d, 'Tools')):
            if os.path.isdir(cand):
                return os.path.abspath(cand)
        p = os.path.dirname(d)
        if p == d:
            break
        d = p
    raise SystemExit('spec: cannot find scripts/python (or Tools) above %s' % start)

_shared = _find_shared(here)
# ffmpeg unpacks a video for the Bink encoder, so it travels inside the exe.
try:
    import imageio_ffmpeg
    _ffmpeg = [(imageio_ffmpeg.get_ffmpeg_exe(), 'imageio_ffmpeg/binaries')]
except Exception:
    _ffmpeg = []

a = Analysis(
    [os.path.join(here, 'mod_studio_app.py')],
    # The PRP package (vendored under Tools/HBM_GMSTool) is what lets the Level Editor read placed
    # geometry out of a level. It is pure-stdlib Python, so it is bundled by path rather than copied
    # into this folder -- one source of truth, no second copy to drift.
    # Tools/ itself as well as its HBM_GMSTool package: app_update lives there and is shared
    # with the Magic Mod Launcher, so both apps update through one implementation.
    pathex=[here, _shared, os.path.join(_shared, 'HBM_GMSTool')],
    binaries=[],
    datas=[(os.path.join(here, 'mod_studio.html'), '.'),
           (os.path.join(here, 'subjects_recipe.json'), '.'),
           (os.path.join(here, 'hiro_sword_attach.json'), '.'),
           (os.path.join(here, 'level_chunk_refs.json'), '.')] + _ffmpeg,
    hiddenimports=['generate_subjects', 'extract_game_assets', 'prm_parser', 'import_studio_mod',
                   'level_chunk_finder', 'sword_material_split', 'level_editor', 'pf4', 'scatter', 'water', 'entity_catalogue', 'entities', 'bounds', 'breakables', 'oct_trees', 'asset_library', 'level_bundle', 'PRP',
                   'scene_graph', 'GMS', 'app_update', 'triggers', 'bink_convert', 'imageio_ffmpeg',
                   # the session server and its browser: Tools/mp
                   'mp', 'mp.protocol', 'mp.registry', 'mp.server', 'mp.client',
                   'mp.manager'],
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
    name='Mini Ninjas Mod Studio',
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
    icon=[os.path.join(here, '3d display.ico')],
)
