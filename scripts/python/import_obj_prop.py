"""Import an external OBJ model as a rigid V40 prop over Hiro's sword (proof of external-model
import). Appends new VERTEX_40 + INDEX chunks built from the OBJ and repoints the sword's TOC
entries; the sheath is pointed at a zero blob. Donors/others untouched.

V40 layout (from retail sword verts): pos f32x3 @0, packed normal @12, color @16 (ffffffff),
UV f32x2 @20, packed tangent @28, packed binormal @32, pad @36.

Usage:
  python import_obj_prop.py apply
  python import_obj_prop.py restore
"""
import sys, os, struct, zipfile

GAME_ZIP = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev/ModdedGame/Scenes/Locations/C01/C01_NinjaVillage_Main.zip"
ORIG_ZIP = GAME_ZIP + ".ORIG"
PRM_NAME = "Scenes/Locations/C01/C01_NinjaVillage_Main.prm"
OBJ = r"f:/SteamLibrary/steamapps/common/mini claude/assets/3d model test/6jiz4u533i-MP5K/MP5K/MP5K.obj"

# (vertexChunk, indexChunk) of the props to replace
TARGETS = [(307, 306),    # sword on back (sheathed, incl handle)
           (319, 318)]    # drawn blade (in hand)
HIDE = [312]              # sheath -> zero blob (v40 sword tube)

def load_obj(path):
    pos=[]; uv=[]; vmap={}; verts=[]; tris=[]
    for line in open(path, encoding="utf8", errors="ignore"):
        t=line.split()
        if not t: continue
        if t[0]=="v": pos.append((float(t[1]),float(t[2]),float(t[3])))
        elif t[0]=="vt": uv.append((float(t[1]),float(t[2])))
        elif t[0]=="f":
            face=[]
            for w in t[1:]:
                p=w.split("/")
                vi=int(p[0]); vi = vi-1 if vi>0 else len(pos)+vi
                ti=None
                if len(p)>1 and p[1]:
                    ti=int(p[1]); ti = ti-1 if ti>0 else len(uv)+ti
                key=(vi,ti)
                if key not in vmap:
                    vmap[key]=len(verts)
                    verts.append((pos[vi], uv[ti] if ti is not None else (0.0,0.0)))
                face.append(vmap[key])
            for k in range(1,len(face)-1):
                tris += [face[0], face[k], face[k+1]]
    return verts, tris

def fit_transform(verts, tgt_verts):
    """Map gun: barrel(-Z) -> +Y (blade dir), gun X -> Z, gun Y -> X; uniform scale to target
    Y-length; center on target bbox."""
    gp=[v[0] for v in verts]
    gx=[p[0] for p in gp]; gy=[p[1] for p in gp]; gz=[p[2] for p in gp]
    tx=[v[0] for v in tgt_verts]; ty=[v[1] for v in tgt_verts]; tz=[v[2] for v in tgt_verts]
    s = (max(ty)-min(ty)) / (max(gz)-min(gz))          # gun length -> blade length
    def xf(p):
        x,y,z = p
        ox, oy, oz = y*s, -z*s, x*s                     # axis permutation
        return ox, oy, oz
    # center mapped gun bbox onto target bbox center
    m=[xf(p) for p in gp]
    mx=[p[0] for p in m]; my=[p[1] for p in m]; mz=[p[2] for p in m]
    cx=(min(tx)+max(tx))/2-(min(mx)+max(mx))/2
    cy=(min(ty)+max(ty))/2-(min(my)+max(my))/2
    cz=(min(tz)+max(tz))/2-(min(mz)+max(mz))/2
    return lambda p:(xf(p)[0]+cx, xf(p)[1]+cy, xf(p)[2]+cz), s

