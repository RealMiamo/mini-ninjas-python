"""
Mini Ninjas Mod Launcher v2  —  pywebview edition
Native Chromium window, no external browser needed.
"""
import os, sys, json, shutil, zipfile, threading, winreg
import random, hashlib, subprocess, base64, io, time

# ── Paths ──────────────────────────────────────────────────────────────────────
def _app_dir():
    return os.path.dirname(sys.executable if getattr(sys, 'frozen', False)
                           else os.path.abspath(__file__))

APP_DIR    = _app_dir()
MODS_DIR   = os.path.join(APP_DIR, "mods")
MODDED_DIR = os.path.join(APP_DIR, "ModdedGame")
BG_DIR     = os.path.join(APP_DIR, "background")
LOGO_PATH  = os.path.join(APP_DIR, "logo", "logo.png")
CONFIG     = os.path.join(APP_DIR, "config.json")
GB_LINKS_FILE = os.path.join(APP_DIR, "gamebanana_links.json")   # {filename: {"id":modid, "profile_url":url}}
PRESETS_FILE = os.path.join(APP_DIR, "shader_presets.json")      # pre-folder store, migrated on read
SHADERS_DIR = os.path.join(APP_DIR, "shaders")                   # one .mnpreset per shading preset
GB_THUMB_PREFIX = "gamebanana_thumb"   # entry name (ext appended) embedded directly in a downloaded mod zip
RUNTIME_DIR = os.path.join(APP_DIR, "runtime")   # Frida hooks + in-game overlay (was "shader")

CURRENT_VERSION   = "2.1"
# Download folder the "Download" button opens (user browses + grabs the right version).
UPDATE_FOLDER_URL = "https://www.dropbox.com/scl/fo/0s6xxhb0lak00uk4c1jku/ANt-cX5c9mgD6VTKnvO0--0?rlkey=ydr0a6v0ofm4lztczc5uw3aj7&st=yk6a1mst&dl=0"
DISCORD_URL       = "https://discord.gg/jyeXEbWUTk"
# RELIABLE version check: version.txt direct link (dl=1 = raw contents = the latest version, e.g. `1.5`).
VERSION_FILE_URL  = "https://www.dropbox.com/scl/fi/a28ew3hq5g6d1xyavd24a/version.txt?rlkey=tkw2nl62egckxxq9duikhfwsq&dl=1"
DOWNLOAD_URL      = UPDATE_FOLDER_URL   # where the "Download" button sends people

GAMEBANANA_GAME_ID = 16519   # https://gamebanana.com/games/16519 (Mini Ninjas)
GAMEBANANA_TOOL_ID = 23535   # https://gamebanana.com/tools/23535 (this launcher's own listing)
GAMEBANANA_API     = "https://gamebanana.com/apiv11"

def _find_tools_dir():
    """Locate the shared script folder by walking up from APP_DIR, so the launcher works whether it
    lives at the project root or nested (now apps/python/magic mod launcher/dev/).

    ⚠ TWO NAMES, NEW ONE FIRST. The shared scripts used to be <root>/Tools and are now
    <root>/scripts/python. "Tools" is kept as a fallback so an older checkout (or a released build
    sitting next to the old layout) still finds them -- and because this exact lookup is what the
    reorg would otherwise have broken silently: nothing here raises when the folder is missing, the
    launcher just loses the studio baker and the updater at runtime.

    The depth is 7 rather than 5 because the apps moved two levels deeper: from
    apps/python/<app>/dev it is four parents up to the project root, and a release build nested one
    further would have run out of iterations."""
    d = APP_DIR
    for _ in range(7):
        for cand in (os.path.join(d, "scripts", "python"), os.path.join(d, "Tools")):
            if os.path.isdir(cand):
                return cand
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return os.path.join(os.path.dirname(APP_DIR), "Tools")  # legacy fallback

TOOLS_DIR  = _find_tools_dir()
HBM_DIR    = os.path.join(TOOLS_DIR, "HBM_GMSTool")
os.makedirs(MODS_DIR, exist_ok=True)


def _ensure_shader_bundle():
    """When frozen, sync bundled runtime/ payloads beside the .exe for --run-hooks."""
    if not getattr(sys, "frozen", False):
        return
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return
    # Derived from RUNTIME_DIR so the folder name lives in ONE place: renaming it later means
    # changing the constant (and the spec's target), not hunting for a second hardcoded copy.
    src_dir = os.path.join(meipass, os.path.basename(RUNTIME_DIR))
    if not os.path.isdir(src_dir):
        return
    os.makedirs(RUNTIME_DIR, exist_ok=True)
    shipped = []
    for fn in os.listdir(src_dir):
        src = os.path.join(src_dir, fn)
        if not os.path.isfile(src):
            continue
        shipped.append(fn)
        dst = os.path.join(RUNTIME_DIR, fn)
        # Overwrite when the bundled copy DIFFERS, not just when the file is missing. A self-update
        # swaps only the .exe, so with a skip-if-exists rule a fix to runtime_hooks.py or
        # dev_console.js could never reach anyone who already had the folder — they'd run a new exe
        # against old hooks. Compared by size first, then bytes, so an unchanged file isn't rewritten.
        try:
            if os.path.isfile(dst):
                if os.path.getsize(src) == os.path.getsize(dst):
                    with open(src, "rb") as a, open(dst, "rb") as b:
                        if a.read() == b.read():
                            continue
            shutil.copy2(src, dst)
        except Exception:
            pass
    # Record what this version owns, and clear anything a previous version owned but we no longer do.
    _prune_recorded({os.path.basename(RUNTIME_DIR): sorted(shipped)})
    _seed_changelog(meipass)


def _seed_changelog(meipass):
    """Write the bundled release notes out beside the exe, but only the ones that aren't there.
    Unlike the runtime payloads these are CONTENT the user may edit or add to, so an existing file
    is never overwritten and nothing here is ever pruned."""
    src = os.path.join(meipass, "changelog")
    if not os.path.isdir(src):
        return
    try:
        os.makedirs(CHANGELOG_DIR, exist_ok=True)
        for fn in os.listdir(src):
            dst = os.path.join(CHANGELOG_DIR, fn)
            if os.path.isfile(os.path.join(src, fn)) and not os.path.exists(dst):
                shutil.copy2(os.path.join(src, fn), dst)
    except Exception:
        pass


# What this launcher created, so a later version can clean up after it without being told. Answers
# "how will 1.11 know that runtime/ was ours and shaders/ was the user's?" — because 1.9 wrote it
# down. A file NOT in this record is by definition not ours and is never deleted, which is what makes
# a folder the user creates safe forever, no matter how many versions pass.
MANIFEST_FILE = os.path.join(APP_DIR, "launcher_files.json")

# One Markdown file per release in changelog/, named by version (1.9.md). Markdown because the
# whole point is that a release note can be written by hand without escaping, commas or quotes —
# and a slightly malformed file still renders nearly right, where a JSON typo renders nothing.
#   ## Group heading
#   - **Lead-in** the rest of the line
CHANGELOG_DIR = os.path.join(APP_DIR, "changelog")


def _ver_key(v):
    """Sort versions numerically, so 1.10 lands after 1.9 instead of before it."""
    out = []
    for part in str(v).split("."):
        digits = "".join(c for c in part if c.isdigit())
        out.append(int(digits) if digits else 0)
    return out


def _parse_changelog(text):
    """-> [{"group": str, "items": [{"lead": str, "text": str}]}]"""
    groups, cur = [], None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            name = line.lstrip("#").strip()
            # a bare "# 1.9" version heading is redundant (the filename carries it) but harmless
            if name and not name.replace(".", "").isdigit():
                cur = {"group": name, "items": []}
                groups.append(cur)
            continue
        if line.startswith(("-", "*")):
            body = line[1:].strip()
            lead = ""
            if body.startswith("**") and "**" in body[2:]:
                end = body.index("**", 2)
                lead, body = body[2:end].strip(), body[end + 2:].strip()
            if cur is None:                       # bullets before any heading still show
                cur = {"group": "", "items": []}
                groups.append(cur)
            cur["items"].append({"lead": lead, "text": body})
    return groups


def _read_changelog():
    out = []
    if not os.path.isdir(CHANGELOG_DIR):
        return out
    for fn in os.listdir(CHANGELOG_DIR):
        stem, ext = os.path.splitext(fn)
        if ext.lower() not in (".md", ".txt"):
            continue
        try:
            with open(os.path.join(CHANGELOG_DIR, fn), encoding="utf-8") as f:
                groups = _parse_changelog(f.read())
        except Exception:
            continue
        if groups:
            out.append({"version": stem, "groups": groups})
    out.sort(key=lambda e: _ver_key(e["version"]), reverse=True)
    return out


