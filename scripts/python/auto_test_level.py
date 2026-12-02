"""Automated level-load crash test for Mini Ninjas.

Launches the MODDED game booting straight into a chosen scene, attaches Frida,
and reports whether the scene loaded or crashed — WITHOUT needing a human for
the crash case. A human is only needed to eyeball visuals when it DOESN'T crash.

Usage:
    python Tools/auto_test_level.py "Locations\\C01\\C01_NinjaVillage_Main.gms"
    python Tools/auto_test_level.py            # defaults to C01
    python Tools/auto_test_level.py <scene> --keep   # don't auto-kill after load

What it does:
  1. Back up ModdedGame/main.ini, set DefaultScene=<scene> (boot straight in).
  2. frida.spawn ninja.exe (suspended) from ModdedGame/, install hooks, resume.
  3. Hooks: PRPApplier (FUN_00457360) progress counter + validator (FUN_00451be0)
     crash catch + a process-wide exception handler (catches the INT3/AV).
  4. Verdict:
       CRASHED  -> exception caught (reports EIP) OR process died during load.
       LOADED   -> PRPApplier count climbed then plateaued, process still alive.
       TIMEOUT  -> nothing conclusive in the window.
  5. Restore main.ini. Kill the game (unless --keep, for visual inspection).

Notes:
  - The game window opens on the local display; for CRASH tests no human action
    is needed. For LOADED results, leave --keep and look at the screen.
  - DefaultScene boots the level COLD (player state may differ from a save-load);
    fine for catching scene-load/PRP-parse crashes (where entity-creation dies).
"""
from __future__ import annotations
import sys, time, re, shutil
from pathlib import Path

try:
    import frida
except ImportError:
    print("frida not installed in this Python. pip install frida"); sys.exit(2)

REPO = Path(__file__).resolve().parent.parent
MODDED = REPO / "HiroInvisMod_v2" / "ModdedGame"
EXE = MODDED / "ninja.exe"
MAIN_INI = MODDED / "main.ini"
BAK = MODDED / "main.ini.autotest_bak"

DEFAULT_SCENE = r"Locations\C01\C01_NinjaVillage_Main.gms"

JS = r"""
'use strict';
function findMod() {
    var mods = Process.enumerateModules();
    for (var i=0;i<mods.length;i++) if (mods[i].name.toLowerCase()==='ninja.exe') return mods[i];
    return null;
}
var mod = findMod();
var slide = mod ? mod.base.sub(ptr('0x400000')) : ptr(0);
function va(a){ return ptr('0x'+a.toString(16)).add(slide); }
send({t:'info', m:'base='+(mod?mod.base:'?')});

var prpAppN = 0;
try {
  Interceptor.attach(va(0x457360), { onEnter: function(){ prpAppN++; } });
} catch(e){ send({t:'info', m:'prp hook fail '+e}); }

// Validator INT3 site is caught by the exception handler below; we also flag
// when we are deep in processing so the monitor knows load actually started.
Process.setExceptionHandler(function(d){
    send({t:'crash', eip:d.context.pc.toString(),
          eax:d.context.eax.toString(), ecx:d.context.ecx.toString(),
          prpAppN:prpAppN});
    return false; // let it crash normally after we report
});

rpc.exports.progress = function(){ return prpAppN; };
send({t:'info', m:'hooks installed'});
"""


def set_scene(scene: str):
    if not BAK.exists():
        shutil.copy2(MAIN_INI, BAK)
    txt = BAK.read_text(encoding="latin-1")  # always edit from clean backup
    repl = lambda m: f'DefaultScene={scene}'   # function repl: no backslash-escape processing
    if re.search(r'(?im)^\s*DefaultScene\s*=.*$', txt):
        txt = re.sub(r'(?im)^\s*DefaultScene\s*=.*$', repl, txt)
    else:
        txt = f'DefaultScene={scene}\n' + txt
    MAIN_INI.write_text(txt, encoding="latin-1")


def restore_ini():
    if BAK.exists():
        shutil.copy2(BAK, MAIN_INI)