def build_v40(verts, xform, tpl):
    """tpl = one 40B template vertex from the original prop (normal/color/tangent fields reused)."""
    out=bytearray()
    for p,(u,v) in verts:
        x,y,z = xform(p)
        rec=bytearray(tpl)
        struct.pack_into("<fff", rec, 0, x, y, z)
        struct.pack_into("<ff", rec, 20, u, 1.0-v)     # OBJ v is bottom-up
        out += rec
    return bytes(out)

def build_index(tris, unk0):
    out = struct.pack("<HH", unk0, len(tris)) + struct.pack(f"<{len(tris)}H", *tris)
    while len(out)%16: out += b"\0"
    return out

def apply():
    verts, tris = load_obj(OBJ)
    print(f"OBJ: {len(verts)} unique verts, {len(tris)//3} tris")
    assert len(verts) < 65535

    prm = bytearray(zipfile.ZipFile(ORIG_ZIP).read(PRM_NAME))
    toc, num = struct.unpack_from("<II", prm, 0)
    def entry(i): return struct.unpack_from("<IIII", prm, toc+i*16)
    def set_entry(i, off, sz):
        _,_,fl,pad = entry(i)
        struct.pack_into("<IIII", prm, toc+i*16, off, sz, fl, pad)
    def align16():
        while len(prm)%16: prm.append(0)

    def find_sidecar(vc, ic):
        """16B mesh record {u32 vertCount, u32 vertChunk, u32 usedVerts, u32 idxChunk}."""
        for i in range(max(0, vc-4), min(num, vc+5)):
            off, sz, _, _ = entry(i)
            if sz == 16:
                a, b, c, dd = struct.unpack_from("<IIII", prm, off)
                if b == vc and dd == ic:
                    return i, off
        raise LookupError(f"no sidecar for {vc}/{ic}")

    for vc, ic in TARGETS:
        voff, vsz, _, _ = entry(vc)
        ioff, isz, _, _ = entry(ic)
        n = vsz//40
        tgt = [struct.unpack_from("<fff", prm, voff+k*40) for k in range(n)]
        tpl = bytes(prm[voff:voff+40])
        unk0 = struct.unpack_from("<H", prm, ioff)[0]
        xform, s = fit_transform(verts, tgt)
        vbuf = build_v40(verts, xform, tpl)
        ibuf = build_index(tris, unk0)
        align16(); vpos=len(prm); prm+=vbuf
        align16(); ipos=len(prm); prm+=ibuf
        set_entry(vc, vpos, len(vbuf))
        set_entry(ic, ipos, len(ibuf))
        sci, scoff = find_sidecar(vc, ic)
        nverts = len(vbuf)//40
        struct.pack_into("<I", prm, scoff, nverts)       # vertexCount
        struct.pack_into("<I", prm, scoff+8, nverts)     # usedVerts (max index+1)
        print(f"  {vc}/{ic}: gun @ scale {s:.3f} -> V40 {len(vbuf)}B @{vpos:#x}, IDX {len(ibuf)}B @{ipos:#x}, sidecar {sci} count={nverts}")

    # hide sheath
    hide_sz = max(entry(i)[1] for i in HIDE)
    align16(); blob=len(prm); prm += b"\0"*hide_sz
    for i in HIDE:
        set_entry(i, blob, entry(i)[1])
    print(f"  hidden: {HIDE}")

    zin = zipfile.ZipFile(ORIG_ZIP)
    tmp = GAME_ZIP + ".tmp"
    with zipfile.ZipFile(tmp, "w") as zout:
        for it in zin.infolist():
            data = zin.read(it.filename)
            if it.filename == PRM_NAME: data = bytes(prm)
            zout.writestr(it, data, compress_type=it.compress_type)
    zin.close()
    os.replace(tmp, GAME_ZIP)
    print(f"wrote {GAME_ZIP} (prm {len(prm):,}B)")

def restore():
    import shutil
    shutil.copyfile(ORIG_ZIP, GAME_ZIP)
    print("restored original level zip")

if __name__ == "__main__":
    (restore if (len(sys.argv)>1 and sys.argv[1]=="restore") else apply)()
