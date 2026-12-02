"""Convert a Mod Studio export (zip or API payload) into a Magic Mod Launcher mod zip.

Supports:
  - mesh replacement for target "sword" (chunks 307/306 + 319/318, sheath 312 hidden),
    with UVs carried into the V40 verts when the model has them
  - texture replacement for any slot (Hiro / Sword / Hat / Pack) — DXT1 re-encode of the
    full mip chain, in place, all TEX entries matching the slot's game texture
  - texture-only mods (e.g. a pure Hiro reskin: no mesh change, just MiniNinja01)

Coordinate note: the studio sword reference has the attach transform baked in; PRM chunk verts
are raw local space, so mesh coords are remapped by uniform scale (Y-span ratio) + center.
Meshes over the u16 index budget (21845 tris) are decimated by vertex clustering.

Usage:
  python import_studio_mod.py <studio_export.zip> [out_mod.zip]
"""
import sys, os, json, struct, zipfile, io, base64, glob, shutil, zlib, functools, hashlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from PIL import Image
import level_chunk_finder
import sword_material_split

APP_DIR = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev"


# ── Mod Studio home + game assets ─────────────────────────────────────────────
# The studio is meant to be self-contained: it keeps its game path in a settings file and a copy
# of the game data it needs in a "game assets" folder, both beside the exe (or beside the model-
# viewer folder when run from source). Building/baking reads level zips from "game assets" first,
# so once the assets are imported the game itself no longer has to be present.
def studio_home():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    # ⚠ NOT A SIBLING, AND NOT THE PARENT EITHER. This used to be
    #     dirname(dirname(__file__)) + "mini ninjas model viewer"
    # which assumed this file sat in <root>/Tools and the studio in <root>/<name>. After the reorg
    # this file is in <root>/scripts/python and the studio in
    # <root>/apps/python/mini ninjas model viewer/dev, so BOTH halves were wrong and the function
    # returned a path that does not exist -- which save_studio_settings() would then happily
    # mkdir, writing a second settings file somewhere nothing reads it.
    #
    # It also never agreed with the frozen branch above: frozen returns the *dev* folder (where
    # mod_studio_settings.json actually lives) while the source branch returned its parent. That
    # mismatch is what created the stray "dev/mini ninjas model viewer/mod_studio_settings.json".
    # Both branches now resolve to the same dev folder.
    here = os.path.dirname(os.path.abspath(__file__))
    name = "mini ninjas model viewer"
    d = here
    for _ in range(7):
        for cand in (os.path.join(d, "apps", "python", name, "dev"),
                     os.path.join(d, name, "dev"),
                     os.path.join(d, name)):
            if os.path.isdir(cand):
                return cand
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return os.path.join(os.path.dirname(os.path.dirname(here)), name)   # legacy fallback


def studio_settings_path():
    return os.path.join(studio_home(), "mod_studio_settings.json")


def load_studio_settings():
    try:
        return json.load(open(studio_settings_path(), encoding="utf-8"))
    except Exception:
        return {}


