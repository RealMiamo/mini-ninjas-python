"""Runtime Frida hooks the launcher spawns when the user enables FOV / POV / No-HUD.

Each feature is independently togglable via CLI flags. The script polls until
ninja.exe is alive, attaches once, installs only the requested hooks, and binds
the matching hotkeys until the game exits.

Hotkeys (work while game is focused):
  FOV:    B = -5°,   N = +5°
  POV:    K = -100,  L = +100
  No-HUD: M = toggle HUD on/off
"""
from __future__ import annotations
import argparse, math, os, sys, time, traceback
import frida

def _log(msg: str) -> None:
    print(str(msg), flush=True)

FOV_STEP, MIN_FOV, MAX_FOV = 5.0, 5, 170
DIST_STEP, MIN_DIST, MAX_DIST = 100.0, 50, 5000

JS_HEADER = r"""
'use strict';
function findMod() {
    var mods = Process.enumerateModules();
    for (var i = 0; i < mods.length; i++) {
        if (mods[i].name.toLowerCase() === 'ninja.exe') return mods[i];
    }
    return null;
}
var mod = findMod();
var slide = mod.base.sub(ptr('0x400000'));
function va(addr) { return ptr('0x'+addr.toString(16)).add(slide); }
send({type:'info', msg:'base='+mod.base});
"""

JS_FOV = r"""
var fovAddr = null;
Interceptor.attach(va(0x598b10), {
    onEnter: function() { this._ecx = this.context.ecx; },
    onLeave: function() {
        try {
            var cfg = this._ecx.add(0x24).readU32();
            if (cfg < 0x100000) return;
            var a = ptr('0x'+cfg.toString(16)).add(0x58);
            var v = a.readFloat();
            if (v > 0.1 && v < 3.0) {
                fovAddr = a;
                send({type:'addr', kind:'fov', addr: a.toString(), value: v});
            }
        } catch (e) {}
    }
});
var currentFov = null;
Interceptor.attach(va(0x4f7310), {
    onEnter: function() {
        if (currentFov === null) return;
        try { this.context.esp.add(4).writeFloat(currentFov); } catch (e) {}
    }
});
rpc.exports.setFov = function(deg) {
    if (!fovAddr) return {ok:false};
    currentFov = deg * Math.PI / 180.0;
    try { fovAddr.writeFloat(currentFov); return {ok:true}; }
    catch (e) { return {ok:false, msg: ''+e}; }
};
"""

JS_GAME_KEYS = r"""
var _gk = null;
try { _gk = new NativeFunction(Module.getExportByName('user32.dll', 'GetAsyncKeyState'), 'int16', ['int']); } catch (e) {}
var _kp = {};
function _edge(vk) {
    if (!_gk) return false;
    var d = (_gk(vk) & 0x8000) !== 0;
    var o = _kp[vk] || false;
    _kp[vk] = d;
    return d && !o;
}
rpc.exports.pollKeys = function() {
    var ev = [];
    if (_edge(0x42)) ev.push('b');
    if (_edge(0x4e)) ev.push('n');
    if (_edge(0x4b)) ev.push('k');
    if (_edge(0x4c)) ev.push('l');
    if (_edge(0x4d)) ev.push('m');
    if (_edge(0x47)) ev.push('g');
    return ev;
};
"""

