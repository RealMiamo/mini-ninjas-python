"""ANM clip decoder — FULLY FILE-BASED (no runtime).
Structure cracked from the retail evaluator FUN_00593420 + live probe:
  ANM file: TOC record array (stride 0x50) 1:1 with the EOF 'anim:...' name table; each record's
  +0x0c = clip dataOffset (relative to DATA_BASE = end of TOC record array).
  Clip block @ DATA_BASE+dataOff:
    hdr 13 u32: [5]=f32 duration, [7]=trackCount, [9..12]=the 4 stream-pool start offsets
                (rotTime, then by value: posTime, rotVal, posVal — pools are clip-relative).
    trackCount entries @ +0x34 stride 0x14: {u32 boneRaw, u32 rotTimeOff, u32 rotValOff,
                u32 posTimeOff, u32 posValOff}  (offsets clip-relative).
  rotVal stream: 4x int16 (x,y,z,w)/32512.0 per key (8B/key). posVal: 3x float32 per key (12B/key).
  Per-track key counts derived from the sorted offset deltas within each value pool.
"""
import struct, re, sys, os, json

QDIV = 32512.0

class Clip:
    def __init__(self, name, bones, rot, pos, duration):
        self.name = name; self.bones = bones
        self.rot = rot; self.pos = pos; self.duration = duration

