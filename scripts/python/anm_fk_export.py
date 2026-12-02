"""FILE-BASED animation -> skinning palette via forward kinematics (no runtime capture).
Decodes a clip's per-bone rotation (verified decode_rot_key) + position + IdxT frame-times from the ANM,
composes with the PRM bind pose/hierarchy through FK, and emits per-frame skinning matrices in the same
palette layout the browser viewer uses (3 regs/bone = 3x4 row-major). Sanity: at a bind-like pose the
skinning matrices are ~identity."""
import struct, math, json, os, sys
sys.path.insert(0, os.path.dirname(__file__))
from anm_clip_decode import decode_rot_key

ANM = r"f:/SteamLibrary/steamapps/common/mini claude/archive/Temp/c01/C01_NinjaVillage_Main.ANM"
PRM = r"f:/SteamLibrary/steamapps/common/mini claude/archive/Temp/c01/C01_NinjaVillage_Main.prm"
SC  = r"%USERPROFILE%/AppData/Local/Temp/claude/f--SteamLibrary-steamapps-common-mini-claude/965b2846-1812-4cbf-9d37-fa2a917c9622/scratchpad"
DATA_BASE = 0x458ec
BIND_OFF, PARENT_OFF, NBONES = 0xd3f4a0, 0xd3f460, 57

buf = open(ANM, "rb").read()
prm = open(PRM, "rb").read()
parents = list(struct.unpack_from("<64B", prm, PARENT_OFF))[:NBONES]
# bind LOCAL transforms (PRM 10688: 4x3 row-major, rows0-2=3x3, row3=translation). Treated as LOCAL
# (relative to parent) here; FK of these must rebuild a coherent world skeleton.
bindR = []; bindT = []
for b in range(NBONES):
    m = struct.unpack_from("<12f", prm, BIND_OFF + b*48)
    bindR.append([list(m[0:3]), list(m[3:6]), list(m[6:9])]); bindT.append(list(m[9:12]))

# Derive mesh-slot -> skeleton-bone geometrically: each slot's verts cluster at the bone driving them,
# so match each slot's centroid to the nearest bind-pose bone position. (The 10684 remap doesn't match
# the full-mesh slots.)
def derive_slot2bone():
    """Mesh slot -> skeleton bone via the game's own remap table (chunk 10684 = slot->bone u8, 0xFF=none)."""
    sys.path.insert(0, os.path.dirname(__file__))
    from prm_parser import PRMReader
    r = PRMReader(PRM).parse()
    remap = list(r.chunks[10684].data)
    return {s: remap[s] for s in range(64) if remap[s] < NBONES}

def mm(A, B): return [[sum(A[i][k]*B[k][j] for k in range(3)) for j in range(3)] for i in range(3)]
def mv(A, v): return [sum(A[i][j]*v[j] for j in range(3)) for i in range(3)]
def quat_to_m(q):
    x, y, z, w = q; n = math.sqrt(x*x+y*y+z*z+w*w) or 1.0; x,y,z,w = x/n,y/n,z/n,w/n
    return [[1-2*(y*y+z*z), 2*(x*y-w*z), 2*(x*z+w*y)],
            [2*(x*y+w*z), 1-2*(x*x+z*z), 2*(y*z-w*x)],
            [2*(x*z-w*y), 2*(y*z+w*x), 1-2*(x*x+y*y)]]
def inv_rt(R, T):   # inverse of a rigid (R,T): R^T, -R^T*T
    Rt = [[R[j][i] for j in range(3)] for i in range(3)]
    return Rt, [-mv(Rt, T)[i] for i in range(3)]

def idxt(off):
    """Decode an IdxT key-time stream at file offset off -> (keyCount, [frame times])."""
    if buf[off:off+4] != b'IdxT': return 1, [0]
    b4,b5,b6,b7 = buf[off+4],buf[off+5],buf[off+6],buf[off+7]
    nbits = (b4>>2)&0xF
    kc = (((b5|b6<<8|b7<<16)<<2)|(b4>>6))&0xFFFF
    if nbits == 0: return kc, list(range(kc))
    times=[]
    for i in range(kc):
        bp = 54 + i*nbits
        v = (int.from_bytes(buf[off+(bp>>3):off+(bp>>3)+8],'little')>>(bp&7))&((1<<nbits)-1)
        times.append(v)
    return kc, times