def save_studio_settings(d):
    os.makedirs(studio_home(), exist_ok=True)
    with open(studio_settings_path(), "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2)
    return studio_settings_path()


def game_assets_dir():
    return os.path.join(studio_home(), "game assets")


def studio_game_path():
    return (load_studio_settings().get("game_path") or "").strip()


def export_mods_dir():
    """Where exported mods (.zip) are written so they land straight in the launcher:
    <mod_launcher_path>/mods when a launcher path is set, else a 'mods' folder beside the studio."""
    lp = (load_studio_settings().get("mod_launcher_path") or "").strip()
    d = os.path.join(lp, "mods") if lp and os.path.isdir(lp) else os.path.join(studio_home(), "mods")
    os.makedirs(d, exist_ok=True)
    return d


def mod_projects_dir():
    """Default folder for saving mod PROJECT files (.mnstudio) — the 'mods folder' setting, else a
    'mods' folder beside the studio. This is where Save As opens."""
    mf = (load_studio_settings().get("mod_folder") or "").strip()
    d = mf if mf else os.path.join(studio_home(), "mods")
    os.makedirs(d, exist_ok=True)
    return d


def is_valid_game(path):
    return bool(path and os.path.isfile(os.path.join(path, "ninja.exe")))


def _level_zips_in(root):
    return [p for p in glob.glob(os.path.join(root, "Scenes", "Locations", "C*", "*.zip"))
            if not any(s in os.path.basename(p).lower() for s in _EXCLUDE_SUBSTRINGS)]


def game_assets_ready():
    return bool(_level_zips_in(game_assets_dir()))


def import_game_assets(game_path, cb=None):
    """Copy the level zips the mod pipeline needs from a game install into the studio's
    'game assets' folder, preserving Scenes/Locations/... structure. Returns the count copied."""
    if not is_valid_game(game_path):
        raise FileNotFoundError(f"ninja.exe not found in: {game_path}")
    dst_root = game_assets_dir()
    zips = _level_zips_in(game_path)
    if not zips:
        raise FileNotFoundError(f"no level zips found under {game_path}\\Scenes\\Locations")
    n = 0
    for path in zips:
        rel = os.path.relpath(path, game_path)
        dst = os.path.join(dst_root, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if cb:
            cb(f"Importing {os.path.basename(path)}")
        shutil.copy2(path, dst)
        n += 1
    return n


def find_launcher():
    """Best-effort locate the Mod Launcher folder (the one containing the launcher exe or a mods/
    folder), searching beside/above the studio. Returns a path or None."""
    LAUNCHER_EXE = "Mini Ninjas Magic Mod Launcher.exe"
    home = studio_home()
    cands = []
    d = home
    for _ in range(6):
        cands += [os.path.join(d, "magic mod launcher", "dev"),
                  os.path.join(d, "magic mod launcher"),
                  os.path.join(d, "Mod Launcher"),
                  d]
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    for c in cands:
        if os.path.isfile(os.path.join(c, LAUNCHER_EXE)):
            return c
    # fall back to a folder that has a mods/ subfolder (but not the studio itself)
    for c in cands:
        if os.path.abspath(c) != os.path.abspath(home) and os.path.isdir(os.path.join(c, "mods")):
            return c
    return None


def find_game():
    """Best-effort Steam auto-detect of the Mini Ninjas install (Windows). Returns a path or None."""
    if os.name != "nt":
        return None
    import re
    try:
        import winreg
    except Exception:
        return None
    libs = []
    for hive, key in [(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
                      (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
                      (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam")]:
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
            for m in re.finditer(r'"path"\s*"([^"]+)"', open(vdf, errors="replace").read()):
                p = m.group(1).replace("\\\\", "\\")
                if os.path.isdir(p):
                    libs.append(p)
    for lib in libs:
        cand = os.path.join(lib, "steamapps", "common", "Mini Ninjas")
        if is_valid_game(cand):
            return cand
    return None

PRM_NAME = "Scenes/Locations/C01/C01_NinjaVillage_Main.prm"
TEX_NAME = "Scenes/Locations/C01/C01_NinjaVillage_Main.TEX"
ZIP_REL = "Scenes/Locations/C01/C01_NinjaVillage_Main.zip"

# Directories relative to a level's own folder that are never gameplay-level "Main" zips.
_EXCLUDE_SUBSTRINGS = ("loader", "noenemies", "_ne.")


def discover_levels():
    """Find every gameplay level's (zip_rel, prm_entry, tex_entry), scanning the configured
    game install first, then the .ORIG backups bundled alongside this repo (Scenes/Locations
    C01-C15) as a fallback so this works even with the game path unset. Excludes loader/
    no-enemies variants. Returns a list of dicts: {zip_rel, prm_entry, tex_entry, source}."""
    roots = []
    # Studio's own copy of the game data first, then its configured game path.
    if game_assets_ready():
        roots.append(("game", game_assets_dir()))
    sgp = studio_game_path()
    if sgp and os.path.isdir(sgp):
        roots.append(("game", sgp))
    try:
        cfg = json.load(open(os.path.join(APP_DIR, "config.json")))
        gp = cfg.get("game_path", "")
        if gp and os.path.isdir(gp):
            roots.append(("game", gp))
    except Exception:
        pass
    here = os.path.dirname(os.path.abspath(__file__))
    repo_levels = os.path.join(here, "..", "Mini Ninjas for making mods", "Scenes", "Locations")
    if os.path.isdir(repo_levels):
        roots.append(("bak", os.path.join(here, "..", "Mini Ninjas for making mods")))

    levels = {}
    for kind, root in roots:
        pat = os.path.join(root, "Scenes", "Locations", "C*", "*.zip*")
        for path in glob.glob(pat):
            base = os.path.basename(path)
            low = base.lower()
            if kind == "bak" and not low.endswith(".zip.bak"):
                continue
            if kind == "game" and not low.endswith(".zip"):
                continue
            if any(s in low for s in _EXCLUDE_SUBSTRINGS):
                continue
            zip_filename = base[:-4] if kind == "bak" else base   # strip trailing ".bak"
            zip_rel = os.path.relpath(os.path.join(os.path.dirname(path), zip_filename), root).replace("\\", "/")
            if zip_rel in levels:   # prefer whichever root was found first ("game" before "bak")
                continue
            try:
                with zipfile.ZipFile(path) as z:
                    names = z.namelist()
                    prm_entry = next((n for n in names if n.upper().endswith(".PRM")), None)
                    tex_entry = next((n for n in names if n.upper().endswith(".TEX")), None)
                    mat_entry = next((n for n in names if n.upper().endswith(".MAT")), None)
            except Exception:
                continue
            if not (prm_entry and tex_entry):
                continue
            levels[zip_rel] = {"zip_rel": zip_rel, "prm_entry": prm_entry,
                                "tex_entry": tex_entry, "mat_entry": mat_entry,
                                "source": path}
    return list(levels.values())

# The studio's embedded sword (part 5) equals game chunk 307 transformed by the sword ATTACH matrix
# (hiro_sword_attach.json): studio_row = game_row @ A + t, A=rel[:3][:3] (pure rotation), t=rel[3].
# So a model aligned in the studio maps to chunk-307-local by the exact INVERSE (rigid, no scale):
#     game = (studio - t) @ A^T
# This replaces the old uniform-scale+center heuristic, which could not reproduce the rotation and
# left every exported sword mis-oriented in game.
def _load_attach():
    """hiro_sword_attach.json lives beside this file when run from source, and at the bundle root
    when frozen. Fall back to the known-good matrix so the app can never fail to start."""
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (here, getattr(sys, "_MEIPASS", here), os.path.join(here, "..", "Tools")):
        p = os.path.join(d, "hiro_sword_attach.json")
        if os.path.isfile(p):
            try:
                return json.load(open(p))["rel"]
            except Exception:
                pass
    return [[-0.029261308030399086, 0.4346004258943595, -0.9001485688790959, 0.0],
            [0.06337842693965975, -0.8979150296621313, -0.4355822603147513, 0.0],
            [-0.9975602077816577, -0.06979572292428625, -0.001270196872237512, 0.0],
            [11.595961514469817, 76.81778448959815, 20.02500348385875, 1.0]]

_ATTACH = _load_attach()
_A = [[_ATTACH[r][c] for c in range(3)] for r in range(3)]     # 3x3 rotation (row-vector convention)
_T = [_ATTACH[3][c] for c in range(3)]
def unattach(v):
    d = (v[0] - _T[0], v[1] - _T[1], v[2] - _T[2])
    return (d[0]*_A[0][0] + d[1]*_A[0][1] + d[2]*_A[0][2],   # (studio - t) @ A^T
            d[0]*_A[1][0] + d[1]*_A[1][1] + d[2]*_A[1][2],
            d[0]*_A[2][0] + d[1]*_A[2][1] + d[2]*_A[2][2])

TARGETS = [(307, 306)]               # on-back sword only (the studio's reference). In-hand (319) has a
                                     # different attach frame and is left vanilla to stay correct.
HIDE = [312]                         # sheath collar -> zero blob
MAX_TRIS = 21500                     # 3*tris must stay under u16 65535

# Backpack: (vertexChunk, indexChunk). Unlike the sword, the pack sits directly in Hiro's local frame
# (verified: studio part 4 vert0 == chunk 10544 vert0 exactly) so NO attach-transform inverse is needed —
# a studio vert maps straight into the chunk. It is also rigidly bound: every vertex uses bone byte 0
# (raw palette slot; export_textured.py's CHUNK_REMAP shows local slot 0 == chest for this chunk) with
# weight (1,0,0,0) — confirmed uniform across all 283 original vertices.
PACK_TARGETS = [(10544, 10543)]
PACK_HIDE = []

# Shun's bow: unlike the backpack, NOT uniformly bone 0 -- 62/124 verts use local slot 6 (the grip/
# lower-limb region, the larger share and the one closest to his hand), 53 use slot 3 (upper limb),
# and 9 are a 50/50 blend of slots 0+3 at the joint (see project_mini_ninjas_shun_bow.md). A custom
# imported model can't replicate that per-vertex bend, so it's rigidly bound to the dominant slot (6)
# instead -- same simplification the backpack already makes, just a different (non-zero) slot. This
# means an imported bow won't flex during his draw animation, but will correctly follow his hand.
SHUN_BOW_BONE = 6
SHUN_BOW_TARGETS = [(344, 348)]
SHUN_BOW_HIDE = [350]   # the second piece (Sword_Ninja_01 material) -- hidden so a custom import
                        # becomes the whole visible weapon, matching the hammer/kunoichi-spear pattern.

# studio texture slot -> game TEX entry name (substring match; patches every entry)
# Pack: the backpack mesh (chunk 10544) uses material "Characters/Ninja/Effects/Scroll_01",
# whose mapDiffuse TXID resolves to "Characters/Ninja/Hiro_Scroll_01". It was previously pointed
# at Fabric_BlanketRoll_01_All, which belongs to a different object — which is why a Pack reskin
# recoloured hiro_table and left the backpack untouched.
SLOT_TEX = {
    "Hiro": "Characters/Ninja/MiniNinja01",
    "Sword": "Weapons/Sword_Ninja_01_WPN_LN",
    "Hat": "Characters/Ninja/Hat_01",
    "Pack": "Characters/Ninja/Hiro_Scroll_01",
    "Blowpipe": "Weapons/Blowpipe_Ninja_01_WPN",
    "Hammer": "Weapons/Club_Samurai_Large_01_WPN_LN",
    "KunoichiSpear": "Weapons/Sword_Ninja_01_WPN_LN",
    "KunoichiSpearHandle": "Weapons/Bow_Ninja_WPN_LN",
    "ShunBow": "Weapons/Bow_Ninja_WPN_LN",
    "ShunBow2": "Weapons/Sword_Ninja_01_WPN_LN",
    # The studio offers every character as a reskin subject, but these slots were missing here, so
    # `SLOT_TEX[t["slot"]]` raised a KeyError and the mod failed on Play. Names are the game's own,
    # taken from subjects_recipe.json's textures block (verified against a level .TEX).
    # NOTE Shun is "Sniper_01" internally -- the in-game name and the texture name differ.
    "Master": "Characters/Ninja/Master",
    "Futo": "Characters/Ninja/Futo_01",
    "Suzume": "Characters/Ninja/Suzume",
    "Tora": "Characters/Ninja/Tora",
    "Kunoichi": "Characters/Ninja/Kunoichi_01",
    "Shun": "Characters/Ninja/Sniper_01",
    "Holster": "Weapons/Sword_Ninja_01_WPN_LN",
    "HatSign": "Characters/Ninja/Hat_Sign_01",
    # Futo's hammer second piece genuinely shares a ground texture in the shipped data -- odd, but
    # that is what subjects_recipe.json records and what the game uses.
    "Hammer2": "Locations/All_Levels/Dirt/Dirt_Ground_02_ALL",
}
TARGET_SLOT = {"hiro": "Hiro", "sword": "Sword", "hat": "Hat", "pack": "Pack", "hammer": "Hammer",
               "suzumeweapon": "Blowpipe", "kunoichispear": "KunoichiSpear", "shunbow": "ShunBow"}
# Suzume's own private clone of the Blowpipe material+texture (sword_material_split.split_group),
# so a "Blowpipe" reskin never bleeds onto another character sharing the same base flute prop.
NEW_FLUTE_TEX_NAME = "Weapons/Blowpipe_Suzume_WPN"
# Futo's own private clone of the Club_Samurai_Large material+texture, so a "Hammer" reskin never
# bleeds onto the generic samurai-enemy clubs sharing the same base mesh/material.
NEW_HAMMER_TEX_NAME = "Weapons/Club_Futo_01_WPN_LN"
# Kunoichi's own private clone of the Sword_Ninja_01 material+texture (found via a live GPU vertex-
# buffer grab, see sword_material_split.find_kunoichi_spear_parts), so a "KunoichiSpear" reskin never
# bleeds onto the regular ninja sword or the identically-shaped samurai-enemy spear sharing it.
NEW_SPEAR_TEX_NAME = "Weapons/Spear_Kunoichi_01_WPN"
# Kunoichi's spear HANDLE is a separate piece on "Weapons/Bow_Ninja_WPN_LN" (see
# sword_material_split.find_kunoichi_spear_handle_parts) -- its own private clone + slot so the
# blade and handle can be reskinned independently, matching the hammer's head/handle split.
# NOTE: the new name must fit within the ORIGINAL name's fixed-size field (24 bytes here, same
# length as "Weapons/Bow_Ninja_WPN_LN") -- see sword_material_split's TEX-entry rename check.
NEW_SPEAR_HANDLE_TEX_NAME = "Weapons/Spear_H_Kuno_WPN"
# Shun's own private clone of "Weapons/Bow_Ninja_WPN_LN" (same material Kunoichi's spear handle
# shares -- see sword_material_split.find_shun_bow_parts), 23 chars <= the 24-byte field.
NEW_SHUN_BOW_TEX_NAME = "Weapons/Bow_Shun_WPN_LN"
# Shun's bow SECOND piece: private clone of "Weapons/Sword_Ninja_01_WPN_LN" (see
# sword_material_split.find_shun_bow_2_parts), 29 chars == the 29-byte field exactly.
NEW_SHUN_BOW_2_TEX_NAME = "Weapons/Sword_Shun_Bow_WPN_LN"


def pristine_zip(zip_rel=ZIP_REL):
    """Find the untouched level zip: studio game assets, then the studio/launcher game path,
    then the .ORIG backup."""
    for base in (game_assets_dir(), studio_game_path()):
        if base:
            p = os.path.join(base, zip_rel.replace("/", os.sep))
            if os.path.isfile(p):
                return p
    try:
        cfg = json.load(open(os.path.join(APP_DIR, "config.json")))
        p = os.path.join(cfg.get("game_path", ""), zip_rel.replace("/", os.sep))
        if os.path.isfile(p):
            return p
    except Exception:
        pass
    p = os.path.join(APP_DIR, "ModdedGame", zip_rel.replace("/", os.sep)) + ".ORIG"
    if os.path.isfile(p):
        return p
    raise FileNotFoundError(f"no pristine zip for {zip_rel} (game_path invalid and no .ORIG)")


# ── OBJ (positions + UVs, unified v/vt indexing) ─────────────────────────────
def load_obj_text(obj_text):
    pos = []; uv = []; vmap = {}; verts = []; tris = []
    for line in obj_text.splitlines():
        t = line.split()
        if not t:
            continue
        if t[0] == "v":
            pos.append((float(t[1]), float(t[2]), float(t[3])))
        elif t[0] == "vt":
            uv.append((float(t[1]), float(t[2])))
        elif t[0] == "f":
            face = []
            for w in t[1:]:
                p = w.split("/")
                vi = int(p[0]); vi = vi - 1 if vi > 0 else len(pos) + vi
                ti = None
                if len(p) > 1 and p[1]:
                    ti = int(p[1]); ti = ti - 1 if ti > 0 else len(uv) + ti
                key = (vi, ti)
                if key not in vmap:
                    vmap[key] = len(verts)
                    verts.append((pos[vi], uv[ti] if ti is not None else (0.0, 0.0)))
                face.append(vmap[key])
            for k in range(1, len(face) - 1):
                tris += [face[0], face[k], face[k + 1]]
    return verts, tris


def decimate(verts, tris, max_tris):
    """Vertex-clustering decimation; verts are ((x,y,z),(u,v)) and keep a representative UV."""
    if len(tris) // 3 <= max_tris and len(verts) < 65535:
        return verts, tris
    xs = [v[0][0] for v in verts]; ys = [v[0][1] for v in verts]; zs = [v[0][2] for v in verts]
    lo = (min(xs), min(ys), min(zs))
    span = max(max(xs) - lo[0], max(ys) - lo[1], max(zs) - lo[2]) or 1.0
    n = 192
    while n >= 8:
        cell = span / n
        cmap = {}; remap = []; acc = {}; first_uv = {}
        for p, u in verts:
            key = (int((p[0] - lo[0]) / cell), int((p[1] - lo[1]) / cell), int((p[2] - lo[2]) / cell))
            if key not in cmap:
                cmap[key] = len(cmap)
                acc[key] = [0.0, 0.0, 0.0, 0]
                first_uv[key] = u
            a = acc[key]
            a[0] += p[0]; a[1] += p[1]; a[2] += p[2]; a[3] += 1
            remap.append(cmap[key])
        new_verts = [None] * len(cmap)
        for key, idx in cmap.items():
            a = acc[key]
            new_verts[idx] = ((a[0] / a[3], a[1] / a[3], a[2] / a[3]), first_uv[key])
        new_tris = []; seen = set()
        for k in range(0, len(tris) - 2, 3):
            a, b, c = remap[tris[k]], remap[tris[k + 1]], remap[tris[k + 2]]
            if a == b or b == c or a == c:
                continue
            key = tuple(sorted((a, b, c)))
            if key in seen:
                continue
            seen.add(key)
            new_tris += [a, b, c]
        if len(new_tris) // 3 <= max_tris and len(new_verts) < 65535:
            print(f"  decimated {len(verts)}v/{len(tris)//3}t -> {len(new_verts)}v/{len(new_tris)//3}t (grid {n})")
            return new_verts, new_tris
        n = int(n * 0.85)
    raise RuntimeError("decimation failed to reach index budget")


# The studio now STORES the sword already flattened (blade along +X, thin in Y, resting on the grid) —
# one single frame for display, editing and export. That bake is:
#     game_local --unattach--> then permute (x=g.y, y=g.z, z=g.x) --> + SWORD_FLAT_PLACE
# so the exact inverse below maps a studio vert straight back to chunk-307-local. Verified round-trip
# against the real chunk 307: mean error 0.0005 units.
SWORD_FLAT_PLACE = (-17.209685, 5.062502, -10.140867)


def flat_to_chunk(v):
    q = (v[0] - SWORD_FLAT_PLACE[0], v[1] - SWORD_FLAT_PLACE[1], v[2] - SWORD_FLAT_PLACE[2])
    return (q[2], q[0], q[1])          # g.x = q.z, g.y = q.x, g.z = q.y


# flat_to_chunk above is chunk-307-SPECIFIC (empirically derived for the sword only): a fixed axis
# permute + offset, no scale. Every OTHER mesh-swap target (hammer, flute) was silently reusing this
# same sword-specific transform via patch_prm's default, which is wrong whenever that target's own raw
# chunk-local convention doesn't happen to match chunk 307's (different scale, different axis
# handling, etc.) -- exactly what caused imported models to land at the wrong place/size in-game even
# though they looked correctly aligned in studio (studio display uses the TARGET's own real affine,
# but the bake ignored it and always inverted chunk 307's).
#
# General fix: build the true inverse of whatever affine subjects_recipe.json stores for that part
# (the same one that maps raw chunk verts -> studio-displayed verts), so "aligned in studio" now
# really does mean "correct in chunk-local space" for ANY target, not just the sword.
def _invert3x3(M3):
    (a, b, c), (d, e, f), (g, h, i) = M3
    det = a*(e*i - f*h) - b*(d*i - f*g) + c*(d*h - e*g)
    return [[(e*i-f*h)/det, (c*h-b*i)/det, (b*f-c*e)/det],
            [(f*g-d*i)/det, (a*i-c*g)/det, (c*d-a*f)/det],
            [(d*h-e*g)/det, (b*g-a*h)/det, (a*e-b*d)/det]]


def make_to_chunk(affine4x3):
    """affine4x3: the same 4x3 [[m00,m01,m02],[m10,m11,m12],[m20,m21,m22],[tx,ty,tz]] shape used
    throughout subjects_recipe.json (generate_subjects.apply_affine), where
    studio = chunk_local @ M[:3] + M[3]. Returns the inverse: a to_chunk(v) studio->chunk_local fn."""
    M3 = [affine4x3[0], affine4x3[1], affine4x3[2]]
    Minv = _invert3x3(M3)
    tx, ty, tz = affine4x3[3]
    def to_chunk(v):
        dx, dy, dz = v[0]-tx, v[1]-ty, v[2]-tz
        return (dx*Minv[0][0]+dy*Minv[1][0]+dz*Minv[2][0],
                dx*Minv[0][1]+dy*Minv[1][1]+dz*Minv[2][1],
                dx*Minv[0][2]+dy*Minv[1][2]+dz*Minv[2][2])
    return to_chunk


# Hammer (Futo's Club_Samurai head+handle, chunks 273+278): studio = chunk*0.341031 + offset -- a
# uniform scale + translate, NO axis permute (verified via least-squares solve_affine against the real
# chunks, residual ~2e-5 -- see subjects_recipe.json part 24's own "affine").
HAMMER_AFFINE = [[0.34103, 0.0, -0.0], [0.0, 0.341029, 0.0], [0.0, 0.0, 0.341031],
                 [-7.778398, -28.649205, -0.153522]]
hammer_to_chunk = make_to_chunk(HAMMER_AFFINE)

# Suzume's flute (chunk 409): studio = chunk @ R + offset, a full rotation (the PCA re-orientation
# that lays the flute flat on the ground for display) -- solved the same way, residual ~2e-4.
FLUTE_AFFINE = [[-0.1736059, 0.6961182, 0.6966421], [0.9848123, 0.1227489, 0.1228342],
                [-0.0000023, -0.7073911, 0.7067868], [12.181647, -2.596693, -5.316688]]
flute_to_chunk = make_to_chunk(FLUTE_AFFINE)

# Kunoichi's spear (chunk 137): the live GPU-captured verts were stored in subjects_recipe.json/
# subjects.json UNTRANSFORMED (confirmed an exact match against the raw file chunk, see
# project_mini_ninjas_kunoichi_spear.md), so studio space == chunk-local space already -- identity.
# The real spear spans ~174 chunk-local units end to end (blade Y-range 59.3..132.1 + handle
# -41.9..77.7) -- much larger than a sword (~51) or hammer piece (~40-100), simply because it's a
# polearm, not a bug. A user importing a custom model at a "normal" scale can compensate with the
# studio's own live Uniform Scale slider (applied client-side, pre-bake -- see mod_studio.html's
# #scale control) rather than a hidden bake-time multiplier here; NOT reintroducing one.
KUNOICHI_SPEAR_AFFINE = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0], [0.0, 0.0, 0.0]]
kunoichi_spear_to_chunk = make_to_chunk(KUNOICHI_SPEAR_AFFINE)


def studio_to_chunk(verts, tgt_verts, to_chunk=flat_to_chunk):
    """Map studio-frame verts to a target's own chunk-local space. Rigid, no re-scaling beyond what
    the target's own to_chunk transform already encodes: what you align is what ships."""
    return [to_chunk(p) for p, _ in verts], 1.0


# V40 stream-0 layout, confirmed live via a captured D3D9 vertex declaration bound while drawing an
# imported mesh (Tools/spawn_vertex_format.py): POSITION(FLOAT3)@0, NORMAL(D3DCOLOR)@12,
# COLOR3(D3DCOLOR)@16, TEXCOORD0(FLOAT2)@20, TANGENT(D3DCOLOR)@28, BINORMAL(D3DCOLOR)@32,
# TEXCOORD1(SHORT2)@36. Previously build_v40 copied bytes 12-40 verbatim from the template vertex for
# EVERY new vertex, freezing the whole imported mesh to one original face's normal (wrong/patchy
# lighting) and one original vertex's baked COLOR3 (often a dark baked-shadow value -> "way too dark").
# Byte-order/formula for the packed normal calibrated against real geometric face normals (best fit,
# not exact -- the game likely stores smoothed vertex normals, this compares against flat per-triangle
# ones): signed byte/127, channel order (Y,Z,X) i.e. byte0<-nz is wrong, see pack_normal_d3dcolor below.
def _face_normal(pa, pb, pc):
    ux, uy, uz = pb[0]-pa[0], pb[1]-pa[1], pb[2]-pa[2]
    vx, vy, vz = pc[0]-pa[0], pc[1]-pa[1], pc[2]-pa[2]
    nx, ny, nz = uy*vz-uz*vy, uz*vx-ux*vz, ux*vy-uy*vx
    l = (nx*nx+ny*ny+nz*nz) ** 0.5
    return (nx/l, ny/l, nz/l) if l > 1e-9 else (0.0, 0.0, 1.0)


def compute_vertex_normals(positions, tris):
    """Smooth (averaged) per-vertex normals from triangle winding -- standard flat/smooth normal calc,
    replacing the old 'every vertex gets the template's single frozen normal' behavior."""
    acc = [[0.0, 0.0, 0.0] for _ in positions]
    for i in range(0, len(tris), 3):
        a, b, c = tris[i], tris[i+1], tris[i+2]
        nx, ny, nz = _face_normal(positions[a], positions[b], positions[c])
        for idx in (a, b, c):
            acc[idx][0] += nx; acc[idx][1] += ny; acc[idx][2] += nz
    out = []
    for nx, ny, nz in acc:
        l = (nx*nx+ny*ny+nz*nz) ** 0.5
        out.append((nx/l, ny/l, nz/l) if l > 1e-9 else (0.0, 0.0, 1.0))
    return out


def pack_normal_d3dcolor(n):
    """n=(x,y,z) unit vector -> 4 bytes for the D3DCOLOR-typed NORMAL element at offset 12.
    Calibrated (best-fit, ~0.63 mean cosine similarity against real chunk 278 face normals) as
    byte0<-z, byte1<-x, byte2<-y, signed/127 scale; 4th byte unused (0)."""
    def enc(v):
        return max(-127, min(127, round(v * 127)))
    return struct.pack("<4b", enc(n[2]), enc(n[0]), enc(n[1]), 0)


def build_v40(positions, uvs, tpl, tris=None):
    normals = compute_vertex_normals(positions, tris) if tris else None
    out = bytearray()
    for i, ((x, y, z), (u, v)) in enumerate(zip(positions, uvs)):
        rec = bytearray(tpl)
        struct.pack_into("<fff", rec, 0, x, y, z)
        if normals is not None:
            rec[12:16] = pack_normal_d3dcolor(normals[i])
            rec[16:20] = b"\xff\xff\xff\xff"   # neutral COLOR3 -- not the template's (often dark) baked value
        struct.pack_into("<ff", rec, 20, u, 1.0 - v)   # OBJ v is bottom-up
        out += rec
    return bytes(out)


def build_v52(positions, uvs, tpl, bone_idx=0, tris=None):
    """Rigid single-bone V52 record: weight (1,0,0,0), `bone_idx` (LOCAL palette slot for this specific
    vertex chunk, not a global skeleton bone -- each V52 chunk has its own slot->bone remap, see
    export_textured.py's CHUNK_REMAP) on all 4 bone-index slots. Default 0 matches the backpack's own
    convention (local slot 0 == chest for that chunk); other targets (e.g. Shun's bow, which is NOT
    uniformly bone 0 -- see sword_material_split.find_shun_bow_parts) pass their own dominant slot.

    V52 layout (POS@0(12) + WEIGHTS@12(12) + BONEIDX@24(4) shifts every V40 field after POS by +12):
    NORMAL@28(4,D3DCOLOR), COLOR@32(4,D3DCOLOR), UV0@36(8), TANGENT@44(4), BINORMAL@48(4). Computes
    REAL per-vertex normals + a neutral COLOR when `tris` is given -- same fix build_v40 already got
    (previously this carried ONE static template vertex's normal/color onto every new vertex, which
    is exactly the "shader looks off in different lights" bug reported live on Shun's bow: a uniform
    wrong normal doesn't match the actual custom surface, so lighting response is wrong from most
    angles). TANGENT/BINORMAL are still carried over from the template -- lower-impact cosmetic
    fields build_v40 also leaves alone."""
    normals = compute_vertex_normals(positions, tris) if tris else None
    bone_byte = bytes([bone_idx]) * 4
    out = bytearray()
    for i, ((x, y, z), (u, v)) in enumerate(zip(positions, uvs)):
        rec = bytearray(tpl)
        struct.pack_into("<fff", rec, 0, x, y, z)
        struct.pack_into("<fff", rec, 12, 1.0, 0.0, 0.0)   # weights: fully bound to the primary bone
        rec[24:28] = bone_byte                              # bone_idx on all 4 slots (rigid attach)
        if normals is not None:
            rec[28:32] = pack_normal_d3dcolor(normals[i])
            rec[32:36] = b"\xff\xff\xff\xff"                # neutral COLOR -- not the template's baked value
        struct.pack_into("<ff", rec, 36, u, 1.0 - v)        # OBJ v is bottom-up
        out += rec
    return bytes(out)


def build_index(tris, unk0):
    out = struct.pack("<HH", unk0, len(tris)) + struct.pack(f"<{len(tris)}H", *tris)
    while len(out) % 16:
        out += b"\0"
    return out


class _PrmWriter:
    """Shared TOC helpers for patch_prm / patch_prm_pack — same 16-byte-entry table format."""
    def __init__(self, prm):
        self.prm = prm
        self.toc, self.num = struct.unpack_from("<II", prm, 0)

    def entry(self, i):
        return struct.unpack_from("<IIII", self.prm, self.toc + i * 16)

    def set_entry(self, i, off, sz):
        _, _, fl, pad = self.entry(i)
        struct.pack_into("<IIII", self.prm, self.toc + i * 16, off, sz, fl, pad)

    def align16(self):
        while len(self.prm) % 16:
            self.prm.append(0)

    def find_sidecar(self, vc, ic):
        for i in range(max(0, vc - 4), min(self.num, vc + 5)):
            off, sz, _, _ = self.entry(i)
            if sz == 16:
                a, b, c, d = struct.unpack_from("<IIII", self.prm, off)
                if b == vc and d == ic:
                    return i, off
        raise LookupError(f"no sidecar for {vc}/{ic}")


def patch_prm(prm, verts, tris, targets=None, hide=None, to_chunk=None, double_sided=False):
    """double_sided=True emits every triangle in BOTH winding orders (same vertex buffer, doubled
    index buffer only) -- for a target whose material's backface-cull convention doesn't match
    whichever winding the imported OBJ happens to use. Symptom without this: the mesh looks
    "hollow", with only whichever wall currently faces away from the camera actually drawn (the
    culled winding flips which side that is as the camera orbits) -- reported for the hammer target,
    not the sword, implying Club_Samurai_Large's cloned material culls single-sided while
    Sword_Ninja_01's happens not to. Vertex normals are computed from the ORIGINAL single-winding
    tris (doubling first would cancel every shared vertex's accumulated normal to exactly zero,
    since each face's contribution would be exactly negated by its own reverse-wound duplicate)."""
    targets = TARGETS if targets is None else targets
    hide = HIDE if hide is None else hide
    w = _PrmWriter(prm)
    uvs = [u for _, u in verts]
    idx_tris = tris
    if double_sided:
        idx_tris = tris + [x for i in range(0, len(tris), 3) for x in (tris[i], tris[i + 2], tris[i + 1])]
    for vc, ic in targets:
        voff, vsz, _, _ = w.entry(vc)
        ioff, isz, _, _ = w.entry(ic)
        n = vsz // 40
        tgt = [struct.unpack_from("<fff", prm, voff + k * 40) for k in range(n)]
        tpl = bytes(prm[voff:voff + 40])
        unk0 = struct.unpack_from("<H", prm, ioff)[0]
        mapped, s = studio_to_chunk(verts, tgt, to_chunk=to_chunk or flat_to_chunk)
        vbuf = build_v40(mapped, uvs, tpl, tris)
        ibuf = build_index(idx_tris, unk0)
        w.align16(); vpos = len(prm); prm += vbuf
        w.align16(); ipos = len(prm); prm += ibuf
        w.set_entry(vc, vpos, len(vbuf))
        w.set_entry(ic, ipos, len(ibuf))
        sci, scoff = w.find_sidecar(vc, ic)
        nverts = len(vbuf) // 40
        struct.pack_into("<I", prm, scoff, nverts)
        struct.pack_into("<I", prm, scoff + 8, nverts)
        print(f"  {vc}/{ic}: scale {s:.3f} -> V40 {len(vbuf)}B, IDX {len(ibuf)}B, sidecar {sci} count={nverts}")

    if hide:
        hide_sz = max(w.entry(i)[1] for i in hide)
        w.align16(); blob = len(prm); prm += b"\0" * hide_sz
        for i in hide:
            w.set_entry(i, blob, w.entry(i)[1])
        print(f"  hidden: {hide}")
    return prm


def patch_prm_pack(prm, verts, tris, targets=None, hide=None, bone_idx=0):
    """Rigid single-bone V52 mesh replacement: identity coordinate mapping (studio local == chunk
    local, verified exactly against chunk 10544's own vertex 0 for the backpack). Originally
    backpack-only (no hides needed there), generalized with `bone_idx` for other V52 targets like
    Shun's bow (see SHUN_BOW_BONE) that aren't uniformly bone 0 and DO need a hide (their second
    piece)."""
    targets = PACK_TARGETS if targets is None else targets
    hide = PACK_HIDE if hide is None else hide
    w = _PrmWriter(prm)
    uvs = [u for _, u in verts]
    positions = [p for p, _ in verts]
    for vc, ic in targets:
        voff, vsz, _, _ = w.entry(vc)
        ioff, isz, _, _ = w.entry(ic)
        tpl = bytes(prm[voff:voff + 52])
        unk0 = struct.unpack_from("<H", prm, ioff)[0]
        vbuf = build_v52(positions, uvs, tpl, bone_idx=bone_idx, tris=tris)
        ibuf = build_index(tris, unk0)
        w.align16(); vpos = len(prm); prm += vbuf
        w.align16(); ipos = len(prm); prm += ibuf
        w.set_entry(vc, vpos, len(vbuf))
        w.set_entry(ic, ipos, len(ibuf))
        sci, scoff = w.find_sidecar(vc, ic)
        nverts = len(vbuf) // 52
        struct.pack_into("<I", prm, scoff, nverts)
        struct.pack_into("<I", prm, scoff + 8, nverts)
        print(f"  {vc}/{ic}: V52 {len(vbuf)}B, IDX {len(ibuf)}B, sidecar {sci} count={nverts}")
    if hide:
        # Same technique as patch_prm's proven hide (sword/hammer): repoint to an all-zero blob of
        # the SAME size, not shrink the entry to 0. Zeroing the size alone (the original approach
        # here, never actually exercised in-game before -- "pack" always passes hide=[]) leaves the
        # chunk's cached sidecar vertex/index count stale relative to a 0-byte region, which is
        # likely why Shun's bow's second piece was still visible after a mesh import: the renderer
        # trusts the sidecar count, not the TOC entry size, so it read past a zeroed-size buffer
        # instead of cleanly skipping it.
        hide_sz = max(w.entry(i)[1] for i in hide)
        w.align16(); blob = len(prm); prm += b"\0" * hide_sz
        for i in hide:
            w.set_entry(i, blob, w.entry(i)[1])
        print(f"  hidden: {hide}")
    return prm


# ── TEX patching (raw 1TXD scan inlined from tex_extract, DXT1 from import_tex) ──
def entries_raw(data):
    MAG = b'1TXD1TXD'; pos = 0; out = []
    while True:
        i = data.find(MAG, pos)
        if i < 0:
            break
        pos = i + 8
        if i < 4:
            continue
        try:
            esz = struct.unpack_from('<I', data, i - 4)[0]
            wh, m = struct.unpack_from('<II', data, i + 12); w, h = wh & 0xffff, wh >> 16
            if not (w and h and (w & (w - 1)) == 0 and (h & (h - 1)) == 0 and w <= 4096 and h <= 4096):
                continue
            nu = data.index(b'\0', i + 32); nm = data[i + 32:nu].decode('latin-1', 'replace')
        except Exception:
            continue
        ps = nu + 1; pb = esz - (ps - (i - 4))
        if pb <= 0:
            continue
        avail = pb - 4

        def chain(bpb, levels):
            t = 0; ww, hh = w, h
            for _ in range(levels):
                t += max(1, (ww + 3) // 4) * max(1, (hh + 3) // 4) * bpb
                ww = max(1, ww // 2); hh = max(1, hh // 2)
            return t
        c1, c5 = chain(8, max(1, m)), chain(16, max(1, m))
        if abs(avail - c1) <= 64:
            bpb, fc = 8, 'DXT1'
        elif abs(avail - c5) <= 64:
            bpb, fc = 16, 'DXT5'
        else:
            continue
        out.append({'nm': nm, 'w': w, 'h': h, 'fc': fc, 'ps': ps, 'pb': pb, 'bpb': bpb})
    return out


def c565(r, g, b):
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def encode_dxt1(px, w, h):
    out = bytearray()
    for by in range(0, h, 4):
        for bx in range(0, w, 4):
            cols = [px[min(bx + i, w - 1), min(by + j, h - 1)][:3] for j in range(4) for i in range(4)]
            lum = [0.299 * r + 0.587 * g + 0.114 * b for r, g, b in cols]
            lo = cols[lum.index(min(lum))]
            hi = cols[lum.index(max(lum))]
            c0, c1 = c565(*hi), c565(*lo)
            if c0 == c1:
                out += struct.pack("<HHI", c0, c1 if c0 else 1, 0)
                continue
            if c0 < c1:
                c0, c1 = c1, c0
                hi, lo = lo, hi
            pal = [hi, lo,
                   tuple((2 * a + b) // 3 for a, b in zip(hi, lo)),
                   tuple((a + 2 * b) // 3 for a, b in zip(hi, lo))]
            bits = 0
            for k, c in enumerate(cols):
                d = [sum((a - b) ** 2 for a, b in zip(c, p)) for p in pal]
                bits |= d.index(min(d)) << (2 * k)
            out += struct.pack("<HHI", c0, c1, bits)
    return bytes(out)


# Same reskin texture is baked into every level's TEX, so the (resize + pure-python DXT1 encode) of
# each mip is identical across all ~20 levels. Cache the encoded mip bytes by (image, w, h) so the
# sword texture is encoded once instead of 20x — the dominant bake cost. Cleared per build.
_MIP_ENC_CACHE = {}
def patch_tex_bytes(tex, name_sub, img, logs=None):
    """Re-encode all mips of every DXT1 entry whose name contains name_sub (in place)."""
    emit = logs.append if logs is not None else print
    data = bytearray(tex)
    ents = [e for e in entries_raw(bytes(tex)) if name_sub in e['nm'] and e['fc'] == 'DXT1']
    if not ents:
        raise LookupError(f"no DXT1 TEX entry matching {name_sub!r}")
    # ⚠ SEVERAL DIFFERENT images share one texture name -- for Hiro, entry 0 is the diffuse colour
    # map (mean luma 70) and entry 1 is the SPECULAR MASK (mean luma 14, mostly black). Writing the
    # colour image over every match turned the mask full-bright, which made characters look wet and
    # "liquid" under specular. Only the FIRST entry (the diffuse) is replaced; the rest are left
    # alone. Affects most slots: Futo [97,18], Pack [51,22], Hat [138,3,119,5], Hiro [70,14].
    skipped = ents[1:]
    ents = ents[:1]
    for e in ents:
        w, h = e['h'], e['w']            # stored layout is transposed vs header dims
        p = e['ps']; level = 0
        while p + 4 <= len(data):
            sz = struct.unpack_from("<I", data, p)[0]
            expect = max(1, w // 4) * max(1, h // 4) * 8
            if sz != expect or sz < 8:
                break
            ck = (id(img), w, h)
            enc = _MIP_ENC_CACHE.get(ck)
            if enc is None:
                enc = encode_dxt1(img.resize((w, h), Image.LANCZOS).load(), w, h)
                _MIP_ENC_CACHE[ck] = enc
            data[p + 4:p + 4 + sz] = enc
            p += 4 + sz; level += 1
            if w == 1 and h == 1:
                break
            w = max(1, w // 2); h = max(1, h // 2)
        emit(f"  TEX {e['nm']} @{e['ps']:#x}: {level} mips re-encoded")
    for e in skipped:
        emit(f"  TEX {e['nm']} @{e['ps']:#x}: left alone (mask/second entry)")
    return bytes(data)


def _c565(v):
    r, g, b = (v >> 11) & 0x1f, (v >> 5) & 0x3f, v & 0x1f
    return (r << 3 | r >> 2, g << 2 | g >> 4, b << 3 | b >> 2)


def decode_mip0_opaque(tex, name_sub):
    """Decode mip0 of a DXT1 entry into an always-opaque RGBA image (its OWN original colors, alpha
    forced to 255), so it can be handed to patch_tex_bytes for a full mip-chain re-encode.

    This exists as the safe replacement for stripping a MESH-ONLY hammer import's legacy cutout
    alpha at mip>=1: sword_material_split.force_opaque_dxt1 only touches mip0 because live testing
    proved editing DXT1 blocks IN PLACE at mip>=1 crashes ninja.exe. But patch_tex_bytes's approach
    (decode -> re-encode -> overwrite) already runs across the WHOLE declared mip chain safely for
    every texture reskin job (proven live, 22/22 levels) -- the crash is specific to
    force_opaque_dxt1's in-place bit surgery, not to writing mip>=1 in general. Feeding this
    function's decoded mip0 back through patch_tex_bytes reuses that proven-safe path instead,
    closing the gap force_opaque_dxt1 leaves at mip>=1."""
    ents = [e for e in entries_raw(bytes(tex)) if name_sub in e['nm'] and e['fc'] == 'DXT1']
    if not ents:
        raise LookupError(f"no DXT1 TEX entry matching {name_sub!r}")
    e = ents[0]
    w, h = e['h'], e['w']            # stored layout is transposed vs header dims (see patch_tex_bytes)
    bx, by_n = max(1, (w + 3) // 4), max(1, (h + 3) // 4)
    img = Image.new("RGBA", (w, h))
    px = img.load()
    o0 = e['ps'] + 4
    for by in range(by_n):
        for bxi in range(bx):
            o = o0 + (by * bx + bxi) * 8
            c0, c1 = struct.unpack_from("<HH", tex, o)
            bits = struct.unpack_from("<I", tex, o + 4)[0]
            hi, lo = _c565(c0), _c565(c1)
            if c0 > c1:
                pal = [hi, lo,
                       tuple((2 * a + b) // 3 for a, b in zip(hi, lo)),
                       tuple((a + 2 * b) // 3 for a, b in zip(hi, lo))]
            else:
                pal = [hi, lo, tuple((a + b) // 2 for a, b in zip(hi, lo)), (0, 0, 0)]
            for py in range(4):
                for pxi in range(4):
                    x, y = bxi * 4 + pxi, by * 4 + py
                    if x >= w or y >= h:
                        continue
                    ci = (bits >> (2 * (py * 4 + pxi))) & 3
                    px[x, y] = pal[ci] + (255,)   # force opaque regardless of the original 1-bit alpha
    return img


def uri_image(uri):
    return Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))).convert("RGBA")


# target key -> (PRM patch function, decimation budget)
MESH_TARGETS = {
    "sword": patch_prm,
    "pack": patch_prm_pack,
    "hammer": functools.partial(patch_prm, to_chunk=hammer_to_chunk, double_sided=True),
    "suzumeweapon": functools.partial(patch_prm, to_chunk=flute_to_chunk),
    "kunoichispear": functools.partial(patch_prm, to_chunk=kunoichi_spear_to_chunk),
    "shunbow": functools.partial(patch_prm_pack, bone_idx=SHUN_BOW_BONE),
}


def mesh_chunks_for_level(target, chunks):
    """Map a level_chunk_finder.locate() result to (targets, hide) for a given mesh target key."""
    if target == "hammer":
        # Futo's hammer = the Club_Samurai mesh (head chunk); handle + end are hidden so the imported
        # model becomes the whole weapon. NOTE: this is the shared samurai-club mesh, so the swap also
        # changes enemy samurai clubs (Futo's own hammer is a runtime instance, not a static mesh).
        h = chunks.get("hammer")
        if not h:
            raise LookupError("hammer chunks not found in this level")
        return [h["head"]], h["hide"]
    if target == "sword":
        # 307 is the sword, but the game swaps to a SEPARATE flat "glow blade" card (319) during
        # attack frames. Patching only 307 leaves that card vanilla, so mid-swing the weapon appears
        # to turn back into the stock sword. Patch both with the same model (studio_to_chunk is rigid,
        # so the geometry lands in the same place either way).
        # blade/sheath can legitimately be None here: e.g. a PREVIOUS mod in this same bake session
        # already overwrote chunk 307's geometry (level_chunk_finder.locate signature-matches by
        # position), which is exactly why locate() itself no longer aborts on this -- it must not take
        # down hammer/flute's own (perfectly resolvable) lookups as collateral damage.
        if not chunks.get("blade") or not chunks.get("sheath_vertex"):
            raise LookupError("sword blade/sheath not found in this level")
        tg = [chunks["blade"]]
        if chunks.get("glow"):
            tg.append(chunks["glow"])
        return tg, [chunks["sheath_vertex"]]
    if target == "pack":
        if not chunks.get("pack"):
            raise LookupError("pack chunk not found in this level")
        return [chunks["pack"]], []
    if target == "suzumeweapon":
        fl = chunks.get("flute")
        if not fl:
            raise LookupError("flute chunk not found in this level (Suzume not present)")
        return [fl], []
    if target == "kunoichispear":
        # Two file pieces (blade on Sword_Ninja_01, handle on Bow_Ninja) that read as one weapon --
        # same philosophy as the hammer: a custom imported model becomes the WHOLE spear on the
        # larger blade chunk, and the original handle piece is hidden so it doesn't poke out
        # alongside a differently-shaped custom model. Texture reskins (which don't call this) keep
        # both pieces separately visible/swappable instead -- see SLOT_TEX's KunoichiSpear /
        # KunoichiSpearHandle.
        ks = chunks.get("kunoichi_spear")
        if not ks or not ks.get("blade"):
            raise LookupError("kunoichi spear chunk not found in this level (Kunoichi not present)")
        # hide wants raw vertex-chunk IDs (ints), same convention as hammer's hide list -- NOT the
        # (vc,ic) tuples "targets" uses.
        return [ks["blade"]], ([ks["handle"][0]] if ks.get("handle") else [])
    if target == "shunbow":
        # Same two-piece philosophy as kunoichispear: a custom imported model becomes the whole bow
        # on the main (larger) chunk, rigidly bound to its dominant bone (SHUN_BOW_BONE -- no bend,
        # see patch_prm_pack), and the second piece is hidden.
        sb = chunks.get("shun_bow")
        if not sb or not sb.get("main"):
            raise LookupError("shun bow chunk not found in this level (Shun not present)")
        return [sb["main"]], ([sb["piece2"][0]] if sb.get("piece2") else [])
    raise ValueError(target)


def _apply_tex_jobs(raw, tex_jobs, zip_rel, name_override=None, logs=None):
    """Apply each (slot, name_sub, img, label) job present in this level's TEX bytes; skip
    (with a note) the ones that aren't. `name_override` maps slot -> replacement texture name
    (used after the sword split, so a Sword reskin lands on Hiro's own texture only).
    Returns (patched_bytes_or_None, applied_any)."""
    emit = logs.append if logs is not None else print
    data = raw
    applied = False
    for slot, name_sub, img, label in tex_jobs:
        target = (name_override or {}).get(slot, name_sub)
        present = any(target in e['nm'] for e in entries_raw(bytes(data)) if e['fc'] == 'DXT1')
        if not present:
            emit(f"  [{zip_rel}] skipping texture '{label}': {target!r} not present in this level")
            continue
        emit(f"  [{zip_rel}] patching texture: {label} -> {target}")
        data = patch_tex_bytes(data, target, img, logs)
        applied = True
    return (data if applied else None), applied


# ── mod build ────────────────────────────────────────────────────────────────
def _discover_levels_in(root):
    """Level list for a specific game install root (used when the launcher bakes a declarative
    mod straight into a fresh game copy — the pristine source is that copy, not a backup)."""
    levels = {}
    for path in glob.glob(os.path.join(root, "Scenes", "Locations", "C*", "*.zip")):
        low = os.path.basename(path).lower()
        if any(s in low for s in _EXCLUDE_SUBSTRINGS):
            continue
        zip_rel = os.path.relpath(path, root).replace("\\", "/")
        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                prm_entry = next((n for n in names if n.upper().endswith(".PRM")), None)
                tex_entry = next((n for n in names if n.upper().endswith(".TEX")), None)
                mat_entry = next((n for n in names if n.upper().endswith(".MAT")), None)
        except Exception:
            continue
        if not (prm_entry and tex_entry):
            continue
        levels[zip_rel] = {"zip_rel": zip_rel, "prm_entry": prm_entry,
                            "tex_entry": tex_entry, "mat_entry": mat_entry, "source": path}
    return list(levels.values())


def _enemy_sword_parts(prm_bytes):
    """[(cid, off, vc, ic, vcount, f)] for the enemy samurai SWORDS: the NON-Hiro sword-sized parts on
    Hiro's sword material (find_sword_material only returns Hiro's flag-2 parts, so scan ourselves).
    `off` = the DESCRIPTION chunk offset (for repointing its material); (vc, ic) = mesh chunks."""
    S = sword_material_split
    try:
        mat_idx, _ = S.find_sword_material(prm_bytes)
    except Exception:
        return []
    toc, num = S.prm_toc(prm_bytes)
    out, seen = [], set()
    for cid, off, w in S.prm_desc_chunks(prm_bytes):
        if (w[4] >> 16) != mat_idx:
            continue
        r = S.prm_desc_vertex_chunk(prm_bytes, w)
        if not r:
            continue
        vc, vcount = r
        o, s, f, p = S.prm_entry(prm_bytes, toc, vc)
        # flag 2 = Hiro. The material also carries smaller props (sheath/guard/spear, ~24-79v); the
        # actual samurai SWORD blade is the big mesh (~299v). Only take sword-sized meshes so a
        # spear/prop sharing the material is left untouched.
        if f != S.HIRO_CHUNK_FLAG and s // 40 >= 150 and vc not in seen:
            _, ic = level_chunk_finder.reverse_sidecar(prm_bytes, toc, num, vc)
            if ic is not None:
                seen.add(vc)
                out.append((cid, off, vc, ic, vcount, f))
    return out


# ---- fast level-zip rewriting -------------------------------------------------
# Rebuilding a level zip the naive way (decompress + recompress every entry) is the bulk of bake
# time — each campaign level is ~34 MB and there are ~20 of them. Since only the prm/mat/tex change,
# we (a) copy every UNCHANGED entry's raw compressed bytes straight through (no decompress/recompress)
# and (b) write the CHANGED entries STORED/uncompressed (the game already reads STORED members, so
# this is safe and skips the slow deflate). ~4x faster per level. All writes are manual so header
# offsets stay consistent (mixing with ZipFile.writestr trips Python's overlap check).
def _zip_append(zout, zinfo, data):
    zinfo.header_offset = zout.fp.tell()
    zout._writecheck(zinfo)
    zout.fp.write(zinfo.FileHeader())
    zout.fp.write(data)
    zout.start_dir = zout.fp.tell()
    zout.filelist.append(zinfo)
    zout.NameToInfo[zinfo.filename] = zinfo


def _zip_info_like(src_info, compress_type):
    zi = zipfile.ZipInfo(src_info.filename, date_time=src_info.date_time)
    zi.compress_type = compress_type
    zi.external_attr = src_info.external_attr
    zi.internal_attr = src_info.internal_attr
    zi.create_system = src_info.create_system
    return zi


def _zip_raw_bytes(rawfp, info):
    """Return a member's already-compressed bytes from the source file, or None if the local header
    can't be parsed (falls back to a decompress on the caller side)."""
    rawfp.seek(info.header_offset)
    lfh = rawfp.read(30)
    if lfh[:4] != b"PK\x03\x04":
        return None
    fn = int.from_bytes(lfh[26:28], "little")
    ex = int.from_bytes(lfh[28:30], "little")
    rawfp.seek(info.header_offset + 30 + fn + ex)
    return rawfp.read(info.compress_size)


# ---- parallel per-level baking -----------------------------------------------
# Every campaign level is baked independently (its own PRM split + mesh patch + texture), so the ~20
# levels fan out across CPU cores. `_bake_one_level` is a top-level, picklable worker; shared inputs
# (mesh geometry, textures, flags) are pushed into each worker once via an initializer so they aren't
# re-pickled per task. Any failure falls back to a single process, so it can never be worse than serial.
_BAKE_SHARED = None


def _bake_worker_init(shared):
    global _BAKE_SHARED
    _BAKE_SHARED = shared
    _MIP_ENC_CACHE.clear()          # each worker gets its own texture-encode cache


def _deflate_l1(data):
    c = zlib.compressobj(1, zlib.DEFLATED, -15)     # raw deflate, fast level
    return c.compress(data) + c.flush()


def _zip_put(zout, src_info, data, compress):
    """Append `data` as a new member. compress=True -> deflate level 1 (small); False -> STORED (fast)."""
    if compress:
        body = _deflate_l1(data)
        zi = _zip_info_like(src_info, zipfile.ZIP_DEFLATED)
        zi.compress_size = len(body); zi.file_size = len(data)
    else:
        body = data
        zi = _zip_info_like(src_info, zipfile.ZIP_STORED)
        zi.compress_size = zi.file_size = len(data)
    zi.CRC = zlib.crc32(data) & 0xffffffff
    _zip_append(zout, zi, body)


def _clean_split_texture_alpha(tex, slot, new_tex_name, tex_jobs, logs):
    """After split_group clones a shared weapon material's texture, neutralize any legacy DXT1
    cutout-alpha it inherited (see force_opaque_dxt1) -- a custom model's own UVs can land on those
    regions by chance, showing up as unexpected transparency/"see-through" holes. Originally
    Hammer-only; generalized here since the same shared-material-with-real-cutout-regions situation
    applies to every split target (Kunoichi's spear blade/handle, Shun's bow both pieces, ...).

    If a texture-reskin job for this slot runs LATER in this same bake, that job fully re-encodes
    every mip anyway, so a cheap mip0-only pre-clean (force_opaque_dxt1) is enough here. If nothing
    else will touch this texture (a mesh-only import), mip0-only would leave cutout-alpha live at
    mip>=1, so decode the original artwork (mip0, forced opaque) and push it through the proven-safe
    FULL mip-chain re-encode instead of force_opaque_dxt1's in-place surgery (which crashes ninja.exe
    past mip0)."""
    S = sword_material_split
    if any(j[0] == slot for j in tex_jobs):
        return bytes(S.force_opaque_dxt1(bytearray(tex), new_tex_name))
    img = decode_mip0_opaque(tex, new_tex_name)
    return patch_tex_bytes(tex, new_tex_name, img, logs)


def _bake_one_level(lv):
    """Bake one level. Reads shared inputs from _BAKE_SHARED (set by the pool initializer or inline).
    Returns (zip_rel, level_zip_bytes_or_None, split_ok_bool, log_lines)."""
    sh = _BAKE_SHARED
    game_root, mesh_geo, tex_jobs = sh["game_root"], sh["mesh_geo"], sh["tex_jobs"]
    hiro_sword, enemy_sword, split_sword = sh["hiro_sword"], sh["enemy_sword"], sh["split_sword"]
    split_flute = sh["split_flute"]
    split_hammer = sh["split_hammer"]
    split_kunoichi_spear = sh["split_kunoichi_spear"]
    split_kunoichi_spear_handle = sh["split_kunoichi_spear_handle"]
    split_shun_bow = sh["split_shun_bow"]
    split_shun_bow_2 = sh["split_shun_bow_2"]
    compress = sh.get("compress", True)     # parallel path compresses (small); serial fallback stores (fast)
    logs = []
    zip_rel, prm_entry, tex_entry = lv["zip_rel"], lv["prm_entry"], lv["tex_entry"]
    mat_entry = lv.get("mat_entry")
    if game_root:
        src = os.path.join(game_root, zip_rel.replace("/", os.sep))
    else:
        try:
            src = pristine_zip(zip_rel)
        except FileNotFoundError:
            return (zip_rel, None, False, logs)
    if not os.path.isfile(src):
        return (zip_rel, None, False, logs)

    zin = zipfile.ZipFile(src)
    prm = mat = tex = None
    name_override = None
    split_ok = False
    enemy_parts = (_enemy_sword_parts(bytearray(zin.read(prm_entry)))
                   if enemy_sword and (split_sword or "sword" in mesh_geo) else [])

    if split_sword and mat_entry:
        try:
            S = sword_material_split
            r_prm, r_mat, r_tex = zin.read(prm_entry), zin.read(mat_entry), zin.read(tex_entry)
            if hiro_sword:
                prm, mat, tex, sinfo = S.split_level(r_prm, r_mat, r_tex)
                for (cid, off, vc, ic, vcount, f) in enemy_parts:
                    prm = S.prm_set_material(prm, off, sinfo['new_material'])
            else:
                mat_idx, _ = S.find_sword_material(bytearray(r_prm))
                group = [(cid, off, vc, vcount, f) for (cid, off, vc, ic, vcount, f) in enemy_parts]
                prm, mat, tex, sinfo = S.split_group(bytearray(r_prm), bytearray(r_mat),
                                                     bytearray(r_tex), mat_idx, group,
                                                     S.NEW_TEX_NAME, S.NEW_MAT_NAME)
            name_override = {"Sword": S.NEW_TEX_NAME}
            split_ok = True
            logs.append(f"  [{zip_rel}] sword split -> material {sinfo['new_material']} "
                        f"(hiro={hiro_sword}, enemy_swords={len(enemy_parts)})")
        except Exception as e:
            logs.append(f"  [{zip_rel}] sword split skipped ({type(e).__name__}: {e})")

    flute_split_ok = False
    if split_flute and mat_entry:
        try:
            S = sword_material_split
            r_prm = prm if prm is not None else zin.read(prm_entry)
            r_mat = mat if mat is not None else zin.read(mat_entry)
            r_tex = tex if tex is not None else zin.read(tex_entry)
            mat_idx, rows = S.find_flute_parts(bytearray(r_prm))
            if mat_idx is None:
                logs.append(f"  [{zip_rel}] flute split skipped: Suzume not present")
            else:
                group = [(cid, off, vc, vcount, f) for (cid, off, vc, vcount, f) in rows]
                prm, mat, tex, finfo = S.split_group(bytearray(r_prm), bytearray(r_mat),
                                                     bytearray(r_tex), mat_idx, group,
                                                     NEW_FLUTE_TEX_NAME, NEW_FLUTE_TEX_NAME)
                tex = _clean_split_texture_alpha(tex, "Blowpipe", NEW_FLUTE_TEX_NAME, tex_jobs, logs)
                name_override = dict(name_override or {})
                name_override["Blowpipe"] = NEW_FLUTE_TEX_NAME
                flute_split_ok = True
                logs.append(f"  [{zip_rel}] flute split -> material {finfo['new_material']}")
        except Exception as e:
            logs.append(f"  [{zip_rel}] flute split skipped ({type(e).__name__}: {e})")

    hammer_split_ok = False
    if split_hammer and mat_entry:
        try:
            S = sword_material_split
            r_prm = prm if prm is not None else zin.read(prm_entry)
            r_mat = mat if mat is not None else zin.read(mat_entry)
            r_tex = tex if tex is not None else zin.read(tex_entry)
            mat_idx, rows = S.find_hammer_parts(bytearray(r_prm))
            if mat_idx is None:
                logs.append(f"  [{zip_rel}] hammer split skipped: Futo not present")
            else:
                group = [(cid, off, vc, vcount, f) for (cid, off, vc, vcount, f) in rows]
                prm, mat, tex, hinfo = S.split_group(bytearray(r_prm), bytearray(r_mat),
                                                     bytearray(r_tex), mat_idx, group,
                                                     NEW_HAMMER_TEX_NAME, NEW_HAMMER_TEX_NAME)
                tex = _clean_split_texture_alpha(tex, "Hammer", NEW_HAMMER_TEX_NAME, tex_jobs, logs)
                name_override = dict(name_override or {})
                name_override["Hammer"] = NEW_HAMMER_TEX_NAME
                hammer_split_ok = True
                logs.append(f"  [{zip_rel}] hammer split -> material {hinfo['new_material']}")
        except Exception as e:
            logs.append(f"  [{zip_rel}] hammer split skipped ({type(e).__name__}: {e})")

    spear_split_ok = False
    if split_kunoichi_spear and mat_entry:
        try:
            S = sword_material_split
            r_prm = prm if prm is not None else zin.read(prm_entry)
            r_mat = mat if mat is not None else zin.read(mat_entry)
            r_tex = tex if tex is not None else zin.read(tex_entry)
            mat_idx, rows = S.find_kunoichi_spear_parts(bytearray(r_prm))
            if mat_idx is None:
                logs.append(f"  [{zip_rel}] kunoichi spear split skipped: Kunoichi not present")
            else:
                group = [(cid, off, vc, vcount, f) for (cid, off, vc, vcount, f) in rows]
                prm, mat, tex, spinfo = S.split_group(bytearray(r_prm), bytearray(r_mat),
                                                      bytearray(r_tex), mat_idx, group,
                                                      NEW_SPEAR_TEX_NAME, NEW_SPEAR_TEX_NAME)
                tex = _clean_split_texture_alpha(tex, "KunoichiSpear", NEW_SPEAR_TEX_NAME, tex_jobs, logs)
                name_override = dict(name_override or {})
                name_override["KunoichiSpear"] = NEW_SPEAR_TEX_NAME
                spear_split_ok = True
                logs.append(f"  [{zip_rel}] kunoichi spear split -> material {spinfo['new_material']}")
        except Exception as e:
            logs.append(f"  [{zip_rel}] kunoichi spear split skipped ({type(e).__name__}: {e})")

    spear_handle_split_ok = False
    if split_kunoichi_spear_handle and mat_entry:
        try:
            S = sword_material_split
            r_prm = prm if prm is not None else zin.read(prm_entry)
            r_mat = mat if mat is not None else zin.read(mat_entry)
            r_tex = tex if tex is not None else zin.read(tex_entry)
            mat_idx, rows = S.find_kunoichi_spear_handle_parts(bytearray(r_prm))
            if mat_idx is None:
                logs.append(f"  [{zip_rel}] kunoichi spear handle split skipped: Kunoichi not present")
            else:
                group = [(cid, off, vc, vcount, f) for (cid, off, vc, vcount, f) in rows]
                prm, mat, tex, shinfo = S.split_group(bytearray(r_prm), bytearray(r_mat),
                                                      bytearray(r_tex), mat_idx, group,
                                                      NEW_SPEAR_HANDLE_TEX_NAME, NEW_SPEAR_HANDLE_TEX_NAME)
                tex = _clean_split_texture_alpha(tex, "KunoichiSpearHandle", NEW_SPEAR_HANDLE_TEX_NAME, tex_jobs, logs)
                name_override = dict(name_override or {})
                name_override["KunoichiSpearHandle"] = NEW_SPEAR_HANDLE_TEX_NAME
                spear_handle_split_ok = True
                logs.append(f"  [{zip_rel}] kunoichi spear handle split -> material {shinfo['new_material']}")
        except Exception as e:
            logs.append(f"  [{zip_rel}] kunoichi spear handle split skipped ({type(e).__name__}: {e})")

    shun_bow_split_ok = False
    if split_shun_bow and mat_entry:
        try:
            S = sword_material_split
            r_prm = prm if prm is not None else zin.read(prm_entry)
            r_mat = mat if mat is not None else zin.read(mat_entry)
            r_tex = tex if tex is not None else zin.read(tex_entry)
            mat_idx, rows = S.find_shun_bow_parts(bytearray(r_prm))
            if mat_idx is None:
                logs.append(f"  [{zip_rel}] shun bow split skipped: Shun not present")
            else:
                group = [(cid, off, vc, vcount, f) for (cid, off, vc, vcount, f) in rows]
                prm, mat, tex, sbinfo = S.split_group(bytearray(r_prm), bytearray(r_mat),
                                                      bytearray(r_tex), mat_idx, group,
                                                      NEW_SHUN_BOW_TEX_NAME, NEW_SHUN_BOW_TEX_NAME)
                tex = _clean_split_texture_alpha(tex, "ShunBow", NEW_SHUN_BOW_TEX_NAME, tex_jobs, logs)
                name_override = dict(name_override or {})
                name_override["ShunBow"] = NEW_SHUN_BOW_TEX_NAME
                shun_bow_split_ok = True
                logs.append(f"  [{zip_rel}] shun bow split -> material {sbinfo['new_material']}")
        except Exception as e:
            logs.append(f"  [{zip_rel}] shun bow split skipped ({type(e).__name__}: {e})")

    shun_bow_2_split_ok = False
    if split_shun_bow_2 and mat_entry:
        try:
            S = sword_material_split
            r_prm = prm if prm is not None else zin.read(prm_entry)
            r_mat = mat if mat is not None else zin.read(mat_entry)
            r_tex = tex if tex is not None else zin.read(tex_entry)
            mat_idx, rows = S.find_shun_bow_2_parts(bytearray(r_prm))
            if mat_idx is None:
                logs.append(f"  [{zip_rel}] shun bow piece2 split skipped: Shun not present")
            else:
                group = [(cid, off, vc, vcount, f) for (cid, off, vc, vcount, f) in rows]
                prm, mat, tex, sb2info = S.split_group(bytearray(r_prm), bytearray(r_mat),
                                                       bytearray(r_tex), mat_idx, group,
                                                       NEW_SHUN_BOW_2_TEX_NAME, NEW_SHUN_BOW_2_TEX_NAME)
                tex = _clean_split_texture_alpha(tex, "ShunBow2", NEW_SHUN_BOW_2_TEX_NAME, tex_jobs, logs)
                name_override = dict(name_override or {})
                name_override["ShunBow2"] = NEW_SHUN_BOW_2_TEX_NAME
                shun_bow_2_split_ok = True
                logs.append(f"  [{zip_rel}] shun bow piece2 split -> material {sb2info['new_material']}")
        except Exception as e:
            logs.append(f"  [{zip_rel}] shun bow piece2 split skipped ({type(e).__name__}: {e})")

    if mesh_geo:
        raw_prm = prm if prm is not None else zin.read(prm_entry)
        prm_bytes = bytearray(raw_prm)
        try:
            chunks = level_chunk_finder.locate(bytearray(raw_prm))
        except LookupError as e:
            logs.append(f"  [{zip_rel}] skipping mesh patch(es): {e}")
            chunks = None
        if chunks is not None:
            for t, (verts, tris) in mesh_geo.items():
                if t == "sword" and not hiro_sword:
                    continue
                # Optional signatures (flute/hammer) legitimately aren't in every level -- skip just
                # that one target here instead of aborting every mesh patch for the whole level.
                try:
                    targets, hide = mesh_chunks_for_level(t, chunks)
                except LookupError as e:
                    logs.append(f"  [{zip_rel}] skipping {t}: {e}")
                    continue
                logs.append(f"  [{zip_rel}] patching {t} mesh -> chunks {targets} hide {hide}")
                prm_bytes = MESH_TARGETS[t](prm_bytes, verts, tris, targets, hide)
            if enemy_parts and "sword" in mesh_geo:
                et = [(vc, ic) for (cid, off, vc, ic, vcount, f) in enemy_parts]
                v, tr = mesh_geo["sword"]
                logs.append(f"  [{zip_rel}] patching enemy swords -> chunks {et}")
                prm_bytes = patch_prm(prm_bytes, v, tr, targets=et, hide=[])
        prm = prm_bytes

    if tex_jobs:
        patched, _ = _apply_tex_jobs(tex if tex is not None else zin.read(tex_entry),
                                     tex_jobs, zip_rel, name_override, logs)
        if patched is not None:
            tex = patched

    if prm is None and tex is None and mat is None:
        zin.close()
        return (zip_rel, None, split_ok, logs)

    buf = io.BytesIO()
    rawfp = open(src, "rb")
    try:
        with zipfile.ZipFile(buf, "w") as zlevel:
            for it in zin.infolist():
                newdata = None
                if prm is not None and it.filename == prm_entry:
                    newdata = bytes(prm)
                elif mat is not None and mat_entry and it.filename == mat_entry:
                    newdata = bytes(mat)
                elif tex is not None and it.filename == tex_entry:
                    newdata = bytes(tex)
                if newdata is not None:
                    _zip_put(zlevel, it, newdata, compress)         # changed entry
                else:
                    raw = _zip_raw_bytes(rawfp, it)
                    if raw is not None and len(raw) == it.compress_size:
                        zi = _zip_info_like(it, it.compress_type)   # unchanged -> raw passthrough
                        zi.flag_bits = it.flag_bits & ~0x08
                        zi.CRC = it.CRC
                        zi.compress_size = it.compress_size
                        zi.file_size = it.file_size
                        _zip_append(zlevel, zi, raw)
                    else:
                        _zip_put(zlevel, it, zin.read(it.filename), compress)
    finally:
        rawfp.close()
    zin.close()
    return (zip_rel, buf.getvalue(), split_ok, logs)


def _apply_one_cached_level(args):
    """One level's worth of work for the pre-baked cache's apply path: raw-copy every unchanged
    entry, reconstruct+recompress the handful that changed, write the result. Standalone (not a
    closure) so it can run in a worker process — the full-bake path already parallelizes across
    levels this same way (see _run_level_bakes) and profiling showed the cache path needed it too:
    single-process, DEFLATE on a changed 80+MB texture entry alone was costing ~1s per level, and
    with 22 levels running serially that added up to noticeably more than the full bake's own
    (parallel) wall-clock time despite doing genuinely less total work."""
    mod_zip, zip_rel, dst, entries, changed_list = args
    changed = set(changed_list)
    with open(dst, "rb") as f:
        old_outer = f.read()
    old_z = zipfile.ZipFile(io.BytesIO(old_outer))
    with zipfile.ZipFile(mod_zip) as z:
        out_entries = []
        for name in entries:
            if name in changed:
                ob = old_z.read(name) if name in old_z.namelist() else b""
                ops, new_len = _unpack_diff(z.read(f"baked/{zip_rel}/{name}.diff"))
                data = _apply_block_diff(ob, ops, new_len)
                out_entries.append((name,) + _deflate_entry(data))
            else:
                info = old_z.getinfo(name)
                try:
                    raw = _read_raw_entry(old_z, info)
                    out_entries.append((name, info.compress_type, info.CRC,
                                         info.compress_size, info.file_size, raw))
                except Exception:
                    out_entries.append((name,) + _deflate_entry(old_z.read(name)))
    _write_raw_zip(dst, out_entries)
    return zip_rel


def _bake_worker_count(n):
    if os.environ.get("MODBAKE_SINGLE"):            # manual single-process override / fallback
        return 1
    forced = os.environ.get("MODBAKE_WORKERS")      # tuning / override
    if forced:
        return max(1, min(int(forced), n))
    try:
        cpu = os.cpu_count() or 1
    except Exception:
        cpu = 1
    if cpu <= 1 or n <= 2:                           # not worth the process overhead
        return 1
    return max(1, min(cpu, n, 12))


def _run_level_bakes(levels, shared, cb=None):
    """Bake every level, in parallel across cores when worthwhile, else serially. Always returns a
    list of (zip_rel, data_or_None, split_ok, logs). Falls back to single-process on any error."""
    nw = _bake_worker_count(len(levels))
    if nw > 1:
        try:
            import multiprocessing as mp
            ctx = mp.get_context("spawn")
            results = []
            with ctx.Pool(nw, initializer=_bake_worker_init, initargs=(dict(shared, compress=True),)) as pool:
                for i, r in enumerate(pool.imap_unordered(_bake_one_level, levels), 1):
                    results.append(r)
                    if cb:
                        cb(f"Baking levels… {i}/{len(levels)}")
            return results
        except Exception as e:
            print(f"  [bake] parallel unavailable ({type(e).__name__}: {e}) — single process")
    # single process (few cores, or parallel failed): STORED = fast, no recompress
    _bake_worker_init(dict(shared, compress=False))
    return [_bake_one_level(lv) for lv in levels]


def build_level_outputs(payload, game_root=None, options=None, cb=None):
    """Bake a studio payload's mesh/texture changes into level zips and return
    (level_outputs, what): level_outputs maps zip_rel -> patched level zip bytes, `what` is a
    human-readable change list. Shared by convert_full (writes a standalone baked mod zip) and
    apply_to_game (the launcher bakes a declarative mod straight into a game copy).

    payload: {manifest, obj?, layer_tex?, meshes?: {target:{obj,source,has_uvs,layer_tex}},
    textures?: [{slot,dataURI}], console_script?}. `obj`/`manifest.target` is the legacy
    single-mesh form. When game_root is set, that install's level zips are the pristine source
    and only its levels are baked; otherwise discover_levels()/pristine_zip() are used.

    Changes apply across EVERY level carrying the matching asset (chunk signature for meshes,
    resource name for textures), since Hiro's gear is a per-level-compiled copy of one shared
    asset. A level missing a given asset is skipped for that change; a level with nothing to
    patch is left out entirely."""
    manifest = payload["manifest"]
    script = payload.get("console_script")
    textures = payload.get("textures") or []
    options = options or payload.get("options") or {}
    hiro_sword = options.get("hiro_sword", True)     # apply a Sword change to Hiro (default on)
    enemy_sword = bool(options.get("enemy_sword"))   # ...and/or the samurai enemies (default off)
    if game_root:
        levels_override = _discover_levels_in(game_root)
        def _pristine(zip_rel):
            return os.path.join(game_root, zip_rel.replace("/", os.sep))
    else:
        levels_override = None
        _pristine = pristine_zip

    meshes = dict(payload.get("meshes") or {})
    if payload.get("obj"):   # legacy single-mesh shape folds into the same dict
        t = manifest.get("target")
        meshes.setdefault(t, {"obj": payload["obj"], "source": manifest.get("source"),
                               "has_uvs": manifest.get("has_uvs"), "layer_tex": payload.get("layer_tex")})

    for t in meshes:
        if t not in MESH_TARGETS:
            raise ValueError(f"mesh replacement only supports {list(MESH_TARGETS)} so far (got {t!r})")
    # A mod may carry nothing but LEVELS. That is a complete mod -- the launcher installs the scene
    # into the game's own Locations folder -- and there is nothing here for the baker to do, so this
    # returns empty-handed instead of raising. Before this, exporting a level-only mod worked, the
    # level installed, and then the bake reported "nothing to build" for a mod that had succeeded.
    if not meshes and not textures and not script:
        if payload.get("levels") or payload.get("has_levels"):
            return {}, []
        raise ValueError("nothing to build — no model, no changed textures, no console script, "
                         "no levels")

    # A script-only mod needs no level data at all, so skip the 34MB-per-level copies entirely.
    needs_level = bool(meshes or textures)
    level_outputs = {}   # zip_rel -> patched level zip bytes
    _MIP_ENC_CACHE.clear()   # fresh texture-encode cache per build (keys are id(img))
    what = []

    if needs_level:
        levels = levels_override if levels_override is not None else discover_levels()
        if not levels:
            raise FileNotFoundError("no levels found (game_path invalid and no bundled level backups)")

        mesh_geo = {}   # target -> (verts, tris), prepared once and reused for every level
        # A slot with no SLOT_TEX entry used to raise a bare KeyError here, surfacing as an
        # unexplained error on Play. Name the slot instead.
        unknown = [t["slot"] for t in textures if t["slot"] not in SLOT_TEX]
        if unknown:
            raise ValueError("this mod reskins " + ", ".join(sorted(set(unknown)))
                             + " but the installer has no texture mapping for "
                             + ("those slots" if len(unknown) > 1 else "that slot")
                             + " (known: " + ", ".join(sorted(SLOT_TEX)) + ")")
        tex_jobs = [(t["slot"], SLOT_TEX[t["slot"]], uri_image(t["dataURI"]), t["slot"]) for t in textures]
        for t, m in meshes.items():
            verts, tris = load_obj_text(m["obj"])
            print(f"studio OBJ ({t}): {len(verts)}v / {len(tris)//3}t (source: {m.get('source')}, "
                  f"uvs: {m.get('has_uvs')})")
            # double_sided targets (hammer) emit every triangle in BOTH windings at bake time, so
            # their index count doubles past what MAX_TRIS was sized for (u16 index-count field) --
            # halve the budget going in rather than let build_index overflow it.
            budget = MAX_TRIS // 2 if t == "hammer" else MAX_TRIS
            verts, tris = decimate(verts, tris, budget)
            mesh_geo[t] = (verts, tris)
            if m.get("layer_tex"):
                slot = TARGET_SLOT[t]
                tex_jobs.append((slot, SLOT_TEX[slot], uri_image(m["layer_tex"]["dataURI"]),
                                 slot + " (model texture)"))

        # Hiro's sword shares material "Weapons/Sword_Ninja_01_WPN_LN" with the enemy samurai swords
        # AND their spears/other props. A plain reskin bleeds onto ALL of them. So we ALWAYS isolate:
        # move the swords we're reskinning (Hiro if hiro_sword, the samurai blades if enemy_sword) onto
        # their OWN material+texture and reskin that — spears and everything else keep the original.
        sword_tex = any(j[0] == "Sword" for j in tex_jobs)
        if sword_tex and not hiro_sword and not enemy_sword:
            tex_jobs = [j for j in tex_jobs if j[0] != "Sword"]
            sword_tex = False
        split_sword = sword_tex and (hiro_sword or enemy_sword)

        # Suzume's flute shares "Weapons/Blowpipe_Ninja_01_WPN" with any other character using the
        # same generic prop (e.g. a monk NPC). Same isolation as the sword: always split when the
        # Blowpipe slot is being reskinned, so only Suzume's own copy changes.
        split_flute = any(j[0] == "Blowpipe" for j in tex_jobs)

        # Futo's hammer shares "Weapons/Club_Samurai_Large_01_WPN_LN" with generic samurai-enemy
        # clubs. Same isolation as sword/flute when reskinning -- but ALSO split on a mesh-only
        # import with no texture change: the shared texture has real legacy cutout-alpha regions a
        # custom model's own UVs can land on by chance, so a private (alpha-stripped) copy is needed
        # even without an explicit "Hammer" texture job.
        split_hammer = any(j[0] == "Hammer" for j in tex_jobs) or "hammer" in mesh_geo

        # Kunoichi's spear shares "Weapons/Sword_Ninja_01_WPN_LN" with the regular ninja sword (and,
        # in the same level, a spear-wielding samurai enemy's own identically-shaped copy). Same
        # isolation as flute/hammer when reskinning.
        split_kunoichi_spear = (any(j[0] == "KunoichiSpear" for j in tex_jobs)
                                 or "kunoichispear" in mesh_geo)
        # Same isolation for the handle piece (Bow_Ninja_WPN_LN) -- also split on a mesh-only import
        # (no separate texture job), so an imported model always gets a full, unshared weapon.
        split_kunoichi_spear_handle = (any(j[0] == "KunoichiSpearHandle" for j in tex_jobs)
                                        or "kunoichispear" in mesh_geo)

        # Shun's bow shares "Weapons/Bow_Ninja_WPN_LN" with Kunoichi's spear handle (and possibly
        # other archers) and "Weapons/Sword_Ninja_01_WPN_LN" with the regular sword/Kunoichi's spear
        # blade. Also split on a mesh-only import (now supported -- rigid single-bone V52, see
        # MESH_TARGETS/patch_prm_pack/SHUN_BOW_BONE), same isolation reasoning as kunoichispear.
        split_shun_bow = any(j[0] == "ShunBow" for j in tex_jobs) or "shunbow" in mesh_geo
        split_shun_bow_2 = any(j[0] == "ShunBow2" for j in tex_jobs) or "shunbow" in mesh_geo

        shared = {"game_root": game_root, "mesh_geo": mesh_geo, "tex_jobs": tex_jobs,
                  "hiro_sword": hiro_sword, "enemy_sword": enemy_sword, "split_sword": split_sword,
                  "split_flute": split_flute, "split_hammer": split_hammer,
                  "split_kunoichi_spear": split_kunoichi_spear,
                  "split_kunoichi_spear_handle": split_kunoichi_spear_handle,
                  "split_shun_bow": split_shun_bow, "split_shun_bow_2": split_shun_bow_2}
        touched = 0
        split_ok = 0
        flute_split_ok = 0
        hammer_split_ok = 0
        spear_split_ok = 0
        spear_handle_split_ok = 0
        shun_bow_split_ok = 0
        shun_bow_2_split_ok = 0
        for zip_rel, data, sok, logs in _run_level_bakes(levels, shared, cb):
            for line in logs:
                print(line)
                if "flute split -> material" in line:
                    flute_split_ok += 1
                if "hammer split -> material" in line:
                    hammer_split_ok += 1
                if "kunoichi spear split -> material" in line:
                    spear_split_ok += 1
                if "kunoichi spear handle split -> material" in line:
                    spear_handle_split_ok += 1
                if "shun bow split -> material" in line:
                    shun_bow_split_ok += 1
                if "shun bow piece2 split -> material" in line:
                    shun_bow_2_split_ok += 1
            if sok:
                split_ok += 1
            if data is not None:
                level_outputs[zip_rel] = data
                touched += 1

        for t, m in meshes.items():
            what.append(f"{t} mesh -> '{m.get('source')}'")
            if m.get("layer_tex"):
                what.append(f"{t} model texture")
        if textures:
            what.append("reskinned: " + ", ".join(t["slot"] for t in textures))
        what.append(f"applied across {touched}/{len(levels)} levels")
        if split_sword:
            what.append(f"Hiro-only sword material in {split_ok}/{len(levels)} levels")
        if split_flute:
            what.append(f"Suzume-only flute material in {flute_split_ok}/{len(levels)} levels")
        if split_hammer:
            what.append(f"Futo-only hammer material in {hammer_split_ok}/{len(levels)} levels")
        if split_kunoichi_spear:
            what.append(f"Kunoichi-only spear blade material in {spear_split_ok}/{len(levels)} levels")
        if split_kunoichi_spear_handle:
            what.append(f"Kunoichi-only spear handle material in {spear_handle_split_ok}/{len(levels)} levels")
        if split_shun_bow:
            what.append(f"Shun-only bow material in {shun_bow_split_ok}/{len(levels)} levels")
        if split_shun_bow_2:
            what.append(f"Shun-only bow (piece 2) material in {shun_bow_2_split_ok}/{len(levels)} levels")

    return level_outputs, what


def _mod_json(manifest, what):
    """mod.json the launcher reads for a mod's name/version/description/author. The studio now
    sets author + description explicitly; fall back to an auto-generated description otherwise."""
    mod_name = manifest.get("name", "studio_mod")
    desc = manifest.get("description") or ("Mod Studio export: " + "; ".join(what) + ".")
    mj = {
        "name": manifest.get("title") or mod_name.replace("_", " ").title(),
        "version": manifest.get("version", "1.0"),
        "description": desc,
    }
    if manifest.get("author"):
        mj["author"] = manifest["author"]
    if manifest.get("studio_version"):
        mj["studio_version"] = manifest["studio_version"]
    # The launcher that was installed when this mod was made. Informational -- min_launcher is the
    # one that gates anything -- but it is the honest answer to "what was this built against".
    if manifest.get("made_with_launcher"):
        mj["made_with_launcher"] = manifest["made_with_launcher"]
    if manifest.get("min_launcher"):
        mj["min_launcher"] = manifest["min_launcher"]   # launcher version this mod needs
    return mj


def convert_full(payload):
    """Legacy/standalone bake: write a self-contained mod zip (patched level zips + mod.json +
    console_autoexec.txt) and return its path. The launcher can still apply these directly; new
    studio exports use the small declarative format (save_declarative) instead, which the
    launcher bakes at install time via apply_to_game."""
    manifest = payload["manifest"]
    mod_name = manifest.get("name", "studio_mod")
    out_path = payload.get("out_path") or os.path.join(export_mods_dir(), mod_name + "_mod.zip")
    script = payload.get("console_script")
    level_outputs, what = build_level_outputs(payload)
    if script:
        what.append(f"console script ({len(script.splitlines())} lines)")
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zout:
        zout.writestr("mod.json", json.dumps(_mod_json(manifest, what), indent=2))
        for zip_rel, data in level_outputs.items():
            zout.writestr(zip_rel, data)
        if script:
            # Lands in the game folder when the launcher applies the mod, so the dev console can run it
            # on load — this is how a mod carries its own tuning (damage, swing speed, ...).
            zout.writestr("console_autoexec.txt", script)
            print(f"  console script: {len(script.splitlines())} lines -> console_autoexec.txt")
    print(f"wrote {out_path} ({os.path.getsize(out_path):,}B)")
    return out_path


def convert_text(obj_text, manifest, out_path=None):
    """Back-compat wrapper: mesh-only conversion."""
    return convert_full({"manifest": manifest, "obj": obj_text, "out_path": out_path})


def png_uri(data):
    return "data:image/png;base64," + base64.b64encode(data).decode()


def _uri_bytes(uri):
    """Raw bytes behind a data:...;base64,... URI (studio textures are already PNG)."""
    return base64.b64decode(uri.split(",", 1)[1])


# ── Declarative mod format ────────────────────────────────────────────────────
# The launcher-managed mod format. A declarative mod is TINY: it stores the studio's *intent*
# (which meshes/textures/script changed, plus the raw assets) rather than pre-baked 34MB level
# zips. The launcher bakes it into the game at install time (apply_to_game) — so the same mod
# can later be applied a different way (e.g. at runtime) without the mod itself changing, and is
# small enough to sync/share (positioning for online cosmetics). mod.json is launcher-readable
# (name/author/description/version) AND carries the change graph under "changes".
DECL_FORMAT = "studio-declarative-1"


# Where a level's files live inside a mod zip, and where they are installed. The game finds a
# custom level by its folder under Scenes/Locations, whose name must be exactly 3 characters (a
# level references "Locations/C02/" at fixed offsets inside its own blobs, so the mint tool rewrites
# that byte for byte and the length has to match).
LEVELS_IN_MOD = "levels/"
LEVELS_IN_GAME = "Scenes/Locations"
# The level every custom scene is cloned from, and the only place a mod needs to get sound from.
BASE_LEVEL_DIR = "TES"
BASE_LEVEL_STEM = "test_level"


def _same_file(a, b):
    import hashlib as _h
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        da, db = _h.md5(), _h.md5()
        for p, d in ((a, da), (b, db)):
            with open(p, "rb") as f:
                for blk in iter(lambda: f.read(1 << 20), b""):
                    d.update(blk)
        return da.hexdigest() == db.hexdigest()
    except OSError:
        return False


def _level_records(payload):
    """The levels a payload wants to ship: [{"name", "code", "paths": {filename: source path}}].

    A level is its scene zip plus the sound siblings the game expects beside it (.WAV/.WHD). They
    are carried as-is: a scene zip is already a complete level, so there is nothing to bake.
    """
    import os as _os
    out = []
    for lv in (payload.get("levels") or []):
        name = str(lv.get("name") or "").strip()
        code = str(lv.get("code") or "").strip().upper()
        paths = {k: v for k, v in (lv.get("paths") or {}).items() if v and _os.path.isfile(v)}
        if not (name and len(code) == 3 and paths):
            continue
        # The sound bank: skip it when it is the base level's, which it is for every scene the
        # studio clones. 37 MB per level, identical on every machine that has the launcher.
        audio_from = None
        # The folder holding the BASE level -- the one this scene was cloned from, which is where
        # its sound came from. The studio passes it, because the game path in settings can point at
        # a different install than the launcher's (it did: one on D:, one on F:), and comparing
        # against the wrong install just means the 37 MB travels for nothing.
        base_dir = (payload or {}).get("base_audio_dir") or _os.path.join(
            game_root_for_levels(payload), LEVELS_IN_GAME.replace("/", _os.sep), BASE_LEVEL_DIR)
        for ext in (".WAV", ".WHD"):
            mine = paths.get(name + ext)
            theirs = _os.path.join(base_dir, BASE_LEVEL_STEM + ext)
            if mine and _os.path.isfile(theirs) and _same_file(mine, theirs):
                paths.pop(name + ext)
                audio_from = "%s/%s" % (BASE_LEVEL_DIR, BASE_LEVEL_STEM)
        rec = {"name": name, "code": code, "paths": paths}
        if audio_from:
            rec["audio_from"] = audio_from
        out.append(rec)
    return out


def game_root_for_levels(payload):
    """The game install a level's files are compared against. The payload may name one; otherwise
    the studio's configured game path is used."""
    p = (payload or {}).get("game_path")
    if p and os.path.isdir(p):
        return p
    try:
        return studio_game_path() or ""
    except Exception:
        return ""


def save_declarative(payload, out_path=None):
    """Write a declarative mod zip from a studio payload and return its path. Contents:
        mod.json                       (name/author/description/version + "changes" graph)
        assets/meshes/<target>.obj     (+ <target>_tex.png when the mesh carries its own texture)
        assets/textures/<slot>.png
        assets/console_autoexec.txt
        levels/<CODE>/<name>.zip       (+ .WAV/.WHD -- a custom level, installed as a whole)
        preview.<ext>                  (optional; the Mods tab shows it when the mod has no
                                        GameBanana thumbnail of its own)"""
    manifest = payload["manifest"]
    mod_name = manifest.get("name", "studio_mod")
    out_path = out_path or payload.get("out_path") or os.path.join(export_mods_dir(), mod_name + "_mod.zip")

    levels = _level_records(payload)
    meshes = dict(payload.get("meshes") or {})
    if payload.get("obj"):
        t = manifest.get("target")
        meshes.setdefault(t, {"obj": payload["obj"], "source": manifest.get("source"),
                              "has_uvs": manifest.get("has_uvs"), "layer_tex": payload.get("layer_tex")})
    textures = payload.get("textures") or []
    script = payload.get("console_script")
    if not meshes and not textures and not script and not levels:
        raise ValueError("nothing to export — no model, no changed textures, no console script, "
                         "no levels")

    files = {}           # arcname -> bytes
    changes = {"meshes": {}, "textures": [], "console_script": None, "levels": []}
    what = []
    for t, m in meshes.items():
        if t not in MESH_TARGETS:
            raise ValueError(f"mesh replacement only supports {list(MESH_TARGETS)} so far (got {t!r})")
        obj_arc = f"assets/meshes/{t}.obj"
        files[obj_arc] = (m["obj"] or "").encode("utf-8")
        entry = {"source": m.get("source"), "has_uvs": m.get("has_uvs"), "obj": obj_arc, "layer_tex": None}
        if m.get("layer_tex"):
            tex_arc = f"assets/meshes/{t}_tex.png"
            files[tex_arc] = _uri_bytes(m["layer_tex"]["dataURI"])
            entry["layer_tex"] = tex_arc
        changes["meshes"][t] = entry
        what.append(f"{t} mesh -> '{m.get('source')}'")
    for tj in textures:
        slot = tj["slot"]
        arc = f"assets/textures/{slot}.png"
        files[arc] = _uri_bytes(tj["dataURI"])
        changes["textures"].append({"slot": slot, "file": arc})
    if changes["textures"]:
        what.append("reskinned: " + ", ".join(t["slot"] for t in changes["textures"]))
    if script:
        changes["console_script"] = "assets/console_autoexec.txt"
        files["assets/console_autoexec.txt"] = script.encode("utf-8")
        what.append(f"console script ({len(script.splitlines())} lines)")

    # Levels, carried whole. A scene zip is tens of MB, so it is STORED rather than deflated --
    # it is already a compressed archive and re-compressing it costs minutes for nothing.
    for lv in levels:
        rec = {"name": lv["name"], "code": lv["code"], "files": []}
        if lv.get("audio_from"):
            rec["audio_from"] = lv["audio_from"]
        for fn, src_path in sorted(lv["paths"].items()):
            arc = "%s%s/%s" % (LEVELS_IN_MOD, lv["code"], fn)
            with open(src_path, "rb") as fh:
                files[arc] = fh.read()
            rec["files"].append(arc)
        changes["levels"].append(rec)
        what.append("level '%s'" % lv["name"])

    # Optional preview image. Stored at the zip root under a plain name so the launcher finds it
    # without needing to understand the declarative layout.
    prev = payload.get("preview")
    if prev and prev.get("dataURI"):
        ext = (prev.get("ext") or ".png").lower()
        if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
            ext = ".png"
        files["preview" + ext] = _uri_bytes(prev["dataURI"])

    mod_json = _mod_json(manifest, what)
    mod_json["format"] = DECL_FORMAT
    mod_json["generated"] = manifest.get("generated")
    mod_json["changes"] = changes

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        z.writestr("mod.json", json.dumps(mod_json, indent=2))
        for arc, data in files.items():
            if arc.startswith(LEVELS_IN_MOD) and arc.lower().endswith((".zip", ".wav")):
                z.writestr(arc, data, zipfile.ZIP_STORED)   # already compressed
            else:
                z.writestr(arc, data)
    print(f"wrote declarative mod {out_path} ({os.path.getsize(out_path):,}B)")
    return out_path


BAKE_CACHE_VERSION = 1   # bump whenever build_level_outputs' output format/logic changes, so a
                          # pre-baked cache embedded in an already-uploaded/shared mod zip is
                          # automatically treated as stale instead of silently applying old output.

# A pre-baked cache stores a compact BINARY DIFF per touched level zip, not the whole ~34MB
# rebuilt container — a full-file mod would otherwise balloon from a few hundred KB to hundreds
# of MB (most of a level zip is background art/other assets untouched by any given mod). Diffing
# is block-granular with a byte-level trim at each differing block's edges, which is simple and
# fast (no need to understand each patcher's internal layout) and compresses well since real
# changes are a handful of localized regions in an otherwise-identical file.
_DIFF_BLOCK = 4096


def _compute_block_diff(old, new):
    """(ops, new_len): ops is [(offset, length, replacement_bytes), ...] — the byte ranges where
    `new` differs from `old`, trimmed to the exact differing extent. Handles new being longer or
    shorter than old (appended/truncated data)."""
    ops = []
    common = min(len(old), len(new))
    i = 0
    while i < common:
        end = min(i + _DIFF_BLOCK, common)
        if old[i:end] != new[i:end]:
            lo, hi = i, end
            while lo < hi and old[lo] == new[lo]:
                lo += 1
            while hi > lo and old[hi - 1] == new[hi - 1]:
                hi -= 1
            ops.append((lo, hi - lo, new[lo:hi]))
        i = end
    if len(new) > common:
        ops.append((common, len(new) - common, new[common:]))
    return ops, len(new)


def _apply_block_diff(old, ops, new_len):
    buf = bytearray(old)
    if new_len > len(buf):
        buf.extend(bytes(new_len - len(buf)))
    elif new_len < len(buf):
        del buf[new_len:]
    for offset, length, data in ops:
        buf[offset:offset + length] = data
    return bytes(buf)


def _pack_diff(ops, new_len):
    parts = [struct.pack("<II", new_len, len(ops))]
    for offset, length, data in ops:
        parts.append(struct.pack("<II", offset, length))
        parts.append(data)
    return b"".join(parts)


def _unpack_diff(blob):
    new_len, n = struct.unpack_from("<II", blob, 0)
    pos = 8
    ops = []
    for _ in range(n):
        offset, length = struct.unpack_from("<II", blob, pos)
        pos += 8
        data = blob[pos:pos + length]
        pos += length
        ops.append((offset, length, data))
    return ops, new_len


def _read_raw_entry(zf, info):
    """The still-COMPRESSED bytes for a zip entry, without decompressing it — lets an unchanged
    entry be copied into a reconstructed archive at full I/O speed instead of paying to inflate and
    then re-DEFLATE potentially tens of MB of untouched texture/mesh data (that recompression, done
    for every entry on every install, was the actual reason applying a "pre-baked" cache could be as
    slow as a full bake — this is the fix). Raises on anything unexpected so the caller can fall
    back to the always-correct (just slower) zf.read() path instead of risking corrupt output."""
    zf.fp.seek(info.header_offset)
    fh = zf.fp.read(zipfile.sizeFileHeader)
    fields = struct.unpack(zipfile.structFileHeader, fh)
    if fields[0] != zipfile.stringFileHeader:
        raise ValueError("bad local file header signature")
    name_len, extra_len = fields[10], fields[11]
    zf.fp.seek(name_len + extra_len, 1)
    return zf.fp.read(info.compress_size)


def _deflate_entry(data):
    """(compress_type, crc, compress_size, uncompressed_size, compressed_bytes) for a genuinely
    changed entry — the raw-deflate (no zlib header, matching what a ZIP entry needs) form
    _write_raw_zip expects. A changed entry can itself be tens of MB (e.g. a level's whole texture
    blob) since the diff has to be reconstructed to full size before it can be written at all —
    DEFLATE can't be applied to just the changed sub-range of an already-compressed stream, so this
    recompression is the one remaining real cost in the pre-baked apply path (everything else is
    either a raw byte-copy or a tiny diff). Considered skipping it (ZIP_STORED, ~30% faster) but
    that nearly triples the installed game's size for any level a mod touches (measured: +1.5GB for
    a mod spanning all 22 levels) for a modest speed gain — not worth it as the default, so this
    stays DEFLATE at the fastest level instead."""
    crc = zlib.crc32(data) & 0xffffffff
    co = zlib.compressobj(1, zlib.DEFLATED, -15)
    cdata = co.compress(data) + co.flush()
    return (zipfile.ZIP_DEFLATED, crc, len(cdata), len(data), cdata)


def _write_raw_zip(dst_path, entries):
    """entries: [(name, compress_type, crc, compress_size, uncompressed_size, data), ...] where
    `data` is ALREADY in its final compressed form (raw-copied from a pristine source via
    _read_raw_entry, or DEFLATEd once by the caller for a genuinely changed entry) — this never
    invokes compression itself, unlike zipfile.ZipFile.writestr() which always compresses whatever
    bytes it's given. Written by hand using zipfile's own struct formats (stable, well-documented
    PKZIP layout) rather than zipfile's write path specifically to get that no-recompress property;
    the game doesn't care about the extra per-entry metadata a "real" zip tool would normally
    preserve (timestamps, external attrs) — omitting it is already proven fine (an earlier full
    zipfile-rewrite version of this cache, which also drops all of that, matched a genuine full bake
    byte-for-byte after decompression)."""
    dostime, dosdate = 0, 0b0100001  # 2000-01-01 00:00:00 -- content is what matters, not the timestamp
    central = []
    with open(dst_path, "wb") as f:
        for name, ctype, crc, csize, usize, data in entries:
            offset = f.tell()
            name_b = name.encode("utf-8")
            flag = 0x800 if not name.isascii() else 0
            f.write(struct.pack(zipfile.structFileHeader, zipfile.stringFileHeader,
                                 20, 0, flag, ctype, dostime, dosdate,
                                 crc, csize, usize, len(name_b), 0))
            f.write(name_b)
            f.write(data)
            central.append((name_b, ctype, flag, crc, csize, usize, offset))
        cd_start = f.tell()
        for name_b, ctype, flag, crc, csize, usize, offset in central:
            f.write(struct.pack(zipfile.structCentralDir, zipfile.stringCentralDir,
                                 20, 0, 20, 0, flag, ctype, dostime, dosdate,
                                 crc, csize, usize, len(name_b), 0, 0, 0, 0, 0, offset))
            f.write(name_b)
        cd_size = f.tell() - cd_start
        f.write(struct.pack(zipfile.structEndArchive, zipfile.stringEndArchive,
                             0, 0, len(central), len(central), cd_size, cd_start, 0))


def get_bake_cache_info(mod_zip):
    """{"has", "stale", "options"} describing whatever pre-baked cache (if any) is currently
    embedded in a declarative mod zip. `stale` = the cache exists but was built by an older baker
    version — apply_to_game() already ignores a stale cache on its own; this is for the launcher UI
    to show a badge/warning so the user knows a rebake is worth doing."""
    try:
        with zipfile.ZipFile(mod_zip) as z:
            if "baked/manifest.json" not in z.namelist():
                return {"has": False, "stale": False, "options": {}}
            mf = json.loads(z.read("baked/manifest.json"))
        return {"has": True, "stale": mf.get("baker_version") != BAKE_CACHE_VERSION,
                "options": mf.get("options") or {}}
    except Exception:
        return {"has": False, "stale": False, "options": {}}


def remove_bake_cache(mod_zip):
    """Strip any embedded baked/ cache back out, rewriting the zip with just its declarative source
    (mod.json + raw assets) — the launcher's "Delete bake" action. Returns False if there was no
    cache to remove."""
    with zipfile.ZipFile(mod_zip) as z:
        names = z.namelist()
        keep = [n for n in names if not n.startswith("baked/")]
        if len(keep) == len(names):
            return False
        entries = [(n, z.read(n)) for n in keep]
    tmp_path = mod_zip + ".tmp"
    with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as w:
        for n, data in entries:
            w.writestr(n, data)
    os.replace(tmp_path, mod_zip)
    return True


def bake_to_cache(mod_zip, options=None, cb=None):
    """Compute this declarative mod's full bake — the same patched level bytes apply_to_game() would
    write into a game install — and embed the DIFF against each level's pristine bytes back into the
    mod zip itself under baked/ (a full-file embed would balloon a few-hundred-KB mod to hundreds of
    MB; see _compute_block_diff), alongside a manifest recording the baker version, options used, and
    each touched file's pristine MD5 (apply_to_game() checks that hash before trusting the diff — see
    its docstring). A mod carrying a valid cache installs by patching in place instead of recomputing
    the bake every time: the point of pre-baking a mod before uploading it to GameBanana, so
    installing it is near-instant for everyone else. Doesn't need a configured game_path —
    build_level_outputs falls back to the bundled pristine level backups (discover_levels()) the same
    way Mod Studio's own export does. Re-running this (the launcher's "Bake" action) always replaces
    any existing cache."""
    payload = payload_from_declarative(mod_zip)
    if declares_levels(mod_zip):
        payload = dict(payload or {})
        payload["has_levels"] = True
    level_outputs, what = build_level_outputs(payload, game_root=None, options=options, cb=cb)

    # A level "zip" is itself a container (typically ~68 named entries: one big .prm, a .MAT, a
    # .TEX, etc.) that build_level_outputs fully repacks on every bake — so diffing the OUTER
    # container byte-for-byte is useless (repacking alone makes it look 100% different even when
    # untouched). Diffing per INNER entry instead is what actually pays off: the overwhelming
    # majority of entries come back byte-identical to pristine (free — nothing stored, just copied
    # back at apply time) and only the handful that truly changed need a (small — this project's
    # patchers only ever append+repoint within one file, not shift the whole thing) diff at all.
    file_records = []
    entry_blobs = {}   # (zip_rel, entry_name) -> packed diff bytes, only for entries that changed
    for zip_rel, new_outer in level_outputs.items():
        with open(pristine_zip(zip_rel), "rb") as f:
            old_outer = f.read()
        old_z = zipfile.ZipFile(io.BytesIO(old_outer))
        new_z = zipfile.ZipFile(io.BytesIO(new_outer))
        old_names = set(old_z.namelist())
        new_names = new_z.namelist()
        changed = []
        for name in new_names:
            nb = new_z.read(name)
            if name in old_names:
                ob = old_z.read(name)
                if ob == nb:
                    continue   # identical -- costs nothing, reconstructed straight from pristine
                ops, new_len = _compute_block_diff(ob, nb)
            else:
                ops, new_len = [(0, len(nb), nb)], len(nb)   # a genuinely new entry
            entry_blobs[(zip_rel, name)] = _pack_diff(ops, new_len)
            changed.append(name)
        file_records.append({
            "zip_rel": zip_rel,
            "pristine_md5": hashlib.md5(old_outer).hexdigest(),
            "entries": new_names,     # full entry list the reconstructed container should have
            "changed": changed,       # subset of those with a stored diff
        })

    manifest = {"baker_version": BAKE_CACHE_VERSION, "options": options or {}, "files": file_records}

    with zipfile.ZipFile(mod_zip) as z:
        keep = [(n, z.read(n)) for n in z.namelist() if not n.startswith("baked/")]

    tmp_path = mod_zip + ".tmp"
    with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as w:
        for n, data in keep:
            w.writestr(n, data)
        for (zip_rel, name), blob in entry_blobs.items():
            w.writestr(f"baked/{zip_rel}/{name}.diff", blob)
        w.writestr("baked/manifest.json", json.dumps(manifest))
    os.replace(tmp_path, mod_zip)
    return what


def declares_levels(mod_zip):
    """True if this mod zip carries custom levels. Read from mod.json, no unpacking."""
    try:
        with zipfile.ZipFile(mod_zip) as z:
            mj = json.loads(z.read("mod.json"))
        return bool((mj.get("changes") or {}).get("levels"))
    except Exception:
        return False


def payload_from_declarative(mod_zip):
    """Reconstruct a build payload (the shape build_level_outputs wants) from a declarative mod
    zip. Textures/model-textures are re-expanded to data URIs so the shared baking core is reused
    unchanged."""
    with zipfile.ZipFile(mod_zip) as z:
        mj = json.loads(z.read("mod.json"))
        ch = mj.get("changes") or {}
        meshes = {}
        for t, e in (ch.get("meshes") or {}).items():
            m = {"obj": z.read(e["obj"]).decode("utf-8", "ignore"),
                 "source": e.get("source"), "has_uvs": e.get("has_uvs"), "layer_tex": None}
            if e.get("layer_tex"):
                m["layer_tex"] = {"dataURI": png_uri(z.read(e["layer_tex"]))}
            meshes[t] = m
        textures = [{"slot": t["slot"], "dataURI": png_uri(z.read(t["file"]))}
                    for t in (ch.get("textures") or [])]
        script = z.read(ch["console_script"]).decode("utf-8", "ignore") if ch.get("console_script") else None
    # A mod's console commands can be disabled in the launcher without deleting them.
    if mj.get("console_enabled") is False:
        script = None
    return {"manifest": mj, "meshes": meshes, "textures": textures, "console_script": script}


def is_declarative(mod_zip):
    try:
        with zipfile.ZipFile(mod_zip) as z:
            return json.loads(z.read("mod.json")).get("format") == DECL_FORMAT
    except Exception:
        return False


def _console_script_only(mod_zip):
    """Just the console script text (if any/enabled) without decoding the rest of the declarative
    payload — used on the pre-baked fast path, which has no other need for mesh/texture data."""
    with zipfile.ZipFile(mod_zip) as z:
        mj = json.loads(z.read("mod.json"))
        ch = mj.get("changes") or {}
        if mj.get("console_enabled") is False or not ch.get("console_script"):
            return None
        return z.read(ch["console_script"]).decode("utf-8", "ignore")


def install_mod_levels(mod_zip, game_dir, cb=None):
    """Copy a mod's levels into the game copy. Returns the level names installed.

    Nothing has to be recorded for the removal side: the launcher mirrors the pristine game over
    its copy whenever the mod set changes and deletes whatever is left over, so a level installed
    here disappears when the mod is turned off. The console finds it by scanning the game's
    Locations folder, so there is no registry to update either.
    """
    out = []
    with zipfile.ZipFile(mod_zip) as z:
        try:
            mj = json.loads(z.read("mod.json"))
        except Exception:
            return out
        for rec in ((mj.get("changes") or {}).get("levels") or []):
            code = str(rec.get("code") or "").strip().upper()
            if len(code) != 3:
                continue
            dest = os.path.join(game_dir, LEVELS_IN_GAME.replace("/", os.sep), code)
            os.makedirs(dest, exist_ok=True)
            for arc in (rec.get("files") or []):
                try:
                    data = z.read(arc)
                except KeyError:
                    continue
                with open(os.path.join(dest, os.path.basename(arc)), "wb") as f:
                    f.write(data)
            # The sound bank the mod chose not to carry: taken from the player's own copy of the
            # base level. The game loads <scene>.WAV/.WHD from beside the scene, so they are copied
            # under the scene's name.
            src_stem = rec.get("audio_from")
            if src_stem:
                sd, ss = src_stem.split("/", 1) if "/" in src_stem else (BASE_LEVEL_DIR, src_stem)
                for ext in (".WAV", ".WHD"):
                    src = os.path.join(game_dir, LEVELS_IN_GAME.replace("/", os.sep), sd, ss + ext)
                    dst = os.path.join(dest, (rec.get("name") or code) + ext)
                    if os.path.isfile(src):
                        shutil.copyfile(src, dst)
                    elif cb:
                        cb("level '%s': no %s beside %s/%s -- the launcher's test level provides "
                           "it, so install that once" % (rec.get("name"), ext, sd, ss))
            out.append(rec.get("name") or code)
            if cb:
                cb("Installed level '%s'" % (rec.get("name") or code))
    return out


def mod_levels(mod_zip):
    """The levels a mod declares, without installing anything -- for the Mods tab to show."""
    try:
        with zipfile.ZipFile(mod_zip) as z:
            mj = json.loads(z.read("mod.json"))
        return [{"name": r.get("name"), "code": r.get("code")}
                for r in ((mj.get("changes") or {}).get("levels") or [])]
    except Exception:
        return []


def apply_to_game(mod_zip, game_dir, cb=None, options=None):
    """Bake a declarative mod into a game install: patch its level zips in place and drop
    console_autoexec.txt. game_dir is the launcher's fresh copy of the game (its untouched level
    zips are the pristine source). `options` = per-mod launcher toggles (e.g. {"enemy_sword": True}).
    This is the swappable seam — a future runtime path would consume the same
    payload_from_declarative(mod_zip) without touching files.

    If the mod carries a pre-baked cache (see bake_to_cache) that was built with THIS baker version
    and these exact options, its stored diffs are applied straight onto game_dir's current bytes
    instead of a full mesh/texture recompute. Before trusting a diff for a given level zip, its
    CURRENT bytes in game_dir are hashed and compared to the pristine MD5 recorded at bake time —
    if another already-applied mod touched that same zip first (or the game version differs), the
    hash won't match, and this falls straight through to a full bake instead of risking a diff
    applied against the wrong baseline. Same for a version or options mismatch. Either way a
    stale/mismatched/already-modified cache can never silently apply the wrong output — worst case
    it's just as slow as if there were no cache at all."""
    def _say(msg):
        if cb:
            cb(msg)

    # Levels are installed on every path, before the mesh/texture bake: they are plain file
    # copies and they must land even for a mod that changes nothing else.
    try:
        _lv = install_mod_levels(mod_zip, game_dir, cb)
        if _lv:
            _say("Levels: " + ", ".join(_lv))
    except Exception as _e:
        _say("level install failed: %s" % _e)

    cache = get_bake_cache_info(mod_zip)
    if cache["has"] and not cache["stale"] and cache["options"] == (options or {}):
        with zipfile.ZipFile(mod_zip) as z:
            manifest = json.loads(z.read("baked/manifest.json"))
            files = manifest.get("files", [])
            usable = True
            for rec in files:
                dst = os.path.join(game_dir, rec["zip_rel"].replace("/", os.sep))
                try:
                    h = hashlib.md5()
                    with open(dst, "rb") as f:
                        for chunk in iter(lambda: f.read(1 << 20), b""):
                            h.update(chunk)
                except Exception:
                    usable = False
                    break
                if h.hexdigest() != rec.get("pristine_md5"):
                    usable = False   # already modified by another mod, or a different game version
                    break
            if usable:
                _say(f"Installing {os.path.basename(mod_zip)} (pre-baked)...")
                tasks = [(mod_zip, rec["zip_rel"],
                          os.path.join(game_dir, rec["zip_rel"].replace("/", os.sep)),
                          rec["entries"], rec.get("changed", [])) for rec in files]
                nw = _bake_worker_count(len(tasks))
                done = False
                if nw > 1:
                    try:
                        import multiprocessing as mp
                        ctx = mp.get_context("spawn")
                        with ctx.Pool(nw) as pool:
                            for i, zr in enumerate(pool.imap_unordered(_apply_one_cached_level, tasks), 1):
                                _say(f"Patching levels… {i}/{len(tasks)}")
                        done = True
                    except Exception as e:
                        print(f"  [cache-apply] parallel unavailable ({type(e).__name__}: {e}) — single process")
                if not done:
                    for t in tasks:
                        _apply_one_cached_level(t)
                        _say(f"Patching {os.path.basename(t[1])}")
                script = _console_script_only(mod_zip)
                if script:
                    with open(os.path.join(game_dir, "console_autoexec.txt"), "w", encoding="utf-8") as f:
                        f.write(script)
                return [f"(pre-baked) {len(files)} file(s) applied"]
            # fall through to a full bake below

    payload = payload_from_declarative(mod_zip)
    _say(f"Baking {os.path.basename(mod_zip)}...")
    # The bake must know the mod has levels, or a level-only mod looks empty to it.
    if declares_levels(mod_zip):
        payload = dict(payload or {})
        payload["has_levels"] = True
    level_outputs, what = build_level_outputs(payload, game_root=game_dir, options=options, cb=cb)
    for zip_rel, data in level_outputs.items():
        dst = os.path.join(game_dir, zip_rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as f:
            f.write(data)
        _say(f"Patching {os.path.basename(zip_rel)}")
    script = payload.get("console_script")
    if script:
        with open(os.path.join(game_dir, "console_autoexec.txt"), "w", encoding="utf-8") as f:
            f.write(script)
    return what


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    # Launcher-invoked bake: apply a declarative mod straight into a game install.
    if sys.argv[1] == "--apply-to-game":
        mod_zip, game_dir = sys.argv[2], sys.argv[3]
        options = json.loads(sys.argv[4]) if len(sys.argv) > 4 else None   # per-mod launcher toggles
        what = apply_to_game(mod_zip, game_dir, cb=lambda m: print("  " + m), options=options)
        print("baked: " + "; ".join(what))
        return
    sz = zipfile.ZipFile(sys.argv[1])
    names = sz.namelist()
    manifest = json.loads(sz.read(next(n for n in names if n.endswith("manifest.json"))))
    payload = {"manifest": manifest}
    obj = [n for n in names if n.endswith("model.obj")]
    if obj:
        payload["obj"] = sz.read(obj[0]).decode("utf8", "ignore")
    texs = []
    for n in names:
        if "/textures/" in n and n.lower().endswith(".png"):
            texs.append({"slot": os.path.splitext(os.path.basename(n))[0], "dataURI": png_uri(sz.read(n))})
    if texs:
        payload["textures"] = texs
    lt = [n for n in names if n.endswith("layer_texture.png")]
    if lt:
        payload["layer_tex"] = {"dataURI": png_uri(sz.read(lt[0]))}
    if len(sys.argv) > 2:
        payload["out_path"] = sys.argv[2]
    convert_full(payload)


if __name__ == "__main__":
    main()
