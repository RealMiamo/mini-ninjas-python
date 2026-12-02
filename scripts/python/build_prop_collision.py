"""Give a custom prop REAL collision by rewriting its own octree record in the level .oct.

Decoded chain (see memory: project_mini_ninjas_prop_collision):

    prim header word7 - 5  ->  .oct octree record (ZOctreeCompiled)
       +-- 16-byte object entries { u32 ref, u16 quantisedAABB[6] }
             +-- ref -> .oct substrip array, 8 bytes each:
                   { u32 triangleStartNr, u32 PRM description-chunk id }
                 base = end of the records region + 4 (a 0xffffffff sentinel sits between them);
                 strip starts are range(0, triangleCount, 32) -- 32 triangles per strip

So collision reuses the RENDER mesh, sliced into 32-byte index strips with an octree over them.

This rewrites a prop's record IN PLACE at byte-identical size. That is essential: the loader
(ZCollisionBase::LoadInternColiTree, retail 0x4c8cc0) walks the record array sequentially via
"ptr += size", so changing any record's size desynchronises every prop after it.

A prop's triangle-array slots are exclusive to it (verified: 5973 refs across C01, none shared), so
repointing them at our own description chunk touches no other prop.

    python build_prop_collision.py show    <level.zip> <prim>
    python build_prop_collision.py apply   <level.zip> <prim> <descChunk>
    python build_prop_collision.py restore <level.zip>          (from the .ORIG beside it)
"""
from __future__ import annotations

import shutil
import struct
import sys
import zipfile
from pathlib import Path

PRIM_MAGIC = 0x00070100


def _inner(zf, ext):
    for n in zf.namelist():
        if n.lower().endswith(ext):
            return n
    raise LookupError("no %s in the archive" % ext)


def _load(zpath):
    zf = zipfile.ZipFile(zpath)
    np_, no = _inner(zf, ".prm"), _inner(zf, ".oct")
    return zf.read(np_), zf.read(no), np_, no


def _toc(prm):
    return struct.unpack_from("<II", prm, 0)


def _entry(prm, cid):
    toc, num = _toc(prm)
    if cid >= num:
        raise IndexError("chunk %d out of range (%d)" % (cid, num))
    return struct.unpack_from("<IIII", prm, toc + cid * 16)


def prim_headers(prm):
    toc, num = _toc(prm)
    out = {}
    for cid in range(num):
        o, sz, f, p = struct.unpack_from("<IIII", prm, toc + cid * 16)
        if sz != 64 or not o:
            continue
        w = struct.unpack_from("<16I", prm, o)
        if w[0] == PRIM_MAGIC:
            out[cid] = (o, w)
    return out


def records_end(prm, oct_):
    """Base of the substrip array = after the last octree record, PLUS a 4-byte 0xffffffff sentinel.

    Measured live: LoadUniqueSubStripInfo (0x4c6a50) is handed file offset 0x3d1e4 with size 47784,
    and 0x3d1e4 + 47784 == the .oct file size exactly, so the array runs to EOF. The four bytes at
    0x3d1e0 are ff ff ff ff, a separator -- NOT the first entry.

    Getting this 4 bytes wrong reads/writes each entry straddling two real ones, which mostly "works"
    because consecutive entries usually share a desc, and silently corrupts the neighbouring prop.
    """
    offs = sorted(w[7] - 5 for _, w in prim_headers(prm).values() if w[7])
    last = offs[-1]
    end = last + struct.unpack_from("<I", oct_, last)[0]
    if struct.unpack_from("<I", oct_, end)[0] == 0xFFFFFFFF:
        end += 4
    return end


def mesh_of(prm, desc):
    """description chunk -> (vertexOffset, stride, vertCount, indexOffset, indexSize)"""
    o = _entry(prm, desc)[0]
    dw = struct.unpack_from("<16I", prm, o)
    mo = _entry(prm, dw[10])[0]
    sc = struct.unpack_from("<I", prm, mo)[0]
    so = _entry(prm, sc)[0]
    vc, vchunk, used, ichunk = struct.unpack_from("<IIII", prm, so)
    vo, vsz = _entry(prm, vchunk)[:2]
    io_, isz = _entry(prm, ichunk)[:2]
    stride = vsz // vc if vc else 0
    return vo, stride, vc, io_, isz


def record_view(prm, oct_, prim):
    hs = prim_headers(prm)
    if prim not in hs:
        raise LookupError("prim %d is not a prim header" % prim)
    _, w = hs[prim]
    if not w[7]:
        raise LookupError("prim %d has word7 = 0 (no collision record)" % prim)
    off = w[7] - 5
    size = struct.unpack_from("<I", oct_, off)[0]
    objOff = struct.unpack_from("<I", oct_, off + 0x20)[0]
    objBase = off + 0x20 + objOff
    n = (off + size - objBase) // 16
    return w, off, size, objOff, objBase, n