def _js_pov(beh_slot: int = 0, dist_offset: int = 0) -> str:
    """Build POV hook JS. Uses behavior beh+0x50 (same logic as pov_calibrate.py)."""
    calibrated = bool(beh_slot and dist_offset)
    if calibrated:
        slots_js = f"[0x{beh_slot:x}]"
        offs_js = f"[0x{dist_offset:x}]"
    else:
        slots_js = "[0x2ac, 0x2a4, 0x2a8, 0x2b0, 0x2bc]"
        offs_js = "[0x50, 0x48]"
    cal_slot = f"0x{beh_slot:x}" if beh_slot else "auto"
    cal_off = f"0x{dist_offset:x}" if dist_offset else "auto"
    return f"""
// POV v5 — camera behavior dist scalar (beh+0x50); matches pov_calibrate.py
// Calibrated: slot={cal_slot} offset={cal_off}
var camBase = null;
var logged = false;
var SLOT_OFFS = {slots_js};
var DIST_OFFS = {offs_js};
var CALIBRATED = {'true' if calibrated else 'false'};
var SLOT_NAMES = {{0x2a4:'Line', 0x2a8:'WallJump', 0x2ac:'Orbit', 0x2b0:'Spline', 0x2bc:'Bone'}};

function validBeh(beh) {{
    if (!beh || beh.isNull()) return false;
    try {{
        var v = beh.readU32();
        return v > 0x401000 && v < 0x800000;
    }} catch (e) {{ return false; }}
}}

function captureCam(camPtr) {{
    try {{
        if (!camPtr.add(0x540).readPointer().equals(camPtr.add(0x4ac))) return;
        camBase = camPtr;
    }} catch (e) {{}}
}}

function listTargets() {{
    var out = [];
    if (!camBase) return out;
    for (var i = 0; i < SLOT_OFFS.length; i++) {{
        try {{
            var slot = SLOT_OFFS[i];
            var beh = camBase.add(slot).readPointer();
            if (!validBeh(beh)) continue;
            var sname = SLOT_NAMES[slot] || ('slot0x'+slot.toString(16));
            for (var j = 0; j < DIST_OFFS.length; j++) {{
                var off = DIST_OFFS[j];
                var addr = beh.add(off);
                var val = addr.readFloat();
                if (!isFinite(val) || val < 10.0 || val > 8000.0) continue;
                out.push({{addr: addr, label: sname+' beh+0x'+off.toString(16), value: val}});
            }}
        }} catch (e) {{}}
    }}
    return out;
}}

function touchCam(camPtr) {{
    captureCam(camPtr);
    if (!camBase || logged) return;
    var targets = listTargets();
    if (!targets.length) return;
    logged = true;
    var best = targets[0];
    for (var i = 1; i < targets.length; i++) {{
        if (targets[i].label.indexOf('Orbit') >= 0 && targets[i].label.indexOf('+0x50') >= 0) {{
            best = targets[i]; break;
        }}
    }}
    if (currentDist === null) currentDist = best.value;
    send({{type:'addr', kind:'dist',
           addr: best.addr.toString(),
           value: best.value,
           label: best.label,
           count: targets.length}});
}}

Interceptor.attach(va(0x62c710), {{ onEnter: function(){{ touchCam(this.context.ecx); }} }});
Interceptor.attach(va(0x62c3e0), {{ onEnter: function(){{ touchCam(this.context.ecx); }} }});

var currentDist = null;
function applyDist() {{
    if (currentDist === null || !camBase) return;
    var targets = listTargets();
    for (var i = 0; i < targets.length; i++) {{
        try {{ targets[i].addr.writeFloat(currentDist); }} catch (e) {{}}
    }}
}}
setInterval(applyDist, 33);
rpc.exports.setDist = function(d) {{
    if (!camBase) return {{ok:false, msg:'no camera yet'}};
    var targets = listTargets();
    if (!targets.length) return {{ok:false, msg:'no dist targets'}};
    currentDist = d;
    applyDist();
    return {{ok:true, targets: targets.length}};
}};
"""

JS_NOHUD = r"""
var hudFlag = va(0x82e540);
var origVal = null;
try { origVal = hudFlag.readU32(); } catch (e) {}
send({type:'info', msg:'hud flag orig='+(origVal===null?'?':'0x'+origVal.toString(16))});
rpc.exports.setHud = function(visible) {
    try {
        hudFlag.writeU32(visible ? (origVal !== null ? origVal : 1) : 8);
        return {ok:true};
    } catch (e) { return {ok:false, msg: ''+e}; }
};
"""

