"""LIVE Texmod-style injection: spawn the game, load .tpf mod(s) from mods/, and swap textures in
real time by hash — same technique Texmod/OpenTexMod use, built natively via this project's own
Frida infrastructure (no OpenTexMod binaries/GUI needed). See project_mini_ninjas_texmod_tpf.md for
the full format/algorithm writeup and how each piece was verified.

Fully reactive/live pipeline (no offline per-game database required — matches how real Texmod
itself works, and covers ANY texture, not just ones an offline scanner happened to find):
  1. Tools/tpf_reader.read_tpf() decrypts each .tpf -> {hash: {filename, data}} (data = the
     original replacement PNG/DDS bytes, untouched). load_tpf_sources() does this for every --tpf
     up front; the target hash set alone (no image data yet) is handed to the JS hook via a
     'set_targets' message.
  2. JS hooks the fixed D3D9 vtable slots (CreateTexture=23, LockRect=19, UnlockRect=20 -- same for
     every D3D9 game, no game-specific RE needed). The first time (and only the first time — see
     `hashedTex`) any given texture object is unlocked, it's hashed (fast table-based CRC32,
     mathematically identical to Texmod's own bit-shift version) using dimensions read straight off
     that texture's own CreateTexture call — no lookup table needed for this part at all.
  3. If the live hash matches one of the target hashes, JS sends `tpf_need` (hash + live w/h) back
     to Python, which calls encode_for_dims() to decode+resize+DXT1-encode the matching .tpf source
     to those exact dimensions and posts the result back as `load_replacement`.
  4. JS applies it immediately if the texture gets locked again later, AND proactively re-Locks the
     original texture object once (via NativeFunction calls to the same LockRect/UnlockRect the
     game itself uses) to patch it right away — most level textures are uploaded once and never
     touched again, so waiting for a second natural lock would usually mean it never applies.

Tools/tpf_hash_db.py's offline per-game hash->dims database (built by scanning all 22 levels' own
TEX data) still exists but is no longer required by the live path above; it's kept only as a
convenience for build_replacement_table()'s quick standalone CLI check.

Usage: python Tools/texmod_inject.py <mod.tpf> [<mod2.tpf> ...]
"""
import frida, time, os, sys, io, json

sys.path.insert(0, os.path.dirname(__file__))
import tpf_reader as TR
import import_tex as IT
from PIL import Image

GAME = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev/ModdedGame/ninja.exe"
CWD  = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev/ModdedGame"
BASE = r"%USERPROFILE%\AppData\Local\Temp\claude\f--SteamLibrary-steamapps-common-mini-claude\live"
OUT  = os.path.join(BASE, "texmod_inject_out.txt")

HASH_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "Temp", "tpf_hash_db.json")


def load_hash_db(path=None):
    """{hash_int: (live_w, live_h)} from the offline database (Tools/tpf_hash_db.py). Run that
    script first if this file doesn't exist yet. `path` lets a caller (runtime_hooks.py, which has
    its own proven frozen-exe-safe data-file resolution — see daynight_night_mips.bin — since a
    module bundled only via hiddenimports has no reliable __file__-relative path once frozen)
    hand in an already-resolved location instead of relying on this file's own __file__."""
    path = path or HASH_DB_PATH
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    return {int(hh, 16): (rec["live_w"], rec["live_h"]) for hh, rec in raw.items()}


def load_tpf_sources(tpf_paths, log):
    """{hashHexStr: raw_source_bytes} -- just decrypts each .tpf's replacement image(s), no PIL/DXT
    work and no offline dimension lookup. This is the real Texmod approach (see
    project_mini_ninjas_texmod_tpf.md): the live hook hashes textures as the game creates them, so
    the *live* CreateTexture call already tells us the width/height for a match -- no pre-built
    per-game hash->dims database is needed at all, only the .tpf's own target hashes. That means
    this also covers textures the offline scanner never sees (HUD/UI art, anything not stored in a
    level's own TEX chunks), not just in-world meshes/materials."""
    sources = {}
    for tpf_path in tpf_paths:
        entries = TR.read_tpf(tpf_path)
        for h, e in entries.items():
            sources[f"{h:#010x}"] = e["data"]
            log(f"  [loaded] {os.path.basename(tpf_path)}: hash {h:#010x} ({e['filename']}, "
                f"{len(e['data'])} bytes) -- will encode once the live game creates a matching texture")
    return sources