def cmd_show(zpath, prim):
    prm, oct_, _, _ = _load(zpath)
    w, off, size, objOff, objBase, n = record_view(prm, oct_, prim)
    base = records_end(prm, oct_)
    bb = struct.unpack("<6f", struct.pack("<6I", *w[8:14]))
    print("prim %d  word7 0x%x -> .oct 0x%x, size %d, %d object entries" % (prim, w[7], off, size, n))
    print("  header bbox (%.1f, %.1f, %.1f) -> (%.1f, %.1f, %.1f)" % bb)
    print("  centre+scale %s" % ["%.2f" % f for f in struct.unpack_from("<4f", oct_, off + 8)])
    print("  triangle-array base 0x%x" % base)
    for i in range(n):
        e = struct.unpack_from("<I6H", oct_, objBase + i * 16)
        boff, desc = struct.unpack_from("<II", oct_, base + e[0])   # {start, desc}
        print("   [%d] ref 0x%-6x -> desc %-6d offset %-5d  qAABB %s"
              % (i, e[0], desc, boff, " ".join(str(v) for v in e[1:])))


def cmd_apply(zpath, prim, desc):
    prm, oct_, np_, no = _load(zpath)
    w, off, size, objOff, objBase, n = record_view(prm, oct_, prim)
    base = records_end(prm, oct_)
    vo, stride, vc, io_, isz = mesh_of(prm, desc)
    if not stride:
        raise ValueError("description %d has no vertices" % desc)

    # Strips are consecutive 32-byte windows over the index chunk starting at 0. Offset 0 includes
    # the chunk's own 4-byte (type, count) header -- confirmed against real props, whose first strip
    # is always at offset 0 and whose index data begins with that header.
    nstrips = min(n, max(1, (isz + 31) // 32))
    print("mesh: desc %d, %d verts (stride %d), index chunk %d bytes -> %d strips (%d slots)"
          % (desc, vc, stride, isz, nstrips, n))

    def verts_in(lo, hi):
        """vertex positions referenced by the u16 indices in [lo, hi) of the index chunk"""
        out = []
        start = 4 if lo == 0 else lo                    # skip the (type, count) header
        p = start
        while p + 1 < min(hi, isz):
            k = struct.unpack_from("<H", prm, io_ + p)[0]
            if k < vc:
                out.append(struct.unpack_from("<3f", prm, vo + k * stride))
            p += 2
        return out

    allv = verts_in(0, isz)
    if not allv:
        raise ValueError("no vertices resolved from the index chunk")
    xs = [v[0] for v in allv]
    ys = [v[1] for v in allv]
    zs = [v[2] for v in allv]
    cen = ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0, (min(zs) + max(zs)) / 2.0)
    span = max(max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs), 1e-3)
    scale = 65536.0 / (span * 1.10)      # headroom: a loose AABB only costs extra tests, a tight one clips
    print("  bbox (%.1f, %.1f, %.1f) -> (%.1f, %.1f, %.1f)  centre (%.2f, %.2f, %.2f) scale %.2f"
          % (min(xs), min(ys), min(zs), max(xs), max(ys), max(zs), cen[0], cen[1], cen[2], scale))

    def quant(v, axis):
        q = int(round((v - cen[axis]) * scale)) + 32768
        return max(0, min(65535, q))

    out = bytearray(oct_)
    # centre + scale live twice: the object header (+0x08) and treeData (+0x24)
    for at in (off + 8, off + 0x24):
        struct.pack_into("<4f", out, at, cen[0], cen[1], cen[2], scale)

    # nodes: one real node holding every object, then filler (real props pad with 0xcdcd)
    nodeBase = off + 0x34
    for i in range((objBase - nodeBase) // 6):
        vals = (nstrips << 3, 0, 0) if i == 0 else (0xcdcd, 0xcdcd, 0xcdcd)
        struct.pack_into("<HHH", out, nodeBase + i * 6, *vals)

    # object entries, and the triangle records they point at
    for i in range(n):
        ref = struct.unpack_from("<I", oct_, objBase + i * 16)[0]
        s = min(i, nstrips - 1)                         # spare slots duplicate the last strip
        lo = s * 32
        vv = verts_in(lo, lo + 32) or allv
        vx = [v[0] for v in vv]
        vy = [v[1] for v in vv]
        vz = [v[2] for v in vv]
        struct.pack_into("<I6H", out, objBase + i * 16, ref,
                         quant(min(vx), 0), quant(min(vy), 1), quant(min(vz), 2),
                         quant(max(vx), 0), quant(max(vy), 1), quant(max(vz), 2))
        struct.pack_into("<II", out, base + ref, lo, desc)   # {start, desc}
        print("   [%d] ref 0x%-6x -> desc %d offset %-5d  (%d verts)" % (i, ref, desc, lo, len(vv)))

    _write_zip(zpath, {no: bytes(out)})
    print("\nwrote %s" % zpath)


def cmd_geom(zpath, prim, desc):
    """Minimal-change isolation test: repoint ONLY the triangle records at our description chunk,
    keeping the prop's original nodes, object AABBs and centre/scale byte-for-byte.

    A full rewrite (cmd_apply) loaded fine but produced no collision, so either the octree data I
    synthesise is wrong or the description-chunk indirection is. This changes just the indirection:
      collision appears (in the donor's broad-phase shape) -> my octree math is the problem
      still nothing                                        -> the desc/offset indirection is
    """
    prm, oct_, np_, no = _load(zpath)
    w, off, size, objOff, objBase, n = record_view(prm, oct_, prim)
    base = records_end(prm, oct_)
    vo, stride, vc, io_, isz = mesh_of(prm, desc)
    out = bytearray(oct_)
    for i in range(n):
        ref = struct.unpack_from("<I", oct_, objBase + i * 16)[0]
        boff, olddesc = struct.unpack_from("<II", oct_, base + ref)   # {start, desc}
        newoff = boff if boff + 32 <= isz else 0        # keep the original offset when it still fits
        struct.pack_into("<II", out, base + ref, newoff, desc)   # {start, desc}
        print("   [%d] ref 0x%-6x  desc %d -> %d   offset %d -> %d" % (i, ref, olddesc, desc, boff, newoff))
    _write_zip(zpath, {no: bytes(out)})
    print("\ngeometry-only repoint written (octree nodes/AABBs untouched)")


def cmd_geomu(zpath, prim, desc):
    """Repoint every strip at `desc` with UNIQUE offsets, leaving the octree untouched.

    Single-entry pokes established that the triangle array is editable and that our appended chunk
    12051 is accepted in it. What the failing all-8 rewrite did differently was reuse the donor's
    original offsets (32,0,0,128,96,0,32,64), which against ONE desc collapses into duplicate
    {desc, offset} pairs -- offset 0 three times, 32 twice.

    So spread the strips evenly over the index chunk's REAL data. Our 160-byte chunk holds a 4-byte
    (type, count) header plus 2*count bytes of indices; the padding after that is not real geometry,
    so every 32-byte window must end inside the real span.
    """
    prm, oct_, np_, no = _load(zpath)
    w, off, size, objOff, objBase, n = record_view(prm, oct_, prim)
    base = records_end(prm, oct_)
    vo, stride, vc, io_, isz = mesh_of(prm, desc)
    count = struct.unpack_from("<H", prm, io_ + 2)[0]
    real = 4 + 2 * count
    span = max(real - 32, 0)
    step = (span // max(n - 1, 1)) & ~1        # keep u16 alignment
    print("desc %d: index chunk %d bytes, %d indices -> %d real; %d slots, step %d"
          % (desc, isz, count, real, n, step))
    out = bytearray(oct_)
    for i in range(n):
        ref = struct.unpack_from("<I", oct_, objBase + i * 16)[0]
        o = min(i * step, span) if step else 0
        struct.pack_into("<II", out, base + ref, o, desc)   # {start, desc}
        print("   [%d] ref 0x%-6x -> desc %d offset %-4d  window [%d, %d) of %d real"
              % (i, ref, desc, o, o, o + 32, real))
    _write_zip(zpath, {no: bytes(out)})


def cmd_geomn(zpath, prim, desc, count):
    """Repoint only the FIRST `count` strips (in ref order) at `desc`, leaving the rest original.

    Bisect: 1 repointed strip keeps collision, 8 kills it. Somewhere between is the real constraint.
    Offsets are unique and inside the index chunk's real data, so duplicates are not the variable.
    """
    prm, oct_, np_, no = _load(zpath)
    w, off, size, objOff, objBase, n = record_view(prm, oct_, prim)
    base = records_end(prm, oct_)
    vo, stride, vc, io_, isz = mesh_of(prm, desc)
    idxcount = struct.unpack_from("<H", prm, io_ + 2)[0]
    real = 4 + 2 * idxcount
    span = max(real - 32, 0)
    refs = sorted(struct.unpack_from("<I", oct_, objBase + i * 16)[0] for i in range(n))
    step = (span // max(count - 1, 1)) & ~1 if count > 1 else 0
    out = bytearray(oct_)
    print("repointing %d of %d strips at desc %d (real index bytes %d)" % (count, n, desc, real))
    for i, ref in enumerate(refs):
        if i >= count:
            o0, d0 = struct.unpack_from("<II", oct_, base + ref)   # {start, desc}
            print("   [%d] ref 0x%-6x kept  desc %d offset %d" % (i, ref, d0, o0))
            continue
        o = min(i * step, span)
        struct.pack_into("<II", out, base + ref, o, desc)   # {start, desc}
        print("   [%d] ref 0x%-6x ->    desc %d offset %d" % (i, ref, desc, o))
    _write_zip(zpath, {no: bytes(out)})


def cmd_aligned(zpath, prim, desc, count):
    """Repoint the first `count` OBJECT-ARRAY entries at `desc`, on 32-BYTE-ALIGNED offsets.

    Confirmed by disassembly (RemapObjects 0x4cdbd0 -> 0x4cd440):
        nodes   = record+0x34, 6 bytes each (m_iInfo, m_iFirstChild, m_iFirstRef)
        objects = record+0x20+tree[0], 16 bytes each; a node covers
                  objects[m_iFirstRef ..  +((m_iInfo>>3)&0xFFF))
    So walk the OBJECT ARRAY in index order (what the nodes address), not ref-sorted order.

    Every real strip in the level starts on a 32-byte boundary; my earlier attempts used step 16 and
    step 38, which is the most likely reason they produced nothing. Only windows that fit entirely
    inside the index chunk's real data are used.
    """
    prm, oct_, np_, no = _load(zpath)
    w, off, size, objOff, objBase, n = record_view(prm, oct_, prim)
    base = records_end(prm, oct_)
    vo, stride, vc, io_, isz = mesh_of(prm, desc)
    idxcount = struct.unpack_from("<H", prm, io_ + 2)[0]
    real = 4 + 2 * idxcount
    windows = [o for o in range(0, real, 32) if o + 32 <= real]
    print("desc %d: %d indices -> %d real bytes; aligned windows %s" % (desc, idxcount, real, windows))
    info, ch, ref0 = struct.unpack_from("<HHH", oct_, off + 0x34)
    print("node[0]: count=%d firstChild=%d firstRef=%d" % ((info >> 3) & 0xFFF, ch, ref0))
    out = bytearray(oct_)
    use = min(count, len(windows), n)
    for i in range(use):
        ref = struct.unpack_from("<I", oct_, objBase + i * 16)[0]
        struct.pack_into("<II", out, base + ref, desc, windows[i])
        print("   obj[%d] ref 0x%-6x -> desc %d offset %d" % (i, ref, desc, windows[i]))
    for i in range(use, n):
        ref = struct.unpack_from("<I", oct_, objBase + i * 16)[0]
        o0, d0 = struct.unpack_from("<II", oct_, base + ref)   # {start, desc}
        print("   obj[%d] ref 0x%-6x kept desc %d offset %d" % (i, ref, d0, o0))
    _write_zip(zpath, {no: bytes(out)})


def cmd_strips(zpath, prim, desc):
    """Repoint every object entry at `desc` using VALID strip numbers.

    The second field of an 8-byte substrip entry is a TRIANGLE START NUMBER, 32 triangles per strip --
    not a byte offset. Verified across C01: for 1075 of 1084 collision meshes the strip list is exactly
    range(0, triangleCount, 32) (the 9 others are descs shared by two props, so their lists are simply
    duplicated). Compare ZRawStrip { u32 m_lLength; u32 m_lTriangleStartNr; ... }.

    Asking for a strip beyond the mesh's triangle count reads past the end and crashes the game, which
    is exactly what 0/32/64/96 did to our 24-triangle box. Spare object slots reuse the last valid
    strip rather than inventing one.
    """
    prm, oct_, np_, no = _load(zpath)
    w, off, size, objOff, objBase, n = record_view(prm, oct_, prim)
    base = records_end(prm, oct_)
    vo, stride, vc, io_, isz = mesh_of(prm, desc)
    icount = struct.unpack_from("<H", prm, io_ + 2)[0]
    tris = icount // 3
    valid = list(range(0, max(tris, 1), 32))
    print("desc %d: %d indices = %d triangles -> valid strips %s" % (desc, icount, tris, valid))
    out = bytearray(oct_)
    for i in range(n):
        ref = struct.unpack_from("<I", oct_, objBase + i * 16)[0]
        st = valid[min(i, len(valid) - 1)]
        struct.pack_into("<II", out, base + ref, st, desc)   # {start, desc}
        print("   obj[%d] ref 0x%-6x -> desc %d strip %d" % (i, ref, desc, st))
    _write_zip(zpath, {no: bytes(out)})


def cmd_build(zpath, prim, desc, keep_nodes=False):
    """The complete, self-consistent write: strips, AABBs, node tree, centre and scale together.

    Every earlier attempt had exactly one half right:
      cmd_apply  - my own AABBs, but strip numbers written as BYTE OFFSETS (invalid -> crash/nothing)
      cmd_strips - valid strip numbers, but the object AABBs left as the DONOR's, so the broad phase
                   descends into eight sub-boxes that no longer contain the geometry
    Changing a single entry always worked because the other seven kept AABB<->geometry agreement.

    Layout, all confirmed by disassembly (LoadInternColiTree 0x4c8cc0, Init 0x4cda90,
    RemapObjects 0x4cdbd0 -> 0x4cd440):
        +0x00 u32 size            (must not change: the loader walks records via ptr += size)
        +0x08 float origin[3]     +0x14 float scale   (scale != 0, else INT3)
        +0x20 u32 objOffset       +0x24 origin[3]     +0x30 scale
        +0x34 nodes, 6B  { m_iInfo, m_iFirstChild, m_iFirstRef }, count=(info>>3)&0xFFF
        +0x20+objOffset objects, 16B { u32 ref, u16 quantisedAABB[6] }
    Quantisation: q = (v - origin) * scale + 32768.
    """
    prm, oct_, np_, no = _load(zpath)
    w, off, size, objOff, objBase, n = record_view(prm, oct_, prim)
    base = records_end(prm, oct_)
    vo, stride, vc, io_, isz = mesh_of(prm, desc)
    icount = struct.unpack_from("<H", prm, io_ + 2)[0]
    tris = icount // 3
    valid = list(range(0, max(tris, 1), 32))

    def tri_verts(start):
        """world-space vertices of the triangles in strip `start` (32 triangles per strip)"""
        out = []
        for t in range(start, min(start + 32, tris)):
            for k in range(3):
                i = struct.unpack_from("<H", prm, io_ + 4 + (t * 3 + k) * 2)[0]
                if i < vc:
                    out.append(struct.unpack_from("<3f", prm, vo + i * stride))
        return out

    allv = tri_verts(0) if len(valid) == 1 else [v for s in valid for v in tri_verts(s)]
    if not allv:
        raise ValueError("no vertices resolved")
    xs = [v[0] for v in allv]; ys = [v[1] for v in allv]; zs = [v[2] for v in allv]
    org = ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0, (min(zs) + max(zs)) / 2.0)
    span = max(max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs), 1e-3)
    scale = 65536.0 / (span * 1.10)
    print("desc %d: %d triangles, strips %s" % (desc, tris, valid))
    print("  bbox (%.1f, %.1f, %.1f)-(%.1f, %.1f, %.1f)  origin (%.2f, %.2f, %.2f) scale %.2f"
          % (min(xs), min(ys), min(zs), max(xs), max(ys), max(zs), org[0], org[1], org[2], scale))

    def q(v, a):
        return max(0, min(65535, int(round((v - org[a]) * scale)) + 32768))

    out = bytearray(oct_)
    struct.pack_into("<4f", out, off + 0x08, org[0], org[1], org[2], scale)
    struct.pack_into("<4f", out, off + 0x24, org[0], org[1], org[2], scale)

    # The node tree is the ONE part synthesised rather than copied, and it was constant across every
    # failed build. KEEP the donor's tree: it already covers all n objects through whatever child
    # structure the compiler emitted, and the object slots keep their indices, so a tree written for
    # them stays valid when only their content changes.
    if keep_nodes:
        print("  nodes: KEPT from the donor (%d slots)" % ((objBase - off - 0x34) // 6))
    else:
        nodeBase = off + 0x34
        for i in range((objBase - nodeBase) // 6):
            vals = ((n << 3), 0, 0) if i == 0 else (0xcdcd, 0xcdcd, 0xcdcd)
            struct.pack_into("<HHH", out, nodeBase + i * 6, *vals)
        print("  node[0]: count=%d firstChild=0 firstRef=0   (%d node slots)"
              % (n, (objBase - nodeBase) // 6))

    for i in range(n):
        ref = struct.unpack_from("<I", oct_, objBase + i * 16)[0]
        st = valid[min(i, len(valid) - 1)]
        vv = tri_verts(st) or allv
        vx = [v[0] for v in vv]; vy = [v[1] for v in vv]; vz = [v[2] for v in vv]
        struct.pack_into("<I6H", out, objBase + i * 16, ref,
                         q(min(vx), 0), q(min(vy), 1), q(min(vz), 2),
                         q(max(vx), 0), q(max(vy), 1), q(max(vz), 2))
        struct.pack_into("<II", out, base + ref, st, desc)   # {start, desc}
        print("   obj[%d] ref 0x%-6x -> desc %d strip %-4d  aabb (%.0f,%.0f,%.0f)-(%.0f,%.0f,%.0f)"
              % (i, ref, desc, st, min(vx), min(vy), min(vz), max(vx), max(vy), max(vz)))
    _write_zip(zpath, {no: bytes(out)})


def cmd_newprop(zpath, prim, desc, like=None):
    """Give a prop its OWN collision record -- no donor prop's slot borrowed.

    Everything else for a donor-free prop already exists: build_custom_prop.py appends its own vertex,
    index, sidecar, mesh-record, description and PRIM HEADER chunks without touching any existing
    entry. The only borrowed thing left is the octree record, because a custom prim header inherits
    word7 from the template it was copied from.

    Layout facts this relies on (all measured, see memory):
      * records tile [0x15c70 .. sentinel); LoadInternColiTree walks them via `ptr += size` and the
        walk is bounded by the REGION, so inserting a record before the sentinel gets it walked
      * a 0xffffffff sentinel sits between the records and the substrip array
      * the substrip array is sized as "rest of file", so appending entries at EOF extends it
      * every existing substrip ref is an OFFSET FROM THE ARRAY BASE, and every existing word7 points
        before our insertion point -- so shifting the array does not invalidate anything

    Record built here (size 80, the same shape as a real 1-object record):
        +0x00 size  +0x04 vtable slot  +0x08 origin[3]+scale  +0x18 ptr  +0x1c 0
        +0x20 objOffset(32)  +0x24 origin[3]+scale  +0x34 nodes(6B)  +0x40 objects(16B)
    """
    prm, oct_, np_, no = _load(zpath)
    hs = prim_headers(prm)
    if prim not in hs:
        raise LookupError("prim %d is not a prim header" % prim)
    phoff, w = hs[prim]
    base = records_end(prm, oct_)                 # = sentinel + 4
    sentinel = base - 4
    vo, stride, vc, io_, isz = mesh_of(prm, desc)
    icount = struct.unpack_from("<H", prm, io_ + 2)[0]
    tris = icount // 3
    starts = list(range(0, max(tris, 1), 32))

    def tri_verts(st):
        out = []
        for t in range(st, min(st + 32, tris)):
            for k in range(3):
                i = struct.unpack_from("<H", prm, io_ + 4 + (t * 3 + k) * 2)[0]
                if i < vc:
                    out.append(struct.unpack_from("<3f", prm, vo + i * stride))
        return out

    allv = [v for st in starts for v in tri_verts(st)]
    if not allv:
        raise ValueError("no vertices resolved for desc %d" % desc)
    xs = [v[0] for v in allv]; ys = [v[1] for v in allv]; zs = [v[2] for v in allv]
    org = ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0, (min(zs) + max(zs)) / 2.0)
    span = max(max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs), 1e-3)
    scale = 65536.0 / (span * 1.10)

    def q(v, a):
        return max(0, min(65535, int(round((v - org[a]) * scale)) + 32768))

    nobj = len(starts)
    nodeBytes = 12 if nobj <= 2 else ((nobj + 1) // 2) * 12      # keep 16-alignment headroom
    objOff = 0x14 + nodeBytes
    size = 0x20 + objOff + nobj * 16
    if size % 16:
        pad = 16 - (size % 16)
        nodeBytes += pad; objOff += pad; size += pad

    old_entries = (len(oct_) - base) // 8
    rec = bytearray(size)
    struct.pack_into("<I", rec, 0x00, size)
    struct.pack_into("<I", rec, 0x04, 0x01286270)                # vtable slot; patched at load
    struct.pack_into("<4f", rec, 0x08, org[0], org[1], org[2], scale)
    struct.pack_into("<I", rec, 0x18, 0)                         # tree ptr; set at load
    struct.pack_into("<I", rec, 0x20, objOff)
    struct.pack_into("<4f", rec, 0x24, org[0], org[1], org[2], scale)
    for i in range(nodeBytes // 6):
        vals = ((nobj << 3), 0, 0) if i == 0 else (0xcdcd, 0xcdcd, 0xcdcd)
        struct.pack_into("<HHH", rec, 0x34 + i * 6, *vals)
    new_sub = bytearray()
    for i, st in enumerate(starts):
        ref = (old_entries + i) * 8                              # appended at the array's end
        vv = tri_verts(st) or allv
        vx = [v[0] for v in vv]; vy = [v[1] for v in vv]; vz = [v[2] for v in vv]
        struct.pack_into("<I6H", rec, 0x20 + objOff + i * 16, ref,
                         q(min(vx), 0), q(min(vy), 1), q(min(vz), 2),
                         q(max(vx), 0), q(max(vy), 1), q(max(vz), 2))
        new_sub += struct.pack("<II", st, desc)                  # {start, desc}

    if like is not None:
        # Build the record with the SHAPE of a proven one instead of a minimal single-node tree.
        # A minimal record blocks the player (box query reaches it) but he sinks through the top
        # (the downward ground LINE query behaves differently), and the difference appeared exactly
        # when we stopped borrowing the donor's record. So copy the template's node tree and object
        # count verbatim and only substitute our origin/scale, AABBs and strip refs.
        lw, loff, lsize, lobjOff, lobjBase, ln = record_view(prm, oct_, like)
        rec = bytearray(oct_[loff:loff + lsize])
        struct.pack_into("<4f", rec, 0x08, org[0], org[1], org[2], scale)
        struct.pack_into("<4f", rec, 0x24, org[0], org[1], org[2], scale)
        objOff, size, nobj = lobjOff, lsize, ln
        new_sub = bytearray()
        for i in range(nobj):
            st = starts[min(i, len(starts) - 1)]
            ref = (old_entries + i) * 8
            vv = tri_verts(st) or allv
            vx = [v[0] for v in vv]; vy = [v[1] for v in vv]; vz = [v[2] for v in vv]
            struct.pack_into("<I6H", rec, 0x20 + objOff + i * 16, ref,
                             q(min(vx), 0), q(min(vy), 1), q(min(vz), 2),
                             q(max(vx), 0), q(max(vy), 1), q(max(vz), 2))
            new_sub += struct.pack("<II", st, desc)
        print("   shaped after prim %d: size %d, %d objects, node tree copied verbatim"
              % (like, size, nobj))

    out = bytes(oct_[:sentinel]) + bytes(rec) + bytes(oct_[sentinel:]) + bytes(new_sub)
    newprm = bytearray(prm)
    struct.pack_into("<I", newprm, phoff + 7 * 4, sentinel + 5)  # word7 -> our record
    print("prim %d: own collision record inserted at .oct 0x%x (size %d, %d object(s))"
          % (prim, sentinel, size, nobj))
    print("   word7 0x%x -> 0x%x" % (w[7], sentinel + 5))
    print("   substrip entries appended at index %d (refs %s)"
          % (old_entries, [hex((old_entries + i) * 8) for i in range(nobj)]))
    print("   origin (%.2f, %.2f, %.2f) scale %.2f ; strips %s" % (org + (scale, starts)))
    print("   .oct %d -> %d bytes ; array base 0x%x -> 0x%x"
          % (len(oct_), len(out), base, base + size))
    _write_zip(zpath, {no: bytes(out), np_: bytes(newprm)})


def cmd_colmesh(zpath, prim, srcdesc):
    """Append a COLLISION-ONLY mesh with outward normals and point the prop's strips at it.

    Render and collision have been sharing one index buffer, so every winding experiment traded one
    for the other: the orientation that renders correctly gives the top face a downward normal, and
    flipping it for walkability makes the near faces see-through. They are only coupled because the
    substrip entry happens to name the same description chunk the draw list uses -- nothing requires
    that. A description chunk referenced ONLY by a substrip entry is never drawn.

    So append: index chunk (same triangles, outward winding) + sidecar + mesh record + description,
    reusing the existing vertex chunk, and repoint the prop's substrip entries at the new description.
    The draw list is untouched, so the prop looks exactly as before.
    """
    prm, oct_, np_, no = _load(zpath)
    toc, num = _toc(prm)
    w, off, size, objOff, objBase, n = record_view(prm, oct_, prim)
    base = records_end(prm, oct_)
    so = _entry(prm, srcdesc)[0]
    dw = struct.unpack_from("<16I", prm, so)
    mo = _entry(prm, dw[10])[0]
    sc = struct.unpack_from("<I", prm, mo)[0]
    sco = _entry(prm, sc)[0]
    vcount, vchunk, used, ichunk = struct.unpack_from("<IIII", prm, sco)
    vo, vsz = _entry(prm, vchunk)[:2]
    io_, isz = _entry(prm, ichunk)[:2]
    stride = vsz // vcount
    icount = struct.unpack_from("<H", prm, io_ + 2)[0]
    idx = list(struct.unpack_from("<%dH" % icount, prm, io_ + 4))
    verts = [struct.unpack_from("<3f", prm, vo + i * stride) for i in range(vcount)]
    cx = sum(v[0] for v in verts) / vcount
    cy = sum(v[1] for v in verts) / vcount
    cz = sum(v[2] for v in verts) / vcount

    flipped = 0
    for t in range(icount // 3):
        a, b, c = (verts[i] for i in idx[t*3:t*3+3])
        u = (b[0]-a[0], b[1]-a[1], b[2]-a[2]); v = (c[0]-a[0], c[1]-a[1], c[2]-a[2])
        nx = u[1]*v[2]-u[2]*v[1]; ny = u[2]*v[0]-u[0]*v[2]; nz = u[0]*v[1]-u[1]*v[0]
        mx = (a[0]+b[0]+c[0])/3-cx; my = (a[1]+b[1]+c[1])/3-cy; mz = (a[2]+b[2]+c[2])/3-cz
        if nx*mx + ny*my + nz*mz <= 0:                       # make every face point outward
            idx[t*3+1], idx[t*3+2] = idx[t*3+2], idx[t*3+1]
            flipped += 1

    def ent(cid):
        return struct.unpack_from("<IIII", prm, toc + cid * 16)

    new_i, new_s, new_m, new_d = num, num + 1, num + 2, num + 3
    idata = struct.pack("<HH", 1, icount) + struct.pack("<%dH" % icount, *idx)
    while len(idata) % 16:
        idata += bytes(1)
    sidecar = struct.pack("<IIII", vcount, vchunk, used, new_i)
    meshrec = struct.pack("<IIII", new_s, 0, 0, 0)
    desc = bytearray(prm[so:so + 64])
    struct.pack_into("<I", desc, 40, new_m)
    _, _, iflags, ipad = ent(ichunk)
    _, _, sflags, spad = ent(sc)
    _, _, mflags, mpad = ent(dw[10])
    _, _, dflags, dpad = ent(srcdesc)
    new_chunks = [(idata, iflags, ipad), (sidecar, sflags, spad),
                  (meshrec, mflags, mpad), (bytes(desc), dflags, dpad)]

    # build_custom_prop.py appends chunk DATA after the table, so the table sits mid-file. Keep every
    # existing byte where it is (all chunk offsets stay valid), append the new data at EOF, then write
    # a grown copy of the table after that and repoint the header. The old table bytes become dead
    # space, which costs nothing. The header stores the table offset TWICE (word0 and word2) -- leaving
    # word2 stale is what corrupted an earlier build.
    body = bytearray(prm)
    entries = []
    for data, fl, pd in new_chunks:
        entries.append((len(body), len(data), fl, pd))
        body += data
    newtoc = len(body)
    body += prm[toc: toc + num * 16]
    for o2, sz2, fl, pd in entries:
        body += struct.pack("<IIII", o2, sz2, fl, pd)
    struct.pack_into("<I", body, 0, newtoc)
    struct.pack_into("<I", body, 4, num + 4)
    struct.pack_into("<I", body, 8, newtoc)

    noct = bytearray(oct_)
    for i in range(n):
        ref = struct.unpack_from("<I", oct_, objBase + i * 16)[0]
        st, _old = struct.unpack_from("<II", oct_, base + ref)
        struct.pack_into("<II", noct, base + ref, st, new_d)
    print("collision-only mesh appended: index %d, sidecar %d, meshrec %d, description %d"
          % (new_i, new_s, new_m, new_d))
    print("   %d of %d triangles flipped to outward normals" % (flipped, icount // 3))
    print("   prim %d's %d strip(s) now reference desc %d; the draw list is untouched"
          % (prim, n, new_d))
    _write_zip(zpath, {np_: bytes(body), no: bytes(noct)})


def cmd_poke(zpath, ref, desc, off):
    """Write one triangle-array entry: ref -> {desc, off}. For minimal, targeted experiments.

    The array turns out to have ordering structure that my earlier rewrites destroyed: within a prop's
    run the description-chunk ids ASCEND, and within one desc the offsets run 32, 64, 96, 128 ... with
    0 last, apparently closing the group. Both failed edits broke that ordering, which is the leading
    explanation for why even a real, known-good chunk id (4345) produced no collision.
    """
    prm, oct_, np_, no = _load(zpath)
    base = records_end(prm, oct_)
    was = struct.unpack_from("<II", oct_, base + ref)[::-1]   # shown as (desc, start)
    out = bytearray(oct_)
    struct.pack_into("<II", out, base + ref, off, desc)   # {start, desc}
    print("ref 0x%x : {desc %d, off %d} -> {desc %d, off %d}" % (ref, was[0], was[1], desc, off))
    _write_zip(zpath, {no: bytes(out)})


def cmd_noop(zpath):
    """Control: rebuild the archive through the exact same writer, changing NO bytes.

    Three different .oct edits all produced "no collision", including one that only swapped a chunk id
    for another prop's known-working chunk. That pattern is suspicious enough that the writer itself
    has to be ruled out before drawing any more conclusions about the format: if collision is gone
    after a no-op rebuild, every earlier negative result was measuring my zip writer, not the data.
    """
    prm, oct_, np_, no = _load(zpath)
    _write_zip(zpath, {})
    print("rebuilt with no content changes -- if collision is now gone, the writer is the bug")


def _write_zip(zpath, replace):
    zpath = Path(zpath)
    orig = zpath.with_suffix(zpath.suffix + ".COLIBAK")
    if not orig.exists():
        shutil.copy2(zpath, orig)
        print("backed up -> %s" % orig.name)
    tmp = zpath.with_suffix(".tmp")
    src = zipfile.ZipFile(zpath)
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
        for it in src.infolist():
            data = replace.get(it.filename)
            if data is None:
                data = src.read(it.filename)
            zi = zipfile.ZipInfo(it.filename, date_time=it.date_time)
            zi.compress_type = it.compress_type
            zi.external_attr = it.external_attr
            dst.writestr(zi, data)
    src.close()
    tmp.replace(zpath)


def cmd_restore(zpath):
    zpath = Path(zpath)
    bak = zpath.with_suffix(zpath.suffix + ".COLIBAK")
    if not bak.exists():
        print("no %s to restore from" % bak.name)
        return 1
    shutil.copy2(bak, zpath)
    print("restored %s from %s" % (zpath.name, bak.name))
    return 0


def main(argv):
    if len(argv) < 3:
        print(__doc__)
        return 2
    what, z = argv[1], argv[2]
    if what == "show":
        cmd_show(z, int(argv[3]))
    elif what == "apply":
        cmd_apply(z, int(argv[3]), int(argv[4]))
    elif what == "geom":
        cmd_geom(z, int(argv[3]), int(argv[4]))
    elif what == "geomu":
        cmd_geomu(z, int(argv[3]), int(argv[4]))
    elif what == "geomn":
        cmd_geomn(z, int(argv[3]), int(argv[4]), int(argv[5]))
    elif what == "aligned":
        cmd_aligned(z, int(argv[3]), int(argv[4]), int(argv[5]))
    elif what == "strips":
        cmd_strips(z, int(argv[3]), int(argv[4]))
    elif what == "build":
        cmd_build(z, int(argv[3]), int(argv[4]))
    elif what == "build2":
        cmd_build(z, int(argv[3]), int(argv[4]), keep_nodes=True)
    elif what == "colmesh":
        cmd_colmesh(z, int(argv[3]), int(argv[4]))
    elif what == "newprop":
        cmd_newprop(z, int(argv[3]), int(argv[4]),
                    like=int(argv[5]) if len(argv) > 5 else None)
    elif what == "noop":
        cmd_noop(z)
    elif what == "poke":
        cmd_poke(z, int(argv[3], 0), int(argv[4]), int(argv[5]))
    elif what == "restore":
        return cmd_restore(z)
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