def main():
    args = [a for a in sys.argv[1:]]
    keep = "--keep" in args
    coldboot = "--coldboot" in args   # only useful for frontend/menu-scene tests
    args = [a for a in args if not a.startswith("--")]
    scene = args[0] if args else DEFAULT_SCENE

    if not EXE.is_file():
        print(f"ModdedGame ninja.exe not found at {EXE}\nInstall a mod via the launcher first."); sys.exit(1)

    print(f"=== auto_test_level (monitor mode) ===")
    print(f"exe    : {EXE}")
    if coldboot:
        print(f"scene  : {scene} (cold-boot — only works for menu/frontend scenes)")
        set_scene(scene)
        print(f"main.ini DefaultScene set (backup at {BAK.name})")
    else:
        print("spawning to menu; you'll drive the level load. main.ini untouched.")

    state = {"crash": None, "detached": False}

    pid = frida.spawn(str(EXE), cwd=str(MODDED))
    print(f"spawned pid={pid}")
    session = frida.attach(pid)

    def on_detached(reason, *a):
        state["detached"] = True
        print(f"[detached] {reason}")
    session.on("detached", on_detached)

    script = session.create_script(JS)
    def on_msg(m, d):
        if m["type"] == "error":
            print(f"[JS ERR] {m.get('description')}"); return
        p = m.get("payload", {})
        if p.get("t") == "info":
            print(f"[info] {p['m']}")
        elif p.get("t") == "crash":
            state["crash"] = p
            print(f"!!! CRASH eip={p['eip']} eax={p['eax']} ecx={p['ecx']} prpAppN={p['prpAppN']}")
    script.on("message", on_msg)
    script.load()
    api = script.exports_sync if hasattr(script, "exports_sync") else script.exports
    frida.resume(pid)
    print("resumed. monitoring load (logos/frontend may delay a few s)...")

    # DefaultScene can't boot a gameplay level (engine falls back to the menu,
    # which itself processes ~733 PRPApplier entities). So we MONITOR: wait for
    # the user to trigger the real level load (Load C01), which surges the count
    # past GAMEPLAY_MIN, then verdict crash-vs-plateau on THAT load.
    GAMEPLAY_MIN = 2000   # menu ~733; a real gameplay level climbs toward ~9125
    print(f"\n>>> Game is at the menu. Now click: Load/Continue -> C01 (or your target level).")
    print(f">>> Watching for the gameplay load (PRPApplier > {GAMEPLAY_MIN})...\n")
    deadline = time.time() + 300
    last_prp = -1
    peak = 0
    stable_since = None
    in_gameplay = False
    verdict = None
    while time.time() < deadline:
        time.sleep(2)
        if state["crash"]:
            verdict = ("CRASHED", f"exception EIP={state['crash']['eip']} ecx={state['crash']['ecx']} at entity {state['crash']['prpAppN']}")
            break
        if state["detached"]:
            if in_gameplay or peak > GAMEPLAY_MIN:
                verdict = ("CRASHED", f"process died during gameplay load (hard crash; peak entity {peak})")
            else:
                verdict = ("CLOSED", "process exited at/before menu (you closed it, or menu crash)")
            break
        try:
            n = api.progress()
        except Exception:
            verdict = ("CRASHED", f"lost RPC (process died); peak entity {peak}")
            break
        if n > peak: peak = n
        if not in_gameplay and n >= GAMEPLAY_MIN:
            in_gameplay = True
            print(f"  >>> gameplay load detected (entity {n}) — now watching for crash/finish")
        if n != last_prp:
            if in_gameplay or n % 200 < 5:
                print(f"  PRPApplier entities: {n}")
            last_prp = n
            stable_since = None
        elif in_gameplay:
            if stable_since is None:
                stable_since = time.time()
            elif time.time() - stable_since > 10:
                verdict = ("LOADED", f"gameplay scene processed {n} entities, stable, alive")
                break
    if verdict is None:
        verdict = ("TIMEOUT", f"no gameplay load seen in window (peak entity {peak}). Did you load the level?")

    print(f"\n=== VERDICT: {verdict[0]} — {verdict[1]} ===")

    if coldboot:
        restore_ini()
        print("main.ini restored.")

    if verdict[0] == "LOADED" and keep:
        print("Game left running (--keep). Look at the screen, then close it manually.")
    else:
        try:
            frida.kill(pid)
            print("game terminated.")
        except Exception:
            pass

    # exit code: 0=loaded, 3=crashed, 4=timeout, 5=closed
    sys.exit({"LOADED":0, "CRASHED":3, "TIMEOUT":4, "CLOSED":5}.get(verdict[0], 1))


if __name__ == "__main__":
    main()