def encode_for_dims(raw_bytes, w, h):
    """Decode a .tpf entry's replacement image (PNG/DDS) and DXT1-encode it to the given live
    dimensions -- the resize/encode step, split out so it can run reactively per live hash-match
    instead of eagerly for every entry against a guessed size."""
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    if img.size != (w, h):
        img = img.resize((w, h), Image.LANCZOS)
    return IT.encode_dxt1(img.load(), w, h)


# D3DFORMAT enum values worth supporting for small UNCOMPRESSED textures (HUD/UI art like a
# crosshair -- the real game never bothers DXT-compressing something that tiny, unlike level/model
# textures, so encode_for_dims()'s DXT1 path can't handle them; see encode_raw_for_dims below).
D3DFMT_A8R8G8B8 = 21
D3DFMT_X8R8G8B8 = 22
D3DFMT_R5G6B5 = 23
D3DFMT_A1R5G5B5 = 25
D3DFMT_A4R4G4B4 = 26
D3DFMT_A8 = 28
D3DFMT_L8 = 50
D3DFMT_A8L8 = 51
RAW_FORMATS = {D3DFMT_A8R8G8B8, D3DFMT_X8R8G8B8, D3DFMT_R5G6B5, D3DFMT_A1R5G5B5,
               D3DFMT_A4R4G4B4, D3DFMT_A8, D3DFMT_L8, D3DFMT_A8L8}


def encode_raw_for_dims(raw_bytes, w, h, pitch, fmt):
    """Decode a .tpf entry's replacement image and re-encode it as raw (uncompressed) pixel data
    in the exact D3DFORMAT + row pitch a live texture actually uses -- the reactive live-hash
    pipeline no longer assumes every texture is DXT-compressed (see project_mini_ninjas_texmod_tpf.md).
    `pitch` (bytes per row, as the driver actually reports it -- may include alignment padding
    beyond width*bytesPerPixel) must match exactly, since the caller only writes this buffer back if
    its length equals the live lock's own byte count."""
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
    if img.size != (w, h):
        img = img.resize((w, h), Image.LANCZOS)
    px = img.load()
    out = bytearray(pitch * h)
    for y in range(h):
        base = y * pitch
        for x in range(w):
            r, g, b, a = px[x, y]
            if fmt == D3DFMT_A8R8G8B8:
                o = base + x * 4
                out[o] = b; out[o + 1] = g; out[o + 2] = r; out[o + 3] = a
            elif fmt == D3DFMT_X8R8G8B8:
                o = base + x * 4
                out[o] = b; out[o + 1] = g; out[o + 2] = r; out[o + 3] = 255
            elif fmt == D3DFMT_R5G6B5:
                v = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
                o = base + x * 2
                out[o] = v & 0xFF; out[o + 1] = (v >> 8) & 0xFF
            elif fmt == D3DFMT_A1R5G5B5:
                v = ((1 if a >= 128 else 0) << 15) | ((r >> 3) << 10) | ((g >> 3) << 5) | (b >> 3)
                o = base + x * 2
                out[o] = v & 0xFF; out[o + 1] = (v >> 8) & 0xFF
            elif fmt == D3DFMT_A4R4G4B4:
                v = ((a >> 4) << 12) | ((r >> 4) << 8) | ((g >> 4) << 4) | (b >> 4)
                o = base + x * 2
                out[o] = v & 0xFF; out[o + 1] = (v >> 8) & 0xFF
            elif fmt == D3DFMT_A8:
                out[base + x] = a
            elif fmt == D3DFMT_L8:
                out[base + x] = (r * 299 + g * 587 + b * 114) // 1000
            elif fmt == D3DFMT_A8L8:
                o = base + x * 2
                out[o] = (r * 299 + g * 587 + b * 114) // 1000; out[o + 1] = a
            else:
                raise ValueError(f"unsupported raw D3D9 format {fmt}")
    return bytes(out)


