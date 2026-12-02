"""Catch exactly where the game crashes when loading a level with a hammer-mesh mod applied.
Spawns ninja.exe under Frida with a global exception handler (the same pattern proven in
auto_test_level.py) and just logs crash context (pc/eax/ecx/esp/ebp + a small disassembly-adjacent
read) instead of guessing from static analysis.
"""
import frida, time, os

GAME = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev/ModdedGame/ninja.exe"
CWD  = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev/ModdedGame"
BASE = r"%USERPROFILE%\AppData\Local\Temp\claude\f--SteamLibrary-steamapps-common-mini-claude\live"
OUT  = os.path.join(BASE, "crash_out.txt")

JS = r"""
'use strict';
Process.setExceptionHandler(function(d){
    var ctx = d.context;
    var msg = {
        t: 'crash',
        type: d.type,
        address: d.address ? d.address.toString() : null,
        pc: ctx.pc.toString(),
        sp: ctx.sp.toString(),
        eax: ctx.eax ? ctx.eax.toString() : null,
        ecx: ctx.ecx ? ctx.ecx.toString() : null,
        edx: ctx.edx ? ctx.edx.toString() : null,
        ebx: ctx.ebx ? ctx.ebx.toString() : null,
        ebp: ctx.ebp ? ctx.ebp.toString() : null,
        esp: ctx.esp ? ctx.esp.toString() : null,
        esi: ctx.esi ? ctx.esi.toString() : null,
        edi: ctx.edi ? ctx.edi.toString() : null,
    };
    try {
        var m = Process.findModuleByAddress(ctx.pc);
        if (m) { msg.module = m.name; msg.offset = ctx.pc.sub(m.base).toString(); }
    } catch (e) {}
    try {
        var bytes = ctx.pc.readByteArray(32);
        msg.bytes_at_pc = Array.from(new Uint8Array(bytes)).map(function(b){return b.toString(16).padStart(2,'0');}).join(' ');
    } catch (e) {}
    send(msg);
    return false;
});
send({t:'info', m:'exception handler installed'});
"""


def main():
    os.makedirs(BASE, exist_ok=True)
    out = open(OUT, "w", encoding="utf-8")
    def log(m):
        out.write(str(m) + "\n"); out.flush(); print(m, flush=True)

    pid = frida.spawn([GAME], cwd=CWD)
    s = frida.attach(pid)
    sc = s.create_script(JS)
    def on_msg(m, data):
        if m.get("type") != "send":
            log("  " + str(m)); return
        log(str(m.get("payload")))
    sc.on("message", on_msg)
    sc.load(); frida.resume(pid)
    log("spawned + exception handler armed. Load into a level now.")

    t0 = time.time()
    while time.time() - t0 < 1800:
        time.sleep(1)
    try: s.detach()
    except Exception: pass
    out.close()


if __name__ == "__main__":
    main()
