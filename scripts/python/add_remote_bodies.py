"""Put the other players' bodies into a level with the LEVEL EDITOR, not a runtime clone.

The author: "why are we using donors we allready have a level editor that can add entities and props with
out replacing anything" -- right, and it is the better path in every way:

  * a placed prop gets its OWN prim and its own render chain, so it actually draws (a runtime clone
    shares the donor's description chunk, which is the clone-render wall);
  * nothing has to be searched for at runtime: the console already catches props by prim as the
    level builds, so moving a body is three float writes and no 384 MB memory scan -- that scan is
    what starved one copy to a single position read per second and froze the other;
  * it is the same pipeline every other prop in the level came through, host picking and materials
    included.

So one prop is placed per player slot, parked out of the way, and the runtime moves each to where
its player is. For the first version the model does not matter (the author: "we can make the other player a
prop for the first version whatever").

    python Tools/add_remote_bodies.py --scene baseplate --count 2
    python Tools/add_remote_bodies.py --scene baseplate --list     (what assets are available)
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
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

def _proj_root():
    """The project root, FOUND not counted: the ancestor holding both apps/ and scripts/.
    ⚠ This used to be dirname(dirname(__file__)), which was correct while this file lived in
    <root>/Tools. It now lives in <root>/scripts/python, so that expression stops at <root>/scripts
    and every path built on it pointed at nothing. The old expression is the fallback, so a flat
    pre-reorg checkout behaves exactly as before."""
    import os as _o
    d = _o.path.dirname(_o.path.abspath(__file__))
    for _ in range(8):
        if _o.path.isdir(_o.path.join(d, "apps")) and _o.path.isdir(_o.path.join(d, "scripts")):
            return d
        p = _o.path.dirname(d)
        if p == d:
            break
        d = p
    return _o.path.dirname(_o.path.dirname(_o.path.abspath(__file__)))


ROOT = _proj_root()
SRC = os.path.join(_app_dir("mini ninjas model viewer"), "dev", "src")
# where the bodies are parked until a player is somewhere: off to one side of the spawn, not under
# the map -- a body that starts underground can be hard to tell from one that never rendered
PARK_OFFSET = (600.0, 0.0, 600.0)
MARKER = "remote_bodies.json"


def load_studio():
    sys.path.insert(0, SRC)
    sys.path.append(os.path.join(ROOT, "Tools"))
    sys.path.append(os.path.join(ROOT, "Tools", "HBM_GMSTool"))
    spec = importlib.util.spec_from_file_location("studio_bodies", os.path.join(SRC,
                                                                               "mod_studio_app.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scene", required=True, help="the scene to place the bodies in")
    ap.add_argument("--count", type=int, default=2, help="how many players the session holds")
    ap.add_argument("--asset", default=None, help="which library asset to use as a body")
    ap.add_argument("--list", action="store_true", help="list the assets and stop")
    args = ap.parse_args(argv)

    M = load_studio()
    api = M.Api()

    lib = api.le_assets() if hasattr(api, "le_assets") else {}
    assets = (lib or {}).get("assets") or []
    if args.list:
        print("%d asset(s) in the library:" % len(assets))
        for a in assets[:60]:
            print("   %-38s %s" % (a.get("id"), a.get("label") or ""))
        return 0
    if not assets:
        print("the asset library is empty -- open the Studio once so it builds, or pass --asset")
        return 1

    aid = args.asset or assets[0].get("id")
    print("body asset: %s" % aid)

    scenes = api.le_scenes()
    rows = {sc["name"]: sc for sc in (scenes.get("scenes") or [])}
    if args.scene not in rows:
        print("no scene called %r. this project has: %s" % (args.scene, ", ".join(rows)))
        return 1
    # le_scene_open takes the scene's PATH, and the scene may already be the active one
    want = rows[args.scene].get("path")
    if (scenes.get("active") or "").lower() != str(want or "").lower():
        opened = api.le_scene_open({"path": want})
        if not opened.get("ok"):
            print("could not open %s: %s" % (args.scene, opened.get("error")))
            return 1
        print("opened %s" % args.scene)
    else:
        print("%s is already the open scene" % args.scene)

    # park them beside the level's own spawn, so they are in a loaded room and on the terrain
    import level_editor as LE
    z, err = api._active_scene()
    if err or not z:
        print("no active scene: %s" % err)
        return 1
    # The TERRAIN's own position is the park spot. (locate_spawn returns an INSTRUCTION INDEX, not
    # a position -- it answers "where is the player start recorded", not "where is it".)
    doc, _ = LE.working_doc(z, api._terrain_prim())
    terr = doc.get("terrain") or {}
    base = list(terr.get("pos") or [0.0, 0.0, 0.0])
    print("parking the bodies near the terrain at %s" % [round(v) for v in base])

    # ⚠ Idempotent. Running this twice used to place two MORE bodies (four parked barrels after a
    # second run), because a placement is recorded, not reconciled. Existing bodies are reused, and
    # extras beyond --count are dropped.
    want = max(1, args.count)
    doc0, _d0 = LE.working_doc(z, api._terrain_prim())
    already = [x for x in (doc0.get("placed") or []) if x.get("asset") == aid]
    if already:
        keep = already[:want]
        drop = already[want:]
        rest = [x for x in (doc0.get("placed") or []) if x.get("asset") != aid]
        if drop:
            LE.edit_draft(z, api._terrain_prim(), placed=rest + keep)
            print("dropped %d body prop(s) left over from an earlier run" % len(drop))
        if len(keep) >= want:
            prims = [x.get("prim") for x in keep if x.get("prim")]
            print("%d body prop(s) are already in this scene: prims %s" % (len(keep), prims))
            args.count = 0           # nothing to add; fall through to build + record

    placed = []
    for i in range(max(0, args.count)):
        pos = [base[0] + PARK_OFFSET[0] + i * 200.0, base[1] + PARK_OFFSET[1],
               base[2] + PARK_OFFSET[2]]
        r = api.le_place_asset({"asset": aid, "pos": pos, "as_prop": True})
        if not r.get("ok"):
            print("  body %d: FAILED -- %s" % (i + 1, r.get("error")))
            continue
        prim = r.get("prim") or (r.get("prop") or {}).get("prim")
        placed.append({"slot": i + 1, "prim": prim, "pos": pos})
        print("  body %d: prim %s at %s" % (i + 1, prim, [round(v) for v in pos]))

    if not placed and not already:
        print("nothing was placed")
        return 1

    # BUILD the scene, which is what turns a recorded placement into real geometry with its own
    # prim, and stages it into the game. (le_save wants the app window; this is the same path
    # Build & Play uses.)
    game = api._launcher_game_path()
    staged = api._stage_all(game)
    built = LE.working_doc(z, api._terrain_prim())[0].get("placed") or []
    prims = [b.get("prim") for b in built if b.get("prim")]
    print("built %d body prop(s): prims %s" % (len(prims), prims))

    # Record the prims INSIDE the staged level, so the hooks need no configuration: whichever
    # level a session is on, the bodies are whatever that level carries.
    import glob as _glob
    import zipfile as _zip
    stem = args.scene
    for path in _glob.glob(os.path.join(game, "Scenes", "Locations", "*", "%s.zip" % stem)):
        with _zip.ZipFile(path) as zf:
            names = zf.namelist()
            blobs = {n: zf.read(n) for n in names}
        blobs[MARKER] = json.dumps({"prims": prims, "asset": aid}).encode("utf-8")
        tmp = path + ".new"
        with _zip.ZipFile(tmp, "w", _zip.ZIP_DEFLATED) as zf:
            for n in list(names) + ([MARKER] if MARKER not in names else []):
                zf.writestr(n, blobs[n])
        os.replace(tmp, path)
        print("recorded the prims in %s" % os.path.basename(path))

    out = os.path.join(os.path.dirname(z), MARKER)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump({"scene": args.scene, "asset": aid, "bodies": placed, "prims": prims}, fh,
                  indent=1)
    print("also recorded beside the scene: %s" % out)
    print("\nthe runtime moves these prims to each remote player; nothing is cloned or scanned.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