JS = r"""
'use strict';
var PS = Process.pointerSize, hookedCreate = false, hookedTexVt = false;
var tracked = {}, lockInfo = {}, replacements = {}, repSizes = {};   // hashHex -> ArrayBuffer of dxt bytes
var DXT1 = 0x31545844, DXT5 = 0x35545844;

// Standard reflected CRC32 table (IEEE 802.3 poly 0xEDB88320) -- same math as Texmod's own
// bit-shift loop (verified offline), just table-driven for speed inside a hot path.
var CRC_TABLE = (function(){
  var t = new Uint32Array(256);
  for (var n = 0; n < 256; n++) {
    var c = n;
    for (var k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
    t[n] = c >>> 0;
  }
  return t;
})();
function texmodHash(buf){
  var view = new Uint8Array(buf);
  var crc = 0xFFFFFFFF >>> 0;
  for (var i = 0; i < view.length; i++) crc = (CRC_TABLE[(crc ^ view[i]) & 0xFF] ^ (crc >>> 8)) >>> 0;
  return crc >>> 0;   // NO final invert -- matches Texmod's own convention (verified offline)
}

function log(s){ send(s); }

function hookCreateTexture(dev){
  var vt = dev.readPointer();
  var CreateTexture = vt.add(23*PS).readPointer();
  Interceptor.attach(CreateTexture, {
    onEnter: function(a){
      this.w = a[1].toInt32(); this.h = a[2].toInt32();
      this.fmt = a[5].toInt32(); this.ppTex = a[7];
    },
    onLeave: function(ret){
      if (ret.toInt32() !== 0) return;
      if (this.fmt !== DXT1 && this.fmt !== DXT5) return;
      try {
        var texPtr = this.ppTex.readPointer();
        tracked[texPtr.toString()] = {w:this.w, h:this.h, fmt:this.fmt};
        if (!hookedTexVt) hookTextureVtable(texPtr);
      } catch(e){}
    }
  });
  log('CreateTexture hooked');
}

function hookTextureVtable(texPtr){
  hookedTexVt = true;
  var vt = texPtr.readPointer();
  var LockRect = vt.add(19*PS).readPointer();
  var UnlockRect = vt.add(20*PS).readPointer();
  Interceptor.attach(LockRect, {
    onEnter: function(a){ this.self = a[0]; this.level = a[1].toInt32(); this.pLocked = a[2]; },
    onLeave: function(ret){
      if (ret.toInt32() !== 0) return;
      var key = this.self.toString();
      if (!(key in tracked)) return;
      try {
        var pBits = this.pLocked.add(PS===8?8:4).readPointer();
        lockInfo[key] = {pBits: pBits, level: this.level};
      } catch(e){}
    }
  });
  Interceptor.attach(UnlockRect, {
    onEnter: function(a){ this.self = a[0]; },
    onLeave: function(ret){
      var key = this.self.toString();
      var li = lockInfo[key]; var info = tracked[key];
      delete lockInfo[key];
      if (!li || !info || li.level !== 0) return;
      try {
        var bpb = (info.fmt === DXT1) ? 8 : 16;
        var bw = Math.max(1, Math.floor((info.w+3)/4)), bh = Math.max(1, Math.floor((info.h+3)/4));
        var nbytes = bw*bh*bpb;
        // Cheap pre-filter: skip the read+CRC32 unless this lock's size matches a loaded
        // replacement's size -- avoids hashing every texture the level streams in over time.
        if (!(nbytes in repSizes)) return;
        var buf = li.pBits.readByteArray(nbytes);
        var h = texmodHash(buf);
        var hHex = '0x' + (h >>> 0).toString(16);
        if (hHex in replacements) {
          var rep = replacements[hHex];
          if (rep.byteLength === nbytes) {
            li.pBits.writeByteArray(rep);
            log('SUBSTITUTED ' + hHex + ' (' + info.w + 'x' + info.h + ')');
          } else {
            log('hash matched ' + hHex + ' but size mismatch: have ' + nbytes + ' need ' + rep.byteLength);
          }
        }
      } catch(e){ log('inject err: ' + e); }
    }
  });
  log('LockRect/UnlockRect hooked (injection-armed)');
}

function tryCreate(){
  if (hookedCreate) return;
  var d9 = Process.findModuleByName('d3d9.dll'); if (!d9) return;
  var c9 = d9.findExportByName('Direct3DCreate9'); if (!c9) return;
  hookedCreate = true;
  Interceptor.attach(c9, { onLeave: function(ret){
    if (ret.isNull()) return;
    var cdev = ret.readPointer().add(16*PS).readPointer();
    Interceptor.attach(cdev, {
      onEnter: function(a){ this.pp = a[6]; },
      onLeave: function(){ try{ var d=this.pp.readPointer(); if(!d.isNull()) hookCreateTexture(d); }catch(e){} }
    });
  }});
}
var iv = setInterval(tryCreate, 50);
setTimeout(function(){ clearInterval(iv); }, 30000);

function armRecv(){
  recv('load_replacement', function(msg, data){
    replacements[msg.hash] = data;
    repSizes[data.byteLength] = true;
    send('loaded replacement for ' + msg.hash + ' (' + data.byteLength + ' bytes)');
    armRecv();   // recv() is one-shot -- re-arm for the next one
  });
}
armRecv();

send('texmod_inject loaded');
"""