class AnmClips:
    def __init__(self, path):
        self.d = open(path, "rb").read()
        self._locate()

    def _locate(self):
        d = self.d
        self.names = [(m.start(), m.group()[:-1].decode("latin-1"))
                      for m in re.finditer(rb'anim:[\x20-\x7e]{5,150}\x00', d)]
        # TOC record array: stride 0x50, fps=25 marker at +8, ends right before DATA_BASE.
        # Find start by the first record whose +8==25 and whose +0xc offset is small.
        base = None
        for off in range(0x1000, 0x30000, 4):
            if struct.unpack_from("<H", d, off+8)[0] == 25 and struct.unpack_from("<H", d, off+0xa)[0] == 0:
                base = off; break
        self.toc0 = base
        n = len(self.names)
        self.data_base = self.toc0 + n*0x50
        # tighten data_base by reading a record's dataOff and confirming a valid clip hdr
        self.records = [struct.unpack_from("<I", d, self.toc0 + i*0x50 + 0xc)[0] for i in range(n)]

    def _pool_counts(self, offs, stride, pool_end):
        """Given a list of (idx, off) sorted by off, return count per idx via next-off delta."""
        order = sorted(range(len(offs)), key=lambda i: offs[i])
        cnt = [0]*len(offs)
        for j, i in enumerate(order):
            nxt = offs[order[j+1]] if j+1 < len(order) else pool_end
            cnt[i] = max(0, (nxt - offs[i]) // stride)
        return cnt

    def decode(self, name_substr):
        d = self.d
        idx = next((i for i,(o,nm) in enumerate(self.names) if name_substr in nm), None)
        if idx is None: return None
        name = self.names[idx][1]
        clip = self.data_base + self.records[idx]
        hdr = struct.unpack_from("<13I", d, clip)
        dur = struct.unpack_from("<f", d, clip+0x14)[0]
        tc = hdr[7]
        pool = sorted([hdr[9], hdr[10], hdr[11], hdr[12]])
        clip_end = clip + max(pool) + 0x2000  # loose
        tracks = []
        for k in range(tc):
            e = clip + 0x34 + k*0x14
            bone, rT, rV, pT, pV = struct.unpack_from("<5I", d, e)
            if rV == 0 and pV == 0: continue
            tracks.append({"bone": bone, "rT": rT, "rV": rV, "pT": pT, "pV": pV})
        rVs = [t["rV"] for t in tracks]
        pVs = [t["pV"] for t in tracks]
        # pool ends: rotVal pool ends where posVal pool begins (min posV) if disjoint, else clip_end
        rot_pool_end = min(pVs) if min(pVs) > max(rVs) else max(rVs)+8
        pos_pool_end = clip + 0x100000  # posVal is last pool; bound by clip size loosely
        # better: pos pool ends at clip data end; use next clip's dataOff
        rc = self._pool_counts([r for r in rVs], 8, rot_pool_end)
        pc = self._pool_counts([p for p in pVs], 12, min(rVs) if min(rVs) > max(pVs) else max(pVs)+12)
        rot = {}; pos = {}
        for t, rk, pk in zip(tracks, rc, pc):
            b = t["bone"]
            rk = max(1, min(rk, 4000)); pk = max(1, min(pk, 4000))
            rq = [tuple(v/QDIV for v in struct.unpack_from("<4h", d, clip+t["rV"]+i*8)) for i in range(rk)]
            pv = [struct.unpack_from("<3f", d, clip+t["pV"]+i*12) for i in range(pk)]
            rot[b] = rq; pos[b] = pv
        return Clip(name, [t["bone"] for t in tracks], rot, pos, dur)

if __name__ == "__main__":
    a = AnmClips(r"f:/SteamLibrary/steamapps/common/mini claude/archive/Temp/c01/C01_NinjaVillage_Main.ANM")
    print("names:", len(a.names), "toc0:", hex(a.toc0), "data_base:", hex(a.data_base))
    for nm in ("Hero_CloseCombat#swing_sword_forward", "Movement/Ninja/Stand#stand_idle"):
        c = a.decode(nm)
        if not c: print("MISS", nm); continue
        print(f"\n{c.name}  dur={c.duration:.3f} tracks={len(c.bones)}")
        for b in c.bones[:6]:
            rq = c.rot[b][0]; norm = sum(x*x for x in rq)**0.5
            print(f"  bone{b:3}: rotKeys={len(c.rot[b]):3} posKeys={len(c.pos[b]):3} q0={tuple(round(x,3) for x in rq)} |q|={norm:.3f} p0={tuple(round(x,1) for x in c.pos[b][0])}")


# ===== VERIFIED rotation value decoder (2026-07-12, 100% match vs live game FUN_00590710) =====
import math as _math
def _ub(buf, base, bp, nb):
    return (int.from_bytes(buf[base+(bp>>3):base+(bp>>3)+8], "little") >> (bp & 7)) & ((1 << nb) - 1)
def _sb(buf, base, bp, nb):
    v = _ub(buf, base, bp, nb)
    return v - (1 << nb) if v & (1 << (nb - 1)) else v

def decode_rot_key(buf, rel, key):
    """Decode one rotation keyframe (quaternion x,y,z,w) at value-stream file offset `rel`, key index
    `key`. VERIFIED exact vs the game for both flag encodings + multi-key. buf = whole ANM bytes."""
    hdr = buf[rel]; nbits = (hdr >> 3) & 0x1F; k = hdr & 3; flag = (hdr >> 2) & 1
    if nbits == 0 or nbits >= 31:
        return None
    sc = 1.0 / ((1 << (nbits - 1)) - 1); P = 8 + 3 * nbits
    if flag:                                  # flag=1: constant track (single key), 3 signed values
        comps = [_sb(buf, rel, 8 + i * nbits, nbits) * sc for i in range(3)]
        sign = _ub(buf, rel, 8 + 3 * nbits, 1)
    else:                                     # flag=0: base + per-key unsigned delta (variable widths)
        base = [_sb(buf, rel, 8 + i * nbits, nbits) for i in range(3)]
        bw = [_ub(buf, rel, P + i * 5, 5) for i in range(3)]
        stride = 1 + bw[0] + bw[1] + bw[2]
        p = P + 15 + stride * key
        sign = _ub(buf, rel, p, 1); p += 1
        comps = []
        for i in range(3):
            dl = _ub(buf, rel, p, bw[i]) if bw[i] > 0 else 0; p += bw[i]
            comps.append((base[i] + dl) * sc)
    recon = _math.sqrt(max(0.0, 1.0 - sum(c * c for c in comps)))
    if sign:
        recon = -recon
    q = [0.0, 0.0, 0.0, 0.0]; ri = 0
    for i in range(4):
        if i == k:
            q[i] = recon
        else:
            q[i] = comps[ri]; ri += 1
    return q
