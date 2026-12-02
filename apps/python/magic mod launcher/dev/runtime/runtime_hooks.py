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
import argparse, json, math, os, struct, subprocess, sys, threading, time, traceback, zipfile
import frida


def _tools_dir():
    """Locate the shared Tools/ folder (needed for --tpf: tpf_reader/tpf_hash_db/import_tex),
    same walk-up-from-app-dir logic as HiroInvisMod._find_tools_dir()."""
    base = os.environ.get("MNM_APP_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    d = base
    # ⚠ scripts/python FIRST, "Tools" kept as a fallback -- see HiroInvisMod._find_tools_dir().
    # Depth 7, not 5: the launcher moved to apps/python/magic mod launcher/.
    for _ in range(7):
        for cand in (os.path.join(d, "scripts", "python"), os.path.join(d, "Tools")):
            if os.path.isdir(cand):
                return cand
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return os.path.join(os.path.dirname(base), "Tools")


def measure_input_scan():
    """How long DirectInput takes to enumerate every input device, in ms, or None.

    The same call the game makes at startup (IDirectInput8::EnumDevices over DI8DEVCLASS_ALL). A
    device that does not answer is waited on for ten seconds, and four of those is this game's whole
    startup -- so the number is worth knowing, and it costs nothing to take once in the background.
    """
    import ctypes
    import time
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort),
                    ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]

    class INST(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("guidInstance", GUID), ("guidProduct", GUID),
                    ("dwDevType", wintypes.DWORD), ("inst", ctypes.c_char * 260),
                    ("prod", ctypes.c_char * 260), ("guidFF", GUID),
                    ("usagePage", wintypes.WORD), ("usage", wintypes.WORD)]

    try:
        k32 = ctypes.WinDLL("kernel32.dll")
        k32.GetModuleHandleW.restype = ctypes.c_void_p      # a 32-bit return truncates the handle
        hinst = k32.GetModuleHandleW(None)
        di = ctypes.WinDLL("dinput8.dll")
        create = di.DirectInput8Create
        create.restype = ctypes.c_long
        create.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(GUID),
                           ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        iid = GUID(0xBF798030, 0x483A, 0x4DA2,
                   (ctypes.c_ubyte * 8)(0xAA, 0x99, 0x5D, 0x64, 0xED, 0x36, 0x97, 0x00))
        pdi = ctypes.c_void_p()
        if create(hinst, 0x0800, ctypes.byref(iid), ctypes.byref(pdi), None) or not pdi:
            return None
        vt = ctypes.cast(pdi, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        CB = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.POINTER(INST), ctypes.c_void_p)
        enum = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.DWORD, CB,
                                  ctypes.c_void_p, wintypes.DWORD)(vt[4])
        slow = []
        last = [time.time()]

        def cb(i, _c):
            now = time.time()
            ms = (now - last[0]) * 1000.0
            last[0] = now
            if ms > 1000:
                try:
                    slow.append((int(ms), i.contents.prod.decode("latin1", "replace").strip("\0")))
                except Exception:
                    slow.append((int(ms), "?"))
            return True

        t0 = time.time()
        enum(pdi, 0, CB(cb), None, 0)
        total = int((time.time() - t0) * 1000)
        for ms, prod in slow:
            _log("  input scan: %s took %.1f s" % (prod[:40], ms / 1000.0))
        return total
    except Exception as e:
        _log(f"  input scan could not be measured: {e}")
        return None


