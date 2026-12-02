"""Prove the input-scan fix on a throwaway process, never on the game.

Where the 40 seconds go, measured device by device: five HID collections of a Corsair keyboard
answer CreateFile and HidD_GetAttributes in 0 ms but block for five seconds each on
HidD_GetProductString. DirectInput asks for a product AND a manufacturer string per device while it
builds the device list, so ~10 s per collection -- the whole startup.

So the fix is NOT to cut the enumeration short. That is what killed the game twice: it uses the
list. The fix is to let the enumeration complete and fail only the two NAME lookups, which costs a
display name (DirectInput falls back to the registry description) and nothing else.

This test runs the SHIPPED code -- the text between the HID-NAME-STUB markers in
magic mod launcher/dev/runtime/dev_console.js -- in a child process that calls the same
IDirectInput8::EnumDevices the game calls:

    child   create DirectInput + enumerate        -> baseline ms, device list
    parent  attach, inject the shipped block
    child   create DirectInput again + enumerate  -> hooked ms, device list

and asserts the time collapses, the device list is IDENTICAL, and the child is alive afterwards.
The child is 64-bit where the game is 32-bit, which is exactly why the block picks its abi.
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
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DC = os.path.join(_app_dir("magic mod launcher"), "dev", "runtime", "dev_console.js")

CHILD = r'''
import ctypes, json, os, sys, time
from ctypes import wintypes

class GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort),
                ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]

class INST(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("guidInstance", GUID), ("guidProduct", GUID),
                ("dwDevType", wintypes.DWORD), ("inst", ctypes.c_char * 260),
                ("prod", ctypes.c_char * 260), ("guidFF", GUID),
                ("usagePage", wintypes.WORD), ("usage", wintypes.WORD)]

k32 = ctypes.WinDLL("kernel32.dll")
k32.GetModuleHandleW.restype = ctypes.c_void_p
di = ctypes.WinDLL("dinput8.dll")
ctypes.WinDLL("hid.dll")                      # loaded up front so the block can find it
create = di.DirectInput8Create
create.restype = ctypes.c_long
create.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(GUID),
                   ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
IID = GUID(0xBF798030, 0x483A, 0x4DA2,
           (ctypes.c_ubyte * 8)(0xAA, 0x99, 0x5D, 0x64, 0xED, 0x36, 0x97, 0x00))
CB = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.POINTER(INST), ctypes.c_void_p)

def scan():
    """Create an IDirectInput8 and enumerate, the way the game does at startup."""
    pdi = ctypes.c_void_p()
    hr = create(k32.GetModuleHandleW(None), 0x0800, ctypes.byref(IID), ctypes.byref(pdi), None)
    assert hr == 0 and pdi, "DirectInput8Create 0x%08x" % (hr & 0xffffffff)
    vt = ctypes.cast(pdi, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    enum = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.DWORD, CB,
                              ctypes.c_void_p, wintypes.DWORD)(vt[4])
    seen = []
    def cb(i, _c):
        try:
            c = i.contents
            g = c.guidInstance
            seen.append(["%08X-%04X-%04X-%s" % (g.d1, g.d2, g.d3,
                                                bytes(bytearray(g.d4)).hex()),
                         c.prod.decode("latin1", "replace").strip("\x00")])
        except Exception:
            seen.append(["?", "?"])
        return True
    t0 = time.time()
    enum(pdi, 0, CB(cb), None, 0)             # DI8DEVCLASS_ALL
    return int((time.time() - t0) * 1000), seen

out, go = sys.argv[1], sys.argv[2]
ms, devs = scan()
open(out, "w").write(json.dumps({"phase": "before", "ms": ms, "devs": devs}) + "\n")
while not os.path.exists(go):                 # the parent injects the block here
    time.sleep(0.05)
time.sleep(0.3)
ms2, devs2 = scan()
open(out, "a").write(json.dumps({"phase": "after", "ms": ms2, "devs": devs2}) + "\n")
time.sleep(1.5)                               # still alive a moment later?
ms3, devs3 = scan()                           # and a second enumeration still behaves
open(out, "a").write(json.dumps({"phase": "again", "ms": ms3, "devs": devs3}) + "\n")
'''


def shipped_block():
    """The text between the HID-NAME-STUB markers in dev_console.js."""
    src = io.open(DC, encoding="utf-8").read()
    m = re.search(r"/\* HID-NAME-STUB:BEGIN \*/(.*?)/\* HID-NAME-STUB:END \*/", src, re.S)
    assert m, "the HID-NAME-STUB markers are gone from dev_console.js"
    return m.group(1)


def harness_js(block):
    """What dev_console gives the block: DC_SKIP_DI_ENUM, S, log, PS and idi."""
    return """
