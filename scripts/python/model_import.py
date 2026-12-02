"""Model IMPORT v2 (one-directional, donor untouched): replace Hiro's rendered model with Futo's
by APPENDING copies of the donor chunks to the PRM and repointing ONLY Hiro's TOC entries at them.
Every other Hiro mesh part (head/arms/eyes/pack/ties/LOD+shadow copies) is repointed at one shared
zero-filled vertex blob -> zero-area triangles = invisible. No other character's entries change.

Usage:
  python model_import.py apply
  python model_import.py restore
"""
import sys, os, struct, zipfile, hashlib

GAME_ZIP = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev/ModdedGame/Scenes/Locations/C01/C01_NinjaVillage_Main.zip"
ORIG_ZIP = GAME_ZIP + ".ORIG"
PRM_NAME = "Scenes/Locations/C01/C01_NinjaVillage_Main.prm"

# Futo donor chunks (block 11104-11130, 51-bone skeleton @11130)
FUTO_V_FULL, FUTO_I_FULL = 11108, 11107   # 1264v / 1782 tris (LOD0)
FUTO_V_MID,  FUTO_I_MID  = 11114, 11113   # 865v / 1022 tris (mid LOD, closest to Hiro's in-game draws)

# Hiro chunks that should RENDER FUTO (vertex targets get donor verts, index targets donor indices)
BODY_V = {10606: FUTO_V_FULL,   # full-detail body (closeups)
          10558: FUTO_V_MID,    # in-game body LOD (nv=700 draw)
          10566: FUTO_V_MID}    # body shadow copy
BODY_I = {10605: FUTO_I_FULL,
          10557: FUTO_I_MID}

# Hiro block scan range for leftover meshes to hide (exclusive of skeleton chunks by size test)
HIRO_LO, HIRO_HI = 10490, 10682

SKEL_LO, SKEL_HI = 10683, 10695   # never touch Hiro's skeleton group

def collect_leftovers(prm, toc, num):
    """Vertex-mesh chunks in Hiro's block to hide: not the body targets, not their indices,
    not INDEX chunks (their vertex buffers get zeroed anyway), not skeleton tables."""
    import io
    out = []
    for i in range(HIRO_LO, HIRO_HI + 1):
        if i in BODY_V or i in BODY_I or SKEL_LO <= i <= SKEL_HI:
            continue
        off, sz = struct.unpack_from("<II", prm, toc + i*16)
        if sz < 60 * 40:
            continue
        # INDEX chunk test: u16 count at +2 consistent with size
        icnt = struct.unpack_from("<H", prm, off + 2)[0]
        if 0 < icnt and abs(sz - (4 + icnt * 2)) <= 12:
            continue
        # vertex test at stride 52 or 40: finite, plausible coords
        def looks_vertex(stride):
            n = sz // stride
            if n < 60:
                return False
            good = 0
            for k in range(0, min(n, 40)):
                x, y, z = struct.unpack_from("<fff", prm, off + k*stride)
                if x == x and y == y and z == z and abs(x) < 500 and abs(y) < 500 and abs(z) < 500 \
                   and (abs(x) > 1e-30 or abs(y) > 1e-30 or abs(z) > 1e-30):
                    good += 1
            return good >= 30
        if looks_vertex(52) or looks_vertex(40):
            out.append((i, sz))
    return out

def apply():
    prm = bytearray(zipfile.ZipFile(ORIG_ZIP).read(PRM_NAME))
    toc, num = struct.unpack_from("<II", prm, 0)
    def entry(i): return struct.unpack_from("<IIII", prm, toc + i*16)
    def set_entry(i, off, sz=None):
        o, s, fl, pad = entry(i)
        struct.pack_into("<IIII", prm, toc + i*16, off, sz if sz is not None else s, fl, pad)

    def align16():
        while len(prm) % 16: prm.append(0)

    # 1) append donor copies (do NOT touch donor entries)
    appended = {}
    for src in (FUTO_V_FULL, FUTO_I_FULL, FUTO_V_MID, FUTO_I_MID):
        o, s, _, _ = entry(src)
        align16(); appended[src] = (len(prm), s)
        prm += prm[o:o+s]

    # 2) append one zero blob big enough for the largest leftover
    leftovers = collect_leftovers(prm, toc, num)
    blob_sz = max(sz for _, sz in leftovers)
    align16(); blob_off = len(prm)
    prm += b"\0" * blob_sz

    # 3) repoint Hiro body -> Futo copies (keep target's own size field? NO: use donor size so
    #    the full donor mesh is addressable; index header carries its own count)
    for dst, src in {**BODY_V, **BODY_I}.items():
        off, sz = appended[src]
        set_entry(dst, off, sz)
        print(f"  {dst} -> futo chunk {src} copy @{off:#x} ({sz}B)")

    # 4) hide every other Hiro mesh part
    for i, sz in leftovers:
        set_entry(i, blob_off)          # keep own size; data = zeros
    print(f"  hidden {len(leftovers)} leftover parts -> zero blob @{blob_off:#x} ({blob_sz}B): "
          + ",".join(str(i) for i, _ in leftovers))

    # 5) rewrite zip
    zin = zipfile.ZipFile(ORIG_ZIP)
    tmp = GAME_ZIP + ".tmp"
    with zipfile.ZipFile(tmp, "w") as zout:
        for it in zin.infolist():
            data = zin.read(it.filename)
            if it.filename == PRM_NAME:
                data = bytes(prm)
            zout.writestr(it, data, compress_type=it.compress_type)
    zin.close()
    os.replace(tmp, GAME_ZIP)
    print(f"wrote {GAME_ZIP} (prm {len(prm):,}B)")

def restore():
    import shutil
    shutil.copyfile(ORIG_ZIP, GAME_ZIP)
    print("restored original level zip")

if __name__ == "__main__":
    (restore if (len(sys.argv) > 1 and sys.argv[1] == "restore") else apply)()
