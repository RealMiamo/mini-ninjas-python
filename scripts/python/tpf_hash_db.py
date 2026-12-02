"""Build a complete offline Texmod-compatible hash database covering every texture across all 22
levels, so a .tpf targeting ANY texture already in the game can be resolved (hash -> live D3D9
dimensions) with zero live probing. See project_mini_ninjas_texmod_tpf.md for how each piece here
was derived and verified.

The live/stored dimension relationship was determined empirically (not guessed): cross-referenced
~300 live-captured (hash, live_w, live_h) triples from a real game session against this same
project's own static TEX data. Result was a clean, 100%-consistent rule across 63/63 non-square
matches (the rest were square, where a swap isn't even observable): the game ALWAYS loads a texture
with width/height swapped relative to what's stored in the TEX chunk header. So
live_dims = (stored_h, stored_w), always -- no exceptions found.

Written to magic mod launcher/dev/shader/tpf_hash_db.json -- same folder as the other precomputed
runtime data blob (daynight_night_mips.bin), so runtime_hooks.py can resolve it with the exact same
__file__-relative pattern that's already proven to work both in dev and once frozen (a module bundled
only via PyInstaller hiddenimports has no reliable __file__-relative path, but runtime_hooks.py
itself IS bundled via `datas` as a real file, so its own __file__ resolves correctly either way).

Usage: python Tools/tpf_hash_db.py
"""
import sys, os, json, zipfile

sys.path.insert(0, os.path.dirname(__file__))
import import_studio_mod as ism
import tex_extract as TE
import tpf_reader as TR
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

OUT_PATH = os.path.join(_app_dir("magic mod launcher"), "dev", "shader",
                         "tpf_hash_db.json")


def build():
    levels = ism.discover_levels()
    db = {}   # hash_hex -> {"name":..., "live_w":..., "live_h":..., "fmt":..., "levels":[zip_rel,...]}
    total_entries = 0
    for lv in levels:
        try:
            with zipfile.ZipFile(lv["source"]) as z:
                data = z.read(lv["tex_entry"])
        except Exception as e:
            print(f"  [skip] {lv['zip_rel']}: {e}")
            continue
        ents = TE.entries_raw(data)
        total_entries += len(ents)
        for e in ents:
            w, h, bpb = e["w"], e["h"], e["bpb"]
            mip0_bytes = bpb * ((w + 3) // 4) * ((h + 3) // 4)
            mip0 = data[e["ps"] + e["H"]: e["ps"] + e["H"] + mip0_bytes]
            if len(mip0) != mip0_bytes:
                continue
            h_val = TR.texmod_hash(mip0)
            hh = f"{h_val:#010x}"
            live_w, live_h = h, w   # the confirmed swap rule
            rec = db.setdefault(hh, {"name": e["nm"], "fmt": e["fc"],
                                      "live_w": live_w, "live_h": live_h, "levels": []})
            if lv["zip_rel"] not in rec["levels"]:
                rec["levels"].append(lv["zip_rel"])
        print(f"  {lv['zip_rel']}: {len(ents)} textures")

    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=1)
    print(f"\n{len(db)} unique hashes from {total_entries} texture entries across {len(levels)} levels")
    print(f"-> {OUT_PATH}")
    return db


if __name__ == "__main__":
    build()