def _save_path():
    """globalUserSaveFile lives beside the launcher (MNM_APP_DIR) or, when run standalone,
    one level up from runtime/ (the dev/ folder)."""
    base = os.environ.get("MNM_APP_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "globalUserSaveFile")


def _load_user_save():
    try:
        with open(_save_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _app_base():
    return os.environ.get("MNM_APP_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _shaders_dir():
    """Shading presets live one-file-per-preset in shaders/ (see HiroInvisMod._save_presets) so they
    can be copied and shared individually. Both sides must agree on this layout."""
    return os.path.join(_app_base(), "shaders")


PRESET_JSON, PRESET_GB_JSON = "preset.json", "gamebanana.json"
PREVIEW_NAMES = ("preview.png", "preview.jpg", "preview.jpeg", "preview.webp")


def _preset_filename(name):
    """One self-contained .zip per preset — same layout HiroInvisMod writes."""
    safe = "".join(c if (c.isalnum() or c in " -_()") else "_" for c in name).strip() or "preset"
    return safe[:60] + ".zip"


def _read_preset_zip(path):
    """(name, preset, gb, previewBytes, previewExt) from one preset zip, or None."""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            pj = next((n for n in names if os.path.basename(n).lower() == PRESET_JSON), None)
            if pj is None:
                pj = next((n for n in names if n.lower().endswith((".json", ".mnpreset"))
                           and os.path.basename(n).lower() != PRESET_GB_JSON), None)
            if pj is None:
                return None
            obj = json.loads(z.read(pj).decode("utf-8", "ignore"))
            gb = {}
            gj = next((n for n in names if os.path.basename(n).lower() == PRESET_GB_JSON), None)
            if gj:
                try:
                    gb = json.loads(z.read(gj).decode("utf-8", "ignore")) or {}
                except Exception:
                    gb = {}
            img, ext = None, ""
            pv = next((n for n in names if os.path.basename(n).lower() in PREVIEW_NAMES), None)
            if pv:
                img, ext = z.read(pv), os.path.splitext(pv)[1].lower()
            nm = str(obj.get("name") or os.path.splitext(os.path.basename(path))[0])
            return nm, _norm_preset(obj), gb, img, ext
    except Exception:
        return None


def _author_name():
    try:
        with open(os.path.join(_app_base(), "config.json"), encoding="utf-8") as f:
            return (json.load(f).get("author_name") or "").strip()
    except Exception:
        return ""


def _norm_preset(p):
    if isinstance(p, dict) and isinstance(p.get("values"), dict):
        return {"values": p.get("values") or {}, "author": p.get("author") or "",
                "modified_by": p.get("modified_by") or "", "source": p.get("source") or ""}
    return {"values": p if isinstance(p, dict) else {}, "author": "", "modified_by": "", "source": ""}


def _load_presets():
    d = _shaders_dir()
    out = {}
    if os.path.isdir(d):
        for fn in sorted(os.listdir(d)):
            path = os.path.join(d, fn)
            if fn.lower().endswith(".zip"):
                got = _read_preset_zip(path)
                if got:
                    nm, p, gb, _, _ = got
                    if gb and not p.get("gb"):
                        p["gb"] = gb
                    p["_path"] = path
                    out.setdefault(nm, p)
                continue
            if not fn.lower().endswith((".mnpreset", ".json")):
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    obj = json.load(f)
            except Exception:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("presets"), dict):
                for k, v in obj["presets"].items():
                    out.setdefault(str(k), _norm_preset(v))
            elif isinstance(obj, dict) and isinstance(obj.get("values"), dict):
                out.setdefault(str(obj.get("name") or os.path.splitext(fn)[0]), _norm_preset(obj))
    return {"version": 1, "active": _load_user_save().get("shading_preset"), "presets": out}


def _write_presets(presets):
    """One file per preset in shaders/, pruning the ones that are gone. Mirrors
    HiroInvisMod._save_presets — an unparseable file is left alone rather than deleted."""
    d = _shaders_dir()
    try:
        os.makedirs(d, exist_ok=True)
        keep = set()
        for nm, p in presets.items():
            fn = _preset_filename(nm)
            keep.add(fn.lower())
            path = os.path.join(d, fn)
            # The console only edits slider values, so the preview and provenance already inside a
            # preset's zip have to be carried across rather than dropped on every save.
            old = p.get("_path") if isinstance(p, dict) else None
            img, ext, gb = None, "", p.get("gb") or {}
            for cand in (old, path):
                if cand and os.path.isfile(cand) and cand.lower().endswith(".zip"):
                    got = _read_preset_zip(cand)
                    if got:
                        _, _, gb0, img, ext = got
                        gb = gb or gb0
                        if img:
                            break
            body = {"name": nm, "values": p.get("values") or {}, "author": p.get("author") or "",
                    "modified_by": p.get("modified_by") or "", "source": p.get("source") or ""}
            tmp = path + ".tmp"
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(PRESET_JSON, json.dumps(body, indent=2))
                if gb:
                    z.writestr(PRESET_GB_JSON, json.dumps(gb, indent=2))
                if img:
                    z.writestr("preview" + (ext or ".png"), img)
            os.replace(tmp, path)
        for fn in os.listdir(d):
            low = fn.lower()
            if not low.endswith((".zip", ".mnpreset", ".json")) or low in keep:
                continue
            path = os.path.join(d, fn)
            if low.endswith(".zip"):
                if _read_preset_zip(path) is None:
                    continue                   # unreadable -> never destroy it
                os.remove(path)
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    json.load(f)
            except Exception:
                continue                       # unreadable -> never destroy it
            os.remove(path)                    # folded into a .zip, renamed, or deleted
    except Exception:
        pass


def _update_presets(key, value):
    """The console only knows preset NAMES and slider values, so it sends the whole {name: values}
    set. Merge rather than overwrite: an existing preset keeps its original author, and if someone
    else edits it they're recorded as the editor instead of replacing the credit."""
    d = _load_presets()
    me = _author_name()
    if key == "entity_preset_active":
        u = _load_user_save()
        if value:
            u["shading_preset"] = value
        else:
            u.pop("shading_preset", None)
        try:
            with open(_save_path(), "w", encoding="utf-8") as f:
                json.dump(u, f, indent=2)
        except Exception:
            pass
        return
    else:
        incoming = value if isinstance(value, dict) else {}
        out = {}
        for nm, vals in incoming.items():
            vals = vals if isinstance(vals, dict) else {}
            cur = (d.get("presets") or {}).get(nm)
            if cur:
                changed = cur.get("values") != vals
                editor = cur.get("modified_by") or ""
                if changed and me and cur.get("author") and cur["author"] != me:
                    editor = me
                out[nm] = {"values": vals, "author": cur.get("author") or me,
                           "modified_by": editor, "source": cur.get("source") or ""}
            else:
                out[nm] = {"values": vals, "author": me, "modified_by": "", "source": ""}
        _write_presets(out)
        if d.get("active") not in out:
            u = _load_user_save()
            if u.pop("shading_preset", None) is not None:
                try:
                    with open(_save_path(), "w", encoding="utf-8") as f:
                        json.dump(u, f, indent=2)
                except Exception:
                    pass


def _update_user_save(key, value):
    if key in ("entity_presets", "entity_preset_active"):
        _update_presets(key, value)
        return
    d = _load_user_save()
    if value is None:
        d.pop(key, None)
    else:
        d[key] = value
    try:
        with open(_save_path(), "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
    except Exception:
        pass

_T0 = time.time()


def _log(msg: str) -> None:
    # A CLOCK. Every line carries milliseconds since this worker started, so "the window takes ages"
    # can be read off the log -- the gap between the spawn and the first D3D line IS the game's own
    # startup, and nothing else had to be guessed once this was here.
    line = "[+%6dms] %s" % (int((time.time() - _T0) * 1000), msg)
    print(line, flush=True)
    bases = []
    if os.environ.get("MNM_APP_DIR"):
        bases.append(os.environ["MNM_APP_DIR"])
    bases.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    bases.append(os.path.dirname(os.path.abspath(__file__)))
    seen = set()
    for base in bases:
        if not base or base in seen:
            continue
        seen.add(base)
        try:
            with open(os.path.join(base, "hooks.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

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
try { _gk = new NativeFunction(Process.getModuleByName('user32.dll').getExportByName('GetAsyncKeyState'), 'int16', ['int']); } catch (e) {}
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
try { getKey = new NativeFunction(Process.getModuleByName('user32.dll').getExportByName('GetAsyncKeyState'), 'int16', ['int']); } catch (e) {}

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

# Texmod-style live texture injection (see project_mini_ninjas_texmod_tpf.md). Hooks the FIXED
# Microsoft D3D9 vtable slots (CreateTexture=23, LockRect=19, UnlockRect=20 -- same for every D3D9
# game, no ninja.exe-specific addresses needed, unlike the va()-based hooks above).
#
# Fully reactive, no offline per-game hash database needed (matches how real Texmod itself works --
# it hashes whatever the game actually creates, live, rather than needing a pre-built list of every
# texture in the game): Python posts just the .tpf's TARGET HASHES up front ('set_targets'); each
# distinct texture object is hashed AT MOST ONCE, ever, the first time it's unlocked (`hashedTex`,
# a plain JS dict keyed by pointer value -- fast, near-zero-cost). A real D3D9 API exists for
# tagging this kind of "have I already processed this object" flag directly onto the COM object
# itself (IDirect3DResource9::SetPrivateData/GetPrivateData) rather than a side dict keyed by
# address, which was tried here and DOES fix the address-reuse bug below just as well -- but it
# costs two real native calls (plus fresh heap allocations for the in/out buffers) per distinct
# texture, through Frida's JS->native bridge, which is real overhead a level's texture-loading
# burst notices (this is what caused a reported "levels take longer to load now" regression) in a
# way plain C++ calling its own API never would. Reverted back to the plain dict for that reason --
# see project_mini_ninjas_texmod_tpf.md. The address-reuse bug itself is instead fixed the cheap
# way: `hashedTex[key]` is explicitly cleared every time CreateTexture hands back that same address
# (see hookCreateTexture) -- a level transition frees old textures and creates new ones, and D3D9/
# the driver is free to reuse a freed texture's address for a new, unrelated one, so without this a
# NEW texture at a REUSED address would wrongly inherit the OLD (unrelated, already-gone) texture's
# "already hashed" flag and get silently skipped forever (a real, reproduced bug: worked on one
# level, silently failed on the next -- CreateTexture always fires for a genuinely new object, reused
# address or not, so clearing there is exactly as correct as the SetPrivateData version, just cheap).
# On a match, JS asks
# Python to encode the matching .tpf source to that texture's own live w/h ('tpf_need' -> Python's
# encode_for_dims() -> 'load_replacement' answer). Because most level textures are uploaded exactly
# once and never locked again, JS also proactively re-Locks/writes/Unlocks the original texture
# object itself once the answer arrives (same LockRect/UnlockRect the game itself would call),
# instead of only patching-on-next-natural-lock like a purely passive hook would -- but that Lock
# call is QUEUED and only actually performed from inside our own EndScene hook, never straight from
# the recv() callback that received the answer: recv() fires whenever Frida's message pump gets to
# it, with no guarantee that's the D3D9 device's own thread, and Locking cross-thread on a device
# that wasn't created D3DCREATE_MULTITHREADED is undefined behavior -- it can appear to work, then
# fail unpredictably under extra load (more .tpf mods enabled = more messages in flight = a wider
# race window), which is exactly the "works sometimes, depends what else is enabled" symptom this
# queue+EndScene-drain design fixes (see project_mini_ninjas_texmod_tpf.md).
JS_TPF_INJECT = r"""
(function () {
    var PS = Process.pointerSize, hookedCreate = false, hookedTexVt = false, hookedEndScene = false;
    var tracked = {}, lockInfo = {}, replacements = {}, targetHashes = {}, requested = {}, hashedTex = {};
    var LockRectFn = null, UnlockRectFn = null;
    var DXT1 = 0x31545844, DXT5 = 0x35545844;

    var CRC_TABLE = (function () {
        var t = new Uint32Array(256);
        for (var n = 0; n < 256; n++) {
            var c = n;
            for (var k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
            t[n] = c >>> 0;
        }
        return t;
    })();
    function texmodHash(buf) {
        var view = new Uint8Array(buf);
        var crc = 0xFFFFFFFF >>> 0;
        for (var i = 0; i < view.length; i++) crc = (CRC_TABLE[(crc ^ view[i]) & 0xFF] ^ (crc >>> 8)) >>> 0;
        return crc >>> 0;   // no final invert -- matches Texmod's own convention
    }

    // Re-Lock/write/Unlock a texture object we've already identified by hash, using the exact same
    // vtable functions the game itself calls -- needed because the JS 'load_replacement' answer
    // normally arrives well after the texture's one-and-only natural lock has already finished.
    //
    // The actual Lock/write/Unlock is deferred to EndScene (see hookEndSceneForLatePatch below)
    // rather than done immediately here: 'load_replacement' arrives via recv(), which fires whenever
    // Frida's own message pump gets to it -- NOT guaranteed to be the D3D9 device's own thread. D3D9
    // devices aren't thread-safe unless created with D3DCREATE_MULTITHREADED, so calling LockRect
    // cross-thread is undefined behavior: it can appear to work, then fail unpredictably under any
    // extra load (e.g. more .tpf mods enabled at once = more messages in flight = a wider timing
    // window for the race) -- this was the actual cause of "works sometimes, depends what else is
    // enabled" reports. EndScene is called every frame ON the device's own thread by API contract,
    // so draining the queue there is the only place a Lock call here is unambiguously legal.
    var pendingLate = [];
    var LATE_PATCH_MAX_TRIES = 180;   // ~3s at 60fps -- long enough to outlast any real contention,
                                       // bounded so a texture that's genuinely gone doesn't spin forever
    function applyLateReplacement(reqKey, data) {
        pendingLate.push({ hash: reqKey, data: data, tries: 0 });
    }
    function drainPendingLate() {
        if (!pendingLate.length || !LockRectFn || !UnlockRectFn) return;
        var still = [];
        for (var i = 0; i < pendingLate.length; i++) {
            var item = pendingLate[i];
            var appliedAny = false;
            for (var key in tracked) {
                var info = tracked[key];
                if (info.reqKey !== item.hash || item.data.byteLength !== info.nbytes) continue;
                try {
                    var texPtr = ptr(key);
                    var lockedRectBuf = Memory.alloc(16);
                    var hr = LockRectFn(texPtr, 0, lockedRectBuf, ptr(0), 0);
                    if (hr !== 0) continue;
                    var pBits = lockedRectBuf.add(PS === 8 ? 8 : 4).readPointer();
                    pBits.writeByteArray(item.data);
                    UnlockRectFn(texPtr, 0);
                    appliedAny = true;
                    send({ type: 'info', msg: 'tpf substituted (late) ' + info.hash + ' (' + info.w + 'x' + info.h + ')' });
                } catch (e) {
                    send({ type: 'info', msg: 'tpf: late-patch failed for ' + info.hash + ': ' + e });
                }
            }
            if (!appliedAny) {
                item.tries++;
                if (item.tries < LATE_PATCH_MAX_TRIES) still.push(item);
                else send({ type: 'info', msg: 'tpf: gave up late-patching ' + item.hash + ' after ' + item.tries + ' frames' });
            }
        }
        pendingLate = still;
    }

    function hookEndSceneForLatePatch(dev) {
        var vt = dev.readPointer();
        var EndScene = vt.add(42 * PS).readPointer();
        Interceptor.attach(EndScene, { onEnter: function () { try { drainPendingLate(); } catch (e) {} } });
    }

    function hookTextureVtable(texPtr) {
        hookedTexVt = true;
        var vt = texPtr.readPointer();
        var LockRect = vt.add(19 * PS).readPointer();
        var UnlockRect = vt.add(20 * PS).readPointer();
        LockRectFn = new NativeFunction(LockRect, 'int32', ['pointer', 'uint32', 'pointer', 'pointer', 'uint32'], 'stdcall');
        UnlockRectFn = new NativeFunction(UnlockRect, 'int32', ['pointer', 'uint32'], 'stdcall');
        Interceptor.attach(LockRect, {
            onEnter: function (a) { this.self = a[0]; this.level = a[1].toInt32(); this.pLocked = a[2]; },
            onLeave: function (ret) {
                if (ret.toInt32() !== 0) return;
                var key = this.self.toString();
                if (!(key in tracked)) return;
                try {
                    // D3DLOCKED_RECT = { INT Pitch; void* pBits; } -- Pitch is the driver's actual
                    // bytes-per-row (may include alignment padding beyond width*bytesPerPixel for
                    // uncompressed formats), needed to size/read the buffer correctly for anything
                    // that isn't DXT-block-compressed.
                    var pitch = this.pLocked.readS32();
                    var pBits = this.pLocked.add(PS === 8 ? 8 : 4).readPointer();
                    lockInfo[key] = { pBits: pBits, pitch: pitch, level: this.level };
                } catch (e) {}
            }
        });
        Interceptor.attach(UnlockRect, {
            onEnter: function (a) { this.self = a[0]; },
            onLeave: function (ret) {
                var key = this.self.toString();
                var li = lockInfo[key]; var info = tracked[key];
                delete lockInfo[key];
                if (!li || !info || li.level !== 0) return;
                try {
                    var isDxt = (info.fmt === DXT1 || info.fmt === DXT5);
                    if (!(key in hashedTex)) {
                        // Hash this texture object AT MOST ONCE, ever -- the actual perf fix (an
                        // unchanging static texture re-locked repeatedly would otherwise re-pay the
                        // CRC32 cost every single time for the rest of the level). `hashedTex` is
                        // cleared for this key on every CreateTexture (see hookCreateTexture) so a
                        // texture that reuses a freed address is always treated as genuinely new.
                        hashedTex[key] = true;
                        // Compressed formats: one "row" of blocks covers 4 pixel-rows. Everything
                        // else (raw/uncompressed -- small HUD/UI art like a crosshair, which the
                        // game never bothers DXT-compressing): the driver's own pitch times height.
                        var nbytes = isDxt ? li.pitch * Math.max(1, Math.floor((info.h + 3) / 4))
                                           : li.pitch * info.h;
                        var buf = li.pBits.readByteArray(nbytes);
                        var h = texmodHash(buf);
                        var hHex = '0x' + (h >>> 0).toString(16);
                        // Same hash CAN legitimately need a different encode on different levels (a
                        // texture that's, say, 512x512 in one level and 256x256 in another would
                        // still hash the same raw content differently sized) -- key request/answer
                        // caching by hash+size together, not hash alone, so that case re-encodes
                        // instead of silently reusing/rejecting a wrong-sized cached answer forever.
                        var reqKey = hHex + '@' + nbytes;
                        info.hash = hHex; info.nbytes = nbytes; info.pitch = li.pitch; info.reqKey = reqKey;
                        if ((hHex in targetHashes) && !(reqKey in requested) && !(reqKey in replacements)) {
                            requested[reqKey] = true;
                            send({ type: 'tpf_need', hash: reqKey, srcHash: hHex, w: info.w, h: info.h, fmt: info.fmt, pitch: li.pitch });
                        }
                    }
                    if (info.reqKey && (info.reqKey in replacements)) {
                        var rep = replacements[info.reqKey];
                        if (rep.byteLength === info.nbytes) {
                            li.pBits.writeByteArray(rep);
                            send({ type: 'info', msg: 'tpf substituted ' + info.hash + ' (' + info.w + 'x' + info.h + ')' });
                        }
                    }
                } catch (e) {}
            }
        });
    }

    function hookCreateTexture(dev) {
        var vt = dev.readPointer();
        var CreateTexture = vt.add(23 * PS).readPointer();
        Interceptor.attach(CreateTexture, {
            onEnter: function (a) {
                this.w = a[1].toInt32(); this.h = a[2].toInt32();
                this.fmt = a[5].toInt32(); this.ppTex = a[7];
            },
            onLeave: function (ret) {
                if (ret.toInt32() !== 0) return;
                // Track every format, not just DXT1/DXT5 -- small HUD/UI textures (crosshairs,
                // icons) are typically uncompressed and would otherwise never be seen at all.
                // (A D3DPOOL_MANAGED-only filter was tried here to cut load-time hashing cost, but
                // a live regression test showed Hiro's own body texture isn't MANAGED either --
                // this game apparently uses a different pool for real loaded assets than assumed --
                // so it silently broke the whole feature. Reverted; see project_mini_ninjas_texmod_tpf.md.)
                try {
                    var texPtr = this.ppTex.readPointer();
                    var texKey = texPtr.toString();
                    // CreateTexture just handed back a genuinely NEW object -- but D3D9/the driver
                    // is free to reuse a freed texture's old memory address for it (very likely
                    // across a level transition, where the previous level's textures get released
                    // and the new level's get allocated). Without this, a stale `hashedTex[texKey]`
                    // from the OLD (unrelated, already-gone) texture at this same address would
                    // block ever hashing the NEW one, silently skipping it forever -- this was why a
                    // mod could work on one level and not another, and change between runs (address
                    // reuse is allocator-order-dependent, not deterministic). Always start fresh.
                    delete hashedTex[texKey];
                    delete lockInfo[texKey];
                    tracked[texKey] = { w: this.w, h: this.h, fmt: this.fmt };
                    if (!hookedTexVt) hookTextureVtable(texPtr);
                } catch (e) {}
            }
        });
        if (!hookedEndScene) { hookedEndScene = true; hookEndSceneForLatePatch(dev); }
        send({ type: 'info', msg: 'tpf: CreateTexture hooked' });
    }

    function tryCreate() {
        if (hookedCreate) return;
        var d9 = Process.findModuleByName('d3d9.dll'); if (!d9) return;
        var c9 = d9.findExportByName('Direct3DCreate9'); if (!c9) return;
        hookedCreate = true;
        Interceptor.attach(c9, {
            onLeave: function (ret) {
                if (ret.isNull()) return;
                var cdev = ret.readPointer().add(16 * PS).readPointer();
                Interceptor.attach(cdev, {
                    onEnter: function (a) { this.pp = a[6]; },
                    onLeave: function () { try { var d = this.pp.readPointer(); if (!d.isNull()) hookCreateTexture(d); } catch (e) {} }
                });
            }
        });
    }
    var iv = setInterval(tryCreate, 50);
    setTimeout(function () { clearInterval(iv); }, 30000);

    recv('set_targets', function (msg) {
        (msg.hashes || []).forEach(function (h) { targetHashes[h] = true; });
        send({ type: 'info', msg: 'tpf: watching for ' + (msg.hashes || []).length + ' target hash(es)' });
    });

    function armRecv() {
        recv('load_replacement', function (msg, data) {
            replacements[msg.hash] = data;
            send({ type: 'info', msg: 'tpf: loaded replacement for ' + msg.hash + ' (' + data.byteLength + ' bytes)' });
            applyLateReplacement(msg.hash, data);
            armRecv();
        });
    }
    armRecv();
})();
"""


JS_SECOND_INSTANCE = r"""
(function () {
  var KEEP = [];
  var SEEN = {};
  var NS = String.fromCharCode(92);
  // The six draw-thread events this started with, kept as a note: they were the first shared
  // names found, by logging every named object the game creates.
  var MINE = ['DrawStart', 'DrawUpdate', 'DrawEnd', 'DrawDebugBegin', 'DrawDebugEnd', 'DrawExit'];
  function renamed(nm) {
    if (!nm) return null;
    // Match on the LAST component, so a namespaced name is handled too: the lock may well be
    // created as Global-backslash-GlacierMutex, and an earlier version of this skipped anything
    // namespaced -- which skipped the lock itself and brought back "Mini Ninjas is already
    // running on your system.". Only OUR names are touched; every other Windows object is left
    // exactly as it is.
    var suffix = '_' + Process.id;
    // IDEMPOTENT. The game asks for the same name more than once (create, then open), and our own
    // renamed string can come back in; renaming twice would give one call X_pid and another
    // X_pid_pid -- two different objects inside one process, so the draw thread would wait on an
    // event the main thread never signals.
    if (nm.length >= suffix.length && nm.slice(-suffix.length) === suffix) return null;
    return nm + suffix;
  }

  /* WHOSE OBJECT IS IT? Not decidable from the name, which cost two wrong rules:
       - "namespaced names are Windows' own" skipped the lock itself (Local-backslash-GlacierMutex)
         and brought back "Mini Ninjas is already running on your system.";
       - "every unnamespaced name is the game's" renamed CicLoadWinStaWinSta0 (text services) and
         DWM_DX_FULLSCREEN_TRANSITION_EVENT / DwmDxBltEvent_* (the desktop compositor), and no copy
         survived startup.
     The caller decides. The game's own synchronisation is asked for by code INSIDE ninja.exe;
     Windows' objects are asked for by user32/dwmapi/d3d9 on its behalf, so their return address
     sits in a system DLL. Anything carrying `Glacier` is ours wherever it is asked from. */
  var GAME_MOD = null;
  try { GAME_MOD = Process.enumerateModules()[0]; } catch (e) { }
  function askedByGame(ret) {
    try {
      if (!GAME_MOD || !ret) return false;
      var end = GAME_MOD.base.add(GAME_MOD.size);
      return ret.compare(GAME_MOD.base) >= 0 && ret.compare(end) < 0;
    } catch (e) { return false; }
  }
  function mineToRename(nm, ret) {
    if (!nm) return false;
    if (nm.indexOf('Glacier') >= 0) return true;
    return askedByGame(ret);
  }
  [['CreateMutexW', 3, 1], ['CreateMutexA', 3, 0], ['OpenMutexW', 2, 1], ['OpenMutexA', 2, 0],
   ['CreateEventW', 3, 1], ['CreateEventA', 3, 0], ['OpenEventW', 2, 1], ['OpenEventA', 2, 0],
   ['CreateSemaphoreW', 3, 1], ['CreateSemaphoreA', 3, 0]].forEach(function (spec) {
    var fn = spec[0], idx = spec[1], wide = spec[2];
    var p = null;
    try { p = Process.getModuleByName('kernel32.dll').findExportByName(fn); } catch (e) { }
    if (!p && Module.getGlobalExportByName) { try { p = Module.getGlobalExportByName(fn); } catch (e) { } }
    if (!p) return;
    var isOpen = fn.indexOf('Open') === 0;
    Interceptor.attach(p, {
      onEnter: function (a) {
        this.asked = null;
        try {
          var at = a[idx];
          if (at.isNull()) return;
          var nm = wide ? at.readUtf16String() : at.readUtf8String();
          if (!mineToRename(nm, this.returnAddress)) return;
          var mine = renamed(nm);
          if (!mine) return;
          var buf = wide ? Memory.allocUtf16String(mine) : Memory.allocUtf8String(mine);
          KEEP.push(buf);                  // the string must outlive the call
          a[idx] = buf;
          this.asked = nm;
          if (!SEEN[nm]) { SEEN[nm] = 1; send({ type: 'info', msg: 'renamed ' + nm }); }
        } catch (e) { }
      },
      // ⚠ The only way this rule can bite: if the game OPENS an unnamespaced object belonging to
      // some other program, our renamed name does not exist and the open comes back empty. Say so
      // -- once per name -- rather than leaving a silent null for somebody to chase later.
      onLeave: function (r) {
        try {
          if (!isOpen || !this.asked || !r.isNull()) return;
          var key = 'miss:' + this.asked;
          if (SEEN[key]) return;
          SEEN[key] = 1;
          send({ type: 'info', msg: 'renamed open MISSED ' + this.asked +
                 ' (nothing of ours by that name, so that object belongs to something else)' });
        } catch (e) { }
      }
    });
  });
  send({ type: 'info', msg: 'second instance: every unnamespaced kernel name is per-process' });
})();
"""


JS_FORCE_WINDOWED = r"""
(function () {
  /* WINDOWED IS A RULE WHEN SEVERAL COPIES RUN -- enforced on the DEVICE, not in a config file.

     main.ini's `Window` keyword is honoured when the game is launched by hand (measured: a
     1300x763 window with WS_CAPTION|WS_THICKFRAME), but through the worker it has repeatedly been
     ignored, leaving a 1920x1080 borderless window with a D3DProxyWindow beside it -- the
     signature of a FULLSCREEN D3D9 device. Two of those cannot share a display, so the second
     copy fails CreateDevice and shows a "Direct3D" message box, which is "only one of them
     works".

     D3DPRESENT_PARAMETERS, the struct CreateDevice and Reset are handed:
         +0x00 BackBufferWidth      +0x04 BackBufferHeight     +0x08 BackBufferFormat
         +0x0c BackBufferCount      +0x10 MultiSampleType      +0x14 MultiSampleQuality
         +0x18 SwapEffect           +0x1c hDeviceWindow        +0x20 Windowed
         +0x24 EnableAutoDepthStencil   +0x28 AutoDepthStencilFormat   +0x2c Flags
         +0x30 FullScreen_RefreshRateInHz                      +0x34 PresentationInterval

     Windowed is set, the refresh rate must be 0 for a windowed device, and a fullscreen-sized
     back buffer is brought down to the size the worker asked for so two windows fit on one
     screen. A request that is already windowed is left exactly as it is. */
  var FW_W = __FW_W__, FW_H = __FW_H__;
  var PP_W = 0x00, PP_H = 0x04, PP_WINDOWED = 0x20, PP_REFRESH = 0x30;
  var said = 0;
  function enforce(pp, where) {
    try {
      if (!pp || pp.isNull()) return;
      var wasWindowed = pp.add(PP_WINDOWED).readU32();
      var w = pp.add(PP_W).readU32(), h = pp.add(PP_H).readU32();
      if (wasWindowed) {
        if (!said) {
          said = 1;
          send({ type: 'info', msg: 'windowed: ' + where + ' already asked for a window (' +
                 w + 'x' + h + ')' });
        }
        return;
      }
      pp.add(PP_WINDOWED).writeU32(1);
      pp.add(PP_REFRESH).writeU32(0);          // a windowed device must not name a refresh rate
      if (FW_W > 0 && FW_H > 0 && (w === 0 || w > FW_W || h > FW_H)) {
        pp.add(PP_W).writeU32(FW_W);
        pp.add(PP_H).writeU32(FW_H);
      }
      send({ type: 'info', msg: 'windowed: ' + where + ' asked for FULLSCREEN ' + w + 'x' + h +
             ' -- forced to a window ' + pp.add(PP_W).readU32() + 'x' +
             pp.add(PP_H).readU32() + ' (several copies cannot share a screen)' });
    } catch (e) { }
  }
  function hookDevice(dev) {
    try {
      if (!dev || dev.isNull()) return;
      // IDirect3DDevice9: slot 16 is Reset(D3DPRESENT_PARAMETERS*), which is how a game goes
      // fullscreen AFTER creation -- enforce there too or the rule lasts only until the first
      // mode change.
      var reset = dev.readPointer().add(16 * 4).readPointer();
      Interceptor.attach(reset, { onEnter: function (a) { enforce(a[1], 'Reset'); } });
    } catch (e) { }
  }
  function hook() {
    var d9 = Process.findModuleByName('d3d9.dll');
    if (!d9) return false;
    var c9 = d9.findExportByName('Direct3DCreate9');
    if (!c9) return false;
    Interceptor.attach(c9, {
      onLeave: function (ret) {
        try {
          if (ret.isNull()) return;
          // IDirect3D9: slot 16 is CreateDevice(Adapter, DeviceType, hFocusWindow,
          // BehaviorFlags, pPresentationParameters, ppReturnedDeviceInterface)
          var cdev = ret.readPointer().add(16 * 4).readPointer();
          Interceptor.attach(cdev, {
            onEnter: function (a) { this.ppOut = a[6]; enforce(a[5], 'CreateDevice'); },
            onLeave: function () {
              // a[6] is ppReturnedDeviceInterface: the device exists by the time we are here, so
              // this is where its Reset can be hooked.
              try {
                if (this.ppOut && !this.ppOut.isNull()) hookDevice(this.ppOut.readPointer());
              } catch (e) { }
            }
          });
        } catch (e) { }
      }
    });
    return true;
  }
  if (!hook()) {
    var n = 0, t = setInterval(function () { if (hook() || ++n > 600) clearInterval(t); }, 50);
  }
  send({ type: 'info', msg: 'windowed: enforced on the device for every copy of this launch' });
})();
"""

JS_BACKGROUND_PLAY = r"""
(function () {
  /* KEEP PLAYING WITH NO FOCUS. Measured: the focused copy runs at ~98% of a core, the unfocused
     one drops to 0.4% -- the game stops dead when it is deactivated, which makes two windows
     useless for co-op. The decision is driven by the ordinary Windows messages, so they are
     neutralised as they come out of the pump: a deactivation becomes WM_NULL and the game never
     learns it lost focus. Nothing is injected into the window procedure and no state is faked, so
     a copy that IS focused behaves exactly as before. */
  var WM_NULL = 0x0000, WM_ACTIVATE = 0x0006, WM_KILLFOCUS = 0x0008,
      WM_ACTIVATEAPP = 0x001C, WM_NCACTIVATE = 0x0086,
      WM_ENTERSIZEMOVE = 0x0231, WM_EXITSIZEMOVE = 0x0232;
  /* DRAGGING THE WINDOW MUST SUSPEND THE LOCK. The author: "it works untill i try too move the window and
     it bugs back too how it was" -- while the title bar is held, the cursor IS the drag, so a lock
     re-asserted every 100 ms stops the cursor leaving the window and the window snaps back where it
     started. Windows brackets the whole move/size loop with these two messages, so the lock steps
     aside between them. */
  var dragging = false;
  function neutralise(msgPtr) {
    try {
      if (msgPtr.isNull()) return;
      var m = msgPtr.add(4).readU32();                 // MSG: hwnd, message, wParam, lParam, ...
      if (m !== WM_ACTIVATE && m !== WM_KILLFOCUS && m !== WM_ACTIVATEAPP && m !== WM_NCACTIVATE)
        return;
      var w = msgPtr.add(8).readU32();
      var leaving = (m === WM_KILLFOCUS) ||
                    (m === WM_ACTIVATE && (w & 0xffff) === 0) ||
                    (m === WM_ACTIVATEAPP && w === 0) ||
                    (m === WM_NCACTIVATE && w === 0);
      if (leaving) msgPtr.add(4).writeU32(WM_NULL);
    } catch (e) { }
  }
  ['PeekMessageW', 'PeekMessageA', 'GetMessageW', 'GetMessageA'].forEach(function (fn) {
    var p = null;
    try { p = Process.getModuleByName('user32.dll').findExportByName(fn); } catch (e) { }
    if (!p) return;
    Interceptor.attach(p, {
      onEnter: function (a) { this.msg = a[0]; },
      onLeave: function (r) { if (!r.isNull() || true) neutralise(this.msg); }
    });
  });
  /* ...and the POLLED answer. Neutralising the messages alone left one copy still stopping at
     0.3% of a core, so the loop also asks Windows who is in front. These three are answered with
     this process's own main window, so the game always believes it is the active one. Only this
     process is affected, and a focused copy sees exactly what it saw before. */
  var MINE = null;
  function myWindow() {
    if (MINE) return MINE;          // only a real handle is cached, so an early call can retry
    try {
      var found = null;
      var cb = new NativeCallback(function (hwnd, lp) {
        try {
          var pidBuf = Memory.alloc(4);
          GetWindowThreadProcessId(hwnd, pidBuf);
          if (pidBuf.readU32() === Process.id && IsWindowVisible(hwnd)) {
            var cls = Memory.alloc(128);
            GetClassNameW(hwnd, cls, 64);
            if (cls.readUtf16String() !== '#32770' && !found) found = hwnd;
          }
        } catch (e) { }
        return 1;
      }, 'int', ['pointer', 'pointer'], 'stdcall');
      EnumWindows(cb, ptr(0));
      MINE = found;
    } catch (e) { }
    return MINE;
  }
  var u32 = Process.getModuleByName('user32.dll');
  var EnumWindows = new NativeFunction(u32.findExportByName('EnumWindows'), 'int', ['pointer', 'pointer'], 'stdcall');
  var GetWindowThreadProcessId = new NativeFunction(u32.findExportByName('GetWindowThreadProcessId'), 'uint32', ['pointer', 'pointer'], 'stdcall');
  var IsWindowVisible = new NativeFunction(u32.findExportByName('IsWindowVisible'), 'int', ['pointer'], 'stdcall');
  var GetClassNameW = new NativeFunction(u32.findExportByName('GetClassNameW'), 'int', ['pointer', 'pointer', 'int'], 'stdcall');
  /* WHO IS REALLY IN FRONT. ninja.exe imports neither GetForegroundWindow nor GetActiveWindow nor
     GetFocus -- it learns about focus from its window messages alone -- so these are asked
     honestly, by us, to tell a copy that has the focus from one that does not. */
  var GetForegroundWindow = new NativeFunction(u32.findExportByName('GetForegroundWindow'),
                                               'pointer', [], 'stdcall');
  var GetCursorPos = new NativeFunction(u32.findExportByName('GetCursorPos'), 'int',
                                        ['pointer'], 'stdcall');
  function inFront() {
    try {
      var mine = myWindow();
      if (!mine) return true;                      // before our window exists, change nothing
      var fg = GetForegroundWindow();
      return !fg.isNull() && fg.equals(mine);
    } catch (e) { return true; }
  }

  /* THE DEACTIVATION ARRIVES BY SendMessage, NOT THROUGH THE PUMP. Neutralising the pump got both
     copies running with the focus on neither, and then clicking one stopped the other dead: a
     focus change is SENT straight to the window procedure, so it never passes PeekMessage. The
     window procedure is hooked and the same four deactivations are turned into WM_NULL there, which
     is the one place that catches both routes. */
  var procHooked = false;
  function hookWndProc() {
    if (procHooked) return;
    var w = myWindow();
    if (!w) return;
    try {
      var GetWindowLongA = new NativeFunction(u32.findExportByName('GetWindowLongA'), 'int32',
                                              ['pointer', 'int'], 'stdcall');
      var proc = ptr(GetWindowLongA(w, -4) >>> 0);   // GWL_WNDPROC
      if (proc.isNull()) return;
      // the class is registered with RegisterClassExA, so this is the real address and not an
      // opaque proc handle -- checked anyway, because attaching to a non-code address kills the copy
      var rng = Process.findRangeByAddress(proc);
      if (!rng || rng.protection.indexOf('x') < 0) {
        send({ type: 'info', msg: 'background play: window procedure not a code address, left alone' });
        procHooked = true;
        return;
      }
      Interceptor.attach(proc, {
        onEnter: function (a) {
          try {
            var m = a[1].toUInt32(), wp = a[2].toUInt32();
            if (m === WM_ENTERSIZEMOVE) dragging = true;
            else if (m === WM_EXITSIZEMOVE) dragging = false;
            var leaving = (m === WM_KILLFOCUS) ||
                          (m === WM_ACTIVATE && (wp & 0xffff) === 0) ||
                          (m === WM_ACTIVATEAPP && wp === 0) ||
                          (m === WM_NCACTIVATE && wp === 0);
            if (leaving) a[1] = ptr(WM_NULL);
          } catch (e) { }
        }
      });
      procHooked = true;
      send({ type: 'info', msg: 'background play: window procedure hooked, deactivation swallowed' });
    } catch (e) { }
  }

  /* THE CURSOR IS ONE OBJECT FOR THE WHOLE DESKTOP. With CaptureMouse the game clips the cursor
     into its own window and re-centres it every frame; two copies doing that fight over it, and
     whichever is NOT the one being played wins half the time -- the cursor gets trapped in the
     wrong window and both copies feel dead. A copy that is not in front is therefore stopped from
     clipping the cursor, from moving it, and from grabbing the focus back. Its call is SKIPPED, not
     rewritten: there is no harmless argument for ClipCursor -- a release or a desktop-sized
     rectangle would clear the clip the PLAYED copy just set. Interceptor.replaceFast hands back a
     pointer to the original, so the call can be dropped and still made when this copy is in front.
     ⚠ SetFocus is deliberately NOT gated: it is thread-local, so a background copy calling it
     takes nothing from the other, and forcing it to null left the window that was just clicked
     with no keyboard focus at all. */
  var KEEP_CB = [];
  function skipUnlessFront(fn, ret, argtypes, refused) {
    var p = u32.findExportByName(fn);
    if (!p) return null;
    var orig = {};
    try {
      if (typeof Interceptor.replaceFast !== 'function') throw new Error('no replaceFast');
      var impl = new NativeCallback(function (a, b) {
        try { if (!inFront()) return refused; } catch (e) { }
        return argtypes.length > 1 ? orig.f(a, b) : orig.f(a);
      }, ret, argtypes, 'stdcall');
      KEEP_CB.push(impl);
      orig.f = new NativeFunction(Interceptor.replaceFast(p, impl), ret, argtypes, 'stdcall');
      return orig;
    } catch (e) {
      Interceptor.attach(p, {           // older frida: only the arguments can be softened
        onEnter: function (a) { try { if (!inFront()) a[0] = ptr(0); } catch (e2) { } }
      });
      return null;
    }
  }
  var clip = skipUnlessFront('ClipCursor', 'int', ['pointer'], 1);
  skipUnlessFront('SetCursorPos', 'int', ['int', 'int'], 1);
  skipUnlessFront('SetForegroundWindow', 'int', ['pointer'], 0);

  /* ...AND LOCK THE CURSOR INTO THE COPY BEING PLAYED. The author: "my mouse doesent get locked in the
     window when i click innside of it, that should happen". There was nothing to gate in the first
     place: `main.ini` carries `Window` but NOT `CaptureMouse`, so the engine never clips the cursor
     at all in a window -- waiting for the game to ask would have waited forever. So the lock is
     ours: while this copy is the one in front, the cursor is held inside its own window,
     re-applied whenever the window moves or is resized.
     ⚠ Losing the focus must RELEASE it explicitly. Merely stopping the re-apply left the cursor
     trapped when the Windows key opened the shell (the author: "my mouse is still stuck when i click
     windows button") -- Windows does not reliably drop another process's clip for you. So the
     release is an actual ClipCursor(NULL) the moment this copy is no longer in front, made through
     the ORIGINAL pointer so our own gate cannot refuse it, and only when the clip in force is
     still OURS, so it can never tear away the other copy's lock.
     ⚠ And the state is read back from Windows every tick instead of remembered. The clip is ONE
     object for the whole desktop: the other copy's release clears the played copy's lock, and a
     latch that only re-applied "when the rectangle changes" then believed it was still locked and
     never restored it -- which is why the lock looked like it worked only every other time. */
  var GetClipCursor = new NativeFunction(u32.findExportByName('GetClipCursor'), 'int',
                                         ['pointer'], 'stdcall');
  var live = Memory.alloc(16);
  var GetWindowRect = new NativeFunction(u32.findExportByName('GetWindowRect'), 'int',
                                         ['pointer', 'pointer'], 'stdcall');
  var rect = Memory.alloc(16);
  // ⚠ no second Interceptor.attach on ClipCursor: attaching to an address replaceFast already
  // handles throws "wrong type", and that one line took the whole agent down with it.
  /* ⚠ The lock goes round the WHOLE WINDOW, frame included -- not the client area. Clipping to the
     client rectangle put the title bar OUTSIDE the lock: the cursor was shoved down out of the
     frame and the window chased it (the author: "window moves down when i hold it too"), and the title bar
     could not be grabbed in the first place, so the drag that is supposed to suspend the lock could
     never start. */
  function myWindowBox() {
    var w = myWindow();
    if (!w) return null;
    GetWindowRect(w, rect);
    var l = rect.readS32(), t = rect.add(4).readS32(),
        r = rect.add(8).readS32(), b = rect.add(12).readS32();
    return (r > l && b > t) ? [l, t, r, b] : null;
  }
  function clipNow() {
    GetClipCursor(live);
    return [live.readS32(), live.add(4).readS32(), live.add(8).readS32(), live.add(12).readS32()];
  }
  function sameRect(a, b) {
    for (var i = 0; i < 4; i++) if (Math.abs(a[i] - b[i]) > 2) return false;
    return true;
  }
  /* AND HIDE THE POINTER. The author: "now i can see the mouse while i selectet one window". The engine
     registers its window class (ZSystemClass000) with a real arrow cursor, so in a WINDOW the
     pointer is drawn over the client area -- fullscreen only ever hid it by being fullscreen. The
     class cursor is nulled while this copy is the one being played and put back when it is not, so
     the frame still has an arrow to grab and the other copy is untouched (a window class is
     per process). */
  var SetClassLongW = new NativeFunction(u32.findExportByName('SetClassLongW'), 'uint32',
                                         ['pointer', 'int', 'int32'], 'stdcall');
  var GetClassLongW = new NativeFunction(u32.findExportByName('GetClassLongW'), 'uint32',
                                         ['pointer', 'int'], 'stdcall');
  var GCL_HCURSOR = -12, arrow = 0;
  function holdPointer(w, front) {
    try {
      var cur = GetClassLongW(w, GCL_HCURSOR);
      if (cur) arrow = cur;                        // remember the real one, to give back
      // ⚠ read it back every tick instead of remembering that we hid it: the game calls SetCursor
      // itself and reinstates its arrow (the author: "after i select the window it starts displaying the
      // mouse again in the window"), so a one-shot null never stays nulled.
      if (front && cur) SetClassLongW(w, GCL_HCURSOR, 0);
      else if (!front && !cur && arrow) SetClassLongW(w, GCL_HCURSOR, arrow);
    } catch (e) { }
  }
  /* ...and the game's OWN call. ninja.exe imports SetCursor and LoadCursorA and puts its arrow back
     when the window is activated, which is what made the pointer return the moment a copy was
     selected. NULL is a legitimate argument to SetCursor -- it means "no cursor" -- so the call is
     simply rewritten while this copy is the one being played. */
  Interceptor.attach(u32.findExportByName('SetCursor'), {
    onEnter: function (a) { try { if (inFront() && !dragging) a[0] = ptr(0); } catch (e) { } }
  });
  function holdCursor() {
    try {
      if (!clip) return;
      var mine = myWindowBox();
      if (!mine) return;
      var now = clipNow();
      var front = inFront();
      holdPointer(myWindow(), front);
      if (!front || dragging) {
        if (sameRect(now, mine)) clip.f(ptr(0));     // not playing, or being dragged: let it go
        return;
      }
      if (!sameRect(now, mine)) {                    // re-assert, however it came to be cleared
        rect.writeS32(mine[0]); rect.add(4).writeS32(mine[1]);
        rect.add(8).writeS32(mine[2]); rect.add(12).writeS32(mine[3]);
        clip.f(rect);
      }
    } catch (e) { }
  }
  setInterval(holdCursor, 100);
  /* One ACTIVATION to get going. A copy that has never been focused sits at 0.6% of a core until
     it is clicked once; after that the hooks above keep it running forever. So the activation it is
     waiting for is posted to its own window as soon as that window exists -- then both copies run
     from the start, with the mouse on neither of them. */
  var PostMessageW = new NativeFunction(u32.findExportByName('PostMessageW'), 'int',
                                        ['pointer', 'uint32', 'pointer', 'pointer'], 'stdcall');
  var tries = 0;
  function kick() {
    tries++;
    var w = myWindow();
    if (!w) { if (tries < 60) setTimeout(kick, 1000); return; }
    hookWndProc();
    try {
      PostMessageW(w, 0x001C, ptr(1), ptr(0));     // WM_ACTIVATEAPP, being activated
      PostMessageW(w, 0x0006, ptr(1), ptr(0));     // WM_ACTIVATE, WA_ACTIVE
      PostMessageW(w, 0x0007, ptr(0), ptr(0));     // WM_SETFOCUS
      send({ type: 'info', msg: 'background play: activation posted to this copy' });
    } catch (e) { }
  }
  setTimeout(kick, 3000);

  /* DIRECTINPUT COOPERATIVE LEVEL. A device asked for with DISCL_FOREGROUND is unacquired by
     Windows the moment the window is not in front, and the game then waits on input it will never
     get -- which is the rest of why an unfocused copy sits at 1% of a core. Every device is asked
     for as BACKGROUND | NONEXCLUSIVE instead, which is what multiboxing tools do: the devices stay
     acquired with no focus, and neither copy takes the mouse away from the other.
     SetCooperativeLevel is slot 13 of IDirectInputDevice8. A COM method on x86 is __stdcall with
     `this` pushed as the FIRST STACK argument, so args[0] is the interface, args[1] the HWND and
     args[2] the flags -- writing args[1] overwrites the window handle and kills the copy. */
  try {
    var dinput = Process.findModuleByName('dinput8.dll');
    var create = dinput && dinput.findExportByName('DirectInput8Create');
    if (create) {
      var PS = Process.pointerSize;
      var hookedDev = {};
      Interceptor.attach(create, {
        onEnter: function (a) { this.ppv = a[3]; },
        onLeave: function () {
          try {
            var idi = this.ppv.readPointer();
            if (idi.isNull()) return;
            var cd = idi.readPointer().add(3 * PS).readPointer();   // IDirectInput8::CreateDevice
            if (hookedDev[cd.toString()]) return;
            hookedDev[cd.toString()] = 1;
            Interceptor.attach(cd, {
              onEnter: function (a) { this.out = a[2]; },
              onLeave: function () {
                try {
                  var dev = this.out.readPointer();
                  if (dev.isNull()) return;
                  var scl = dev.readPointer().add(13 * PS).readPointer();
                  if (hookedDev[scl.toString()]) return;
                  hookedDev[scl.toString()] = 1;
                  Interceptor.attach(scl, {
                    onEnter: function (a) {
                      try {
                        var f = a[2].toUInt32();
                        f = (f & ~0x4) | 0x8;        // FOREGROUND -> BACKGROUND
                        f = (f & ~0x1) | 0x2;        // EXCLUSIVE  -> NONEXCLUSIVE
                        a[2] = ptr(f);
                      } catch (e) { }
                    }
                  });
                  var gds = dev.readPointer().add(9 * PS).readPointer();
                  if (!hookedDev[gds.toString()]) {
                    hookedDev[gds.toString()] = 1;
                    Interceptor.attach(gds, {
                      onEnter: function (a) { this.n = a[1].toUInt32(); this.buf = a[2]; },
                      onLeave: function () {
                        try {
                          if (inFront() || this.buf.isNull() || !this.n || this.n > 4096) return;
                          var zeros = [];
                          for (var i = 0; i < this.n; i++) zeros.push(0);
                          this.buf.writeByteArray(zeros);
                        } catch (e) { }
                      }
                    });
                  }
                  var gdd = dev.readPointer().add(10 * PS).readPointer();
                  if (!hookedDev[gdd.toString()]) {
                    hookedDev[gdd.toString()] = 1;
                    Interceptor.attach(gdd, {
                      onEnter: function (a) { this.cnt = a[3]; },
                      onLeave: function () {
                        try { if (!inFront() && !this.cnt.isNull()) this.cnt.writeU32(0); } catch (e) { }
                      }
                    });
                  }
                  send({ type: 'info', msg: 'background play: input devices set to background' });
                } catch (e) { }
              }
            });
          } catch (e) { }
        }
      });
    }
  } catch (e) { }
  send({ type: 'info', msg: 'background play: deactivation ignored, cursor and input left to the focused copy' });
})();
"""


JS_MP = r"""
(function () {
  /* MULTIPLAYER, THE GAME SIDE. This copy reports where its own Hiro is and is told where everyone
     else is. The server owns nothing else yet: positions are the smallest thing that proves the
     whole chain (game -> server -> the other game), and the rest hangs off the same loop.

     The position is the one `spawn point` writes and reads, which is the only chain measured to be
     authoritative: player = *(*0x86382c + 0xa2c), and the world position lives at
     *(player + 0x1ac) + 0x2a8. (player+0x458 is the recomputed OUTPUT -- writing it does nothing,
     and reading it drifts.) The ZBaseGeom's own m_vPos is NOT it: for a skinned actor that stays
     [0,0,0], which is why a naive read looks like the player never moves. */
  var MP_GD = 0x86382c, MP_PLAYER_OFF = 0xa2c, MP_HOLDER = 0x1ac, MP_POS = 0x2a8;
  var mpOthers = {}, mpSent = 0, mpBad = 0, mpLast = null, mpLastAt = 0, mpSpeed = 0;
  var mpHeading = 0.0;            // radians, atan2(dx, dz) of our own movement
  /* How long this copy has had a readable position with no gap. The body paths wait on it:
     during a level load the loader is still building the heap the actor sweep walks, and
     the actors it finds are not fully wired -- which closed a copy as it loaded in. */
  var mpUpSince = 0, mpLostAt = 0;
  /* Long enough that the loader is finished, short enough that nobody watches a samurai turn
     into a ninja: at 10s the body was drawn as a samurai first ("the other player spawns as a
     samurai then changes into hiro after a while"). The sweep is frame-incremental now, so there
     is no reason to wait as long. */
  var MP_SETTLE_MS = 3000;
  function mpSettled() { return mpUpSince && Date.now() - mpUpSince > MP_SETTLE_MS; }

  function mpPlayer() {
    try {
      var gd = ptr(MP_GD).readPointer();
      if (gd.isNull()) return null;
      var pl = gd.add(MP_PLAYER_OFF).readPointer();
      return pl.isNull() ? null : pl;
    } catch (e) { return null; }
  }

  var mpWhy = 'not looked yet';
  function mpPos() {
    try {
      var gd = ptr(MP_GD).readPointer();
      if (gd.isNull()) { mpWhy = 'no game data yet (still in the menu?)'; return null; }
      var pl = gd.add(MP_PLAYER_OFF).readPointer();
      if (pl.isNull()) { mpWhy = 'no player yet (no level loaded)'; return null; }
      var holder = pl.add(MP_HOLDER).readPointer();
      if (holder.isNull()) { mpWhy = 'player+0x1ac is null'; return null; }
      var at = holder.add(MP_POS);
      var p = [at.readFloat(), at.add(4).readFloat(), at.add(8).readFloat()];
      for (var i = 0; i < 3; i++) {
        if (!isFinite(p[i]) || Math.abs(p[i]) > 1e7) {
          mpWhy = 'position reads as ' + p.join(',');
          return null;
        }
      }
      // before a level is up this reads as the origin; sending that would park everyone at 0,0,0
      if (p[0] === 0 && p[1] === 0 && p[2] === 0) { mpWhy = 'position is the origin'; return null; }
      mpWhy = '';
      return p;
    } catch (e) { mpWhy = 'read threw ' + e; return null; }
  }

  /* recv() is one-shot in frida, so each handler re-arms itself. */
  function mpOn(kind, fn) {
    function again() {
      recv(kind, function (msg, data) {
        try { fn(msg, data); } catch (e) { }
        again();
      });
    }
    again();
  }

  mpOn('mp_snap', function (msg) {
    var list = msg.players || [];
    var seen = {};
    for (var i = 0; i < list.length; i++) {
      var o = list[i];
      if (!o || o.pid === undefined) continue;
      seen[o.pid] = 1;
      var cur = mpOthers[o.pid] || (mpOthers[o.pid] = { pid: o.pid, name: o.name || '', body: 0 });
      if (o.prim) cur.prim = o.prim | 0;      // which ninja they are right now
      cur.p = o.p;
      cur.h = o.h;                             // radians: which way they are facing
      /* ⚠ KEEP IT, WITH THE TIME IT ARRIVED. A snapshot is a position at an instant and instants
         arrive every 50ms, while the game draws every 7ms -- so the clone has to be placed
         BETWEEN them or it steps. Arrival time, not a stamp from the sender: the two machines
         have no common clock, and what is being smoothed over is the gap between arrivals here.
         A REPEAT IS NOT A SAMPLE: a standing player's snapshots are identical, and storing them
         would tell the interpolator they moved during that interval. */
      var hh = mpHist[o.pid] || (mpHist[o.pid] = []);
      var lastH = hh.length ? hh[hh.length - 1] : null;
      if (lastH && lastH.p && o.p && lastH.p[0] === o.p[0] && lastH.p[1] === o.p[1] &&
          lastH.p[2] === o.p[2] && lastH.h === o.h) {
        lastH.t = Date.now();
      } else {
        hh.push({ t: Date.now(), p: o.p, pe: o.pe || null, h: o.h });
        while (hh.length > MP_HIST) hh.shift();
      }
      if (typeof o.speed === 'number' && isFinite(o.speed)) cur.speed = o.speed;
      cur.name = o.name || cur.name;
      /* ⚠ EVERY ANIMATION FIELD, BY NAME IN ONE LIST. Each of these was added one at a time this
         session and each had to be threaded through three places; a forgotten one shows up as a
         feature that silently does not work, which cost hours. A list cannot be half-edited.
            clip/frame        the clip they are in and how far through it
            seg/seg_seq       an attack segment, and a counter so a repeat is a new event
            clip_key/seg_key  the portable id: a hash of the clip's own frames+fps+dataOff
            cf/cr/co          those same numbers raw, so a clip can be matched by length
            sf/sr/so          the segment's
            ci/si/ak          the clip's index in the directory, as a distance from an anchor clip
            pe                their RENDER ENTRY position: a jump lives there, not in the navmesh one
            wb                which bone their sword is on (31 hand, 34 back)
            vid               their variant -- the hat is variant 2 */
      var MP_ANIM_FIELDS = ['clip', 'frame', 'seg', 'seg_seq', 'clip_key', 'seg_key',
                            'cf', 'cr', 'co', 'sf', 'sr', 'so', 'ci', 'si', 'ak',
                            'wb', 'vid'];
      for (var fi = 0; fi < MP_ANIM_FIELDS.length; fi++) {
        var fn = MP_ANIM_FIELDS[fi];
        if (typeof o[fn] === 'number') cur[fn] = o[fn];
      }
      if (o.pe && o.pe.length === 3) cur.pe = o.pe;
    }
    for (var pid in mpOthers) {            // whoever is no longer in the snapshot has left
      if (!seen[pid]) {
        delete mpOthers[pid];
        delete mpHist[pid];          // and their interpolation samples, or a re-join reads them
      }
    }
  });

  /* THE PEERS, FOR THE CONSOLE'S CLONE. JS_MP and dev_console.js are concatenated into ONE frida
     script, so globalThis is shared -- which is how JS_MP already reaches __mpActors and __mpBeam.
     The console's `p2` clone is a far better body than a borrowed level actor (its own ninja model,
     that ninja's animations, its own weapons), so it needs to see where a peer is and what they
     are doing: everything the snapshot carried, handed over as plain records. */
  /* ---- WHERE THE OTHER PLAYER WAS, A MOMENT AGO ----------------------------------------
     The clone is drawn at (now - delay) rather than at the newest point, between the two samples
     that bracket that moment. That is what makes the movement smooth AND faithful: no trailing
     error while they run, no rounded corners, and a delay that is a number we chose. */
  var mpHist = {};                   // pid -> [{ t, p, pe, h }], oldest first
  var MP_HIST = 24;                  // ~1.2s at 20/s: more than any sane delay needs
  globalThis.__mpPeerHist = mpHist;

  globalThis.__mpPeerPosAt = function (pid, delayMs) {
    var h = mpHist[pid];
    if (!h || h.length < 2) return null;         // nothing to interpolate between
    var want = Date.now() - delayMs;
    if (want <= h[0].t) return null;             // older than anything kept: do not guess
    var a = null, b = null;
    for (var i = h.length - 1; i >= 0; i--) {
      if (h[i].t <= want) { a = h[i]; b = h[i + 1] || null; break; }
    }
    if (!a) return null;
    if (!b) return { p: a.p, pe: a.pe, h: a.h, exact: true };
    var span = b.t - a.t;
    var f = span > 0 ? (want - a.t) / span : 0;
    if (f < 0) f = 0; else if (f > 1) f = 1;
    function mix(u, v) {
      if (!u || !v || u.length !== 3 || v.length !== 3) return v || u || null;
      /* ⚠ A TELEPORT IS NOT MOTION. Two samples far apart are a level load, a respawn or a
         `spawn point`, and sliding across the level between them looks worse than stepping. */
      var d = Math.abs(v[0] - u[0]) + Math.abs(v[1] - u[1]) + Math.abs(v[2] - u[2]);
      if (d > 600) return v;
      return [u[0] + (v[0] - u[0]) * f, u[1] + (v[1] - u[1]) * f, u[2] + (v[2] - u[2]) * f];
    }
    /* the facing takes the SHORT way round: lerping 3.1 to -3.1 the long way spins the body */
    var hOut = b.h;
    if (typeof a.h === 'number' && typeof b.h === 'number') {
      var dh = b.h - a.h;
      while (dh > Math.PI) dh -= 2 * Math.PI;
      while (dh < -Math.PI) dh += 2 * Math.PI;
      hOut = a.h + dh * f;
    }
    return { p: mix(a.p, b.p), pe: mix(a.pe, b.pe), h: hOut, exact: false };
  };

  globalThis.__mpPeerList = function () {
    var out = [];
    for (var k in mpOthers) {
      var o = mpOthers[k];
      if (!o) continue;
      var row = { pid: o.pid, name: o.name || '', p: o.p, h: o.h,
                  prim: o.prim | 0, speed: o.speed || 0, pe: o.pe || null };
      var names = ['clip', 'frame', 'seg', 'seg_seq', 'clip_key', 'seg_key',
                   'cf', 'cr', 'co', 'sf', 'sr', 'so', 'ci', 'si', 'ak', 'wb', 'vid'];
      for (var i = 0; i < names.length; i++) {
        row[names[i]] = (o[names[i]] === undefined) ? 0 : o[names[i]];
      }
      if (o.ci === undefined) row.ci = -32768;
      if (o.si === undefined) row.si = -32768;
      out.push(row);
    }
    return out;
  };

  /* A BODY FOR EVERY OTHER PLAYER. One clone per player, made the first time we hear about them and
     moved every tick afterwards. The clone is the console's proven spawn (see __mpSpawnBody): the
     one path measured to put a visible, placeable object into a loaded level at runtime.
     Spawning happens on THIS timer, which is frida's own thread -- the clone trips debug INT3s that
     would kill the game on its render thread. */
  /* THE LIST THE CONSOLE SHOWS. The worker finds the servers (it has sockets and the registry
     folder) and posts them here; `servers` and `join N` in the console read this and answer with a
     pick. On globalThis so the console's command table can reach it. */
  globalThis.__mpServers = [];
  mpOn('mp_servers', function (msg) {
    globalThis.__mpServers = msg.servers || [];
    // the console redraws its list in place if it is showing one, so the level and the player
    // count move while you are reading them instead of being a snapshot
    try {
      if (typeof globalThis.__mpServersChanged === 'function') globalThis.__mpServersChanged();
    } catch (e) { }
  });
  /* The console calls this when the Servers list is opened, so the worker asks every session for
     its level again right then. The menu entry's level is baked in when the page is written. */
  globalThis.__mpRefresh = function () {
    try { send({ type: 'mp_refresh' }); return true; } catch (e) { return false; }
  };
  globalThis.__mpJoinId = function (id, level) {
    // The id is all the worker needs: it reads the registry, so it can find the session even when
    // this copy has no list (started with --mp rather than --mp-browse) or the session appeared
    // after the last refresh. `level` says we are ALREADY loading that level ourselves, so the
    // worker does not ask for it a second time.
    send({ type: 'mp_join', id: String(id), loading: level ? String(level) : '' });
    return true;
  };
  globalThis.__mpJoin = function (n) {
    var list = globalThis.__mpServers || [];
    var sv = list[(n | 0) - 1];
    if (!sv) return null;
    send({ type: 'mp_join', host: sv.host, port: sv.port, id: sv.id });
    return sv;
  };

  /* BODIES ARE PROPS THE LEVEL ALREADY HAS. The editor placed one per player slot and the level
     carries their prim ids; the console catches each prim's geom as the level builds. So a body is
     never created at runtime -- it is assigned to a player and moved, which is three float writes.
     Nothing is cloned and nothing is searched for, which is what used to starve a copy (the donor
     scan sweeps up to 384 MB on this thread) and leave the other one frozen. */
  var mpBodyPrims = [], mpClonePrim = 0, mpSpawning = false, mpNextTry = 0;
  mpOn('mp_bodies', function (msg) {
    mpBodyPrims = (msg.prims || []).map(function (p) { return p | 0; }).filter(function (p) { return p; });
    mpClonePrim = msg.clone_prim | 0;
    for (var pid in mpOthers) { mpOthers[pid].prim = 0; mpOthers[pid].clone = 0; }
    try {
      if (typeof globalThis.__mpWantPrims === 'function') globalThis.__mpWantPrims(mpBodyPrims);
    } catch (e) { }
    send({ type: 'info', msg: 'multiplayer: ' + mpBodyPrims.length +
           ' body prop(s) to move: ' + mpBodyPrims.join(', ') });
  });

  function mpSomewhere(p) {   // a reported position, as opposed to "has not told us yet"
    return !!p && !(p[0] === 0 && p[1] === 0 && p[2] === 0);
  }

  /* One body per player -- a (prim, slot) pair, because several props can draw the same prim and
     each of those geoms is a separate body. A player keeps its pair for the session. */
  function mpAssign() {
    var taken = {};
    for (var pid in mpOthers) {
      var o0 = mpOthers[pid];
      if (o0.prim) taken[o0.prim + ':' + (o0.slot | 0)] = 1;
    }
    for (var pid2 in mpOthers) {
      if (mpOthers[pid2].prim) continue;
      var got = false;
      for (var i = 0; i < mpBodyPrims.length && !got; i++) {
        var prim = mpBodyPrims[i];
        var n = (typeof globalThis.__mpGeomCount === 'function')
          ? globalThis.__mpGeomCount(prim) : 1;
        for (var sl = 0; sl < Math.max(1, n); sl++) {
          if (taken[prim + ':' + sl]) continue;
          mpOthers[pid2].prim = prim;
          mpOthers[pid2].slot = sl;
          taken[prim + ':' + sl] = 1;
          got = true;
          send({ type: 'info', msg: 'multiplayer: player ' + pid2 + ' gets body prim ' + prim +
                 ' #' + (sl + 1) + ' (of ' + Math.max(1, n) + ')' });
          break;
        }
      }
    }
  }

  /* ONE CLONE PER PLAYER, wearing the level's own body mesh. The donor comes from the load (free),
     so this costs a DuplicateInit and nothing else; it runs on frida's thread, where the clone
     path's debug INT3s are catchable rather than fatal. */
  function mpMakeClones() {
    if (!mpClonePrim || typeof globalThis.__mpSpawnBody !== 'function') return;
    if (mpSpawning || Date.now() < mpNextTry) return;
    if (!mpLast || !mpSettled()) return;       // no position yet, or the level is still
                                              // settling, = no body work
    for (var pid in mpOthers) {
      var o = mpOthers[pid];
      if (o.clone || o.gaveup || !mpSomewhere(o.p)) continue;
      mpSpawning = true;
      mpNextTry = Date.now() + 2000;
      try {
        /* PRIM 0 = the donor's own mesh. Repointing PrimId at the level's body mesh gave the
           clone a description chunk it does not own, and the frame that drew it took the process
           down -- instantly when the body spawned in view, seconds later when it did not. The
           donor's look is the one that is proven to render. */
        var bg = globalThis.__mpSpawnBody(o.p, 0);
        if (bg) {
          o.clone = bg;
          send({ type: 'info', msg: 'multiplayer: body for player ' + pid +
                 ' is a clone of the donor prop at ' +
                 o.p.map(function (v) { return Math.round(v); }).join(',') });
        } else {
          o.tries = (o.tries || 0) + 1;
          if (o.tries >= 5) {
            o.gaveup = true;
            send({ type: 'info', msg: 'multiplayer: could not make a body for player ' + pid +
                   ' after ' + o.tries + ' tries' });
          }
        }
      } catch (e) {
        o.tries = (o.tries || 0) + 1;
        if (o.tries >= 5) {
          o.gaveup = true;
          send({ type: 'info', msg: 'multiplayer: body clone keeps failing: ' + e });
        }
      }
      mpSpawning = false;
      break;                                  // one per pass; the clone path is not reentrant
    }
  }

  /* A SAMURAI PER PLAYER. The actor list is asked for once (the console caches it), each remote
     player keeps one for the session, and its position is re-asserted every tick -- which is also
     what keeps the AI from walking it home. */
  var mpActorsAsked = 0, mpActorChecked = 0;
  var mpActorList = [];
  /* A body waits out of sight until the player it stands for is actually in the session.
     ⚠ HOW, exactly, matters -- two mechanisms lost the body for good before this one worked:
       * ZGEOM::Activate(false) clears the geom's draw entry and Activate(true) never restores it;
       * beaming it 4000 units down put it OUTSIDE the room's octree bounds, where a geom leaves the
         visible set but still casts -- "on both i can see a shadow moving around where the other
         player is", with the samurai drawn on one screen only, for the rest of the session.
     400 units down is buried in the terrain and still inside the room, and that works: both bodies
     draw, and neither stands at the spawn. Anything that takes a body OUT of the scene is one-way;
     hide it somewhere you cannot see instead. */
  var mpDressed = {};
  var mpCalmWarned = 0;
  var mpDressedAt = {}, mpCalmed = {}, mpCalmedAt = {};
  var mpPeaceful = {};             // bodies whose script must be left alone
  var mpClaimed = {};              // bodies we took, so we know which to put away
  var mpWarm = {};                 // bodies already warmed up during the load
  var mpMissLogged = 0;
  /* No delay for the no-AI test: the whole point is that it never gets to act. 500ms is
     only so the actor finishes being built before its script is switched off. */
  var MP_CALM_AFTER = 500;
  /* The level is dressed in the file now (Tools/mp_body_dress.py). Runtime dressing stays for
     a level that has not been, but it is no longer done to every body on sight. */
  var MP_DRESS_AT_RUNTIME = false;

  var MP_BODY_PRIM = 4779;   // Hiro's body mesh; 0x5c4a90 gives the prim for any character
  var mpShown = {}, mpHome = {}, mpParkAt = {};
  /* PARK IT SIDEWAYS, not underground. 400 units down is hidden from a level away but plainly
     visible through the terrain when you are standing on it ("samurai has been under the ground
     the entire time"), and 4000 down left the room's bounds entirely, which cost the body its
     render for the rest of the session. Sideways keeps it inside the room, out of sight at the
     edge of the plate, and still drawn -- the plate is 5000 across, so 1800 from the middle is far
     from where anyone spawns. */
  var MP_PARK_DROP = 0, MP_PARK_SIDE = 1800;
  function mpShowBody(zg, on) {
    if (!zg || mpShown[zg] === on) return;
    mpShown[zg] = on;
    if (!on) {
      /* ⚠ REMEMBER where the level put it, but do NOT park it here. Hiding used to park the body
         1800 sideways in the same breath, and since a park is instant that made every hide/show
         pair a 2500-unit jump out and a dash back -- in the log the two lines share a millisecond:
            body 0x3846aac4 is out of sight
            body 0x3846aac4 has a player
         which is "still teleporting". Parking is the spare loop's job, on its own 2s clock, by
         which time a body that was only hidden on its way to being claimed is long gone. */
      var at = null;
      try { at = globalThis.__mpActorPos ? globalThis.__mpActorPos(zg) : null; } catch (e) { }
      if (at && at[1] > -100000 && !mpHome[zg]) mpHome[zg] = at;
    }
    send({ type: 'info', msg: 'multiplayer: LEGACY body ' + zg +
                              (on ? ' has a player' : ' is out of sight') });
  }

  /* Why the actor path declined, for the status line. ⚠ This declaration lived just above
     mpActorBodies and a later edit to the block above it took the line with it -- the
     resulting ReferenceError fired every tick, killed the status interval, and so the
     worker never learned the copy was in the level and reloaded it every 25 seconds. */
  var mpActorWhy = 'not tried yet';
  function mpActorBodies() {
    if (typeof globalThis.__mpActors !== 'function') { mpActorWhy = 'no __mpActors'; return false; }
    if (!mpLast) { mpActorWhy = 'no position of my own'; return false; }
    if (!mpSettled()) { mpActorWhy = 'level still settling'; return false; }
    var need = 0;
    for (var pid in mpOthers) { if (mpSomewhere(mpOthers[pid].p)) need++; }
    /* ⚠ DO NOT WAIT FOR A SECOND PLAYER. Returning here when nobody else was in the session is
       what made BOTH of her problems at once:

         * "the game starts lagging for both when the second player joins" -- the 384MB sweep had
           not run yet, so joining is what kicked it off, right when both copies are busy;
         * "the samurai spawns in for the first player and second one at the start" -- a body is
           hidden by this function, so until it ran the level's placed enemy just stood there.

       The sweep is frame-incremental and the level has settled by now, so it costs nothing to do
       it while alone and have the bodies found, dressed, calmed and hidden BEFORE anyone joins. */
    var list = [];
    /* AND ONLY RE-SWEEP WHEN A BODY IS ACTUALLY MISSING. This asked again every 5 seconds for as
       long as the level had fewer actors than requested -- which is always, since it asks for more
       than it needs -- so a 384MB walk ran every 5 seconds for the whole session. That is a
       recurring stutter nothing ever needed: with a body for every player, there is nothing to
       look for. */
    var free = 0;
    for (var fi = 0; fi < mpActorList.length; fi++) {
      var busy = false;
      for (var fp in mpOthers) { if (mpOthers[fp].actor === mpActorList[fi]) busy = true; }
      if (!busy) free++;
    }
    var short = 0;
    for (var sp in mpOthers) { if (mpSomewhere(mpOthers[sp].p) && !mpOthers[sp].actor) short++; }
    var wantSweep = (!mpActorList.length) || (short > free);
    if (wantSweep && Date.now() - mpActorsAsked > 5000) {
      mpActorsAsked = Date.now();
      // what is needed, not two spare: a level carries one body per remote player and asking
      // for more than it has used to re-sweep 384 MB on every call
      try { list = globalThis.__mpActors(need) || []; } catch (e) { list = ['!' + e]; }
      if (list.length && String(list[0]).charAt(0) === '!') {
        mpActorWhy = 'the sweep threw: ' + list[0].slice(1);
        list = [];
      }
      if (list.length) mpActorList = list;
      mpActorWhy = 'asked for ' + (need + 2) + ', got ' + list.length;
    }
    /* DRESS THEM EARLY. A PrimId written after the geom is live does not rebind the mesh (the prop
       work says so: "written after the clone is already live it needs a device reset to show"), and
       dressing only on CLAIM meant the body had usually been drawn as a samurai already -- which is
       why "the samurai was just showing up as a default samurai". Every candidate is dressed as
       soon as the sweep hands it over, while it is still parked out of sight. */
    /* WARM THE BODY UP WHILE THE LEVEL LOADS, long before anyone joins. The body is the actor
       the level dressed with the player mesh, and it is there from the first frame -- so the
       script lookup, the clip resolution and the HUD stubs all happen now rather than in the
       middle of someone's join. */
    if (typeof globalThis.__mpPrewarm === 'function' &&
        typeof globalThis.__mpActorPrim === 'function') {
      for (var wi = 0; wi < mpActorList.length; wi++) {
        var wc = mpActorList[wi];
        if (mpWarm[wc]) continue;
        var wp = 0;
        try { wp = globalThis.__mpActorPrim(wc); } catch (e) { wp = 0; }
        if (wp !== MP_BODY_PRIM) continue;
        mpWarm[wc] = 1;
        try { globalThis.__mpPrewarm(wc); } catch (e) { }
      }
    }
    for (var ad = 0; ad < mpActorList.length; ad++) {
      var cand = mpActorList[ad];
      if (mpDressed[cand]) continue;
      mpDressed[cand] = 1;
      mpDressedAt[cand] = Date.now();
      /* ⚠ NO HIDE/SHOW CYCLE, AND NO RUNTIME DRESSING. The level now authors the body as Hiro
         with ninja animations (Tools/mp_body_dress.py), so there is nothing to dress and nothing
         to hide it for -- and taking it out of the world and putting it back is the prime suspect
         for "when turned into the other player its model disapears": Activate(false) unlinks a
         geom, and Activate(true) evidently does not put everything back. A body we are going to
         use is never switched off now.
         The PrimId write stays available for a level that has NOT been dressed in the file -- it
         is just no longer done to every candidate on sight. */
      if (MP_DRESS_AT_RUNTIME) {
        try { globalThis.__mpDressBody(cand, MP_BODY_PRIM); } catch (e) { }
      }
    }
    /* AND TAKE ITS AI AWAY -- but NOT in the same breath as dressing it.

       A body is a placed enemy, so until this is done it hunts the player and swings at him with
       his own animations ("the samurai is still attacking me"). CPPScript::ZSoldier::m_bDisabled
       (+0x44) switches the whole script off, which is the switch; tuning
       closecombat.fAttackInterval only lengthens the wait between swings.

       ⚠ Doing it at dress time left "can only see a players shadown not the model". The suspicion
       is that the script is what keeps the character posed, so switching it off before it ever ran
       collapses the skeleton -- nothing to draw, but still a shadow. So it waits MP_CALM_AFTER,
       which lets the body stand up first, and `bodyanim calm off` in the console turns it off
       live, which settles the question by looking rather than by arguing. */
    for (var cd = 0; cd < mpActorList.length; cd++) {
      var cn = mpActorList[cd];
      if (globalThis.__mpCalmWanted === 0) continue;
      if (mpPeaceful[cn]) continue;          // a villager needs no calming, and breaks if calmed
      if (Date.now() - (mpDressedAt[cn] || 0) < MP_CALM_AFTER) continue;
      /* RE-APPLIED, NOT WRITTEN ONCE. The log proved a single write is undone: the modifier block
         read back as pointer-looking bytes within a frame, because the script refreshes it from
         its specs. So it goes on every second, and only the FIRST one is logged. */
      if (Date.now() - (mpCalmedAt[cn] || 0) < 1000) continue;
      mpCalmedAt[cn] = Date.now();
      var firstTime = !mpCalmed[cn];
      mpCalmed[cn] = 1;
      try {
        /* HARD, and then POSED BY US.

           m_bCanAttack=0 is written and logged and it STILL attacks and still plays its own
           animations, so that flag is not the lever in this build (the prototype is an earlier
           build; the vtable ORDER carries over, a bool's offset need not). The one switch proven
           to stop both is m_bDisabled -- and its price is the pose: a script that never runs
           leaves nothing to draw but a shadow.

           So: take the script away AND drive the animation ourselves. The body's own clips are
           reachable by index (GetAnimHeader, slot 384) and startable (ActivateAnimSegment, slot
           100), both on the body's own vtable, so a calmed body gets a looping clip of its own and
           is posed by that instead of by its AI. That is also the groundwork for playing whatever
           clip the remote player reports. */
        /* NO AI AT ALL -- the author's call, and the right experiment: "should we just do a test where
           we get the other player too not have any ai? instead of focusing on both jitter and
           removing ai". One variable.

           m_bDisabled = 1 is the only switch proven to stop the attacking AND the AI's own
           animations. It was dropped earlier because the body became a shadow -- but that was
           almost certainly the engine CULLING a body standing half a level away ("other player
           shows up when they try too hit you"), not a lost pose, and the culling is held off every
           frame now. So the two changes are tested together on purpose: without the anti-cull this
           test cannot even be seen.
           What it costs: a script-less body cannot walk or animate itself. Expect a sliding,
           silent Hiro. Animation then has to come from us, which is the bone-palette path. */
        var calm = globalThis.__mpCalmBody ? globalThis.__mpCalmBody(cn, true, true) : null;
        /* AND GIVE IT SOMETHING TO BE. With no script there is nothing choosing an animation, so
           the body freezes mid-stance -- "other player is just in a block pose". The body's own
           clip set is reachable by index (GetAnimHeader, slot 384) and startable
           (ActivateAnimSegment, slot 100), and the level now authors that set as the NINJA one, so
           the clips available here are ninja clips. The first real clip is looped as a baseline
           and logged, so which index is idle/walk/run can be read out of the log rather than
           guessed at. */
        /* STOP WHAT IT WAS PLAYING FIRST. "also still has too stop its animations from playing":
           taking the AI away stops it CHOOSING new animations, but whatever was already running
           keeps going, and the idle loop is separate again. ZFFActor::StopAllAnims (slot 96) and
           SetDisableIdleAnimation (slot 358) end both, and only then is our own clip started --
           so every frame it shows is one we picked. */
        try { globalThis.__mpBodyAnim(cn, 'still'); } catch (e) { }
        try { globalThis.__mpBodyAnim(cn, 'pose', 0, true); } catch (e) { }
        if (calm && firstTime) {
          send({ type: 'info', msg: 'multiplayer: body ' + cn + ' calmed (script ' + calm.script +
                 ', m_bCanAttack=' + calm.canAttack + ' m_bInvulnerable=' + calm.invulnerable +
                 ' m_bDisabled=' + calm.disabled + ' baseState=' + calm.baseState +
                 ' squad=0x' + (calm.squad || 0).toString(16) + ')' });
          // the unnamed flag block, so the "stop chasing" bit can be found from the log
          send({ type: 'info', msg: 'multiplayer: body ' + cn + ' m_Modifiers 0x8c..0xcc: ' +
                 calm.mods });
        } else if (!calm && !mpCalmWarned) {
          mpCalmWarned = 1;
          send({ type: 'info', msg: 'multiplayer: no soldier script found behind the body -- it '
                 + 'may still have its AI' });
        }
      } catch (e) { }
    }
    if (!mpActorList.length) {
      if (mpActorWhy.indexOf('asked') !== 0) mpActorWhy = 'no actors in the list';
      return false;
    }
    /* A body can also die on its own (killed, or its squad rebuilt it). Re-check what each
       player is wearing, twice a second at most, and let a dead one be replaced. */
    if (Date.now() - mpActorChecked > 2000) {
      mpActorChecked = Date.now();
      for (var pc in mpOthers) {
        var oc = mpOthers[pc];
        if (!oc.actor) continue;
        var ok = true;
        try {
          ok = globalThis.__mpActorOk ? !!globalThis.__mpActorOk(oc.actor) : true;
        } catch (e) { ok = false; }
        if (!ok) {
          send({ type: 'info', msg: 'multiplayer: the body for player ' + pc +
                 ' is gone -- taking another' });
          oc.actor = 0;
          // Tell the console to forget its sweep ONCE -- a dead body is the only thing a fresh
          // scan can clear up -- and let the ordinary 5 s throttle ask for the new list.
          try { if (globalThis.__mpForgetActors) globalThis.__mpForgetActors(); } catch (e) { }
          mpActorList = [];
        }
      }
    }
    var taken = {};
    for (var p2 in mpOthers) { if (mpOthers[p2].actor) taken[mpOthers[p2].actor] = 1; }
    for (var p3 in mpOthers) {
      var o = mpOthers[p3];
      if (!mpSomewhere(o.p)) continue;
      if (!o.actor) {
        /* OUR OWN BODY FIRST. The console can build a real ZFFActor from the engine's own factory
           -- no AI wrapper, so no squad, no leash, no soldier culling and nothing standing in the
           level before anyone joins. Only if that is unavailable do we fall back to borrowing one
           of the level's enemies. */
        if (globalThis.__mpTakeBody) {
          var mine = globalThis.__mpTakeBody();
          if (mine) {
            o.actor = mine;
            taken[mine] = 1;
            mpActorWhy = 'built our own body';
            send({ type: 'info', msg: 'multiplayer: player ' + p3 + ' got a body WE built: ' +
                   mine });
          } else if (globalThis.__mpNewBody && !o.askedBody) {
            o.askedBody = 1;
            globalThis.__mpNewBody(o.p, MP_BODY_PRIM);
            mpActorWhy = 'asked for a body of our own';
          }
        }
      }
      /* A VILLAGER BEFORE A SAMURAI.

         the author's own level carries AI!Allies!Npc_Villagers (Villager_01/03/04/05, active), and the
         portal monk showed what "spawning" really is here: it holds m_aPoolSoldiers, a vector of
         ZFFActor* the engine ALREADY made, and brings one in. That is why a body the engine built
         has a draw entry and the one built from the factory never did -- so the body has to be one
         of the engine's, and then the only question is WHICH.

         A villager is the right one: a character (so the engine poses and animates it, and keeps
         it visible), no combat AI, and on the allies side -- which is also what would let enemies
         target it. Its script is left RUNNING, because a disabled soldier script is what left a
         body frozen and stale. */
      /* THE BODY IS THE ACTOR WEARING THE PLAYER MESH.
         The level dresses exactly one tengu as Hiro (PrimId 4779); every other tengu, villager and
         animal keeps its own mesh and is left completely alone. So a remote player claims the
         actor whose PrimId is the player one -- which is also why real tengus can still live in
         the level, which is what the author asked for. */
      if (!o.actor && typeof globalThis.__mpActorPrim === 'function') {
        for (var mi2 = 0; mi2 < mpActorList.length; mi2++) {
          var cm = mpActorList[mi2];
          if (taken[cm]) continue;
          var pm = 0;
          try { pm = globalThis.__mpActorPrim(cm); } catch (e) { pm = 0; }
          if (pm === MP_BODY_PRIM) {
            o.actor = cm;
            taken[cm] = 1;
            mpClaimed[cm] = 1;
            mpPeaceful[cm] = 1;              // a dressed tengu needs no calming
            mpActorWhy = 'took the actor wearing prim ' + MP_BODY_PRIM;
            send({ type: 'info', msg: 'multiplayer: player ' + p3 + ' is the body wearing prim ' +
                   MP_BODY_PRIM + ' at ' + cm });
            break;
          }
        }
      }
      if (!o.actor && typeof globalThis.__mpActorKind === 'function') {
        for (var vi = 0; vi < mpActorList.length; vi++) {
          var cand2 = mpActorList[vi];
          if (taken[cand2]) continue;
          var kind = null;
          try { kind = globalThis.__mpActorKind(cand2); } catch (e) { kind = null; }
          if (kind && /villager|animal/i.test(kind)) {
            o.actor = cand2;
            o.kind = kind;
            taken[cand2] = 1;
            mpClaimed[cand2] = 1;              // ours now: put it away when its player leaves
            mpPeaceful[cand2] = 1;            // do NOT take its script away
            mpActorWhy = 'took a ' + kind;
            send({ type: 'info', msg: 'multiplayer: player ' + p3 + ' is a ' + kind + ' at ' +
                   cand2 + ' -- no combat AI, script left running' });
            break;
          }
        }
      }
      if (!o.actor) {
        for (var i = 0; i < mpActorList.length; i++) {
          if (!taken[mpActorList[i]]) {
            o.actor = mpActorList[i];
            taken[o.actor] = 1;
            mpClaimed[o.actor] = 1;            // the fallback path claims too
            mpActorWhy = 'assigned';
            /* DRESS IT. A body is a samurai actor, and the character it LOOKS like is a prim id:
               4779 is Hiro. Without this the remote player shows up as a plain samurai, which is
               what she saw. Per-player characters are this same write with their own prim. */
            try { globalThis.__mpDressBody(o.actor, MP_BODY_PRIM); } catch (e) { }
            send({ type: 'info', msg: 'multiplayer: player ' + p3 + ' is the body at ' +
                   o.actor + ', wearing prim ' + MP_BODY_PRIM });
            break;
          }
        }
      }
      if (o.actor) {
        mpShowBody(o.actor, true);              // its player is here, so the body is
        /* WEAR WHAT THEY ARE WEARING. The remote sends the PrimId of its own geom, so a character
           swap arrives as a different number and the body is re-dressed -- "when i change ninja
           type it doesent update" was simply that nobody told this side. MP_BODY_PRIM is the
           fallback for a copy too old to send one. */
        /* ⚠ Only re-dress when the remote CHANGES character, and only when runtime dressing is
           wanted at all. Writing a PrimId to a geom that is already being drawn is exactly what a
           body does not need every time it is claimed, and the level authors the right mesh now.
           A real character swap still has to be honoured, so a CHANGE is still written. */
        /* A CHARACTER SWAP HAS TO REBIND THE MESH, not just write a number: writing a PrimId to
           a geom that is being drawn leaves the old mesh on screen with the new skeleton under it,
           which is exactly "the bones change but not the hiro model". __mpRedress hides the body
           for a single frame so the change takes. */
        var wantPrim = o.prim || 0;
        if (wantPrim && o.worePrim && o.worePrim !== wantPrim) {
          o.worePrim = wantPrim;
          try { globalThis.__mpRedress(o.actor, wantPrim); } catch (e) { }
          send({ type: 'info', msg: 'multiplayer: player ' + p3 + ' changed character -> prim ' +
                 wantPrim });
        } else if (wantPrim && !o.worePrim) {
          o.worePrim = wantPrim;                 // the level dressed it already
        }
        /* WHERE IT BELONGS, every tick. __mpBeam no longer teleports -- it names the destination
           and the console's frame tick glides the body there (mpSmoothTick), so telling it often
           costs nothing and throwing updates away only ever made the body step. The old 240ms
           gate on top of the drain's own 250ms cap is what "has too change position more smoothly"
           was: the snapshots were already arriving twenty times a second. */
        /* POSITION, HEADING AND SPEED. The speed is measured here from the snapshots rather
           than sent, since the engine only needs to know how fast to move, and a body that is
           told how far ahead its player is going can pick a run instead of a shuffle. */
        var nowT = Date.now();
        if (typeof o.speed !== 'number' && o.pAt && nowT > o.pAt) {
          var sdx = o.p[0] - (o.pPrev ? o.pPrev[0] : o.p[0]);
          var sdz = o.p[2] - (o.pPrev ? o.pPrev[2] : o.p[2]);
          var dt2 = (nowT - o.pAt) / 1000;
          if (dt2 > 0.001) {
            var inst = Math.sqrt(sdx * sdx + sdz * sdz) / dt2;
            o.speed = (o.speed === undefined) ? inst : (o.speed * 0.6 + inst * 0.4);
          }
        }
        if (typeof o.speed !== 'number' &&
            (!o.pPrev || o.p[0] !== o.pPrev[0] || o.p[2] !== o.pPrev[2])) {
          o.pPrev = [o.p[0], o.p[1], o.p[2]];
          o.pAt = nowT;
        }
        try { globalThis.__mpBeam(o.actor, o.p, false, o.h || 0, o.speed || 0); } catch (e) { }
      }
    }
    /* DESPAWN: a body whose player has gone goes out of sight again.

       "the other player only spawns in when he joins. missing despawn." -- right, because the park
       and hide were removed wholesale when they were shoving the wrong actors around. The narrow
       version is what was wanted all along: only bodies WE claimed, and only when their player is
       no longer in the session. Everything else in the level is still left alone.  */
    /* ⚠ This runs inside the body path, which returns early for all sorts of reasons -- so a
       player who left while we were, say, waiting on a settle never had their body put away:
       "also the other player doesent disapear when leaving". The sweep over claimed bodies is
       cheap and has no business being behind those gates, so mpMoveBodies calls it directly too. */
    for (var kk in mpClaimed) {
      var stillHere = false;
      for (var pk in mpOthers) {
        if (mpOthers[pk].actor === kk && mpSomewhere(mpOthers[pk].p)) stillHere = true;
      }
      if (!stillHere) {
        mpShowBody(kk, false);                 // ZGEOM::Activate(false): out of sight
        try { if (globalThis.__mpUnbeam) globalThis.__mpUnbeam(kk); } catch (e) { }
        delete mpClaimed[kk];
        send({ type: 'info', msg: 'multiplayer: body ' + kk + ' put away -- its player left' });
      }
    }

    /* ⚠ LEAVE EVERY OTHER ACTOR ALONE.

       This used to switch off and park every actor in the candidate list that no player was
       standing in. With bodies now caught as the level builds there are dozens of candidates, and
       the authored body is easily one of the "spares" -- so the real one had its AI taken away and
       was then shoved 1800 units sideways: "it teleports outside of the terrain standing still in
       a block pose". The park was also hiding and moving level furniture that was never ours.

       Nothing is parked or hidden now. A body is touched only once a player is standing in it,
       which is also what "when other player spawns in" asks for: before that, the level is the
       level. */
    return true;
  }

  /* Borrowing a level actor is opt-in, because a C01 sweep hands back squad members that are not
     drawn until their squad activates them, and beaming one with the scene paused (ESC) killed a
     copy 177 ms later. A clone is drawn, moves, and calls nothing. */
  var MP_GHOST = false;            // visual-only duplicate: no collision, no lighting, no AI
  var mpUseActors = __MP_ACTOR_BODIES__;
  /* PROPS BEFORE ACTORS. A level that carries remote_bodies.json has props placed for exactly
     this purpose (Tools/add_remote_bodies.py), and a prop is everything the borrowed enemy is not:
     no AI script, no squad, no leash, no soldier culling, no blocking, nothing that attacks, and
     it is moved by writing its geom position -- which is why the vase the author remembers moved
     smoothly. So when the level has them, they win; the enemy path is only the fallback. */
  function mpPreferProps() {
    return mpBodyPrims && mpBodyPrims.length > 0;
  }
  function mpPutAwayGone() {
    for (var gk in mpClaimed) {
      var keep = false;
      for (var pk2 in mpOthers) {
        if (mpOthers[pk2].actor === gk && mpSomewhere(mpOthers[pk2].p)) keep = true;
      }
      if (keep) continue;
      mpShowBody(gk, false);
      try { if (globalThis.__mpUnbeam) globalThis.__mpUnbeam(gk); } catch (e) { }
      delete mpClaimed[gk];
      for (var pk3 in mpOthers) { if (mpOthers[pk3].actor === gk) mpOthers[pk3].actor = 0; }
      send({ type: 'info', msg: 'multiplayer: body ' + gk + ' put away -- its player is gone' });
    }
  }
  /* THE CONSOLE'S CLONE HAS THE JOB. `p2 netfollow` drives a clone from a peer's snapshot --
     their position, facing, ninja, clips and attacks -- which is everything this path borrows a
     level actor to approximate. Two remote bodies for one player is what drew a samurai beside the
     clone: the borrowed actor in this level IS a placed samurai, because dressing one as a ninja
     needs body props the custom level does not carry. */
  var mpStoodDown = false;
  function mpCloneHasIt() {
    try { return !!globalThis.__mpBodiesOff; } catch (e) { return false; }
  }
  function mpStandDown() {
    var n = 0;
    for (var sk in mpClaimed) {
      mpShowBody(sk, false);                 // out of sight
      try { if (globalThis.__mpUnbeam) globalThis.__mpUnbeam(sk); } catch (e) { }
      delete mpClaimed[sk];
      for (var sp in mpOthers) { if (mpOthers[sp].actor === sk) mpOthers[sp].actor = 0; }
      n++;
    }
    send({ type: 'info', msg: 'multiplayer: the p2 clone is the remote body now -- ' + n +
                              ' legacy borrowed body/bodies put away' });
  }
  function mpMoveBodies() {
    if (mpCloneHasIt()) {
      if (!mpStoodDown) { mpStoodDown = true; mpStandDown(); }
      mpActorWhy = 'the console clone is the body (p2 netfollow)';
      return false;
    }
    if (mpStoodDown) {
      mpStoodDown = false;
      send({ type: 'info', msg: 'multiplayer: the LEGACY borrowed-actor body is back on ' +
                                '(netfollow is off)' });
    }
    mpPutAwayGone();              // unconditionally: a body outlives every early return otherwise
    /* DRAW THE REMOTE PLAYERS AS GHOSTS, every tick, before anything else is tried.

       The console can duplicate the local Hiro's draw with the bone palette shifted, which lands a
       fully animated Hiro wherever we like and needs NOTHING from the entity system: no actor, no
       script, no squad, no room, no draw entry, nothing to cull and nothing with an AI. Every
       symptom of the last few hours -- vanishing, attacking, blocking, the smoke puff, the samurai
       standing in the level -- comes from borrowing something that was an enemy. Its own comment
       says this is what shipped co-op mods do for remote players.

       The offset per player is simply their position minus ours. */
    /* ⚠ OFF BY DEFAULT. The ghost draws beautifully and costs nothing, but the author named the three
       things it can never do: "i want the other player too be affected by collition and lighting"
       and "the other player should also at some point get attacked by enemies". A ghost is not an
       object -- it is our own Hiro's draw issued a second time with the bone translations shifted
       -- so nothing can collide with it, it is lit by OUR draw's lighting, and no AI can see it.
       It also visibly leaks our own movement into the duplicate whenever the two position samples
       disagree, which is the "merging" she saw. Kept for a quick visual, not as the body. */
    if (MP_GHOST && typeof globalThis.__mpGhostSet === 'function' && mpLast) {
      var offs = [];
      for (var gp in mpOthers) {
        var go = mpOthers[gp];
        if (!mpSomewhere(go.p)) continue;
        offs.push([go.p[0] - mpLast[0], go.p[1] - mpLast[1], go.p[2] - mpLast[2]]);
      }
      try { globalThis.__mpGhostSet(offs); } catch (e) { }
    }
    if (mpUseActors && !mpPreferProps() && mpActorBodies()) return;
    mpMakeClones();
    if (typeof globalThis.__mpMoveBody !== 'function') return;
    // A CLONE is what can actually be moved: it lives in the dynamic quadtree. A placed static
    // prop has its geometry baked in world space, so moving it shifts only its bounds.
    for (var pid0 in mpOthers) {
      var c = mpOthers[pid0];
      if (c.clone && mpSomewhere(c.p)) {
        try { globalThis.__mpMoveBody(c.clone, c.p); } catch (e) { }
      }
    }
    if (!mpBodyPrims.length || typeof globalThis.__mpGeom !== 'function') return;
    mpAssign();
    for (var pid in mpOthers) {
      var o = mpOthers[pid];
      if (o.clone || !o.prim || !mpSomewhere(o.p)) continue;
      var bg = globalThis.__mpGeom(o.prim, o.slot | 0);
      if (!bg) continue;                      // the level has not built that prop yet
      if (!o.moved) {
        o.moved = 1;
        send({ type: 'info', msg: 'multiplayer: body for player ' + pid + ' (prim ' + o.prim +
               ') is standing at ' + o.p.map(function (v) { return Math.round(v); }).join(',') });
      }
      try { globalThis.__mpMoveBody(bg, o.p); } catch (e) { }
    }
  }

  /* 50ms, which is the rate snapshots arrive at (protocol.TICK_HZ = 20). At 100ms every second
     update was dropped before the body was even told where to go. The heavy work in here is
     throttled on its own clocks (the actor sweep every 5s, the liveness re-check every 2s), so
     the extra ticks only move destinations.  */
  setInterval(mpMoveBodies, 50);

  /* If no body can be shown, say what the level HAS. One line, once per level, and only when it is
     needed -- a body prim that nothing draws is otherwise completely silent. */
  var mpToldCensus = false;
  setInterval(function () {
    if (mpToldCensus || !mpLast) return;
    if (typeof globalThis.__mpCensus !== 'function') return;
    var have = false;
    for (var pid in mpOthers) {
      var o = mpOthers[pid];
      if (o.prim && globalThis.__mpGeom && globalThis.__mpGeom(o.prim, o.slot | 0)) have = true;
    }
    if (have) { mpToldCensus = true; return; }
    // man-sized: between 40 and 250 units tall, which rules out grass and backdrops
    var rows = globalThis.__mpCensus(10, 40, 250);
    if (!rows.length) rows = globalThis.__mpCensus(10);
    if (!rows.length) return;                 // the load has not gone past us yet
    mpToldCensus = true;
    send({ type: 'info', msg: 'multiplayer: no body geom for prim(s) ' + mpBodyPrims.join(',') +
           '. body-sized prims here: ' + rows.map(function (r) {
             return r[0] + ' x' + r[1] + ' (' + (r[2] || '?') + 'u tall)'; }).join(', ') });
  }, 3000);

  /* ⚠ NAMED AND HELD so the rate can change. This was an anonymous 50ms interval, i.e. 20/s
     hardcoded to match the server's own constant; now the server advertises its tick and this
     follows it. Sending faster than the server ticks is wasted packets, slower makes every other
     snapshot a repeat. */
  var mpPosTimer = 0;
  function mpSendPos() {
    var p = mpPos();
    if (!p) {
      mpBad++;
      // half a second with no position = a load or an unload; the settle clock starts over, so
      // nothing goes looking for the previous level's actors
      if (!mpLostAt) mpLostAt = Date.now();
      else if (Date.now() - mpLostAt > 500) {
        mpUpSince = 0; mpActorList = []; mpActorsAsked = 0;
        // DROP THE BODIES TOO. A death or a reload builds new actors, so a handle kept across one
        // points at an object that is gone and every beam lands nowhere.
        for (var rp in mpOthers) {
          var ro = mpOthers[rp];
          ro.actor = 0; ro.clone = 0; ro.prim = 0; ro.tries = 0; ro.gaveup = 0; ro.beamAt = 0;
        }
        mpDressed = {};               // new level, new actors to dress
        mpShown = {}; mpHome = {}; mpParkAt = {};   // a new level instance: new bodies
      }
      return;
    }
    mpLostAt = 0;
    if (!mpUpSince) mpUpSince = Date.now();
    /* A REAL HEADING, not 0.0.
       "the other pkayer doesent rotate if i rotate him around with small turns" -- of course: the
       protocol has carried `h` since the start and this always sent zero, and the move order's
       direction argument was a hardcoded (0,0,1). The facing is taken from our own movement, held
       while standing still so a body does not snap back to north when its player stops. */
    if (mpLast) {
      var hdx = p[0] - mpLast[0], hdz = p[2] - mpLast[2];
      var hd2 = hdx * hdx + hdz * hdz;
      /* ⚠ A HIT MUST NOT SPIN THE BODY. Two units is small enough that a swing's root motion -- a
         little displacement, sometimes backwards -- gives an arbitrary direction, and the clone on
         the other screen turns to it. This is the rule the local facing path already carries:
         "at 0.5 units the delta while standing is noise, so its direction is arbitrary and a hit's
         jitter could spin the body. Raise it, and refuse a near-reversal unless the step is
         unambiguously real." */
      if (hd2 > 25.0) {
        var hl = Math.sqrt(hd2);
        var ndx = hdx / hl, ndz = hdz / hl;
        var cdx = Math.sin(mpHeading), cdz = Math.cos(mpHeading);
        if ((ndx * cdx + ndz * cdz) > -0.2 || hd2 > 400.0) mpHeading = Math.atan2(hdx, hdz);
      }
    }
    var nowPos = Date.now();
    if (mpLast && mpLastAt && nowPos > mpLastAt) {
      var sx = p[0] - mpLast[0], sz = p[2] - mpLast[2];
      var moved2 = sx * sx + sz * sz;
      /* Stop is a state edge, not something to ease out over several packets. Keeping the
         smoothed speed alive after the coordinates stop left the remote actor in its last gait. */
      if (moved2 < 0.0025) mpSpeed = 0.0;
      else {
        var instSpeed = Math.sqrt(moved2) * 1000 / (nowPos - mpLastAt);
        mpSpeed = mpSpeed * 0.55 + instSpeed * 0.45;
      }
    }
    mpLast = p;
    mpLastAt = nowPos;
    mpSent++;
    // my character travels with my position, so the others can dress their body as the right ninja
    var myPrim = 0;
    try { myPrim = globalThis.__mpMyPrim ? globalThis.__mpMyPrim() : 0; } catch (e) { }
    /* MY ANIMATION, as numbers the other copy can use: the console keeps them (a clip header is
       a pointer in this process and means nothing anywhere else). */
    var myAnim = null;
    try { myAnim = globalThis.__p2MyAnim ? globalThis.__p2MyAnim() : null; } catch (e) { }
    send({ type: 'mp_pos', p: p, h: mpHeading, prim: myPrim, speed: mpSpeed, anim: myAnim });
  }
  globalThis.__mpTickHz = 20;
  mpPosTimer = setInterval(mpSendPos, 50);   // until the session says what it runs at
  mpOn('mp_tick', function (msg) {
    var hz = msg && msg.hz ? (msg.hz | 0) : 0;
    if (hz < 5 || hz > 60 || hz === globalThis.__mpTickHz) return;
    globalThis.__mpTickHz = hz;
    if (mpPosTimer) clearInterval(mpPosTimer);
    mpPosTimer = setInterval(mpSendPos, Math.round(1000 / hz));
    send({ type: 'info', msg: 'multiplayer: sending positions at ' + hz +
                              '/s, the rate this session ticks at' });
  });

  /* One line a second to the worker log, so a session can be checked without a body to look at:
     where this copy is, and where the others are. */
  setInterval(function () {
    var who = [];
    for (var pid in mpOthers) {
      var o = mpOthers[pid];
      who.push('#' + pid + (o.name ? ' ' + o.name : '') + ' at ' +
               (o.p ? o.p.map(function (v) { return Math.round(v); }).join(',') : '?'));
    }
    // The body half reports itself in the same line: whether the console exposed the clone at
    // all, which mesh bodies are set to wear, and how many are standing. "Cannot see the other
    // player" has several possible causes and this names which one.
    var bodies = 0, waiting = 0, props = 0, wear = [];
    for (var p2 in mpOthers) {
      var o2 = mpOthers[p2];
      // ONLY an actor or a dynamic clone counts. A placed static prop has its geometry baked in
      // world space: writing its position moves the bounds and nothing that is drawn, so counting
      // it as a body up was true and useless -- it is why "cannot see the other player" persisted
      // while the line said a body was standing.
      if (o2.actor) {
        bodies++;
        // Read it back, as for a clone: a handle is not a body, and the AI can walk one home.
        var atag = '#' + p2 + ' actor';
        try {
          var ap = globalThis.__mpActorPos ? globalThis.__mpActorPos(o2.actor) : null;
          if (ap && o2.p) {
            var ex = ap[0] - o2.p[0], ey = ap[1] - o2.p[1], ez = ap[2] - o2.p[2];
            atag += ' off ' + Math.round(Math.sqrt(ex * ex + ey * ey + ez * ez));
          }
        } catch (e) { }
        wear.push(atag);
      }
      else if (o2.clone) {
        bodies++;
        // Read the clone's position back: a handle is not a body, and the engine may recompute
        // the floats we write. `off` is how far the body is from the player it stands for.
        var tag = '#' + p2 + ' clone';
        try {
          var cp = globalThis.__mpBodyPos ? globalThis.__mpBodyPos(o2.clone) : null;
          if (cp && o2.p) {
            var dx = cp[0] - o2.p[0], dy = cp[1] - o2.p[1], dz = cp[2] - o2.p[2];
            tag += ' off ' + Math.round(Math.sqrt(dx * dx + dy * dy + dz * dz));
          }
        } catch (e) { }
        wear.push(tag);
      }
      else if (o2.prim && (typeof globalThis.__mpGeom === 'function') &&
               globalThis.__mpGeom(o2.prim, o2.slot | 0)) {
        props++; waiting++; wear.push('#' + p2 + ' static prop (cannot move)');
      } else { waiting++; wear.push('#' + p2 + ' nothing'); }
    }
    send({ type: 'mp_state',
           me: mpLast ? mpLast.map(function (v) { return Math.round(v); }) : null,
           sent: mpSent, nopos: mpBad, why: mpWhy, others: who,
           body: { can: (typeof globalThis.__mpGeom === 'function'),
                   prim: mpBodyPrims.join('/') || 0, up: bodies, waiting: waiting,
                   props: props, wear: wear, actors: mpActorList.length,
                   why: mpActorWhy, settled: !!mpSettled() } });
    mpSent = 0; mpBad = 0;
    /* ASKED VERSUS GOT, STRAIGHT INTO THE LOG. The console can print this on demand, but the
       overlay is unreadable at her screen resolution ("i cant see the command i pasted in"), so
       the evidence has to arrive without anyone reading a console. Every 10s, and only when the
       engine has actually been putting bodies somewhere other than asked. */
    try {
      if (Date.now() - mpMissLogged > 10000 && globalThis.__mpMissReport) {
        mpMissLogged = Date.now();
        var rep = globalThis.__mpMissReport() || [];
        for (var ri = 0; ri < rep.length; ri++) {
          var rr = rep[ri];
          if (!rr.refused) continue;
          send({ type: 'info', msg: 'multiplayer: body ' + rr.body + ' ' + rr.calls +
                 ' moves, ' + rr.refused + ' ended elsewhere, worst ' + Math.round(rr.worst) +
                 ' units; last: ' + (rr.last[rr.last.length - 1] || '-') });
        }
      }
    } catch (e) { }
  }, 1000);

  send({ type: 'info', msg: 'multiplayer: reporting this copy\'s position 20x a second' });
})();
"""


def _mp_client(host, port, name, log):
    """A session client, small and self-contained on purpose.

    The wire format is documented in Tools/mp/protocol.py, but the game side must not DEPEND on
    Tools being installed: the launcher ships `runtime/` on its own, so a user's machine may have
    no Tools folder at all. Thirty lines of JSON over UDP is a better trade than making the hooks
    unable to start because an import failed.
    """
    import json
    import socket

    class C:
        def __init__(self):
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.setblocking(False)
            self.pid = None
            self.key = None
            self.level = ""
            self.others = []
            self._snapbuf = []          # chunks of a snapshot that is still arriving
            self.joined_at = 0.0
            # ⚠ Set by leave(). The session loop checks it, because a loop that keeps sending
            # `pos` after the goodbye simply re-takes the slot it just gave up.
            self.gone = False

        def _send(self, obj):
            try:
                self.sock.sendto(json.dumps(obj, separators=(",", ":")).encode("utf-8"),
                                 (host, port))
            except OSError:
                pass

        def _recv(self):
            try:
                data, _ = self.sock.recvfrom(1200)
            except (BlockingIOError, socket.timeout, OSError):
                return None
            try:
                obj = json.loads(data.decode("utf-8"))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None

        def join(self):
            self._send({"t": "join", "name": name})

        ANIM_FIELDS = ("clip", "frame", "seg", "seg_seq", "clip_key", "seg_key",
                       "cf", "cr", "co", "sf", "sr", "so", "ci", "si", "ak",
                       "pe", "wb", "vid")

        def pos(self, p, h=0.0, prim=0, speed=0.0, anim=None):
            # `prim` is which character this copy is wearing -- the other copies dress their body
            # with it, so a character swap shows up on the other screens
            if not self.pid:
                return False            # no slot yet: nothing goes out, and nothing is counted
            try:
                speed = max(0.0, min(10000.0, float(speed or 0.0)))
            except (TypeError, ValueError):
                speed = 0.0
            out = {"t": "pos", "pid": self.pid, "key": self.key, "p": p, "h": h,
                   "prim": int(prim or 0), "speed": speed}
            # the animation, when the console has something to report -- one list, so a new field
            # cannot be forgotten in one of the three places it has to appear
            if isinstance(anim, dict):
                for fld in self.ANIM_FIELDS:
                    if anim.get(fld) is not None:
                        out[fld] = anim[fld]
            self._send(out)
            return True

        def leave(self):
            if self.pid:
                # twice, a datagram at a time: this is the last thing said before the process
                # goes, and a single lost packet would leave the slot held until it times out
                self._send({"t": "bye", "pid": self.pid, "key": self.key})
                self._send({"t": "bye", "pid": self.pid, "key": self.key})
            self.gone = True
            self.pid = self.key = None
            try:
                self.sock.close()
            except OSError:
                pass

        def pump(self):
            """Everything waiting. Returns ('joined'|'level'|None, value) for what changed."""
            changed = None
            while True:
                msg = self._recv()
                if msg is None:
                    return changed
                t = msg.get("t")
                if t == "joined":
                    if self.pid is not None and msg.get("pid") != self.pid:
                        # ⚠ never hold two slots. We re-ask every couple of seconds while we have
                        # none, so two asks can be in flight when one frees up; keeping both locks
                        # the other copy out of the session entirely.
                        self._send({"t": "bye", "pid": msg.get("pid"), "key": msg.get("key")})
                        continue
                    self.pid, self.key = msg.get("pid"), msg.get("key")
                    self.level = msg.get("level") or ""
                    changed = ("joined", self.level)
                    log("multiplayer: joined as player %s, level '%s'" % (self.pid, self.level))
                elif t == "full":
                    log("multiplayer: the server is full (%s slots)" % msg.get("max"))
                elif t == "snap":
                    # ⚠ A SNAPSHOT CAN ARRIVE IN PIECES. Past about four players it does not fit
                    # one datagram, so the server splits it and marks every chunk but the last
                    # with `more`. Using a chunk on its own would show four of the eight players
                    # and prune the rest.
                    part = msg.get("players") or []
                    if msg.get("more"):
                        self._snapbuf = (self._snapbuf or []) + part
                    else:
                        self.others = (self._snapbuf or []) + part
                        self._snapbuf = []
                elif t == "level":
                    self.level = msg.get("level") or ""
                    changed = ("level", self.level)
                    log("multiplayer: the session moved to '%s'" % self.level)
                elif t == "bust":
                    self.pid = self.key = None        # the slot went away; join again
                    self.join()

    return C()


def start_browser(script, name, log, load_delay=0.0, joined_client=None, game_dir=None):
    """Let this copy browse and join from inside the game.

    The author: "we can just add a seperate open copy of game button then click on servers innside the
    server button innside ingame menu". So: open copies, then in each one press C and type
    `servers`, then `join 1`. The worker does the looking and the console draws what it is handed;
    picking one hands over to the same start_mp machinery as a launch-time --mp.
    """
    import threading

    joined = {"client": joined_client}

    wake = threading.Event()

    def refresh():
        while True:
            try:
                script.post({"type": "mp_servers", "servers": _mp_servers()})
            except Exception as e:
                log("multiplayer: could not list servers: %s" % e)
            # ⚠ Woken when the Servers page opens, not only every three seconds. The level in a menu
            # entry is baked in when the page is written, so a game that has been sitting open
            # clicks with a level the session has since left. _mp_servers() asks every session with
            # a live `hello` and that answer is what the console then loads.
            wake.wait(3.0)
            wake.clear()

    def on_message(message, data):
        if message.get("type") != "send":
            return
        p = message.get("payload") or {}
        if p.get("type") == "mp_refresh":
            wake.set()                        # the page was opened: ask every session again, now
            return
        if p.get("type") != "mp_join":
            return
        if joined["client"]:
            log("multiplayer: already in a session, so the menu pick was ignored")
            return
        if p.get("loading"):
            # the menu entry is loading that level itself, the Custom levels way
            state_seed = p.get("loading")
        else:
            state_seed = None
        host, port = p.get("host"), p.get("port")
        if (not host or not port) and p.get("id"):
            # picked from the menu page, which only carries the session's id
            for row in _mp_servers():
                if str(row.get("id")) == str(p.get("id")):
                    host, port = row.get("host"), row.get("port")
                    break
        if not host or not port:
            # The menu page lists what was running when the game STARTED, so a session that has
            # since stopped leaves a stale entry. Rather than a dead end: if exactly one session is
            # running now, join that; otherwise put the live list on screen so it can be picked.
            live = _mp_servers()
            if len(live) == 1:
                host, port = live[0].get("host"), live[0].get("port")
                log("multiplayer: that session is gone; joining the one that IS running (%s)"
                    % live[0].get("name"))
            else:
                log("multiplayer: that session is no longer running (%s); %d other(s) are"
                    % (p.get("id") or "?", len(live)))
                try:
                    script.post({"type": "mp_servers", "servers": live})
                    script.exports_sync.dc_run_cmd("servers")
                except Exception:
                    pass
                return
        # ⚠ ASK THE SESSION WHAT LEVEL IT IS ON, at the moment of the click. The author: "as its
        # supposed too be servers i want the game too ask the server what level too load when you
        # click on the server too connect". The menu entry carries a level baked in when the page
        # was written, so a copy left open joins into the level the session has since left.
        live_lvl = ""
        try:
            import socket as _socket       # module-level has no socket: _mp_servers imports its own
            sk = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
            sk.settimeout(0.7)
            sk.sendto(b'{"t":"hello"}', (host, int(port)))
            live_lvl = (json.loads(sk.recvfrom(1200)[0].decode("utf-8")).get("level") or "").strip()
            sk.close()
        except Exception as e:
            log("multiplayer: the session did not answer which level it is on (%s); going with "
                "the page's '%s'" % (e, state_seed or ""))
        if live_lvl and live_lvl != (state_seed or ""):
            # the page is out of date: whatever it started loading, this is the one that counts
            log("multiplayer: the page says %s but the session answers '%s' -- that is the one"
                % (("'%s'" % state_seed) if state_seed else "(no level)", live_lvl))
            state_seed = None                 # so this side loads it rather than trusting the page
        log("multiplayer: joining %s:%s from the in-game browser" % (host, port))
        joined["client"] = start_mp(script, host, int(port), name, log, load_delay=load_delay,
                                    game_dir=game_dir, already_loading=state_seed)

    script.on("message", on_message)
    threading.Thread(target=refresh, daemon=True).start()
    # ⚠ The CURRENT client, not the one this started with: joining from the in-game browser
    # replaces it, and a detach handler holding the original would release nothing.
    return joined


def start_mp(script, host, port, name, log, load_level=True, load_delay=0.0, game_dir=None,
             already_loading=None):
    """Carry one game copy's position to the server and everyone else's back.

    A thread per copy, because one hook worker owns every copy (two workers kill each other's
    game) and each copy is its own player with its own slot. The agent sends `mp_pos` as fast as
    it reads it; this loop forwards it and posts snapshots back at the server's tick rate.
    """
    import threading
    import time

    cl = _mp_client(host, port, name, log)
    # `already_loading` means the menu entry is loading that level itself (it carries the name),
    # so this side must not ask for it again -- one load, not two. ⚠ It is only trusted while it
    # MATCHES what the session reports: the page is a file snapshot, and a stale entry once loaded
    # C01 while the session was on mpbodies. A mismatch means this side loads the right one.
    # ⚠ "loaded" is the level this copy is actually IN, as opposed to "asked", which is the one
    # being loaded, and "level", which is the one the session is on. Keeping them apart is the
    # whole point: a copy sitting in the wrong level has a position and looks fine to itself.
    state = {"level": "", "asked": already_loading or "", "sent": 0.0, "fwd": 0,
             "in_level": False, "told_prim": "", "asked_at": 0.0, "loaded": "", "tick": 0}

    def preload_from_registry():
        """Load the session's level BEFORE joining it.

        The join stutter is not the hooks (measured: 600 body moves in 1ms) and not frida -- it is
        the other copy decompressing and building a 42MB level at the moment it joins, on the same
        machine. The log shows it plainly: the body's actors only come into existence in the same
        millisecond as the claim. The registry already knows which level the session is on, so a
        copy can be in the level before it ever asks for a slot, and then a join is just packets.
        """
        if not load_level or state["asked"]:
            return
        try:
            for row in _mp_servers(timeout=0.4):
                if int(row.get("port") or 0) != int(port):
                    continue
                lvl = row.get("level")
                if not lvl:
                    continue
                state["asked"] = lvl
                state["asked_at"] = time.time()
                # ⚠ KEEP THE STAGGER. There is a deliberate offset between copies so two of them
                # never build a level at the same instant, and firing the pre-load immediately for
                # both threw that away -- which makes the contention WORSE. Measured: frames of
                # 470ms and 1170ms with 0.00ms of our own code in them, i.e. pure engine load.
                if load_delay:
                    log("multiplayer: pre-loading '%s' in %.0fs (staggered, so two copies do not "
                        "build the level at once)" % (lvl, load_delay))
                else:
                    log("multiplayer: pre-loading '%s' before joining" % lvl)

                def _later():
                    if load_delay:
                        time.sleep(load_delay)
                    ask_for_level(lvl)

                threading.Thread(target=_later, daemon=True).start()
                return
        except Exception as e:
            log("multiplayer: could not pre-load the level (%s)" % e)

    def on_message(message, data):
        if message.get("type") != "send":
            return
        p = message.get("payload") or {}
        if p.get("type") == "mp_pos":
            if cl.pos(p.get("p") or [0, 0, 0], p.get("h") or 0.0, p.get("prim") or 0,
                      p.get("speed") or 0.0, p.get("anim")):
                state["sent"] = time.time()       # a real position is its own keepalive
                state["fwd"] = state.get("fwd", 0) + 1
        elif p.get("type") == "mp_state":
            was_in = state["in_level"]
            state["in_level"] = bool(p.get("me"))
            # A level just came up, so this copy is in whatever was being loaded -- which covers
            # BOTH loaders: the menu's own join entry (it carries the name, passed in as
            # already_loading) and ask_for_level below. Without this, a copy that joined through
            # the page would be re-loaded into the level it was already in, 25s after arriving.
            # ⚠ NOT ONLY ON THE EDGE. The pre-load can finish BEFORE the agent's first state
            # message, so there is no false->true transition to catch and `loaded` stayed empty
            # for ever -- which made the check below decide the copy was in the wrong level and
            # order a load of the level it was already in. That reload tore the level down with
            # everything still registered in it and the game died on the pool's double-free
            # assert (0x437e56), 23ms after the load began. Measured twice, with the clone
            # already retired, so it was never the clone.
            # Filling it only while EMPTY keeps a genuine later level change on the edge, which
            # does happen: a load drops the position, so in_level really does go false first.
            if state["in_level"] and state["asked"] and (not was_in or not state.get("loaded")):
                state["loaded"] = state["asked"]
            why = (" -- %s" % p.get("why")) if (p.get("nopos") and p.get("why")) else ""
            fwd, state["fwd"] = state.get("fwd", 0), 0
            b = p.get("body") or {}
            btxt = ("" if not p.get("others") else
                    "  [bodies %d up, %d waiting%s; actors %s, %s%s]"
                    % (b.get("up") or 0, b.get("waiting") or 0,
                       (" (%s)" % ", ".join(b.get("wear") or [])) if b.get("wear") else "",
                       b.get("actors"), b.get("why") or "?",
                       "" if b.get("can") else ", NO clone available from the console"))
            log("multiplayer: me %s, %d read / %d forwarded, %d with no position%s%s"
                % (p.get("me"), p.get("sent") or 0, fwd, p.get("nopos") or 0, why,
                   ((", others: " + "; ".join(p.get("others") or [])) + btxt)
                   if p.get("others") else ", nobody else in yet"))

    script.on("message", on_message)

    def tell_body_prim(name):
        """What this level offers as a body: a mesh to clone (preferred) and/or placed props."""
        prims = _remote_body_prims(game_dir, name)
        mesh = _remote_body_prim(game_dir, name) or 0
        try:
            script.post({"type": "mp_bodies", "prims": prims, "clone_prim": int(mesh),
                         "level": name})
        except Exception:
            return
        if mesh:
            log("multiplayer: bodies in '%s' are clones wearing prim %d (its own mesh)"
                % (name, mesh))
        if prims:
            log("multiplayer: '%s' carries %d body prop(s) to move: prims %s"
                % (name, len(prims), prims))
        else:
            log("multiplayer: '%s' carries no body props, so other players will not be shown "
                "(add some: python Tools/add_remote_bodies.py --scene %s --count 2)"
                % (name, name))

    def ask_for_level(name):
        """Load the session's level through the console's OWN rpc -- the same two calls
        `--play-level` makes, so there is one implementation of "load a level and mean it".

        The first attempt posted an `autoexec` message instead and nothing happened: the console
        arms that handler at a point of its own, and a message posted before then is not waiting
        for it. dc_scene_ready is the other half -- it is the difference between asking before the
        scene table exists and the level actually coming up.
        """
        deadline = time.time() + 120
        ready = False
        said = False
        while time.time() < deadline:
            try:
                if (script.exports_sync.dc_scene_ready() or {}).get("ready"):
                    ready = True
                    break
            except Exception as e:
                # ⚠ Say it once. This was a silent `pass`, so a readiness check that could never
                # succeed looked exactly like a scene that was slow to build -- and the level was
                # simply never asked for.
                if not said:
                    said = True
                    log("multiplayer: cannot ask whether the scene is ready (%s); will load '%s' "
                        "anyway when the wait is up" % (e, name))
            time.sleep(0.5)
        if not ready:
            log("multiplayer: no scene after 120s, loading '%s' anyway" % name)
        time.sleep(1.0)
        if load_delay > 0:
            # ⚠ not politeness: two copies starting the same custom-level load in the same frame
            # left one of them in the menu every time.
            log("multiplayer: waiting %.0fs so the copies do not load '%s' at the same moment"
                % (load_delay, name))
            time.sleep(load_delay)
        # ⚠ Ask more than once. Two copies starting the same load within a frame of each other left
        # one of them in the menu -- the command reported nothing wrong, it simply did not take.
        # A copy that is IN a level has a position; one in the menu does not, so that is the test.
        for attempt in range(1, 5):
            if state["asked"] != name:
                return                      # the session moved on; a later call owns the load
            try:
                answer = script.exports_sync.dc_run_cmd("load %s" % name)
                log("multiplayer: loading the session's level '%s' (try %d) -> %s"
                    % (name, attempt, answer))
            except Exception as e:
                log("multiplayer: could not load '%s': %s" % (name, e))
            waited = 0.0
            while waited < 25.0:
                time.sleep(0.5)
                waited += 0.5
                if state.get("in_level"):
                    state["loaded"] = name
                    log("multiplayer: this copy is in '%s'" % name)
                    # The remote player's body is a samurai, and a samurai swings at you. The global
                    # close-combat interval is the switch (closecombat.fAttackInterval, found by
                    # Tools/tuning_map.py); in a session the only enemy IS the body, so this is a
                    # fix rather than a compromise.
                    try:
                        ans = script.exports_sync.dc_run_cmd("peace on")
                        log("multiplayer: %s" % (ans.get("lines", [""])[-1]
                                                if isinstance(ans, dict) else ans))
                    except Exception as e:
                        log("multiplayer: could not stop the bodies attacking: %s" % e)
                    return
        log("multiplayer: this copy never reached '%s' after 4 tries" % name)

    def loop():
        preload_from_registry()     # in the level first, THEN ask for a slot
        cl.join()
        last_join = time.time()
        while True:
            if getattr(cl, "gone", False):
                log("multiplayer: this copy has left the session")
                return                      # the game is gone; stop holding its slot
            try:
                changed = cl.pump()
                if cl.pid is None and time.time() - last_join > 2.0:
                    cl.join()                      # keep asking until a slot frees up
                    last_join = time.time()
                # the session's update rate: the copy sends at it, and the clone interpolates
                # across it, so both follow the server rather than a constant in three files
                hz = int(getattr(cl, "tick", 0) or 0)
                if hz and hz != state.get("tick"):
                    state["tick"] = hz
                    try:
                        script.post({"type": "mp_tick", "hz": hz})
                    except Exception:
                        pass
                    log("multiplayer: this session runs at %d update(s) a second" % hz)
                if changed and changed[0] in ("joined", "level") and changed[1]:
                    # the page said one thing and the session says another: ours wins
                    if state["asked"] and state["asked"] != changed[1]:
                        log("multiplayer: the menu was loading '%s' but the session is on '%s'"
                            % (state["asked"], changed[1]))
                        state["asked"] = ""   
                    state["level"] = changed[1]
                    if state["told_prim"] != changed[1]:
                        state["told_prim"] = changed[1]
                        tell_body_prim(changed[1])
                    if load_level and state["asked"] != changed[1]:
                        state["asked"] = changed[1]
                        state["asked_at"] = time.time()
                        threading.Thread(target=ask_for_level, args=(changed[1],),
                                         daemon=True).start()
                # AM I IN THE LEVEL THE SESSION IS ON? Checked on connect and after every
                # change, because there are two ways to be in the wrong place and only one of them
                # is obvious:
                #
                #   * in NO level -- one copy sat for 200 seconds logging "no player yet" while the
                #     other played, because the load was asked for once and did not take;
                #   * in the WRONG level -- which looks completely healthy from the inside, since
                #     the copy has a position and a player. This is how the author ended up under the
                #     terrain of a level nobody was playing while the session was elsewhere.
                #
                # So the test is not "am I in a level" but "am I in THIS one", and it ASKS rather
                # than just clearing a flag and hoping another change event turns up.
                #
                # ⚠ asked_at starts at 0, so without the `> 0` guard this fired on the very first
                # tick with an elapsed time of 1.79 BILLION seconds and cleared state["asked"] --
                # which made ask_for_level's own "the session moved on" guard return before it ever
                # ran `load`. That is exactly how the first copy was left in the wrong level.
                act = mp_level_action(state, time.time(), load_level)
                if act == "load":
                    log("multiplayer: this copy is %s but the session is on '%s' -- loading it"
                        % (("in '%s'" % state["loaded"]) if state.get("loaded") else "in no level",
                           state["level"]))
                    state["asked"] = state["level"]
                    state["asked_at"] = time.time()
                    threading.Thread(target=ask_for_level, args=(state["level"],),
                                     daemon=True).start()
                elif act == "retry":
                    log("multiplayer: '%s' was asked for a minute ago and never came up -- "
                        "trying again" % state["level"])
                    state["asked"] = ""
                    state["asked_at"] = time.time() - 26.0
                # A SLOT IS HELD BY BEING HEARD FROM. A copy sitting in a menu has no position to
                # send, so it timed out, lost its slot, re-joined, and the player count flickered
                # between 0 and 2 forever. A `pos` with no position only refreshes the slot's
                # last-seen time, which is exactly a keepalive.
                now = time.time()
                if cl.pid and now - state["sent"] > 0.5:
                    cl._send({"t": "pos", "pid": cl.pid, "key": cl.key})
                    state["sent"] = now
                # ⚠ POST IT EVEN WHEN IT IS EMPTY. The agent prunes a departed peer only when
                # a snapshot ARRIVES -- `if (!seen[pid]) delete mpOthers[pid]`. Posting only while
                # someone else was in the session meant the LAST peer to leave was never pruned:
                # their row stayed for ever at a frozen position, the clone kept being driven from
                # it, and the "they are gone" branch could never fire. The author: "disconnected one of
                # them and the dup player is still showing".
                try:
                    script.post({"type": "mp_snap", "players": cl.others})
                except Exception:
                    pass
                time.sleep(1.0 / 20)
            except Exception as e:
                log("multiplayer: %s" % e)
                time.sleep(1.0)

    threading.Thread(target=loop, daemon=True).start()
    return cl


def mp_level_action(state, now, load_level, settle=25.0, stuck=60.0):
    """Is this copy in the level the session is on, and if not, what now?

    Returns "load" (ask for the session's level), "retry" (one was asked for and never came up, so
    let the next tick ask again) or None (nothing to do). Pulled out of the session loop because it
    is the third time this decision has been wrong in a way no one could see: a copy in the WRONG
    level has a position and a player and looks perfectly healthy from the inside.

    The three names it weighs apart:

        state["level"]   the level the SESSION is on (what the server says)
        state["asked"]   the level currently being loaded, by either loader
        state["loaded"]  the level this copy is actually IN

    ⚠ asked_at == 0 means nothing has been asked yet, and it must return None: treating 0 as a
    timestamp gave an elapsed time of 1.79 billion seconds, which cleared state["asked"] on the
    first tick and made the loader return before it ever ran `load`. That is how a copy ended up
    under the terrain of a level nobody was playing.
    """
    if not load_level or not state.get("level"):
        return None
    if state.get("asked_at", 0) <= 0:
        return None
    if state.get("loaded") == state["level"]:
        return None                         # right place, nothing to do
    waited = now - state["asked_at"]
    if state.get("asked") == state["level"]:
        # it is already being loaded; only say something if it plainly never arrived
        return "retry" if waited > stuck else None
    return "load" if waited > settle else None


def _remote_body_prims(game_dir, level):
    """The prims this level carries as bodies for other players, in slot order.

    Tools/add_remote_bodies.py places one prop per player slot with the level editor and records
    their prim ids in the level as `remote_bodies.json`. Reading it here means the hooks need no
    configuration -- whichever level a session is on, the bodies are whatever that level carries.
    """
    import glob
    import json as _json
    import zipfile
    if not game_dir or not level:
        return []
    pats = [os.path.join(game_dir, "Scenes", "Locations", "*", "%s.zip" % level),
            os.path.join(game_dir, "Scenes", "Locations", level, "*.zip")]
    for pat in pats:
        for path in glob.glob(pat):
            try:
                with zipfile.ZipFile(path) as z:
                    if "remote_bodies.json" not in z.namelist():
                        continue
                    rec = _json.loads(z.read("remote_bodies.json").decode("utf-8", "replace"))
                prims = [int(p) for p in (rec.get("prims") or []) if p]
                if prims:
                    return prims
            except Exception:
                continue
    return []


def _remote_body_prim(game_dir, level):
    """The prim id of the static Hiro inside this level, or None.

    Tools/inject_remote_body.py appends Hiro's bind-pose mesh to a level and stores the resulting
    prim id in the level zip as `remote_body.txt`. Reading it here means the hooks need no
    configuration: whichever level the session is on, the body is whatever that level carries.
    """
    import glob
    import zipfile
    if not game_dir or not level:
        return None
    # A custom level's zip is named after the level (Locations/S11/baseplate.zip). A shipped
    # chapter's is not -- "C01" lives in Locations/C01/C01_NinjaVillage_Main.zip -- so the folder
    # named after the level is searched too.
    patterns = [os.path.join(game_dir, "Scenes", "Locations", "*", "%s.zip" % level),
                os.path.join(game_dir, "Scenes", "Locations", level, "*.zip")]
    seen = []
    for pat in patterns:
        for p2 in glob.glob(pat):
            if p2 not in seen:
                seen.append(p2)
    for path in seen:
        try:
            with zipfile.ZipFile(path) as z:
                if "remote_body.txt" not in z.namelist():
                    continue
                txt = z.read("remote_body.txt").decode("utf-8", "replace").strip()
                return int(txt.split()[0])
        except Exception:
            continue
    return None


def _refresh_servers_page(game_dir, log=print):
    """Rewrite the in-game Servers page before the game reads it. -> what changed, or "".

    The page is FILE based, which is what she asked for, so it is a snapshot: the launcher writes it
    when IT starts the game, and a copy started any other way (Mod Studio's Join, a script) inherits
    whatever was there last. That stale page cost two visible bugs -- its player counts never moved,
    and its entry still carried the level the session was on when it was written, so picking it
    loaded THAT level and the session's real one a moment later ("it openend up c01 then opened up
    the right custom level"). The worker always runs, so the page is refreshed here.
    """
    try:
        launcher = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if launcher not in sys.path:
            sys.path.insert(0, launcher)
        import HiroInvisMod as H
    except Exception as e:
        log(f"servers page: cannot load the launcher's menu writer ({e})")
        return ""
    try:
        enabled = []
        try:
            enabled = H._enabled_for_menu()
        except Exception:
            pass
        msg = H.apply_custom_levels_menu(game_dir, True, enabled_paths=enabled)
        if msg:
            log(f"servers page: {msg}")
        return msg or ""
    except Exception as e:
        log(f"servers page: refresh failed ({e})")
        return ""


def _warn_frame_capture(game_dir, log=print):
    """Say so when a frame-capture d3d9 wrapper is sitting in the game folder.

    A capture wrapper (apitrace, RenderDoc) writes every frame to disk. That looks exactly like
    the game being broken -- freezes, "not responding", a copy terminating on its own during a
    level load -- so it has to be named before anything else is believed.
    """
    try:
        p = os.path.join(game_dir or "", "d3d9.dll")
        if not os.path.isfile(p):
            return False
        with open(p, "rb") as fh:
            blob = fh.read()
        for mark, who in ((b"apitrace", "apitrace"), (b"renderdoc", "RenderDoc")):
            if mark in blob.lower():
                log(f"⚠ FRAME CAPTURE IS ON: {who}'s d3d9.dll is in the game folder "
                    f"({os.path.getsize(p) // 1024} KB). Every frame is written to disk -- the game "
                    f"will stutter, freeze and can close on its own during a level load. "
                    f"Rename it (d3d9.dll -> d3d9.dll.off) to play normally.")
                return True
    except OSError:
        pass
    return False


def _game_already_running(exe_name="ninja.exe"):
    """Is a copy of the game already up? Used to decide the window mode.

    "cant open the game. says unable too create device direct3d" -- two FULLSCREEN copies cannot
    share the display, and the mode was being chosen purely from --copies. Two separate
    single-copy launches therefore both asked for fullscreen and the second could not create a
    device. Whoever launched and whatever they passed, the truth is simply whether another copy is
    already running.
    """
    try:
        import ctypes
        import ctypes.wintypes as w
    except Exception:
        return False

    class E(ctypes.Structure):
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                    ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                    ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
                    ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", w.DWORD), ("szExeFile", ctypes.c_char * 260)]
    try:
        k = ctypes.WinDLL("kernel32.dll")
        snap = k.CreateToolhelp32Snapshot(2, 0)        # TH32CS_SNAPPROCESS
        if snap == -1:
            return False
        e = E()
        e.dwSize = ctypes.sizeof(E)
        found = False
        ok = k.Process32First(snap, ctypes.byref(e))
        while ok:
            if e.szExeFile.decode("latin1", "replace").lower() == exe_name:
                found = True
                break
            ok = k.Process32Next(snap, ctypes.byref(e))
        k.CloseHandle(snap)
        return found
    except Exception:
        return False


def _set_window_mode(game_dir, windowed, log=print, res=(1280, 720)):
    # ⚠ USE THE SIZE THAT IS KNOWN TO WORK. Measured with two copies: 1280x720 kept both
    # alive (they played, with bodies), 960x540 killed one during device setup and 940x530
    # killed both before the draw thread started. The engine clearly cares which mode it is
    # given, so the fitting-two-side-by-side idea loses to the one that runs: two 1280x720
    # windows overlap on 1920x1080 and the worker cascades them, which is fine.
    # ⚠ A STANDARD size. 940x530 was chosen only to fit two windows, and both copies died
    # ~20s in before the draw thread ever started -- the engine validates the mode. 960x540
    # is exactly half of 1920x1080, so two still fit, and it is a mode the engine knows.
    """Put the game in a window, or in fullscreen, by one main.ini keyword.

    `Window` is the engine's own config keyword (it sits in the table beside Resolution and
    StartUpperPos). A single copy wants fullscreen -- that is how the game is played, and the dev
    console's overlay is only usable there -- while several copies must be windowed, because two
    fullscreen copies cannot share a screen.

    The `Resolution` line goes with it. ⚠ A leftover `Resolution 1280 720` from the two-windows
    work made FULLSCREEN render at 720p on a 1080p screen, which looks zoomed in -- so fullscreen
    drops the line entirely and lets the game use its own default, while windowed sets a size that
    leaves room for a second copy beside it (two 1280x720 windows do not fit on 1920x1080).
    Everything else in main.ini is left byte for byte.
    """
    if not game_dir:
        return None
    path = os.path.join(game_dir, "main.ini")
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    lines = text.splitlines()
    kept, had, had_res = [], False, None
    for ln in lines:
        low = ln.strip().lower()
        if low == "window":
            had = True
            continue                      # dropped; put back below when windowed
        if low.startswith("resolution"):
            had_res = ln.strip()
            continue                      # likewise: the mode decides whether it belongs
        kept.append(ln)
    want_res = ("Resolution %d %d" % (res[0], res[1])) if windowed else None
    if windowed:
        kept.append("Window")
        kept.append(want_res)
    if had == windowed and (had_res or None) == want_res:
        # ⚠ SAY SO ANYWAY. Returning silently here is why "why do the 2 copies still launch in
        # fullscreen" could not be answered from the log: a launch that needed no change wrote
        # nothing at all, so there was no record of WHICH main.ini was consulted or what mode was
        # asked for. One line costs nothing and makes the next launch self-explaining.
        log("main.ini: already %s (%s) -- %s"
            % ("windowed" if windowed else "fullscreen", path, had_res or "no Resolution line"))
        return None                       # already in the asked-for mode
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(kept) + "\n")
    except OSError as e:
        log("main.ini: could not set %s mode (%s)" % ("windowed" if windowed else "fullscreen", e))
        return None
    log("main.ini: %s%s"
        % ("WINDOWED %dx%d, for several copies" % (res[0], res[1]) if windowed
           else "FULLSCREEN at the game's own resolution",
           (" (was %s)" % had_res) if had_res and not windowed else ""))
    return windowed


def _mp_servers(timeout=0.35):
    """Every session server this PC can see, with its live player count and ping.

    The registry is a folder of small JSON files, one per running server, refreshed every couple of
    seconds (Tools/mp/registry.py writes them). Read directly here rather than importing Tools: the
    launcher ships `runtime/` on its own, so a user's machine may have no Tools folder at all.
    """
    import glob
    import json
    import socket as _socket

    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, "MiniNinjasMP", "servers")
    out = []
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        # ⚠ Retry a failed read. The server rewrites its entry every couple of seconds by renaming
        # a temp file over it, and on Windows a read landing in that window raises -- so giving up
        # after one try drops a LIVE server, and the Servers page flickers a row in and out.
        e = None
        for attempt in range(5):
            try:
                with open(path, encoding="utf-8") as fh:
                    e = json.load(fh)
                break
            except Exception:
                time.sleep(0.01)
        if not isinstance(e, dict) or not e.get("port"):
            continue
        if time.time() - float(e.get("beat") or 0) > 12.0:
            continue                          # stopped refreshing: that server is gone
        host, port = (e.get("host") or "127.0.0.1"), int(e["port"])
        row = {"id": e.get("id"), "name": e.get("name") or "(unnamed)", "host": host,
               "port": port, "players": e.get("players") or 0, "max": e.get("max") or 0,
               "level": e.get("level") or "", "ping": None}
        try:
            sk = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
            sk.settimeout(timeout)
            t0 = time.time()
            sk.sendto(b'{"t":"hello"}', (host, port))
            data, _ = sk.recvfrom(1200)
            row["ping"] = int((time.time() - t0) * 1000)
            info = json.loads(data.decode("utf-8"))
            for k in ("name", "players", "max", "level"):
                if info.get(k) is not None:
                    row[k] = info[k]
            sk.close()
        except Exception:
            pass                              # listed with no ping = "not answering"
        out.append(row)
    out.sort(key=lambda r: (r.get("ping") is None, (r.get("name") or "").lower()))
    return out


def _mp_target(spec):
    """HOST:PORT out of the --mp value, or None when it is not one."""
    try:
        host, _, port = str(spec).rpartition(":")
        port = int(port)
        return ((host or "127.0.0.1"), port) if 0 < port < 65536 else None
    except Exception:
        return None


def _place_copies(pids, log, timeout=70.0):
    """Put the copies' windows next to each other, WITHOUT resizing them.

    ⚠ Never resize the game's window. The engine renders at the `Resolution` in main.ini and maps
    the mouse against THAT, so a window squeezed to fit two on screen leaves the pointer misaligned
    with what is drawn -- and the game re-asserts its own size when the window is moved, which
    looks like the window shrinking as you drag it. So the windows are only MOVED: side by side
    when they both fit, otherwise cascaded. Someone who wants two full side-by-side windows sets a
    smaller `Resolution` in main.ini; the game then renders at that size and the mouse still lines
    up.
    """
    import ctypes
    from ctypes import wintypes

    u32 = ctypes.WinDLL("user32.dll")
    SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0004, 0x0010

    def window_of(pid):
        found = []
        P = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def cb(h, _l):
            got = wintypes.DWORD()
            u32.GetWindowThreadProcessId(h, ctypes.byref(got))
            if got.value == pid and u32.IsWindowVisible(h):
                cls = ctypes.create_unicode_buffer(64)
                u32.GetClassNameW(h, cls, 64)
                if cls.value != "#32770":          # not the "already running" message box
                    found.append(h)
            return True

        u32.EnumWindows(P(cb), 0)
        return found[0] if found else None

    deadline = time.time() + timeout
    wins = {}
    while time.time() < deadline and len(wins) < len(pids):
        for pid in pids:
            if pid not in wins:
                h = window_of(pid)
                if h:
                    wins[pid] = h
        if len(wins) < len(pids):
            time.sleep(1.0)
    if not wins:
        return
    sw = u32.GetSystemMetrics(0)
    sh = u32.GetSystemMetrics(1)
    sizes = {}
    for pid, h in wins.items():
        r = wintypes.RECT()
        u32.GetWindowRect(h, ctypes.byref(r))
        sizes[pid] = (r.right - r.left, r.bottom - r.top)
    # ⚠ REPORT WHAT WE GOT, not what we asked for. Several launches logged "main.ini: already
    # windowed" and still came up fullscreen, and nothing in the log said so -- the sizes line was
    # the only hint and it reads like a placement note. A window with no WS_CAPTION is the game in
    # fullscreen, which is the state that kills the second copy.
    GWL_STYLE, WS_CAPTION = -16, 0x00C00000
    for pid, h in wins.items():
        try:
            style = u32.GetWindowLongW(h, GWL_STYLE) & 0xFFFFFFFF
            if (style & WS_CAPTION) != WS_CAPTION:
                log("⚠ copy %d is NOT in a window (%dx%d, no title bar): two fullscreen copies "
                    "cannot share a display, so a second one fails to create its Direct3D device. "
                    "main.ini's `Window` keyword did not take -- the device-level enforcement "
                    "should have caught this." % (pid, sizes[pid][0], sizes[pid][1]))
            else:
                log("copy %d is windowed (%dx%d, title bar present)."
                    % (pid, sizes[pid][0], sizes[pid][1]))
        except Exception:
            pass
    total = sum(w for w, _ in sizes.values())
    order = [p for p in pids if p in wins]
    if total <= sw:                                 # side by side, untouched sizes
        x = max(0, (sw - total) // 2)
        for pid in order:
            w, h0 = sizes[pid]
            y = max(0, (sh - h0) // 2)
            u32.SetWindowPos(wins[pid], 0, x, y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
            x += w
        log("Copies placed side by side (%s)."
            % ", ".join("%dx%d" % sizes[p] for p in order))
    else:                                           # too wide to fit: cascade them
        step = 40
        for i, pid in enumerate(order):
            w, h0 = sizes[pid]
            u32.SetWindowPos(wins[pid], 0, min(max(0, sw - w), i * step),
                             min(max(0, sh - h0), i * step), 0, 0,
                             SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        log("Copies are %s -- too wide for %dx%d side by side, so they are cascaded. "
            "A smaller `Resolution` in main.ini makes them fit (the game renders at that size, so "
            "the mouse still lines up)."
            % (" and ".join("%dx%d" % sizes[p] for p in order), sw, sh))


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
    ap.add_argument("--solid-prims", default=None,

                   help="prims of editor-placed props to register for collision")
    ap.add_argument("--dev-console", action="store_true",
                    help="CS2-style in-game dev console overlay (C open, Esc close)")
    ap.add_argument("--allow-second-instance", action="store_true",
                    help="Let this copy run beside another. Renames the game's single-instance "
                         "lock (GlacierMutex) AND its draw-thread events, which are the real "
                         "blocker: ninja.exe names them DrawStart/DrawUpdate/DrawEnd/DrawExit with "
                         "no namespace, so two copies share them and one dispatches the other's "
                         "command frames into a null object (access violation at ninja.exe+0xB8E11).")
    ap.add_argument("--background-play", action="store_true",
                    help="Keep running when the window is not focused. Measured: a focused copy "
                         "uses ~98%% of a core and an unfocused one 0.4%% -- the game stops dead on "
                         "deactivation, which makes two windows pointless. Deactivation messages "
                         "are turned into WM_NULL as they leave the message pump.")
    ap.add_argument("--copies", type=int, default=1,
                    help="Start this many copies from THIS worker. Two workers cannot each spawn "
                         "one: frida's device is shared and the second spawn takes the first "
                         "worker's game with it. Implies --allow-second-instance.")
    ap.add_argument("--fast-input", action="store_true",
                    help="Fail DirectInput's device NAME lookups during its startup scan. "
                         "Measured here: five HID collections of a keyboard that never answers "
                         "block 5s each on the name request, which is ~40 of the 41 seconds the "
                         "game takes to open a window. The device list itself is untouched, so "
                         "mouse, keyboard and pads all still work; a device may just report its "
                         "generic Windows description. Needs --dev-console.")
    ap.add_argument("--fps-overlay", type=int, default=0,
                    help="In-game FPS/frametime overlay drawn by the dev console: "
                         "1=fps, 2=+frametime, 3=+min/max/1%% low. Needs --dev-console.")
    ap.add_argument("--tpf", action="append", default=[],
                    help="Path to a Texmod .tpf mod to inject live (repeatable). Needs --game-exe, "
                         "same as the dev console -- D3D9 hooks must be in place before the game "
                         "creates its device.")
    ap.add_argument("--probe", default=None,
                    help="Console commands (;-separated) to run 30 s after the level loads, with "
                         "their output written to hooks.log. For tests that cannot see the screen.")
    ap.add_argument("--play-level", default=None,
                    help="Once a scene is up, load this level automatically. "
                         "Used by Mod Studio's Build & Play.")
    ap.add_argument("--process", default="ninja.exe")
    # When given, SPAWN the game under Frida (suspended) and install hooks BEFORE it runs,
    # then resume. Required for the dev console: its D3D/DirectInput hooks must be in place
    # before the game creates those devices (attaching after the fact misses them).
    ap.add_argument("--mp", default=None,
                    help="join a session server, as HOST:PORT -- this copy reports where it is "
                         "and is told where the other players are")
    ap.add_argument("--mp-no-actor-bodies", action="store_true",
                    help="do not use the level's actors as remote bodies. A level whose bodies are "
                         "PLACED (the editor's enemies) has actors that are on from the first frame "
                         "and drawn with a transform -- the only body that can be seen to move -- so "
                         "they are the default. A shipped level's squad members are not drawn until "
                         "their squad activates them, which is what this switch is for.")
    ap.add_argument("--mp-browse", action="store_true",
                    help="no server chosen yet: list them in game (console: `servers`, `join N`)")
    ap.add_argument("--mp-name", default="player",
                    help="the name this copy appears under in the session")
    ap.add_argument("--game-exe", default=None)
    ap.add_argument("--game-cwd", default=None)
    # Tolerate unknown flags (e.g. the launcher may pass --two-tables, which is not
    # implemented in this build): ignore them instead of crashing the whole hook script,
    # which would silently disable ALL runtime hooks.
    args, _unknown = ap.parse_known_args()

    if args.play_level:
        args.dev_console = True      # the load command lives in the console
    if args.mp or args.mp_browse:
        args.dev_console = True      # the level load and the browser both live in the console
    if not (args.fov or args.pov or args.nohud or args.c01_followers_display
            or args.grass_cutter or args.hiro_futo or args.dev_console or args.tpf):
        if args.mp or args.mp_browse or args.allow_second_instance or (args.copies or 1) > 1:
            pass            # renaming the shared names IS the job
        else:
            _log("Nothing enabled; exiting.")
            return

    enabled = [n for n, v in [("FOV", args.fov), ("POV", args.pov),
                              ("No-HUD", args.nohud),
                              ("TPF-inject", bool(args.tpf)),
                              ("C01-Followers-Display", args.c01_followers_display),
                              ("Grass-Cutter", args.grass_cutter),
                              ("Hiro-plays-Futo", args.hiro_futo),
                              ("Dev-Console", args.dev_console)] if v]
    _log(f"Runtime hooks: {', '.join(enabled)}")

    # spawn_pid is set when we spawn the game suspended (so hooks install before it runs).
    spawn_pid = None
    # Whether THIS launch must be windowed. Decided once, beside the main.ini write, and reused by
    # the agent's own enforcement -- asking `_game_already_running()` again after our first copy is
    # up would answer "yes" for a single-copy launch and wrongly force it into a window.
    windowed_required = False
    if args.game_exe:
        cwd = args.game_cwd or os.path.dirname(args.game_exe)
        try:
            # Fullscreen unless several copies are coming: one copy is how the game is played
            # and the console overlay is only usable there, while two fullscreen copies cannot
            # share a screen.
            _warn_frame_capture(cwd or os.path.dirname(args.game_exe), _log)
            if args.mp or args.mp_browse:
                # the page the game is about to read, with this moment's sessions on it
                _refresh_servers_page(cwd or os.path.dirname(args.game_exe), _log)
            # Windowed when THIS launch brings several copies, and also when one is already
            # running -- otherwise a second single-copy launch asks for fullscreen too and dies
            # with "unable to create device".
            _already = _game_already_running()
            _log("launch: copies=%s, another copy already running=%s, game dir=%s"
                 % (args.copies, _already, cwd or os.path.dirname(args.game_exe)))
            windowed_required = ((args.copies or 1) > 1) or _already
            _set_window_mode(cwd or os.path.dirname(args.game_exe), windowed_required, _log)
            spawn_pid = frida.spawn(args.game_exe, cwd=cwd)
            session = frida.attach(spawn_pid)
            _log(f"Spawned {os.path.basename(args.game_exe)} (pid {spawn_pid}), hooks install before it runs.")
        except Exception as e:
            _log(f"Spawn failed ({e}); launching normally + attaching.")
            spawn_pid = None
            try:
                subprocess.Popen([args.game_exe], cwd=cwd)
            except Exception:
                pass
    if spawn_pid is None:
        _log(f"Waiting for {args.process}...")
        try:
            session = wait_for_process(args.process)
        except Exception as e:
            _log(f"Attach failed: {e}")
            _log(traceback.format_exc())
            return
    _log("Attached.")

    # The polling loop below used to swallow every exception (including the one Frida raises once
    # the target process is gone), so this worker never noticed the game had closed and ran forever
    # in the background. session.on('detached', ...) is the actual signal for that; latch it here.
    game_gone = {"flag": False}
    def _release(cl, who):
        """Say goodbye for a copy that is gone. Never raises: this runs on frida's own thread,
        while something has just crashed, and an exception here would lose the log line that says
        what crashed."""
        if not cl:
            return
        try:
            had = getattr(cl, "pid", None)
            cl.leave()
            if had:
                _log("multiplayer: %s left the session (slot %s released)" % (who, had))
        except Exception as e:
            _log("multiplayer: could not release %s's slot: %s" % (who, e))

    def _exit_if_all_gone():
        """The worker outlives a crash only while a copy is still being played.

        Copy 1 going used to take the whole worker with it -- and with it the console, the session
        and the background-play hooks of a copy that was still on screen."""
        try:
            alive = [s for s in ([session] + list(extra_sessions)) if not s.is_detached]
        except Exception:
            alive = []
        if not alive:
            game_gone["flag"] = True
            _log("every copy has gone -- the worker is exiting.")

    def _on_detached(reason=None, *a):
        _log(f"Game process detached ({reason}).")
        _release(((_mp_hold or {}).get("client")) or _mp_cl, "copy 1")
        _exit_if_all_gone()
    session.on("detached", _on_detached)

    parts = [JS_HEADER, JS_GAME_KEYS]
    if (args.copies or 1) > 1:
        args.allow_second_instance = True
    # ⚠ Also for a SINGLE copy in a session: without the rename a second game refuses to start
    # beside one that is already running, which is why Join could only ever open one.
    if (args.allow_second_instance or (args.copies or 1) > 1 or args.mp or args.mp_browse):
        # EVERY shared name this game uses, not just the lock. ninja.exe creates its draw-thread
        # events with UNNAMESPACED names -- DrawStart, DrawUpdate, DrawEnd, DrawDebugBegin,
        # DrawDebugEnd, DrawExit -- and an unnamespaced name is shared by every process in the
        # session. So a second copy's main thread signals the FIRST copy's draw thread, which then
        # dispatches a command frame that is not its own: the object pointer in that frame is null
        # and ninja.exe+0xB8E11 ("mov eax,[ecx]" ahead of a virtual call) reads address 0. That is
        # the access violation that killed one copy 20-60 s in, whatever we tried about audio,
        # folders or focus. Found by logging named kernel objects, after the prototype PDB's
        # ZSynth/SignalCmdFrameProcessed and g_hCmdFrameProcessed named the shape: an event-driven
        # command queue. Objects in a namespace (Local, Global, Session) are Windows' own and are
        # left alone -- the game only opens those.
        parts.append(JS_SECOND_INSTANCE)
    if windowed_required:
        # ⚠ main.ini is not enough on its own -- see JS_FORCE_WINDOWED. The size matches
        # _set_window_mode's, so the enforced window is the one measured to keep both copies alive.
        parts.append(JS_FORCE_WINDOWED.replace("__FW_W__", "1280").replace("__FW_H__", "720"))
    if args.background_play or (args.copies or 1) > 1:
        # Two copies are pointless if only the focused one runs.
        parts.append(JS_BACKGROUND_PLAY)
    if args.mp or args.mp_browse:
        parts.append(JS_MP.replace("__MP_ACTOR_BODIES__",
                                   "false" if args.mp_no_actor_bodies else "true"))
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
    if args.dev_console:
        try:
            from dev_console import build_dev_console_js
            # Declared AHEAD of the console blob, so the console's own code can read it.
            if args.fast_input:
                parts.append("var DC_SKIP_DI_ENUM = true;")
            parts.append(build_dev_console_js())
        except Exception as e:
            _log(f"Dev console load failed: {e}")
    if args.tpf:
        parts.append(JS_TPF_INJECT)
    js = "\n".join(parts)
    _log("startup: agent script is %.0f KB" % (len(js) / 1024.0))

    _tc = time.time()
    try:
        script = session.create_script(js)
        _log("startup: %-22s %5.0f ms" % ("script compiled", (time.time() - _tc) * 1000.0))
    except Exception as e:
        _log(f"Frida script compile failed: {e}")
        _log(traceback.format_exc())
        return
    state = {"fov": 67.4, "dist": None, "hud": True}
    tpf_sources = {}   # hashHex -> raw .tpf source bytes, filled by _setup_tpf() below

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
        elif t == "tpf_need":
            # A live texture's hash matched one of our .tpf targets -- encode that target's source
            # image to THIS texture's own live dimensions/format (no offline database involved) and
            # hand the result back; see JS_TPF_INJECT's header comment for the full reactive
            # pipeline. DXT1/DXT5 textures get DXT1-encoded; anything else (small uncompressed
            # HUD/UI art like a crosshair -- the game never bothers DXT-compressing something that
            # tiny) gets raw-encoded to match the live pitch/format exactly.
            #
            # "hash" here is JS's hash+size composite key (reqKey), not the plain texmod hash --
            # the SAME texture hash can legitimately need a different-sized encode on a different
            # level, so JS caches request/answer by hash+size together; "srcHash" is the plain hash,
            # used only to look up which .tpf's source image to encode. Echo "hash" straight back.
            key, h, w, hgt, fmt, pitch = p.get("hash"), p.get("srcHash"), p.get("w"), p.get("h"), p.get("fmt"), p.get("pitch")
            try:
                tools_dir = _tools_dir()
                if tools_dir not in sys.path:
                    sys.path.insert(0, tools_dir)
                import texmod_inject as ti
                raw = tpf_sources.get(h)
                if raw is None:
                    _log(f"tpf: got a request for {h} but have no source for it (shouldn't happen)")
                elif fmt in (0x31545844, 0x35545844):   # DXT1, DXT5
                    dxt = ti.encode_for_dims(raw, w, hgt)
                    script.post({"type": "load_replacement", "hash": key}, data=dxt)
                    _log(f"tpf: encoded {h} -> {w}x{hgt} DXT1 ({len(dxt)} bytes) on live match")
                else:
                    enc = ti.encode_raw_for_dims(raw, w, hgt, pitch, fmt)
                    script.post({"type": "load_replacement", "hash": key}, data=enc)
                    _log(f"tpf: encoded {h} -> {w}x{hgt} raw fmt={fmt} pitch={pitch} "
                         f"({len(enc)} bytes) on live match")
            except Exception as e:
                _log(f"tpf: encode failed for {h} ({w}x{hgt} fmt={fmt}): {e}")
        elif t in ("dc_info", "dc_error"):
            _log(f"{'[ERR] ' if t == 'dc_error' else '[console] '}{p.get('msg')}")
        elif t == "dc_save":
            _update_user_save(p.get("key"), p.get("value"))   # persist console settings (e.g. fov)
            _log(f"[console] saved {p.get('key')}={p.get('value')}")
        elif t == "error":
            _log(f"[ERR] {p.get('msg')}")
    script.on("message", on_msg)

    def _post_autoexec():
        """A Mod Studio mod can ship console_autoexec.txt; it lands in the game folder when the launcher
        applies the mod. Hand it to the dev console, which runs it a few seconds after the level is up."""
        try:
            roots = []
            if args.game_exe:
                roots.append(os.path.dirname(os.path.abspath(args.game_exe)))
            if args.game_cwd:
                roots.append(os.path.abspath(args.game_cwd))
            roots.append(os.path.join(APP_DIR, "ModdedGame") if "APP_DIR" in globals() else os.getcwd())
            for r in roots:
                fp = os.path.join(r, "console_autoexec.txt")
                if os.path.isfile(fp):
                    with open(fp, "r", encoding="utf-8", errors="replace") as f:
                        txt = f.read()
                    script.post({"type": "autoexec", "text": txt})
                    _log(f"autoexec: sent {len(txt.splitlines())} line(s) from {fp}")
                    return
        except Exception as e:
            _log(f"autoexec send failed: {e}")

    def _post_daynight_mips():
        """daynight_night_mips.bin (a precomputed DXT1 mip chain: u32 levelCount, levelCount x u32
        sizes, then concatenated level bytes) ships beside dev_console.js in runtime/. Hand it to the
        console once so `daynight night` has art ready to swap in the instant C01's sky draws."""
        try:
            fp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "daynight_night_mips.bin")
            if not os.path.isfile(fp):
                return
            with open(fp, "rb") as f:
                raw = f.read()
            n = struct.unpack_from("<I", raw, 0)[0]
            sizes = list(struct.unpack_from(f"<{n}I", raw, 4))
            blob = raw[4 + 4 * n:]
            script.post({"type": "daynight_mipdata", "levels": n, "sizes": sizes}, data=blob)
            _log(f"daynight: sent {n} mip levels ({len(blob)} bytes) from {fp}")
        except Exception as e:
            _log(f"daynight mip send failed: {e}")

    def _setup_tpf():
        """Decrypt each --tpf's replacement image(s) into tpf_sources (no offline dimension lookup
        needed at all -- see JS_TPF_INJECT's header comment) and hand the hook just the target hash
        set via 'set_targets'. The actual per-hash encode happens reactively in on_msg's 'tpf_need'
        handler, once the live game creates a texture that matches.

        texmod_inject/tpf_reader/import_tex are only reachable via PyInstaller hiddenimports once
        frozen (no real Tools/ folder ships with a release build), so this is imported the same
        __file__-relative-safe way on_msg's tpf_need handler does."""
        try:
            tools_dir = _tools_dir()
            if tools_dir not in sys.path:
                sys.path.insert(0, tools_dir)
            import texmod_inject as ti
        except Exception as e:
            _log(f"tpf: couldn't load texmod_inject ({e}) -- Tools_dir={_tools_dir()}")
            return
        sources = ti.load_tpf_sources(args.tpf, _log)
        tpf_sources.update(sources)
        script.post({"type": "set_targets", "hashes": list(sources.keys())})
        _log(f"tpf: watching {len(sources)} target hash(es) from {len(args.tpf)} .tpf file(s)")

    # EVERY MILLISECOND HERE IS A MILLISECOND WITH NO WINDOW. The game is suspended until
    # frida.resume below, so only work the hooks actually need goes before it; the rest waits.
    _t0 = time.time()

    def _step(what, t):
        _log("startup: %-22s %5.0f ms" % (what, (time.time() - t) * 1000.0))
        return time.time()

    # Each COPY is its own player with its own slot, so the bridge is started per script. One
    # worker owns every copy (two workers kill each other's game), which is why this lives here
    # rather than in a process of its own.
    # ⚠ BEFORE script.load(), not after: a message handler added afterwards does not get what the
    # agent is already sending. That was the bug behind "it joined but nobody moved" -- the slots
    # stayed alive (the keepalive is on this side) while not one position was forwarded.
    if args.mp or args.mp_browse:
        _game_dir = (args.game_cwd or (os.path.dirname(args.game_exe) if args.game_exe else None))
        _mp_cl = None
        if args.mp:
            _mp_tgt = _mp_target(args.mp)
            if _mp_tgt:
                _mp_cl = start_mp(script, _mp_tgt[0], _mp_tgt[1], args.mp_name or "player",
                                  _log, game_dir=_game_dir)
                _log("multiplayer: copy 1 joins %s:%d as '%s'"
                     % (_mp_tgt[0], _mp_tgt[1], args.mp_name or "player"))
            else:
                _log("multiplayer: --mp %r is not HOST:PORT, so no session was joined" % args.mp)
        # ALWAYS: publishes the server list for the console and listens for a menu pick. A copy
        # that launched straight into a session had neither, so picking a server from the game menu
        # did nothing -- which is what "still not working" was.
        _mp_hold = start_browser(script, args.mp_name or "player", _log, joined_client=_mp_cl,
                      game_dir=_game_dir)
        _log("multiplayer: copy 1 can pick a server in game (menu > Servers, or `servers`)")

    try:
        script.load()
        _t0 = _step("hooks installed", _t0)
        if args.tpf:
            # This one DOES belong before the game runs: the injector has to know its target
            # hashes before the game creates its first texture.
            _setup_tpf()
            _t0 = _step("tpf targets", _t0)
    except Exception as e:
        _log(f"Script load failed: {e}")
        _log(traceback.format_exc())
        if spawn_pid is not None:
            try: frida.resume(spawn_pid)   # don't leave the game suspended
            except Exception: pass
        return
    if spawn_pid is not None:
        try:
            frida.resume(spawn_pid)
            _log("Game resumed (hooks in place).")
        except Exception as e:
            _log(f"Resume failed: {e}")
    # MORE COPIES, from this worker. Two workers cannot each spawn one -- frida's device is shared
    # and the second spawn takes the first worker's game with it (measured: the first died at +26 s
    # the moment the second started). Each copy gets the same agent, so each renames its own names.
    extra_sessions = []
    _spawned_pids = []
    # ⚠ Scene maps must reach EVERY copy. They used to go to `api` alone (the primary copy), so a
    # second copy did not know which folder a custom level lives in and bounced off its own load.
    _scene_maps = {}            # name -> rows, filled by the setup below
    _extra_apis = []            # each extra copy's exports, registered as it starts
    if args.game_exe and (args.copies or 1) > 1:
        for n in range(2, (args.copies or 1) + 1):
            try:
                pid2 = frida.spawn(args.game_exe,
                                   cwd=args.game_cwd or os.path.dirname(args.game_exe))
                s2 = frida.attach(pid2)
                sc2 = s2.create_script(chr(10).join(parts))
                sc2.on("message", on_msg)
                _extra_apis.append(sc2.exports_sync)
                for _what, _rows in list(_scene_maps.items()):
                    try:
                        getattr(sc2.exports_sync, _what)(_rows)
                        _log("  Copy %d: %s (%d row(s))" % (n, _what, len(_rows)))
                    except Exception as _e:
                        _log("  Copy %d: %s failed: %s" % (n, _what, _e))
                if args.mp or args.mp_browse:
                    nm = "%s %d" % (args.mp_name or "player", n)
                    _tgt = _mp_target(args.mp) if args.mp else None
                    _cl = None
                    if _tgt:
                        _cl = start_mp(sc2, _tgt[0], _tgt[1], nm, _log,
                                       load_delay=12.0 * (n - 1), game_dir=_game_dir)
                        _log("multiplayer: copy %d joins as '%s'" % (n, nm))
                    _hold = start_browser(sc2, nm, _log, load_delay=12.0 * (n - 1),
                                          joined_client=_cl, game_dir=_game_dir)
                sc2.load()
                frida.resume(pid2)

                def _watch(n_, pid_, hold_, cl_):
                    # frida inspects the callback's signature: exactly (reason, crash), no defaults
                    def _gone(reason, crash):
                        _log("Copy %d (pid %d) ended: %s%s"
                             % (n_, pid_, reason, (" CRASH: %s" % crash) if crash else ""))
                        # ⚠ LET GO OF THE SLOT. The keepalive lives in THIS process, so without
                        # this the server is told every half second that a crashed copy is still
                        # playing -- for ever, since its five-second timeout never gets a chance.
                        _release(((hold_ or {}).get("client")) or cl_,
                                 "copy %d (pid %d)" % (n_, pid_))
                        _exit_if_all_gone()
                    return _gone
                s2.on("detached", _watch(n, pid2, _hold, _cl))
                extra_sessions.append(s2)
                _spawned_pids.append(pid2)
                _log("Copy %d started (pid %d)." % (n, pid2))
            except Exception as e:
                _log("Copy %d could not be started: %s" % (n, e))
        # in a thread: it waits for the windows to exist, and must not hold up the worker
        threading.Thread(target=_place_copies,
                         args=([spawn_pid] + list(_spawned_pids), _log), daemon=True).start()

    # How much the input scan costs on THIS machine. Measured once and remembered: the launcher
    # reads it to tell the user whether skipping it is saving them anything. In a daemon thread
    # after the resume, so it cannot delay the game even though the call itself may block for
    # tens of seconds.
    try:
        # read the save file here: `saved` is not loaded until later in this function
        if (_load_user_save() or {}).get("input_scan_ms") is None:
            def _probe():
                ms = measure_input_scan()
                if ms is not None:
                    _update_user_save("input_scan_ms", ms)
                    _log("  input scan: %.1f s on this PC%s" % (
                        ms / 1000.0,
                        "  (skipped at startup)" if args.fast_input else "  (not skipped)"))
            threading.Thread(target=_probe, daemon=True).start()
    except Exception as e:
        _log(f"  input scan probe failed: {e}")

    # ...and the rest, now that the window is on its way up. The autoexec does not run until the
    # level is up anyway, and the 2.8 MB of night mips are not wanted until `daynight night`.
    try:
        _t0 = time.time()
        _post_autoexec()
        _t0 = _step("autoexec (after resume)", _t0)
        if args.dev_console:
            _post_daynight_mips()
            _step("night mips (after resume)", _t0)
    except Exception as e:
        _log(f"post-resume setup failed: {e}")
    api = script.exports_sync if hasattr(script, "exports_sync") else script.exports
    handlers = {}

    if args.dev_console:
        # The dev console is an INTERNAL D3D9 overlay drawn inside the game's own frame
        # (see dev_console.js) — no separate window, so nothing to create here.
        _log("  Dev console: internal overlay (C = open, Esc = close, all in-game)")
        if args.fps_overlay:
            # Drawn by dev_console.js with its own ID3DXFont — deliberately NOT DXVK_HUD, which
            # only exists when DXVK is installed (and native D3D9 measured better for this game).
            try:
                api.dc_set_fps_overlay(int(args.fps_overlay))
                _log(f"  FPS overlay: level {args.fps_overlay}")
            except Exception as e:
                _log(f"  FPS overlay failed: {e}")
        # Re-apply persisted console settings from globalUserSaveFile (applies in-level).
        saved = _load_user_save()
        # Effect-shader brightness must be armed BEFORE the game creates its shaders: they are
        # created once and cached, so arming from the console later can never affect them.
        try:
            fx = saved.get("effect_boost")
            if fx and abs(float(fx) - 1.0) > 1e-6:
                r = api.dc_set_fx_patch(float(fx))
                _log(f"  Effect brightness armed x{r.get('factor')} (applies as shaders are created)")
        except Exception as e:
            _log(f"  effect boost arm failed: {e}")
        # Entity-lighting presets, shared with the launcher's SHADERS tab. The console owns the
        # slider values; this just hands it the stored set and which one (if any) is selected.
        # The console only deals in {name: values}; the author metadata stays in the file, so the
        # stored presets are unwrapped on the way in and re-merged on the way back out.
        try:
            store = _load_presets()
            presets = {k: (v.get("values") or {}) for k, v in (store.get("presets") or {}).items()}
            active = store.get("active")
            # shading can be left ON with no preset selected, so its state travels separately
            open_flag = saved.get("shading_on")
            if presets or active or open_flag is not None:
                payload = {"presets": presets, "active": active,
                           "authors": {k: {"author": v.get("author") or "",
                                           "modified_by": v.get("modified_by") or ""}
                                       for k, v in (store.get("presets") or {}).items()},
                           "me": _author_name()}
                if isinstance(open_flag, bool):
                    payload["open"] = open_flag
                r = api.dc_set_entity_presets(payload)
                _log(f"  Entity lighting: {r.get('count', 0)} preset(s), active = {r.get('active')}"
                     f", shading {'on' if r.get('open') else 'off'}")
        except Exception as e:
            _log(f"  entity preset restore failed: {e}")
        # player-position readout: the offset found by `player position scan`, plus its toggle
        try:
            ppo, ppon = saved.get("player_pos_off"), saved.get("player_pos_overlay")
            if ppo or ppon or saved.get("player_marks"):
                r = api.dc_set_player_pos({"off": ppo or 0, "on": bool(ppon),
                                           "marks": saved.get("player_marks") or {},
                                           "via": saved.get("player_pos_via"),
                                           "slot": saved.get("player_pos_slot")})
                _log(f"  Player position: offset={r.get('off')} overlay={'on' if r.get('on') else 'off'}")
        except Exception as e:
            _log(f"  player position restore failed: {e}")
        # Baked platform: hand the console its EXACT position so collision registration can find
        # it without a memory scan (a scan cost 26s by vtable / 4.7s by position -- that was the
        # "freeze after loading"). Rounding these floats breaks the match silently.
        pp = saved.get("platform_pos")
        if pp and len(pp) == 3:
            try:
                api.dc_run_cmd("spawn platform %.7f %.7f %.7f %d"
                               % (pp[0], pp[1], pp[2], saved.get("platform_prim", 14219)))
                _log("  Baked platform at %s (fast lookup armed)" % ([round(v) for v in pp],))
            except Exception as e:
                _log(f"  platform_pos restore failed: {e}")
        # A SPAWN POINT IS NOT RESTORED. It used to be, and a point set in some earlier session then
        # teleported the player 400ms into every level load, for good: hers sat at y 2205 over a
        # terrain at 2105, so every load began with a hundred-unit drop that reads as a jump. The
        # point is a within-session convenience -- land back on your test spot after a restart -- so
        # it is kept for the session that sets it and not carried across launches. `spawn point`
        # still sets one, `spawn point off` still clears it, and the saved value is left alone so
        # nothing is lost.
        sp = saved.get("spawn_point")
        if sp and len(sp) == 3:
            _log("  Spawn point from a previous session NOT applied (%s)."
                 " Set one with `spawn point` if you want it." % ([round(v) for v in sp],))

        # The menu's borrowed scene slots: the launcher writes custom_levels_menu.json beside the
        # game when the Custom levels button is on, and each row says which shipped slot stands in
        # for which custom level. Without this the entry resolves to the real chapter.
        try:
            roots = []
            if args.game_exe:
                roots.append(os.path.dirname(os.path.abspath(args.game_exe)))
            if args.game_cwd:
                roots.append(os.path.abspath(args.game_cwd))
            mf = next((os.path.join(r, "custom_levels_menu.json") for r in roots
                       if os.path.isfile(os.path.join(r, "custom_levels_menu.json"))), None)
            if mf:
                with open(mf, encoding="utf-8") as fh:
                    rows = json.load(fh)
                if rows:
                    api.dc_set_menu_scenes(rows)
                    _scene_maps["dc_set_menu_scenes"] = rows
                    for _ex in list(_extra_apis):
                        try:
                            _ex.dc_set_menu_scenes(rows)
                        except Exception:
                            pass
                    _log("  Menu scenes: %s" % ", ".join(
                        "%s -> %s" % (r.get("donor"), r.get("level")) for r in rows))
        except Exception as e:
            _log(f"  menu scenes failed: {e}")

        # Tell the console which custom scenes exist, and WHERE. A scene's folder is an internal id
        # that is no longer derived from its name, so the console cannot work the path out on its
        # own -- without this map `load scene1` would look in the wrong folder.
        try:
            import re as _re
            gdir = os.path.dirname(args.game_exe) if args.game_exe else None
            loc = os.path.join(gdir, "Scenes", "Locations") if gdir else None
            found = []
            if loc and os.path.isdir(loc):
                for code in sorted(os.listdir(loc)):
                    if _re.match(r"^C\d\d$", code, _re.I):          # shipped chapters
                        continue
                    d = os.path.join(loc, code)
                    if not os.path.isdir(d):
                        continue
                    for f in sorted(os.listdir(d)):
                        if f.lower().endswith(".zip"):
                            stem = os.path.splitext(f)[0]
                            found.append({"n": stem,
                                          "p": "Locations" + chr(92) + code + chr(92)
                                               + stem + ".gms"})
            if found:
                def _push(items=list(found)):
                    # ⚠ Not 20 s any more when a session is involved: a copy that is asked to load
                    # a custom level before this arrives guesses the folder and refuses the load.
                    time.sleep(2.0 if (args.mp or args.mp_browse) else 20.0)
                    _scene_maps["dc_set_custom_levels"] = items
                    try:
                        api.dc_set_custom_levels(items)
                        _log("  Custom scenes: %s" % ", ".join(x["n"] for x in items))
                    except Exception as e:
                        _log(f"  custom scene list failed: {e}")
                    for _ex in list(_extra_apis):      # every copy, not just the first
                        try:
                            _ex.dc_set_custom_levels(items)
                            _log("  Custom scenes sent to another copy")
                        except Exception as e:
                            _log(f"  custom scene list failed for a copy: {e}")
                threading.Thread(target=_push, daemon=True).start()
        except Exception as e:
            _log(f"  custom scene scan failed: {e}")

        # Props the level editor placed. Their collision data is right in the file, but it is baked
        # against where each host prop was AUTHORED -- moving the entity leaves the registration
        # behind. Registering them on the main room's dynamic tree, exactly as the baked platform
        # is, makes them solid wherever they were dropped.
        if getattr(args, "solid_prims", None):
            prims = [int(x) for x in str(args.solid_prims).split(",") if x.strip().isdigit()]
            if prims:
                def _push_solid(items=list(prims)):
                    # ARM IT BEFORE THE LEVEL LOADS. This used to wait 20 seconds, and the console
                    # only catches a prop's geometry while its level is loading -- so a level that
                    # came up inside those 20 s was never caught and its props stayed walk-through.
                    # Retried until the console answers, then pushed once more in case the first
                    # landed before the RPC was up (the list merges now, so a second push is free).
                    for attempt in range(90):
                        try:
                            api.dc_set_solid_prims(items)
                            _log("  Placed props to solidify: %s%s" % (items,
                                 "" if attempt == 0 else " (after %d retries)" % attempt))
                            break
                        except Exception as e:
                            if attempt == 89:
                                _log(f"  solid prim list failed: {e}")
                            time.sleep(1.0)
                    time.sleep(25.0)
                    try:
                        api.dc_set_solid_prims(items)
                    except Exception:
                        pass
                threading.Thread(target=_push_solid, daemon=True).start()

        # Build & Play: drop straight into the scene being edited. WAIT for a scene to exist first --
        # `load` calls ChangeLevel, and calling that during startup, before the game has built one,
        # takes it down. dc_scene_ready reports the engine's own main-room pointer, which stays null
        # until a scene has finished loading.
        if args.play_level:
            def _autoload(name=args.play_level):
                deadline = time.time() + 120
                while time.time() < deadline:
                    try:
                        if (api.dc_scene_ready() or {}).get("ready"):
                            break
                    except Exception:
                        pass
                    time.sleep(0.5)
                else:
                    _log("  Build & Play: no scene after 120s, loading %s anyway" % name)
                time.sleep(1.0)
                try:
                    api.dc_run_cmd("load %s" % name)
                    _log("  Build & Play: loading %s" % name)
                except Exception as e:
                    _log(f"  Build & Play load failed: {e}")
                if args.probe:
                    time.sleep(30.0)             # the level is up and the actors have settled
                    for cmd in [c.strip() for c in args.probe.split(";") if c.strip()]:
                        wait, until = 10.0, None  # "cmd@60" waits 60 s; "cmd@until:found" polls
                        if "@" in cmd:
                            cmd, w = cmd.rsplit("@", 1)
                            if w.startswith("until:"):
                                until = w[6:]
                            else:
                                try:
                                    wait = float(w)
                                except ValueError:
                                    cmd = cmd + "@" + w
                        try:
                            ret = api.dc_run_cmd(cmd)
                            _log("  [probe] %s -> %s" % (cmd, ret))
                            if until:
                                t0 = time.time()   # a frame-incremental scan takes as long as it takes
                                while time.time() - t0 < 240:
                                    time.sleep(3.0)
                                    if any(until in str(l) for l in (api.dc_tail(30) or [])):
                                        break
                                time.sleep(2.0)
                            else:
                                time.sleep(wait)
                            for line in (api.dc_tail(400) or []):
                                _log("  [probe] " + str(line))
                        except Exception as e:
                            _log(f"  probe {cmd!r} failed: {e}")
            threading.Thread(target=_autoload, daemon=True).start()

        if saved.get("fov") is not None:
            try:
                api.dc_apply_fov(float(saved["fov"]))
                _log(f"  Restored saved fov = {saved['fov']}")
            except Exception as e:
                _log(f"  fov restore failed: {e}")
        if saved.get("pov") is not None:
            try:
                api.dc_apply_pov(float(saved["pov"]))
                _log(f"  Restored saved pov = {saved['pov']}")
            except Exception as e:
                _log(f"  pov restore failed: {e}")
        if saved.get("camera") is not None:
            try:
                api.dc_apply_camera(saved["camera"])
                _log(f"  Restored saved camera = {saved['camera']}")
            except Exception as e:
                _log(f"  camera restore failed: {e}")
        if saved.get("binds"):
            try:
                r = api.dc_apply_binds(saved["binds"])
                _log(f"  Restored {r.get('count', 0)} key bind(s)")
            except Exception as e:
                _log(f"  binds restore failed: {e}")
        if saved.get("daynight") is not None:
            try:
                api.dc_apply_daynight(saved["daynight"])
                _log(f"  Restored saved daynight = {saved['daynight']}")
            except Exception as e:
                _log(f"  daynight restore failed: {e}")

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
        while not game_gone["flag"]:
            try:
                for key in api.poll_keys():
                    fn = handlers.get(key)
                    if fn:
                        fn()
            except Exception as e:
                # A dead session surfaces here too (poll_keys throws) if the 'detached' event is
                # ever delayed/missed -- treat any error once the game's gone as exit, not "retry".
                if game_gone["flag"] or session.is_detached:
                    break
                _log(f"poll error (ignored): {e}") if os.environ.get("MNM_DEBUG") else None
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