def build_replacement_table(tpf_paths, log, dims_db=None):
    """{hashHexStr: dxt_bytes} eagerly pre-encoded against the OFFLINE hash database -- kept only
    for a quick standalone/CLI check (`python Tools/texmod_inject.py <tpf>`) against known in-level
    textures. The real launcher path no longer uses this: it hashes live and resolves dimensions
    reactively (see load_tpf_sources/encode_for_dims above + runtime_hooks.py's tpf_need handling),
    which also covers textures never seen by the offline scanner (HUD/UI etc)."""
    if dims_db is None:
        dims_db = load_hash_db()
    if not dims_db:
        log(f"  [warn] hash database not found/empty -- run `python Tools/tpf_hash_db.py` first")
    table = {}
    for tpf_path in tpf_paths:
        entries = TR.read_tpf(tpf_path)
        for h, e in entries.items():
            if h not in dims_db:
                log(f"  [skip] {os.path.basename(tpf_path)}: hash {h:#010x} isn't in the known "
                    f"offline texture database (not a level/model texture, or the db is stale) -- "
                    f"the live launcher path handles this fine, this standalone check just can't")
                continue
            w, hgt = dims_db[h]
            dxt = encode_for_dims(e["data"], w, hgt)
            table[f"{h:#010x}"] = dxt
            log(f"  [ready] {os.path.basename(tpf_path)}: hash {h:#010x} ({e['filename']}) -> "
                f"{w}x{hgt} DXT1, {len(dxt)} bytes")
    return table


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    os.makedirs(BASE, exist_ok=True)
    out = open(OUT, "w", encoding="utf-8")
    def log(m):
        out.write(str(m) + "\n"); out.flush(); print(m, flush=True)

    table = build_replacement_table(sys.argv[1:], log)
    if not table:
        log("nothing to inject (no hash had known live dimensions) -- aborting")
        return

    pid = frida.spawn([GAME], cwd=CWD)
    s = frida.attach(pid)
    sc = s.create_script(JS)
    def on_msg(m, data):
        if m.get("type") != "send":
            log("  " + str(m)); return
        log("  " + str(m.get("payload")))
    sc.on("message", on_msg)
    sc.load(); frida.resume(pid)

    for h, dxt in table.items():
        sc.post({"type": "load_replacement", "hash": h}, data=dxt)
    log(f"spawned + armed (pid {pid}), {len(table)} replacement(s) loaded. Load C01 and look at Hiro.")

    t0 = time.time()
    try:
        while time.time() - t0 < 1800:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    try: s.detach()
    except Exception: pass
    out.close()


if __name__ == "__main__":
    main()