JS_GRASS_CUTTER = r"""
// Grass cutter v5 — per-blade cuts stored by world XZ (survives LOD reload).
var renderCtx = null, playerEnt = null, lastPlayer = null, cutSpots = [];
var CUT_R = 750, CUT_R2 = CUT_R * CUT_R, MERGE_R2 = (CUT_R * 0.45) * (CUT_R * 0.45);
var attackUntil = 0, culled = 0;
var getKey = null;
try { getKey = new NativeFunction(Module.getExportByName('user32.dll', 'GetAsyncKeyState'), 'int16', ['int']); } catch (e) {}

function goodPos(x, y, z) {
    return isFinite(x) && isFinite(y) && isFinite(z) && Math.abs(x) > 200 && Math.abs(z) > 200 &&
        Math.abs(x) < 60000 && Math.abs(z) < 60000 && y > -800 && y < 12000;
}
function dist2d(ax, az, bx, bz) { var dx = ax - bx, dz = az - bz; return dx * dx + dz * dz; }
function rememberPlayer(pos, src) { lastPlayer = { x: pos.x, y: pos.y, z: pos.z, src: src }; return lastPlayer; }
function playerPos() {
    if (playerEnt && !playerEnt.isNull()) {
        try {
            var x2 = playerEnt.add(0x24).readFloat(), y2 = playerEnt.add(0x28).readFloat(), z2 = playerEnt.add(0x2c).readFloat();
            if (goodPos(x2, y2, z2)) return rememberPlayer({ x: x2, y: y2, z: z2 }, 'ent');
        } catch (e2) {}
    }
    try {
        if (renderCtx && !renderCtx.isNull()) {
            var x = renderCtx.add(0xe0).readFloat(), y = renderCtx.add(0xe4).readFloat(), z = renderCtx.add(0xe8).readFloat();
            if (goodPos(x, y, z)) return rememberPlayer({ x: x, y: y, z: z }, 'ctx');
        }
    } catch (e) {}
    return lastPlayer;
}
function attacking() { return Date.now() < attackUntil; }
function pulseAttack(reason) { attackUntil = Date.now() + 900; }
function nearCutSpot(x, z) {
    for (var i = 0; i < cutSpots.length; i++) {
        var s = cutSpots[i];
        if (dist2d(x, z, s.x, s.z) <= CUT_R2) return true;
    }
    return false;
}
function rememberCutSpot(x, z) {
    if (!isFinite(x) || !isFinite(z)) return;
    for (var i = 0; i < cutSpots.length; i++) {
        if (dist2d(x, z, cutSpots[i].x, cutSpots[i].z) <= MERGE_R2) return;
    }
    cutSpots.push({ x: x, z: z });
}
function handleBlade(x, y, z, yAddr) {
    if (!goodPos(x, y, z)) return false;
    var sink = nearCutSpot(x, z);
    if (!sink && attacking()) {
        var pp = playerPos();
        if (pp && dist2d(pp.x, pp.z, x, z) <= CUT_R2) {
            rememberCutSpot(x, z); sink = true; culled++;
            if (culled <= 20 || culled % 25 === 0) send({type:'info', msg:'Grass cutter: cut #'+culled+' spots='+cutSpots.length});
        }
    }
    if (sink) { try { yAddr.writeFloat(-50000); } catch (e) {} }
    return sink;
}
Interceptor.attach(va(0x4a3bf3), {
    onEnter: function () {
        try {
            var edi = this.context.edi;
            handleBlade(edi.readFloat(), edi.add(4).readFloat(), edi.add(8).readFloat(), edi.add(4));
        } catch (e) {}
    }
});
Interceptor.attach(va(0x4a4730), {
    onEnter: function () {
        try {
            var ebx = this.context.ebx;
            handleBlade(ebx.sub(4).readFloat(), ebx.readFloat(), ebx.add(4).readFloat(), ebx);
        } catch (e) {}
    }
});
Interceptor.attach(va(0x4a38e0), { onEnter: function (args) { try { renderCtx = args[1]; } catch (e) {} } });
Interceptor.attach(va(0x45c4e0), {
    onEnter: function () {
        try {
            var sp = this.context.esp, namePtr = sp.add(4).readU32(), inst = sp.add(12).readU32();
            if (namePtr > 0x100000) {
                var nm = '';
                for (var i = 0; i < 32; i++) { var b = ptr(namePtr).add(i).readU8(); if (b === 0 || b < 32 || b > 126) break; nm += String.fromCharCode(b); }
                if (nm === 'Hiro' && inst > 0x100000) playerEnt = ptr(inst);
            }
        } catch (ex) {}
    }
});
Interceptor.attach(va(0x458a6f), {
    onEnter: function () {
        try { var tag = this.context.esi.add(0x54).readU32() & 0xffffff; if (tag === 0x629) playerEnt = this.context.esi; } catch (ex) {}
    }
});
function isSwordSwing(s) {
    return s && (s.indexOf('/CloseCombat/Sword/') >= 0 || s.indexOf('Jump_Attack') >= 0 || s.indexOf('JumpSlam') >= 0);
}
function checkAnimArg(p) {
    try { var s = p.readCString(); if (isSwordSwing(s)) pulseAttack('anim'); } catch (e) {}
}
Interceptor.attach(va(0x5295d0), {
    onEnter: function (args) {
        checkAnimArg(args[0]);
        try { checkAnimArg(this.context.esp.add(4).readPointer()); } catch (e) {}
    }
});
var lastCombatPulse = 0;
Interceptor.attach(va(0x5ec330), {
    onEnter: function () {
        var now = Date.now();
        if (now - lastCombatPulse < 250) return;
        lastCombatPulse = now;
        pulseAttack('combat');
    }
});
setInterval(function () {
    if (!getKey) return;
    var keys = [0x01, 0x02, 0x05];
    for (var i = 0; i < keys.length; i++) {
        if ((getKey(keys[i]) & 0x8000) !== 0) { pulseAttack('key'); return; }
    }
}, 40);
rpc.exports.pulseattack = function () { pulseAttack('hotkey'); return {ok:true, culled:culled}; };
send({type:'info', msg:'Grass cutter v5 enabled — cuts persist by world position'});
"""