def fk_world(localR, localT):
    """Compose local (R,T) per bone into world transforms via the parent hierarchy."""
    wR=[None]*NBONES; wT=[None]*NBONES; done=[False]*NBONES
    for _ in range(NBONES+2):
        for b in range(NBONES):
            if done[b]: continue
            p = parents[b]
            if p>=NBONES or p<0:
                wR[b]=localR[b]; wT[b]=list(localT[b]); done[b]=True
            elif done[p]:
                wR[b]=mm(wR[p], localR[b]); wT[b]=[wT[p][k]+mv(wR[p],localT[b])[k] for k in range(3)]; done[b]=True
    return wR, wT

# PRM bind matrices are WORLD transforms (rest pose). Derive bind LOCAL (rel to parent) for FK, and
# inverse-bind from the world matrices directly.
def compose(R1, T1, R2, T2): return mm(R1, R2), [T1[i]+mv(R1, T2)[i] for i in range(3)]
blocalR=[None]*NBONES; blocalT=[None]*NBONES
for b in range(NBONES):
    p = parents[b]
    if p>=NBONES or p<0:
        blocalR[b]=[r[:] for r in bindR[b]]; blocalT[b]=bindT[b][:]
    else:
        ipR,ipT = inv_rt(bindR[p], bindT[p])
        blocalR[b],blocalT[b] = compose(ipR, ipT, bindR[b], bindT[b])
invR=[]; invT=[]
for b in range(NBONES):
    r,t = inv_rt(bindR[b], bindT[b]); invR.append(r); invT.append(t)

def decode_clip(data_off, slerp_frames=None):
    clip = DATA_BASE + data_off
    hdr = struct.unpack_from("<13I", buf, clip)
    dur = struct.unpack_from("<f", buf, clip+0x14)[0]; tc = hdr[7]
    tracks={}
    for k in range(tc):
        # TRUE track layout (2026-07-16, verified 51/51 pos+rot vs live): array base clip+0x38
        # (not 0x34), record = {rotTimeOff, rotValOff, posTimeOff, posValOff, boneId} — boneId LAST.
        rT,rV,pT,pV,boneRaw = struct.unpack_from("<5I", buf, clip+0x38+k*0x14)
        # boneId is a GLOBAL Animation::EBoneID; pose record = ROUTING[boneId]
        # (byte table at animobj+0xc, dumped live from Hiro's evaluator; 0xff = not in skeleton)
        raw = boneRaw & 0xFF
        bone = ROUTING[raw] if raw < len(ROUTING) else 255
        if bone>=NBONES: continue
        rec={"rot":None,"pos":None}
        if rV>0:
            kc,times = idxt(clip+rT) if rT>0 else (1,[0])
            rec["rot"]=(times,[decode_rot_key(buf, clip+rV, i) for i in range(kc)])
        if pV>0:
            kc,times = idxt(clip+pT) if pT>0 else (1,[0])
            rec["pos"]=(times,[struct.unpack_from("<3f", buf, clip+pV+i*12) for i in range(kc)])
        tracks[bone]=rec
    maxf = max([t for r in tracks.values() if r["rot"] for t in r["rot"][0]] +
               [t for r in tracks.values() if r["pos"] for t in r["pos"][0]] + [1])
    return dur, tc, tracks, maxf

def sample_key(times, vals, f):
    """nearest/interp: find bracketing keys for frame f, return (lo_val, hi_val, frac)."""
    if len(times)==1: return vals[0], vals[0], 0.0
    for i in range(len(times)-1):
        if times[i] <= f <= times[i+1]:
            span = times[i+1]-times[i]
            return vals[i], vals[i+1], (f-times[i])/span if span else 0.0
    return (vals[0],vals[0],0.0) if f<times[0] else (vals[-1],vals[-1],0.0)

def slerp(a, b, t):
    d = sum(a[i]*b[i] for i in range(4))
    if d<0: b=[-x for x in b]; d=-d
    if d>0.9995: return [a[i]+t*(b[i]-a[i]) for i in range(4)]
    th=math.acos(max(-1,min(1,d))); s=math.sin(th)
    return [(math.sin((1-t)*th)*a[i]+math.sin(t*th)*b[i])/s for i in range(4)]

s2b = derive_slot2bone()