def _read_manifest_full():
    try:
        with open(MANIFEST_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _read_manifest():
    return _read_manifest_full().get("dirs") or {}


def _write_manifest(dirs, **extra):
    """Keeps flags other callers set (legacy_cleaned) rather than dropping them on each write."""
    d = _read_manifest_full()
    d.update({"version": CURRENT_VERSION, "dirs": dirs})
    d.update(extra)
    try:
        with open(MANIFEST_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=1)
    except Exception:
        pass


def _prune_recorded(shipped):
    """Remove what a PREVIOUS version recorded creating but this one no longer ships — a renamed
    folder, a dropped payload — then record the current state. Only ever touches paths a launcher
    wrote down itself, so user files and user folders are untouchable by construction."""
    old = _read_manifest()
    for rel_dir, files in old.items():
        keep = set(shipped.get(rel_dir, []))
        d = os.path.join(APP_DIR, rel_dir)
        if not os.path.isdir(d):
            continue
        for fn in files:
            if fn in keep:
                continue
            p = os.path.join(d, fn)
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass
        try:
            pyc = os.path.join(d, "__pycache__")
            if os.path.isdir(pyc) and rel_dir not in shipped:
                shutil.rmtree(pyc, ignore_errors=True)
            if not os.listdir(d):
                os.rmdir(d)                # empty because everything in it was ours
        except OSError:
            pass
    _write_manifest(shipped)


# The pre-1.9 "shader" folder migration lived here and is gone. It existed to clean up after builds
# 1.8 and earlier, which kept no record of the payload files they wrote, and it ran exactly once per
# install before marking itself done. Every install is long past that hop, so the code was only
# waiting to misfire on a folder someone names "shader" themselves. Ownership is now the skeleton in
# launcher_files.json (see Tools/app_update.py): a file this launcher wrote down is removable, and
# anything else in the folder is not ours to touch. The `legacy_cleaned` flag is left in the
# manifest where installs already carry it -- nothing reads it any more.

IMG_EXT = {'.jpg', '.jpeg', '.png', '.bmp', '.webp'}


# ── Config ────────────────────────────────────────────────────────────────────
# The look a fresh install opens with: the "Cinematic" appearance preset. Applied only where a
# setting is ABSENT, so someone who has tuned their own values keeps them — this sets the starting
# point, it doesn't overwrite a choice. Written back on first load so config.json always exists with
# a complete set rather than relying on in-memory defaults.
APPEARANCE_DEFAULTS = {"ui_glass": 90, "ui_bg_blur": 26, "ui_bg_dim": 55, "ui_bg_zoom": 125}


def load_config():
    cfg = None
    try:
        if os.path.isfile(CONFIG):
            cfg = json.load(open(CONFIG))
    except Exception:
        cfg = None
    if not isinstance(cfg, dict):
        cfg = {"game_path": "", "enabled_mods": [], "install_hash": ""}
    missing = {k: v for k, v in APPEARANCE_DEFAULTS.items() if k not in cfg}
    if missing:
        cfg.update(missing)
        try:
            save_config(cfg)
        except Exception:
            pass
    return cfg

def save_config(cfg):
    json.dump(cfg, open(CONFIG, 'w'), indent=2)


# ── LOD patcher ───────────────────────────────────────────────────────────────
def _has_hbm():
    return os.path.isdir(HBM_DIR)

def _import_prp():
    if HBM_DIR not in sys.path:
        sys.path.insert(0, HBM_DIR)
    from PRP import PRPReader, PRPWriter, PRPOpCode
    return PRPReader, PRPWriter, PRPOpCode

_LOD_SAFE_KEYWORDS = ('tree',)
# Ultra-conservative — only trees. Earlier broader whitelists (trunk, wall, castle,
# barrel, etc.) caused the menu to freeze after one frame, suggesting some of those
# categories interact with engine state we don't understand. Trees are the most
# obvious environmental LODs and the bulk of distance-swap visual noise anyway.

def _gms_lod_positions(gms_bytes, buf_bytes):
    """Return list of (name, (x,y,z)) for every GMS entity whose name contains '_LOD'
    AND matches a known-safe environmental keyword."""
    import struct, zlib
    usz, _bsz, is_raw = struct.unpack('<iib', gms_bytes[:9])
    if is_raw:
        gms = gms_bytes[9:]
    else:
        real = (usz + 15) & ~15
        gms = zlib.decompress(gms_bytes[9:], wbits=-15, bufsize=real)
    table_off = struct.unpack('<i', gms[:4])[0]
    n = struct.unpack('<i', gms[table_off:table_off + 4])[0]
    out = []
    for i in range(n):
        addr = table_off + 4 + i * 8
        decl = struct.unpack('<i', gms[addr:addr + 4])[0]
        self_addr = 4 * (decl & 0xFFFFFF)
        rec = gms[self_addr:self_addr + 0x60]
        name_off = struct.unpack('<i', rec[:4])[0]
        end = buf_bytes.index(b'\x00', name_off)
        name = buf_bytes[name_off:end].decode('latin-1', errors='replace')
        low = name.lower()
        if '_lod' not in low:
            continue
        if not any(k in low for k in _LOD_SAFE_KEYWORDS):
            continue
        pos = struct.unpack('<3f', rec[16*4:19*4])
        out.append((name, pos))
    return out

def _prp_disable_lod(prp_in, prp_out, lod_positions):
    """Disable LODs by matching GMS LOD-entity positions against PRP BOUNDING blocks.

    PRP BOUNDING blocks don't appear in the same order as GMS entities, so we
    match by world position (Array(3) inside each BOUNDING block). Only entities
    with a unique position match AND the ZSTDOBJ shape get patched — we flip
    ZSTDOBJ.Invisible (Bool at +20), not ZGEOM.IsInactive (Bool at +18).
    Touching IsInactive corrupts culling state and the engine refuses to load.
    """
    PRPReader, PRPWriter, PRPOpCode = _import_prp()
    reader = PRPReader(prp_in)
    reader.parse()
    ins = reader.instructions

    # Index every BOUNDING block by world position, but only ZSTDOBJ-shape ones.
    # ZSTDOBJ layout from EBoundingBox onward:
    #   BO, BOUNDING(str), Array(9), 9xF32, EndArr,
    #   Array(3), 3xF32, EndArr,
    #   Bool (IsInactive, ZGEOM), Int32 (PrimId, ZGEOM), Bool (Invisible, ZSTDOBJ),
    #   EndObject
    pos_to_invisible = {}
    for i in range(len(ins) - 1):
        if ins[i].op_code != PRPOpCode.BeginObject:
            continue
        nxt = ins[i + 1]
        if nxt.op_code != PRPOpCode.StringOrArray_E:
            continue
        d = nxt.op_data
        s = d.get('data', d) if isinstance(d, dict) else str(d)
        if not str(s).startswith('BOUNDING'):
            continue
        if i + 21 >= len(ins):
            continue
        # Validate the full ZSTDOBJ shape
        if (ins[i + 2].op_code  != PRPOpCode.Array or
            ins[i + 12].op_code != PRPOpCode.EndArray or
            ins[i + 13].op_code != PRPOpCode.Array or
            ins[i + 17].op_code != PRPOpCode.EndArray or
            ins[i + 18].op_code != PRPOpCode.Bool or
            ins[i + 19].op_code != PRPOpCode.Int32 or
            ins[i + 20].op_code != PRPOpCode.Bool or
            ins[i + 21].op_code != PRPOpCode.EndObject):
            continue  # not a ZSTDOBJ, skip
        try:
            px = ins[i + 14].op_data[0]
            py = ins[i + 15].op_data[0]
            pz = ins[i + 16].op_data[0]
        except Exception:
            continue
        key = (round(px, 3), round(py, 3), round(pz, 3))
        pos_to_invisible.setdefault(key, []).append(i + 20)

    n_patched = 0
    for name, pos in lod_positions:
        key = (round(pos[0], 3), round(pos[1], 3), round(pos[2], 3))
        blocks = pos_to_invisible.get(key)
        if not blocks or len(blocks) != 1:
            continue  # skip ambiguous, missing, or non-ZSTDOBJ entries
        bool_idx = blocks[0]
        if not ins[bool_idx].op_data:
            ins[bool_idx]._set_op_data(True)
            n_patched += 1

    PRPWriter(prp_out).write(reader.flags, reader.definitions, ins,
                             is_raw=reader.is_raw, unk0x13=0)
    return n_patched

def _patch_lod_zip(zip_path):
    import tempfile
    try:
        with zipfile.ZipFile(zip_path, 'r') as z:
            names = z.namelist()
            gms_n = next((n for n in names if n.lower().endswith('.gms')), None)
            buf_n = next((n for n in names if n.lower().endswith('.buf')), None)
            prp_n = next((n for n in names if n.lower().endswith('.prp')), None)
            if not all([gms_n, buf_n, prp_n]):
                return 0, 0
            gms_d = z.read(gms_n)
            buf_d = z.read(buf_n)
            prp_d = z.read(prp_n)
    except Exception:
        return 0, 0
    lod_positions = _gms_lod_positions(gms_d, buf_d)
    if not lod_positions:
        return 0, 0
    td = tempfile.mkdtemp()
    try:
        p_in  = os.path.join(td, 'scene.prp')
        p_out = os.path.join(td, 'scene_out.prp')
        with open(p_in, 'wb') as f:
            f.write(prp_d)
        n = _prp_disable_lod(p_in, p_out, lod_positions)
        if n == 0:
            return len(lod_positions), 0
        with open(p_out, 'rb') as f:
            new_prp = f.read()
    finally:
        shutil.rmtree(td, ignore_errors=True)
    tmp_zip = zip_path + '.tmp'
    with zipfile.ZipFile(zip_path, 'r') as zin, \
         zipfile.ZipFile(tmp_zip, 'w', zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = new_prp if item.filename == prp_n else zin.read(item.filename)
            zout.writestr(item, data)
    os.replace(tmp_zip, zip_path)
    return len(lod_positions), n

def _apply_lod_patch(game_dir, cb=None):
    """Set LevelOfDetail=2 and ShadowDetail=2 in main.ini. The engine reads
    these at startup (FUN_00463b80 / FUN_0044e310 in ninja.exe — both clamped
    to [0,2], default 1) and applies max detail / max shadow distance.
    Found via Ghidra cross-ref on the strings."""
    ini_path = os.path.join(game_dir, "main.ini")
    if not os.path.isfile(ini_path):
        if cb:
            cb("LOD: main.ini not found, skipping")
        return 0
    with open(ini_path, "r", encoding="latin-1") as f:
        content = f.read()
    keys_to_strip = ("levelofdetail", "shadowdetail", "disablecharacterlod")
    lines = [ln for ln in content.splitlines()
             if not any(ln.strip().lower().startswith(k) for k in keys_to_strip)]
    lines.append("")
    # Verified by disassembling the read site at 0x463c80: the value is atoi'd, then
    #   cmp edi,2 / jbe keep / mov edi,1
    # so ONLY 0-2 are accepted and anything larger is silently clamped back to 1 (the default).
    # 2 is already the maximum -- writing 3+ would make quality WORSE, not better.
    lines.append("LevelOfDetail=2")
    lines.append("ShadowDetail=2")
    # A bare presence flag (read at 0x463cd6, same style as EnableVSync / EnableCheats), covering
    # character LOD specifically -- which LevelOfDetail does not.
    lines.append("DisableCharacterLOD")
    lines.append("")
    with open(ini_path, "w", encoding="latin-1") as f:
        f.write("\n".join(lines))
    if cb:
        cb("LOD: LevelOfDetail=2 + ShadowDetail=2 + DisableCharacterLOD in main.ini")
    return 1

def _apply_lod_patch_unused(game_dir, cb=None):
    zips = []
    for root, _dirs, files in os.walk(game_dir):
        for f in files:
            if f.lower().endswith('.zip'):
                zips.append(os.path.join(root, f))
    total = 0
    for i, zp in enumerate(zips):
        name = os.path.basename(zp)
        if cb:
            cb(f"LOD {i + 1}/{len(zips)}: {name}")
        try:
            _n_obj, n_pat = _patch_lod_zip(zp)
            total += n_pat
        except Exception as e:
            if cb:
                cb(f"LOD warning ({name}): {e}")
    return total


# ── Steam auto-detect ──────────────────────────────────────────────────────────
def find_mini_ninjas():
    import re
    libs = []
    for hive, key in [(winreg.HKEY_CURRENT_USER,  r"Software\Valve\Steam"),
                      (winreg.HKEY_LOCAL_MACHINE,  r"SOFTWARE\WOW6432Node\Valve\Steam"),
                      (winreg.HKEY_LOCAL_MACHINE,  r"SOFTWARE\Valve\Steam")]:
        try:
            with winreg.OpenKey(hive, key) as k:
                for vn in ("InstallPath", "SteamPath"):
                    try:
                        p, _ = winreg.QueryValueEx(k, vn)
                        if p and os.path.isdir(p):
                            libs.append(p)
                    except FileNotFoundError:
                        pass
        except Exception:
            pass
    for lib in list(libs):
        vdf = os.path.join(lib, "steamapps", "libraryfolders.vdf")
        if os.path.isfile(vdf):
            for m in re.finditer(r'"path"\s*"([^"]+)"',
                                 open(vdf, errors='replace').read()):
                p = m.group(1).replace("\\\\", "\\")
                if os.path.isdir(p):
                    libs.append(p)
    for lib in libs:
        cand = os.path.join(lib, "steamapps", "common", "Mini Ninjas")
        if os.path.isfile(os.path.join(cand, "ninja.exe")):
            return cand
    return None

def is_valid_game(path):
    return bool(path and os.path.isfile(os.path.join(path, "ninja.exe")))


# ── Mod helpers ───────────────────────────────────────────────────────────────
DECL_FORMAT = "studio-declarative-1"
# Kept in sync with Tools/import_studio_mod.BAKE_CACHE_VERSION by hand (same duplication pattern as
# DECL_FORMAT above) — a plain zipfile/json read here avoids pulling in the studio baker (PIL, etc.)
# just to check whether a mod has a pre-baked cache, which discover_mods() does on every refresh.
BAKE_CACHE_VERSION_LOCAL = 1


def _mod_bake_info(zip_path):
    """{"has", "stale"} — lightweight, PIL-free check of whether a mod carries a pre-baked cache
    (see Tools/import_studio_mod.bake_to_cache) and whether it's stale (built by an older baker)."""
    try:
        with zipfile.ZipFile(zip_path) as z:
            if "baked/manifest.json" not in z.namelist():
                return {"has": False, "stale": False}
            mf = json.loads(z.read("baked/manifest.json"))
        return {"has": True, "stale": mf.get("baker_version") != BAKE_CACHE_VERSION_LOCAL}
    except Exception:
        return {"has": False, "stale": False}


def _ver_tuple(v):
    try:
        return tuple(int(x) for x in str(v or "").split("."))
    except Exception:
        return (0,)


def _mod_meta(zip_path):
    try:
        with zipfile.ZipFile(zip_path) as z:
            if 'mod.json' in z.namelist():
                return json.loads(z.read('mod.json'))
    except Exception:
        pass
    return {}


def _console_entry_name(mj, names):
    """Where a mod's console commands live inside its zip (declarative -> changes.console_script,
    else the baked console_autoexec.txt), or None if it has none."""
    if mj.get('format') == DECL_FORMAT:
        sc = (mj.get('changes') or {}).get('console_script')
        if sc and sc in names:
            return sc
    if 'console_autoexec.txt' in names:
        return 'console_autoexec.txt'
    return None


def _mod_console_info(zip_path):
    """{has, enabled, text, declarative, entry} describing a mod's console commands."""
    out = {"has": False, "enabled": True, "text": "", "declarative": False, "entry": None}
    try:
        mj = _mod_meta(zip_path)
        out["declarative"] = mj.get('format') == DECL_FORMAT
        out["enabled"] = mj.get('console_enabled', True)
        with zipfile.ZipFile(zip_path) as z:
            entry = _console_entry_name(mj, z.namelist())
            out["entry"] = entry
            out["has"] = bool(entry)
            if entry:
                out["text"] = z.read(entry).decode('utf-8', 'ignore')
    except Exception:
        pass
    return out


def _rewrite_declarative_console(zip_path, text, enabled):
    """Rewrite a declarative mod's console commands + enabled flag in place. Declarative mods are
    tiny, so a full rewrite is cheap. Empty text removes the commands entirely."""
    mj = _mod_meta(zip_path)
    if mj.get('format') != DECL_FORMAT:
        raise RuntimeError("console commands can only be edited on Mod Studio (declarative) mods")
    text = text or ""
    keep = bool(text.strip())
    ch = mj.setdefault('changes', {})
    entry = ch.get('console_script') or 'assets/console_autoexec.txt'
    ch['console_script'] = entry if keep else None
    mj['console_enabled'] = bool(enabled)
    with zipfile.ZipFile(zip_path) as z:
        items = [(i.filename, z.read(i.filename)) for i in z.infolist()]
    tmp = zip_path + '.tmp'
    wrote = False
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zout:
        for name, data in items:
            if name == 'mod.json':
                data = json.dumps(mj, indent=2).encode()
            elif name == entry:
                if not keep:
                    continue
                data = text.encode('utf-8'); wrote = True
            zout.writestr(name, data)
        if keep and not wrote:
            zout.writestr(entry, text.encode('utf-8'))
    os.replace(tmp, zip_path)

def _load_gb_links():
    """filename -> {"id":modid, "profile_url":url} for mods installed via the Browse tab, so the
    Mods tab can offer a "View on GameBanana" link and Browse can show install status."""
    try:
        with open(GB_LINKS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_gb_links(d):
    try:
        with open(GB_LINKS_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
    except Exception:
        pass


def _enrich_gamebanana_stats(items):
    """Add each mod's like count and its submitter's subscriber count — not present in the Subfeed
    listing itself, only on the per-mod ProfilePage — so one extra request per mod, fanned out over
    a small thread pool since these are I/O-bound and independent. Best-effort: a mod whose fetch
    fails just keeps likes/submitter_subscribers as None rather than failing the whole list."""
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor

    def fetch(it):
        try:
            req = urllib.request.Request(f"{GAMEBANANA_API}/Mod/{it['id']}/ProfilePage",
                                          headers={"User-Agent": "Mozilla/5.0"})
            d = json.loads(urllib.request.urlopen(req, timeout=6).read().decode("utf-8", "ignore"))
            it["likes"] = d.get("_nLikeCount")
            it["submitter_subscribers"] = (d.get("_aSubmitter") or {}).get("_nSubscriberCount")
        except Exception:
            it.setdefault("likes", None)
            it.setdefault("submitter_subscribers", None)

    if items:
        with ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(fetch, items))


MOD_PREVIEW_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def _find_thumb_entry(names):
    """The image the Mods tab shows for a mod. GameBanana's own thumbnail wins when the mod came
    from there; a preview.<ext> exported by Mod Studio is the fallback, so a mod you made yourself
    still gets a picture. Matched on the basename, since a declarative mod nests its files."""
    gb = next((n for n in names if os.path.basename(n).startswith(GB_THUMB_PREFIX)), None)
    if gb:
        return gb
    return next((n for n in names
                 if os.path.splitext(os.path.basename(n))[0].lower() == "preview"
                 and os.path.splitext(n)[1].lower() in MOD_PREVIEW_EXT), None)


def _fetch_gb_thumb(profile_data):
    """(bytes, ext) for a mod's GameBanana thumbnail, or (None, "") — the fallback image for a preset
    pack whose author didn't bundle a preview.png. Same source as _embed_gb_thumb, but returned
    rather than written into a zip, because presets aren't stored as zips."""
    try:
        media = (profile_data.get("_aPreviewMedia") or {}).get("_aImages") or []
        if not media:
            return None, ""
        im = media[0]
        fn = im.get("_sFile220") or im.get("_sFile100") or im.get("_sFile")
        if not (im.get("_sBaseUrl") and fn):
            return None, ""
        import urllib.request
        req = urllib.request.Request(im["_sBaseUrl"] + "/" + fn,
                                     headers={"User-Agent": "Mozilla/5.0"})
        return urllib.request.urlopen(req, timeout=10).read(), \
            (os.path.splitext(fn)[1].lower() or ".jpg")
    except Exception:
        return None, ""


def _plain_desc(profile_data):
    """A short plain-text blurb for the Shaders tab. GameBanana descriptions carry HTML/BBCode, and
    the tab shows them as text, so tags are stripped rather than rendered."""
    import re as _re
    txt = profile_data.get("_sDescription") or profile_data.get("_sText") or ""
    txt = _re.sub(r"<[^>]+>", " ", txt)
    txt = _re.sub(r"\[/?[^\]]+\]", " ", txt)
    return _re.sub(r"\s+", " ", txt).strip()[:300]


def _embed_gb_thumb(zip_path, profile_data):
    """Best-effort: download the mod's GameBanana thumbnail and store it inside the mod zip itself
    (as gamebanana_thumb.<ext>) so the Mods tab can show it later without hitting the network again,
    and so the thumbnail travels with the zip if it's ever copied/shared. Never fails the install —
    a missing/broken thumbnail just means no image, not a broken mod."""
    try:
        media = (profile_data.get("_aPreviewMedia") or {}).get("_aImages") or []
        if not media:
            return
        im = media[0]
        fn = im.get("_sFile220") or im.get("_sFile100") or im.get("_sFile")
        if not (im.get("_sBaseUrl") and fn):
            return
        url = im["_sBaseUrl"] + "/" + fn
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=10).read()
        ext = os.path.splitext(fn)[1].lower() or ".jpg"
        with zipfile.ZipFile(zip_path, "a") as z:
            z.writestr(f"{GB_THUMB_PREFIX}{ext}", raw)
    except Exception:
        pass


# Texmod .tpf support (see project_mini_ninjas_texmod_tpf.md) — decode/encrypt constants duplicated
# here (rather than importing Tools/tpf_reader.py) so listing mods in the Mods tab stays fast and
# PIL-free; the real work (DXT decode/encode, live injection) happens in
# Tools/texmod_inject.py, spawned via runtime/runtime_hooks.py --tpf at launch time.
_TPF_XOR_KEY = bytes([0xA4, 0x3F, 0xA4, 0x3F])
_TPF_ZIPCRYPTO_PASSWORD = bytes([
    0x73, 0x2A, 0x63, 0x7D, 0x5F, 0x0A, 0xA6, 0xBD, 0x7D, 0x65,
    0x7E, 0x67, 0x61, 0x2A, 0x7F, 0x7F, 0x74, 0x61, 0x67, 0x5B,
    0x60, 0x70, 0x45, 0x74, 0x5C, 0x22, 0x74, 0x5D, 0x6E, 0x6A,
    0x73, 0x41, 0x77, 0x6E, 0x46, 0x47, 0x77, 0x49, 0x0C, 0x4B,
    0x46, 0x6F,
])


def _zip_tpf_entry(zip_path):
    """If zip_path is an ordinary .zip wrapping a single .tpf (how GameBanana/the author's own downloads
    usually package one), return the inner entry name; else None. A real .tpf is XOR'd so it never
    starts with "PK" -- only a genuine outer zip does -- so this can't misfire on a raw .tpf."""
    try:
        with open(zip_path, "rb") as f:
            head = f.read(2)
        if head != b"PK":
            return None
        with zipfile.ZipFile(zip_path) as z:
            return next((n for n in z.namelist() if n.lower().endswith(".tpf")), None)
    except Exception:
        return None


def _tpf_info(path):
    """{"targets": [filename, ...]} -- just enough for a Mods-tab row, no PIL/DXT encoding needed.
    path may be a raw .tpf, or a .zip wrapping one (see _zip_tpf_entry)."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        inner = _zip_tpf_entry(path)
        if inner is not None:
            with zipfile.ZipFile(path) as wrapper:
                raw = wrapper.read(inner)
        decoded = bytes(b ^ _TPF_XOR_KEY[i % 4] for i, b in enumerate(raw))
        z = zipfile.ZipFile(io.BytesIO(decoded))
        def_text = None
        for info in z.infolist():
            if info.filename.lower() == "texmod.def":
                def_text = z.read(info.filename, pwd=_TPF_ZIPCRYPTO_PASSWORD).decode("latin1", "ignore")
                break
        targets = []
        if def_text:
            for line in def_text.splitlines():
                line = line.strip("\x00").strip()
                if "|" in line:
                    targets.append(line.split("|", 1)[1])
        return {"targets": targets}
    except Exception:
        return {"targets": []}


def discover_mods():
    result = []
    if not os.path.isdir(MODS_DIR):
        return result
    gb_links = _load_gb_links()
    for fname in sorted(os.listdir(MODS_DIR)):
        low = fname.lower()
        # A raw .tpf, or an ordinary .zip that just wraps one (how GameBanana/manual downloads
        # usually package a Texmod pack) -- both are live-injected, never file-patched.
        is_tpf_zip = low.endswith('.zip') and _zip_tpf_entry(os.path.join(MODS_DIR, fname)) is not None
        if low.endswith('.tpf') or is_tpf_zip:
            full = os.path.join(MODS_DIR, fname)
            info = _tpf_info(full)
            targets = info["targets"]
            gb = gb_links.get(fname) or {}
            # Same GameBanana metadata a regular zip mod gets (name/author/profile link) -- this
            # branch used to hardcode all of it empty, which is why a Browse-installed .tpf pack
            # never showed its thumbnail, submitter, or "View on GameBanana" link even though the
            # data was right there in gamebanana_links.json/the zip the whole time.
            has_thumb = False
            if is_tpf_zip:   # a raw (unwrapped) .tpf isn't a real zip, so no embedded-thumb entry is possible
                try:
                    with zipfile.ZipFile(full) as z:
                        has_thumb = _find_thumb_entry(z.namelist()) is not None
                except Exception:
                    has_thumb = False
            result.append({
                "path": full, "filename": fname,
                "name": gb.get("name") or os.path.splitext(fname)[0],
                "format": "texmod-tpf",
                "desc": ("Texmod texture pack — replaces: " + ", ".join(targets)) if targets else
                        "Texmod texture pack",
                "version": "", "author": gb.get("author", ""), "has_thumb": has_thumb,
                "has_bake": False, "bake_stale": False,
                "has_console": False, "console_enabled": True, "console_editable": False,
                "has_sword": False, "hiro_sword": True, "enemy_sword": False,
                "min_launcher": "", "needs_newer": False, "gb_profile_url": gb.get("profile_url", ""),
            })
            continue
        if not low.endswith('.zip'):
            continue
        full = os.path.join(MODS_DIR, fname)
        meta = _mod_meta(full)
        ci = _mod_console_info(full)
        ch = meta.get("changes") or {}
        has_sword = bool((ch.get("meshes") or {}).get("sword")) or \
            any(t.get("slot") == "Sword" for t in (ch.get("textures") or []))
        opts = (load_config().get("mod_options", {}) or {}).get(fname, {})
        gb = gb_links.get(fname) or {}
        # A mod installed via Browse rarely carries our own mod.json meta (it's someone else's zip),
        # so the name would otherwise fall back to the raw filename stem — use GameBanana's own
        # display name instead; the filename itself still shows in the About popup.
        display_name = gb.get("name") or meta.get("name", os.path.splitext(fname)[0])
        try:
            with zipfile.ZipFile(full) as z:
                has_thumb = _find_thumb_entry(z.namelist()) is not None
        except Exception:
            has_thumb = False
        is_declarative = meta.get("format") == DECL_FORMAT
        bake = _mod_bake_info(full) if is_declarative else {"has": False, "stale": False}
        result.append({
            "path":    full, "filename": fname,
            "name":    display_name,
            "has_thumb": has_thumb,
            "has_bake":  bake["has"],
            "bake_stale": bake["stale"],
            "version": meta.get("version", ""),
            "desc":    meta.get("description", ""),
            # A mod installed via Browse rarely carries our own mod.json (it's someone else's zip,
            # so no "author" field either) -- fall back to GameBanana's submitter name.
            "author":  meta.get("author") or gb.get("author", ""),
            "format":  meta.get("format", ""),
            "studio_version": meta.get("studio_version", ""),
            # The launcher that was installed when the mod was made, as the studio read it.
            "made_with_launcher": meta.get("made_with_launcher", ""),
            "has_console":     ci["has"],
            "console_enabled": ci["enabled"],
            # Console commands are editable/toggleable only for declarative (tiny) mods; a legacy
            # baked mod would mean recompressing ~800 MB to change one line.
            "console_editable": ci["declarative"],
            "has_sword":     has_sword,          # a sword mesh/texture mod -> offer the model toggles
            "hiro_sword":    bool(opts.get("hiro_sword", True)),     # default ON
            "enemy_sword":   bool(opts.get("enemy_sword", False)),   # default OFF
            "min_launcher":  meta.get("min_launcher", ""),          # launcher version this mod needs
            "needs_newer":   bool(meta.get("min_launcher") and
                                  _ver_tuple(meta.get("min_launcher")) > _ver_tuple(CURRENT_VERSION)),
            # Levels a mod installs. Named on the card because a level mod is a different thing
            # from a reskin: it adds somewhere to go, and it is tens of MB, so it should not be a
            # surprise. Read straight from mod.json -- no baker import needed.
            "levels": [{"name": r.get("name"), "code": r.get("code")}
                       for r in ((meta.get("changes") or {}).get("levels") or [])],
            "gb_profile_url": gb.get("profile_url", ""),   # set only for mods installed via Browse
        })
    return result


def _studio_mod_module():
    """Lazily import the shared studio-mod baker (needs Tools/ on the path + PIL). Imported only
    at install time so the launcher still starts if Tools/ isn't present."""
    if TOOLS_DIR not in sys.path:
        sys.path.insert(0, TOOLS_DIR)
    import import_studio_mod
    return import_studio_mod


DECL_FORMAT = "studio-declarative-1"


def _is_declarative_zip(zip_path):
    """True for a studio declarative mod. Read straight from mod.json so it works even when the
    baker itself can't be imported (frozen exe)."""
    try:
        with zipfile.ZipFile(zip_path) as z:
            return json.loads(z.read('mod.json')).get('format') == DECL_FORMAT
    except Exception:
        return False


def _bake_declarative_subprocess(zip_path, game_dir, cb, import_err, options=None):
    """Frozen-exe path: the launcher can't import the baker (no bundled PIL/Tools), so bake via a
    system python — the same dependency the runtime features already assume. Mirrors how
    runtime_hooks is spawned."""
    py = _find_python()
    script = os.path.join(TOOLS_DIR, "import_studio_mod.py")
    if not py or not os.path.isfile(script):
        raise RuntimeError(
            f"cannot bake {os.path.basename(zip_path)}: studio baker unavailable "
            f"({import_err}) and no system Python/Tools found")
    cb(f"Baking {os.path.basename(zip_path)} (python)…")
    args = [py, script, "--apply-to-game", zip_path, game_dir]
    if options:
        args.append(json.dumps(options))
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"bake failed for {os.path.basename(zip_path)}: {r.stderr.strip()[-400:]}")


# ── Install / launch ──────────────────────────────────────────────────────────
def _copy_tree(src, dst, cb=None):
    os.makedirs(dst, exist_ok=True)
    for name in os.listdir(src):
        s, d = os.path.join(src, name), os.path.join(dst, name)
        if os.path.isdir(s):
            _copy_tree(s, d, cb)
        else:
            shutil.copy2(s, d)
            if cb and name.lower().endswith(('.zip', '.exe', '.ini', '.dll')):
                cb(f"Copying {name}")

def _sync_game(src, dst, cb=None):
    """rsync-like mirror of src -> dst: copy only missing/changed files, remove orphans. The FIRST
    bake copies everything (~6 GB); later re-bakes restore just the handful of files a previous bake
    patched and skip the ~4.5 GB of static Movies/*.str/DirectX that never change — so switching mods
    goes from copying 6 GB to a few MB. Safe: real copies only (no junctions/hardlinks), so the
    ModdedGame delete path can never touch the real game. shutil.copy2 preserves mtime, so restored/
    unchanged files compare equal and are skipped; a bake-patched file has a newer mtime -> restored."""
    os.makedirs(dst, exist_ok=True)
    copied = 0
    for root, dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        droot = dst if rel == '.' else os.path.join(dst, rel)
        os.makedirs(droot, exist_ok=True)
        for fn in files:
            s, d = os.path.join(root, fn), os.path.join(droot, fn)
            try:
                if os.path.exists(d):
                    ss, ds = os.stat(s), os.stat(d)
                    if ss.st_size == ds.st_size and int(ss.st_mtime) == int(ds.st_mtime):
                        continue                                      # unchanged -> skip the copy
                shutil.copy2(s, d)
                copied += 1
                if cb and (copied % 40 == 0 or fn.lower().endswith(('.exe', '.ini', '.dll'))):
                    cb(f"Syncing game files… ({copied} changed)")
            except Exception:
                pass
    # remove files/dirs in dst that no longer exist in src (orphans from a removed mod)
    for root, dirs, files in os.walk(dst, topdown=False):
        rel = os.path.relpath(root, dst)
        sroot = src if rel == '.' else os.path.join(src, rel)
        for fn in files:
            if not os.path.exists(os.path.join(sroot, fn)):
                try: os.remove(os.path.join(root, fn))
                except Exception: pass
        for dn in dirs:
            if not os.path.isdir(os.path.join(sroot, dn)):
                shutil.rmtree(os.path.join(root, dn), ignore_errors=True)
    return copied


def apply_mod(zip_path, root, cb=None):
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            n = info.filename
            if n == 'mod.json' or n.endswith('/'):
                continue
            dst = os.path.join(root, n.replace('/', os.sep))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with z.open(info) as src, open(dst, 'wb') as f:
                shutil.copyfileobj(src, f)
            if cb:
                cb(f"Patching {os.path.basename(n)}")

def install_mods(game_path, mod_paths, cb, mod_options=None):
    if not is_valid_game(game_path):
        raise RuntimeError(f"ninja.exe not found in: {game_path}")
    def _blog(m):
        cb(m)
        try:
            with open(os.path.join(APP_DIR, "bake_timing.log"), "a", encoding="utf-8") as f:
                f.write(time.strftime("%H:%M:%S ") + m + "\n")
        except Exception:
            pass
    _blog(f"--- bake start: {len(mod_paths)} mod(s) ---")
    _t0 = time.time()
    if is_installed():
        # Incremental: restore the few files a previous bake patched + skip the ~4.5 GB that never
        # changes. Much faster than re-copying the whole game when you just toggle a mod.
        cb("Updating game files...")
        n = _sync_game(game_path, MODDED_DIR, cb)
        _blog(f"Game files ready in {time.time()-_t0:.1f}s ({n} changed, rest reused)")
    else:
        if os.path.isdir(MODDED_DIR):
            cb("Removing previous install...")
            shutil.rmtree(MODDED_DIR, ignore_errors=True)
        cb("Copying game files (first time)...")
        _copy_tree(game_path, MODDED_DIR, cb)
        _blog(f"Game files copied in {time.time()-_t0:.1f}s (first time)")
    mod_options = mod_options or {}
    ism = _import_err = None
    try:
        ism = _studio_mod_module()
    except Exception as e:
        _import_err = e   # frozen exe without the baker/PIL — fall back to system python per mod
    for zp in mod_paths:
        _tm = time.time()
        cb(f"Applying {os.path.basename(zp)}")
        opts = mod_options.get(os.path.basename(zp)) or None
        # Declarative (studio) mods carry intent + assets and are baked into the game copy here;
        # legacy mods carry pre-patched level zips and are just extracted. Same seam a future
        # runtime path would hook into instead of writing files.
        if _is_declarative_zip(zp):
            if ism is not None:
                ism.apply_to_game(zp, MODDED_DIR, cb, options=opts)
            else:
                _bake_declarative_subprocess(zp, MODDED_DIR, cb, _import_err, options=opts)
        else:
            apply_mod(zp, MODDED_DIR, cb)
        _blog(f"Baked {os.path.basename(zp)} in {time.time()-_tm:.1f}s")

def is_installed():
    return os.path.isfile(os.path.join(MODDED_DIR, "ninja.exe"))

def _mods_hash(paths, shader=None, mod_options=None):
    h = hashlib.md5()
    for p in sorted(paths):
        h.update(os.path.basename(p).encode())
        try:
            h.update(str(os.path.getmtime(p)).encode())
        except Exception:
            pass
    if shader:
        h.update(json.dumps(shader, sort_keys=True).encode())
    if mod_options:
        # per-mod toggles (e.g. enemy sword) change the bake -> must force a reinstall
        h.update(json.dumps(mod_options, sort_keys=True).encode())
    return h.hexdigest()

# ── Local "fixes" (Fixes tab) ─────────────────────────────────────────────────
# Every fix is the same shape: one or more DLLs dropped NEXT TO ninja.exe, never installed
# system-wide. Windows' DLL search order checks an exe's own folder BEFORE the system one, so a
# local copy wins — this is the standard, natively-supported way to ship these with a game, not a
# workaround. No admin rights, nothing touched outside the game folders, and trivially reversible.
# Only permissively-licensed, clearly-redistributable sources are used (OpenAL Soft = LGPL,
# DXVK = zlib/libpng); Creative's own OpenAL installer is deliberately NOT shipped since it has no
# published redistribution terms.
#
# Disabling RENAMES rather than deletes (<name>.disabled), so flipping back on is instant and
# returns the exact same file. The game only loads a DLL under its real name, so a renamed one is
# inert.
DISABLED_SUFFIX = ".disabled"
LICENSE_SUFFIX = ".LICENSE.txt"
OPENAL_SOFT_HOME = "https://openal-soft.org/"
DXVK_LATEST_API = "https://api.github.com/repos/doitsujin/dxvk/releases/latest"


def _pe_machine(path):
    """PE architecture word (0x14c = 32-bit x86, 0x8664 = x64), or None. Hand-rolled rather than
    via pefile so it also works in the frozen exe without bundling that dependency."""
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"MZ":
                return None
            f.seek(0x3C)
            off = int.from_bytes(f.read(4), "little")
            f.seek(off)
            if f.read(4) != b"PE\0\0":
                return None
            return int.from_bytes(f.read(2), "little")
    except Exception:
        return None


def _user_save_path():
    """globalUserSaveFile — the store the in-game console and the launcher both use."""
    return os.path.join(APP_DIR, "globalUserSaveFile")


def _load_user_save():
    try:
        with open(_user_save_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_user_save(d):
    try:
        with open(_user_save_path(), "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
        return True
    except Exception:
        return False


# ── Shading presets ───────────────────────────────────────────────────────────
# Presets live in their OWN file rather than inside globalUserSaveFile: they're the one thing here
# people actually pass to each other, so they have to be copyable on their own and to carry who made
# them. Shape:
#   {"version":1, "active":name|null,
#    "presets":{name:{"values":{...}, "author":str, "modified_by":str, "source":str}}}
# Presets saved before this were bare {name: values}; _norm_preset accepts both shapes so upgrading
# loses nothing, and _load_presets migrates them across once.
def _norm_preset(p):
    if isinstance(p, dict) and isinstance(p.get("values"), dict):
        return {"values": p.get("values") or {}, "author": p.get("author") or "",
                "modified_by": p.get("modified_by") or "", "source": p.get("source") or "",
                # where it came from, for the Shaders tab: gb = {id,name,description,url},
                # thumb = a sibling image filename in shaders/ (author's preview, else GB's)
                "gb": p.get("gb") if isinstance(p.get("gb"), dict) else {},
                "thumb": p.get("thumb") or ""}
    return {"values": p if isinstance(p, dict) else {}, "author": "", "modified_by": "",
            "source": "", "gb": {}, "thumb": ""}


PRESET_MEMBER = "shader_presets.json"
PRESET_EXT = ".mnpreset"


def _looks_like_presets(obj):
    """A presets payload: either the file's own {"presets": {...}} shape, or a bare {name: values}
    map of numbers, which is how presets were stored before they got their own file."""
    if not isinstance(obj, dict):
        return False
    if isinstance(obj.get("presets"), dict):
        return True
    if isinstance(obj.get("values"), dict):
        return True                            # a single .mnpreset file
    if not obj or any(not isinstance(v, dict) for v in obj.values()):
        return False
    return all(all(isinstance(x, (int, float)) for x in v.values()) for v in obj.values() if v)


PREVIEW_NAMES = ("preview.png", "preview.jpg", "preview.jpeg", "preview.webp")


def _preview_from_zip(z):
    """An author-supplied preview image inside a preset zip. Optional — a pack without one falls
    back to the GameBanana thumbnail, and a preset with neither still lists fine."""
    for n in z.namelist():
        if os.path.basename(n).lower() in PREVIEW_NAMES:
            try:
                data = z.read(n)
            except Exception:
                return None, ""
            if len(data) > 4 * 1024 * 1024:        # a preview, not a wallpaper
                return None, ""
            return data, os.path.splitext(n)[1].lower()
    return None, ""


def _presets_from_bytes(raw):
    """Presets out of a downloaded .zip / .mnpreset / .json, or None if it isn't one. A zip only
    counts when it names the payload explicitly — a mod zip full of JSON must never be mistaken for
    a preset pack."""
    try:
        if raw[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                names = z.namelist()
                # Named payloads first, then ANY json in the archive that has the shape of presets —
                # an uploader who zips "mypreset.json" shouldn't have their upload silently ignored.
                # mod.json is skipped by name, and a mod manifest fails the shape test anyway.
                ordered = [n for n in names
                           if os.path.basename(n).lower() == PRESET_MEMBER
                           or os.path.basename(n).lower().endswith(PRESET_EXT)]
                ordered += [n for n in names
                            if n not in ordered and n.lower().endswith(".json")
                            and os.path.basename(n).lower() != "mod.json"]
                for n in ordered:
                    try:
                        obj = json.loads(z.read(n).decode("utf-8", "ignore"))
                    except Exception:
                        continue
                    if _looks_like_presets(obj):
                        img, ext = _preview_from_zip(z)
                        return {"obj": obj, "preview": img, "preview_ext": ext}
            return None
        obj = json.loads(raw.decode("utf-8", "ignore"))
        return {"obj": obj, "preview": None, "preview_ext": ""} if _looks_like_presets(obj) else None
    except Exception:
        return None


def _import_presets(obj, fallback_author="", source="", gb=None, preview=None, preview_ext=""):
    """Merge downloaded presets into the local file. Credit travels with the preset; when the pack
    carries none, the GameBanana submitter is used, which is the one attribution we can actually
    verify. An incoming name that already exists is kept side by side rather than overwriting —
    losing your own preset to a download would be far worse than an extra row."""
    if isinstance(obj.get("presets"), dict):
        incoming = obj["presets"]
    elif isinstance(obj.get("values"), dict):
        incoming = {str(obj.get("name") or "preset"): obj}    # one preset, not a pack
    else:
        incoming = obj
    store = _load_presets()
    have = store.setdefault("presets", {})
    gb = gb or {}
    added, renamed = [], []
    for nm, p in (incoming or {}).items():
        p = _norm_preset(p)
        if not p["author"]:
            p["author"] = fallback_author
        if source and not p["source"]:
            p["source"] = source
        if gb and not p["gb"]:
            p["gb"] = gb
        if preview:
            p["_preview"], p["_preview_ext"] = preview, preview_ext
            p["thumb"] = "1"
        name = str(nm)[:64] or "preset"
        # A download always lands, even when an identical preset is already here — it just takes the
        # next free name. Skipping identical content used to guard against re-download pile-up, but
        # Browse now knows a pack is installed (by its GameBanana id) and offers no Install button,
        # so that guard only served to make a deliberate download look like it did nothing.
        if name in have:
            # Disambiguate by AUTHOR first — "cartoon2 (Alex)" says whose it is, in the list and in
            # the shaders folder; a bare "(2)" tells you nothing. Numbers are only the last resort.
            base = name
            # ...unless the name already carries it: re-importing "cartoon2 (Alex)" must not become
            # "cartoon2 (Alex) (Alex)". In that case go straight to numbering.
            author = p["author"] if (p["author"] and p["author"].lower() not in base.lower()) else ""
            if author:
                name = f"{base} ({author})"
            k = 2
            while name in have:
                name = f"{base} ({author}) {k}" if author else f"{base} ({k})"
                k += 1
            renamed.append((base, name))
        have[name] = p
        added.append(name)
    if added:
        _save_presets(store)
    return {"added": added, "renamed": renamed}


def _drop_legacy_presets():
    """Clear the pre-split copies out of globalUserSaveFile. The runtime side can create the presets
    file first, in which case the migration branch below never runs and the old keys would sit there
    forever as dead data that nothing reads."""
    old = _load_user_save()
    if "entity_presets" in old or "entity_preset_active" in old:
        old.pop("entity_presets", None)
        old.pop("entity_preset_active", None)
        _save_user_save(old)


PRESET_JSON = "preset.json"
PRESET_GB_JSON = "gamebanana.json"


def _preset_stem(name):
    safe = "".join(c if (c.isalnum() or c in " -_()") else "_" for c in name).strip() or "preset"
    return safe[:60]


def _preset_filename(name):
    """One self-contained .zip per preset. The preset's real name lives INSIDE it, so this only has
    to be a safe, recognisable filename."""
    return _preset_stem(name) + ".zip"


def _zip_preview(path):
    """(bytes, ext) of the preview inside a preset zip, or (None, "")."""
    try:
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if os.path.basename(n).lower() in PREVIEW_NAMES:
                    return z.read(n), os.path.splitext(n)[1].lower()
    except Exception:
        pass
    return None, ""


def _read_preset_file(path):
    """One preset from a file. Handles our own .zip, and also loose .mnpreset/.json dropped into the
    folder by hand (those get normalised into a zip on the next save). Returns [(name, preset)]."""
    if path.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                pj = next((n for n in names
                           if os.path.basename(n).lower() == PRESET_JSON), None)
                if pj is None:
                    pj = next((n for n in names if n.lower().endswith((".json", ".mnpreset"))
                               and os.path.basename(n).lower() != PRESET_GB_JSON), None)
                if pj is None:
                    return []
                obj = json.loads(z.read(pj).decode("utf-8", "ignore"))
                gb = {}
                gj = next((n for n in names
                           if os.path.basename(n).lower() == PRESET_GB_JSON), None)
                if gj:
                    try:
                        gb = json.loads(z.read(gj).decode("utf-8", "ignore")) or {}
                    except Exception:
                        gb = {}
                has_prev = any(os.path.basename(n).lower() in PREVIEW_NAMES for n in names)
        except Exception:
            return []
        out = []
        if isinstance(obj, dict) and isinstance(obj.get("presets"), dict):
            items = [(str(k), v) for k, v in obj["presets"].items()]
        else:
            items = [(str((obj or {}).get("name")
                          or os.path.splitext(os.path.basename(path))[0]), obj)]
        for nm, v in items:
            p = _norm_preset(v)
            if gb and not p["gb"]:
                p["gb"] = gb
            p["thumb"] = "1" if has_prev else ""
            p["_path"] = path
            out.append((nm, p))
        return out
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
    except Exception:
        return []
    if not isinstance(obj, dict):
        return []
    if isinstance(obj.get("presets"), dict):
        return [(str(k), _norm_preset(v)) for k, v in obj["presets"].items()]
    if isinstance(obj.get("values"), dict):
        nm = str(obj.get("name") or os.path.splitext(os.path.basename(path))[0])
        return [(nm, _norm_preset(obj))]
    if _looks_like_presets(obj):
        return [(str(k), _norm_preset(v)) for k, v in obj.items()]
    return []


def _save_presets(d):
    """Write one file per preset into shaders/, then remove the files of presets that no longer
    exist. A file we could not parse is never deleted — that would throw away someone's preset just
    because it was hand-edited into invalid JSON."""
    try:
        os.makedirs(SHADERS_DIR, exist_ok=True)
        presets = d.get("presets") or {}
        keep = set()
        for nm, src in presets.items():
            p = _norm_preset(src)
            old_path = src.get("_path") if isinstance(src, dict) else None
            fn = _preset_filename(nm)
            keep.add(fn.lower())
            path = os.path.join(SHADERS_DIR, fn)
            # Carry the preview across: freshly imported bytes if we have them, otherwise whatever
            # is already inside this preset's zip (a rename must not lose the image).
            img, ext = src.get("_preview"), src.get("_preview_ext", "") if isinstance(src, dict) else (None, "")
            if not img:
                for cand in (old_path, path):
                    if cand and os.path.isfile(cand) and cand.lower().endswith(".zip"):
                        img, ext = _zip_preview(cand)
                        if img:
                            break
            body = {"name": nm, "values": p["values"], "author": p["author"],
                    "modified_by": p["modified_by"], "source": p["source"]}
            tmp = path + ".tmp"
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(PRESET_JSON, json.dumps(body, indent=2))
                if p.get("gb"):
                    z.writestr(PRESET_GB_JSON, json.dumps(p["gb"], indent=2))
                if img:
                    z.writestr("preview" + (ext or ".png"), img)
            os.replace(tmp, path)
        # Remove files whose presets are gone, and the loose .mnpreset/.json originals that have now
        # been folded into a .zip. A file we cannot parse is never touched.
        for fn in os.listdir(SHADERS_DIR):
            low = fn.lower()
            if not low.endswith((".zip", ".mnpreset", ".json")) or low in keep:
                continue
            path = os.path.join(SHADERS_DIR, fn)
            if not _read_preset_file(path):
                continue                       # unreadable -> leave it alone
            os.remove(path)                    # renamed, folded into a .zip, or deleted
        # which preset is selected is a setting, not a preset, so it lives with the other console
        # state rather than inside the folder people copy files in and out of
        u = _load_user_save()
        if d.get("active"):
            u["shading_preset"] = d["active"]
        else:
            u.pop("shading_preset", None)
        _save_user_save(u)
        _presets_cache["key"] = None
        return True
    except Exception:
        _presets_cache["key"] = None
        return False


# On-disk listing cache for shaders/. Purely a CACHE: every field in it also lives in the preset's
# own .zip (including the preview image), so deleting this file costs nothing but a slow first load.
# It deliberately sits beside the launcher rather than inside shaders/, so copying that folder to
# another machine never carries a stale index along — and so the folder stays nothing but presets.
# Each entry is stamped with the file's size+mtime, which makes it self-healing: an entry whose stamp
# no longer matches is re-read from the zip, and a writer that knows nothing about the index (the
# in-game console rewriting a preset) simply invalidates its own entry for free.
PRESET_INDEX = os.path.join(APP_DIR, "shader_presets_index.json")


def _load_index():
    try:
        with open(PRESET_INDEX, encoding="utf-8") as f:
            d = json.load(f)
        return d.get("entries") or {} if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_index(entries):
    try:
        with open(PRESET_INDEX, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "entries": entries}, f, indent=1)
    except Exception:
        pass


_presets_cache = {"key": None, "data": None}


def _presets_key():
    """Cheap fingerprint of shaders/ — names, sizes and mtimes. stat() costs microseconds while
    opening a zip costs milliseconds, so this lets repeated reads skip the whole scan. Content edits
    change mtime/size, so a preset rewritten by the console still invalidates it."""
    try:
        ents = []
        with os.scandir(SHADERS_DIR) as it:
            for e in it:
                if e.is_file():
                    st = e.stat()
                    ents.append((e.name, st.st_size, st.st_mtime_ns))
        ents.sort()
        try:
            u = os.stat(_user_save_path()).st_mtime_ns      # `active` lives there
        except OSError:
            u = 0
        return (tuple(ents), u)
    except Exception:
        return None


def _load_presets(force=False):
    """Every preset in shaders/, absorbing the older single-file and globalUserSaveFile stores.

    `force` re-reads every zip and ignores the on-disk index — what the Refresh button uses, since a
    file copied in can arrive with a preserved size and timestamp that the fingerprint can't spot.

    The migration runs on EVERY read rather than only when shaders/ is missing: an older build left
    running alongside this one can recreate shader_presets.json after the folder exists, and a
    once-only migration would then quietly ignore whatever was saved into it."""
    key = _presets_key()
    if not force and key is not None and _presets_cache["key"] == key and _presets_cache["data"] is not None:
        return _presets_cache["data"]
    out = {}
    if os.path.isdir(SHADERS_DIR):
        idx, new_idx, changed = _load_index(), {}, False
        try:
            with os.scandir(SHADERS_DIR) as it:
                files = sorted((e.name, e.stat()) for e in it if e.is_file())
        except OSError:
            files = []
        for fn, st in files:
            if not fn.lower().endswith((".zip", ".mnpreset", ".json")):
                continue
            path = os.path.join(SHADERS_DIR, fn)
            ent = None if force else idx.get(fn)
            if (ent and ent.get("size") == st.st_size
                    and ent.get("mtime") == st.st_mtime_ns
                    and isinstance(ent.get("presets"), dict)):
                for nm, p in ent["presets"].items():                 # served from the index
                    p = dict(p)
                    p["_path"] = path
                    out.setdefault(nm, p)
                new_idx[fn] = ent
                continue
            changed = True                                           # new or edited -> read the zip
            cached = {}
            for nm, p in _read_preset_file(path):
                out.setdefault(nm, p)
                cached[nm] = {k: v for k, v in p.items() if k != "_path"}
            new_idx[fn] = {"size": st.st_size, "mtime": st.st_mtime_ns, "presets": cached}
        if changed or set(new_idx) != set(idx):
            _save_index(new_idx)

    legacy, active = {}, None
    try:
        with open(PRESETS_FILE, encoding="utf-8") as f:
            old = json.load(f)
        if isinstance(old, dict) and isinstance(old.get("presets"), dict):
            legacy = {k: _norm_preset(v) for k, v in old["presets"].items()}
            active = old.get("active")
    except Exception:
        pass
    u = _load_user_save()
    if u.get("entity_presets"):
        for k, v in u["entity_presets"].items():
            legacy.setdefault(k, _norm_preset(v))
        active = active or u.get("entity_preset_active")

    if legacy:
        added = False
        for nm, p in legacy.items():
            if nm not in out:                  # a preset already in the folder is the newer copy
                out[nm] = p
                added = True
        d = {"version": 1, "active": active or u.get("shading_preset"), "presets": out}
        if added or not os.path.isdir(SHADERS_DIR):
            _save_presets(d)
        _drop_legacy_presets()
        try:
            os.remove(PRESETS_FILE)            # fully absorbed; a second copy would only drift
        except OSError:
            pass
        return d

    _drop_legacy_presets()
    res = {"version": 1, "active": u.get("shading_preset"), "presets": out}
    _presets_cache["key"], _presets_cache["data"] = _presets_key(), res
    return res


def _fix_target_dirs(game_path):
    """Every folder a ninja.exe actually runs from — the real install AND the launcher's modded
    copy. Missing the modded one would mean a fix silently does nothing whenever mods are on,
    since that's the exe that actually launches then."""
    dirs = []
    for d in (game_path, MODDED_DIR):
        if d and os.path.isfile(os.path.join(d, "ninja.exe")):
            dirs.append(d)
    return dirs


def _http_get(url, timeout=120):
    import urllib.request
    return urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=timeout).read()


def _find_system_dll(name, want_machine):
    """An existing copy of `name` already on this PC MATCHING THE GAME'S ARCHITECTURE. On 64-bit
    Windows, System32 holds the 64-bit build and SysWOW64 the 32-bit one — and Mini Ninjas is
    32-bit, so blindly preferring System32 would copy a DLL the game physically cannot load. Every
    candidate is arch-checked rather than assumed from its folder."""
    sysroot = os.environ.get("SystemRoot", r"C:\Windows")
    for sub in ("SysWOW64", "System32"):
        p = os.path.join(sysroot, sub, name)
        if os.path.isfile(p) and _pe_machine(p) == want_machine:
            return p
    return None


def _fetch_openal(want_machine, log):
    """{filename: bytes}, license_text for the OpenAL fix. Prefers a matching copy already on this
    PC (no download at all); otherwise OpenAL Soft, which is LGPL and explicitly redistributable
    (unlike Creative's installer). Its download URL is versioned with no 'latest' alias, so the
    current one is scraped from the homepage rather than hardcoded (which would rot each release)."""
    src = _find_system_dll("OpenAL32.dll", want_machine)
    if src:
        log("Found a matching OpenAL on this PC — copying it in…")
        with open(src, "rb") as f:
            return {"OpenAL32.dll": f.read()}, ""
    log("No matching OpenAL on this PC — fetching OpenAL Soft…")
    html = _http_get(OPENAL_SOFT_HOME, timeout=20).decode("utf-8", "ignore")
    import re as _re
    hits = sorted(set(_re.findall(r"openal-binaries/openal-soft-[\d.]+-bin\.zip", html)))
    if not hits:
        raise RuntimeError("couldn't find the OpenAL Soft download link")
    log(f"Downloading {hits[-1].split('/')[-1]}…")
    raw = _http_get(OPENAL_SOFT_HOME + hits[-1])
    arch = "Win32" if want_machine == 0x14c else "Win64"
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        dll_name = next((n for n in z.namelist() if n.endswith(f"bin/{arch}/soft_oal.dll")), None)
        if not dll_name:
            raise RuntimeError(f"no {arch} build inside the OpenAL Soft package")
        lic = next((n for n in z.namelist() if n.endswith("COPYING")), None)
        return ({"OpenAL32.dll": z.read(dll_name)},
                z.read(lic).decode("utf-8", "ignore") if lic else "")


def _fetch_dxvk(want_machine, log):
    """{filename: bytes}, license_text for the DXVK fix — just d3d9.dll, since Mini Ninjas is a
    Direct3D 9 game (shipping DXVK's d3d11/dxgi/etc. alongside would be dead weight it never loads).
    Release assets are a versioned .tar.gz, so the current one comes from GitHub's 'latest' API
    rather than a hardcoded URL. zlib/libpng licensed — freely redistributable."""
    import tarfile
    log("Looking up the latest DXVK release…")
    rel = json.loads(_http_get(DXVK_LATEST_API, timeout=20).decode("utf-8", "ignore"))
    asset = next((a for a in rel.get("assets", [])
                  if a["name"].endswith(".tar.gz") and "native" not in a["name"]), None)
    if not asset:
        raise RuntimeError("no Windows DXVK package on the latest release")
    log(f"Downloading {asset['name']}…")
    raw = _http_get(asset["browser_download_url"])
    arch = "x32" if want_machine == 0x14c else "x64"
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as t:
        member = next((m for m in t.getmembers()
                       if m.name.endswith(f"{arch}/d3d9.dll")), None)
        if not member:
            raise RuntimeError(f"no {arch} d3d9.dll inside the DXVK package")
        dll = t.extractfile(member).read()
    lic = ""
    try:
        lic = _http_get("https://raw.githubusercontent.com/doitsujin/dxvk/master/LICENSE",
                        timeout=20).decode("utf-8", "ignore")
    except Exception:
        pass
    return {"d3d9.dll": dll}, lic


def _patch_state(path, patches):
    """'on' (all patched), 'off' (all original), or None (neither — unknown/unsupported build, so
    we must not touch it)."""
    try:
        with open(path, "rb") as f:
            vals = []
            for p in patches:
                f.seek(p["offset"])
                vals.append(f.read(1)[0])
    except Exception:
        return None
    if all(v == p["fixed"] for v, p in zip(vals, patches)):
        return "on"
    if all(v == p["orig"] for v, p in zip(vals, patches)):
        return "off"
    return None


def _apply_patch(path, patches, enable):
    """Flip a byte patch on/off, but ONLY from the exact expected byte — never blind-write. If the
    file doesn't hold the value we expect, it's a different build (or already modified) and we stop
    rather than corrupting someone's exe."""
    state = _patch_state(path, patches)
    if state is None:
        raise RuntimeError("this ninja.exe doesn't match the expected build — left untouched")
    if state == ("on" if enable else "off"):
        return False        # already in the requested state
    with open(path, "r+b") as f:
        for p in patches:
            f.seek(p["offset"])
            f.write(bytes([p["fixed"] if enable else p["orig"]]))
    return True


# id -> what the Fixes tab offers. Two kinds:
#   "dll"   — drop file(s) next to ninja.exe (install/uninstall + on/off by renaming)
#   "patch" — flip byte(s) inside ninja.exe itself (just on/off; nothing to install or remove)
# Adding another fix is one entry here plus a row in the HTML; the machinery below is generic.
# --- SSAO (ambient occlusion) via the NVIDIA driver ------------------------------------------
# Mini Ninjas computes character lighting per-vertex on low-poly models, so shading is faceted and
# there is no contact shading where surfaces meet. SSAO fixes exactly that, and the driver can do it
# on the depth buffer with no model/texture/shader changes -- which is why this beats trying to
# rewrite the game's shaders (see project_mini_ninjas_prm_format.md for how far that went).
#
# The catch: driver AO only runs for games NVIDIA shipped a compatibility profile for. Mini Ninjas
# has none, so the AO toggle in the NVIDIA Control Panel does nothing on its own. The community fix
# (PCGamingWiki) is to borrow Fable: The Lost Chapters' flag, 0x00000023, which the Control Panel
# cannot set -- hence Nvidia Profile Inspector (MIT licensed, so redistributable).
#
# Two of the three setting IDs are confirmed from NVIDIA's own NvApiDriverSettings.h:
#     AO_MODE_ID        = 0x00667329 (6714153)  quality: 0=Off 1=Low 2=Medium 3=High
#     AO_MODE_ACTIVE_ID = 0x00664339 (6701881)  usage:   0=Disabled 1=Enabled
# The COMPATIBILITY setting is undocumented -- absent from that header AND from the Reference.xml
# NPI ships -- so it is deliberately NOT hardcoded here from a guess. Writing an invented setting ID
# into a driver profile is the same blind-write mistake that corrupted a shader constant earlier;
# the value is read from the user's own exported profile instead. Until then this fix is "guided":
# it fetches the tool and opens it, and the user applies the three settings. Blast radius either way
# is one per-executable profile for ninja.exe -- it cannot affect other games or Windows.
NVPI_URL = ("https://github.com/Orbmu2k/nvidiaProfileInspector/releases/download/"
            "v3.0.2.1/nvidiaProfileInspector.zip")
NVPI_DIR = os.path.join(APP_DIR, "fixes", "nvidiaProfileInspector")

# ⚠ 6702905 was WRONG here (a botched hex->decimal conversion of 0x00664339); it made ssao_check
# report usage as null. The correct decimal ids, confirmed against a real exported profile:
#   0x00664339 = 6701881  AO usage        0 = Disabled, 1 = Enabled
#   0x00667329 = 6714153  AO quality      0 Off / 1 Low / 2 Medium / 3 High
#   0x002C7F45 = 2916165  AO COMPATIBILITY -- the undocumented one, absent from NVIDIA's header and
#                         from NPI's Reference.xml; recovered from the user's own exported profile
#                         where it held 35 (0x23), the Fable: The Lost Chapters flag.
AO_COMPAT_ID = 2916165
AO_SETTINGS = [
    ("Ambient Occlusion usage",   6701881, 1, "Enabled"),
    ("Ambient Occlusion setting", 6714153, 3, "High"),
    ("Ambient Occlusion compatibility", None, 0x23, "0x00000023 (Fable: The Lost Chapters)"),
]


def _run_elevated(exe, params, cwd, wait_secs=120):
    """Run an exe via ShellExecute with the 'runas' verb, i.e. through the UAC prompt.

    Nvidia Profile Inspector's manifest is requireAdministrator, so plain subprocess.Popen fails
    with WinError 740 ("requires elevation") -- ShellExecute is the only way to launch it, because
    elevation is a shell operation, not something CreateProcess can do."""
    import ctypes
    from ctypes import wintypes

    class SHELLEXECUTEINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong),
                    ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
                    ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int),
                    ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                    ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE),
                    ("hProcess", wintypes.HANDLE)]

    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    info = SHELLEXECUTEINFO()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = exe
    info.lpParameters = params or None
    info.lpDirectory = cwd
    info.nShow = 1
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
        err = ctypes.GetLastError()
        if err == 1223:                      # ERROR_CANCELLED -- user said No at the UAC prompt
            raise PermissionError("Cancelled at the Windows admin prompt.")
        raise OSError(f"Could not start the tool (error {err}).")
    if wait_secs and info.hProcess:
        ctypes.windll.kernel32.WaitForSingleObject(info.hProcess, int(wait_secs * 1000))
        ctypes.windll.kernel32.CloseHandle(info.hProcess)
    return True


