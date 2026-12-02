"""Locate Hiro's sword/sheath/pack PRM chunks in ANY level by signature, instead of the
hardcoded C01-only chunk IDs. Chunk IDs are assigned independently per level's compiled PRM,
but the underlying mesh assets are identical, so exact-byte-size + vertex-position matching
against the known C01 reference chunk uniquely identifies them. Size alone isn't enough in
bigger levels (thousands of chunks -> occasional coincidental same-size unrelated meshes,
e.g. C01 itself has an unrelated chunk 8121 that happens to share blade chunk 307's size) -
position data disambiguates cleanly since two unrelated meshes never share actual vertex
coordinates.

Reference: C01 chunks 307 (blade, V40 stride-40), 312 (sheath, V40 stride-40),
10544 (pack, V52 stride-52, no header, 283 verts + 4 bytes trailing padding).

Suzume's flute is referenced from C02 instead (she isn't a C01 character) -- see REF_LEVEL below,
which maps a name to whichever level zip its reference chunk actually lives in (default: C01).
"""
import struct, zipfile, os, sys, json
def _app_dir(name):
    """Locate an app folder ("magic mod launcher", "mini ninjas model viewer") whichever layout
    this checkout uses: <root>/apps/python/<name> after the reorg, <root>/<name> before it.
    ⚠ WALKS UP rather than counting "..": the shared scripts moved from <root>/Tools to
    <root>/scripts/python, and this module exists at two different depths (here and in the Mod
    Studio's own src/), so no single relative path can be correct for both."""
    import os as _os
    d = _os.path.dirname(_os.path.abspath(__file__))
    for _ in range(8):
        for cand in (_os.path.join(d, "apps", "python", name), _os.path.join(d, name)):
            if _os.path.isdir(cand):
                return cand
        p = _os.path.dirname(d)
        if p == d:
            break
        d = p
    return _os.path.join(d, name)      # last resort: let the caller's isdir/open fail normally

C01_PRM_ENTRY = "Scenes/Locations/C01/C01_NinjaVillage_Main.prm"
C01_ZIP_REL = "Scenes/Locations/C01/C01_NinjaVillage_Main.zip"
C02_PRM_ENTRY = "Scenes/Locations/C02/C02_LeavingHome_Main.prm"
C02_ZIP_REL = "Scenes/Locations/C02/C02_LeavingHome_Main.zip"

REF_CHUNKS = {
    "blade": (307, 40, 9760, 2),
    "sheath": (312, 40, 6368, 2),
    "pack": (10544, 52, 14720, 9),
    # The strap the blade passes through - the "cover" Hiro sheathes into. It shares the
    # BACKPACK's texture (Characters/Ninja/Hiro_Scroll_01), not the sword's.
    "cover": (10489, 40, 1120, 1),
    # The GLOW BLADE: a flat blade-shaped card (63v, paper-thin in Z) on
    # Effects/Magic/Magic_White_Surface_01 that the game shows during attack frames. It is a
    # SEPARATE mesh from the sword, so a model swap that only replaces 307 leaves this one vanilla -
    # which reads in game as "the sword got replaced by the wrong model" mid-swing.
    "glow": (319, 40, 2528, 2),
    # Futo's hammer = the Club_Samurai_Large mesh (shared with samurai enemies): 3 chunks in a row -
    # handle 36v, HEAD 88v (Club_01 texture), end 120v (Club_02/dirt). All 22 levels. The head is the
    # swap target; handle+end get hidden so an imported hammer OBJ becomes the whole weapon.
    "hammer": (243, 40, 3520, 1),
    "hammer_handle": (238, 40, 1440, 1),
    "hammer_end": (248, 40, 4800, 1),
    # Suzume's flute (Weapons/Blowpipe_Ninja_01_WPN), found + user-confirmed in C02 as vchunk 409
    # (ichunk 408, 38v stride-40). Optional in locate() like hammer -- not every level has Suzume.
    "flute": (409, 40, 1520, 1),
    # Kunoichi's spear BLADE -- shares "Weapons/Sword_Ninja_01_WPN_LN" with the regular ninja sword
    # (confirmed via a LIVE GPU vertex-buffer grab while playing as her, not a static guess: captured
    # nv=79/pc=73, bbox 14.25 x 72.89 x 3.98 -- matches C02 vchunk 137 exactly). Found in C02 as
    # vchunk 137 (ichunk 140, 79v stride-40, 8 bytes trailing pad -- same pad pattern documented in
    # project_mini_ninjas_night_tint.md). Optional in locate() like flute -- not every level has her.
    "kunoichi_spear": (137, 40, 3168, 1),
    # Kunoichi's spear HANDLE -- a SEPARATE piece on "Weapons/Bow_Ninja_WPN_LN" (the user named both
    # texture names from the start; the blade alone was an incomplete match). Found in C02 as vchunk
    # 132 (ichunk 135, 20v stride-40, exact size, no pad), immediately TOC-adjacent to the blade
    # (chunk 135 vs 140) and spatially overlapping it (~18 units of shared Y-range at the socket
    # joint) -- confirmed via static position analysis, not a live-test guess this time.
    "kunoichi_spear_handle": (132, 40, 800, 1),
    # Shun's bow -- ALSO "Weapons/Bow_Ninja_WPN_LN" (same material as Kunoichi's spear handle), but
    # a SEPARATE vertex chunk and, unlike every other weapon target so far, stride-52 SKINNED (rigged
    # to his hand bone, not a static V40 prop). Confirmed via a live GPU vertex-buffer grab (exact,
    # 0.0 max per-vertex diff against the file) as C02 vchunk 344 (ichunk 348, 124v, no pad).
    "shun_bow": (344, 52, 6448, 1),
    # Shun's bow, SECOND piece -- on "Weapons/Sword_Ninja_01_WPN_LN" (the user named both texture
    # names, same 2-material pattern as Kunoichi's spear blade+handle). Also stride-52 skinned,
    # confirmed via a live GPU vertex-buffer grab (exact, 0.0 max per-vertex diff) as C02 vchunk 350
    # (ichunk 354, 85v, 12 bytes trailing pad).
    "shun_bow_2": (350, 52, 4432, 1),
}