# === LIVE-SOLVED CALIBRATION (2026-07-13): the game's exact per-bone conversion ===
# L_b = A_b @ qm(q_b) @ B_b ; t_b = C_b @ pos_b + d_b  (constants solved against the live
# skinning palette, rot/trans err = 0.000 on 60 varied-motion frames). Track boneRaw is an
# index into BIDS (the ANM skeleton order = PRM skeleton order: pose entry i == bone i).
_cal = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hiro_anim_calib.json")))
BIDS = _cal["bids"]
CAL  = {int(k): v for k, v in _cal["calib"].items()}
_sm  = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hiro_slotmaps.json")))
SLOTMAPS = {sig: {int(s): b for s, b in m.items()} for sig, m in _sm.items()}
# engine routing: global EBoneID -> pose record index (dumped live from animobj+0xc)
ROUTING = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hiro_routing_table.json")))
# ZBone rest table in the PRM (right after the bind matrices): default pos when a track has no pos keys
REST_TAB = 0xd3ff50
restpos = [list(struct.unpack_from("<3f", prm, REST_TAB + b*0x30 + 0x24)) for b in range(NBONES)]

def build_palette(data_off, nframes=None):
    dur, tc, tracks, maxf = decode_clip(data_off)
    F = nframes or (maxf+1)
    regs = 64*3  # 64 bone slots (viewer expects 192 regs)
    frames=[]
    for fi in range(F):
        f = fi * maxf/(F-1) if F>1 else 0
        localR=[[r[:] for r in blocalR[b]] for b in range(NBONES)]
        localT=[blocalT[b][:] for b in range(NBONES)]
        # fixed links (folded into a child's calibration) apply regardless of tracks
        for b,c in CAL.items():
            if isinstance(c,dict) and c.get("fixed"):
                localR[b]=[[1,0,0],[0,1,0],[0,0,1]]; localT[b]=list(c["d"])
        for b,rec in tracks.items():
            c = CAL.get(b)
            if c is None or c.get("fixed"):  # uncalibrated bone: keep bind local (safe/static)
                continue
            A=c["A"]; B=c["B"]; Cm=c["C"]; d=c["d"]
            if rec["rot"]:
                lo,hi,fr = sample_key(rec["rot"][0], rec["rot"][1], f)
                Q = quat_to_m(slerp(lo,hi,fr))
                localR[b]=mm(mm(A,Q),B)
            p = restpos[b]
            if rec["pos"]:
                lo,hi,fr = sample_key(rec["pos"][0], rec["pos"][1], f)
                p = [lo[i]+fr*(hi[i]-lo[i]) for i in range(3)]
            if rec["rot"] or rec["pos"]:
                localT[b]=[Cm[r][0]*p[0]+Cm[r][1]*p[1]+Cm[r][2]*p[2]+d[r] for r in range(3)]
        wR,wT = fk_world(localR, localT)
        # per-bone skinning matrix = world * invBind, laid out per the LIVE palette slot maps
        # (Tools/hiro_slotmaps.json, solved from captures): body draw (700:782) + upper draw (834:981).
        skin={}
        for b in range(NBONES):
            sR=mm(wR[b], invR[b]); sT=[wT[b][i]+mv(wR[b], invT[b])[i] for i in range(3)]
            skin[b]=(sR,sT)
        pals={}
        for sig,smap in SLOTMAPS.items():
            pal=[1.0,0,0,0, 0,1,0,0, 0,0,1,0]*(regs//3)
            for slot,bone in smap.items():
                if slot>=64: continue
                sR,sT=skin[bone]; o=slot*12
                for r in range(3):
                    pal[o+r*4+0]=sR[r][0]; pal[o+r*4+1]=sR[r][1]; pal[o+r*4+2]=sR[r][2]; pal[o+r*4+3]=sT[r]
            pals[sig]=pal
        frames.append(pals)
    return frames, regs

if __name__ == "__main__":
    data_off = int(sys.argv[1], 0) if len(sys.argv) > 1 else 0x108b9c   # default SLAM
    nframes = int(sys.argv[2]) if len(sys.argv) > 2 else 48
    frames, regs = build_palette(data_off, nframes)
    print(f"clip @{data_off:#x}: {len(frames)} frames, {regs} regs (dual palettes)")
    with open(os.path.join(SC,"anim_body_clip.bin"),"wb") as fo:
        for p in frames: fo.write(struct.pack("<%df"%(regs*4), *p["700:782"]))
    with open(os.path.join(SC,"anim_upper_clip.bin"),"wb") as fo:
        for p in frames: fo.write(struct.pack("<%df"%(regs*4), *p["834:981"]))
    json.dump({"frames":len(frames),"regs":regs,"bytes_per_frame":regs*16}, open(os.path.join(SC,"anim_dual_clip.json"),"w"))
    print("wrote anim_body_clip.bin + anim_upper_clip.bin (FK dual palettes)")