JS_C01_FOLLOWERS_DISPLAY = r"""
// Patch Display#6 (0x65c8f0) so all 5 ninja swap-menu slots fill on any level.
// NOTE: actual swap-execution still requires the entities to exist in scene.
// In C01 only Hiro+Futo entities exist, so selecting Tora/Kunoichi/Shou
// defaults to Hiro. This patch is display-only — useful for visual mods, broken
// for actual gameplay swap on levels missing the ninjas' entities.
var target = va(0x65c95d);
var PATCH_HEX = '__C01_DISPLAY_PATCH_HEX__';
var hex = PATCH_HEX.split(' ');
var buf = new Uint8Array(hex.length);
for (var i = 0; i < hex.length; i++) buf[i] = parseInt(hex[i], 16);
try {
    Memory.protect(target, hex.length, 'rwx');
    target.writeByteArray(buf.buffer);
    Memory.protect(target, hex.length, 'r-x');
    send({type:'info', msg:'C01 followers DISPLAY patch applied ('+hex.length+' bytes)'});
} catch (e) { send({type:'error', msg:'C01 display patch err: '+e}); }
"""


def wait_for_process(name, timeout=0):
    """Poll until process exists. timeout=0 means wait forever."""
    start = time.time()
    last_log = 0.0
    while True:
        if timeout and time.time() - start > timeout:
            raise TimeoutError(f"{name} did not appear within {timeout}s")
        try:
            return frida.attach(name)
        except frida.ProcessNotFoundError:
            now = time.time()
            if now - last_log >= 30.0:
                _log(f"Still waiting for {name}...")
                last_log = now
            time.sleep(0.5)


