"""Import an external image over a TEX texture entry (all mips, in place — DXT1 sizes are
deterministic so the file layout is unchanged). Patches the TEX member of the CURRENT level zip
(preserving any PRM edits already applied by import_obj_prop.py / model_import.py).

Usage: python import_tex.py            # MP5K atlas -> Sword_Ninja_01_WPN_LN (both entries)
"""
import sys, os, struct, zipfile

GAME_ZIP = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev/ModdedGame/Scenes/Locations/C01/C01_NinjaVillage_Main.zip"
TEX_NAME = "Scenes/Locations/C01/C01_NinjaVillage_Main.TEX"
IMAGE = r"f:/SteamLibrary/steamapps/common/mini claude/assets/3d model test/6jiz4u533i-MP5K/MP5K/Tex_0004_1.png"
TARGET = "Weapons/Sword_Ninja_01_WPN_LN"
REAL_W, REAL_H = 256, 128    # stored layout (header dims are transposed)

def c565(r, g, b):
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)

def encode_dxt1(px, w, h):
    """px: PIL pixel access (RGB/RGBA), returns DXT1 bytes for w x h (multiples of 4)."""
    out = bytearray()
    for by in range(0, h, 4):
        for bx in range(0, w, 4):
            cols = [px[min(bx+i, w-1), min(by+j, h-1)][:3] for j in range(4) for i in range(4)]
            lum = [0.299*r+0.587*g+0.114*b for r, g, b in cols]
            lo = cols[lum.index(min(lum))]
            hi = cols[lum.index(max(lum))]
            c0, c1 = c565(*hi), c565(*lo)
            if c0 == c1:
                out += struct.pack("<HHI", c0, c1 if c0 else 1, 0)
                continue
            if c0 < c1:
                c0, c1 = c1, c0
                hi, lo = lo, hi
            pal = [hi, lo,
                   tuple((2*a+b)//3 for a, b in zip(hi, lo)),
                   tuple((a+2*b)//3 for a, b in zip(hi, lo))]
            bits = 0
            for k, c in enumerate(cols):
                d = [sum((a-b)**2 for a, b in zip(c, p)) for p in pal]
                bits |= d.index(min(d)) << (2*k)
            out += struct.pack("<HHI", c0, c1, bits)
    return bytes(out)

def patch_tex(tex: bytes) -> bytes:
    from PIL import Image
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from tex_extract import entries_raw
    src = Image.open(IMAGE).convert("RGBA")
    data = bytearray(tex)
    ents = [e for e in entries_raw(tex) if TARGET in e['nm']]
    if not ents:
        raise LookupError(TARGET)
    for e in ents:
        p = e['ps']; w, h = REAL_W, REAL_H; level = 0
        while p + 4 <= len(data):
            sz = struct.unpack_from("<I", data, p)[0]
            expect = max(1, w//4) * max(1, h//4) * 8
            if sz != expect or sz < 8:
                break
            im = src.resize((w, h), Image.LANCZOS)
            data[p+4:p+4+sz] = encode_dxt1(im.load(), w, h)
            p += 4 + sz; level += 1
            if w == 1 and h == 1:
                break
            w = max(1, w//2); h = max(1, h//2)
        print(f"  entry @{e['ps']:#x}: wrote {level} mip levels")
    return bytes(data)

def main():
    zin = zipfile.ZipFile(GAME_ZIP)
    members = {it.filename: (it, zin.read(it.filename)) for it in zin.infolist()}
    zin.close()
    members[TEX_NAME] = (members[TEX_NAME][0], patch_tex(members[TEX_NAME][1]))
    tmp = GAME_ZIP + ".tmp"
    with zipfile.ZipFile(tmp, "w") as zout:
        for it, data in members.values():
            zout.writestr(it, data, compress_type=it.compress_type)
    os.replace(tmp, GAME_ZIP)
    print("patched TEX in", GAME_ZIP)

if __name__ == "__main__":
    main()
