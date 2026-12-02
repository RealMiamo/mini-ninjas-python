"""Re-decode library asset textures that are used with transparency, and record it.

    python Tools/refresh_asset_alpha.py            # report what would change
    python Tools/refresh_asset_alpha.py --write    # do it

Why. Whether DXT1's 3-colour mode means transparency is a property of the MATERIAL, not of the
texture, so the decoder guessed it from the share of index-3 texels (>=10%). That guess is wrong on
exactly the art that needs it: the tent canvas is 5.4% and the flag 4.9%, so both decoded opaque and
their see-through texels came out BLACK -- index 3 of a 3-colour block is black. The game itself was
never affected (it reads the original DXT bytes), but every picture and the editor's 3D viewer were.

The materials say it outright -- the tent fabric carries BENA=1, BMOD='TRANS' -- so this walks the
library, asks each pass's own material, and re-writes the PNGs of the passes that draw with
transparency. Assets are grouped by source level so each level's .TEX is read once, not per asset.

It also stores `transparent` and `cull` on every part, which is what the viewer draws from.
"""
import io

def _app_dir(name):
    """Locate an app folder ("magic mod launcher", "mini ninjas model viewer", "mini ninjas
    server") whichever layout this checkout uses: <root>/apps/{python,csharp}/<name> after the
    reorg, <root>/<name> before it. WALKS UP instead of counting levels, because the shared scripts
    moved from <root>/Tools to <root>/scripts/python and every hand-written relative path to an app
    was therefore one level short."""
    import os as _os
    d = _os.path.dirname(_os.path.abspath(__file__))
    for _ in range(8):
        for mid in (("apps", "python"), ("apps", "csharp"), ()):
            cand = _os.path.join(d, *mid, name)
            if _os.path.isdir(cand):
                return cand
        p = _os.path.dirname(d)
        if p == d:
            break
        d = p
    return _os.path.join(d, name)

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(_app_dir("mini ninjas model viewer"), "dev", "src"), HERE]

import asset_library as AL        # noqa: E402
import import_studio_mod as ism   # noqa: E402

ASSETS = os.path.abspath(os.path.join(_app_dir("mini ninjas model viewer"), "dev",
                                      "game assets"))


def level_zips():
    root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
    try:
        zips = sorted(ism._level_zips_in(root))
    except Exception:
        zips = []
    if zips:
        return zips
    # the studio's configured game path may be stale; fall back to the working copies in the project
    for base in (os.path.join(HERE, os.pardir, "mini ninjas copy", "Scenes", "Locations"),
                 os.path.join(_app_dir("magic mod launcher"), "dev", "ModdedGame",
                              "Scenes", "Locations")):
        base = os.path.abspath(base)
        if not os.path.isdir(base):
            continue
        out = []
        for code in sorted(os.listdir(base)):
            d = os.path.join(base, code)
            if os.path.isdir(d):
                out += [os.path.join(d, f) for f in sorted(os.listdir(d))
                        if f.lower().endswith(".zip")]
        if out:
            return out
    return []


def main():
    write = "--write" in sys.argv
    zips = level_zips()
    if not zips:
        print("no level zips found -- nothing to read textures out of")
        return 1
    by_stem = {os.path.splitext(os.path.basename(z))[0].lower(): z for z in zips}
    ents = os.path.join(ASSETS, "entities")
    ids = sorted(d for d in os.listdir(ents) if os.path.isdir(os.path.join(ents, d)))
    print("%d assets, %d levels installed%s" % (len(ids), len(zips),
                                                "" if write else "   (dry run)"))

    # which level each asset will be read from, so a level is opened once
    plan = {}
    recs = {}
    for aid in ids:
        f = os.path.join(ents, aid, "asset.json")
        if not os.path.isfile(f):
            continue
        rec = json.load(io.open(f, encoding="utf-8"))
        recs[aid] = rec
        src = next((by_stem[str(w.get("level", "")).lower()]
                    for w in (rec.get("found_in") or [])
                    if str(w.get("level", "")).lower() in by_stem), None)
        if src:
            plan.setdefault(src, []).append(aid)

    missing = [a for a in recs if a not in {x for v in plan.values() for x in v}]
    if missing:
        print("   %d asset(s) come from a level that is not installed -- left alone" % len(missing))

    changed = clear_parts = 0
    for src in sorted(plan):
        _prm, mat, tex = AL._level_blobs(src)
        for aid in plan[src]:
            rec = recs[aid]
            d = os.path.join(ents, aid)
            touched = False
            for part in rec.get("parts", []):
                midx = part.get("material")
                if midx is None:
                    continue
                clear = AL.mat_transparent(mat, int(midx))
                cull = AL._rsta_cull(mat, int(midx))
                if part.get("transparent") != bool(clear) or part.get("cull") != cull:
                    part["transparent"] = bool(clear)
                    part["cull"] = cull
                    touched = True
                if not clear or not part.get("txid"):
                    continue
                clear_parts += 1
                png = os.path.join(d, "tex%d.png" % part.get("index", 0))
                if not write:
                    continue
                info = AL._texture_png(tex, int(part["txid"]), png, punch=True)
                if info:
                    part["texture"] = os.path.basename(png)
                    part["texture_name"] = info["name"]
                    part["texture_size"] = [info["w"], info["h"]]
                    touched = True
            if touched:
                changed += 1
                print("   %-18s %-28s %s"
                      % (aid, (rec.get("name") or "")[:26],
                         ", ".join("part %d %s" % (p.get("index", 0),
                                                   "transparent" if p.get("transparent") else "opaque")
                                   for p in rec.get("parts", []) if p.get("transparent"))
                         or "flags only"))
                if write:
                    with io.open(os.path.join(d, "asset.json"), "w", encoding="utf-8") as fh:
                        json.dump(rec, fh, indent=1)

    print("\n%d asset(s) %s, %d transparent pass(es)%s"
          % (changed, "updated" if write else "would change", clear_parts,
             "" if write else "  -- run again with --write"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