JS_HIRO_FUTO = r"""
// "Hiro plays Futo" — swap the PLAYER's resolved anim-collection buffer to #Futo so Hiro
// animates with Futo's moveset on his own (slim) skeleton. Pure runtime, no file edits.
//   resolver 0x524db0(this /*ecx*/, char* fullName) -> buffer
//   store    0x42d880(&m_AnimVariations /*ecx*/, buffer)   (player+0x8c)
//   player = [[ninja.exe+0x46382c]] + 0xa2c]
var hf_resolve = new NativeFunction(va(0x524db0), 'pointer', ['pointer','pointer'], 'thiscall');
var hf_store   = new NativeFunction(va(0x42d880), 'void',    ['pointer','pointer'], 'thiscall');
var hf_ninja   = Memory.allocUtf8String('anmcol:animationdatabase#Ninja');
var hf_futo    = Memory.allocUtf8String('anmcol:animationdatabase#Futo');
var hf_done    = false;
// Re-apply on a poll: whenever the player is on the Ninja (Hiro) anim buffer, point it at
// Futo's buffer. Only acts when #Futo is built and DISTINCT from #Ninja (right after load it
// isn't, returning the Ninja buffer as a fallback). Re-applies after an in-game character
// switch (which rebinds the player back to #Ninja).
setInterval(function () {
    try {
        var g = va(0x86382c).readPointer();
        if (g.isNull()) return;
        var p = g.add(0xa2c).readPointer();
        if (p.isNull()) return;
        // Only act when the active character is Hiro (its bound collection name is #Ninja).
        // When the player is actually Futo (name #Futo) we leave it alone. This re-applies
        // every 250ms, so it survives the in-game Futo<->Hiro character switch.
        var nm; try { nm = p.add(0x88).readPointer().add(0xc).readUtf8String(); } catch (e) { return; }
        if (!nm || nm.indexOf('#Ninja') < 0) return;
        var nb = hf_resolve(p, hf_ninja);
        var fb = hf_resolve(p, hf_futo);
        if (fb.isNull() || fb.equals(nb)) return;        // #Futo not built/distinct yet
        if (!p.add(0x8c).readPointer().equals(fb)) {      // Hiro not already on Futo's buffer
            hf_store(p.add(0x8c), fb);
            if (!hf_done) { send({type:'info', msg:'Hiro->Futo anims applied'}); hf_done = true; }
        }
    } catch (e) {}
}, 250);
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fov", action="store_true")
    ap.add_argument("--pov", action="store_true")
    ap.add_argument("--pov-beh-slot", type=lambda x: int(x, 0), default=0,
                    help="Calibrated camera behavior slot offset (e.g. 0x2ac)")
    ap.add_argument("--pov-dist-offset", type=lambda x: int(x, 0), default=0,
                    help="Calibrated distance field on behavior (e.g. 0x50)")
    ap.add_argument("--nohud", action="store_true")
    ap.add_argument("--c01-followers-display", action="store_true",
                    help="Show all 5 ninja slots in swap menu (display only — "
                         "selecting unavailable ninjas defaults to Hiro)")
    ap.add_argument("--grass-cutter", action="store_true",
                    help="Hide grass/scatter patches near Hiro on sword swings")
    ap.add_argument("--hiro-futo", action="store_true",
                    help="Hiro plays Futo's animations (runtime anim-collection swap)")
    ap.add_argument("--process", default="ninja.exe")
    # Tolerate unknown flags (e.g. the launcher may pass --two-tables, which is not
    # implemented in this build): ignore them instead of crashing the whole hook script,
    # which would silently disable ALL runtime hooks.
    args, _unknown = ap.parse_known_args()

    if not (args.fov or args.pov or args.nohud or args.c01_followers_display
            or args.grass_cutter or args.hiro_futo):
        _log("Nothing enabled; exiting.")
        return

    enabled = [n for n, v in [("FOV", args.fov), ("POV", args.pov),
                              ("No-HUD", args.nohud),
                              ("C01-Followers-Display", args.c01_followers_display),
                              ("Grass-Cutter", args.grass_cutter),
                              ("Hiro-plays-Futo", args.hiro_futo)] if v]
    _log(f"Runtime hooks: {', '.join(enabled)}")
    _log(f"Waiting for {args.process}...")
    try:
        session = wait_for_process(args.process)
    except Exception as e:
        _log(f"Attach failed: {e}")
        _log(traceback.format_exc())
        return
    _log("Attached.")

    parts = [JS_HEADER, JS_GAME_KEYS]
    if args.fov:   parts.append(JS_FOV)
    if args.pov:
        parts.append(_js_pov(args.pov_beh_slot, args.pov_dist_offset))
        if args.pov_beh_slot and args.pov_dist_offset:
            _log(f"POV calibrated: cam+0x{args.pov_beh_slot:x} beh+0x{args.pov_dist_offset:x}")
        else:
            _log("POV v5 — behavior beh+0x50 (Orbit etc); run Tools/pov_calibrate.py if K/L do nothing")
    if args.nohud: parts.append(JS_NOHUD)
    if args.grass_cutter:
        parts.append(JS_GRASS_CUTTER)
    if args.hiro_futo:
        parts.append(JS_HIRO_FUTO)
    if args.c01_followers_display:
        # Precomputed bytes from Tools/patch_c01_followers.py build_patch()
        C01_PATCH_HEX = (
            "57 68 dc 17 7a 00 68 80 17 7a 00 6a 01 6a 00 8d 45 24 50 6a 00 8b cb e8 d7 43 00 00 "
            "68 d4 17 7a 00 68 80 17 7a 00 6a 01 6a 00 8d 85 38 01 00 00 50 6a 01 8b cb e8 b9 43 00 00 "
            "68 cc 17 7a 00 68 80 17 7a 00 6a 01 6a 00 8d 85 4c 02 00 00 50 6a 02 8b cb e8 9b 43 00 00 "
            "68 b8 17 7a 00 68 80 17 7a 00 6a 01 6a 00 8d 85 60 03 00 00 50 6a 03 8b cb e8 7d 43 00 00 "
            "68 c0 17 7a 00 68 80 17 7a 00 6a 01 6a 00 8d 85 74 04 00 00 50 6a 04 8b cb e8 5f 43 00 00 "
            "eb 6e " + ("cc " * 110).strip()
        ).strip()
        parts.append(JS_C01_FOLLOWERS_DISPLAY.replace(
            '__C01_DISPLAY_PATCH_HEX__', C01_PATCH_HEX))
    js = "\n".join(parts)

    script = session.create_script(js)
    state = {"fov": 67.4, "dist": None, "hud": True}

    def on_msg(m, d):
        if m.get("type") == "error":
            _log(f"[frida] {m.get('description', m)}")
            return
        p = m.get("payload", {})
        t = p.get("type")
        if t == "addr":
            if p.get("kind") == "fov":
                _log(f"[capture] FOV  @ {p['addr']}  ({math.degrees(p['value']):.1f}°)")
            else:
                _log(f"[capture] DIST @ {p['addr']}  ({p['value']:.0f}) {p.get('label', '')}")
                if args.pov and p.get("value", 0) >= 10:
                    state["dist"] = float(p["value"])
        elif t == "info":
            _log(f"[info] {p.get('msg')}")
        elif t == "error":
            _log(f"[ERR] {p.get('msg')}")
    script.on("message", on_msg)
    try:
        script.load()
    except Exception as e:
        _log(f"Script load failed: {e}")
        _log(traceback.format_exc())
        return
    api = script.exports_sync if hasattr(script, "exports_sync") else script.exports
    handlers = {}

    if args.fov:
        def adj_fov(d):
            state["fov"] = max(MIN_FOV, min(MAX_FOV, state["fov"] + d))
            r = api.set_fov(state["fov"])
            if r.get("ok"): _log(f"FOV  = {state['fov']:.0f}°")
            else: _log("FOV set failed (load a scene first?)")
        handlers["b"] = lambda: adj_fov(-FOV_STEP)
        handlers["n"] = lambda: adj_fov(+FOV_STEP)
        _log(f"  B/N = FOV  -/+ {FOV_STEP:.0f}°")

    if args.pov:
        def adj_dist(d):
            base = state["dist"] if state["dist"] is not None else 600.0
            state["dist"] = max(MIN_DIST, min(MAX_DIST, base + d))
            r = api.set_dist(state["dist"])
            if r.get("ok"): _log(f"DIST = {state['dist']:.0f}")
            else: _log(f"DIST set failed: {r.get('msg', 'load C01 first?')}")
        handlers["k"] = lambda: adj_dist(-DIST_STEP)
        handlers["l"] = lambda: adj_dist(+DIST_STEP)
        _log(f"  K/L = DIST -/+ {DIST_STEP:.0f}")

    if args.nohud:
        def toggle_hud():
            state["hud"] = not state["hud"]
            r = api.set_hud(state["hud"])
            if r.get("ok"): _log(f"HUD = {'on' if state['hud'] else 'off'}")
            else: _log("HUD toggle failed")
        handlers["m"] = toggle_hud
        _log("  M   = toggle HUD")

    if args.grass_cutter:
        def cut_grass():
            try:
                r = api.pulseattack()
                if r.get("ok"):
                    _log(f"Grass cut pulse (total culled: {r.get('culled', '?')})")
            except Exception as e:
                _log(f"Grass cut failed: {e}")
        handlers["g"] = cut_grass
        _log("  G   = cut visible grass")

    _log("Keys polled in-game (GetAsyncKeyState) — work while game is focused.")
    try:
        while True:
            try:
                for key in api.poll_keys():
                    fn = handlers.get(key)
                    if fn:
                        fn()
            except Exception:
                pass
            time.sleep(0.04)
    except KeyboardInterrupt:
        pass
    finally:
        try: script.unload()
        except Exception: pass
        try: session.detach()
        except Exception: pass


if __name__ == "__main__":
    main()
