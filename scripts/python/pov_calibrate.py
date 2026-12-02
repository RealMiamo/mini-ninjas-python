"""POV calibration — find which camera-distance pointer actually works.

Run while ninja.exe is in C01 gameplay (normal third-person follow cam):
  python Tools/pov_calibrate.py

Hotkeys (terminal focused):
  1-9     pick candidate (listed on startup)
  K / L   pull camera in / push out by 100 (tests the selected candidate)
  Y       save selected candidate to HiroInvisMod_v2/config.json
  R       refresh candidate list (if you changed camera mode)
  Q       quit

After saving, enable POV in the launcher and launch the game. The hook will
write only to the calibrated slot+offset (not random guesses).
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import frida
import keyboard

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "HiroInvisMod_v2" / "config.json"

DIST_STEP = 100.0
MIN_DIST, MAX_DIST = 50.0, 5000.0

JS = r"""
'use strict';
function findMod() {
    var m = Process.enumerateModules();
    for (var i = 0; i < m.length; i++)
        if (m[i].name.toLowerCase() === 'ninja.exe') return m[i];
    return null;
}
var mod = findMod();
var slide = mod.base.sub(ptr('0x400000'));
function va(a) { return ptr('0x' + a.toString(16)).add(slide); }

var camBase = null;
var SLOTS = [
    {off: 0x2a4, name: 'Line'},
    {off: 0x2a8, name: 'WallJump'},
    {off: 0x2ac, name: 'Orbit'},
    {off: 0x2b0, name: 'Spline'},
    {off: 0x2bc, name: 'Bone'}
];
var DIST_OFFS = [0x48, 0x50];

function validBeh(beh) {
    if (!beh || beh.isNull()) return false;
    try {
        var v = beh.readU32();
        return v > 0x401000 && v < 0x800000;
    } catch (e) { return false; }
}

function captureCam(camPtr) {
    try {
        if (!camPtr.add(0x540).readPointer().equals(camPtr.add(0x4ac))) return;
        camBase = camPtr;
    } catch (e) {}
}

Interceptor.attach(va(0x62c710), { onEnter: function() { captureCam(this.context.ecx); } });
Interceptor.attach(va(0x62c3e0), { onEnter: function() { captureCam(this.context.ecx); } });

function listCandidates() {
    var out = [];
    if (!camBase) return out;
    for (var i = 0; i < SLOTS.length; i++) {
        try {
            var beh = camBase.add(SLOTS[i].off).readPointer();
            if (!validBeh(beh)) continue;
            for (var j = 0; j < DIST_OFFS.length; j++) {
                var off = DIST_OFFS[j];
                var val = beh.add(off).readFloat();
                if (!isFinite(val) || val < 10 || val > 8000) continue;
                out.push({
                    slot: SLOTS[i].off,
                    slotName: SLOTS[i].name,
                    distOff: off,
                    beh: beh.toString(),
                    addr: beh.add(off).toString(),
                    value: val
                });
            }
        } catch (e) {}
    }
    return out;
}

var selected = -1;
var currentDist = null;