REF_LEVEL = {
    "flute": (C02_ZIP_REL, C02_PRM_ENTRY),
    "kunoichi_spear": (C02_ZIP_REL, C02_PRM_ENTRY),
    "kunoichi_spear_handle": (C02_ZIP_REL, C02_PRM_ENTRY),
    "shun_bow": (C02_ZIP_REL, C02_PRM_ENTRY),
    "shun_bow_2": (C02_ZIP_REL, C02_PRM_ENTRY),
}


def _here():
    return os.path.dirname(os.path.abspath(__file__))


def _ref_json_path():
    """Bundled beside this file from source, and at the bundle root when frozen."""
    for d in (_here(), getattr(sys, "_MEIPASS", _here())):
        p = os.path.join(d, "level_chunk_refs.json")
        if os.path.isfile(p):
            return p
    return None


def _find_ref_zip(zip_rel):
    """Locate a level zip to derive references from: the repo's .bak, then the game install."""
    cands = [os.path.join(_here(), "..", "Mini Ninjas for making mods",
                          zip_rel.replace("/", os.sep) + ".bak")]
    try:
        cfg = json.load(open(os.path.join(_app_dir("magic mod launcher"), "dev", "config.json")))
        gp = cfg.get("game_path", "")
        if gp:
            cands.append(os.path.join(gp, zip_rel.replace("/", os.sep)))
    except Exception:
        pass
    for p in cands:
        if os.path.isfile(p):
            return p
    return None