def _nvpi_exe():
    return os.path.join(NVPI_DIR, "nvidiaProfileInspector.exe")


def _read_nip(path):
    """Return (root, declaration) for a .nip, tolerating Nvidia Profile Inspector's broken header.

    NPI writes the file as UTF-8 WITH A BOM but declares encoding="utf-16" in the XML declaration.
    Handing that straight to ElementTree fails with "encoding specified in xml declaration is
    incorrect", so decode by what the bytes actually are (BOM wins over the declaration) and drop
    the declaration before parsing. The original declaration is returned so it can be written back
    verbatim -- NPI reads its own exports, so mimicking its format exactly is the safe choice."""
    import re as _re
    import xml.etree.ElementTree as ET
    raw = open(path, "rb").read()
    if raw[:3] == b"\xef\xbb\xbf":
        text = raw[3:].decode("utf-8", "replace")
    elif raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8", "replace")
    m = _re.match(r'\s*<\?xml[^>]*\?>', text)
    decl = m.group(0).strip() if m else '<?xml version="1.0" encoding="utf-16"?>'
    if m:
        text = text[m.end():]
    return ET.fromstring(text), decl


def _write_nip(path, root, decl):
    """Write a .nip back in exactly the shape NPI produces (BOM + its own declaration)."""
    import xml.etree.ElementTree as ET
    body = ET.tostring(root, encoding="unicode")
    with open(path, "wb") as fh:
        fh.write(b"\xef\xbb\xbf" + (decl + "\r\n" + body).encode("utf-8"))


def _parse_nip(path):
    """Parse a .nip export into {profileName: {"exes": [...], "settings": {id: value}}}.

    Setting IDs in .nip are DECIMAL (6714153 == 0x00667329), values may be decimal or 0x hex."""
    out = {}
    root, decl = _read_nip(path)
    for prof in root.iter("Profile"):
        name = (prof.findtext("ProfileName") or "").strip()
        exes = [e.text.strip().lower() for e in prof.iter("string") if e.text]
        settings = {}
        for ps in prof.iter("ProfileSetting"):
            sid, val = ps.findtext("SettingID"), ps.findtext("SettingValue")
            if sid is None or val is None:
                continue
            try:
                settings[int(sid.strip())] = int(val.strip(), 0)
            except ValueError:
                continue
        if name:
            out[name] = {"exes": exes, "settings": settings, "elem": prof}
    return out, root, decl


def _nvpi_running():
    """True if Nvidia Profile Inspector is already open.

    NOTE: this is only advisory. NPI's own StartupOptions has
    RequiresSingleInstanceMutex => !CreateCustomSettingNames && !HasImportFiles && !ExportCustomized,
    i.e. -exportCustomized deliberately SKIPS the single-instance mutex and works with the window
    open. An earlier version of this code refused to export while NPI was running, on the wrong
    theory that the mutex swallowed it; the actual bug was reading a stale export file."""
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq nvidiaProfileInspector.exe"],
                             capture_output=True, text=True, timeout=15,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)).stdout
        return "nvidiaprofileinspector" in (out or "").lower()
    except Exception:
        return False


def _nvpi_export():
    """Export all customized profiles (needs admin) and return the .nip THIS CALL created.

    Requiring a genuinely new file is the point: returning merely 'the newest file present' means a
    failed or forwarded export silently hands back a previous run's data."""
    import glob
    pattern = os.path.join(NVPI_DIR, "CustomProfiles_*.nip")
    before = set(glob.glob(pattern))
    _run_elevated(_nvpi_exe(), "-exportCustomized -silent", NVPI_DIR, wait_secs=90)
    fresh = [f for f in glob.glob(pattern) if f not in before]
    if not fresh:
        hint = " (try closing Profile Inspector first)" if _nvpi_running() else ""
        raise RuntimeError("The tool didn't write a new export" + hint + ".")
    newest = sorted(fresh, key=os.path.getmtime, reverse=True)[0]
    for old_f in before:                       # keep the folder from filling up with exports
        try:
            os.remove(old_f)
        except Exception:
            pass
    return newest


def _find_game_profile(profiles):
    """The profile that owns ninja.exe, whatever the user named it."""
    for name, p in profiles.items():
        if any(e.endswith("ninja.exe") for e in p["exes"]):
            return name, p
    return None, None


def _has_nvidia_gpu():
    """True when an NVIDIA adapter is present -- driver AO is NVIDIA-only, so the UI should say so
    rather than offering a fix that cannot work."""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_VideoController).Name -join ';'"],
            capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)).stdout
        return "nvidia" in (out or "").lower()
    except Exception:
        return False


def _fetch_nvpi(log=lambda m: None):
    """Download Nvidia Profile Inspector (MIT) into the launcher's own fixes folder. Nothing is
    installed system-wide and no driver setting is touched by this step."""
    import zipfile
    log("Downloading Nvidia Profile Inspector...")
    data = _http_get(NVPI_URL)
    os.makedirs(NVPI_DIR, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        z.extractall(NVPI_DIR)
    log("Done.")
    return os.path.join(NVPI_DIR, "nvidiaProfileInspector.exe")


# ── the default custom level ────────────────────────────────────────────────────────────────────
TEST_LEVEL_CODE = "TES"
TEST_LEVEL_NAME = "test_level"
TEST_LEVEL_FROM = ("C02", "C02_LeavingHome_Main")


def test_level_path(game_path):
    return os.path.join(game_path, "Scenes", "Locations", TEST_LEVEL_CODE,
                        TEST_LEVEL_NAME + ".zip")


MENU_ZIP = ("Scenes", "frontend.zip")
MENU_XML = "menu/frontend.xml"
MENU_MARK = "<!-- Magic Mod Launcher: custom levels -->"
# Each server entry on the Servers page is a LoadScene carrying this prefix plus the server's id.
# Nothing by that name exists: the hooks recognise it, drop the load and join that session instead
# (which then loads the session's own level). The PAGE itself is an OpenWindow, so opening it never
# loads anything.
SERVERS_JOIN_PREFIX = "MP_Join_"


def _running_servers():
    """The sessions advertising themselves on this PC, for the menu page.

    The registry is a folder of small JSON files, one per running server, each refreshed every
    couple of seconds (Tools/mp/registry.py writes them). One UDP question gets the live player
    count and the ping, which is what makes the page worth reading.
    """
    import glob
    import socket
    import time as _time
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, "MiniNinjasMP", "servers")
    out = []
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        try:
            with open(path, encoding="utf-8") as fh:
                e = json.load(fh)
        except Exception:
            continue
        if not isinstance(e, dict) or not e.get("id") or not e.get("port"):
            continue
        if _time.time() - float(e.get("beat") or 0) > 12.0:
            continue
        row = {"id": e["id"], "name": e.get("name") or "(unnamed)",
               "players": e.get("players") or 0, "max": e.get("max") or 0,
               "level": e.get("level") or "", "ping": None}
        try:
            sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sk.settimeout(0.4)
            t0 = _time.time()
            sk.sendto(b'{"t":"hello"}', (e.get("host") or "127.0.0.1", int(e["port"])))
            data, _ = sk.recvfrom(1200)
            row["ping"] = int((_time.time() - t0) * 1000)
            info = json.loads(data.decode("utf-8"))
            for k in ("name", "players", "max", "level"):
                if info.get(k) is not None:
                    row[k] = info[k]
            sk.close()
        except Exception:
            pass
        # ⚠ Only a server that ANSWERED goes on the page. A registry entry can outlive its process
        # by a few seconds, and an entry for something that is not listening is worse than no
        # entry: picking it was a dead end ("that session is no longer running").
        if row["ping"] is None:
            continue
        out.append(row)
    out.sort(key=lambda r: (r.get("name") or "").lower())
    return out


def _servers_page_xml():
    """The Servers page: one entry per running session, or a line saying there are none."""
    rows = _running_servers()
    entries = []
    for r in rows:
        name = str(r["name"])[:20]
        label = "%-20s %s/%s  %-14s %s" % (
            name, r["players"], r["max"], str(r["level"] or "-")[:14],
            ("%d ms" % r["ping"]) if r["ping"] is not None else "no answer")
        # The entry carries the session id AND its level, so picking it can load the level the
        # same way the Custom levels button does -- without first asking the server anything.
        scene = "%s%s@%s" % (SERVERS_JOIN_PREFIX, r["id"], r["level"] or "")
        entries.append('<GuiElement Type="LoadScene" Scene="%s" Text="%s"'
                       ' Template="CenteredMenuTextEntry" />'
                       % (_xml_text(scene), _xml_text(label)))
    if not entries:
        entries = ['<GuiElement Type="TextBlock" Text="No servers running" Link="False"'
                   ' Font="Text" AlignH="Center" ColorSet="White" X="0" Y="0" Shadow="True"/>']
    return _menu_page("ServersMenu", "Servers", entries)


def custom_level_names(game_path):
    """The custom levels installed in the game: [{code, name}].

    Everything under Scenes/Locations whose folder is not a shipped chapter (C01..C15) is one of
    ours -- test_level included, since that is the one the Mod Studio clones for every scene.
    """
    import re
    out = []
    loc = os.path.join(game_path or "", "Scenes", "Locations")
    if not os.path.isdir(loc):
        return out
    for code in sorted(os.listdir(loc)):
        if re.match(r"^C\d\d$", code, re.I):
            continue
        d = os.path.join(loc, code)
        if not os.path.isdir(d):
            continue
        for f in sorted(os.listdir(d)):
            if f.lower().endswith(".zip"):
                out.append({"code": code, "name": os.path.splitext(f)[0]})
    return out


def custom_level_mods(game_path, enabled_paths=None):
    """The mods that install levels: [{mod, levels:[{name, code}]}], levels in the mod's own order.

    A mod's level list comes from its mod.json (`changes.levels`), which is the order the Mod Studio
    wrote them in -- the order its scene list shows. Only mods whose levels are actually installed
    are offered, since a button for a level that is not in the game would do nothing; test_level and
    anything else loose in Scenes/Locations is gathered under the launcher's own name.
    """
    installed = custom_level_names(game_path)
    have = {lv["name"]: lv for lv in installed}
    by_code = {lv["code"]: lv for lv in installed}
    out, claimed = [], set()
    for p in sorted(enabled_paths or []):
        if not str(p).lower().endswith(".zip"):
            continue
        meta = _mod_meta(p)
        # BY CODE FIRST. A mod names its level ("The Domain") and the game holds it as
        # Locations/<code>/<stem>.zip; the stem can be sanitised, but the code is exact.
        rows = []
        for r in ((meta.get("changes") or {}).get("levels") or []):
            lv = by_code.get(r.get("code")) or have.get(r.get("name"))
            if lv:
                rows.append(lv)
        if not rows:
            continue
        name = (meta.get("name") or os.path.splitext(os.path.basename(p))[0]).strip()
        out.append({"mod": name, "levels": [dict(lv) for lv in rows]})
        claimed.update(lv["name"] for lv in rows)
    # MODS ONLY. A scene that no mod installed (test_level and friends) is not listed: the page is
    # "which of my mods do I want to play", and the console's `load` still reaches the rest.
    return out


MENU_ROW_H = 32          # one menu row, measured off the shipped panels (Extras: H=225 for 7 rows)

# The scene names the exe knows, in table order: name N is slot N (and load index N+2). Read out of
# the game's own cheat menu, which is the only place they are written down.
MENU_SCENES = ["C01", "C02", "C03_E", "C03_B", "C04", "C06_B", "C06_H", "C07_N", "C07_B", "C08",
               "C09_F", "C09_W", "C09_B", "C10", "C11_SnowCastle_M", "C11_SnowCastle_B", "C12",
               "C13_V", "C13_T", "C14", "C15_FireCastle_M", "C15_FireCastle_B"]
MENU_MANIFEST = "custom_levels_menu.json"


def _menu_manifest_path(game_path):
    return os.path.join(game_path or "", MENU_MANIFEST)


def _menu_page(name, title, entries):
    """One menu page in the game's own shape: a title, a panel sized to the entries, and a
    vertically navigated group. `entries` are GuiElement lines without their indentation."""
    rows = len(entries) + 1                              # + Back
    h = max(96, rows * MENU_ROW_H + 24)
    body = "\n".join("      " + e for e in entries)
    return """  <Window Name="%s" LocaleBasePath="" Template="WindowDefault">
    <GuiElement Type="TextBlock" Text="%s" Link="False" Font="BigText" AlignH="Center" ColorSet="White" X="0" Y="80" Shadow="True"/>
    <GuiElement Type="Frame" Frame="MenuBackground" AlignH="Center" ColorSet="White" Priority="5" X="0" Y="120" W="520" H="%d"/>
    <GuiElement Type="GUIGroup" AlignH="Center" Navigation="Vertical" Y="135">
%s
      <GuiElement Type="CloseWindow" Text="Back" Template="CenteredMenuTextEntry" />
    </GuiElement>
  </Window>
""" % (name, title, h, body)


def _custom_levels_xml(mods):
    """The Custom levels page -- one entry per mod -- and a page per mod listing its levels.

    Returns (xml, manifest). Each level entry borrows a shipped scene slot: the engine only resolves
    the names it knows, so the entry says `Scene="<donor>"` and the console points that donor at the
    custom level. The manifest is what tells it which is which.
    """
    pages, menu, manifest = [], [], []
    for i, m in enumerate(mods):
        win = "CustomLevelsMod%d" % i
        menu.append('<GuiElement Type="OpenWindow" Window="%s" Text="%s" Template="CenteredMenuTextEntry" />'
                    % (win, _xml_text(m["mod"])))
        lv = []
        for x in m["levels"]:
            # The entry carries the level's OWN name. The engine resolves it against the scene
            # table's paths, and the console points the free slot (index 24) at this level the
            # moment the name is asked for -- so no shipped chapter is borrowed.
            lv.append('<GuiElement Type="LoadScene" Scene="%s" Text="%s" Template="CenteredMenuTextEntry" />'
                      % (_xml_text(x["name"]), _xml_text(x["name"])))
            manifest.append({"level": x["name"], "code": x["code"], "mod": m["mod"],
                             "path": "Locations" + chr(92) + x["code"] + chr(92) + x["name"] + ".gms"})
        pages.append(_menu_page(win, _xml_text(m["mod"]), lv))
    if not menu:
        menu = ['<GuiElement Type="TextBlock" Text="No mods with levels are enabled" Link="False"'
                ' Font="Text" AlignH="Center" ColorSet="White" X="0" Y="0" Shadow="True"/>']
    return ("  %s\n%s%s" % (MENU_MARK,
                            _menu_page("CustomLevelsMenu", "Custom levels", menu),
                            "".join(pages)), manifest)