rpc.exports.refresh = function() {
    return {ok: !!camBase, cam: camBase ? camBase.toString() : null, candidates: listCandidates()};
};
rpc.exports.select = function(idx) {
    var c = listCandidates();
    if (idx < 0 || idx >= c.length) return {ok: false, count: c.length};
    selected = idx;
    currentDist = c[idx].value;
    return {ok: true, selected: c[idx]};
};
rpc.exports.adjust = function(delta) {
    if (selected < 0) return {ok: false, msg: 'pick a candidate first (1-9)'};
    var c = listCandidates();
    if (selected >= c.length) return {ok: false, msg: 'candidate list changed — press R'};
    var cand = c[selected];
    currentDist = Math.max(__MIN__, Math.min(__MAX__, currentDist + delta));
    try {
        ptr(cand.addr).writeFloat(currentDist);
        return {ok: true, dist: currentDist, cand: cand};
    } catch (e) {
        return {ok: false, msg: '' + e};
    }
};
rpc.exports.readSelected = function() {
    if (selected < 0) return null;
    var c = listCandidates();
    if (selected >= c.length) return null;
    return c[selected];
};
""".replace("__MIN__", str(MIN_DIST)).replace("__MAX__", str(MAX_DIST))


def load_config() -> dict:
    if CONFIG.is_file():
        try:
            return json.loads(CONFIG.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_calibration(slot: int, dist_off: int, slot_name: str) -> None:
    cfg = load_config()
    shader = cfg.setdefault("shader", {})
    shader["pov_beh_slot"] = slot
    shader["pov_dist_offset"] = dist_off
    shader["pov_slot_name"] = slot_name
    cfg["shader"] = shader
    CONFIG.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def print_candidates(cands: list) -> None:
    print("\nCandidates (pick 1-9, then K/L to test, Y to save):")
    if not cands:
        print("  (none yet — load C01 and walk around in third-person)")
        return
    for i, c in enumerate(cands[:9]):
        print(
            f"  [{i + 1}] {c['slotName']} cam+0x{c['slot']:x}  "
            f"beh+0x{c['distOff']:x}  value={c['value']:.1f}  @ {c['addr']}"
        )


def main() -> None:
    print("Attaching to ninja.exe...")
    try:
        session = frida.attach("ninja.exe")
    except frida.ProcessNotFoundError:
        print("ninja.exe not running — start the game first.")
        sys.exit(1)

    script = session.create_script(JS)
    script.on("message", lambda m, d: print("[js]", m.get("payload", m)))
    script.load()
    api = script.exports_sync if hasattr(script, "exports_sync") else script.exports

    def refresh() -> list:
        r = api.refresh()
        if not r.get("ok"):
            print("Camera not captured yet — load a level (C01) in third-person.")
            return []
        print(f"Camera @ {r['cam']}")
        cands = r["candidates"]
        print_candidates(cands)
        return cands

    cands = refresh()

    def pick(n: int) -> None:
        nonlocal cands
        r = api.select(n - 1)
        if not r.get("ok"):
            print(f"Invalid pick (have {r.get('count', 0)} candidates)")
            return
        c = r["selected"]
        print(f"Selected: {c['slotName']} beh+0x{c['distOff']:x} (value {c['value']:.1f})")

    def adjust(d: float) -> None:
        r = api.adjust(d)
        if not r.get("ok"):
            print(r.get("msg", "adjust failed"))
            return
        c = r["cand"]
        print(
            f"Wrote DIST={r['dist']:.0f} -> {c['slotName']} beh+0x{c['distOff']:x}  "
            f"(watch the game — did the camera move?)"
        )

    def save_yes() -> None:
        c = api.read_selected()
        if not c:
            print("Pick a candidate first (1-9), test with K/L, then press Y.")
            return
        save_calibration(c["slot"], c["distOff"], c["slotName"])
        print(
            f"Saved to {CONFIG}:\n"
            f"  pov_beh_slot     = 0x{c['slot']:x}  ({c['slotName']})\n"
            f"  pov_dist_offset  = 0x{c['distOff']:x}\n"
            f"Enable POV in the launcher and launch the game."
        )

    keyboard.add_hotkey("r", refresh)
    keyboard.add_hotkey("y", save_yes)
    keyboard.add_hotkey("k", lambda: adjust(-DIST_STEP))
    keyboard.add_hotkey("l", lambda: adjust(+DIST_STEP))
    for n in range(1, 10):
        keyboard.add_hotkey(str(n), lambda i=n: pick(i))

    print("\nReady. Focus this terminal for hotkeys.")
    print("  1-9 = pick candidate   K/L = test distance   Y = save   R = refresh   Ctrl+C = quit")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        keyboard.remove_all_hotkeys()
        try:
            script.unload()
            session.detach()
        except Exception:
            pass


if __name__ == "__main__":
    main()