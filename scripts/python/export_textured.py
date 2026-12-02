"""Export the FULL Hiro character (all envelope mesh parts) WITH UVs + per-part texture assignment, plus
embed the textures (MiniNinja01=body, Hat_01=hat, Master=compare) as base64 PNG into textured_model.js."""
import sys, os, struct, base64, json
sys.path.insert(0, os.path.dirname(__file__))
import tex_to_png as T
from prm_parser import PRMReader

PRM = r"f:/SteamLibrary/steamapps/common/mini claude/archive/Temp/c01/C01_NinjaVillage_Main.prm"
TEX = r"f:/SteamLibrary/steamapps/common/mini claude/archive/Temp/c01/C01_NinjaVillage_Main.TEX"
OUT = r"%USERPROFILE%\AppData\Local\Temp\claude\f--SteamLibrary-steamapps-common-mini-claude\965b2846-1812-4cbf-9d37-fa2a917c9622\scratchpad\textured_model.js"

texdata = open(TEX, "rb").read()
from tex_extract import entries_raw
TEXENTS = entries_raw(texdata)
def tex_b64(name, w, h):
    e = next(x for x in TEXENTS if name in x['nm'])
    ls = max(1,(w+3)//4)*max(1,(h+3)//4)*e['bpb']
    rgba = T.dxt_decode(texdata[e['ps']+e['H']:e['ps']+e['H']+ls], w, h, e['fc']=='DXT5')
    tmp = os.path.join(T.OUTD, f"_emb_{name.replace('/','_')}.png"); T.write_png(tmp, w, h, rgba)
    b = open(tmp, "rb").read(); os.remove(tmp)
    return "data:image/png;base64," + base64.b64encode(b).decode()

# Hiro's parts (mesh chunk, INDEX chunk, texture key). Some chunks are size-misclassified as V16 but are
# really 52-byte vertices (read at stride 52 = len//52 verts). Full-detail set:
# Rigid props attach to a skeleton bone; the FILE-ACCURATE transform is that bone's bind matrix
# (chunk 10688: 57 x 48B, rows0-2 = 3x3 rotation, row3 @+36 = translation).
BIND_OFF = 0xd3f4a0
prm_raw = open(PRM, "rb").read()
def bind_apply(bone, x, y, z):
    m = struct.unpack_from('<12f', prm_raw, BIND_OFF + bone*48)
    R = (m[0:3], m[3:6], m[6:9]); t = m[9:12]
    return (R[0][0]*x+R[0][1]*y+R[0][2]*z+t[0],
            R[1][0]*x+R[1][1]*y+R[1][2]*z+t[1],
            R[2][0]*x+R[2][1]*y+R[2][2]*z+t[2])
# Sword/sheath attach transform, LIVE-SOLVED (2026-07-16): sword local -> Hiro model space, from the
# render-entry world matrix factored against the recovered camera VP. Places the katana diagonally on
# his back (the game draws it as an attached geom, not a rigid prop -- see project memory).
import json as _json
_SR = _json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)),"hiro_sword_attach.json")))["rel"]
def sword_apply(x, y, z):   # row-vector: [x,y,z,1] @ rel
    return (_SR[0][0]*x+_SR[1][0]*y+_SR[2][0]*z+_SR[3][0],
            _SR[0][1]*x+_SR[1][1]*y+_SR[2][1]*z+_SR[3][1],
            _SR[0][2]*x+_SR[1][2]*y+_SR[2][2]*z+_SR[3][2])

# (chunk, index, texKey, hatFlag, stride, uvOffset, attachBone or None)
PARTS = [
    (10606, 10605, "Hiro", 0, 52, 36, None),   # body: torso + legs (990v)
    (10619, 10618, "Hiro", 0, 52, 36, None),   # upper body: head + ARMS + hands + vest (1320v) --- correct
                                                # UVs/texture; fingers (slots>=27) handled by the remap.
    (10668, 10667, "Hiro", 0, 52, 36, None),   # feet / sandals base
    (10527, 10526, "Hiro", 0, 52, 36, None),   # EYES (u0.75-0.87 = eye region of the atlas)
    (10544, 10543, "Pack", 2, 52, 36, None),   # BACKPACK / bedroll (Hiro_Scroll_01, ground truth)
    (307,   306,   "Sword",0, 40, 20, -1),     # Sword_Hiro_01: sword_apply -> diagonal on back (live-solved attach)
    (312,   311,   "Sword",0, 40, 20, -1),     # SHEATH/saya: same attach frame as the blade (sword_apply)
    (10489, 10488, "Pack", 0, 40, 20, 20),     # RED BACK-ROPE: cord+knot+tassel tying the bedroll on.
                                               # Identified from geometry (flat ribbon, pinched knot,
                                               # flared end) + UVs (U .85-.99 = the red cord/tassel strip
                                               # of Hiro_Scroll_01, the BACKPACK texture). Was wrongly
                                               # labelled "head-scarf tie / bone 5 Head", which buried it
                                               # inside the body. Bone 20 = the backpack's own attach bone.
    (10470, 10469, "Hiro", 0, 40, 20, 5),      # tie knot/loops (same UV patch as the tail)
    (10712, 10711, "Hiro", 1, 52, 36, None),   # hat tie/knot (hat assembly)
    (10517, 10516, "Hat",  1, 52, 36, None),   # straw-hat dome (toggle)
    (10633, 10632, "Hat",  1, 52, 36, None),   # straw-hat brim (toggle)
]
# inverse of the slot->bone remap (chunk 10684) to find a palette slot for a given skeleton bone
REMAP_OFF = None
r = PRMReader(PRM).parse()
remap = list(r.chunks[10684].data[:64])
def slot_of_bone(b):
    return remap.index(b) if b in remap else 2   # fallback: spine-upper slot

