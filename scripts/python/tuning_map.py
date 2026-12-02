"""Map every gameplay tuning key to its offset in the global tuning struct.

The engine registers all its tuning floats in one routine (entry ~0x6f23e0). It builds a descriptor
per key in locals, and each unit carries the three things that matter together:

    d9 05 <defaultVA>                fld  [default]
    c7 85 <disp32> <nameVA>          mov  [ebp-x], "closecombat.fAttackInterval"
    8d 8e <off32>                    lea  ecx,[esi+off]       <- the field in the struct

Pairing a name with the NEAREST lea is what went wrong before (this project's notes say as much:
"my crude byte-pattern pairing of offset <-> default is off-by-one in places"). Reading the three
from one unit cannot be off by one: the walk goes forward through the routine, and a `lea` closes
the unit opened by the `fld`/`mov` before it.

    python Tools/tuning_map.py                      # every key
    python Tools/tuning_map.py closecombat          # keys matching a substring
"""
import re
import struct
import sys

EXE = r"F:/SteamLibrary/steamapps/common/Mini Ninjas/ninja.exe"
ROUTINE = (0x6F23E0, 0x6F3F80)


def sections(blob):
    e = struct.unpack_from("<I", blob, 0x3C)[0]
    nsec = struct.unpack_from("<H", blob, e + 6)[0]
    optsz = struct.unpack_from("<H", blob, e + 0x14)[0]
    first = e + 0x18 + optsz
    out = []
    for i in range(nsec):
        o = first + i * 0x28
        out.append((struct.unpack_from("<I", blob, o + 0x0C)[0],
                    struct.unpack_from("<I", blob, o + 0x14)[0],
                    struct.unpack_from("<I", blob, o + 0x10)[0]))
    return out


def make_maps(blob):
    secs = sections(blob)

    def va2off(va):
        for va0, raw, size in secs:
            if va0 + 0x400000 <= va < va0 + 0x400000 + size:
                return raw + (va - va0 - 0x400000)
        return None

    def off2va(off):
        for va0, raw, size in secs:
            if raw <= off < raw + size:
                return 0x400000 + va0 + (off - raw)
        return None

    return va2off, off2va


def cstr(blob, off, limit=120):
    end = blob.find(b"\0", off, off + limit)
    if end < 0:
        return None
    try:
        return blob[off:end].decode("latin1")
    except Exception:
        return None


def parse(blob):
    """-> [(name, offset, default)] in the order the routine registers them."""
    va2off, _off2va = make_maps(blob)
    lo, hi = ROUTINE
    start, stop = va2off(lo), va2off(hi)
    code = blob[start:stop]
    out = []
    pending_name = None
    pending_default = None
    i = 0
    while i < len(code) - 10:
        # fld dword [abs32]
        if code[i] == 0xD9 and code[i + 1] == 0x05:
            (addr,) = struct.unpack_from("<I", code, i + 2)
            o = va2off(addr)
            if o is not None:
                try:
                    pending_default = struct.unpack_from("<f", blob, o)[0]
                except Exception:
                    pending_default = None
            i += 6
            continue
        # mov [ebp+disp32], imm32   -- the key's name pointer
        if code[i] == 0xC7 and code[i + 1] == 0x85:
            (imm,) = struct.unpack_from("<I", code, i + 6)
            o = va2off(imm)
            if o is not None:
                txt = cstr(blob, o)
                if txt and re.match(r"^[a-zA-Z][\w]*\.[a-zA-Z]", txt):
                    pending_name = txt
            i += 10
            continue
        # lea ecx,[esi+off32]  -- closes the unit
        if code[i] == 0x8D and code[i + 1] == 0x8E:
            (off,) = struct.unpack_from("<I", code, i + 2)
            if pending_name is not None:
                out.append((pending_name, off, pending_default))
                pending_name = None
                pending_default = None
            i += 6
            continue
        # lea ecx,[esi+off8]
        if code[i] == 0x8D and code[i + 1] == 0x4E:
            off = code[i + 2]
            if pending_name is not None:
                out.append((pending_name, off, pending_default))
                pending_name = None
                pending_default = None
            i += 3
            continue
        i += 1
    return out


def main(argv=None):
    args = argv or sys.argv[1:]
    want = (args[0].lower() if args else "")
    blob = open(EXE, "rb").read()
    rows = parse(blob)
    print("%d tuning key(s) registered in 0x%x..0x%x" % (len(rows), *ROUTINE))
    shown = 0
    for name, off, default in rows:
        if want and want not in name.lower():
            continue
        print("   +0x%-5x %-46s default %s"
              % (off, name, "?" if default is None else ("%.3f" % default)))
        shown += 1
    if want:
        print("%d shown" % shown)
    dupes = {}
    for name, off, _d in rows:
        dupes.setdefault(off, []).append(name)
    clash = {k: v for k, v in dupes.items() if len(v) > 1}
    if clash:
        print("")
        print("⚠ %d offset(s) claimed by more than one key -- the walk slipped there:" % len(clash))
        for off, names in list(clash.items())[:6]:
            print("   +0x%-5x %s" % (off, ", ".join(names)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