var PS = Process.pointerSize;
var S = {};
var DC_SKIP_DI_ENUM = true;
function log(m) { send({ log: String(m) }); }
var dm = Process.getModuleByName('dinput8.dll');
Interceptor.attach(dm.getExportByName('DirectInput8Create'), {
  onEnter: function (a) { this.ppv = a[3]; },
  onLeave: function () {
    try {
      if (S.seen) return;           // the block only needs the first instance
      S.seen = 1;
      var idi = this.ppv.readPointer();
      if (idi.isNull()) { S.seen = 0; return; }
%s
      send({ armed: 1 });
    } catch (e) { send({ log: 'harness: ' + e }); }
  },
});
send({ ready: 1 });
""" % block


def main():
    try:
        import frida
    except ImportError:
        print("SKIP: frida is not importable here")
        return 0
    block = shipped_block()
    d = tempfile.mkdtemp()
    child_py = os.path.join(d, "child.py")
    out = os.path.join(d, "out.jsonl")
    go = os.path.join(d, "go")
    io.open(child_py, "w", encoding="utf-8").write(CHILD)
    p = subprocess.Popen([sys.executable, child_py, out, go])
    print("child %d enumerating unhooked (this is the slow one)..." % p.pid)

    def lines():
        if not os.path.exists(out):
            return []
        return [json.loads(l) for l in io.open(out) if l.strip()]

    def wait_for(phase, limit=180):
        t0 = time.time()
        while time.time() - t0 < limit:
            for l in lines():
                if l["phase"] == phase:
                    return l
            if p.poll() is not None:
                return None
            time.sleep(0.2)
        return None

    before = wait_for("before")
    assert before, "the baseline enumeration never finished (child alive: %s)" % (p.poll() is None)
    print("   unhooked: %5.1f s, %d devices" % (before["ms"] / 1000.0, len(before["devs"])))

    session = frida.attach(p.pid)
    script = session.create_script(harness_js(block))
    logs, errs, state = [], [], {}

    def on_message(m, _data):
        if m.get("type") == "error":
            errs.append(m.get("description") or m)
            return
        pl = m.get("payload") or {}
        if "log" in pl:
            logs.append(pl["log"])
        state.update({k: v for k, v in pl.items() if k != "log"})

    script.on("message", on_message)
    script.load()
    time.sleep(0.4)
    io.open(go, "w").write("go")

    after = wait_for("after")
    again = wait_for("again", 60)
    for e in errs:
        print("   script error: %s" % e)
    for l in logs:
        print("   console: %s" % l)
    try:
        session.detach()
    except Exception:
        pass

    fails = []
    if errs:
        fails.append("the shipped block raised: %s" % errs[0])
    if not after:
        fails.append("the hooked enumeration never finished -- the child died")
    if not state.get("armed"):
        fails.append("the block never ran to the end")
    if after:
        print("   hooked:   %5.1f s, %d devices" % (after["ms"] / 1000.0, len(after["devs"])))
        if after["ms"] > 2000:
            fails.append("the hooked enumeration still took %d ms" % after["ms"])
        if before["ms"] > 3000 and after["ms"] > before["ms"] / 4:
            fails.append("the enumeration did not get appreciably faster")
        b = [x[0] for x in before["devs"]]
        a = [x[0] for x in after["devs"]]
        if b != a:
            fails.append("the device list CHANGED: %d device(s) -> %d" % (len(b), len(a)))
        for x in before["devs"]:
            same = [y for y in after["devs"] if y[0] == x[0]]
            if same and same[0][1] != x[1]:
                print('   name fell back: "%s" -> "%s"' % (x[1], same[0][1]))
    if not again:
        fails.append("the process did not survive to a second enumeration")
    elif again["ms"] > 2000:
        fails.append("a later enumeration took %d ms -- the stubs did not stay armed" % again["ms"])
    try:
        p.wait(timeout=30)
    except Exception:
        p.kill()

    if fails:
        for f in fails:
            print("FAIL: %s" % f)
        return 1
    print("PASS: %d devices still enumerated, %.1f s -> %.1f s (and %.1f s again), process alive"
          % (len(after["devs"]), before["ms"] / 1000.0, after["ms"] / 1000.0,
             again["ms"] / 1000.0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