def _xml_text(t):
    """A mod or level name, safe to drop into an XML attribute."""
    return (str(t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


FRAME_NOTE = "<!-- MML:frame "


def _clean_orig(orig):
    """Strip a previous injection out of the pristine copy, in place, if it has one."""
    import zipfile
    with zipfile.ZipFile(orig) as zf:
        items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    xml = next((d for n, d in items if n == MENU_XML), None)
    if xml is None:
        return
    text = xml.decode("utf-8", "replace")
    if MENU_MARK not in text and 'Window="CustomLevelsMenu"' not in text:
        return
    clean = _strip_custom_levels(text)
    tmp = orig + ".new"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for n, d in items:
            out.writestr(n, clean.encode("utf-8") if n == MENU_XML else d)
    os.replace(tmp, orig)


def _strip_custom_levels(xml):
    """Remove anything a previous run of this injected. -> the XML as the game shipped it.

    Needed because the pristine copy can itself be a patched file: .ORIG is taken the first time
    this runs, and a launch may have patched frontend.zip before that ever happened.
    """
    import re
    # the button
    xml = re.sub(r'\n[ \t]*<GuiElement Type="OpenWindow" Window="CustomLevelsMenu"[^>]*/>', "", xml)
    # the Servers button and its page
    xml = re.sub(r'\n[ \t]*<GuiElement Type="OpenWindow" Window="ServersMenu"[^>]*/>', "", xml)
    xml = re.sub(r'[ \t]*<Window Name="ServersMenu".*?</Window>\n', "", xml, flags=re.S)
    # the pages, and the marker above them
    xml = re.sub(r'[ \t]*' + re.escape(MENU_MARK) + r'\n', "", xml)
    xml = re.sub(r'[ \t]*<Window Name="CustomLevels[^"]*".*?</Window>\n', "", xml, flags=re.S)
    # the group we lifted, back to where it was
    xml = re.sub(r'(<GuiElement Type="GUIGroup"[^>]*?)Y="-?\d+"([^>]*>)[ \t]*'
                 + re.escape(FRAME_NOTE) + r'GROUP Y="(-?\d+)" -->',
                 lambda m: '%sY="%s"%s' % (m.group(1), m.group(3), m.group(2)), xml)
    # the panel we grew, back to the size written in the note beside it
    xml = re.sub(
        r'(<GuiElement Type="Frame" Frame="MenuBackground"[^>]*?)Y="-?\d+" W="(\d+)" H="\d+"'
        r'([^>]*/>)[ \t]*' + re.escape(FRAME_NOTE) + r'Y="(-?\d+)" H="(\d+)" -->',
        lambda m: '%sY="%s" W="%s" H="%s"%s' % (m.group(1), m.group(4), m.group(2), m.group(5),
                                                m.group(3)),
        xml)
    return xml


def _enabled_for_menu():
    """The mod files currently enabled, as full paths.

    The config stores BARE FILE NAMES ("Miamo_Story_Mode_test_mod.zip"), not paths -- filtering
    them with os.path.isfile dropped every one of them, which is why the menu said no mods had
    levels while one plainly did. Anything that is not already a path is resolved against the mods
    folder.
    """
    try:
        cfg = load_config()
    except Exception:
        return []
    out = []
    for p in (cfg.get("enabled_mods") or []):
        q = p if os.path.isabs(p) else os.path.join(MODS_DIR, os.path.basename(p))
        if os.path.isfile(p):
            out.append(p)
        elif os.path.isfile(q):
            out.append(q)
    return out


def _zip_entry_bytes(path, info):
    """One entry's bytes, CRC ignored.

    A frontend.zip written by an older path can carry a wrong CRC-32 with a perfectly good deflate
    stream; zipfile.read() refuses it, which silently cost the whole menu patch. Rebuilding from
    these bytes also repairs the file, since writestr recomputes every CRC.
    """
    import struct
    import zipfile
    import zlib
    with open(path, "rb") as fh:
        fh.seek(info.header_offset)
        head = fh.read(30)
        nlen, elen = struct.unpack("<HH", head[26:30])
        fh.seek(info.header_offset + 30 + nlen + elen)
        comp = fh.read(info.compress_size)
    if info.compress_type == zipfile.ZIP_STORED:
        return comp
    return zlib.decompressobj(-15).decompress(comp)


def _read_zip_items(path):
    """[(name, bytes)] for every entry, repairing bad-CRC entries. -> (items, repaired names)"""
    import zipfile
    items, repaired = [], []
    with zipfile.ZipFile(path) as src:
        for i in src.infolist():
            try:
                items.append((i.filename, src.read(i.filename)))
            except Exception:
                items.append((i.filename, _zip_entry_bytes(path, i)))
                repaired.append(i.filename)
    return items, repaired


def apply_custom_levels_menu(game_path, enable, enabled_paths=None):
    """Put the button in the game's main menu, or take it out again. -> a short status line.

    The shipped menu is never edited in place: the patch is built from frontend.zip.ORIG every
    time, so this is idempotent and the off state is the file the game came with.
    """
    import re
    import shutil
    import zipfile
    z = os.path.join(game_path or "", *MENU_ZIP)
    if not os.path.isfile(z):
        return ""
    orig = z + ".ORIG"
    if not os.path.isfile(orig):
        shutil.copy2(z, orig)                      # the pristine menu, kept once
    # ...and if that copy was taken from an already-patched file, clean it now, once, so the "off"
    # state is the shipped menu rather than whatever happened to be there first.
    try:
        _clean_orig(orig)
    except Exception:
        pass
    items, repaired = _read_zip_items(orig)
    if repaired:
        # Say so: a silent BadZipFile here is what left the Servers page out of the game while the
        # button stayed in the menu, so clicking it fell through to the engine's own CheatMenu.
        print("menu: frontend.zip had %d entry(ies) with a wrong CRC (%s); "
              "rebuilding fixes them" % (len(repaired), ", ".join(repaired[:3])))
    if not enable:
        with open(orig, "rb") as fh:
            want = fh.read()
        with open(z, "rb") as fh:
            have = fh.read()
        try:
            os.remove(_menu_manifest_path(game_path))
        except Exception:
            pass
        if want != have:
            shutil.copy2(orig, z)
            return "Custom levels button removed from the game menu"
        return ""
    x = next((d for n, d in items if n == MENU_XML), None)
    if x is None:
        return "the game menu XML is missing, so the button could not be added"
    xml = _strip_custom_levels(x.decode("utf-8", "replace"))
    # The button goes straight after "Play game", which is the ContinueGame entry: a GUIGroup lays
    # its children out in order, so everything below shifts down and the arrows pick it up.
    play = re.search(r'[ \t]*<GuiElement Type="ContinueGame"[^>]*/>', xml)
    if not play:
        return "the game menu has no Play game entry to sit under"
    # NO Link="False" here. The shipped XML puts that on text LABELS, and it makes an element
    # non-interactive -- which is why the button could not be clicked.
    btn = ('\n      <GuiElement Type="OpenWindow" Window="CustomLevelsMenu" Text="Custom levels"'
           ' Template="CenteredMenuTextEntry" />'
           # Servers sits directly under it, and is an OpenWindow for the same reason Custom
           # levels is: opening a page never loads anything. A LoadScene here asked the engine to
           # load by its very nature, which is where the loading flash came from.
           '\n      <GuiElement Type="OpenWindow" Window="ServersMenu" Text="Servers"'
           ' Template="CenteredMenuTextEntry" />')
    xml = xml[:play.end()] + btn + xml[play.end():]
    # The main menu's panel is sized for the six entries it ships with, so a seventh collided with
    # the bottom of it. One row taller, half a row higher: same centre, room for the new button.
    def _grow(mo):
        y, w, h = int(mo.group(2)), mo.group(3), int(mo.group(4))
        # DOWNWARD: the logo sits above the panel, so the top edge must not move. The note lets the
        # strip put this back exactly.
        # two rows: Custom levels AND Servers
        return '%sY="%d" W="%s" H="%d"%s%sY="%d" H="%d" -->' % (
            mo.group(1), y, w, h + 2 * MENU_ROW_H, mo.group(5), FRAME_NOTE, y, h)
    # The buttons stay where they are; what sits BELOW the panel -- the "Select" and version line,
    # in its own group after the button group -- moves down by the same row, so the taller panel
    # does not swallow it. The first GUIGroup is the buttons and is left alone.
    seen = {"n": 0}

    def _push(mo):
        seen["n"] += 1
        if seen["n"] == 1:
            return mo.group(0)                   # the button group: untouched
        y = int(mo.group(2))
        return '%sY="%d"%s%sGROUP Y="%d" -->' % (mo.group(1), y + 2 * MENU_ROW_H, mo.group(3),
                                                 FRAME_NOTE, y)
    gm = re.search(r'<Window Name="GameMenu".*?</Window>', xml, re.S)
    if gm:
        block = re.sub(r'(<GuiElement Type="Frame" Frame="MenuBackground"[^>]*?)Y="(-?\d+)" W="(\d+)" H="(\d+)"([^>]*/>)',
                       _grow, gm.group(0))
        block = re.sub(r'(<GuiElement Type="GUIGroup"[^>]*?)Y="(-?\d+)"([^>]*>)', _push, block)
        xml = xml[:gm.start()] + block + xml[gm.end():]
    mods = custom_level_mods(game_path, enabled_paths if enabled_paths is not None
                             else _enabled_for_menu())
    add, manifest = _custom_levels_xml(mods)
    add += _servers_page_xml()
    xml = xml.replace("</Windows>", add + "</Windows>", 1)
    # What the console needs: which borrowed slot stands for which level.
    try:
        with open(_menu_manifest_path(game_path), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=1)
    except Exception:
        pass
    # NOTHING TO DO? A 4.8 MB zip takes ~320 ms to rewrite, on every launch, for a menu that is
    # usually identical to the one already in there.
    try:
        with zipfile.ZipFile(z) as cur:
            try:
                live = cur.read(MENU_XML)
            except Exception:                    # bad CRC: compare the content, then rewrite it
                live = _zip_entry_bytes(z, cur.getinfo(MENU_XML))
                if live.decode("utf-8", "replace") == xml:
                    live = None                  # same menu, but the file still needs repairing
            if live is not None and live.decode("utf-8", "replace") == xml:
                return ""
    except Exception:
        pass
    out = []
    for n, d in items:
        out.append((n, xml.encode("utf-8") if n == MENU_XML else d))
    tmp = z + ".new"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf2:
        for n, d in out:
            zf2.writestr(n, d)
    os.replace(tmp, z)
    n = sum(len(m["levels"]) for m in mods)
    return "Custom levels button added (%d level%s in %d mod%s)" % (
        n, "" if n == 1 else "s", len(mods), "" if len(mods) == 1 else "s")


def test_level_present(game_path):
    return bool(game_path) and os.path.isfile(test_level_path(game_path))


def make_test_level(game_path):
    """Mint test_level from a shipped level.

    Two facts make this work, both learned the hard way:
      * A level references its own FOLDER ("Locations/C02/") hundreds of times inside binary blobs
        at fixed offsets, so the replacement folder code has to be exactly three characters or every
        offset after it shifts and the level will not load.
      * It never references its own file STEM, so the name is free.
    The sound bank is found by the same stem, so it is copied alongside.
    """
    import shutil
    import zipfile

    loc = os.path.join(game_path, "Scenes", "Locations")
    src_dir, src_stem = TEST_LEVEL_FROM
    src_zip = os.path.join(loc, src_dir, src_stem + ".zip")
    if not os.path.isfile(src_zip):
        raise RuntimeError("%s is missing from the game, so test_level cannot be made" % src_stem)

    out_dir = os.path.join(loc, TEST_LEVEL_CODE)
    out_zip = os.path.join(out_dir, TEST_LEVEL_NAME + ".zip")
    os.makedirs(out_dir, exist_ok=True)

    old_dir_b = ("Locations/%s/" % src_dir).encode()
    new_dir_b = ("Locations/%s/" % TEST_LEVEL_CODE).encode()
    if len(old_dir_b) != len(new_dir_b):
        raise RuntimeError("the folder code must be three characters")

    old_entry = "Scenes/Locations/%s/%s" % (src_dir, src_stem)
    new_entry = "Scenes/Locations/%s/%s" % (TEST_LEVEL_CODE, TEST_LEVEL_NAME)
    zin = zipfile.ZipFile(src_zip)
    try:
        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if old_dir_b in data:                 # same length, so every offset survives
                    data = data.replace(old_dir_b, new_dir_b)
                nm = (new_entry + info.filename[len(old_entry):]
                      if info.filename.startswith(old_entry) else info.filename)
                zout.writestr(nm, data)
    finally:
        zin.close()

    for ext in (".WAV", ".WHD"):
        src = os.path.join(loc, src_dir, src_stem + ext)
        if os.path.exists(src):
            dst = os.path.join(out_dir, TEST_LEVEL_NAME + ext)
            if not os.path.exists(dst):
                try:
                    os.link(src, dst)                 # same volume: instant, no extra disk
                except Exception:
                    shutil.copy2(src, dst)
    return out_zip


def remove_test_level(game_path):
    """Take it out again. Only ever removes the folder the launcher created."""
    import shutil
    d = os.path.join(game_path, "Scenes", "Locations", TEST_LEVEL_CODE)
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
        return True
    return False


FIX_DEFS = {
    "openal": {"kind": "dll", "label": "OpenAL", "files": ["OpenAL32.dll"], "fetch": _fetch_openal},
    "dxvk":   {"kind": "dll", "label": "DXVK",   "files": ["d3d9.dll"],     "fetch": _fetch_dxvk},
    # The ~2s micro-stutter: the game blocks in its own update loop re-polling input devices.
    # Measured here as a ~110ms LOGIC-phase stall with render at ~0-1ms (see
    # project_mini_ninjas_stutter.md), which is why DXVK/Vulkan can't help it — nothing is
    # GPU-bound. At 0x4BC56 the code is `test eax,eax` / `jz +0x12`; flipping that JZ (0x74) to
    # JNZ (0x75) inverts the branch so the device call is skipped. Credit: the one-byte offset is
    # from Q4LEX/alexdesander's MIT-licensed Mini-Ninjas-Fix; reimplemented here so it's verified
    # before writing, reversible, and applied to the modded copy too.
    "hidfix": {"kind": "patch", "label": "Input polling stutter fix", "file": "ninja.exe",
               "patches": [{"offset": 0x4BC56, "orig": 0x74, "fixed": 0x75}]},
    # Removing an enemy from a LEVEL FILE crashes the load. Caught with an exception handler rather
    # than guessed: access-violation at VA 0x69e2e6, write to 0xE0, ecx = 0. An AI/owner object
    # registers itself with its actor --
    #     0x6f64d7  mov ecx,[esi+0xD0]   ; its actor, NULL once the actor is switched off
    #     0x69e2e6  mov [ecx+0xE0],eax   ; actor->owner = this   *** unchecked ***
    # -- and that setter never tests `this`. Same 16 bytes, rewritten with a null check; jecxz is
    # what makes it fit (drops the stack frame, tests ecx and branches in two bytes):
    #     8b 44 24 04  mov eax,[esp+4] / e3 06 jecxz +6 / 89 81 e0 00 00 00 / c2 04 00 ret 4 / 90
    # In a shipped level that pointer is never null, so the branch is never taken and behaviour is
    # byte-for-byte what it was; only the case that currently crashes changes, and it becomes a
    # no-op. Needed for custom empty levels, where enemies are removed. 10 of the 16 bytes differ.
    "nullfix": {"kind": "patch", "label": "Allow removing enemies from custom levels",
                "file": "ninja.exe",
                "patches": [{"offset": 0x29E2E0, "orig": 0x55, "fixed": 0x8B},
                            {"offset": 0x29E2E1, "orig": 0x8B, "fixed": 0x44},
                            {"offset": 0x29E2E2, "orig": 0xEC, "fixed": 0x24},
                            {"offset": 0x29E2E3, "orig": 0x8B, "fixed": 0x04},
                            {"offset": 0x29E2E4, "orig": 0x45, "fixed": 0xE3},
                            {"offset": 0x29E2E5, "orig": 0x08, "fixed": 0x06},
                            {"offset": 0x29E2EC, "orig": 0x5D, "fixed": 0xC2},
                            {"offset": 0x29E2ED, "orig": 0xC2, "fixed": 0x04},
                            {"offset": 0x29E2EE, "orig": 0x04, "fixed": 0x00},
                            {"offset": 0x29E2EF, "orig": 0x00, "fixed": 0x90},
                            # Part 2: the same actor pointer is read UNCHECKED in 0x6f63c0 too
                            # (0x6f63cb `mov ecx,[eax+0x90]`, and again in its loop at 0x6f6406),
                            # so patching only the write above just moved the crash one call along.
                            # No room to test inline -- the longest int3 run in .text is 16 bytes --
                            # so the load is redirected into two nearby padding caves and the
                            # function returns 0 when the actor is gone:
                            #   0x6f63c5  jmp 0x6f6422           (was mov eax,[edi+0xD0])
                            #   0x6f6422  mov eax,[edi+0xD0] / test / jz 0x6f63b5 / jmp 0x6f63cb
                            #   0x6f63b5  pop edi,esi,ebx / xor eax,eax / ret     (returns 0)
                            # Both caves are function padding; every jump is a short rel8.
                            {"offset": 0x2F63C5, "orig": 0x8B, "fixed": 0xEB},
                            {"offset": 0x2F63C6, "orig": 0x87, "fixed": 0x5B},
                            {"offset": 0x2F63C7, "orig": 0xD0, "fixed": 0x90},
                            {"offset": 0x2F63C8, "orig": 0x00, "fixed": 0x90},
                            {"offset": 0x2F63C9, "orig": 0x00, "fixed": 0x90},
                            {"offset": 0x2F63CA, "orig": 0x00, "fixed": 0x90},
                            {"offset": 0x2F63B5, "orig": 0xCC, "fixed": 0x5F},
                            {"offset": 0x2F63B6, "orig": 0xCC, "fixed": 0x5E},
                            {"offset": 0x2F63B7, "orig": 0xCC, "fixed": 0x5B},
                            {"offset": 0x2F63B8, "orig": 0xCC, "fixed": 0x33},
                            {"offset": 0x2F63B9, "orig": 0xCC, "fixed": 0xC0},
                            {"offset": 0x2F63BA, "orig": 0xCC, "fixed": 0xC3},
                            {"offset": 0x2F6422, "orig": 0xCC, "fixed": 0x8B},
                            {"offset": 0x2F6423, "orig": 0xCC, "fixed": 0x87},
                            {"offset": 0x2F6424, "orig": 0xCC, "fixed": 0xD0},
                            {"offset": 0x2F6425, "orig": 0xCC, "fixed": 0x00},
                            {"offset": 0x2F6426, "orig": 0xCC, "fixed": 0x00},
                            {"offset": 0x2F6427, "orig": 0xCC, "fixed": 0x00},
                            {"offset": 0x2F6428, "orig": 0xCC, "fixed": 0x85},
                            {"offset": 0x2F6429, "orig": 0xCC, "fixed": 0xC0},
                            {"offset": 0x2F642A, "orig": 0xCC, "fixed": 0x74},
                            {"offset": 0x2F642B, "orig": 0xCC, "fixed": 0x02},
                            {"offset": 0x2F642C, "orig": 0xCC, "fixed": 0xEB},
                            {"offset": 0x2F642D, "orig": 0xCC, "fixed": 0x9D},
                            {"offset": 0x2F642E, "orig": 0xCC, "fixed": 0xEB},
                            {"offset": 0x2F642F, "orig": 0xCC, "fixed": 0x85}]},
    "ssao":   {"kind": "tool", "label": "Ambient Occlusion (NVIDIA)", "vendor": "nvidia"},
}


def _launch_exe(exe, cwd):
    temp = os.environ.get("LOCALAPPDATA", "")
    if temp:
        cache = os.path.join(temp, "Temp")
        if os.path.isdir(cache):
            for fn in os.listdir(cache):
                if ".fx" in fn:
                    try:
                        os.remove(os.path.join(cache, fn))
                    except Exception:
                        pass
    subprocess.Popen([exe], cwd=cwd)


def _find_python():
    """Return the interpreter to spawn runtime_hooks with.
    When running from source, sys.executable is python.exe (good).
    When frozen, sys.executable is the launcher .exe (can't run .py);
    fall back to PATH lookup for `python` / `python.exe` / `py`."""
    if not getattr(sys, "frozen", False):
        return sys.executable
    import shutil
    for name in ("python.exe", "python", "py.exe", "py"):
        found = shutil.which(name)
        if found:
            return found
    return None


_hook_proc = None


def _hook_pid_file():
    return os.path.join(APP_DIR, "hook_worker.pid")


def _note_hook_pid(pid):
    """Remember the hook worker's pid so the next launch can kill it without asking Windows who is
    running: the CIM query that used to answer that cost half a second of every launch."""
    try:
        with open(_hook_pid_file(), "w", encoding="utf-8") as f:
            f.write(str(int(pid)))
    except Exception:
        pass


def _kill_pid(pid):
    try:
        subprocess.run(["taskkill", "/F", "/PID", str(int(pid))],
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                       capture_output=True, timeout=10)
        return True
    except Exception:
        return False


def _kill_stale_hooks():
    """Stop leftover hook workers (--run-hooks children or pythonw runtime_hooks).

    The pid of the worker THIS launcher started is written to hook_worker.pid, so the ordinary case
    -- relaunching from the same launcher -- is one cheap kill. Only a worker left behind by some
    earlier launcher needs the command-line sweep, which starts PowerShell and takes ~500 ms.
    """
    global _hook_proc
    stale = None
    try:
        with open(_hook_pid_file(), encoding="utf-8") as f:
            stale = int((f.read() or "0").strip())
    except Exception:
        stale = None
    if stale and not (_hook_proc and _hook_proc.poll() is None and _hook_proc.pid == stale):
        _kill_pid(stale)
    try:
        os.remove(_hook_pid_file())
    except Exception:
        pass
    if _hook_proc and _hook_proc.poll() is None:
        try:
            _hook_proc.terminate()
            _hook_proc.wait(timeout=3)
        except Exception:
            try:
                _hook_proc.kill()
            except Exception:
                pass
    _hook_proc = None
    if stale:
        return                     # we knew who it was and killed it; no need to ask Windows
    try:
        ps = (
            "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
            "Where-Object { $_.CommandLine -match 'runtime_hooks' -or "
            "$_.CommandLine -match 'dev_console' -or "
            "$_.CommandLine -match '--run-hooks' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
            "-ErrorAction SilentlyContinue }"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            timeout=15,
        )
    except Exception:
        pass


def _kill_running_game():
    """Close any already-running copy of the game (ninja.exe) so a re-launch/bake isn't blocked by a
    process holding the modded files open. Runs before install + launch.

    taskkill FIRST: it reports in its own output whether it killed anything, costs ~115 ms, and the
    PowerShell/CIM path it replaces cost ~500 ms of every single launch. That path is still here for
    a box where taskkill is missing (Wine).
    """
    killed = False
    cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        r = subprocess.run(["taskkill", "/F", "/IM", "ninja.exe"],
                           capture_output=True, text=True, creationflags=cf, timeout=10)
        out = (r.stdout or "") + (r.stderr or "")
        if "SUCCESS" in out.upper():
            return True
        if "not found" in out.lower() or r.returncode == 128:
            return False           # nothing was running, and we know it
    except Exception:
        pass
    try:
        ps = (
            "$p = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
            "Where-Object { $_.Name -eq 'ninja.exe' }; "
            "$p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; "
            "if ($p) { 'killed' }"
        )
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           creationflags=cf, timeout=15, capture_output=True, text=True)
        killed = bool(r.stdout and "killed" in r.stdout)
    except Exception:
        try:
            r = subprocess.run(["taskkill", "/F", "/IM", "ninja.exe"],
                               creationflags=cf, timeout=15, capture_output=True, text=True)
            killed = (getattr(r, "returncode", 1) == 0)
        except Exception:
            killed = False
    if killed:
        time.sleep(0.6)      # let the OS release the file handles before we touch ModdedGame
    return killed


def _spawn_runtime_hooks(shader, game_exe=None, game_cwd=None, tpf_paths=None):
    """Start runtime hooks for any enabled live features.

    Returns True if the hook process will LAUNCH the game itself (dev console and .tpf mods both
    need this: their D3D/DirectInput hooks must be in place before the game creates those devices)
    — in which case the caller must NOT also launch the game. Returns False otherwise.

    Frozen .exe: re-spawn self with `--run-hooks` (bundled Frida, no pythonw).
    Source tree: spawn runtime/runtime_hooks.py via python.exe (hidden window)."""
    global _hook_proc
    _kill_stale_hooks()

    flags = []
    if shader.get("enable_fov"):   flags.append("--fov")
    if shader.get("enable_pov"):
        flags.append("--pov")
        slot = shader.get("pov_beh_slot")
        off = shader.get("pov_dist_offset")
        if slot and off:
            flags.append(f"--pov-beh-slot=0x{int(slot):x}")
            flags.append(f"--pov-dist-offset=0x{int(off):x}")
    if shader.get("enable_nohud"): flags.append("--nohud")
    if shader.get("enable_c01_followers_display"): flags.append("--c01-followers-display")
    if shader.get("enable_two_tables"): flags.append("--two-tables")
    if shader.get("enable_hiro_futo"): flags.append("--hiro-futo")
    if shader.get("enable_dev_console"): flags.append("--dev-console")
    # ON unless she turns it off. The earlier version of this truncated DirectInput's enumeration
    # and killed the game twice, because the game uses the list it gets back. This one leaves the
    # enumeration whole and only fails the device NAME lookups, which is where the time actually
    # goes -- validated outside the game by Tools/test_hid_name_stub.py (40.1s -> 0.0s, same 12
    # devices, same instance GUIDs).
    if shader.get("fast_input", True): flags.append("--fast-input")
    # The game menu's Servers button needs a list to show, and the list comes from the hooks (XML
    # cannot know who is playing or how far away they are). Always armed: it is one directory read
    # every few seconds, and without it the button has nothing to open.
    flags.append("--mp-browse")
    # Renames the game's own single-instance mutex (GlacierMutex) for THIS copy, so it starts while
    # another is already running instead of saying "Mini Ninjas is already running on your system."
    # TWO COPIES FROM ONE WORKER. Pressing Play twice would start two hook workers, and frida's
    # device is shared -- the second worker's spawn takes the first worker's game down with it.
    # One worker starting both is the arrangement that holds (measured: 220 s with both alive,
    # against 20-60 s before).
    if shader.get("allow_second_instance"): flags += ["--copies", "2"]
    # FPS overlay is drawn by dev_console.js, so it rides along with the console being enabled.
    if shader.get("fps_overlay"):
        flags += ["--fps-overlay", str(int(shader.get("fps_overlay")))]
    for tp in (tpf_paths or []):
        flags += ["--tpf", tp]
    if not flags:
        return False

    # Dev console and .tpf mods both need the game SPAWNED by the hook process (hooks before
    # device creation) — everything else (FOV etc.) can attach to an already-running game.
    will_spawn_game = bool((shader.get("enable_dev_console") or tpf_paths) and game_exe)
    if will_spawn_game:
        flags += ["--game-exe", game_exe, "--game-cwd", game_cwd or os.path.dirname(game_exe)]

    common = dict(
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )

    child_env = os.environ.copy()
    child_env["MNM_APP_DIR"] = APP_DIR

    # Frozen .exe: always use --run-hooks child (no pythonw in Task Manager).
    if getattr(sys, "frozen", False):
        for k in ("_PYI_APPLICATION_HOME_DIR", "_MEIPASS2",
                  "_PYI_PARENT_PROCESS_LEVEL", "_PYI_SPLASH_IPC"):
            child_env.pop(k, None)
        try:
            _hook_proc = subprocess.Popen(
                [sys.executable, "--run-hooks"] + flags,
                env=child_env, **common)
            _note_hook_pid(_hook_proc.pid)       # so the next launch kills it without PowerShell
            return will_spawn_game
        except Exception:
            return False

    # Source-tree path: spawn runtime_hooks.py via local Python.
    py = _find_python()
    if not py:
        return False
    candidates = [
        os.path.join(RUNTIME_DIR, "runtime_hooks.py"),
        os.path.join(TOOLS_DIR,  "runtime_hooks.py"),
    ]
    hooks = next((p for p in candidates if os.path.isfile(p)), None)
    if not hooks:
        return False
    try:
        _hook_proc = subprocess.Popen(
            [py, hooks] + flags, cwd=os.path.dirname(hooks), env=child_env, **common)
        _note_hook_pid(_hook_proc.pid)           # so the next launch kills it without PowerShell
        return will_spawn_game
    except Exception:
        return False


# ── Asset helpers ─────────────────────────────────────────────────────────────
def _logo_b64():
    if not os.path.isfile(LOGO_PATH):
        return ""
    try:
        from PIL import Image
        logo = Image.open(LOGO_PATH).convert("RGBA")
        # Remove white background
        data = logo.getdata()
        logo.putdata([(r, g, b, 0) if r > 245 and g > 245 and b > 245
                      else (r, g, b, a) for r, g, b, a in data])
        # Scale to 170px wide
        w, h = logo.size
        nw, nh = 170, max(int(h * 170 / w), 1)
        logo = logo.resize((nw, nh), Image.LANCZOS)
        buf = io.BytesIO()
        logo.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return ""

def _bg_uris():
    uris = []
    if not os.path.isdir(BG_DIR):
        return uris
    try:
        from PIL import Image
        for f in sorted(os.listdir(BG_DIR)):
            if os.path.splitext(f)[1].lower() not in IMG_EXT:
                continue
            try:
                img = Image.open(os.path.join(BG_DIR, f)).convert("RGB")
                img.thumbnail((1920, 1080), Image.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=85)
                uris.append("data:image/jpeg;base64,"
                             + base64.b64encode(buf.getvalue()).decode())
            except Exception:
                pass
    except ImportError:
        pass
    return uris


# ── pywebview API ─────────────────────────────────────────────────────────────
class Api:
    def __init__(self):
        self._win = None   # set after window creation

    def get_init(self):
        return {
            "config":  load_config(),
            "mods":    discover_mods(),
            "bg_uris": _bg_uris(),
            "logo":    _logo_b64(),
            "has_hbm": _has_hbm(),
            "version": CURRENT_VERSION,
        }

    def add_mod(self, filename, b64):
        """Save a dropped/added mod zip (or raw .tpf) into mods/ (content comes as a data URI, so
        no path needed)."""
        try:
            safe = os.path.basename((filename or "").strip())
            if not safe.lower().endswith((".zip", ".tpf")):
                return {"ok": False, "error": "only .zip or .tpf mods can be added"}
            raw = b64.split(",", 1)[1] if "," in b64 else b64
            os.makedirs(MODS_DIR, exist_ok=True)
            with open(os.path.join(MODS_DIR, safe), "wb") as f:
                f.write(base64.b64decode(raw))
            return {"ok": True, "filename": safe}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def mods_sig(self):
        """Lightweight fingerprint of mods/ (names+mtimes+sizes) so the UI can poll and auto-refresh
        when a mod is exported from the studio, dropped in, or removed."""
        try:
            parts = []
            for fn in sorted(os.listdir(MODS_DIR)):
                if fn.lower().endswith((".zip", ".tpf")):
                    p = os.path.join(MODS_DIR, fn)
                    parts.append(f"{fn}:{os.path.getmtime(p)}:{os.path.getsize(p)}")
            return "|".join(parts)
        except Exception:
            return ""

    def save_cfg(self, cfg):
        save_config(cfg)

    def auto_detect(self):
        return find_mini_ninjas()

    def browse_folder(self):
        import webview
        r = self._win.create_file_dialog(webview.FOLDER_DIALOG)
        return r[0] if r else None

    def is_valid_game(self, path):
        return is_valid_game(path)

    def open_mods_folder(self):
        os.makedirs(MODS_DIR, exist_ok=True)
        try:
            os.startfile(MODS_DIR)          # not present under some Wine setups
        except Exception:
            for opener in (["explorer", MODS_DIR], ["xdg-open", MODS_DIR]):
                try:
                    subprocess.Popen(opener)
                    break
                except Exception:
                    continue

    def changelog(self):
        """Release notes, newest first, read from changelog/*.md beside the launcher."""
        return {"ok": True, "entries": _read_changelog(), "dir": CHANGELOG_DIR}

    def open_changelog_folder(self):
        """Open changelog/ so a new release note can be dropped in as <version>.md."""
        os.makedirs(CHANGELOG_DIR, exist_ok=True)
        try:
            os.startfile(CHANGELOG_DIR)
        except Exception:
            for opener in (["explorer", CHANGELOG_DIR], ["xdg-open", CHANGELOG_DIR]):
                try:
                    subprocess.Popen(opener)
                    break
                except Exception:
                    continue

    def open_shaders_folder(self):
        """shaders/ — one .zip per shading preset. Drop presets in here and Refresh picks them up."""
        os.makedirs(SHADERS_DIR, exist_ok=True)
        try:
            os.startfile(SHADERS_DIR)       # not present under some Wine setups
        except Exception:
            for opener in (["explorer", SHADERS_DIR], ["xdg-open", SHADERS_DIR]):
                try:
                    subprocess.Popen(opener)
                    break
                except Exception:
                    continue

    def list_mods(self):
        """Re-scan mods/ (used by the UI after editing/deleting a mod)."""
        return discover_mods()

    def get_mod_thumb(self, filename):
        """Read the GameBanana thumbnail embedded in a mod zip (see _embed_gb_thumb) back out as a
        data URI, for the Mods tab's optional thumbnail display."""
        path = os.path.join(MODS_DIR, filename)
        try:
            with zipfile.ZipFile(path) as z:
                entry = _find_thumb_entry(z.namelist())
                if not entry:
                    return {"ok": False}
                raw = z.read(entry)
            ext = os.path.splitext(entry)[1].lower().lstrip(".") or "jpg"
            mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "gif": "gif", "webp": "webp"}.get(ext, "jpeg")
            return {"ok": True, "data_uri": f"data:image/{mime};base64," + base64.b64encode(raw).decode()}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def bake_mod(self, filename):
        """Kick off baking a pre-baked cache into a declarative mod's zip (see
        Tools/import_studio_mod.bake_to_cache) in a background thread, pushing progress via
        window.__bakeStatus and a final window.__bakeDone. The "Bake" context-menu action — makes a
        studio mod self-contained for near-instant installs elsewhere (e.g. after uploading it to
        GameBanana), without whoever downloads it needing this launcher's baking pipeline (PIL etc.)
        at all. Re-running this always replaces any existing cache — the "in case baking changes"
        rebake path."""
        threading.Thread(target=self._do_bake, args=(filename,), daemon=True).start()

    def _do_bake(self, filename):
        def status(msg):
            try:
                self._win.evaluate_js(f'window.__bakeStatus({json.dumps(msg)})')
            except Exception:
                pass
        path = os.path.join(MODS_DIR, filename)
        try:
            ism = _studio_mod_module()
            opts = (load_config().get("mod_options", {}) or {}).get(filename) or None
            status(f"Baking {filename}...")
            ism.bake_to_cache(path, options=opts, cb=status)
            self._win.evaluate_js(f'window.__bakeDone({json.dumps({"ok": True})})')
        except Exception as e:
            self._win.evaluate_js(f'window.__bakeDone({json.dumps({"ok": False, "error": str(e)})})')

    def delete_mod_bake(self, filename):
        """Strip a mod's pre-baked cache back out (see Tools/import_studio_mod.remove_bake_cache) —
        the "Delete bake" context-menu action. Synchronous: it's just a zip rewrite, no recompute."""
        path = os.path.join(MODS_DIR, filename)
        try:
            ism = _studio_mod_module()
            removed = ism.remove_bake_cache(path)
            return {"ok": True, "removed": removed}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def input_scan_ms(self):
        """What DirectInput's device scan costs on this PC, as the hook process measured it once."""
        try:
            with open(os.path.join(APP_DIR, "globalUserSaveFile"), encoding="utf-8") as f:
                return {"ms": (json.load(f) or {}).get("input_scan_ms")}
        except Exception:
            return {"ms": None}

    def launch_texture_browser(self):
        """Dev tool (features/texture_highlighter): spawns its own instrumented game via Frida and
        lets you cycle on-screen textures with ← / → (selected one tinted green) and copy the real
        texture name with Enter. Runs as a separate process — not tied to a modded launch."""
        py = _find_python()
        if not py:
            return {"ok": False, "error": "Python not found on PATH (needed to run the tool)."}
        script = os.path.join(os.path.dirname(TOOLS_DIR), "features",
                              "texture_highlighter", "texbrowse.py")
        if not os.path.isfile(script):
            return {"ok": False, "error": f"not found: {script}"}
        try:
            subprocess.Popen([py, script], cwd=os.path.dirname(script))
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_mod_console(self, filename):
        """Console commands carried by a mod: {has, enabled, text, editable}."""
        path = os.path.join(MODS_DIR, filename)
        if not os.path.isfile(path):
            return {"ok": False, "error": "mod not found"}
        ci = _mod_console_info(path)
        return {"ok": True, "has": ci["has"], "enabled": ci["enabled"],
                "text": ci["text"], "editable": ci["declarative"]}

    def set_mod_console(self, filename, text, enabled):
        """Save an edited/toggled console command set back into the mod (declarative mods only)."""
        path = os.path.join(MODS_DIR, filename)
        try:
            _rewrite_declarative_console(path, text, bool(enabled))
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def delete_mod(self, filename):
        """Permanently delete a mod zip from mods/. The UI confirms first. Also used by the Browse
        tab to uninstall a GameBanana mod (same file, same folder)."""
        path = os.path.join(MODS_DIR, filename)
        try:
            if os.path.isfile(path):
                os.remove(path)
            links = _load_gb_links()
            if filename in links:
                del links[filename]
                _save_gb_links(links)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def set_mod_option(self, filename, key, value):
        """Persist a per-mod model toggle (e.g. enemy_sword) in config.mod_options[filename]. The
        toggle feeds the bake at install, so it also invalidates the install hash automatically."""
        try:
            cfg = load_config()
            cfg.setdefault("mod_options", {}).setdefault(filename, {})[key] = bool(value)
            save_config(cfg)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def open_url(self, url):
        import webbrowser
        try: webbrowser.open(url)
        except Exception: pass

    def shader_presets(self, force=False):
        """Shading presets saved from the in-game panel (`shading save <name>`). `force` drops the
        listing cache first, so the Refresh button always re-reads the folder rather than trusting
        the size+mtime fingerprint — a file copied in can land with a preserved timestamp."""
        d = _load_presets(force=bool(force))
        presets = d.get("presets") or {}
        return {"ok": True, "presets": presets, "active": d.get("active"),
                "names": sorted(presets.keys()), "me": (load_config().get("author_name") or "")}

    def delete_gb_presets(self, mod_id):
        """Remove every preset that came from one GameBanana submission (its Delete in Browse)."""
        d = _load_presets()
        presets = d.get("presets") or {}
        gone = [nm for nm, p in presets.items() if (p.get("gb") or {}).get("id") == mod_id]
        for nm in gone:
            presets.pop(nm, None)
            if d.get("active") == nm:
                d["active"] = None
        if gone:
            _save_presets(d)
        return {"ok": True, "removed": gone}

    def set_preset_image(self, name):
        """Attach a preview image to one of your own presets — the picture shown in the Shaders tab,
        and what travels with the preset when you share or upload its .zip."""
        import webview
        d = _load_presets()
        if name not in (d.get("presets") or {}):
            return {"ok": False, "error": "no such preset"}
        try:
            r = self._win.create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=False,
                file_types=("Image (*.png;*.jpg;*.jpeg;*.webp)",))
        except Exception as e:
            return {"ok": False, "error": str(e)}
        if not r:
            return {"ok": False, "cancelled": True}
        src = r[0]
        ext = os.path.splitext(src)[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".webp"):
            return {"ok": False, "error": "pick a .png, .jpg or .webp"}
        try:
            with open(src, "rb") as f:
                img = f.read()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        if len(img) > 4 * 1024 * 1024:
            return {"ok": False, "error": "that image is over 4 MB — use a smaller one"}
        p = d["presets"][name]
        p["_preview"], p["_preview_ext"], p["thumb"] = img, ext, "1"
        _save_presets(d)
        return {"ok": True}

    def preset_thumb(self, name):
        """The preview image for one preset, as a data URI (same approach as get_mod_thumb)."""
        # Resolve the file straight from the name — this is called once per visible preset, and a
        # full folder scan here made thumbnail loading O(presets²).
        path = os.path.join(SHADERS_DIR, _preset_filename(name))
        if not os.path.isfile(path):
            p = (_load_presets().get("presets") or {}).get(name) or {}
            path = p.get("_path") or ""
        if not (path and os.path.isfile(path)):
            return {"ok": False}
        raw, ext = _zip_preview(path)
        if not raw:
            return {"ok": False}
        mime = "jpeg" if ext in (".jpg", ".jpeg") else (ext.lstrip(".") or "png")
        return {"ok": True, "data_uri": f"data:image/{mime};base64," +
                base64.b64encode(raw).decode("ascii")}

    def set_shader_preset(self, name):
        """Select one preset (or None for the game's own lighting). Applied on the next launch, and
        live if the game is already running with the hooks attached."""
        d = _load_presets()
        if name is not None and name not in (d.get("presets") or {}):
            return {"ok": False, "error": f"no preset called {name}"}
        d["active"] = name
        _save_presets(d)
        return {"ok": True, "active": name}

    def delete_shader_preset(self, name):
        d = _load_presets()
        presets = d.get("presets") or {}
        if name not in presets:
            return {"ok": False, "error": "not found"}
        presets.pop(name)
        if d.get("active") == name:
            d["active"] = None
        _save_presets(d)
        return {"ok": True}


    def fix_status(self, fix_id):
        """Present/enabled state per game folder, so the UI can show Install vs Uninstall and the
        on/off toggle. 'installed' means the files exist at all (under either name); 'enabled' means
        they're under the real names the game actually loads."""
        try:
            fx = FIX_DEFS.get(fix_id)
            if not fx:
                return {"ok": False, "error": f"unknown fix: {fix_id}"}
            if fx.get("kind") == "tool":
                # A "tool" fix lives beside the launcher, not in the game folder, and applies a
                # per-executable NVIDIA driver profile rather than dropping a DLL.
                exe = os.path.join(NVPI_DIR, "nvidiaProfileInspector.exe")
                return {"ok": True, "kind": "tool", "total": 1,
                        "installed": os.path.isfile(exe),
                        "enabled": os.path.isfile(exe),
                        "on": 1 if os.path.isfile(exe) else 0, "off": 0, "partial": False,
                        "unsupported": not _has_nvidia_gpu(),
                        "cached": (load_config().get("fixes", {}) or {}).get("ssao"),
                        "steps": [{"name": n, "value": d} for n, _i, _v, d in AO_SETTINGS]}
            dirs = _fix_target_dirs(load_config().get("game_path"))
            if fx.get("kind") == "patch":
                states = [_patch_state(os.path.join(d, fx["file"]), fx["patches"]) for d in dirs]
                on = [s for s in states if s == "on"]
                known = [s for s in states if s is not None]
                return {"ok": True, "kind": "patch", "total": len(dirs), "on": len(on),
                        "off": len(known) - len(on),
                        "installed": bool(known),          # patchable at all == "present"
                        "enabled": bool(on) and len(on) == len(dirs),
                        "partial": bool(on) and len(on) != len(dirs),
                        "unsupported": len(known) != len(dirs)}
            # A fix counts as present/on in a folder when its FIRST file is there — every file of a
            # given fix is written and renamed together, so they never diverge in practice.
            first = fx["files"][0]
            on = [d for d in dirs if os.path.isfile(os.path.join(d, first))]
            off = [d for d in dirs if os.path.isfile(os.path.join(d, first + DISABLED_SUFFIX))]
            present = len(on) + len(off)
            return {"ok": True, "kind": "dll", "total": len(dirs), "on": len(on), "off": len(off),
                    "installed": present > 0,
                    "enabled": len(on) > 0 and len(on) == len(dirs),
                    "partial": present > 0 and present != len(dirs)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def set_fix_enabled(self, fix_id, enable):
        """Flip a fix on/off by renaming, in every game folder it's installed in."""
        try:
            fx = FIX_DEFS.get(fix_id)
            if not fx:
                return {"ok": False, "error": f"unknown fix: {fix_id}"}
            dirs = _fix_target_dirs(load_config().get("game_path"))
            changed = 0
            if fx.get("kind") == "patch":
                for d in dirs:
                    try:
                        if _apply_patch(os.path.join(d, fx["file"]), fx["patches"], enable):
                            changed += 1
                    except PermissionError:
                        return {"ok": False, "error": "close the game first — ninja.exe is in use."}
                    except Exception as e:
                        return {"ok": False, "error": str(e)}
                return {"ok": True, "changed": changed}
            for d in dirs:
                for name in fx["files"]:
                    src = os.path.join(d, name + (DISABLED_SUFFIX if enable else ""))
                    dst = os.path.join(d, name + ("" if enable else DISABLED_SUFFIX))
                    if os.path.isfile(src):
                        try:
                            os.replace(src, dst)
                            changed += 1
                        except Exception as e:
                            # Almost always "the game is running and has the DLL open" — say so
                            # plainly rather than surfacing a raw WinError.
                            return {"ok": False,
                                    "error": f"couldn't {'enable' if enable else 'disable'} — "
                                             f"close the game first ({e})"}
            return {"ok": True, "changed": changed}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def install_fix(self, fix_id):
        threading.Thread(target=self._do_install_fix, args=(fix_id,), daemon=True).start()

    def _do_install_fix(self, fix_id):
        """Install a fix LOCAL-ONLY (see the FIX_DEFS block above for why that's the right shape):
        fetch its DLL(s) at the GAME'S architecture and write them beside every ninja.exe. Never
        installs system-wide, never needs admin, only ever writes inside the game folders."""
        def status(msg, done=False):
            self._win.evaluate_js(
                f'window.__fixStatus({json.dumps(fix_id)}, {json.dumps(msg)}, {json.dumps(done)})')
        fx = FIX_DEFS.get(fix_id)
        if not fx:
            status(f"Unknown fix: {fix_id}", True)
            return
        try:
            if fx.get("kind") == "tool":
                if not _has_nvidia_gpu():
                    status("No NVIDIA GPU detected - driver AO is NVIDIA-only.", True)
                    return
                _fetch_nvpi(lambda m: status(m))
                status("Ready - click Open to apply the settings.", True)
                return
            game_path = load_config().get("game_path")
            if not game_path or not is_valid_game(game_path):
                status("Set the game path in Settings first.", True)
                return
            dirs = _fix_target_dirs(game_path)
            if not dirs:
                status("Couldn't find ninja.exe — check the game path in Settings.", True)
                return
            want = _pe_machine(os.path.join(dirs[0], "ninja.exe")) or 0x14c
            files, license_text = fx["fetch"](want, lambda m: status(m))
            for d in dirs:
                for name, data in files.items():
                    # A reinstall over a currently-disabled copy should leave it enabled, not leave
                    # a stale .disabled twin sitting beside the fresh one.
                    stale = os.path.join(d, name + DISABLED_SUFFIX)
                    if os.path.isfile(stale):
                        try: os.remove(stale)
                        except Exception: pass
                    try:
                        with open(os.path.join(d, name), "wb") as f:
                            f.write(data)
                    except PermissionError:
                        # The game is running and has this very DLL loaded, so Windows won't let it
                        # be overwritten. Silently half-succeeding (one folder updated, the other
                        # left stale) is worse than stopping with a clear reason.
                        status(f"Close the game first — it's using {name} right now, "
                               f"so it can't be replaced.", True)
                        return
                    if license_text:
                        try:
                            with open(os.path.join(d, name + LICENSE_SUFFIX), "w", encoding="utf-8") as f:
                                f.write(license_text)
                        except Exception:
                            pass    # the license copy is a nicety; never fail an install over it
            where = " and ".join(os.path.basename(d.rstrip("\\/")) or d for d in dirs)
            status(f"Installed into the game folder ({where}) — nothing was changed on your PC.", True)
        except Exception as e:
            status(f"{fx['label']} install failed: {e}", True)

    def ssao_check(self):
        """Read the CURRENT driver profile for ninja.exe and report whether AO is on.

        Uses Nvidia Profile Inspector's own -exportCustomized, so the values come from the live
        driver database rather than anything this launcher assumed. Needs admin (one UAC prompt),
        which is why it's a button and not something the Fixes tab does on every refresh."""
        try:
            if not os.path.isfile(_nvpi_exe()):
                return {"ok": False, "error": "Install the tool first."}
            path = _nvpi_export()
            profiles, _root, _decl = _parse_nip(path)
            name, prof = _find_game_profile(profiles)
            if not prof:
                return {"ok": True, "configured": False,
                        "msg": "No profile for ninja.exe yet — click Open and apply the three settings."}
            st = prof["settings"]
            usage = st.get(6701881)            # AO_MODE_ACTIVE: 0 = Disabled, 1 = Enabled
            quality = st.get(6714153)          # AO_MODE: 0 Off / 1 Low / 2 Medium / 3 High
            # Anything that isn't one of the two documented AO ids is, in this profile, almost
            # certainly the undocumented AO *compatibility* setting -- report it so it can be
            # confirmed rather than guessed.
            others = {k: v for k, v in st.items() if k not in (6701881, 6714153, AO_COMPAT_ID)}
            cfg = load_config()
            cfg.setdefault("fixes", {})["ssao"] = {"profile": name, "usage": usage,
                                                   "quality": quality, "others": others}
            save_config(cfg)
            return {"ok": True, "configured": usage is not None, "profile": name,
                    "enabled": usage == 1, "quality": quality, "others": others,
                    "export": path}
        except PermissionError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def ssao_set(self, enable):
        """Turn AO on/off by rewriting ONLY the usage value in the existing ninja.exe profile.

        Everything else in that profile -- including the compatibility flag, whose setting ID is
        undocumented -- is read from the user's own export and written back untouched. That's why
        this never needs to know what that ID is."""
        try:
            if not os.path.isfile(_nvpi_exe()):
                return {"ok": False, "error": "Install the tool first."}
            path = _nvpi_export()
            import xml.etree.ElementTree as ET
            profiles, root, decl = _parse_nip(path)
            name, prof = _find_game_profile(profiles)
            if not prof:
                return {"ok": False,
                        "error": "No ninja.exe profile yet — click Open and apply the settings once."}
            elem = prof["elem"]
            found = False
            for ps in elem.iter("ProfileSetting"):
                if (ps.findtext("SettingID") or "").strip() == "6701881":
                    ps.find("SettingValue").text = "1" if enable else "0"
                    found = True
            if not found:
                return {"ok": False,
                        "error": "That profile has no AO usage setting yet — set it once via Open."}
            # Import back just this one profile, so nothing else in the driver DB is rewritten.
            out = os.path.join(NVPI_DIR, "_ao_toggle.nip")
            single = ET.Element(root.tag, root.attrib)
            single.append(elem)          # ONLY this profile -- never the Base/global one
            _write_nip(out, single, decl)
            _run_elevated(_nvpi_exe(), f'-silentImport -replaceImport "{out}"', NVPI_DIR, wait_secs=90)
            cfg = load_config()
            cfg.setdefault("fixes", {}).setdefault("ssao", {})["usage"] = 1 if enable else 0
            save_config(cfg)
            return {"ok": True, "enabled": bool(enable), "profile": name}
        except PermissionError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def open_fix_tool(self, fix_id):
        """Launch the fix's helper tool (Nvidia Profile Inspector). The launcher deliberately does
        NOT write the driver profile itself: the AO *compatibility* setting ID is undocumented, and
        inventing one would mean writing an unknown setting into a driver profile. The user applies
        three clearly-listed settings in the tool instead."""
        try:
            exe = os.path.join(NVPI_DIR, "nvidiaProfileInspector.exe")
            if not os.path.isfile(exe):
                return {"ok": False, "error": "Not installed yet - click Install first."}
            # requireAdministrator manifest -> must go through the UAC prompt, not Popen (740).
            _run_elevated(exe, None, NVPI_DIR, wait_secs=0)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def uninstall_fix(self, fix_id):
        """Remove a fix's local copies again — the whole point of keeping these local is that
        they're cleanly reversible without touching Windows or Add/Remove Programs."""
        try:
            fx = FIX_DEFS.get(fix_id)
            if not fx:
                return {"ok": False, "error": f"unknown fix: {fix_id}"}
            if FIX_DEFS.get(fix_id, {}).get("kind") == "tool":
                import shutil as _sh
                if os.path.isdir(NVPI_DIR):
                    _sh.rmtree(NVPI_DIR, ignore_errors=True)
                return {"ok": True, "removed": 1,
                        "note": "Tool removed. Any AO profile you applied stays until you set "
                                "Ambient Occlusion usage back to Off in the tool or NVIDIA Control Panel."}
            dirs = _fix_target_dirs(load_config().get("game_path"))
            removed = 0
            for d in dirs:
                for name in fx["files"]:
                    for p in (os.path.join(d, name),
                              os.path.join(d, name + DISABLED_SUFFIX),
                              os.path.join(d, name + LICENSE_SUFFIX)):
                        if os.path.isfile(p):
                            try:
                                os.remove(p)
                                if p.endswith(name):
                                    removed += 1
                            except PermissionError:
                                return {"ok": False,
                                        "error": f"close the game first — it's using {name} right now."}
                            except Exception as e:
                                return {"ok": False, "error": f"{os.path.basename(p)}: {e}"}
            return {"ok": True, "removed": removed}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def check_update(self):
        """Version check, preferring the launcher's own GameBanana tool page (gamebanana.com/tools/23535)
        since a real downloadable file there is enough to drive a one-click self-update (see self_update()).
        GameBanana's "Tool" category has no Version field in the API (confirmed — Mod submissions have
        _sVersion, even when empty; Tool submissions never carry the key at all), so the version is instead
        parsed out of the uploaded zip's own filename — it needs a dotted version, e.g.
        "mini_ninjas_magic_mod_launcher_v1.7.zip", to parse unambiguously. Falls back to the Dropbox
        version.txt (manual-download only) if that file/pattern isn't found or the request fails, and to a
        Discord pointer if neither works."""
        import urllib.request, re as _re
        def tup(v): return tuple(int(x) for x in v.split("."))
        cur = tup(CURRENT_VERSION)

        try:
            req = urllib.request.Request(f"{GAMEBANANA_API}/Tool/{GAMEBANANA_TOOL_ID}/ProfilePage",
                                          headers={"User-Agent": "Mozilla/5.0"})
            d = json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8", "ignore"))
            files = d.get("_aFiles") or []
            zf = next((f for f in files if (f.get("_sFile") or "").lower().endswith(".zip")), None)
            if zf:
                # GameBanana STRIPS THE DOT from an uploaded filename: `..._v2.0.zip` is served
                # as `..._v20_6b155.zip`. This used to require a dotted version, so it never
                # matched our own releases and quietly fell through to the Dropbox version file --
                # which can only name a version, never hand over the file, so the launcher offered
                # a manual download instead of updating itself. The shared parser reads both forms.
                try:
                    if TOOLS_DIR not in sys.path:
                        sys.path.insert(0, TOOLS_DIR)
                    import app_update as _AU
                    gv0 = _AU.version_from_filename(zf.get("_sFile", ""))
                except Exception:
                    gv0 = None
                m = _re.search(r"v(\d{1,2}\.\d{1,2})", zf.get("_sFile", ""), _re.IGNORECASE)
                if gv0 or m:
                    gv = gv0 or m.group(1)
                    latest = tup(gv)
                    if latest > cur:
                        return {"status": "new", "current": CURRENT_VERSION, "latest": gv, "source": "gamebanana",
                                "download_url": zf.get("_sDownloadUrl"),
                                "url": d.get("_sProfileUrl") or f"https://gamebanana.com/tools/{GAMEBANANA_TOOL_ID}"}
                    return {"status": "latest", "current": CURRENT_VERSION}
        except Exception:
            pass

        if VERSION_FILE_URL:
            try:
                req = urllib.request.Request(VERSION_FILE_URL, headers={"User-Agent": "Mozilla/5.0"})
                txt = urllib.request.urlopen(req, timeout=8).read().decode("utf-8", "ignore")
                m = _re.search(r"(\d{1,2}\.\d{1,2})", txt)
                if m:
                    latest = tup(m.group(1))
                    if latest > cur:
                        return {"status": "new", "current": CURRENT_VERSION, "latest": m.group(1),
                                "source": "dropbox", "url": DOWNLOAD_URL}
                    return {"status": "latest", "current": CURRENT_VERSION}
            except Exception:
                pass
        return {"status": "unknown", "current": CURRENT_VERSION, "discord": DISCORD_URL}

    def update_capability(self):
        """Can this install actually replace its own .exe? Checked BEFORE offering "Update Now", so a
        user who can't self-update is pointed at a manual download instead of watching a download
        finish and then fail at the swap. The swap needs to write two files next to the exe (the
        backup and the new build), which is what fails under Program Files without admin."""
        if not getattr(sys, "frozen", False):
            return {"ok": True, "can": False,
                    "reason": "You're running from source, so there's no single .exe to replace."}
        folder = os.path.dirname(sys.executable)
        probe = os.path.join(folder, ".mnml_write_test")
        try:
            with open(probe, "wb") as f:
                f.write(b"x")
            os.remove(probe)
        except Exception:
            return {"ok": True, "can": False,
                    "reason": f"The launcher can't write to its own folder ({folder}). "
                              f"Move it somewhere like your Desktop or Documents, or download the "
                              f"new version manually."}
        try:
            free = shutil.disk_usage(folder).free
            if free < 250 * 1024 * 1024:
                return {"ok": True, "can": False,
                        "reason": f"Not enough free space on that drive "
                                  f"({free // (1024 * 1024)} MB) to download and swap the update."}
        except Exception:
            pass
        return {"ok": True, "can": True, "reason": ""}

    # -- updating from a package ------------------------------------------------------------------
    # self_update() below is the GameBanana route and it swaps the EXE only, which is enough
    # because the runtime payloads are carried inside the exe and unpacked on start. This pair is
    # the other half: install a release ZIP the user already has, applying every file in it that
    # the launcher owns -- and nothing else. What "owns" means is Tools/app_update's skeleton, the
    # same record and the same rules the Mod Studio updates through.

    def _app_update(self):
        if TOOLS_DIR not in sys.path:
            sys.path.insert(0, TOOLS_DIR)
        import app_update
        return app_update

    def update_available(self):
        """Is there an update to install, and where from?

        Three places are consulted, nearest first, because they answer slightly different
        questions: a zip link set by hand (what a test build or a hand-hosted release uses), the
        GameBanana page (the published release), and the Dropbox version file (which can only say a
        number, never hand over a file). The result names its source so the button can say where an
        update came from rather than just asserting one exists.
        """
        try:
            U = self._app_update()
            cfg = load_config()
            cur = CURRENT_VERSION
            ver_url = (cfg.get("update_version_url") or "").strip()
            zip_url = (cfg.get("update_zip_url") or "").strip()
            if zip_url:
                latest = ""
                if ver_url:
                    try:
                        latest = (U.fetch_text(ver_url) or "").split()[0]
                    except Exception:
                        latest = ""
                if not latest:
                    latest = U.version_from_filename(zip_url) or ""
                if latest and U.is_newer(latest, cur):
                    return {"ok": True, "has": True, "latest": latest, "current": cur,
                            "source": "link", "zip_url": zip_url, "installable": True}
            page = (cfg.get("gamebanana_page") or "").strip() or \
                   ("https://gamebanana.com/tools/%d" % GAMEBANANA_TOOL_ID)
            try:
                gb = U.gamebanana_latest(page, name_hint="launcher")
                best = gb.get("latest")
                if best and best.get("version") and U.is_newer(best["version"], cur):
                    return {"ok": True, "has": True, "latest": best["version"], "current": cur,
                            "source": "gamebanana", "zip_url": best.get("url"),
                            "file": best.get("file"), "size": best.get("size"),
                            "md5": best.get("md5"), "page": gb.get("page"), "installable": True}
                return {"ok": True, "has": False, "current": cur,
                        "latest": (best or {}).get("version") or cur, "source": "gamebanana",
                        "page": gb.get("page")}
            except Exception as e:
                return {"ok": True, "has": False, "current": cur, "source": "gamebanana",
                        "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_set_links(self, version_url=None, zip_url=None, page=None):
        """Remember where this install looks for updates."""
        try:
            cfg = load_config()
            for k, v in (("update_version_url", version_url), ("update_zip_url", zip_url),
                         ("gamebanana_page", page)):
                if v is not None:
                    cfg[k] = str(v).strip()
            save_config(cfg)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_plan_url(self, url=None):
        """Download an update and report what it would change -- writing nothing yet."""
        try:
            U = self._app_update()
            u = (url or "").strip()
            if not u:
                av = self.update_available()
                u = (av or {}).get("zip_url") or ""
            if not u:
                return {"ok": False, "error": "no update link to download from"}
            path = U.download(u)
            return {"ok": True, "plan": U.plan(APP_DIR, "launcher", path), "path": path}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_skeleton(self):
        """What this install records owning -- the list an update is allowed to touch."""
        try:
            U = self._app_update()
            sk = U.read_skeleton(APP_DIR, "launcher")
            return {"ok": True, "version": CURRENT_VERSION, "recorded_version": sk["version"],
                    "files": sorted(sk["files"]), "dir": APP_DIR,
                    "owns": sorted(U.APPS["launcher"]["owns"])}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_plan_file(self, path=None):
        """Read an update zip and report exactly what it would change. Writes nothing."""
        try:
            U = self._app_update()
            p = (path or "").strip()
            if not p:
                res = self._win.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False,
                                                   file_types=("Update package (*.zip)",
                                                               "All files (*.*)"))
                if not res:
                    return {"ok": False, "cancelled": True}
                p = res[0] if isinstance(res, (list, tuple)) else res
            return {"ok": True, "plan": U.plan(APP_DIR, "launcher", p), "path": p}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_apply_file(self, path=None):
        """Install a package whose plan has been shown. The running exe is moved aside, not
        overwritten -- Windows locks it -- and swept up on the next start."""
        try:
            U = self._app_update()
            p = (path or "").strip()
            if not p or not os.path.isfile(p):
                return {"ok": False, "error": "that update file is no longer there"}
            res = U.apply(APP_DIR, "launcher", p)
            if res.get("rejected"):
                return {"ok": False, "error": res["rejected"], "plan": res}
            return {"ok": not res["errors"], "plan": res,
                    "restart": bool(res["retired"]),
                    "error": "; ".join("%s: %s" % (e["path"], e["error"]) for e in res["errors"])}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def self_update(self):
        """Full auto-update: re-fetch the launcher's own GameBanana tool page, download its zip, verify
        it byte-for-byte against what GameBanana itself reports (size + MD5) before touching anything,
        extract the exe inside it, and hand off to a small batch script that waits for THIS process to
        exit, backs up the current exe, swaps in the new one, and restores the backup if the swap didn't
        leave a working exe behind. Windows won't let a running exe overwrite itself, hence the handoff.
        Only possible when frozen (a real built .exe); running from source has no single file to swap.

        Safety against a dropped connection or a full disk:
          - every network read and disk write before the swap sits inside one try/except; any failure
            (connection drop, ENOSPC, etc.) aborts cleanly and the running exe is never touched.
          - a pre-flight free-space check aborts before downloading anything if there isn't roughly 3x
            the remote file's size free on the exe's own drive (zip + extracted copy + margin).
          - the downloaded zip's size and MD5 are checked against what GameBanana reports for that exact
            file before it's ever extracted or hand off to the swap script — a truncated or corrupted
            download is rejected here, not discovered after the exe's already been replaced.
          - the update's working directory lives on the SAME drive as the running exe, so the final swap
            is an atomic same-volume rename, not a cross-volume copy that a full disk could interrupt
            mid-write.
          - the batch script backs the current exe up before swapping and restores it automatically if
            the swap doesn't leave a working exe in place, so an interruption during the handoff (the one
            step outside Python's own error handling) can't brick the app."""
        if not getattr(sys, "frozen", False):
            return {"ok": False, "error": "self-update only works in the built .exe, not when running from source"}

        def status(msg):
            try:
                self._win.evaluate_js(f'window.__updateStatus({json.dumps(msg)})')
            except Exception:
                pass

        import urllib.request, hashlib, zipfile as _zf, shutil as _sh

        cur_exe = sys.executable
        cur_dir = os.path.dirname(cur_exe)
        tmp_dir = os.path.join(cur_dir, ".mnml_update_tmp")

        # Every failure path below — not just outright exceptions — routes through this, so a rejected
        # checksum/corrupt zip/etc. never leaves a partial download sitting in the app's own folder.
        def fail(msg):
            _sh.rmtree(tmp_dir, ignore_errors=True)
            return {"ok": False, "error": msg}

        # Re-checked here, not just in the UI: nothing should download 70 MB only to discover at the
        # swap that it was never going to be allowed to write.
        cap = self.update_capability()
        if not cap.get("can"):
            return {"ok": False, "manual": True,
                    "error": cap.get("reason") or "This install can't update itself.",
                    "url": DOWNLOAD_URL}

        try:
            status("Checking for the latest build…")
            req = urllib.request.Request(f"{GAMEBANANA_API}/Tool/{GAMEBANANA_TOOL_ID}/ProfilePage",
                                          headers={"User-Agent": "Mozilla/5.0"})
            d = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "ignore"))
            files = d.get("_aFiles") or []
            zf_info = next((f for f in files if (f.get("_sFile") or "").lower().endswith(".zip")), None)
            if not zf_info or not zf_info.get("_sDownloadUrl"):
                return fail("no downloadable file found on the GameBanana tool page")
            expected_size = zf_info.get("_nFilesize")
            expected_md5  = (zf_info.get("_sMd5Checksum") or "").lower()
            download_url  = zf_info["_sDownloadUrl"]

            if expected_size:
                free = _sh.disk_usage(cur_dir).free
                if free < expected_size * 3:
                    return fail("not enough free disk space "
                                f"(need ~{expected_size * 3 // 1024 // 1024} MB free, have {free // 1024 // 1024} MB)")

            # Clean up any stale attempt from a previous run before starting a fresh one.
            _sh.rmtree(tmp_dir, ignore_errors=True)
            os.makedirs(tmp_dir, exist_ok=True)

            status("Downloading update…")
            zip_path = os.path.join(tmp_dir, "update.zip")
            req = urllib.request.Request(download_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=90) as resp, open(zip_path, "wb") as f:
                _sh.copyfileobj(resp, f)

            status("Verifying download…")
            actual_size = os.path.getsize(zip_path)
            if expected_size and actual_size != expected_size:
                return fail(f"download incomplete ({actual_size} of {expected_size} bytes) — "
                            "check your connection and try again")
            if expected_md5:
                h = hashlib.md5()
                with open(zip_path, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                if h.hexdigest().lower() != expected_md5:
                    return fail("downloaded file failed checksum verification — "
                                "try again (it may have been corrupted in transit)")

            status("Extracting…")
            extract_dir = os.path.join(tmp_dir, "extracted")
            with _zf.ZipFile(zip_path) as z:
                bad = z.testzip()
                if bad:
                    return fail(f"downloaded archive is corrupt ({bad})")
                z.extractall(extract_dir)

            cur_name = os.path.basename(cur_exe)
            new_exe = None
            for root, _, fnames in os.walk(extract_dir):
                for fn in fnames:
                    if fn.lower() == cur_name.lower():
                        new_exe = os.path.join(root, fn)
                        break
                if new_exe:
                    break
            if not new_exe:
                for root, _, fnames in os.walk(extract_dir):
                    for fn in fnames:
                        if fn.lower().endswith(".exe") and "launcher" in fn.lower():
                            new_exe = os.path.join(root, fn)
                            break
                    if new_exe:
                        break
            if not new_exe:
                return fail("couldn't find the launcher .exe inside the downloaded update")
            # A real build is tens of MB — a near-empty file means something's wrong despite the checks
            # above, so refuse to hand it to the swap script.
            if os.path.getsize(new_exe) < 5 * 1024 * 1024:
                return fail("the extracted .exe looks too small to be a real build — aborting")

            status("Restarting to finish updating…")
            pid = os.getpid()
            # A distinctive suffix, not the plain ".bak" people tend to name their own manual backups
            # (this exact folder already had one lying around when this was tested) — collide with that
            # and the self-updater would silently overwrite someone's real backup.
            backup_exe = cur_exe + ".mnml_preupdate.bak"
            bat_path = os.path.join(tmp_dir, "apply_update.bat")
            with open(bat_path, "w") as f:
                f.write(
                    "@echo off\r\n"
                    ":wait\r\n"
                    f'tasklist /FI "PID eq {pid}" 2>NUL | find "{pid}" >NUL\r\n'
                    "if %errorlevel%==0 (\r\n"
                    "  timeout /t 1 /nobreak >nul\r\n"
                    "  goto wait\r\n"
                    ")\r\n"
                    f'move /Y "{cur_exe}" "{backup_exe}" >NUL 2>&1\r\n'
                    f'if not exist "{backup_exe}" goto cleanup\r\n'
                    f'move /Y "{new_exe}" "{cur_exe}" >NUL 2>&1\r\n'
                    f'if exist "{cur_exe}" (\r\n'
                    f'  del /Q "{backup_exe}" >NUL 2>&1\r\n'
                    ") else (\r\n"
                    f'  move /Y "{backup_exe}" "{cur_exe}" >NUL 2>&1\r\n'
                    ")\r\n"
                    f'start "" "{cur_exe}"\r\n'
                    ":cleanup\r\n"
                    f'rmdir /S /Q "{tmp_dir}" >NUL 2>&1\r\n'
                )
            subprocess.Popen(["cmd", "/c", bat_path], creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True)
            threading.Timer(0.5, lambda: os._exit(0)).start()
            return {"ok": True}
        except Exception as e:
            return fail(str(e))

    def gamebanana_list(self):
        """Fetch the Mini Ninjas submission feed from GameBanana's public API (no auth needed) and
        return just the actual mods (GameBanana also lists "Tool" submissions in the same feed — that's
        where this project's own Mod Studio/Mod Launcher are listed — so those are filtered out; this
        panel is for browsing content to install, not re-discovering ourselves)."""
        import urllib.request
        url = f"{GAMEBANANA_API}/Game/{GAMEBANANA_GAME_ID}/Subfeed"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            data = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "ignore"))
        except Exception as e:
            return {"ok": False, "error": str(e)}
        # Map GameBanana mod id -> local filename for links whose file is still actually present,
        # so a browse row can offer Uninstall instead of Install once it's been fetched.
        gb_links = _load_gb_links()
        installed_by_id = {}
        for fn, info in gb_links.items():
            if info.get("id") is not None and os.path.isfile(os.path.join(MODS_DIR, fn)):
                installed_by_id[info["id"]] = fn
        # Preset packs never land in mods/ or gb_links — they're imported into shaders/ — so without
        # this a downloaded preset kept showing "Install", as if it had never been fetched. The
        # GameBanana id is already inside each preset's zip, so no extra bookkeeping is needed.
        presets_by_id = {}
        for pnm, p in (_load_presets().get("presets") or {}).items():
            pid = (p.get("gb") or {}).get("id")
            if pid is not None:
                presets_by_id.setdefault(pid, []).append(pnm)

        items = []
        records = data.get("_aRecords", data) if isinstance(data, dict) else data
        try:
            for rec in records:
                if rec.get("_sModelName") != "Mod":
                    continue   # skip Tools (incl. this project's own listings)
                thumb = None
                media = (rec.get("_aPreviewMedia") or {}).get("_aImages") or []
                if media:
                    im = media[0]
                    fn = im.get("_sFile220") or im.get("_sFile100") or im.get("_sFile")
                    if im.get("_sBaseUrl") and fn:
                        thumb = im["_sBaseUrl"] + "/" + fn
                submitter = rec.get("_aSubmitter") or {}
                cat = rec.get("_aRootCategory") or {}
                items.append({
                    "id": rec.get("_idRow"),
                    "name": rec.get("_sName"),
                    # GameBanana's own category for this submission ("Shaders", "Other/Misc", …).
                    # The Browse filters are built from whatever comes back rather than a hardcoded
                    # list, so a new category on the site appears here without a launcher update.
                    "category": cat.get("_sName") or "",
                    "author": submitter.get("_sName"),
                    "profile_url": rec.get("_sProfileUrl"),
                    "thumb": thumb,
                    "views": rec.get("_nViewCount"),
                    "version": rec.get("_sVersion"),
                    "has_files": bool(rec.get("_bHasFiles")),
                    "date_added": rec.get("_tsDateAdded"),
                    "installed_filename": installed_by_id.get(rec.get("_idRow")),
                    "installed_presets": presets_by_id.get(rec.get("_idRow")) or [],
                })
        except Exception as e:
            return {"ok": False, "error": str(e)}
        _enrich_gamebanana_stats(items)
        return {"ok": True, "items": items}

    def gamebanana_install(self, mod_id):
        """Download a GameBanana mod's first .zip file straight into mods/. GameBanana's per-mod
        ProfilePage lists real files with direct download URLs (gamebanana.com/dl/<id>) distinct from
        the mod-level download URL (which is a redirect/chooser page, not raw bytes). Only .zip files
        are supported — the launcher can't unpack other archive formats."""
        import urllib.request
        url = f"{GAMEBANANA_API}/Mod/{mod_id}/ProfilePage"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            data = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "ignore"))
        except Exception as e:
            return {"ok": False, "error": str(e)}
        files = data.get("_aFiles") or []
        zf = next((f for f in files if (f.get("_sFile") or "").lower().endswith(".zip")), None)
        # Shading presets are small JSON, so they're often uploaded bare rather than zipped. Such a
        # file is ONLY useful if it really is presets — the mods/ folder holds zips, so a stray .json
        # dropped in there would just show up as a junk entry that can't install.
        presets_only = zf is None
        if not zf:
            zf = next((f for f in files if (f.get("_sFile") or "").lower()
                       .endswith((PRESET_EXT, ".json"))), None)
        if not zf:
            return {"ok": False, "error": "no .zip file on this mod — open its GameBanana page to download manually",
                     "profile_url": data.get("_sProfileUrl")}
        try:
            req = urllib.request.Request(zf["_sDownloadUrl"], headers={"User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=30).read()
        except Exception as e:
            return {"ok": False, "error": f"download failed: {e}"}
        # A shading-preset pack isn't a mod: it has nothing to install into the game, so it goes
        # straight into the presets file and shows up in the SHADERS tab instead of the mods list.
        gb_author = (data.get("_aSubmitter") or {}).get("_sName", "")
        pack = _presets_from_bytes(raw)
        if pack is not None:
            img, ext = pack["preview"], pack["preview_ext"]
            if not img:
                img, ext = _fetch_gb_thumb(data)      # no preview.png in the zip -> use GB's image
            res = _import_presets(pack["obj"], fallback_author=gb_author,
                                  source=data.get("_sProfileUrl", ""),
                                  gb={"id": mod_id, "name": data.get("_sName", ""),
                                      "submitter": gb_author,
                                      "description": _plain_desc(data),
                                      "url": data.get("_sProfileUrl", "")},
                                  preview=img, preview_ext=ext)
            if not res["added"]:
                return {"ok": True, "kind": "presets", "added": [],
                        "name": data.get("_sName", ""), "author": gb_author}
            return {"ok": True, "kind": "presets", "added": res["added"],
                    "renamed": res["renamed"], "name": data.get("_sName", ""),
                    "author": gb_author}

        if presets_only:
            return {"ok": False,
                    "error": "that .json isn't a shading preset, and there's no .zip to install — "
                             "open its GameBanana page to download manually",
                    "profile_url": data.get("_sProfileUrl")}

        safe = os.path.basename(zf["_sFile"])
        dest = os.path.join(MODS_DIR, safe)
        if os.path.isfile(dest):
            base, ext = os.path.splitext(safe)
            safe = f"{base}_gb{mod_id}{ext}"
            dest = os.path.join(MODS_DIR, safe)
        try:
            os.makedirs(MODS_DIR, exist_ok=True)
            with open(dest, "wb") as f:
                f.write(raw)
            links = _load_gb_links()
            links[safe] = {"id": mod_id, "profile_url": data.get("_sProfileUrl", ""),
                           "name": data.get("_sName", ""),
                           "author": (data.get("_aSubmitter") or {}).get("_sName", "")}
            _save_gb_links(links)
            _embed_gb_thumb(dest, data)
            return {"ok": True, "filename": safe}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def launch(self, game_path, enabled_paths, install_hash, shader=None):
        threading.Thread(
            target=self._do_launch,
            args=(game_path, enabled_paths, install_hash, shader or {}),
            daemon=True
        ).start()

    def _do_launch(self, game_path, enabled_paths, install_hash, shader):
        def status(msg):
            self._win.evaluate_js(f'window.__status({json.dumps(msg)})')

        def _menu_for(where):
            """Write the custom-levels menu into the copy that is about to run, so it lists the
            levels THAT copy has. Called at each launch site, after any install.

            The enabled list comes from the UI's own argument rather than the config file: it is
            full paths, and it is what this launch is actually installing.
            """
            try:
                note = apply_custom_levels_menu(where,
                                                bool(shader.get("enable_custom_levels_menu")),
                                                enabled_paths)
                if note:
                    status(note)
            except Exception as e:
                status(f"custom levels menu: {e}")

        try:
            # With "a second copy" on, a running game is the POINT -- closing it would make the
            # second launch a replacement rather than a second window.
            if shader.get("allow_second_instance"):
                status("Leaving the running game alone (second copy allowed)...")
            elif _kill_running_game():
                status("Closed running game...")
            # test_level is the launcher's own default custom level: the one `load test_level`
            # opens, and the template Mod Studio clones for every scene it makes. Create it here if
            # it is missing rather than expecting anyone to mint it by hand.
            try:
                if not test_level_present(game_path):
                    status("Creating test_level...")
                    make_test_level(game_path)
            except Exception as e:
                status(f"test_level could not be created: {e}")
            # The game's own main menu is written for the copy that is ABOUT TO BE LAUNCHED, at
            # each launch site below (_menu_for) -- not here. Mods install into ModdedGame, so the
            # real game knows nothing about their levels, and patching before the bake meant the
            # menu was built from the wrong level list and then mirrored over the right one.
            mod_options = load_config().get("mod_options", {})
            # .tpf mods aren't file-patched (see project_mini_ninjas_texmod_tpf.md) — they're live
            # runtime injection via _spawn_runtime_hooks, so they never factor into the install/bake
            # pipeline (needs_install, the hash cache, install_mods) at all, only zip mods do. A
            # plain .zip that just wraps a .tpf (common for GameBanana/manual downloads) counts as
            # a .tpf here too — Tools/tpf_reader.read_tpf() unwraps it transparently downstream.
            tpf_paths = [p for p in enabled_paths
                         if p.lower().endswith(".tpf") or _zip_tpf_entry(p) is not None]
            zip_paths = [p for p in enabled_paths if p not in tpf_paths]
            needs_install = bool(zip_paths) or shader.get('disable_lod')
            if not needs_install:
                _menu_for(game_path)
                status("Launching...")
                exe = os.path.join(game_path, "ninja.exe")
                if not _spawn_runtime_hooks(shader, exe, game_path, tpf_paths):
                    _launch_exe(exe, game_path)
                status("")
                self._win.evaluate_js('window.__launchEnable()')
                return

            cur_hash = _mods_hash(zip_paths, shader, mod_options)
            if is_installed() and cur_hash == install_hash:
                # Re-apply the main.ini keys even on the cached path. They are a few lines of text,
                # and gating them behind a fresh install meant a newly added key (DisableCharacterLOD)
                # never reached an already-installed copy.
                if shader.get('disable_lod'):
                    try:
                        _apply_lod_patch(MODDED_DIR, status)
                    except Exception:
                        pass
                _menu_for(MODDED_DIR)
                status("Launching...")
                exe = os.path.join(MODDED_DIR, "ninja.exe")
                if not _spawn_runtime_hooks(shader, exe, MODDED_DIR, tpf_paths):
                    _launch_exe(exe, MODDED_DIR)
                status("")
                self._win.evaluate_js('window.__launchEnable()')
                return

            install_mods(game_path, zip_paths, status, mod_options)
            _menu_for(MODDED_DIR)

            if shader.get('disable_lod'):
                if not _has_hbm():
                    status("LOD patch skipped — Tools/HBM_GMSTool not found")
                else:
                    try:
                        n = _apply_lod_patch(MODDED_DIR, status)
                        status(f"LOD: {n} objects patched")
                    except Exception as e:
                        status(f"LOD patch error: {e}")

            cfg = load_config()
            cfg["install_hash"] = cur_hash
            save_config(cfg)
            self._win.evaluate_js(f'window.__installDone({json.dumps(cur_hash)})')
            status("")
            exe = os.path.join(MODDED_DIR, "ninja.exe")
            if not _spawn_runtime_hooks(shader, exe, MODDED_DIR, tpf_paths):
                _launch_exe(exe, MODDED_DIR)

        except Exception as e:
            status(f"Error: {e}")
            self._win.evaluate_js('window.__launchEnable()')


# ── HTML ──────────────────────────────────────────────────────────────────────
HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
html,body{width:100%;height:100%;overflow:hidden;
  font-family:'Segoe UI',system-ui,sans-serif;background:#000}

/* ── Slideshow ── */
.bg{position:fixed;inset:0;background-size:cover;background-position:center;
  transition:opacity 1.4s ease;z-index:0;
  filter:blur(var(--bg-blur,0px));transform:scale(var(--bg-scale,1))}
/* dim layer over the wallpaper, under the whole app shell */
#bgdim{position:fixed;inset:0;z-index:0;pointer-events:none;background:#000;
  opacity:var(--bg-dim,0)}

/* ── App shell ── */
#app{position:fixed;inset:0;display:flex;flex-direction:column;z-index:1}

/* ── Top bar ── */
#top{display:flex;align-items:center;padding:10px 18px;flex-shrink:0;
  background:rgba(0,0,0,.28);backdrop-filter:blur(calc(18px * var(--glass,1)));
  -webkit-backdrop-filter:blur(calc(18px * var(--glass,1)));
  border-bottom:1px solid rgba(255,255,255,.07)}
#logo{height:54px;width:auto}
/* #whoami takes the margin-left:auto so it sits just left of the gear; the button keeps a fixed
   gap. Empty (no name set) it collapses to nothing and the header looks exactly as before. */
#whoami{margin-left:auto;color:rgba(255,255,255,.42);font-size:12px;
  max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#gear{margin-left:14px;background:rgba(255,255,255,.07);
  border:1px solid rgba(255,255,255,.13);color:rgba(255,255,255,.65);
  padding:6px 14px;border-radius:5px;cursor:pointer;font-size:13px;
  transition:background .15s,color .15s}