def _load_ref_positions():
    """Prefer the small precomputed JSON (so neither a 34MB level backup nor a specific working
    directory is needed - the frozen exe bundles only the JSON); fall back to extracting from each
    name's reference level zip (C01 by default, others per REF_LEVEL) if it is missing."""
    p = _ref_json_path()
    if p:
        data = json.load(open(p))
        return {k: [tuple(v) for v in data[k]["pos"]] for k in REF_CHUNKS if k in data}

    out = {}
    by_zip = {}
    for name in REF_CHUNKS:
        zip_rel, prm_entry = REF_LEVEL.get(name, (C01_ZIP_REL, C01_PRM_ENTRY))
        by_zip.setdefault((zip_rel, prm_entry), []).append(name)
    for (zip_rel, prm_entry), names in by_zip.items():
        src = _find_ref_zip(zip_rel)
        if not src:
            raise FileNotFoundError(
                f"level_chunk_refs.json not found and no {zip_rel} available to rebuild it")
        with zipfile.ZipFile(src) as z:
            prm = bytearray(z.read(prm_entry))
        toc, num = struct.unpack_from("<II", prm, 0)
        for name in names:
            cid, stride, size, flags = REF_CHUNKS[name]
            off, sz, fl, pad = struct.unpack_from("<IIII", prm, toc + cid * 16)
            assert sz == size and fl == flags, f"{zip_rel} reference {name} chunk {cid} changed shape ({sz},{fl}) vs expected ({size},{flags})"
            out[name] = [struct.unpack_from("<fff", prm, off + k * stride) for k in range(sz // stride)]
    return out


_REF_POS_CACHE = None


def _ref_pos():
    """Lazy: importing this module must not touch the filesystem, or the frozen app dies on start."""
    global _REF_POS_CACHE
    if _REF_POS_CACHE is None:
        _REF_POS_CACHE = _load_ref_positions()
    return _REF_POS_CACHE


def toc_header(prm):
    return struct.unpack_from("<II", prm, 0)


def entry(prm, toc, i):
    return struct.unpack_from("<IIII", prm, toc + i * 16)


def _positions(prm, off, sz, stride):
    n = sz // stride
    return [struct.unpack_from("<fff", prm, off + k * stride) for k in range(n)]


def _close(a, b, eps=0.05):
    return len(a) == len(b) and all(abs(x - y) < eps for p, q in zip(a, b) for x, y in zip(p, q))


def find_by_signature(prm, toc, num, name):
    cid_ref, stride, size, flags = REF_CHUNKS[name]
    ref_pos = _ref_pos()[name]
    matches = []
    for i in range(num):
        off, sz, fl, pad = entry(prm, toc, i)
        if sz != size or fl != flags:
            continue
        pos = _positions(prm, off, sz, stride)
        if _close(pos, ref_pos):
            matches.append(i)
    return matches


def reverse_sidecar(prm, toc, num, vc, window=8):
    """Given a vertex-chunk id, scan nearby chunks for the 16-byte sidecar {a, vc, c, ic}
    that references it, and return (sidecar_id, index_chunk_id)."""
    for i in range(max(0, vc - window), min(num, vc + window + 1)):
        off, sz, fl, pad = entry(prm, toc, i)
        if sz == 16:
            a, b, c, d = struct.unpack_from("<IIII", prm, off)
            if b == vc:
                return i, d
    return None, None


def locate(prm):
    """Returns {'blade': (vc,ic) or None, 'sheath_vertex': vc or None, 'pack': (vc,ic) or None, ...}.

    NEVER raises: every signature is resolved independently, missing/ambiguous ones just come back
    None. This used to hard-raise LookupError if blade/pack weren't uniquely found, which aborted
    the WHOLE function before it even got to hammer/flute/etc -- fatal in the launcher's real
    multi-mod workflow, where mods are baked sequentially into the same ModdedGame folder: if a sword
    mod runs first and overwrites chunk 307's geometry, the blade signature genuinely can't match
    anymore on the SECOND mod's own bake pass, even though that mod only touches the hammer (whose
    own chunks are completely untouched and perfectly resolvable). Callers that specifically need
    blade/pack (sword material split) already wrap their calls in a broad except and degrade
    gracefully; independent lookups (hammer, flute) must not be collateral damage of that."""
    toc, num = toc_header(prm)

    def one(name):
        m = find_by_signature(prm, toc, num, name)
        if len(m) != 1:
            return None
        vc = m[0]
        _, ic = reverse_sidecar(prm, toc, num, vc)
        return (vc, ic) if ic is not None else None

    blade = one("blade")
    vc_blade = blade[0] if blade else None

    vc_sheath = None
    sheath_m = find_by_signature(prm, toc, num, "sheath")
    if sheath_m:
        vc_sheath = min(sheath_m, key=lambda i: abs(i - vc_blade)) if vc_blade is not None else sheath_m[0]

    pack = one("pack")

    cover_m = find_by_signature(prm, toc, num, "cover")
    vc_cover = cover_m[0] if len(cover_m) == 1 else None

    # glow blade (attack-frame card) - optional: a level without it (or without a resolvable blade
    # to disambiguate multiple candidates against) just skips that patch
    glow = None
    if vc_blade is not None:
        glow_m = find_by_signature(prm, toc, num, "glow")
        if glow_m:
            vc_glow = min(glow_m, key=lambda i: abs(i - vc_blade))
            _, ic_glow = reverse_sidecar(prm, toc, num, vc_glow)
            if ic_glow is not None:
                glow = (vc_glow, ic_glow)

    # Futo's hammer (Club_Samurai): head is the swap target, handle+end are hidden.
    hammer = None
    hm = find_by_signature(prm, toc, num, "hammer")
    if hm:
        vc_h = hm[0]
        _, ic_h = reverse_sidecar(prm, toc, num, vc_h)
        hh = find_by_signature(prm, toc, num, "hammer_handle")
        he = find_by_signature(prm, toc, num, "hammer_end")
        if ic_h is not None:
            hammer = {"head": (vc_h, ic_h),
                      "hide": [x for x in ((min(hh, key=lambda i: abs(i - vc_h)) if hh else None),
                                           (min(he, key=lambda i: abs(i - vc_h)) if he else None)) if x is not None]}

    # Suzume's flute - optional: only levels that have her carry this signature.
    flute = None
    fl_m = find_by_signature(prm, toc, num, "flute")
    if len(fl_m) == 1:
        vc_fl = fl_m[0]
        _, ic_fl = reverse_sidecar(prm, toc, num, vc_fl)
        if ic_fl is not None:
            flute = (vc_fl, ic_fl)

    # Kunoichi's spear - optional: only levels that have her carry this signature. C02 also has an
    # UNRELATED mesh with the same size/flags/bbox (likely a spear-wielding samurai enemy's own
    # copy -- exactly the shared asset the user suspected) that the position check correctly
    # excludes, matching only her specific vertex chunk (137, not 270). Two pieces, like the hammer:
    # blade (Sword_Ninja_01 material) + handle (Bow_Ninja material) -- both stay visible/swappable
    # (unlike hammer's handle, which gets hidden), since the user wants two independent texture slots.
    kunoichi_spear = None
    ks_m = find_by_signature(prm, toc, num, "kunoichi_spear")
    if len(ks_m) == 1:
        vc_ks = ks_m[0]
        _, ic_ks = reverse_sidecar(prm, toc, num, vc_ks)
        if ic_ks is not None:
            ksh_m = find_by_signature(prm, toc, num, "kunoichi_spear_handle")
            handle = None
            if ksh_m:
                vc_h2 = min(ksh_m, key=lambda i: abs(i - vc_ks))
                _, ic_h2 = reverse_sidecar(prm, toc, num, vc_h2)
                if ic_h2 is not None:
                    handle = (vc_h2, ic_h2)
            kunoichi_spear = {"blade": (vc_ks, ic_ks), "handle": handle}

    # Shun's bow - optional: only levels that have him carry this signature. Two pieces, like
    # Kunoichi's spear: main (Bow_Ninja material) + second (Sword_Ninja_01 material), both stay
    # visible/swappable.
    shun_bow = None
    sb_m = find_by_signature(prm, toc, num, "shun_bow")
    if len(sb_m) == 1:
        vc_sb = sb_m[0]
        _, ic_sb = reverse_sidecar(prm, toc, num, vc_sb)
        if ic_sb is not None:
            sb2_m = find_by_signature(prm, toc, num, "shun_bow_2")
            piece2 = None
            if sb2_m:
                vc_sb2 = min(sb2_m, key=lambda i: abs(i - vc_sb))
                _, ic_sb2 = reverse_sidecar(prm, toc, num, vc_sb2)
                if ic_sb2 is not None:
                    piece2 = (vc_sb2, ic_sb2)
            shun_bow = {"main": (vc_sb, ic_sb), "piece2": piece2}

    return {
        "blade": blade,
        "sheath_vertex": vc_sheath,
        "sheath_candidates": sheath_m,
        "pack": pack,
        "cover_vertex": vc_cover,
        "cover_candidates": cover_m,
        "glow": glow,
        "hammer": hammer,
        "flute": flute,
        "kunoichi_spear": kunoichi_spear,
        "shun_bow": shun_bow,
    }


if __name__ == "__main__":
    import glob, os

    LEVELS_DIR = os.path.join(_here(), "..", "Mini Ninjas for making mods", "Scenes", "Locations")
    baks = []
    for d in sorted(glob.glob(os.path.join(LEVELS_DIR, "C*"))):
        for f in sorted(glob.glob(os.path.join(d, "*.zip.bak"))):
            base = os.path.basename(f)
            if 'loader' in base.lower() or 'noenemies' in base.lower() or '_ne.' in base.lower():
                continue
            baks.append(f)

    print(f"testing {len(baks)} main level backups\n")
    ok, fail = 0, 0
    for f in baks:
        with zipfile.ZipFile(f) as z:
            nm = next(n for n in z.namelist() if n.upper().endswith('.PRM'))
            prm = bytearray(z.read(nm))
        try:
            r = locate(prm)
            note = ""
            if len(r["sheath_candidates"]) > 1:
                note = f"  (sheath disambiguated from {r['sheath_candidates']})"
            print(f"  OK  {os.path.basename(f):45s} blade={r['blade']} sheath_v={r['sheath_vertex']} pack={r['pack']}{note}")
            ok += 1
        except LookupError as e:
            print(f"  FAIL {os.path.basename(f):45s} {e}")
            fail += 1
    print(f"\n{ok} ok, {fail} failed")