# Hiro is drawn as TWO skinned meshes with DIFFERENT bone palettes (verified: 13/64 slots differ):
# lower body (nv=700 draw) and upper body (nv=834 draw). Each part must be skinned with its own
# palette or the wrong half garbles. Lower-body parts use the body palette; everything else upper.
PAL_BODY = {10606, 10668, 307, 312, 10544}

# Per-chunk LOCAL palette slot -> UNIFIED palette slot (each skinned chunk numbers its own
# palette; the big chunks match the live-LOD core, the rest diverge - solved from bind geometry).
# Unified slots 41-53 hold records 30-42 (scarf/hat-tie/face/eye/brow bones + right thumb).
CHUNK_REMAP = {
    10619: {16:41, 17:42, 18:43, 19:44, 20:45, 21:48, 22:49, 23:48, 24:49, 25:52, 26:53},
    10668: {0:10, 1:11, 2:14, 3:15},        # sandals: ankle/toe L, ankle/toe R (body palette)
    10527: {0:46, 1:47},                    # eyes -> eye bones (records 35/36)
    10544: {0:7},                           # backpack -> chest attach (bone 20, body palette slot 7)
}
   # torso+legs, feet + SWORD/SHEATH (chest slot 7 lives in body palette)
parts = []
for vi, ii, tk, hat, stride, uvo, attach in PARTS:
    d = r.chunks[vi].data; n = len(d)//stride
    verts=[]; uvs=[]; bones=[]; wts=[]
    for k in range(n):
        x,y,z = struct.unpack_from('<fff', d, k*stride)
        u,v = struct.unpack_from('<ff', d, k*stride+uvo)
        if stride == 52:
            w0,w1,w2 = struct.unpack_from('<fff', d, k*stride+12)
            b4 = [bb//3 for bb in d[k*stride+24:k*stride+28]]      # bytes store slot*3 (D3D9 register triples)
            rm = CHUNK_REMAP.get(vi)
            if rm: b4 = [rm.get(bb, bb) for bb in b4]
            wt = [round(w0,3), round(w1,3), round(w2,3), round(max(0.0,1.0-w0-w1-w2),3)]
            if any(bb >= 64 for bb in b4): b4, wt = [2,0,0,0], [1,0,0,0]   # sanity: unresolved palette -> chest
        else:   # rigid V40 prop: whole part rides a palette slot. Bone 20 (sword) + bone 5 (ties)
                # aren't in the skinning palette, so use the slot the nearby mesh actually uses (=3,
                # upper spine/chest/head region) so the prop moves with the body instead of staying static.
            ATTACH_SLOT = {20: 7, 5: 3, -1: 7}   # -1 (sword) -> body-palette slot 7 (chest); follows anim at rest-correct
            b4 = [ATTACH_SLOT.get(attach, slot_of_bone(attach if attach is not None else 3)), 0, 0, 0]
            wt = [1,0,0,0]
        if attach == -1:      x,y,z = sword_apply(x, y, z)
        elif attach is not None: x,y,z = bind_apply(attach, x, y, z)
        verts.append([round(x,3),round(y,3),round(z,3)]); uvs.append([round(u,4),round(v,4)])
        bones.append(b4); wts.append(wt)
    # The captured palette only fills slots 0-26 (the drawn LOD's simpler hand/skeleton); slots >=27
    # (full-detail finger/toe bones) are ZERO -> those verts collapse to the skeleton root. Zero out
    # unpopulated secondary influences, and snap any vertex whose PRIMARY slot is unpopulated to the
    # geometrically-nearest vertex that has a populated slot (so fingers follow the hand, not the root).
    # palettes are FK-populated through slot 40 (distal fingers) - only cull slots beyond that
    ZERO_SLOT = 54
    if stride == 52:
        for vi2 in range(len(verts)):
            b4, wt = bones[vi2], wts[vi2]
            for j in range(4):
                if b4[j] >= ZERO_SLOT: wt[j] = 0.0
            s = sum(wt)
            wts[vi2] = [round(w/s, 3) for w in wt] if s > 0 else [1.0, 0, 0, 0]
    tris = r.chunks[ii].header['indices']
    # drop whole triangles containing out-of-range indices (never filter single indices)
    tris = [tris[t+j] for t in range(0,len(tris)-2,3) if all(tris[t+j2]<n for j2 in range(3)) for j in range(3)]
    parts.append({"verts":verts,"uvs":uvs,"tris":tris,"bones":bones,"wts":wts,
                  "tex":tk,"hat":1 if hat==1 else 0,"pack":1 if hat==2 else 0,"id":vi,
                  "pal":"body" if vi in PAL_BODY else "upper",
                  "static":1 if vi in (307,312) else 0})   # sword/sheath: fixed in model space (baked attach)

texs = {"Hiro": tex_b64("MiniNinja01",1024,512),
        "Hat":  tex_b64("Hat_01",512,512),
        "Sword": tex_b64("Sword_Ninja_01_WPN_LN",256,128),   # dims transposed vs header, like MiniNinja01
        "Pack": tex_b64("Hiro_Scroll_01",256,256)}   # GROUND TRUTH from in-game texdump hook (nv283_pc276)
# Dual-palette animation: body + upper streams (from spawn_anim_record2.py). Falls back to the old
# single-stream anim_frames.bin (used for both) if the dual clip isn't present.
SCDIR = os.path.dirname(OUT)
DUALM = os.path.join(SCDIR, "anim_dual_clip.json")
anim_js = "const ANIM=null;\n"
if os.path.exists(DUALM):
    meta = json.load(open(DUALM))
    bb = open(os.path.join(SCDIR, "anim_body_clip.bin"), "rb").read()
    ub = open(os.path.join(SCDIR, "anim_upper_clip.bin"), "rb").read()
    anim_js = "const ANIM=" + json.dumps({"frames":meta["frames"],"regs":meta["regs"],
              "body":base64.b64encode(bb).decode(), "upper":base64.b64encode(ub).decode()}) + ";\n"
    print(f"embedded DUAL animation: {meta['frames']} frames x {meta['regs']} regs (body+upper)")
else:
    ANIMB = os.path.join(SCDIR, "anim_frames.bin"); ANIMM = os.path.join(SCDIR, "anim_frames.json")
    if os.path.exists(ANIMB) and os.path.exists(ANIMM):
        meta = json.load(open(ANIMM)); b = open(ANIMB,'rb').read()
        b64 = base64.b64encode(b).decode()
        anim_js = "const ANIM=" + json.dumps({"frames":meta["frames"],"regs":meta["regs"],
                  "body":b64, "upper":b64}) + ";\n"   # single stream used for both halves (legacy)
        print(f"embedded single animation: {meta['frames']} frames x {meta['regs']} regs")
# live-captured sheath (eNinjaHiroSwordSheath) placed relative to the sword
_shp = os.path.join(SCDIR, "sheath_final.json")
if os.path.exists(_shp):
    import numpy as _np
    _sd = json.load(open(_shp)); _rel = _np.array(_sd["rel"])
    _vv = _np.array([[x if x is not None else 0.0 for x in v[:3]] for v in _sd["verts"]])
    _P = (_np.hstack([_vv, _np.ones((len(_vv),1))]) @ _rel)[:,:3]
    parts.append({"verts":[[round(float(x),3) for x in p] for p in _P], "uvs":[[0.02,0.02]]*len(_P),
        "tris":_sd["idx"], "bones":[[7,0,0,0]]*len(_P), "wts":[[1,0,0,0]]*len(_P),
        "tex":"Sword", "hat":0, "pack":0, "id":9038, "pal":"body", "static":1})
    print("added live sheath part (9038)")
# skeleton (bind pose + bone names) for export-to-Mixamo
_skel = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hiro_skeleton.json")))
with open(OUT,"w") as f:
    f.write("const SKELETON="+json.dumps(_skel)+";\n")
    f.write("const MODEL="+json.dumps({"parts":parts})+";\n")
    f.write("const TEXTURES="+json.dumps(texs)+";\n")
    f.write(anim_js)
print("wrote", OUT, f"({os.path.getsize(OUT)//1024} KB)  parts={len(parts)} verts={sum(len(p['verts']) for p in parts)}")
for p in parts: print(f"   part V52[{p['id']}] {len(p['verts'])}v tex={p['tex']}")
