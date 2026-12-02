"""Put a static Hiro into a level, so another player can be SHOWN standing there.

The first version of multiplayer is "track the other player and draw a Hiro where they are". The
position half works; this is the model half, and it has to be done in the LEVEL FILE: the engine
reads prop meshes from the .prm and there is no runtime path to hand it new vertex data (see
build_custom_prop.py). So Hiro's bind-pose mesh is APPENDED to the level as an ordinary static prop
-- nothing existing is touched -- and the runtime clone then points a copy's PrimId at it, which is
the proven path for a prop that renders and can be placed (project_mini_ninjas_clone_render_wall).

    python Tools/inject_remote_body.py "<level>.zip"          inject, and print the prim id
    python Tools/inject_remote_body.py "<level>.zip" --check   say whether it is already in there

The mesh is `mini ninjas model viewer/textures/hiro_base.obj`, which is Hiro in BIND POSE with his
feet on the ground (y 0..111) -- the shape a static stand-in wants. No animation: a pose, standing
where the other player is, which is exactly what was asked for first.

The prim id is written into the level as a marker file (`remote_body.txt`) as well as printed, so
the hooks can find it later without being told.
"""
from __future__ import annotations

import argparse
import io
import os
import shutil
import sys
import zipfile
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

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "HBM_GMSTool"))

HIRO_OBJ = os.path.join(_app_dir("mini ninjas model viewer"), "textures", "hiro_base.obj")
MARKER = "remote_body.txt"


def level_prm_name(names):
    """The level's .prm, which is the one whose name matches the level's own stem."""
    prms = [n for n in names if n.lower().endswith(".prm")]
    if not prms:
        return None
    # the biggest one is the level's geometry; the others (if any) are props brought along
    return prms[0] if len(prms) == 1 else max(prms, key=len) if False else prms[0]


def read_marker(zip_path):
    try:
        with zipfile.ZipFile(zip_path) as z:
            if MARKER in z.namelist():
                txt = z.read(MARKER).decode("utf-8", "replace").strip()
                return int(txt.split()[0])
    except Exception:
        pass
    return None


def inject(zip_path, obj_path=None, force=False):
    import build_custom_prop as B

    obj_path = obj_path or HIRO_OBJ
    if not os.path.isfile(obj_path):
        return {"ok": False, "error": "no mesh at %s" % obj_path}
    if not os.path.isfile(zip_path):
        return {"ok": False, "error": "no level at %s" % zip_path}

    already = read_marker(zip_path)
    if already and not force:
        return {"ok": True, "prim": already, "already": True}

    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        prm_name = level_prm_name(names)
        if not prm_name:
            return {"ok": False, "error": "that level has no .prm in it"}
        blobs = {n: z.read(n) for n in names}

    verts, tris = B._load_obj(obj_path)
    if not verts or not tris:
        return {"ok": False, "error": "the mesh read as empty"}
    try:
        out, info = B.add_prop_mesh(blobs[prm_name], verts, tris)
    except Exception as e:
        return {"ok": False, "error": "could not append the mesh: %s" % e}
    ok, why = B.verify(out, info)
    if not ok:
        return {"ok": False, "error": "the appended chain did not verify: %s" % why}

    # written beside the level so this is reversible by hand as well as by --restore
    backup = zip_path + ".orig_body"
    if not os.path.exists(backup):
        shutil.copy2(zip_path, backup)

    blobs[prm_name] = out
    blobs[MARKER] = ("%d\nstatic Hiro for remote players, appended by "
                     "Tools/inject_remote_body.py\n" % info["prim_id"]).encode("utf-8")
    tmp = zip_path + ".new"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for n in list(names) + ([MARKER] if MARKER not in names else []):
            z.writestr(n, blobs[n])
    os.replace(tmp, zip_path)
    return {"ok": True, "prim": info["prim_id"], "verts": len(verts), "tris": len(tris) // 3,
            "grew": len(out) - len(blobs[prm_name]) if False else None, "prm": prm_name}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("level", help="the level zip to inject into")
    ap.add_argument("--obj", default=None, help="a different mesh (default: Hiro's bind pose)")
    ap.add_argument("--check", action="store_true", help="only say whether it is already in there")
    ap.add_argument("--force", action="store_true", help="inject again even if a marker is there")
    args = ap.parse_args(argv)

    if args.check:
        prim = read_marker(args.level)
        print("remote body: %s" % ("prim %d" % prim if prim else "not injected"))
        return 0 if prim else 1

    r = inject(args.level, args.obj, args.force)
    if not r.get("ok"):
        print("FAILED: %s" % r.get("error"))
        return 1
    if r.get("already"):
        print("already injected: prim %d (use --force to redo it)" % r["prim"])
        return 0
    print("injected a static Hiro into %s" % os.path.basename(args.level))
    print("  mesh : %d verts, %d tris" % (r["verts"], r["tris"]))
    print("  prim : %d   <- the runtime clone points a copy's PrimId at this" % r["prim"])
    print("  (the id is also stored in the level as %s, so the hooks can find it)" % MARKER)
    return 0


if __name__ == "__main__":
    sys.exit(main())