#gear:hover{background:rgba(255,255,255,.15);color:#fff}

/* ── Content ── */
#content{flex:1;display:flex;flex-direction:column;padding:14px 18px;
  overflow:hidden;min-height:0;gap:8px}

/* no-path state */
#no-path{flex:1;display:flex;align-items:center;justify-content:center;
  color:rgba(255,255,255,.5);font-size:16px;text-align:center;line-height:2}
#no-path em{color:rgba(255,255,255,.85);font-style:normal;font-weight:600}

/* ── Tab nav ── */
#tab-bar{display:flex;gap:4px;flex-shrink:0}
/* version / update chip, pushed to the right end of the tab row. Quieter than a tab when you're up
   to date; only lights up when there's actually something to do. */
#navupdwrap{margin-left:auto;display:flex;gap:6px;align-items:stretch;flex:0 0 auto}
#navupd{background:rgba(0,0,0,.18);backdrop-filter:blur(calc(14px * var(--glass,1)));
  -webkit-backdrop-filter:blur(calc(14px * var(--glass,1)));border:1px solid rgba(255,255,255,.07);
  border-radius:6px;color:rgba(255,255,255,.32);font-size:11px;font-weight:600;
  letter-spacing:.04em;padding:0 12px;cursor:default;white-space:nowrap}
#navupd.act{color:rgba(120,220,140,.95);border-color:rgba(120,220,140,.35);
  background:rgba(120,220,140,.10);cursor:pointer}
#navupd.act:hover{background:rgba(120,220,140,.19)}
#navupd.warn{color:rgba(255,190,110,.9);border-color:rgba(255,190,110,.3);cursor:pointer}
/* the update button: same shape as the chip, but it is an action, so it is coloured like one */
#navupdgo{border-radius:6px;font-size:11px;font-weight:700;letter-spacing:.04em;
  padding:0 12px;white-space:nowrap;cursor:pointer;
  color:rgba(120,220,140,.98);border:1px solid rgba(120,220,140,.45);
  background:rgba(120,220,140,.14)}
#navupdgo:hover{background:rgba(120,220,140,.26)}
#navupdgo:disabled{opacity:.6;cursor:default}
.tab{background:rgba(0,0,0,.18);backdrop-filter:blur(calc(14px * var(--glass,1)));
  -webkit-backdrop-filter:blur(calc(14px * var(--glass,1)));
  border:1px solid rgba(255,255,255,.07);border-radius:6px;
  color:rgba(255,255,255,.4);font-size:12px;font-weight:700;
  letter-spacing:.07em;text-transform:uppercase;
  padding:6px 18px;cursor:pointer;transition:background .15s,color .15s;position:relative}
.tab:hover{background:rgba(255,255,255,.08);color:rgba(255,255,255,.75)}
.tab-dot{display:none;position:absolute;top:5px;right:6px;width:7px;height:7px;border-radius:50%;
  background:#e8bd6a;box-shadow:0 0 7px rgba(232,189,106,.95);animation:dotpulse 1.8s ease-in-out infinite}
@keyframes dotpulse{0%,100%{opacity:1}50%{opacity:.45}}
.tab.active{background:rgba(255,255,255,.1);
  border-color:rgba(255,255,255,.18);color:#fff}

/* ── Tab body ── */
#tab-body{flex:1;display:flex;min-height:0}

/* panels */
#mods-panel,#browse-panel,#shader-panel,#shaders-panel,#fixes-panel,#updates-panel,#socials-panel{flex:1;display:flex;flex-direction:column;min-height:0;
  background:rgba(0,0,0,.18);backdrop-filter:blur(calc(14px * var(--glass,1)));
  -webkit-backdrop-filter:blur(calc(14px * var(--glass,1)));
  border:1px solid rgba(255,255,255,.07);border-radius:8px;overflow:hidden}
.mhdr{display:flex;align-items:center;padding:7px 14px;flex-shrink:0;
  border-bottom:1px solid rgba(255,255,255,.05);
  color:rgba(255,255,255,.4);font-size:11px;font-weight:700;
  letter-spacing:.08em;text-transform:uppercase}
.mhdr button{margin-left:auto;background:none;border:none;
  color:rgba(255,255,255,.3);font-size:11px;cursor:pointer;
  text-decoration:underline;text-underline-offset:2px}
.mhdr button:hover{color:rgba(255,255,255,.7)}
#modfilter,#gbcats,#shaderfilter{display:flex;align-items:center;gap:6px;padding:8px 14px;
  flex-shrink:0;border-bottom:1px solid rgba(255,255,255,.05)}
#shadercount{margin-left:auto;color:rgba(255,255,255,.3);font-size:11px}
/* the category row is built from the feed, so it collapses entirely when there's nothing to filter */
#gbcats{flex-wrap:wrap;row-gap:6px}
#gbcats:empty{display:none}
.fbtn{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.09);
  color:rgba(255,255,255,.5);padding:4px 12px;border-radius:20px;cursor:pointer;
  font-size:11.5px;transition:background .15s,color .15s,border-color .15s}
.fbtn:hover{background:rgba(255,255,255,.11);color:rgba(255,255,255,.8)}
.fbtn.on{background:rgba(255,255,255,.15);border-color:rgba(255,255,255,.22);color:#fff}
#modcount{margin-left:auto;color:rgba(255,255,255,.3);font-size:11px}
#mlist{flex:1;overflow-y:auto;min-height:0}
#mlist::-webkit-scrollbar{width:5px}
#mlist::-webkit-scrollbar-thumb{background:rgba(255,255,255,.12);border-radius:3px}
.mrow{display:flex;align-items:center;gap:10px;padding:8px 14px;
  border-bottom:1px solid rgba(255,255,255,.04);cursor:pointer;
  transition:background .12s}
.mrow:hover{background:rgba(255,255,255,.05)}
.mrow input{flex-shrink:0;width:14px;height:14px;cursor:pointer;accent-color:#4caf50}
.mthumb{flex-shrink:0;width:28px;height:28px;border-radius:5px;object-fit:cover;background:rgba(255,255,255,.06)}
.mname{color:rgba(255,255,255,.88);font-size:13px;font-weight:600}
.mdesc{color:rgba(255,255,255,.35);font-size:11px;margin-top:1px}
.mver{color:rgba(255,255,255,.35);font-weight:400;font-size:12px}
.marr{display:flex;flex-direction:column;gap:2px;margin-left:auto;flex-shrink:0}
.marr button{background:rgba(255,255,255,.07);border:none;
  color:rgba(255,255,255,.4);font-size:9px;width:20px;height:16px;
  border-radius:3px;cursor:pointer}
.marr button:hover{background:rgba(255,255,255,.18);color:#fff}
#nomods{color:rgba(255,255,255,.25);font-size:13px;text-align:center;padding:24px}

/* ── Bottom bar ── */
#bot{display:flex;align-items:center;padding:10px 18px;flex-shrink:0;gap:12px;
  background:rgba(0,0,0,.28);backdrop-filter:blur(calc(18px * var(--glass,1)));
  -webkit-backdrop-filter:blur(calc(18px * var(--glass,1)));
  border-top:1px solid rgba(255,255,255,.07)}
#status{flex:1;color:rgba(255,255,255,.35);font-size:12px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#launch{background:#276b0d;color:#fff;border:none;border-radius:5px;
  padding:9px 28px;font-size:14px;font-weight:700;font-family:Georgia,serif;
  cursor:pointer;letter-spacing:.03em;transition:background .15s;flex-shrink:0}
#launch:hover:not(:disabled){background:#1a4d08}
#launch:disabled{background:rgba(255,255,255,.07);
  color:rgba(255,255,255,.2);cursor:default}

/* ── Settings modal ── */
#soverlay{display:none;position:fixed;inset:0;
  background:rgba(0,0,0,.55);backdrop-filter:blur(calc(8px * var(--glass,1)));
  z-index:50;align-items:center;justify-content:center}
#soverlay.open{display:flex}
#sbox{background:rgba(14,14,14,.96);border:1px solid rgba(255,255,255,.1);
  border-radius:10px;padding:28px;width:490px;
  backdrop-filter:blur(calc(24px * var(--glass,1)))}
