"""Dress the remote-player body IN THE LEVEL FILE: Hiro's mesh, ninja animations.

The author asked the right question -- "should we disable samurai attacking by using file based? and make
samurai into hiro by filebased" -- and the body actor's own authored record answers it. The enemy
that stands in for a remote player carries all of it as properties:

    Int32  3005                                 <- PrimId: the mesh it is drawn with
    String 'anmcol:animationdatabase#Samurai'   <- the animation set it may play
    String 'ZSoldier'                           <- the AI script class driving it
    String '...\\Weapon\\CloseCombat\\Sword_Samurai_01'

and the level already ships `anmcol:animationdatabase#Ninja` (and #Futo, #Suzume, #Tora), so
"can we add ninja animations to the samurai" is a string, not a research project.

Doing it in the file rather than at runtime fixes two things the runtime never could:

  * "samurai spawns in as samurai before changing into hiro" -- a PrimId written to a geom that is
    already being drawn does not rebind at once, and the sweep that finds the body takes seconds.
    Authored, the body is Hiro on the first frame it is ever drawn.
  * the animation set cannot be swapped at runtime at all.

    python Tools/mp_body_dress.py --check                      # what the body is authored as now
    python Tools/mp_body_dress.py --prim 4779 --anim Ninja     # dress it
    python Tools/mp_body_dress.py --restore                    # put the level back

⚠ Writes the staged level in the GAME folder, so the game must not be running. A .bak is kept
beside the level the first time it is touched.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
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
sys.path.insert(0, os.path.join(_app_dir("mini ninjas model viewer"), "dev", "src"))
sys.path.insert(0, os.path.join(ROOT, "Tools", "HBM_GMSTool"))
sys.path.insert(0, os.path.join(ROOT, "Tools"))

HIRO_PRIM = 4779          # what the runtime dressing has been writing, and she saw it work
ANM_PREFIX = "anmcol:animationdatabase#"


def game_path():
    cfg = os.path.join(_app_dir("magic mod launcher"), "dev", "config.json")
    try:
        with open(cfg, encoding="utf-8") as fh:
            return json.load(fh).get("game_path") or ""
    except Exception:
        return ""


def running():
    try:
        import ctypes
        import ctypes.wintypes as w
    except Exception:
        return False
    k = ctypes.WinDLL("kernel32.dll")
    TH32CS_SNAPPROCESS = 2

    class E(ctypes.Structure):
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                    ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                    ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
                    ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", w.DWORD), ("szExeFile", ctypes.c_char * 260)]

    snap = k.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1:
        return False
    e = E()
    e.dwSize = ctypes.sizeof(E)
    found = False
    ok = k.Process32First(snap, ctypes.byref(e))
    while ok:
        if e.szExeFile.decode("latin1", "replace").lower() == "ninja.exe":
            found = True
            break
        ok = k.Process32Next(snap, ctypes.byref(e))
    k.CloseHandle(snap)
    return found


def session_level():
    """The level the running session is actually on, or None.

    ⚠ Picking "the newest custom level" cost a whole test round: Tools/add_remote_bodies.py rebuilt
    another scene, that file became the newest, and a --no-enemies run patched THAT instead of the
    level she was playing -- so the test looked like it changed nothing. The session knows which
    level it is on, so ask it rather than guessing from timestamps.
    """
    try:
        sys.path.insert(0, os.path.join(ROOT, "Tools"))
        from mp import manager
        for s in manager.list_servers(probe=False).get("servers") or []:
            if s.get("level"):
                return s["level"]
    except Exception:
        pass
    return None


def find_level(level=None):
    """The staged level to patch: the one the session plays."""
    if not level:
        level = session_level()
        if level:
            print("targeting the level the session is on: %r" % level)
    g = game_path()
    if not g:
        raise SystemExit("no game_path in the launcher's config.json")
    loc = os.path.join(g, "Scenes", "Locations")
    best = None
    for code in sorted(os.listdir(loc)):
        d = os.path.join(loc, code)
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if not fn.lower().endswith(".zip"):
                continue
            if level and os.path.splitext(fn)[0].lower() != level.lower():
                continue
            p = os.path.join(d, fn)
            # the newest custom level wins when none is named
            if best is None or os.path.getmtime(p) > os.path.getmtime(best):
                if level or not code.startswith("C"):
                    best = p
    if not best:
        raise SystemExit("no level found to patch (looked under %s)" % loc)
    return best


def body_record(ins, objs, actor):
    """The instruction indices of the properties that decide what a body looks like and does."""
    rec = objs[actor + 1]
    out = {"prim": None, "anim": None, "script": None, "weapon": None,
           "lo": rec[1], "hi": rec[2]}
    for j in range(rec[1], rec[2]):
        d = ins[j].op_data
        val = d.get("data") if isinstance(d, dict) else d
        if out["prim"] is None and isinstance(val, int) and val > 1000 and val < 100000:
            # the FIRST big Int32 after the position triple is the PrimId (level_editor says so)
            out["prim"] = j
        if isinstance(val, str):
            if val.startswith(ANM_PREFIX) and out["anim"] is None:
                out["anim"] = j
            elif val in ("ZSoldier", "ZVillager", "ZAnimal") and out["script"] is None:
                out["script"] = j
            elif "Weapon" in val and out["weapon"] is None:
                out["weapon"] = j
    return out


def patch_mod_zip(mod_zip, prim, anim, script, log=print, no_squad=False):
    """The same dressing, inside the MOD's own copy of the level.

    ⚠ Patching only the staged level is not enough: Mod Studio re-stages a mod's levels on launch
    (`_stage_mod_levels` opens the destination "wb" unconditionally) and the launcher re-installs
    them when the mod is enabled, so an unpatched mod zip quietly undoes this the next time either
    runs. The mod is the source of truth.
    """
    import tempfile
    import zipfile

    import level_editor as LE
    import scene_graph as SG

    with zipfile.ZipFile(mod_zip) as z:
        members = z.namelist()
        lvl = [n for n in members
               if n.replace("\\", "/").lower().startswith("levels/") and n.lower().endswith(".zip")]
        if not lvl:
            log("   the mod carries no level zip")
            return 0
        work = tempfile.mkdtemp(prefix="mnbody_")
        done = 0
        patched = {}
        for n in lvl:
            # ⚠ Extract into a folder named after the level's CODE. level_editor reads the PRP
            # member as Scenes/Locations/<folder>/<stem>.prp, taking <folder> from the containing
            # directory's name -- so a temp directory with any other name makes the read fail.
            code = n.replace("\\", "/").split("/")[1]
            d = os.path.join(work, code)
            os.makedirs(d, exist_ok=True)
            local = os.path.join(d, os.path.basename(n))
            with z.open(n) as fh, open(local, "wb") as w:
                shutil.copyfileobj(fh, w)
            hosts = [h for h in LE.enemy_hosts(local) if h.get("on")]
            if not hosts:
                log("   %s: no enemy switched on, left alone" % n)
                continue
            entry, reader, ins = LE._read_prp(local)
            objs = SG.walk(ins)
            n_ch = 0
            for h in hosts:
                r = body_record(ins, objs, h["actor"])
                if no_squad and h.get("squad_flag") is not None:
                    ins[h["squad_flag"]].op_data = False     # its squad never starts it
                    n_ch += 1
                if prim and r["prim"] is not None:
                    ins[r["prim"]].op_data = int(prim)
                    n_ch += 1
                if anim and r["anim"] is not None:
                    LE._set_str(ins, r["anim"], ANM_PREFIX + anim)
                    n_ch += 1
                if script and r["script"] is not None:
                    LE._set_str(ins, r["script"], script)
                    n_ch += 1
            if n_ch:
                LE._write_prp(local, entry, reader, ins)
                patched[n] = local
                done += n_ch
                log("   %s: %d change(s)" % (n, n_ch))
    if not patched:
        return 0
    # rewrite the mod zip with the patched level(s), everything else copied through untouched
    tmp_zip = mod_zip + ".new"
    with zipfile.ZipFile(mod_zip) as src, zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as out:
        for info in src.infolist():
            if info.filename in patched:
                out.write(patched[info.filename], info.filename)
            else:
                out.writestr(info, src.read(info.filename))
    if not os.path.isfile(mod_zip + ".bak"):
        shutil.copy2(mod_zip, mod_zip + ".bak")
    os.replace(tmp_zip, mod_zip)
    log("   mod zip rewritten (a .bak is beside it)")
    return done


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--level", help="level name (default: the newest custom level staged)")
    ap.add_argument("--prim", type=int, default=HIRO_PRIM, help="PrimId to wear (0 = leave it)")
    ap.add_argument("--anim", default="Ninja", help="animation set, e.g. Ninja / Futo / Samurai")
    ap.add_argument("--script", default="", help="AI script class to use instead of ZSoldier")
    ap.add_argument("--mod", help="also patch this launcher mod's own copy of the level "
                                  "(it is re-staged on launch, so the staged copy alone does not "
                                  "survive)")
    ap.add_argument("--no-squad", action="store_true",
                    help="leave the body's actor and group ACTIVE but stop its squad starting. "
                         "The squad is what brings a soldier up, so this is the last untried "
                         "file-based way to have a body with no AI from the first frame")
    ap.add_argument("--no-enemies", action="store_true",
                    help="switch every enemy in the level OFF (actor, group and its squad). Use "
                         "this once the session builds its own bodies: an enemy that is not "
                         "started never appears, which is exactly what is wanted then")
    ap.add_argument("--check", action="store_true", help="report, change nothing")
    ap.add_argument("--restore", action="store_true", help="put the .bak back")
    a = ap.parse_args(argv)

    import level_editor as LE
    import scene_graph as SG

    z = find_level(a.level)
    bak = z + ".bak"
    print("level: %s" % z)

    if a.restore:
        if not os.path.isfile(bak):
            print("no backup beside it, nothing to restore")
            return 1
        if running():
            print("ninja.exe is running -- close the game first")
            return 1
        shutil.copy2(bak, z)
        print("restored from %s" % os.path.basename(bak))
        return 0

    hosts = LE.enemy_hosts(z)
    on = [h for h in hosts if h.get("on")]
    print("%d enemy actor(s) authored, %d switched on" % (len(hosts), len(on)))
    if not on:
        print("no body to dress: the level has no enemy switched on")
        return 1

    entry, reader, ins = LE._read_prp(z)
    objs = SG.walk(ins)
    plan = []
    plan_hosts = on
    for h in on:
        r = body_record(ins, objs, h["actor"])
        def val(j):
            if j is None:
                return None
            d = ins[j].op_data
            return d.get("data") if isinstance(d, dict) else d
        print("")
        print("body actor %d at %s" % (h["actor"], [round(v) for v in (h.get("pos") or [])]))
        print("   PrimId      [%s] %s" % (r["prim"], val(r["prim"])))
        print("   animations  [%s] %s" % (r["anim"], val(r["anim"])))
        print("   script      [%s] %s" % (r["script"], val(r["script"])))
        print("   weapon      [%s] %s" % (r["weapon"], str(val(r["weapon"]))[-40:]))
        plan.append((h, r))

    if a.check:
        print("")
        print("--check only, nothing written")
        return 0

    if running():
        print("")
        print("ninja.exe is running -- close every copy before writing the level")
        return 1

    if not os.path.isfile(bak):
        shutil.copy2(z, bak)
        print("")
        print("kept a backup: %s" % os.path.basename(bak))

    changed = 0
    if a.no_squad:
        # THE SQUAD IS WHAT STARTS THE SOLDIER. level_editor's own note: "A soldier is brought up
        # by its SQUAD, not by its own flag: ZSquadScript::Init2 starts the soldiers under it when
        # m_bStartActive is set." So the actor and its group stay ACTIVE (the level still builds
        # the body) and only the squad's start flag goes. This is NOT the same as --no-enemies,
        # which switched the actor and group off as well and so removed the body itself.
        import asset_library as AL
        gms, slack = SG.gms_decompress(AL._level_gms(z))
        n_sq = 0
        for h in plan_hosts:
            if h.get("squad_flag") is None:
                continue
            ins[h["squad_flag"]].op_data = False
            n_sq += 1
            print("   actor %d: its squad will NOT start (actor + group left active)" % h["actor"])
        import zipfile as _zf
        zf = _zf.ZipFile(z)
        gms_name = next(n for n in zf.namelist() if n.lower().endswith(".gms"))
        zf.close()
        if n_sq:
            changed += n_sq
        else:
            print("   the body has no squad flag to clear")
    if a.no_enemies:
        # EVERY enemy off: the actor, its group, and the squad that brings it up. The editor's own
        # note says an actor under a stopped squad never appears -- which used to be the reason we
        # could NOT do this (the enemy WAS the remote body). Now the session builds its own body
        # from the engine's factory, so the level's samurai is only in the way: "samurai ai is
        # still enable when i connect 1 player only".
        import asset_library as AL
        gms, slack = SG.gms_decompress(AL._level_gms(z))
        off = 0
        for h in LE.enemy_hosts(z):
            SG.set_active(gms, h["actor"], False)
            SG.set_active(gms, h["group"], False)
            if h.get("squad_flag") is not None:
                ins[h["squad_flag"]].op_data = False
            off += 1
        import zipfile as _zf
        zf = _zf.ZipFile(z)
        gms_name = next(n for n in zf.namelist() if n.lower().endswith(".gms"))
        zf.close()
        LE._write_prp(z, entry, reader, ins,
                      extra={gms_name: SG.gms_compress(gms, slack)})
        print("")
        print("   %d enemy actor(s) switched OFF (actor + group + squad start flag)" % off)
        print("   the level now has no enemies at all; the session builds its own body")
        if a.mod:
            print("   ⚠ the mod's own copy is NOT changed by --no-enemies; re-run it on the mod "
                  "if you want that too")
        return 0
    for h, r in plan:
        if a.prim and r["prim"] is not None:
            ins[r["prim"]].op_data = int(a.prim)
            changed += 1
            print("   actor %d PrimId -> %d" % (h["actor"], a.prim))
        if a.anim and r["anim"] is not None:
            LE._set_str(ins, r["anim"], ANM_PREFIX + a.anim)
            changed += 1
            print("   actor %d animations -> %s%s" % (h["actor"], ANM_PREFIX, a.anim))
        if a.script and r["script"] is not None:
            if a.script.lower() in ("none", "off", "-", "empty"):
                # ⚠ DO NOT DELETE THE INSTRUCTION. The Container{1} in front of the script name is
                # part of the scene TREE (the children container the structural walk expects), so
                # removing the String shifted everything after it and the level could not even be
                # read back: "expected the children container at 133566". The token stream has to
                # keep its shape.
                #
                # So the name is emptied instead: the instruction stays, the container still holds
                # one entry, and the engine is asked to attach a script class called "". That is
                # the least invasive file-based way to ask for a body with no AI -- swapping the
                # class crashed the load (ZVillager) and switching the enemy off removes the body.
                LE._set_str(ins, r["script"], "")
                changed += 1
                print("   actor %d script name EMPTIED (instruction kept, tree shape intact)"
                      % h["actor"])
            else:
                LE._set_str(ins, r["script"], a.script)
                changed += 1
                print("   actor %d script -> %s" % (h["actor"], a.script))
    if not changed:
        print("nothing to change")
        return 1
    LE._write_prp(z, entry, reader, ins)
    if a.mod:
        mz = a.mod if a.mod.lower().endswith(".zip") else a.mod + ".zip"
        if not os.path.isabs(mz):
            mz = os.path.join(_app_dir("magic mod launcher"), "dev", "mods", mz)
        print("")
        print("and the mod's own copy, which is what gets re-staged on launch:")
        if os.path.isfile(mz):
            changed += patch_mod_zip(mz, a.prim, a.anim, a.script, log=print,
                                     no_squad=a.no_squad)
        else:
            print("   no mod zip at %s" % mz)
    print("")
    print("wrote %d change(s). Launch the level and the body is already Hiro, with %s animations."
          % (changed, a.anim))
    print("If the body goes missing or the level will not load, undo with --restore.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