#sbox h2{color:#ddd;font-size:15px;margin-bottom:18px}
.lbl{color:rgba(255,255,255,.45);font-size:12px;display:block;margin-bottom:4px}
.prow{display:flex;gap:6px}
.prow input{flex:1;background:rgba(255,255,255,.06);
  border:1px solid rgba(255,255,255,.1);border-radius:4px;
  color:#ddd;padding:7px 10px;font-family:Consolas,monospace;font-size:12px}
.prow input:focus{outline:none;border-color:rgba(255,255,255,.28)}
.sbtn{background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.1);
  color:#bbb;border-radius:4px;padding:7px 12px;font-size:12px;cursor:pointer}
.sbtn:hover{background:rgba(255,255,255,.15)}
.sprimary{background:#276b0d;color:#fff;border:none;border-radius:4px;
  padding:7px 18px;font-size:13px;font-weight:700;cursor:pointer}
.sprimary:hover{background:#1a4d08}
.sfooter{display:flex;justify-content:flex-end;gap:8px;margin-top:20px}
.sdanger{background:#8a2020;color:#fff;border:none;border-radius:4px;
  padding:7px 18px;font-size:13px;font-weight:700;cursor:pointer}
.sdanger:hover{background:#a52828}

/* ── Mod badges, context menu, generic modal ── */
.mbadge{display:inline-block;font-size:10px;font-weight:700;letter-spacing:.02em;
  padding:1px 6px;border-radius:3px;margin-left:5px;vertical-align:middle;
  background:rgba(255,255,255,.09);color:rgba(255,255,255,.5)}
.mbadge.cmd{background:rgba(45,111,160,.28);color:#8fc4ea}
.mbadge.cmd.off{background:rgba(255,255,255,.06);color:rgba(255,255,255,.3)}
.mbadge.newer{background:rgba(214,154,52,.28);color:#e8bd6a}
.abt{display:grid;grid-template-columns:auto 1fr;gap:7px 16px;align-items:baseline}
.abt-k{color:rgba(255,255,255,.4);font-size:12px;white-space:nowrap}
.abt-v{color:#fff;font-size:13px;text-align:right}
.abt-desc{margin-top:14px;padding-top:12px;border-top:1px solid rgba(255,255,255,.08);color:rgba(255,255,255,.6);font-size:12px;line-height:1.5}
.abt-warn{margin-top:12px;color:#e8bd6a;font-size:12px;line-height:1.45}
body.dragging::after{content:"Drop mod .zip to add";position:fixed;inset:0;z-index:200;
  display:flex;align-items:center;justify-content:center;font-size:20px;font-weight:700;color:#fff;
  background:rgba(39,107,13,.35);border:3px dashed rgba(255,255,255,.6);pointer-events:none}
.ctxmenu{display:none;position:fixed;z-index:60;min-width:196px;padding:5px;
  background:rgba(22,22,22,.98);border:1px solid rgba(255,255,255,.12);
  border-radius:8px;box-shadow:0 8px 28px rgba(0,0,0,.5);backdrop-filter:blur(calc(18px * var(--glass,1)))}
.ctxmenu.open{display:block}
.ctxmenu button{display:block;width:100%;text-align:left;background:none;border:none;
  color:#ccc;padding:8px 12px;font-size:12.5px;border-radius:5px;cursor:pointer}
.ctxmenu button:hover{background:rgba(255,255,255,.09)}
.ctxmenu button.danger{color:#e88}
.ctxmenu button.danger:hover{background:rgba(138,32,32,.35)}
.ctxmenu .sep{height:1px;margin:4px 6px;background:rgba(255,255,255,.08)}
.ctxmenu .mlabel{padding:6px 12px 3px;font-size:10px;text-transform:uppercase;
  letter-spacing:.05em;color:rgba(255,255,255,.3)}
.modal-ov{display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);
  backdrop-filter:blur(calc(8px * var(--glass,1)));z-index:70;align-items:center;justify-content:center}
.modal-ov.open{display:flex}
.modal-box{background:rgba(14,14,14,.96);border:1px solid rgba(255,255,255,.1);
  border-radius:10px;padding:28px;backdrop-filter:blur(calc(24px * var(--glass,1)))}
.modal-box h2{color:#ddd;font-size:15px;margin-bottom:16px}
.ck{display:flex;align-items:center;gap:8px;color:#bbb;font-size:12.5px;
  margin-bottom:12px;cursor:pointer}
.ck input{width:15px;height:15px;accent-color:#4caf50;cursor:pointer}
.zoomrow{display:flex;align-items:center;gap:8px}
.zoomrow .sbtn{width:30px;padding:6px 0;text-align:center;font-size:15px;line-height:1}
#zoomval{min-width:42px;text-align:center;color:#ddd;font-size:12.5px}
.setsec{display:flex;align-items:center;gap:10px;margin-top:20px}
.setsec-t{color:rgba(255,255,255,.75);font-size:11px;font-weight:700;letter-spacing:.09em;
  text-transform:uppercase}
.sbtn.tiny{margin-left:auto;font-size:10.5px;padding:3px 9px}
#fxpanel{display:none;margin-top:10px;padding:12px;border-radius:8px;
  background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.09)}
#fxpanel.open{display:block}
.fxlab{color:rgba(255,255,255,.35);font-size:10px;font-weight:700;letter-spacing:.08em;
  text-transform:uppercase;margin-bottom:7px}
.fxpresets{display:flex;flex-wrap:wrap;gap:6px}
.fxp{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.1);border-radius:20px;
  color:rgba(255,255,255,.6);font-size:11px;padding:4px 11px;cursor:pointer}
.fxp:hover{background:rgba(255,255,255,.13);color:#fff}
.fxtoggles{display:flex;flex-direction:column;gap:5px}
.fxt{display:flex;align-items:center;gap:8px;color:rgba(255,255,255,.6);font-size:12px;cursor:pointer}
.lbl.fxl{margin-top:14px}
.lbl.fxl.off,.prow.off{opacity:.4}
.prow.off .srange{pointer-events:none}
.srange{flex:1;accent-color:rgba(140,200,255,.85);height:22px;cursor:pointer;min-width:0}
.rngval{min-width:44px;text-align:right;color:rgba(255,255,255,.5);font-size:11px;
  font-variant-numeric:tabular-nums}
.zoomhint{color:rgba(255,255,255,.35);font-size:11px;margin-left:auto}
#ctext{width:100%;height:200px;resize:vertical;box-sizing:border-box;
  background:rgba(0,0,0,.35);border:1px solid rgba(255,255,255,.12);border-radius:5px;
  color:#dfe6df;padding:10px 12px;font-family:Consolas,monospace;font-size:12.5px;line-height:1.5}
#ctext:focus{outline:none;border-color:rgba(255,255,255,.28)}
.chint{color:rgba(255,255,255,.35);font-size:11px;margin-top:8px;line-height:1.45}

/* ── Shader panel rows ── */
#slist,#flist{flex:1;overflow-y:auto;min-height:0}
#slist::-webkit-scrollbar,#flist::-webkit-scrollbar{width:5px}
#slist::-webkit-scrollbar-thumb,#flist::-webkit-scrollbar-thumb{background:rgba(255,255,255,.12);border-radius:3px}
.shader-row{display:flex;align-items:flex-start;gap:12px;padding:14px 16px;
  border-bottom:1px solid rgba(255,255,255,.04)}
.shader-row input[type=checkbox]{flex-shrink:0;margin-top:2px;width:15px;height:15px;
  cursor:pointer;accent-color:#4caf50}
.shader-row label{cursor:pointer;flex:1}
.tool-run{flex-shrink:0;margin-top:1px;background:#2d5a86;color:#fff;border:none;border-radius:4px;
  padding:4px 12px;font-size:12px;font-weight:700;cursor:pointer}
.tool-run:hover{background:#3a6fa0}
.tool-run:disabled{opacity:.5;cursor:default}
.shader-row label.disabled{cursor:default;opacity:.35}
.srow-name{color:rgba(255,255,255,.88);font-size:13px;font-weight:600}
.srow-desc{color:rgba(255,255,255,.4);font-size:11px;margin-top:3px;line-height:1.6}
/* credit sits beside the preset name, quiet enough not to compete with it */
.byline{color:rgba(255,255,255,.34);font-size:11px;font-weight:400;margin-left:8px}
.pthumb{width:64px;height:36px;object-fit:cover;border-radius:4px;flex-shrink:0;
  border:1px solid rgba(255,255,255,.09);background:rgba(255,255,255,.04);cursor:pointer}
/* empty slot doubles as the "add an image" button, so every preset has the same footprint */
.pthumb.empty{color:rgba(255,255,255,.28);font-size:15px;line-height:1;padding:0;
  border-style:dashed;transition:color .15s,border-color .15s}
.pthumb.empty:hover{color:rgba(255,255,255,.65);border-color:rgba(255,255,255,.25)}
.gblink{color:rgba(140,190,255,.75);text-decoration:none}
.gblink:hover{text-decoration:underline}
.srow-warn{color:rgba(255,180,50,.7);font-size:11px;margin-top:4px}
.srow-status{color:rgba(255,255,255,.5);font-size:11px;margin-top:4px}
.fpsopts{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin-top:6px;
  color:rgba(255,255,255,.45);font-size:11px}
.fpsopts label{display:flex;align-items:center;gap:4px;cursor:pointer}
.fpsopts input{width:12px;height:12px;accent-color:#4caf50;cursor:pointer}
.fixnote{color:rgba(255,255,255,.4);font-size:11.5px;line-height:1.5;padding:12px 16px 0}
.fixnote b{color:rgba(255,255,255,.7)}
#changelog,#socials{flex:1;overflow-y:auto;min-height:0;padding:14px 16px}
#changelog::-webkit-scrollbar,#socials::-webkit-scrollbar{width:5px}
#changelog::-webkit-scrollbar-thumb,#socials::-webkit-scrollbar-thumb{background:rgba(255,255,255,.12);border-radius:3px}
/* one release per block, separated by a rule. The `+` means the newest entry has no line above
   it, so the list starts clean instead of with a stray divider. */
.cl-entry + .cl-entry{margin-top:24px;padding-top:22px;border-top:1px solid rgba(255,255,255,.09)}
.cl-ver{display:flex;align-items:center;gap:9px;color:#fff;font-size:16px;font-weight:700;
  letter-spacing:.005em;margin-bottom:13px}
.cl-ver::before{content:"";width:3px;height:16px;border-radius:2px;flex-shrink:0;
  background:rgba(140,200,255,.85)}
.cl-group{color:rgba(140,200,255,.75);font-size:10px;font-weight:700;letter-spacing:.1em;
  text-transform:uppercase;margin:14px 0 6px}
.cl-entry .cl-group:first-of-type{margin-top:0}
.cl-empty{color:rgba(255,255,255,.4);font-size:12px;padding:14px 2px;line-height:1.7}
#changelog ul{margin:0;padding-left:18px}
#changelog li{color:rgba(255,255,255,.55);font-size:12px;line-height:1.75;margin-bottom:2px}
#changelog b{color:rgba(255,255,255,.85)}
#changelog code{background:rgba(255,255,255,.08);border-radius:3px;padding:1px 5px;font-size:11px;
  color:rgba(140,200,255,.9);font-family:Consolas,monospace}
.soc-row{display:flex;align-items:center;gap:12px;padding:12px 14px;margin-bottom:10px;cursor:pointer;
  background:rgba(255,255,255,.03);border:1px solid rgba(255,255,255,.06);border-radius:8px;
  transition:background .12s,border-color .12s}
.soc-row:hover{background:rgba(255,255,255,.07);border-color:rgba(255,255,255,.14)}
.soc-ico{flex-shrink:0;width:34px;height:34px;border-radius:8px;display:flex;align-items:center;
  justify-content:center;color:#fff;font-weight:800;font-size:16px}
.soc-name{color:rgba(255,255,255,.9);font-size:13px;font-weight:600}
.soc-sub{color:rgba(255,255,255,.4);font-size:11px;margin-top:2px}

/* ── GameBanana browse panel ── */
.gbsearch{padding:10px 14px 0;flex-shrink:0}
.gbsearch input{width:100%;box-sizing:border-box;background:rgba(255,255,255,.06);
  border:1px solid rgba(255,255,255,.1);border-radius:6px;color:#ddd;
  padding:7px 10px;font-size:12.5px;font-family:inherit}
.gbsearch input::placeholder{color:rgba(255,255,255,.3)}
.gbsearch input:focus{outline:none;border-color:rgba(255,255,255,.28)}
#gblist{flex:1;overflow-y:auto;min-height:0;padding:10px 12px}
#gblist::-webkit-scrollbar{width:5px}
#gblist::-webkit-scrollbar-thumb{background:rgba(255,255,255,.12);border-radius:3px}
.gbrow{display:flex;align-items:center;gap:12px;padding:10px;margin-bottom:8px;
  background:rgba(255,255,255,.03);border:1px solid rgba(255,255,255,.06);border-radius:8px;
  transition:background .12s,border-color .12s}
.gbrow:hover{background:rgba(255,255,255,.06);border-color:rgba(255,255,255,.14)}
.gbthumb{flex-shrink:0;width:56px;height:56px;border-radius:6px;object-fit:cover;background:rgba(255,255,255,.06)}
.gbname{color:rgba(255,255,255,.9);font-size:13px;font-weight:600}
.gbsub{color:rgba(255,255,255,.4);font-size:11px;margin-top:2px}
/* category tag on a browse row — click to filter to it */
.gbcat{display:inline-block;margin-left:7px;padding:1px 8px;border-radius:20px;vertical-align:1px;
  background:rgba(140,200,255,.12);border:1px solid rgba(140,200,255,.25);
  color:rgba(160,210,255,.85);font-size:10px;font-weight:600;letter-spacing:.03em;cursor:pointer}
.gbcat:hover{background:rgba(140,200,255,.24);color:#fff}
.gbbtns{display:flex;gap:6px;flex-shrink:0;margin-left:auto}
.gbbtn{background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.1);
  color:#bbb;border-radius:4px;padding:6px 12px;font-size:11.5px;font-weight:600;cursor:pointer;white-space:nowrap}
.gbbtn:hover{background:rgba(255,255,255,.16)}
.gbbtn.primary{background:#276b0d;color:#fff;border-color:transparent}
.gbbtn.primary:hover{background:#1a4d08}
.gbbtn.danger{background:rgba(138,32,32,.35);color:#e88;border-color:transparent}
.gbbtn.danger:hover{background:#8a2020;color:#fff}
.gbbtn:disabled{opacity:.5;cursor:default}
#gbempty,#gberr{color:rgba(255,255,255,.35);font-size:13px;text-align:center;padding:24px}
</style></head><body>

<div class="bg" id="bga"></div>
<div class="bg" id="bgb" style="opacity:0"></div>
<div id="bgdim"></div>

<div id="app">
  <div id="top">
    <img id="logo" src="" alt="">
    <span id="whoami" title="The name credited on presets and mods you make — change it in Settings"></span>
    <button id="gear" onclick="openSettings()">⚙&nbsp; Settings</button>
  </div>
  <div id="content">
    <div id="no-path">Game path required<br><em>Click ⚙ Settings</em> to locate Mini Ninjas</div>
    <div id="tab-bar" style="display:none">
      <button class="tab active" data-tab="mods" onclick="switchTab('mods')">Mods</button>
      <button class="tab" data-tab="browse" onclick="switchTab('browse')">Browse</button>
      <button class="tab" data-tab="shader" onclick="switchTab('shader')">Features</button>
      <button class="tab" data-tab="shaders" onclick="switchTab('shaders')">Shaders</button>
      <button class="tab" data-tab="fixes" onclick="switchTab('fixes')">Fixes</button>
      <button class="tab" data-tab="updates" onclick="switchTab('updates')">Updates<span class="tab-dot" id="upd-dot"></span></button>
      <button class="tab" data-tab="socials" onclick="switchTab('socials')">Socials</button>
      <div id="navupdwrap">
      <button id="navupd" onclick="onSettingsUpdate()" disabled>…</button>
      <!-- The update action, as its own button beside the version. The chip alone had to be both
           label and button, so it read "Latest" and did nothing -- there was no control that said
           what it would install. -->
      <button id="navupdgo" onclick="onNavUpdate()" style="display:none">Update</button>
      </div>
    </div>
    <div id="tab-body" style="display:none">
      <div id="mods-panel">
        <div class="mhdr">Mods<button onclick="refreshMods()" title="Re-scan the mods folder">↻ Refresh</button><button onclick="pywebview.api.open_mods_folder()">Open mods/</button></div>
        <div id="modfilter">
          <button class="fbtn on" data-f="all" onclick="setModFilter('all')">All</button>
          <button class="fbtn" data-f="local" onclick="setModFilter('local')"
                  title="Mods you made or added yourself">Local</button>
          <button class="fbtn" data-f="community" onclick="setModFilter('community')"
                  title="Mods installed from GameBanana">Community</button>
          <span id="modcount"></span>
        </div>
        <div id="mlist"></div>
      </div>
      <div id="browse-panel" style="display:none">
        <div class="mhdr">Browse GameBanana<button onclick="refreshGameBanana()" title="Re-check GameBanana for mods">↻ Refresh</button><button onclick="pywebview.api.open_url('https://gamebanana.com/games/16519')">Open on GameBanana</button></div>
        <div class="gbsearch"><input id="gbsearch" type="text" placeholder="Search mods…" oninput="filterGameBanana()"></div>
        <div id="gbcats"></div>
        <div id="gblist"></div>
      </div>
      <div id="shader-panel" style="display:none">
        <div class="mhdr">Features</div>
        <div id="slist">
          <div class="shader-row">
            <input type="checkbox" id="chk-lod" onchange="shaderToggle('disable_lod',this.checked)">
            <label for="chk-lod" id="lbl-lod">
              <div class="srow-name">High quality at all distances</div>
              <div class="srow-desc">Keeps characters, plants and props at full detail instead of swapping to
                lower-quality versions in the distance. Writes <b>LevelOfDetail=2</b>, <b>ShadowDetail=2</b> and
                <b>DisableCharacterLOD</b> to main.ini — 2 is the engine's maximum (higher values are clamped back
                to the default). Note grass draw <i>distance</i> is set by the engine and isn't affected.</div>
              <div class="srow-warn" id="lod-warn" style="display:none">
                Tools/HBM_GMSTool not found — patch unavailable.
              </div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="chk-fov" onchange="shaderToggle('enable_fov',this.checked)">
            <label for="chk-fov">
              <div class="srow-name">FOV control</div>
              <div class="srow-desc">In-game: <b>B</b> = FOV −5°, <b>N</b> = FOV +5°. Wider FOV adds barrel distortion.</div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="chk-nohud" onchange="shaderToggle('enable_nohud',this.checked)">
            <label for="chk-nohud">
              <div class="srow-name">No HUD toggle</div>
              <div class="srow-desc">In-game: <b>M</b> = toggle the HUD on/off. Useful for clean screenshots.</div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="chk-c01follow" onchange="shaderToggle('enable_c01_followers_display',this.checked)">
            <label for="chk-c01follow">
              <div class="srow-name">C01 followers (display only)</div>
              <div class="srow-desc">Shows all 5 ninjas in C01's swap menu instead of just Hiro+Futo.
                <b>Selecting an unavailable ninja still defaults to Hiro</b> — those entities don't exist in C01's scene.</div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="chk-hirofuto" onchange="shaderToggle('enable_hiro_futo',this.checked)">
            <label for="chk-hirofuto">
              <div class="srow-name">Hiro plays Futo</div>
              <div class="srow-desc">Hiro animates with Futo's moveset (jumps, attacks) on his own slim skeleton.
                Runtime anim-collection swap — applied automatically on level load.</div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="chk-fastinput" onchange="shaderToggle('fast_input',this.checked)">
            <label for="chk-fastinput">
              <div class="srow-name">Fast start (skip input device names)</div>
              <div class="srow-desc">At startup the game asks DirectInput for every input device on
                the PC, and DirectInput asks each device for its name. A keyboard or headset that
                never answers is waited out for five seconds per HID collection &mdash;
                <b>~40 of the 41 seconds</b> before the window appears on this PC, and the reason the
                game starts fast from Steam, whose own input layer answers that scan. Every device is
                still found: mouse, keyboard and controllers all work exactly as before. The only
                change is that a device may show Windows' generic description instead of its
                marketing name, which the game never displays. Needs Console enabled.
                <div class="srow-status" id="fix-inputscan-status" style="display:none"></div></div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="chk-secondcopy" onchange="shaderToggle('allow_second_instance',this.checked)">
            <label for="chk-secondcopy">
              <div class="srow-name">Open two copies of the game</div>
              <div class="srow-desc">Play opens TWO windows at once, both from one launch. The game
                takes a lock on startup and otherwise refuses with
                <i>&ldquo;Mini Ninjas is already running on your system.&rdquo;</i> With this on, each
                copy gets its own lock, a running game is left alone instead of being closed, and you
                can have two windows open at once. Pair it with <b>Window</b> in the game's main.ini
                (<code>Window</code> plus <code>Resolution 1280 720</code>) so they are not both
                fullscreen. Needs Console enabled.</div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="chk-customlevels" onchange="shaderToggle('enable_custom_levels_menu',this.checked)">
            <label for="chk-customlevels">
              <div class="srow-name">Custom levels in the game menu</div>
              <div class="srow-desc">Adds a <b>Custom levels</b> button to the game's own main menu,
                under Play game, listing every level you have installed. The menu is the game's XML,
                so the button joins the arrow-key navigation like the rest; unticking puts the
                shipped menu back exactly.</div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="chk-devconsole" onchange="shaderToggle('enable_dev_console',this.checked)">
            <label for="chk-devconsole">
              <div class="srow-name">Console</div>
              <div class="srow-desc">In-game overlay on the main menu and in levels. <b>C</b> = open,
                <b>Esc</b> = close. Mouse and keyboard are frozen while it's open.</div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="chk-fps" onchange="fpsToggle(this.checked)">
            <label for="chk-fps">
              <div class="srow-name">FPS counter</div>
              <div class="srow-desc">Shows framerate in the corner while you play. Drawn by the launcher
                itself, so it works with or without DXVK. Needs <b>Console</b> enabled above.
                <div class="fpsopts">Show:
                  <label><input type="radio" name="fpslvl" value="1" onchange="fpsLevel(1)"> FPS only</label>
                  <label><input type="radio" name="fpslvl" value="2" onchange="fpsLevel(2)"> + frame time</label>
                  <label><input type="radio" name="fpslvl" value="3" onchange="fpsLevel(3)"> + min/max &amp; 1% low</label>
                </div>
              </div>
            </label>
          </div>
          <div class="shader-row">
            <button class="tool-run" onclick="launchTextureBrowser(this)">Launch</button>
            <label>
              <div class="srow-name">Texture browser <span class="mver">tool</span></div>
              <div class="srow-desc">Dev tool. Starts its own instrumented game: <b>←</b>/<b>→</b> cycle
                on-screen textures (selected one turns green), <b>Enter</b> copies the real texture name.</div>
            </label>
          </div>
        </div>
      </div>
      <div id="shaders-panel" style="display:none">
        <div class="mhdr">Shaders<button onclick="refreshPresets(true)" title="Re-read the shaders folder">↻ Refresh</button><button onclick="pywebview.api.open_shaders_folder()">Open shaders/</button></div>
        <div id="slist">
          <div class="fixnote">Entity lighting presets. Tune the sliders in-game with
            <b>shading on</b> (open the console with <b>C</b>), then save one with
            <b>shading save &lt;name&gt;</b> — it shows up here. Select one to apply it;
            <b>Default</b> leaves the game's own lighting alone.</div>
          <div id="shaderfilter">
            <button class="fbtn on" data-f="all" onclick="setShaderFilter('all')">All</button>
            <button class="fbtn" data-f="local" onclick="setShaderFilter('local')"
                    title="Presets you made yourself">Local</button>
            <button class="fbtn" data-f="community" onclick="setShaderFilter('community')"
                    title="Presets installed from GameBanana">Community</button>
            <span id="shadercount"></span>
          </div>
          <div id="preset-rows"></div>
        </div>
      </div>
      <div id="fixes-panel" style="display:none">
        <div class="mhdr">Fixes</div>
        <div id="flist">
          <div class="fixnote">Fixes install <b>only into the game folder</b> — nothing is installed on your PC,
            no admin needed, and Uninstall removes them completely.</div>
          <div class="shader-row">
            <input type="checkbox" id="fix-openal-chk" onchange="toggleFix('openal',this.checked)" style="display:none"
                   title="Turn the fix on or off without removing it">
            <button class="tool-run" id="fix-openal-btn" onclick="installFix('openal')">Install</button>
            <button class="tool-run" id="fix-openal-rm" onclick="uninstallFix('openal')" style="display:none">Uninstall</button>
            <label>
              <div class="srow-name">OpenAL</div>
              <div class="srow-desc">Fixes missing or crashing audio. Uses a matching copy already on your PC
                if there is one, otherwise downloads
                <a href="#" onclick="pywebview.api.open_url('https://openal-soft.org/');return false;">OpenAL Soft</a>.</div>
              <div class="srow-status" id="fix-openal-status" style="display:none"></div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="fix-hidfix-chk" onchange="toggleFix('hidfix',this.checked)"
                   title="Turn the fix on or off">
            <label>
              <div class="srow-name">Input polling stutter fix</div>
              <div class="srow-desc">Fixes the small freeze every ~2 seconds. The game stalls its own update
                loop re-polling input devices — measured here as ~110ms of CPU time with the GPU idle, which is
                why the Vulkan/DXVK fix doesn't help it. Flips one byte in <b>ninja.exe</b> to skip that call,
                and flipping it back restores the original exactly. Credit:
                <a href="#" onclick="pywebview.api.open_url('https://github.com/alexdesander/Mini-Ninjas-Fix');return false;">Q4LEX's Mini-Ninjas-Fix</a>.
                Note: devices plugged in <i>while</i> the game runs may not be picked up.</div>
              <div class="srow-status" id="fix-hidfix-status" style="display:none"></div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="fix-nullfix-chk" onchange="toggleFix('nullfix',this.checked)"
                   title="Turn the fix on or off">
            <label>
              <div class="srow-name">Allow removing enemies from custom levels</div>
              <div class="srow-desc">Only needed if you build custom levels. Switching an enemy off in a level
                file crashes the load: when its actor is gone, the game writes a back-pointer through a null
                pointer (<b>0x69e2e6</b>, <code>mov [ecx+0xE0],eax</code> with <code>ecx = 0</code>) because that
                setter never checks. This rewrites the same 16 bytes with a null test, so the write is skipped
                instead of crashing. In a normal level that pointer is never null, so <b>shipped levels behave
                exactly as before</b> — and flipping it back restores the original bytes exactly.</div>
              <div class="srow-status" id="fix-nullfix-status" style="display:none"></div>
            </label>
          </div>
          <div class="shader-row">
            <button class="tool-run" id="fix-ssao-btn" onclick="installFix('ssao')">Install</button>
            <button class="tool-run" id="fix-ssao-open" onclick="openFixTool('ssao')" style="display:none">Open</button>
            <button class="tool-run" id="fix-ssao-chk2" onclick="ssaoCheck()" style="display:none">Check</button>
            <button class="tool-run" id="fix-ssao-rm" onclick="uninstallFix('ssao')" style="display:none">Remove</button>
            <label>
              <div class="srow-name">Ambient Occlusion (NVIDIA)</div>
              <div class="srow-desc">Adds soft contact shading where surfaces meet, so the low-poly
                characters look rounded instead of faceted — no texture or model changes. Your driver already
                has this; it just needs a compatibility flag the NVIDIA Control Panel can't set, so this
                downloads <a href="#" onclick="pywebview.api.open_url('https://github.com/Orbmu2k/nvidiaProfileInspector');return false;">Nvidia Profile Inspector</a> (MIT).
                Click <b>Open</b>, set the three values listed below, hit Apply changes — then use
                <b>Check</b> here to confirm it's on. It stays on once applied — to turn it off again,
                set Ambient Occlusion usage back to Off in the tool. Open and Check ask for Windows
                admin, because driver settings require it.
                <b>Turn DXVK off</b> — driver AO can't hook the Vulkan path.
                Source: <a href="#" onclick="pywebview.api.open_url('https://www.pcgamingwiki.com/wiki/Mini_Ninjas');return false;">PCGamingWiki</a>.</div>
              <div class="srow-desc" id="fix-ssao-steps" style="display:none;margin-top:6px;opacity:.85"></div>
              <div class="srow-status" id="fix-ssao-status" style="display:none"></div>
            </label>
          </div>
          <div class="shader-row">
            <input type="checkbox" id="fix-dxvk-chk" onchange="toggleFix('dxvk',this.checked)" style="display:none"
                   title="Turn the fix on or off without removing it">
            <button class="tool-run" id="fix-dxvk-btn" onclick="installFix('dxvk')">Install</button>
            <button class="tool-run" id="fix-dxvk-rm" onclick="uninstallFix('dxvk')" style="display:none">Uninstall</button>
            <label>
              <div class="srow-name">DXVK <span class="mver">try only if needed</span></div>
              <div class="srow-desc">Runs the game's Direct3D 9 through Vulkan instead. <b>Not a smoothness
                fix</b> — it's a compatibility option, and on Windows with a working graphics driver it
                usually runs the same or slightly worse, since it also has to compile shaders as you play.
                Worth trying if the game won't start, has graphical glitches, or you're on Linux/Steam Deck.
                For stutter, use the input polling fix above instead.
                <a href="#" onclick="pywebview.api.open_url('https://github.com/doitsujin/dxvk');return false;">About DXVK</a>.</div>
              <div class="srow-status" id="fix-dxvk-status" style="display:none"></div>
            </label>
          </div>
        </div>
      </div>
      <div id="updates-panel" style="display:none">
        <div class="mhdr">Updates<button onclick="loadChangelog()" title="Re-read the changelog folder">↻ Refresh</button><button onclick="pywebview.api.open_changelog_folder()">Open changelog/</button></div>
        <div id="changelog"></div>
      </div>
      <div id="socials-panel" style="display:none">
        <div class="mhdr">Socials</div>
        <div id="socials">
          <div class="soc-row" onclick="pywebview.api.open_url('https://discord.gg/jyeXEbWUTk')">
            <div class="soc-ico" style="background:#5865F2">D</div>
            <div class="soc-txt"><div class="soc-name">Discord</div><div class="soc-sub">Join the modding community</div></div>
          </div>
          <div class="soc-row" onclick="pywebview.api.open_url('https://www.youtube.com/@minininjasmodding')">
            <div class="soc-ico" style="background:#FF0000">▶</div>
            <div class="soc-txt"><div class="soc-name">YouTube</div><div class="soc-sub">@minininjasmodding — tutorials &amp; showcases</div></div>
          </div>
        </div>
      </div>
    </div>
  </div>
  <div id="bot">
    <span id="status"></span>
    <button id="launch" onclick="launch()" disabled>Launch</button>
  </div>
</div>

<div id="soverlay">
  <div id="sbox">
    <h2>Settings</h2>
    <label class="lbl">Mini Ninjas game path</label>
    <div class="prow">
      <input id="pinput" type="text" placeholder="Path to game folder...">
      <button class="sbtn" onclick="autoDetect()">Auto</button>
      <button class="sbtn" onclick="browseFolder()">Browse</button>
    </div>
    <label class="lbl" style="margin-top:18px">Your name</label>
    <div class="prow">
      <input id="ainput" type="text" placeholder="Leave blank to stay anonymous" maxlength="64">
    </div>
    <div class="zoomhint" style="margin-top:6px">Credited on shading presets you save from now on.
      Presets made by other people keep their own credit.</div>
    <label class="ck" style="margin-top:18px">
      <input type="checkbox" id="chk-modthumbs" onchange="toggleModThumbs(this.checked)">
      Show mod thumbnail images
    </label>
    <div class="setsec">
      <span class="setsec-t">Updates</span>
      <button class="sbtn tiny" onclick="updPickFile()">Install from file\u2026</button>
    </div>
    <div class="zoomhint">The version chip in the tab row updates the launcher itself. This installs
      a release <b>.zip</b> you already downloaded \u2014 and it only writes files the launcher owns:
      your mods, shading presets, settings and release notes are never touched. You will see exactly
      what it intends to change before anything happens.</div>
    <div id="updplan" class="zoomhint" style="display:none;border:1px solid rgba(255,255,255,.14);
         border-radius:8px;padding:8px;margin-top:8px"></div>
    <div class="setsec">
      <span class="setsec-t">Appearance</span>
      <button class="sbtn tiny" id="fxbtn" onclick="toggleFxPanel()">Presets &amp; toggles</button>
    </div>
    <div id="fxpanel">
      <div class="fxlab">Presets</div>
      <div class="fxpresets" id="fxpresets"></div>
      <div class="fxlab" style="margin-top:12px">Turn effects on or off</div>
      <div class="fxtoggles" id="fxtoggles"></div>
    </div>
    <label class="lbl fxl" data-fx="glass">Panel blur</label>
    <div class="prow">
      <input type="range" class="srange" id="glassr" min="0" max="200" step="5"
             oninput="applyGlass(this.value)">
      <span class="rngval" id="glassval">100%</span>
    </div>
    <label class="lbl fxl" data-fx="bgblur">Background blur</label>
    <div class="prow">
      <input type="range" class="srange" id="bgblur" min="0" max="40" step="1"
             oninput="applyBgBlur(this.value)">
      <span class="rngval" id="bgblurval">0px</span>
    </div>
    <label class="lbl fxl" data-fx="dim">Background darkness</label>
    <div class="prow">
      <input type="range" class="srange" id="bgdimr" min="0" max="90" step="1"
             oninput="applyBgDim(this.value)">
      <span class="rngval" id="bgdimval">0%</span>
    </div>
    <label class="lbl fxl" data-fx="zoom">Background zoom</label>
    <div class="prow">
      <input type="range" class="srange" id="bgzoomr" min="100" max="200" step="1"
             oninput="applyBgZoom(this.value)">
      <span class="rngval" id="bgzoomval">100%</span>
    </div>
    <label class="lbl" style="margin-top:18px">Interface zoom</label>
    <div class="zoomrow">
      <button class="sbtn" onclick="zoomStep(-10)">−</button>
      <span id="zoomval">100%</span>
      <button class="sbtn" onclick="zoomStep(10)">+</button>
      <button class="sbtn" onclick="resetZoom()">Reset</button>
      <span class="zoomhint">Ctrl +/− also works</span>
    </div>
    <div class="sfooter">
      <button class="sbtn" onclick="closeSettings()">Cancel</button>
      <button class="sprimary" onclick="saveSettings()">Save</button>
    </div>
  </div>
</div>

<div id="modmenu" class="ctxmenu"></div>

<div id="coverlay" class="modal-ov">
  <div class="modal-box" style="width:560px">
    <h2 id="ctitle">Console commands</h2>
    <label class="ck"><input type="checkbox" id="cenabled"> Run these commands when the game loads</label>
    <textarea id="ctext" spellcheck="false" placeholder="one command per line, e.g.&#10;max_fps 120&#10;glow sword off"></textarea>
    <div class="chint">Commands run through the in-game console on level load (needs the Console feature enabled). Clearing the box removes them from the mod.</div>
    <div class="sfooter">
      <button class="sbtn" onclick="closeConsoleEdit()">Cancel</button>
      <button class="sprimary" onclick="saveConsoleEdit()">Save</button>
    </div>
  </div>
</div>

<div id="confirmov" class="modal-ov">
  <div class="modal-box" style="width:420px">
    <h2 id="confirmtitle">Delete mod?</h2>
    <div id="confirmmsg" class="mdesc" style="margin-bottom:20px;line-height:1.5"></div>
    <div class="sfooter">
      <button class="sbtn" onclick="closeConfirm()">Cancel</button>
      <button class="sdanger" id="confirmok">Delete</button>
    </div>
  </div>
</div>

<div id="modelov" class="modal-ov">
  <div class="modal-box" style="width:460px">
    <h2 id="modeltitle">Options</h2>
    <div class="mdesc" style="margin-bottom:14px">Choose which swords this mod replaces.</div>
    <div class="shader-row" style="padding:6px 0">
      <input type="checkbox" id="chk-hirosword" onchange="setModelOption('hiro_sword',this.checked)">
      <label for="chk-hirosword"><div class="srow-name">Hiro's sword</div>
        <div class="srow-desc">Give the custom sword to Hiro. On by default.</div></label>
    </div>
    <div class="shader-row" style="padding:6px 0">
      <input type="checkbox" id="chk-enemysword" onchange="setModelOption('enemy_sword',this.checked)">
      <label for="chk-enemysword"><div class="srow-name">Enemy swords</div>
        <div class="srow-desc">Also give the samurai enemies this custom sword. Off by default.</div></label>
    </div>
    <div class="sfooter">
      <button class="sprimary" onclick="closeModelSettings()">Done</button>
    </div>
  </div>
</div>

<div id="aboutov" class="modal-ov">
  <div class="modal-box" style="width:440px">
    <h2 id="abouttitle">About</h2>
    <div id="aboutbody"></div>
    <div class="sfooter">
      <button class="sprimary" onclick="closeAbout()">Close</button>
    </div>
  </div>
</div>

<script>
let cfg = {}, mods = [], enabled = new Set(), shader = {};
let bgUris = [], bgIdx = 0, bgSide = 'a';
let launcherVersion = '', _modsSig = null;

// ── Init ──────────────────────────────────────────────────────────────────────
async function init() {
  const d = await pywebview.api.get_init();
  cfg    = d.config;
  mods   = d.mods;
  shader = cfg.shader || {};
  enabled = new Set(cfg.enabled_mods || []);
  bgUris  = d.bg_uris || [];
  launcherVersion = d.version || '';
  setupModDrop();
  if (cfg.ui_zoom && cfg.ui_zoom !== 100) applyZoom(cfg.ui_zoom, false);   // already saved, don't re-save
  applyAppearance(false);

  if (d.logo) document.getElementById('logo').src = d.logo;

  if (bgUris.length) {
    shuffle(bgUris);
    document.getElementById('bga').style.backgroundImage = `url("${bgUris[0]}")`;
    if (bgUris.length > 1) setTimeout(nextSlide, 8000);
  }

  // Init shader UI
  document.getElementById('chk-lod').checked       = !!shader.disable_lod;
  document.getElementById('chk-fov').checked       = !!shader.enable_fov;
  document.getElementById('chk-nohud').checked     = !!shader.enable_nohud;
  document.getElementById('chk-c01follow').checked = !!shader.enable_c01_followers_display;
  document.getElementById('chk-hirofuto').checked    = !!shader.enable_hiro_futo;
  document.getElementById('chk-devconsole').checked  = !!shader.enable_dev_console;
  document.getElementById('chk-customlevels').checked = !!shader.enable_custom_levels_menu;
  document.getElementById('chk-secondcopy').checked = !!shader.allow_second_instance;
  // absent means ON -- this is what keeps startup from taking 40 seconds
  document.getElementById('chk-fastinput').checked = (shader.fast_input !== false);
  // what the scan actually costs on THIS pc, measured once by the hook process
  (async () => {
    try {
      const r = await pywebview.api.input_scan_ms();
      const el = document.getElementById('fix-inputscan-status');
      if (!el || !r || !r.ms) return;
      el.style.display = 'block';
      el.textContent = r.ms > 3000
        ? `Measured on this PC: the scan takes ${(r.ms/1000).toFixed(1)}s — skipping it is saving you that on every launch.`
        : `Measured on this PC: the scan takes ${(r.ms/1000).toFixed(1)}s, so it costs you nothing either way.`;
    } catch (e) {}
  })();
  syncFpsUI();
  if (!d.has_hbm) {
    document.getElementById('chk-lod').disabled = true;
    document.getElementById('lbl-lod').classList.add('disabled');
    document.getElementById('lod-warn').style.display = 'block';
  }

  render();
  refreshUpdateBadge();

  if (!cfg.game_path) {
    const p = await pywebview.api.auto_detect();
    if (p) { cfg.game_path = p; pywebview.api.save_cfg(cfg); render(); }
  }

  paintUpdateChip();   // the navbar chip owns the update check
  loadChangelog();
}

// ── Changelog ─────────────────────────────────────────────────────────────────
// Rendered from changelog/*.md rather than baked into this file, so a release note is added by
// dropping in a new <version>.md — no rebuild.
async function loadChangelog() {
  const box = document.getElementById('changelog');
  if (!box) return;
  let r = null;
  try { r = await pywebview.api.changelog(); } catch (e) {}
  const entries = (r && r.ok && r.entries) || [];
  if (!entries.length) {
    box.innerHTML = '<div class="cl-empty">No release notes yet — drop a <b>&lt;version&gt;.md</b> '
      + 'into the changelog folder and hit Refresh.</div>';
    return;
  }
  box.innerHTML = entries.map(e => `<div class="cl-entry">
      <div class="cl-ver">Version ${esc(e.version)}</div>
      ${e.groups.map(g =>
        (g.group ? `<div class="cl-group">${esc(g.group)}</div>` : '')
        + '<ul>' + g.items.map(it =>
            '<li>' + (it.lead ? `<b>${esc(it.lead)}</b> ` : '') + esc(it.text) + '</li>').join('')
        + '</ul>').join('')}
    </div>`).join('');
}

// ── Update ────────────────────────────────────────────────────────────────────
// The navbar chip is the whole update UI: it reports the version, offers the action, and shows
// progress. Long text (errors) goes to the status bar, which has room for it.
window.__updateStatus = function(msg) {
  const el = document.getElementById('navupd');
  if (el) el.textContent = msg.replace(/…$/, '…');
  setStatus(msg);
};
async function runSelfUpdate() {
  const el = document.getElementById('navupd');
  if (el) { el.disabled = true; el.className = 'act'; }
  window.__updateStatus('Checking…');
  try {
    const r = await pywebview.api.self_update();
    if (r && !r.ok && r.manual) {
      // Can't self-update here — turn the chip into a download link rather than leaving an
      // action that would keep failing.
      _updSettingsAction = 'download';
      if (_updInfo) _updInfo.url = r.url || _updInfo.url;
      if (el) { el.className = 'warn'; el.disabled = false;
                el.textContent = 'Download v' + ((_updInfo && _updInfo.latest) || '');
                el.title = r.error; }
      setStatus("Can't update automatically: " + r.error + ' Download it manually instead.');
      return;
    }
    if (!r || !r.ok) {
      const why = (r && r.error) ? r.error : 'unknown error';
      if (el) { el.className = 'warn'; el.disabled = false;
                el.textContent = 'Retry update'; el.title = why; }
      _updSettingsAction = 'update';
      setStatus('Update failed: ' + why);
    }
    // On success the app is about to exit and relaunch itself — nothing else to do here.
  } catch (e) {
    if (el) { el.className = 'warn'; el.disabled = false; el.textContent = 'Retry update'; }
    _updSettingsAction = 'update';
    setStatus('Update failed: ' + String(e));
  }
}


// ── Slideshow ─────────────────────────────────────────────────────────────────
function shuffle(a) {
  for (let i = a.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [a[i], a[j]] = [a[j], a[i]];
  }
}
function nextSlide() {
  bgIdx = (bgIdx + 1) % bgUris.length;
  const url = `url("${bgUris[bgIdx]}")`;
  if (bgSide === 'a') {
    const b = document.getElementById('bgb');
    b.style.backgroundImage = url; b.style.opacity = '1';
    document.getElementById('bga').style.opacity = '0';
    bgSide = 'b';
  } else {
    const a = document.getElementById('bga');
    a.style.backgroundImage = url; a.style.opacity = '1';
    document.getElementById('bgb').style.opacity = '0';
    bgSide = 'a';
  }
  setTimeout(nextSlide, 8000);
}

// ── Tabs ──────────────────────────────────────────────────────────────────────
let activeTab = 'mods';
let _gbLoaded = false;
const TAB_PANELS = { mods: 'mods-panel', browse: 'browse-panel', shader: 'shader-panel', shaders: 'shaders-panel', fixes: 'fixes-panel', updates: 'updates-panel', socials: 'socials-panel' };
function verGt(a, b) {                       // a > b, dotted version strings
  a = String(a || '').split('.').map(n => parseInt(n, 10) || 0);
  b = String(b || '').split('.').map(n => parseInt(n, 10) || 0);
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const x = a[i] || 0, y = b[i] || 0;
    if (x !== y) return x > y;
  }
  return false;
}
function refreshUpdateBadge() {
  const dot = document.getElementById('upd-dot');
  if (dot) dot.style.display = verGt(launcherVersion, cfg.seen_version) ? 'block' : 'none';
}
function switchTab(name) {
  activeTab = name;
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  for (const n in TAB_PANELS) document.getElementById(TAB_PANELS[n]).style.display = (n === name) ? 'flex' : 'none';
  if (name === 'updates' && verGt(launcherVersion, cfg.seen_version)) {
    cfg.seen_version = launcherVersion;       // mark this version's notes as read
    pywebview.api.save_cfg(cfg);
    refreshUpdateBadge();
  }
  if (name === 'browse' && !_gbLoaded) { _gbLoaded = true; refreshGameBanana(); }
  if (name === 'fixes') refreshFixes();
  if (name === 'shaders') refreshPresets();
}

// ── Render ────────────────────────────────────────────────────────────────────
function render() {
  const who = document.getElementById('whoami');
  if (who) who.textContent = (cfg.author_name || '').trim();
  const ok = !!cfg.game_path;
  document.getElementById('no-path').style.display  = ok ? 'none' : 'flex';
  document.getElementById('tab-bar').style.display  = ok ? 'flex' : 'none';
  document.getElementById('tab-body').style.display = ok ? 'flex' : 'none';
  document.getElementById('launch').disabled = !ok;
  if (ok) { switchTab(activeTab); renderMods(); }
}

// "Community" means installed through Browse — gb_profile_url is set only for those, so it's the
// one field that actually distinguishes a GameBanana download from a zip you made or dropped in.
let modFilter = 'all';
function modIsCommunity(m) { return !!m.gb_profile_url; }
function modPasses(m) {
  return modFilter === 'all' || (modFilter === 'community' ? modIsCommunity(m) : !modIsCommunity(m));
}
function setModFilter(f) {
  modFilter = f;
  document.querySelectorAll('#modfilter .fbtn').forEach(b =>
    b.classList.toggle('on', b.dataset.f === f));
  renderMods();
}

function renderMods() {
  const el = document.getElementById('mlist');
  const countEl = document.getElementById('modcount');
  if (countEl) {
    const com = mods.filter(modIsCommunity).length;
    countEl.textContent = mods.length
      ? `${mods.length} mod${mods.length > 1 ? 's' : ''} · ${com} from GameBanana` : '';
  }
  if (!mods.length) {
    el.innerHTML = '<div id="nomods">No mods — drag a .zip here, or export one from Mod Studio.</div>';
    return;
  }
  el.innerHTML = '';
  const showThumb = cfg.show_mod_thumbs !== false;   // default ON
  let shown = 0;
  // NOTE: iterate the full list and skip non-matching entries, so `i` stays the index into `mods` —
  // openModMenu/move/thumbs all address mods by that index, and filtering the array would shift it.
  mods.forEach((m, i) => {
    if (!modPasses(m)) return;
    shown++;
    const on = enabled.has(m.filename);
    const row = document.createElement('div');
    row.className = 'mrow';
    row.oncontextmenu = (e) => { e.preventDefault(); openModMenu(i, e.clientX, e.clientY); };
    const badges =
      (m.needs_newer ? ` <span class="mbadge newer" title="This mod was made for a newer launcher (v${esc(m.min_launcher)}) and may use features this version (v${esc(launcherVersion)}) doesn't have — update the launcher to use it fully">⚠ made for v${esc(m.min_launcher)}</span>` : '') +
      (m.studio_version ? ` <span class="mbadge">Studio v${esc(m.studio_version)}</span>` : '') +
    // A level mod adds somewhere to go, which is worth naming on the card: it is a different kind
    // of mod from a reskin, and it installs a whole scene into the game.
    ((m.levels && m.levels.length) ? ` <span class="mbadge" title="Installs: ${m.levels.map(l => esc(l.name)).join(', ')}">${m.levels.length === 1 ? esc(m.levels[0].name) : m.levels.length + ' levels'}</span>` : '') +
      (m.has_console ? ` <span class="mbadge cmd${m.console_enabled?'':' off'}" title="Right-click the mod to edit or toggle these">⌨ commands${m.console_enabled?'':' (off)'}</span>` : '') +
      (m.has_bake ? (m.bake_stale
        ? ` <span class="mbadge newer" title="This mod's pre-baked cache is out of date — right-click → Bake to refresh it">⚡ pre-baked (stale)</span>`
        : ` <span class="mbadge" title="Installs from a pre-baked cache instead of recomputing — right-click for options">⚡ pre-baked</span>`) : '') +
      (m.format === 'texmod-tpf' ? ` <span class="mbadge cmd" title="Live texture swap while the game runs — no file patching">Texmod</span>` : '');
    row.innerHTML =
      (showThumb ? `<img class="mthumb" id="mthumb-${i}" style="display:${m.has_thumb?'block':'none'}">` : '') +
      `<input type="checkbox" ${on?'checked':''} onchange="toggle('${esc(m.filename)}',this.checked)">` +
      `<div style="flex:1;min-width:0"><div class="mname">${esc(m.name)}` +
      (m.version ? ` <span class="mver">v${esc(m.version)}</span>` : '') +
      (m.author?` <span class="mver">by ${esc(m.author)}</span>`:'') +
      badges +
      `</div>${m.desc?`<div class="mdesc">${esc(m.desc)}</div>`:''}</div>` +
      `<div class="marr"><button title="More" onclick="openModMenu(${i}, event.clientX, event.clientY)">⋯</button>` +
      `<button onclick="move(${i},-1)">▲</button><button onclick="move(${i},1)">▼</button></div>`;
    el.appendChild(row);
    if (showThumb && m.has_thumb) {
      pywebview.api.get_mod_thumb(m.filename).then(r => {
        if (r && r.ok) { const img = document.getElementById('mthumb-' + i); if (img) img.src = r.data_uri; }
      }).catch(() => {});
    }
  });
  if (!shown) {
    el.innerHTML = `<div id="nomods">${modFilter === 'community'
      ? 'No community mods yet — install one from the Browse tab.'
      : 'No local mods — drag a .zip here, or export one from Mod Studio.'}</div>`;
  }
}

function esc(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function toggle(fn, on) {
  if (on) enabled.add(fn); else enabled.delete(fn);
  cfg.enabled_mods = mods.filter(m => enabled.has(m.filename)).map(m => m.filename);
  pywebview.api.save_cfg(cfg);
}

function move(i, d) {
  const ni = i + d;
  if (ni < 0 || ni >= mods.length) return;
  [mods[i], mods[ni]] = [mods[ni], mods[i]];
  cfg.enabled_mods = mods.filter(m => enabled.has(m.filename)).map(m => m.filename);
  pywebview.api.save_cfg(cfg);
  renderMods();
}

async function refreshMods() {
  mods = await pywebview.api.list_mods();
  enabled = new Set(mods.filter(m => enabled.has(m.filename)).map(m => m.filename));
  try { _modsSig = await pywebview.api.mods_sig(); } catch (e) {}
  renderMods();
}

// ── GameBanana browse ───────────────────────────────────────────────────────
let _gbItems = [];
async function refreshGameBanana() {
  const el = document.getElementById('gblist');
  el.innerHTML = '<div id="gbempty">Loading…</div>';
  let res;
  try { res = await pywebview.api.gamebanana_list(); }
  catch (e) { el.innerHTML = `<div id="gberr">Couldn't reach GameBanana: ${esc(String(e))}</div>`; return; }
  if (!res || !res.ok) { el.innerHTML = `<div id="gberr">Couldn't reach GameBanana${res&&res.error?': '+esc(res.error):''}</div>`; return; }
  _gbItems = res.items || [];
  paintGbCats();
  filterGameBanana();
}

// Category pills are derived from the feed, never hardcoded — a new GameBanana category shows up
// on its own. Tools never appear: the backend drops them before this ever sees the feed.
let gbCat = 'all';
function paintGbCats() {
  const box = document.getElementById('gbcats');
  if (!box) return;
  const counts = new Map();
  _gbItems.forEach(m => { const c = m.category || 'Uncategorised';
    counts.set(c, (counts.get(c) || 0) + 1); });
  if (counts.size < 2) { box.innerHTML = ''; return; }   // one category = nothing to filter by
  if (gbCat !== 'all' && !counts.has(gbCat)) gbCat = 'all';
  const cats = [...counts.keys()].sort((a, b) => a.localeCompare(b));
  box.innerHTML = [['all', `All (${_gbItems.length})`]]
    .concat(cats.map(c => [c, `${c} (${counts.get(c)})`]))
    .map(([v, label]) =>
      `<button class="fbtn${gbCat === v ? ' on' : ''}" data-cat="${esc(v)}">${esc(label)}</button>`)
    .join('');
  box.querySelectorAll('button[data-cat]').forEach(b =>
    b.addEventListener('click', () => { gbCat = b.dataset.cat; paintGbCats(); filterGameBanana(); }));
}

function filterGameBanana() {
  const q = (document.getElementById('gbsearch').value || '').toLowerCase().trim();
  let items = gbCat === 'all' ? _gbItems
    : _gbItems.filter(m => (m.category || 'Uncategorised') === gbCat);
  if (q) items = items.filter(m =>
    (m.name || '').toLowerCase().includes(q) || (m.author || '').toLowerCase().includes(q));
  const noMatch = (!!q || gbCat !== 'all') && _gbItems.length > 0 && items.length === 0;
  renderGameBanana(items, noMatch);
}

function renderGameBanana(items, noMatch) {
  const el = document.getElementById('gblist');
  if (!items.length) {
    el.innerHTML = noMatch
      ? '<div id="gbempty">No mods match your search.</div>'
      : '<div id="gbempty">No mods listed yet — check back later, or open the game page on GameBanana.</div>';
    return;
  }
  el.innerHTML = '';
  items.forEach(m => {
    const row = document.createElement('div');
    row.className = 'gbrow';
    const thumb = m.thumb ? `<img class="gbthumb" src="${esc(m.thumb)}" loading="lazy">` : `<div class="gbthumb"></div>`;
    const stats = [];
    if (m.author != null) stats.push('by ' + esc(m.author) + (m.submitter_subscribers != null ? ` (${esc(m.submitter_subscribers)} subscribers)` : ''));
    if (m.views != null) stats.push(esc(m.views) + ' views');
    if (m.likes != null) stats.push('♥ ' + esc(m.likes));
    row.innerHTML =
      thumb +
      `<div style="flex:1;min-width:0"><div class="gbname">${esc(m.name || 'Untitled')}` +
      (m.version ? ` <span class="mver">v${esc(m.version)}</span>` : '') +
      // Category on the row itself, not just in the filter bar — tells you what a mod IS while
      // browsing everything, and clicking it filters to that category.
      (m.category ? ` <span class="gbcat" data-cat="${esc(m.category)}"
         title="Show only ${esc(m.category)}">${esc(m.category)}</span>` : '') +
      `</div><div class="gbsub">${stats.join(' · ')}</div></div>` +
      `<div class="gbbtns">` +
      `<button class="gbbtn" onclick="pywebview.api.open_url('${esc(m.profile_url || '')}')">View</button>` +
      (m.installed_filename
        ? `<button class="gbbtn" disabled>Installed ✓</button>` +
          `<button class="gbbtn danger" onclick="askUninstallGameBanana('${esc(m.installed_filename)}', this)">🗑 Delete</button>`
        : (m.installed_presets && m.installed_presets.length
          // a preset pack lives in shaders/, so "installed" means its presets are in the Shaders tab
          ? `<button class="gbbtn" disabled>In Shaders ✓</button>` +
            `<button class="gbbtn danger" data-delpresets="${m.id}">🗑 Delete</button>`
          : (m.has_files ? `<button class="gbbtn primary" id="gbinstall-${m.id}" onclick="installGameBanana(${m.id}, this)">⬇ Install</button>` : ''))) +
      `</div>`;
    el.appendChild(row);
  });
  el.querySelectorAll('.gbcat[data-cat]').forEach(t =>
    t.addEventListener('click', () => { gbCat = t.dataset.cat; paintGbCats(); filterGameBanana(); }));
  el.querySelectorAll('button[data-delpresets]').forEach(b =>
    b.addEventListener('click', async () => {
      b.disabled = true;
      const r = await pywebview.api.delete_gb_presets(parseInt(b.dataset.delpresets, 10));
      if (r && r.ok) { setStatus(`Removed ${r.removed.length} preset(s)`); refreshPresets(true); }
      else { b.disabled = false; setStatus((r && r.error) || 'Could not remove those presets'); }
      refreshGameBanana();
    }));
}

async function installGameBanana(id, btn) {
  btn.disabled = true;
  const orig = btn.textContent;
  btn.textContent = 'Installing…';
  try {
    const r = await pywebview.api.gamebanana_install(id);
    if (r && r.ok && r.kind === 'presets') {
      // A preset pack installs into the SHADERS tab, not the mods list — say so, or the download
      // looks like it did nothing.
      if (!r.added.length) setStatus("That download had no shading presets in it");
      else setStatus(`Added ${r.added.length} shading preset${r.added.length > 1 ? 's' : ''}`
        + (r.author ? ` by ${r.author}` : '') + ' — see the Shaders tab'
        + (r.renamed && r.renamed.length
          ? ` (kept as "${r.renamed[r.renamed.length - 1][1]}" so yours stays put)` : ''));
      // Re-render Browse so the row flips to "In Shaders ✓" + Delete, the same way a mod install
      // flips to "Installed ✓". Without this the row sat on a dead "Added" button.
      await refreshPresets(true);
      await refreshGameBanana();
      return;
    }
    if (r && r.ok) {
      setStatus(`Installed ${r.filename} — enable it from the Mods tab`);
      await refreshMods();
      await refreshGameBanana();
    } else {
      setStatus(r && r.error ? r.error : 'Install failed');
      btn.textContent = orig;
      btn.disabled = false;
    }
  } catch (e) {
    setStatus(String(e));
    btn.textContent = orig;
    btn.disabled = false;
  }
}

function askUninstallGameBanana(filename, btn) {
  askConfirm('Delete mod?',
    `“${filename}” will be permanently deleted from your mods folder. This can't be undone.`,
    'Delete', async () => {
      const r = await pywebview.api.delete_mod(filename);
      if (!r.ok) { alert('Delete failed: ' + (r.error || 'unknown')); return; }
      enabled.delete(filename);
      cfg.enabled_mods = (cfg.enabled_mods || []).filter(f => f !== filename);
      pywebview.api.save_cfg(cfg);
      await refreshMods();
      await refreshGameBanana();
    });
}


// Drag a .zip mod (or a raw Texmod .tpf) onto the window to add it to mods/.
function fileToB64(file) {
  return new Promise((res, rej) => { const r = new FileReader(); r.onload = () => res(r.result); r.onerror = rej; r.readAsDataURL(file); });
}
function setupModDrop() {
  const stop = e => { e.preventDefault(); e.stopPropagation(); };
  ['dragenter', 'dragover'].forEach(ev => document.addEventListener(ev, e => { stop(e); document.body.classList.add('dragging'); }));
  ['dragleave', 'dragend'].forEach(ev => document.addEventListener(ev, e => { stop(e); if (!e.relatedTarget) document.body.classList.remove('dragging'); }));
  document.addEventListener('drop', async e => {
    stop(e); document.body.classList.remove('dragging');
    const files = [...((e.dataTransfer && e.dataTransfer.files) || [])]
      .filter(f => { const n = f.name.toLowerCase(); return n.endsWith('.zip') || n.endsWith('.tpf'); });
    if (!files.length) return;
    let added = 0, failed = 0;
    for (const f of files) {
      try { const r = await pywebview.api.add_mod(f.name, await fileToB64(f)); r && r.ok ? added++ : failed++; }
      catch (e) { failed++; }
    }
    if (added) await refreshMods();
    setStatus(added ? `Added ${added} mod${added > 1 ? 's' : ''}${failed ? ' (' + failed + ' failed)' : ''}`
                    : (files.length ? 'Could not add the mod' : ''));
  });
}
function setStatus(msg) { const s = document.getElementById('status'); if (s) s.textContent = msg || ''; }

// ── Per-mod context menu (right-click / ⋯) ──────────────────────────────────────
let _modelMod = null;
function openModelSettings(i) {
  closeModMenu();
  _modelMod = mods[i];
  document.getElementById('modeltitle').textContent = _modelMod.name + ' — options';
  document.getElementById('chk-hirosword').checked  = _modelMod.hiro_sword !== false;   // default ON
  document.getElementById('chk-enemysword').checked = !!_modelMod.enemy_sword;           // default OFF
  document.getElementById('modelov').classList.add('open');
}
function closeModelSettings() { document.getElementById('modelov').classList.remove('open'); _modelMod = null; }
function openAbout(i) {
  closeModMenu();
  const m = mods[i];
  document.getElementById('abouttitle').textContent = m.name;
  const rows = [
    ['Mod name', m.name || '(unnamed)'],
    ['File', m.filename || '—'],
    ['Version', m.version || '—'],
    ['Author', m.author || '—'],
    ['Made with', m.studio_version ? ('Mod Studio v' + m.studio_version) : '—'],
    // Two different facts, and neither is "the version you are running": what the mod needs, and
    // what it was built against. The old line filled the first one in with YOUR version when the
    // mod said nothing, which reads as a statement the mod never made.
    ['Needs launcher', m.min_launcher ? ('v' + m.min_launcher) : 'not stated'],
    ['Made with launcher', m.made_with_launcher ? ('v' + m.made_with_launcher) : 'not stated'],
  ];
  let h = '<div class="abt">';
  for (const [k, v] of rows) h += '<div class="abt-k">' + esc(k) + '</div><div class="abt-v">' + esc(v) + '</div>';
  h += '</div>';
  if (m.desc) h += '<div class="abt-desc">' + esc(m.desc) + '</div>';
  if (m.needs_newer) h += '<div class="abt-warn">⚠ This mod was made for a newer launcher (v' + esc(m.min_launcher) + '). You have v' + esc(launcherVersion) + ' — some features may not work.</div>';
  document.getElementById('aboutbody').innerHTML = h;
  document.getElementById('aboutov').classList.add('open');
}
function closeAbout() { document.getElementById('aboutov').classList.remove('open'); }
function setModelOption(key, val) {
  if (!_modelMod) return;
  // Store in cfg and save via save_cfg so it persists alongside everything else — a separate
  // backend write would get clobbered the next time the UI saves cfg without mod_options.
  cfg.mod_options = cfg.mod_options || {};
  cfg.mod_options[_modelMod.filename] = cfg.mod_options[_modelMod.filename] || {};
  cfg.mod_options[_modelMod.filename][key] = val;
  pywebview.api.save_cfg(cfg);
  _modelMod[key] = val;
  const m = mods.find(x => x.filename === _modelMod.filename); if (m) m[key] = val;
}

function openModMenu(i, x, y) {
  const m = mods[i], menu = document.getElementById('modmenu');
  let h = `<div class="mlabel">${esc(m.name)}</div>`;
  if (m.has_console && m.console_editable) {
    h += `<button onclick="toggleModConsole(${i})">${m.console_enabled?'Disable':'Enable'} console commands</button>`;
    h += `<button onclick="editModConsole(${i})">Edit console commands…</button>`;
  } else if (m.console_editable) {
    h += `<button onclick="editModConsole(${i})">Add console commands…</button>`;
  } else if (m.has_console) {
    h += `<div class="mlabel" style="color:rgba(255,255,255,.25);text-transform:none">⌨ has commands (baked — not editable)</div>`;
  }
  if (m.has_sword) {
    h += `<button onclick="openModelSettings(${i})">Options…</button>`;
  }
  h += `<button onclick="openAbout(${i})">About</button>`;
  if (m.gb_profile_url) {
    h += `<button onclick="pywebview.api.open_url('${esc(m.gb_profile_url)}')">View on GameBanana</button>`;
  }
  if (m.format === 'studio-declarative-1') {
    h += `<button onclick="bakeMod(${i})">${m.has_bake ? 'Rebake' : 'Bake'}…</button>`;
    if (m.has_bake) {
      h += `<button onclick="deleteModBake(${i})">Delete bake</button>`;
    }
  }
  h += `<div class="sep"></div>`;
  h += `<button class="danger" onclick="askDeleteMod(${i})">Delete mod…</button>`;
  menu.innerHTML = h;
  menu.classList.add('open');
  // keep on screen
  const r = menu.getBoundingClientRect();
  const px = Math.min(x, window.innerWidth - r.width - 8);
  const py = Math.min(y, window.innerHeight - r.height - 8);
  menu.style.left = Math.max(6, px) + 'px';
  menu.style.top  = Math.max(6, py) + 'px';
}

function bakeMod(i) {
  closeModMenu();
  const m = mods[i];
  setStatus(`Baking ${m.name}…`);
  pywebview.api.bake_mod(m.filename);
}
window.__bakeStatus = function(msg) { setStatus(msg); };
window.__bakeDone = async function(r) {
  if (r && r.ok) {
    setStatus('Bake complete — mod now installs from a pre-baked cache');
    await refreshMods();
  } else {
    setStatus('Bake failed: ' + ((r && r.error) || 'unknown'));
  }
};

async function deleteModBake(i) {
  closeModMenu();
  const m = mods[i];
  const r = await pywebview.api.delete_mod_bake(m.filename);
  if (!r.ok) { alert('Failed: ' + (r.error || 'unknown')); return; }
  setStatus(r.removed ? 'Bake removed' : 'No bake to remove');
  await refreshMods();
}
function closeModMenu() { document.getElementById('modmenu').classList.remove('open'); }
document.addEventListener('click', (e) => {
  if (!e.target.closest('#modmenu')) closeModMenu();
});
window.addEventListener('resize', closeModMenu);

async function toggleModConsole(i) {
  closeModMenu();
  const m = mods[i];
  const cur = await pywebview.api.get_mod_console(m.filename);
  if (!cur.ok) { alert(cur.error || 'Could not read mod'); return; }
  const r = await pywebview.api.set_mod_console(m.filename, cur.text, !m.console_enabled);
  if (!r.ok) { alert('Failed: ' + (r.error || 'unknown')); return; }
  await refreshMods();
}

let _ceMod = null;
async function editModConsole(i) {
  closeModMenu();
  _ceMod = mods[i];
  const cur = await pywebview.api.get_mod_console(_ceMod.filename);
  if (!cur.ok) { alert(cur.error || 'Could not read mod'); return; }
  document.getElementById('ctitle').textContent = 'Console commands — ' + _ceMod.name;
  document.getElementById('ctext').value = cur.text || '';
  document.getElementById('cenabled').checked = cur.has ? !!cur.enabled : true;
  document.getElementById('coverlay').classList.add('open');
  document.getElementById('ctext').focus();
}
function closeConsoleEdit() { document.getElementById('coverlay').classList.remove('open'); _ceMod = null; }
async function saveConsoleEdit() {
  if (!_ceMod) return;
  const text = document.getElementById('ctext').value;
  const en = document.getElementById('cenabled').checked;
  const r = await pywebview.api.set_mod_console(_ceMod.filename, text, en);
  if (!r.ok) { alert('Failed to save: ' + (r.error || 'unknown')); return; }
  closeConsoleEdit();
  await refreshMods();
}

// ── Confirm (are-you-sure) ──────────────────────────────────────────────────────
let _confirmFn = null;
function askConfirm(title, msg, okLabel, fn) {
  document.getElementById('confirmtitle').textContent = title;
  document.getElementById('confirmmsg').textContent = msg;
  document.getElementById('confirmok').textContent = okLabel;
  _confirmFn = fn;
  document.getElementById('confirmov').classList.add('open');
}
function closeConfirm() { document.getElementById('confirmov').classList.remove('open'); _confirmFn = null; }
document.getElementById('confirmok').addEventListener('click', async () => {
  const fn = _confirmFn; closeConfirm();
  if (fn) await fn();
});

function askDeleteMod(i) {
  closeModMenu();
  const m = mods[i];
  askConfirm('Delete mod?',
    `“${m.name}” will be permanently deleted from your mods folder. This can't be undone.`,
    'Delete', async () => {
      const r = await pywebview.api.delete_mod(m.filename);
      if (!r.ok) { alert('Delete failed: ' + (r.error || 'unknown')); return; }
      enabled.delete(m.filename);
      cfg.enabled_mods = (cfg.enabled_mods || []).filter(f => f !== m.filename);
      pywebview.api.save_cfg(cfg);
      await refreshMods();
      if (_gbLoaded) await refreshGameBanana();
    });
}

// ── Settings ──────────────────────────────────────────────────────────────────
// ── Navbar version chip ───────────────────────────────────────────────────────
// Sits at the right end of the tab row. Shares the Updates tab's check rather than running its own,
// so it costs nothing on startup and can't disagree with the Updates tab.
let _updInfo = null;
async function paintUpdateChip() {
  const el = document.getElementById('navupd');
  if (!el) return;
  el.className = ''; el.disabled = true; el.textContent = 'v' + launcherVersion;
  let r = _updInfo;
  if (!r) { try { r = await pywebview.api.check_update(); _updInfo = r; } catch (e) { r = null; } }
  if (!r || (r.status !== 'new' && r.status !== 'latest')) {
    el.className = 'warn'; el.disabled = false;
    el.textContent = 'v' + launcherVersion;
    el.title = "Couldn't check for updates — click to retry";
    _updSettingsAction = 'recheck';
    return;
  }
  if (r.status === 'latest') {
    el.textContent = 'Latest — v' + r.current;
    el.title = "You're on the newest published version — click to install an update file";
    // Still clickable. The check above asks GameBanana what the newest PUBLISHED release is, which
    // is a different question from "is there an update to install": a zip on disk (a test build, or
    // one downloaded by hand) goes in through Settings, and leaving the chip dead meant the only
    // visible update control said "Latest" and then did nothing.
    el.disabled = false;
    _updSettingsAction = 'fromfile';
    return;
  }
  let can = (r.source === 'gamebanana' && !!r.download_url);
  let why = '';
  if (can) {
    try { const cap = await pywebview.api.update_capability();
          if (cap && cap.ok && !cap.can) { can = false; why = cap.reason; } } catch (e) { can = false; }
  }
  el.className = 'act'; el.disabled = false;
  el.textContent = (can ? 'Update to v' : 'Download v') + r.latest;
  el.title = why || ('You have v' + r.current + ' — click to update');
  _updSettingsAction = can ? 'update' : 'download';
}

// Whenever the chip is painted, so is the button beside it.
(function () {
  const orig = paintUpdateChip;
  paintUpdateChip = async function () { await orig.apply(this, arguments); paintNavUpdate(); };
})();
let _updSettingsAction = null;
// ── The update button beside the version ─────────────────────────────────────
// Separate from the chip on purpose: the chip says what you are RUNNING, this says what it would
// INSTALL and does it. It hides itself when there is nothing to install, so its presence is the
// signal -- and it installs through the skeleton, so only the launcher's own files are touched.
let _navUpd = null;
async function paintNavUpdate() {
  const b = document.getElementById('navupdgo');
  if (!b) return;
  let r = null;
  try { r = await pywebview.api.update_available(); } catch (e) { r = null; }
  _navUpd = r;
  if (!r || !r.ok || !r.has) { b.style.display = 'none'; return; }
  b.style.display = '';
  b.disabled = false;
  b.textContent = 'Update to v' + r.latest;
  b.title = 'Install ' + (r.file || ('version ' + r.latest)) +
            (r.source === 'gamebanana' ? ' from GameBanana' : ' from the configured link') +
            ' \u2014 you will see what it changes before it does anything';
}
async function onNavUpdate() {
  const b = document.getElementById('navupdgo');
  if (!_navUpd || !_navUpd.zip_url) return;
  if (b) { b.disabled = true; b.textContent = 'Downloading\u2026'; }
  setStatus('Downloading version ' + _navUpd.latest + '\u2026');
  let r = null;
  try { r = await pywebview.api.update_plan_url(_navUpd.zip_url); }
  catch (e) { r = { ok: false, error: String(e) }; }
  if (b) { b.disabled = false; b.textContent = 'Update to v' + _navUpd.latest; }
  if (!r || !r.ok) { setStatus('Update failed: ' + ((r && r.error) || '?')); return; }
  // Straight into the plan, in Settings, where there is room to show it and an Install button.
  setStatus('');
  openSettings();
  _updFilePkg = r.path;
  setTimeout(function () { updShowPlanBox(r.plan, r.path); }, 120);
}
// ── Installing a release zip (skeleton-checked) ───────────────────────────────
// The launcher's own self-update swaps the exe. This path installs a package: every file in it that
// the launcher owns, nothing else. The plan is printed first, because "it only touches its own
// files" is worth being able to check rather than believe.
let _updFilePkg = null;
function updPlanBox() { return document.getElementById('updplan'); }
function updPlanClose() { const b = updPlanBox(); if (b) { b.style.display = 'none'; b.innerHTML = ''; }
  _updFilePkg = null; }
async function updPickFile() {
  const b = updPlanBox(); if (!b) return;
  b.style.display = ''; b.textContent = 'Reading\u2026';
  let r;
  try { r = await pywebview.api.update_plan_file(); } catch (e) { r = { ok: false, error: String(e) }; }
  if (r && r.cancelled) { updPlanClose(); return; }
  if (!r || !r.ok) { b.innerHTML = '<b>Could not read that file</b><br>' + esc((r && r.error) || '?'); return; }
  updShowPlanBox(r.plan, r.path);
}
function updShowPlanBox(plan, path) {
  const b = updPlanBox(); if (!b) return;
  b.style.display = '';
  const p = plan; _updFilePkg = path;
  const n = a => (a || []).length;
  const li = (t, a) => (a && a.length)
    ? '<div style="margin-top:4px">' + t + ': <span class="mono">' +
      a.slice(0, 8).map(esc).join(', ') + (a.length > 8 ? ' \u2026' : '') + '</span></div>' : '';
  let html = '<b>Update ' + esc(p.from || '?') + ' \u2192 ' + esc(p.to || '?') + '</b>';
  if (p.notes) html += '<div>' + esc(p.notes) + '</div>';
  html += '<div style="margin-top:6px">' + n(p.replace) + ' replaced, ' + n(p.add) + ' added, ' +
          n(p.delete) + ' removed \u00b7 <b>' + n(p.keep) + ' of your files left alone</b></div>';
  html += li('Replaced', p.replace) + li('Added', p.add) + li('Removed', p.delete);
  if (p.not_deleted && p.not_deleted.length)
    html += li('Kept (yours to edit)', p.not_deleted.map(x => x.path));
  if (p.refused && p.refused.length) {
    html += '<div style="margin-top:6px;color:#ffb4b4">Refused \u2014 this package asks to change ' +
            'files that are not the launcher\u2019s:<br><span class="mono">' +
            p.refused.map(x => esc(x.path) + ' (' + esc(x.why) + ')').join('<br>') + '</span></div>';
  } else {
    html += '<div style="margin-top:8px"><button class="sbtn" onclick="updApplyFile()">Install</button> ' +
            '<button class="sbtn" onclick="updPlanClose()">Cancel</button></div>';
  }
  b.innerHTML = html;
  b.scrollIntoView({ block: 'center', behavior: 'smooth' });
}
async function updApplyFile() {
  if (!_updFilePkg) return;
  const b = updPlanBox(); if (b) b.textContent = 'Installing\u2026';
  let r;
  try { r = await pywebview.api.update_apply_file(_updFilePkg); }
  catch (e) { r = { ok: false, error: String(e) }; }
  const path = _updFilePkg; _updFilePkg = null;
  if (!r || !r.ok) {
    if (b) b.innerHTML = '<b>The update did not finish</b><br>' + esc((r && r.error) || '?');
    return;
  }
  if (b) b.innerHTML = r.restart
    ? '<b>Updated.</b> Close and reopen the launcher to run the new version.'
    : '<b>Updated.</b>';
}
// The chip's click. Progress now shows in the chip itself, so there's no tab to hand off to.
function onSettingsUpdate() {
  if (_updSettingsAction === 'recheck') { _updInfo = null; paintUpdateChip(); return; }
  if (_updSettingsAction === 'fromfile') { openSettings(); setTimeout(updPickFile, 120); return; }
  if (_updSettingsAction === 'download') {
    if (_updInfo && _updInfo.url) pywebview.api.open_url(_updInfo.url);
    return;
  }
  if (_updSettingsAction === 'update') runSelfUpdate();
}

function openSettings() {
  document.getElementById('pinput').value = cfg.game_path || '';
  document.getElementById('ainput').value = cfg.author_name || '';
  document.getElementById('chk-modthumbs').checked = cfg.show_mod_thumbs !== false;   // default ON
  document.getElementById('zoomval').textContent = (cfg.ui_zoom || 100) + '%';
  applyAppearance(false);
  document.getElementById('soverlay').classList.add('open');
}
function closeSettings() { document.getElementById('soverlay').classList.remove('open'); }

function toggleModThumbs(val) {
  cfg.show_mod_thumbs = val;
  pywebview.api.save_cfg(cfg);
  renderMods();
}

// ── UI zoom ───────────────────────────────────────────────────────────────────
const ZOOM_DEFAULT = 100, ZOOM_MIN = 50, ZOOM_MAX = 200, ZOOM_STEP = 10;
function applyZoom(pct, save) {
  pct = Math.max(ZOOM_MIN, Math.min(ZOOM_MAX, Math.round(pct)));
  document.documentElement.style.zoom = (pct / 100);
  const el = document.getElementById('zoomval');
  if (el) el.textContent = pct + '%';
  cfg.ui_zoom = pct;
  if (save !== false) pywebview.api.save_cfg(cfg);
}
function zoomStep(delta) { applyZoom((cfg.ui_zoom || ZOOM_DEFAULT) + delta); }

// ── Background: blur + darkness ───────────────────────────────────────────────
// Both are CSS custom properties so a drag repaints without touching the slideshow itself — the
// crossfade keeps running underneath. Blur scales the layer up slightly, or the blurred edges
// would pull transparent pixels in from outside the viewport and show a pale border.
function bgScale() {
  // blur needs a little overscan (see applyBgBlur); the user's zoom multiplies on top of it
  const px = cfg.ui_bg_blur || 0, zoom = (cfg.ui_bg_zoom || 100) / 100;
  return (px > 0 ? (1 + px / 260) : 1) * zoom;
}
function applyBgBlur(px, save) {
  px = Math.max(0, Math.min(40, Math.round(+px || 0)));
  cfg.ui_bg_blur = px;
  document.documentElement.style.setProperty('--bg-blur', px + 'px');
  document.documentElement.style.setProperty('--bg-scale', bgScale());
  const l = document.getElementById('bgblurval'); if (l) l.textContent = px + 'px';
  const r = document.getElementById('bgblur'); if (r && +r.value !== px) r.value = px;
  if (save !== false) pywebview.api.save_cfg(cfg);
}
// Zoom into the wallpaper — crops in rather than resizing, so a wide shot can be framed tighter.
function applyBgZoom(pct, save) {
  pct = Math.max(100, Math.min(200, Math.round(+pct || 100)));
  cfg.ui_bg_zoom = pct;
  document.documentElement.style.setProperty('--bg-scale', bgScale());
  const l = document.getElementById('bgzoomval'); if (l) l.textContent = pct + '%';
  const r = document.getElementById('bgzoomr'); if (r && +r.value !== pct) r.value = pct;
  if (save !== false) pywebview.api.save_cfg(cfg);
}
// The frosted-glass strength on the panels themselves (the launcher's original look). One
// multiplier over every surface, so the top bar stays blurrier than a tab at any setting.
function applyGlass(pct, save) {
  pct = Math.max(0, Math.min(200, Math.round(+pct || 0)));
  cfg.ui_glass = pct;
  document.documentElement.style.setProperty('--glass', pct / 100);
  const l = document.getElementById('glassval'); if (l) l.textContent = pct + '%';
  const r = document.getElementById('glassr'); if (r && +r.value !== pct) r.value = pct;
  if (save !== false) pywebview.api.save_cfg(cfg);
}
function applyBgDim(pct, save) {
  pct = Math.max(0, Math.min(90, Math.round(+pct || 0)));
  document.documentElement.style.setProperty('--bg-dim', pct / 100);
  const l = document.getElementById('bgdimval'); if (l) l.textContent = pct + '%';
  const r = document.getElementById('bgdimr'); if (r && +r.value !== pct) r.value = pct;
  cfg.ui_bg_dim = pct;
  if (save !== false) pywebview.api.save_cfg(cfg);
}
function resetZoom() { applyZoom(ZOOM_DEFAULT); resetAppearance(); }

// ── Appearance: presets + per-effect toggles ──────────────────────────────────
// Each effect has a neutral value — the look the launcher shipped with. Turning one OFF applies
// that neutral without discarding the slider's number, so switching it back on restores what you
// had rather than starting from zero.
const FX = [
  { id: 'glass',  key: 'ui_glass',   neutral: 100, apply: v => applyGlass(v),   label: 'Panel blur' },
  { id: 'bgblur', key: 'ui_bg_blur', neutral: 0,   apply: v => applyBgBlur(v),  label: 'Background blur' },
  { id: 'dim',    key: 'ui_bg_dim',  neutral: 0,   apply: v => applyBgDim(v),   label: 'Background darkness' },
  { id: 'zoom',   key: 'ui_bg_zoom', neutral: 100, apply: v => applyBgZoom(v),  label: 'Background zoom' },
];
const FX_PRESETS = {
  'Cinematic (default)': { glass: 90,  bgblur: 26, dim: 55, zoom: 125 },
  'Frosted glass':       { glass: 170, bgblur: 0,  dim: 15, zoom: 100 },
  'Soft focus':          { glass: 60,  bgblur: 18, dim: 20, zoom: 110 },
  'Classic':             { glass: 100, bgblur: 0,  dim: 0,  zoom: 100 },
  'No effects':          { glass: 0,   bgblur: 0,  dim: 0,  zoom: 100 },
};
function fxOn(id) { return !(cfg.ui_fx_off || {})[id]; }
function fxValue(f) { return cfg[f.key] == null ? f.neutral : cfg[f.key]; }
function applyAppearance(save) {
  for (const f of FX) f.apply(fxOn(f.id) ? fxValue(f) : f.neutral, save);
  paintFxUI();
}
function setFxEnabled(id, on) {
  const off = Object.assign({}, cfg.ui_fx_off || {});
  if (on) delete off[id]; else off[id] = true;
  cfg.ui_fx_off = off;
  const f = FX.find(x => x.id === id);
  // Apply through the effect itself so its own clamping and label update still run, then put the
  // stored value back — a disabled effect must not forget the number you set.
  const keep = fxValue(f);
  f.apply(on ? keep : f.neutral);
  cfg[f.key] = keep;
  pywebview.api.save_cfg(cfg);
  paintFxUI();
}
function applyFxPreset(name) {
  const p = FX_PRESETS[name]; if (!p) return;
  cfg.ui_fx_off = {};                       // a preset turns everything back on
  for (const f of FX) { cfg[f.key] = p[f.id]; f.apply(p[f.id], false); }
  pywebview.api.save_cfg(cfg);
  paintFxUI();
}
function resetAppearance() { applyFxPreset('Cinematic (default)'); }   // Cinematic is the default look
function toggleFxPanel() {
  const el = document.getElementById('fxpanel');
  if (el) el.classList.toggle('open');
}
function paintFxUI() {
  const pr = document.getElementById('fxpresets');
  if (pr && !pr.dataset.built) {
    pr.innerHTML = Object.keys(FX_PRESETS).map(n =>
      `<button class="fxp" data-p="${esc(n)}">${esc(n)}</button>`).join('');
    pr.querySelectorAll('button[data-p]').forEach(b =>
      b.addEventListener('click', () => applyFxPreset(b.dataset.p)));
    pr.dataset.built = '1';
  }
  const tg = document.getElementById('fxtoggles');
  if (tg && !tg.dataset.built) {
    tg.innerHTML = FX.map(f =>
      `<label class="fxt"><input type="checkbox" data-fxid="${f.id}">${esc(f.label)}</label>`).join('');
    tg.querySelectorAll('input[data-fxid]').forEach(c =>
      c.addEventListener('change', () => setFxEnabled(c.dataset.fxid, c.checked)));
    tg.dataset.built = '1';
  }
  if (tg) tg.querySelectorAll('input[data-fxid]').forEach(c => { c.checked = fxOn(c.dataset.fxid); });
  // grey out a disabled effect's slider so the toggle's result is visible
  for (const f of FX) {
    const lab = document.querySelector('.lbl.fxl[data-fx="' + f.id + '"]');
    if (lab) {
      lab.classList.toggle('off', !fxOn(f.id));
      const row = lab.nextElementSibling;
      if (row) row.classList.toggle('off', !fxOn(f.id));
    }
  }
}
document.addEventListener('keydown', e => {
  if (!(e.ctrlKey || e.metaKey)) return;
  // '=' covers the unshifted key most "Ctrl +" presses actually send; NumpadAdd/NumpadSubtract too.
  if (e.key === '+' || e.key === '=' || e.code === 'NumpadAdd') { e.preventDefault(); zoomStep(ZOOM_STEP); }
  else if (e.key === '-' || e.code === 'NumpadSubtract') { e.preventDefault(); zoomStep(-ZOOM_STEP); }
  else if (e.key === '0' || e.code === 'Numpad0') { e.preventDefault(); resetZoom(); }
});

async function autoDetect() {
  document.getElementById('pinput').value = 'Searching...';
  const p = await pywebview.api.auto_detect();
  document.getElementById('pinput').value = p || '';
  if (!p) alert('Could not auto-detect Mini Ninjas.');
}
async function browseFolder() {
  const p = await pywebview.api.browse_folder();
  if (p) document.getElementById('pinput').value = p;
}
async function saveSettings() {
  const p = document.getElementById('pinput').value.trim();
  if (p && !await pywebview.api.is_valid_game(p)) {
    alert('ninja.exe not found in that folder.'); return;
  }
  cfg.game_path = p;
  cfg.author_name = (document.getElementById('ainput').value || '').trim().slice(0, 64);
  await pywebview.api.save_cfg(cfg);
  closeSettings();
  render();
  refreshPresets();          // the byline on your own presets follows the name you just set
}

// ── FPS overlay ───────────────────────────────────────────────────────────────
// Stored as a LEVEL (0=off, 1=fps, 2=+frametime, 3=+min/max/1% low) rather than a bool, so the
// checkbox and the detail radios are the same setting.
function fpsToggle(on) {
  shader.fps_overlay = on ? (shader.fps_overlay_last || 1) : 0;
  cfg.shader = shader; pywebview.api.save_cfg(cfg);
  syncFpsUI();
}
function fpsLevel(n) {
  shader.fps_overlay = n; shader.fps_overlay_last = n;
  cfg.shader = shader; pywebview.api.save_cfg(cfg);
  syncFpsUI();
}
function syncFpsUI() {
  const lvl = shader.fps_overlay || 0;
  document.getElementById('chk-fps').checked = lvl > 0;
  document.querySelectorAll('input[name=fpslvl]').forEach(r => {
    r.checked = (+r.value === (lvl || shader.fps_overlay_last || 1));
    r.disabled = lvl === 0;
  });
}

// ── Shader settings ───────────────────────────────────────────────────────────
function shaderToggle(key, val) {
  shader[key] = val;
  cfg.shader = shader;
  pywebview.api.save_cfg(cfg);
}

async function launchTextureBrowser(btn) {
  btn.disabled = true; const t = btn.textContent; btn.textContent = 'Starting…';
  try {
    const r = await pywebview.api.launch_texture_browser();
    if (!r || !r.ok) alert('Texture browser failed to start: ' + ((r && r.error) || 'unknown'));
  } finally { btn.disabled = false; btn.textContent = t; }
}

// ── Shaders (shading presets) ─────────────────────────────────────────────────
let _presets = {}, _presetMe = '';
async function refreshPresets(force) {
  const box = document.getElementById('preset-rows');
  if (!box) return;
  const r = await pywebview.api.shader_presets(!!force);
  if (!r || !r.ok) return;
  _presets = r.presets || {}; _presetMe = r.me || '';
  const counts = { all: 0, local: 0, community: 0 };
  (r.names || []).forEach(n => { counts.all++;
    counts[presetIsCommunity(r.presets[n]) ? 'community' : 'local']++; });
  const cEl = document.getElementById('shadercount');
  if (cEl) cEl.textContent = counts.all
    ? `${counts.all} preset${counts.all > 1 ? 's' : ''} · ${counts.community} from GameBanana` : '';
  // "Default" is always first and means: no override, the level's own lighting. It is not a preset,
  // so it stays visible under every filter rather than vanishing under Community.
  const rows = [{ name: null, label: 'Default', desc: "the game's own lighting", credit: '' }]
    .concat((r.names || []).filter(n => presetPasses(r.presets[n])).map(n => ({
      name: n, label: n,
      desc: presetSummary(r.presets[n]),
      credit: presetCredit(r.presets[n], r.me)
    })));
  // Names go in data- attributes and the handlers are attached afterwards, NOT written into inline
  // onclick="". JSON.stringify emits double quotes, which closed the double-quoted attribute early
  // and left the handler as the fragment `delPreset(` — so Delete and select silently did nothing,
  // and the malformed markup ate a button. Anything user-named has to be bound, not interpolated.
  box.innerHTML = rows.map(row => {
    const isDef = row.name === null;
    const sel = (r.active || null) === row.name;
    const id = 'preset-' + (isDef ? '__default__' : encodeURIComponent(row.name));
    const p = isDef ? null : (r.presets[row.name] || {});
    const gb = (p && p.gb) || {};
    return `<div class="shader-row"${isDef ? '' : ` data-ctx="${escapeHtml(row.name)}"`}>
      <input type="radio" name="shpreset" id="${id}" ${sel ? 'checked' : ''}
             data-default="${isDef ? '1' : '0'}" data-preset="${isDef ? '' : escapeHtml(row.name)}">
      ${isDef ? '' : (p.thumb
        ? `<img class="pthumb" id="pthumb-${id}" data-img="${escapeHtml(row.name)}" title="Click to change the image">`
        : `<button class="pthumb empty" data-img="${escapeHtml(row.name)}" title="Add a preview image">+</button>`)}
      <label for="${id}">
        <div class="srow-name">${escapeHtml(row.label)}${row.credit ?
          `<span class="byline">${escapeHtml(row.credit)}</span>` : ''}</div>
        <div class="srow-desc">${escapeHtml(row.desc)}</div>
        ${gb.description ? `<div class="srow-desc">${escapeHtml(gb.description)}</div>` : ''}
        ${gb.url ? `<div class="srow-desc"><a href="#" class="gblink"
           data-url="${escapeHtml(gb.url)}">View on GameBanana</a></div>` : ''}
      </label>
      ${isDef ? '' :
        `<button class="tool-run" data-del="${escapeHtml(row.name)}">Delete</button>`}
    </div>`;
  }).join('');
  // thumbnails load per preset, the same way the Mods tab does it
  rows.forEach(row => {
    if (row.name === null) return;
    const p = r.presets[row.name] || {};
    if (!p.thumb) return;
    const id = 'pthumb-preset-' + encodeURIComponent(row.name);
    pywebview.api.preset_thumb(row.name).then(t => {
      if (t && t.ok) { const im = document.getElementById(id); if (im) im.src = t.data_uri; }
    }).catch(() => {});
  });
  box.querySelectorAll('a.gblink').forEach(a =>
    a.addEventListener('click', e => { e.preventDefault();
      pywebview.api.open_url(a.dataset.url); }));
  box.querySelectorAll('input[type=radio][data-preset]').forEach(el =>
    el.addEventListener('change', () =>
      pickPreset(el.dataset.default === '1' ? null : el.dataset.preset)));
  box.querySelectorAll('button[data-del]').forEach(el =>
    el.addEventListener('click', () => delPreset(el.dataset.del)));
  box.querySelectorAll('[data-img]').forEach(el =>
    el.addEventListener('click', async () => {
      const r = await pywebview.api.set_preset_image(el.dataset.img);
      if (r && r.ok) refreshPresets(true);
      else if (r && r.error) alert(r.error);
    }));
  box.querySelectorAll('[data-ctx]').forEach(el =>
    el.addEventListener('contextmenu', e => {
      e.preventDefault();
      openPresetMenu(el.dataset.ctx, e.clientX, e.clientY);
    }));
}
// Presets are stored as {values, author, modified_by}; older ones are bare value objects, so read
// through either shape rather than assuming the new one.
// A preset counts as Community when it carries GameBanana provenance — the gb block written into
// its zip on install. Anything you made yourself has none, so it reads as Local.
let shaderFilter = 'all';
function presetIsCommunity(p) {
  return !!(p && ((p.gb && (p.gb.url || p.gb.id)) || p.source));
}
function presetPasses(p) {
  return shaderFilter === 'all'
    || (shaderFilter === 'community' ? presetIsCommunity(p) : !presetIsCommunity(p));
}
function setShaderFilter(f) {
  shaderFilter = f;
  document.querySelectorAll('#shaderfilter .fbtn').forEach(b =>
    b.classList.toggle('on', b.dataset.f === f));
  refreshPresets();
}
function presetValues(p) { return (p && p.values) ? p.values : (p || {}); }
function presetCredit(p, me) {
  if (!p) return '';
  const by = p.author || '', ed = p.modified_by || '';
  if (!by && !ed) return '';
  const who = n => (n && n === me) ? 'you' : n;
  if (ed && ed !== by) return `by ${who(by)} · edited by ${who(ed)}`;
  return `by ${who(by)}`;
}
function presetSummary(pp) {
  const p = presetValues(pp);
  if (!p) return '';
  const bits = [];
  if (p.v4SpecularPower !== undefined) bits.push('specular spread ' + (+p.v4SpecularPower).toFixed(0));
  if (p.vSpecularLevel !== undefined) bits.push('level ' + (+p.vSpecularLevel).toFixed(2));
  if (p.fRimLightPower !== undefined) bits.push('rim ' + (+p.fRimLightPower).toFixed(1));
  if (p.fRimLightStrength !== undefined) bits.push('rim str ' + (+p.fRimLightStrength).toFixed(2));
  return bits.join(' · ');
}
function escapeHtml(t) {
  return String(t == null ? '' : t).replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
// Right-click a preset row. Shares the Mods tab's context menu element and its click-away close, so
// the two tabs behave identically. Entries are bound, never interpolated into onclick — a preset
// name is user text and would break the markup the moment it contained a quote.
function openPresetMenu(name, x, y) {
  const p = _presets[name] || {}, gb = p.gb || {};
  const menu = document.getElementById('modmenu');
  const items = [];
  items.push(['about', 'About', '']);
  if (gb.url || p.source) items.push(['gb', 'View on GameBanana', '']);
  items.push(['img', p.thumb ? 'Change image…' : 'Add image…', '']);
  items.push(['sep', '', '']);
  items.push(['del', 'Delete preset…', 'danger']);
  menu.innerHTML = `<div class="mlabel">${escapeHtml(name)}</div>` + items.map(([id, label, cls]) =>
    id === 'sep' ? '<div class="sep"></div>'
      : `<button data-pm="${id}"${cls ? ` class="${cls}"` : ''}>${escapeHtml(label)}</button>`).join('');
  menu.querySelectorAll('button[data-pm]').forEach(b => b.addEventListener('click', async () => {
    closeModMenu();
    const a = b.dataset.pm;
    if (a === 'about') openPresetAbout(name);
    else if (a === 'gb') pywebview.api.open_url(gb.url || p.source);
    else if (a === 'img') {
      const r = await pywebview.api.set_preset_image(name);
      if (r && r.ok) refreshPresets(true); else if (r && r.error) alert(r.error);
    } else if (a === 'del') delPreset(name);
  }));
  menu.classList.add('open');
  const r = menu.getBoundingClientRect();
  menu.style.left = Math.max(6, Math.min(x, window.innerWidth - r.width - 8)) + 'px';
  menu.style.top  = Math.max(6, Math.min(y, window.innerHeight - r.height - 8)) + 'px';
}

function openPresetAbout(name) {
  const p = _presets[name] || {}, gb = p.gb || {};
  document.getElementById('abouttitle').textContent = name;
  const who = n => (n && n === _presetMe) ? n + ' (you)' : n;
  const rows = [
    ['Preset', name],
    ['Author', who(p.author) || 'unknown'],
    ['Edited by', who(p.modified_by) || '—'],
    ['From', gb.name || (p.source ? 'GameBanana' : 'made here')],
    ['Settings', String(Object.keys(presetValues(p) || {}).length) + ' values'],
  ];
  let h = '<div class="abt">';
  for (const [k, v] of rows) h += '<div class="abt-k">' + esc(k) + '</div><div class="abt-v">' + esc(v) + '</div>';
  h += '</div>';
  if (gb.description) h += '<div class="abt-desc">' + esc(gb.description) + '</div>';
  const vals = presetValues(p) || {};
  const list = Object.keys(vals).map(k => k + ' = ' + (+vals[k]).toFixed(2)).join('   ');
  if (list) h += '<div class="abt-desc" style="opacity:.65">' + esc(list) + '</div>';
  document.getElementById('aboutbody').innerHTML = h;
  document.getElementById('aboutov').classList.add('open');
}

async function pickPreset(name) {
  const r = await pywebview.api.set_shader_preset(name);
  if (r && !r.ok) alert(r.error || 'Could not select that preset.');
  refreshPresets();
}
async function delPreset(name) {
  if (!confirm('Delete preset "' + name + '"?')) return;
  await pywebview.api.delete_shader_preset(name);
  refreshPresets();
}

// ── Fixes ─────────────────────────────────────────────────────────────────────
const FIX_IDS = ['openal', 'dxvk', 'hidfix', 'nullfix', 'ssao'];
const fixEl = (id, part) => document.getElementById(`fix-${id}-${part}`);

async function refreshFix(id, keepMsg) {
  const r = await pywebview.api.fix_status(id);
  if (!r || !r.ok) return;
  const btn = fixEl(id, 'btn'), rm = fixEl(id, 'rm'), chk = fixEl(id, 'chk'), st = fixEl(id, 'status');
  // A "tool" fix is a helper app beside the launcher, not a file in the game folder: it applies a
  // per-executable NVIDIA driver profile, so there's no on/off checkbox and no game-folder state.
  if (r.kind === 'tool') {
    const open = fixEl(id, 'open'), steps = document.getElementById(`fix-${id}-steps`);
    const chk2 = document.getElementById(`fix-${id}-chk2`);
    btn.textContent = r.installed ? 'Reinstall' : 'Install';
    open.style.display = r.installed ? 'block' : 'none';
    rm.style.display = r.installed ? 'block' : 'none';
    if (chk2) chk2.style.display = r.installed ? 'block' : 'none';
    // No on/off tick box for this fix: once the compatibility flag and AO usage are set in the
    // driver profile it simply stays on, so a toggle would be UI for a state that never varies.
    // Check still reports the real state, and ssao_set() is kept for the launcher-owned-profile
    // version of this fix.
    const cached = r.cached;
    if (r.installed && r.steps && steps) {
      steps.style.display = 'block';
      steps.innerHTML = 'In the tool, pick profile <b>Mini Ninjas</b>, then set:<br>' +
        r.steps.map(x => `&nbsp;&nbsp;• <b>${x.name}</b> → ${x.value}`).join('<br>');
    }
    if (keepMsg) return;
    if (r.unsupported) { st.style.display = 'block'; st.textContent = 'No NVIDIA GPU detected — driver AO is NVIDIA-only.'; }
    else if (r.installed) {
      st.style.display = 'block';
      const c = r.cached;
      if (c && (c.usage === 0 || c.usage === 1)) {
        const q = {0:'Off',1:'Low',2:'Medium',3:'High'}[c.quality];
        st.textContent = (c.usage === 1 ? 'On' : 'Off') + ' — profile "' + (c.profile || 'Mini Ninjas') + '"'
                       + (q ? ', quality ' + q : '') + '.';
      } else {
        st.textContent = 'Tool ready — click Open to apply the settings, then Check.';
      }
    }
    else { st.style.display = 'none'; }
    return;
  }
  // A "patch" fix edits ninja.exe in place — there's nothing to install or remove, just on/off.
  if (r.kind === 'patch') {
    chk.checked = !!r.enabled;
    chk.disabled = !!r.unsupported;
    if (keepMsg) return;
    if (r.unsupported) { st.style.display = 'block'; st.textContent = "This copy of ninja.exe doesn't match the expected build — left untouched."; }
    else if (r.partial) { st.style.display = 'block'; st.textContent = `Applied to ${r.on} of ${r.total} game folders.`; }
    else { st.style.display = 'none'; }
    return;
  }
  btn.textContent = r.installed ? 'Reinstall' : 'Install';
  rm.style.display = r.installed ? 'block' : 'none';
  chk.style.display = r.installed ? 'block' : 'none';
  chk.checked = !!r.enabled;
  if (keepMsg) return;   // a just-finished action already said something more specific
  if (r.partial) { st.style.display = 'block'; st.textContent = `Only in ${r.on + r.off} of ${r.total} game folders — reinstall to fix.`; }
  else if (r.installed) { st.style.display = 'block'; st.textContent = r.enabled ? 'On — active in the game folder.' : 'Off — installed but not active.'; }
  else { st.style.display = 'none'; }
}
function refreshFixes() { FIX_IDS.forEach(id => refreshFix(id)); }

async function toggleFix(id, on) {
  const chk = fixEl(id, 'chk'), st = fixEl(id, 'status');
  chk.disabled = true;
  const r = await pywebview.api.set_fix_enabled(id, on);
  chk.disabled = false;
  st.style.display = 'block';
  const okMsg = (id === 'hidfix' || id === 'nullfix')
                  ? (on ? 'On — patch applied to ninja.exe.' : 'Off — ninja.exe restored.')
                                  : (on ? 'On — active in the game folder.' : 'Off — installed but not active.');
  st.textContent = (r && r.ok) ? okMsg : ((r && r.error) || 'Could not change it.');
  if (r && !r.ok) chk.checked = !on;   // revert the tick so it never lies about the real state
  refreshFix(id, true);
}
function installFix(id) {
  const btn = fixEl(id, 'btn'), st = fixEl(id, 'status');
  btn.disabled = true;
  st.style.display = 'block'; st.textContent = 'Starting…';
  pywebview.api.install_fix(id);
}
async function ssaoCheck() {
  const st = fixEl('ssao', 'status');
  st.style.display = 'block'; st.textContent = 'Reading the driver profile… (accept the admin prompt)';
  const r = await pywebview.api.ssao_check();
  if (!r || !r.ok) { st.textContent = (r && r.error) || 'Could not read it.'; return; }
  if (!r.configured) { st.textContent = r.msg || 'Not set up yet — click Open and apply the settings.'; }
  else {
    const q = {0:'Off',1:'Low',2:'Medium',3:'High'}[r.quality];
    st.textContent = (r.enabled ? 'On' : 'Off') + ' — profile "' + r.profile + '"' + (q ? ', quality ' + q : '') + '.';
  }
  refreshFix('ssao', true);
}
async function ssaoToggle(on) {
  const chk = fixEl('ssao', 'chk'), st = fixEl('ssao', 'status');
  chk.disabled = true;
  st.style.display = 'block'; st.textContent = (on ? 'Turning on' : 'Turning off') + '… (accept the admin prompt)';
  const r = await pywebview.api.ssao_set(on);
  chk.disabled = false;
  if (r && r.ok) st.textContent = on ? 'On — ambient occlusion enabled for ninja.exe.'
                                     : 'Off — ambient occlusion disabled for ninja.exe.';
  else { st.textContent = (r && r.error) || 'Could not change it.'; chk.checked = !on; }
  refreshFix('ssao', true);
}
async function openFixTool(id) {
  const st = fixEl(id, 'status');
  const r = await pywebview.api.open_fix_tool(id);
  if (r && !r.ok) { st.style.display = 'block'; st.textContent = r.error || 'Could not open the tool.'; }
}
async function uninstallFix(id) {
  const rm = fixEl(id, 'rm'), st = fixEl(id, 'status');
  rm.disabled = true;
  const r = await pywebview.api.uninstall_fix(id);
  rm.disabled = false;
  st.style.display = 'block';
  st.textContent = (r && r.ok) ? ((r.note) || 'Removed from the game folder.')
                               : 'Could not remove: ' + ((r && r.error) || 'unknown');
  refreshFix(id, true);
}
window.__fixStatus = (id, msg, done) => {
  const st = fixEl(id, 'status');
  if (!st) return;
  st.style.display = 'block'; st.textContent = msg;
  if (done) { fixEl(id, 'btn').disabled = false; refreshFix(id, true); }
};

// ── Launch ────────────────────────────────────────────────────────────────────
function launch() {
  const paths = mods.filter(m => enabled.has(m.filename)).map(m => m.path);
  document.getElementById('launch').disabled = true;
  pywebview.api.launch(cfg.game_path, paths, cfg.install_hash || '', shader);
}

window.__status      = msg  => { document.getElementById('status').textContent = msg; };
window.__launchEnable = ()  => { document.getElementById('launch').disabled = false; };
window.__installDone = hash => { cfg.install_hash = hash; document.getElementById('launch').disabled = false; };

window.addEventListener('pywebviewready', init);
</script></body></html>
"""


# ── Entry point ───────────────────────────────────────────────────────────────
def _run_hooks_in_process():
    """When spawned with --run-hooks, load runtime/runtime_hooks.py beside the .exe."""
    import importlib.util
    import traceback

    sys.argv = [sys.argv[0]] + [a for a in sys.argv[1:] if a != "--run-hooks"]
    hooks_path = os.path.join(RUNTIME_DIR, "runtime_hooks.py")
    try:
        if not os.path.isfile(hooks_path):
            raise FileNotFoundError(f"Missing {hooks_path}")
        if RUNTIME_DIR not in sys.path:
            sys.path.insert(0, RUNTIME_DIR)
        spec = importlib.util.spec_from_file_location("runtime_hooks", hooks_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.main()
    except Exception:
        print(traceback.format_exc(), file=sys.stderr, flush=True)


def main():
    if "--run-hooks" in sys.argv:
        _ensure_shader_bundle()
        _run_hooks_in_process()
        return
    _ensure_shader_bundle()
    # The skeleton. _ensure_shader_bundle already records the runtime payloads it unpacks; this adds
    # the launcher's own executable, which nothing was recording, so an update can replace it and a
    # later version can still tell which files in this folder were ours. Also sweeps the previous
    # exe that a package install moved aside (Windows will not let a running one be overwritten).
    try:
        if TOOLS_DIR not in sys.path:
            sys.path.insert(0, TOOLS_DIR)
        import app_update as _au
        _au.seed_skeleton(APP_DIR, "launcher", CURRENT_VERSION)
        for _gone in _au.sweep_retired(APP_DIR, "launcher"):
            print("removed the previous version's %s" % _gone)
    except Exception:
        print(traceback.format_exc(), file=sys.stderr, flush=True)
    try:
        import webview
    except ImportError:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk(); r.withdraw()
        messagebox.showerror("Missing dependency",
            "pywebview is not installed.\n\nRun:  pip install pywebview")
        return

    api = Api()
    win = webview.create_window(
        title      = "Mini Ninjas Magic Mod Launcher v" + CURRENT_VERSION,
        html       = HTML,
        js_api     = api,
        width      = 900,
        height     = 506,
        min_size   = (640, 360),
        resizable  = True,
        background_color = "#000000",
    )
    api._win = win
    webview.start(debug=False)


if __name__ == '__main__':
    # The mod baker fans levels out across CPU cores with multiprocessing. When frozen, a spawned
    # worker re-execs this exe; freeze_support() makes it run the worker instead of a second launcher.
    import multiprocessing
    multiprocessing.freeze_support()
    main()
