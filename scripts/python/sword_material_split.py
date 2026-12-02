"""Give Hiro's sword its OWN material + texture so reskinning it no longer affects enemy samurai.

THE PROBLEM (proven, two independent methods):
  Hiro's sword blade (PRM chunk 307 in C01) and the samurai sword (chunks 256/340) are different
  meshes that both reference the SAME material index 15 = "Weapons/Sword_Ninja_01_WPN_LN".
  Live GPU capture (matprobe) and static file analysis agree exactly: the vertex counts of the
  meshes sharing material 15 (244 / 299 / 38) match the recorded draw signatures
  244,205=hiro_sword  299,271=shared_tex_partner  38,44=hiro_sword_part2.

THE FIX (pure file edit - no ninja.exe patch):
  1. .TEX  append a copy of the sword diffuse texture carrying a NEW, unused TXID.
  2. .MAT  append a clone of material 15 whose mapDiffuse TXID points at that new texture,
           and register it in the material table at an index no mesh currently uses.
  3. .prm  repoint Hiro's sword description chunks at the new material index.
  Enemies keep material 15 / the original texture; Hiro gets his own.

FORMAT NOTES (all verified against C01 this session):
  .MAT header  [0],[1],[3] are file offsets; [1] -> material table, 2048 u32 slots, 438 used.
               table[idx] points 12 bytes PAST that material's INST record.
               A material is: [N-entry BIND block][NAME][BIND->block][INST->NAME], and the
               BIND record's high/low word carries N (20 for the sword material).
               Textures are referenced by a TXID value inside each TEXT sub-block, NOT by name.
  .TEX  entries are '1TXD1TXD' records; entry size is the u32 4 bytes BEFORE the magic;
               the entry's TXID is the u32 at magic+8; the name is a C string at magic+32.
  .prm  a mesh's material index is the HIGH 16 BITS of word 4 of its 64-byte description chunk
               (first word 0x0008xxxx); word 10 -> mesh record -> sidecar -> vertex chunk.
"""
import struct

MAGIC = b'1TXD1TXD'


# ── tagged-record helpers (FourCC is stored byte-reversed) ───────────────────
def fourcc(tag: str) -> int:
    return struct.unpack('<I', tag.encode('latin-1')[::-1])[0]


def tag_of(v: int):
    b = struct.pack('<I', v)[::-1]
    return b.decode('latin-1') if all(32 <= c < 127 for c in b) else None


def cstr(buf, off, limit=120):
    end = off
    while end < len(buf) and buf[end] != 0 and end - off < limit:
        end += 1
    return buf[off:end].decode('latin-1', 'replace')


# ── .TEX ─────────────────────────────────────────────────────────────────────
def tex_entries(tex):
    """[(ordinal, magic_off, entry_start, entry_size, txid, name)] in file order."""
    out, pos = [], 0
    while True:
        i = tex.find(MAGIC, pos)
        if i < 0:
            break
        size = struct.unpack_from('<I', tex, i - 4)[0]
        txid = struct.unpack_from('<I', tex, i + 8)[0]
        out.append((len(out), i, i - 4, size, txid, cstr(tex, i + 32)))
        pos = i + 8
    return out


def tex_append_copy(tex, src_ordinal, new_txid, new_name):
    """Insert a copy of an existing texture entry (new TXID + name) just after the last entry,
    before the header-referenced tail regions, and fix up the header offsets."""
    tex = bytearray(tex)
    ents = tex_entries(tex)
    src = next(e for e in ents if e[0] == src_ordinal)
    _, magic, start, size, _, _ = src
    blob = bytearray(tex[start:start + size])

    # TXID lives at magic+8; magic sits 4 bytes into the entry blob
    struct.pack_into('<I', blob, 4 + 8, new_txid)

    # The name at magic+32 is a C string and the PIXEL DATA STARTS RIGHT AFTER ITS TERMINATOR,
    # so the replacement must keep the terminator at the exact same offset. Pad with '_' (not
    # NULs - an early NUL moves the terminator and shifts every mip offset, which silently
    # breaks the mip-size check and leaves the copy un-patchable).
    name_off = 4 + 32
    old = cstr(blob, name_off)
    raw = new_name.encode('latin-1')
    if len(raw) > len(old):
        raise ValueError(f"new texture name {new_name!r} longer than the {len(old)}-byte field")
    blob[name_off:name_off + len(old) + 1] = raw + b'_' * (len(old) - len(raw)) + b'\0'

    h = list(struct.unpack_from('<4I', tex, 0))
    insert_at = h[0]                      # start of the tail regions == end of entry data
    if not (0 < insert_at <= len(tex)):
        raise ValueError("unexpected .TEX header layout")
    out = bytearray(tex[:insert_at]) + blob + bytearray(tex[insert_at:])
    delta = len(blob)
    for k in (0, 1):
        if h[k]:
            struct.pack_into('<I', out, k * 4, h[k] + delta)
    if h[3] > 0x1000:                     # only bump [3] when it is genuinely an offset
        struct.pack_into('<I', out, 12, h[3] + delta)

    # The region at header[0] is the TXID -> entry-offset LOOKUP TABLE (verified: it matches
    # entry_start for 299/299 textures in C01). Without an entry here the engine resolves the
    # texture to nothing and the mesh renders BLACK as soon as something forces a re-bind
    # (e.g. walking into another area), even though the pixel data is present and correct.
    # Existing slots stay valid because the insertion happens after all entry data.
    table = h[0] + delta
    slots = (h[1] - h[0]) // 4
    if not (0 <= new_txid < slots):
        raise ValueError(f"TXID {new_txid} outside the {slots}-slot .TEX lookup table")
    struct.pack_into('<I', out, table + new_txid * 4, insert_at)
    return bytes(out), insert_at


# ── .MAT ─────────────────────────────────────────────────────────────────────
def mat_table_offset(mat):
    return struct.unpack_from('<4I', mat, 0)[1]


TRAILER_SIZE = 36        # the block a table entry points at
TRAILER_INST_OFF = 0x1c  # ...whose +0x1c word is the pointer to the material's INST record


def mat_material(mat, idx):
    """-> dict(trailer, inst, name_bind, bind_rec, block, count, name) for a table index, or None.

    A table entry points at a 36-byte trailer, and the INST pointer lives at trailer+0x1c.
    (Reading INST as `entry-12` happens to work in C01 but is wrong in general - it fails on
    ~8% of materials in C01 and on the sword material in C03_EarthCastle.)"""
    tbl = mat_table_offset(mat)
    off = struct.unpack_from('<I', mat, tbl + idx * 4)[0]
    if not off or off + TRAILER_SIZE > len(mat):
        return None
    inst = struct.unpack_from('<I', mat, off + TRAILER_INST_OFF)[0]
    if not inst or inst + 12 > len(mat):
        return None
    if tag_of(struct.unpack_from('<I', mat, inst)[0]) != 'INST':
        return None
    name_bind = struct.unpack_from('<I', mat, inst + 4)[0]
    bt, bv, bx = struct.unpack_from('<III', mat, inst - 12)
    if tag_of(bt) != 'BIND':
        return None
    name = None
    if tag_of(struct.unpack_from('<I', mat, name_bind)[0]) == 'NAME':
        name = cstr(mat, struct.unpack_from('<I', mat, name_bind + 4)[0])
    return dict(trailer=off, inst=inst, name_bind=name_bind, bind_rec=inst - 12,
                block=bv, count=bx & 0xffff, name=name)


def mat_diffuse_txid(mat, idx):
    m = mat_material(mat, idx)
    if not m:
        return None
    for k in range(m['count']):
        t, v, x = struct.unpack_from('<III', mat, m['block'] + k * 12)
        if tag_of(t) != 'TEXT':
            continue
        st, sv, sx = struct.unpack_from('<III', mat, v)
        if cstr(mat, sv) != 'mapDiffuse':
            continue
        for j in range(x & 0xffff):
            t2, v2, _ = struct.unpack_from('<III', mat, v + j * 12)
            if tag_of(t2) == 'TXID':
                return v2
    return None


def mat_used_txids(mat):
    used = set()
    tbl = mat_table_offset(mat)
    for idx in range(2048):
        off = struct.unpack_from('<I', mat, tbl + idx * 4)[0]
        if not off:
            continue
        m = mat_material(mat, idx)
        if not m:
            continue
        for k in range(m['count']):
            t, v, x = struct.unpack_from('<III', mat, m['block'] + k * 12)
            if tag_of(t) != 'TEXT':
                continue
            for j in range(x & 0xffff):
                t2, v2, _ = struct.unpack_from('<III', mat, v + j * 12)
                if tag_of(t2) == 'TXID':
                    used.add(v2)
    return used


def rsta_entries(blob):
    """A render-state sub-block as [(tag, value, x)] -- 12 bytes each, same shape as a material."""
    return [struct.unpack_from('<III', blob, k * 12) for k in range(len(blob) // 12)]


def _rsta_prop(mat, m):
    """(entry index, sub-block offset, count) of a material's RSTA property, or None."""
    for k in range(m['count']):
        t, v, x = struct.unpack_from('<III', mat, m['block'] + k * 12)
        if tag_of(t) == 'RSTA':
            return k, v, x & 0xffff
    return None


def mat_clone_material(mat, src_idx, dst_idx, new_txid, new_name, rsta_from=None):
    """Append a clone of material `src_idx` whose mapDiffuse TXID is `new_txid`, and register it
    at table slot `dst_idx`. Returns (new_mat_bytes, info).

    `rsta_from=(other_mat_bytes, index)` also ports THAT material's render state into the clone,
    which is what importing a material from another level needs. It matters: an imported tent
    canvas cloned from a local wood material rendered black and one-sided, because fabric carries
    BENA=1, BMOD='TRANS', OPAC=1.0 and CULL='TwoSided' while wood blends nothing and culls
    'DontCare' -- and no material in C01 had the fabric state to be found as a donor. The enum
    names are strings, so they are copied across too: their offsets mean nothing in this file."""
    mat = bytearray(mat)
    src = mat_material(mat, src_idx)
    if not src:
        raise ValueError(f"material {src_idx} not resolvable")

    # locate the mapDiffuse TEXT entry within the source block
    diff_k = diff_sub = diff_n = None
    for k in range(src['count']):
        t, v, x = struct.unpack_from('<III', mat, src['block'] + k * 12)
        if tag_of(t) != 'TEXT':
            continue
        st, sv, sx = struct.unpack_from('<III', mat, v)
        if cstr(mat, sv) == 'mapDiffuse':
            diff_k, diff_sub, diff_n = k, v, x & 0xffff
            break
    if diff_sub is None:
        raise ValueError("source material has no mapDiffuse TEXT block")

    h = list(struct.unpack_from('<4I', mat, 0))
    base = h[0]                                    # insert before the tail tables
    blob = bytearray()

    def cur():
        return base + len(blob)

    # 1. cloned mapDiffuse sub-block, with the TXID swapped
    sub_off = cur()
    sub = bytearray(mat[diff_sub:diff_sub + diff_n * 12])
    for j in range(diff_n):
        t2, v2, x2 = struct.unpack_from('<III', sub, j * 12)
        if tag_of(t2) == 'TXID':
            struct.pack_into('<I', sub, j * 12 + 4, new_txid)
    blob += sub

    # 2. cloned BIND block, repointing the mapDiffuse TEXT at our sub-block
    block_off = cur()
    blk = bytearray(mat[src['block']:src['block'] + src['count'] * 12])
    struct.pack_into('<I', blk, diff_k * 12 + 4, sub_off)
    blob += blk

    # 2b. the render state, when it is imported from another level. Entries are copied as they
    #     are, except that a STRING-valued one (x high word 1, length in the low word) points into
    #     the SOURCE file: its text is appended here and the entry repointed.
    ported_rsta = None
    if rsta_from:
        smat, sidx = rsta_from
        sm = mat_material(smat, sidx)
        sp = _rsta_prop(smat, sm) if sm else None
        dp = _rsta_prop(mat, src)
        if sp and dp:
            _sk, s_sub, s_n = sp
            ents = []
            for t, v, x in rsta_entries(bytes(smat[s_sub:s_sub + s_n * 12])):
                if (x >> 16) == 1 and v:
                    txt = cstr(smat, v)
                    off = cur()
                    blob += txt.encode('latin-1') + bytes(1)
                    while len(blob) % 4:
                        blob += bytes(1)
                    v = off
                    x = (x & 0xffff0000) | (len(txt) + 1)
                ents.append((t, v, x))
            rsta_off = cur()
            for t, v, x in ents:
                blob += struct.pack('<III', t, v, x)
            # repoint the cloned block's own RSTA property at it, with the SOURCE's entry count
            dk = dp[0]
            struct.pack_into('<I', blk, dk * 12 + 4, rsta_off)
            struct.pack_into('<I', blk, dk * 12 + 8, (3 << 16) | len(ents))
            blob[block_off - base:block_off - base + len(blk)] = blk
            ported_rsta = rsta_off

    # 3. name string
    name_off = cur()
    blob += new_name.encode('latin-1') + b'\0'
    while len(blob) % 4:
        blob += b'\0'

    # 4. NAME bind, BIND record, INST record (same shapes as the source material)
    _, _, src_name_x = struct.unpack_from('<III', mat, src['name_bind'])
    name_bind_off = cur()
    blob += struct.pack('<III', fourcc('NAME'), name_off,
                        (src_name_x & 0xffff0000) | (len(new_name) + 1))

    _, _, src_bind_x = struct.unpack_from('<III', mat, src['bind_rec'])
    bind_off = cur()
    blob += struct.pack('<III', fourcc('BIND'), block_off, src_bind_x)

    _, _, src_inst_x = struct.unpack_from('<III', mat, src['inst'])
    inst_off = cur()
    blob += struct.pack('<III', fourcc('INST'), name_bind_off, src_inst_x)

    # 5. the trailer the material table actually points at: clone the source's and repoint
    #    its embedded INST pointer at our new INST record.
    trailer_off = cur()
    trailer = bytearray(mat[src['trailer']:src['trailer'] + TRAILER_SIZE])
    struct.pack_into('<I', trailer, TRAILER_INST_OFF, inst_off)
    blob += trailer

    out = bytearray(mat[:base]) + blob + bytearray(mat[base:])
    delta = len(blob)
    for k in (0, 1, 3):
        if h[k] > 0x1000:
            struct.pack_into('<I', out, k * 4, h[k] + delta)

    tbl = mat_table_offset(out)
    struct.pack_into('<I', out, tbl + dst_idx * 4, trailer_off)
    return bytes(out), dict(sub=sub_off, block=block_off, name=name_off,
                            inst=inst_off, trailer=trailer_off, table=tbl, index=dst_idx,
                            rsta=ported_rsta)


# ── .prm ─────────────────────────────────────────────────────────────────────
def prm_toc(prm):
    return struct.unpack_from('<II', prm, 0)


def prm_entry(prm, toc, i):
    return struct.unpack_from('<IIII', prm, toc + i * 16)


def prm_desc_chunks(prm):
    """[(chunk_id, file_off, words)] for every 64-byte 0x0008-type description chunk."""
    toc, num = prm_toc(prm)
    out = []
    for cid in range(num):
        o, s, f, p = prm_entry(prm, toc, cid)
        if s != 64 or o + 64 > len(prm):
            continue
        w = struct.unpack_from('<16I', prm, o)
        if (w[0] >> 16) == 0x0008:
            out.append((cid, o, w))
    return out


def prm_desc_vertex_chunk(prm, w):
    """description word10 -> mesh record -> sidecar -> (vertex_chunk, vertex_count)."""
    toc, num = prm_toc(prm)
    mr = w[10]
    if not (0 <= mr < num):
        return None
    mo, ms, _, _ = prm_entry(prm, toc, mr)
    if ms != 16:
        return None
    sc = struct.unpack_from('<I', prm, mo)[0]
    if not (0 <= sc < num):
        return None
    so, ss, _, _ = prm_entry(prm, toc, sc)
    if ss != 16:
        return None
    vcount, vchunk, used, ichunk = struct.unpack_from('<IIII', prm, so)
    return vchunk, vcount


def prm_set_material(prm, desc_off, new_idx):
    prm = bytearray(prm)
    w4 = struct.unpack_from('<I', prm, desc_off + 16)[0]
    struct.pack_into('<I', prm, desc_off + 16, (new_idx << 16) | (w4 & 0xffff))
    return bytes(prm)


# ── whole-level operation ────────────────────────────────────────────────────
NEW_TEX_NAME = "Weapons/Sword_Hiro_01_WPN_LN"
NEW_MAT_NAME = "Weapons/Sword_Hiro_01_WPN_LN"
# Hiro's sword is chunks 307 + 312 + 1036 on the shared samurai material; all three move together
# onto his own material so a reskin cannot touch the enemy swords. 307 is the sword model itself
# (it is also the mesh-swap target).
#
# NOT FOUND: the scabbard Hiro actually sheathes into. Everything on the sword texture has been
# enumerated - only 307/312/1036 are Hiro's - and none of the 16 parts in the studio model is a
# sheath, so it is either drawn from a chunk the model capture never saw, or it uses an unrelated
# texture. Finding it needs a live draw capture, not more static inference.

# Hiro's sword parts carry chunk flag 2 (attached/skinned character props); the samurai swords
# and the other meshes sharing the sword material are flag 1. Verified in C01: flag 2 selects
# exactly {blade 307, sheath 312, part2 1036} - matching the live matprobe draw signatures
# 244,205=hiro_sword and 38,44=hiro_sword_part2 - while the 299-vert samurai swords are flag 1.
HIRO_CHUNK_FLAG = 2


def find_sword_material(prm):
    """-> (material_index, [(desc_id, desc_off, vchunk, vcount, flags)]) for the sword material."""
    import level_chunk_finder
    chunks = level_chunk_finder.locate(bytearray(prm))
    if not chunks.get('blade'):
        raise LookupError("sword blade not found in this level")
    blade_vc = chunks['blade'][0]
    toc, num = prm_toc(prm)

    mat_idx = None
    for cid, off, w in prm_desc_chunks(prm):
        r = prm_desc_vertex_chunk(prm, w)
        if r and r[0] == blade_vc:
            o, s, f, p = prm_entry(prm, toc, blade_vc)
            if f == HIRO_CHUNK_FLAG:
                mat_idx = w[4] >> 16
                break
    if mat_idx is None:
        raise LookupError("could not determine the sword material index from the blade chunk")

    parts = []
    for cid, off, w in prm_desc_chunks(prm):
        if (w[4] >> 16) != mat_idx:
            continue
        r = prm_desc_vertex_chunk(prm, w)
        if not r:
            continue
        vc, vcount = r
        o, s, f, p = prm_entry(prm, toc, vc)
        if f == HIRO_CHUNK_FLAG:
            parts.append((cid, off, vc, vcount, f))
    return mat_idx, parts


def split_group(prm, mat, tex, src_material, group, tex_name, mat_name):
    """Move `group` (desc chunks from find_sword_material) onto a fresh clone of `src_material`
    backed by its own copy of that material's diffuse texture. Chainable: every offset is
    re-derived from the current headers, so repeated calls stack safely."""
    src_txid = mat_diffuse_txid(mat, src_material)
    if src_txid is None:
        raise LookupError(f"material {src_material} has no mapDiffuse TXID")

    ents = tex_entries(tex)
    src = next((e for e in ents if e[4] == src_txid), None)
    if src is None:
        raise LookupError(f"no .TEX entry carries TXID {src_txid}")

    new_txid = max(max(e[4] for e in ents), max(mat_used_txids(mat) or {0})) + 1

    # The material table is a DENSE array: slot 0 is empty and slots 1..N are all filled, with no
    # holes, in every level. The engine walks it until it hits a zero, so a new material MUST go at
    # last_used + 1. Appending at a fixed index (this used to hardcode 438, taken from C01) leaves a
    # gap in any level with fewer materials - the entry is then never reached and the mesh silently
    # DISAPPEARS. That broke the sword in 15 of 22 levels while looking fine in C01.
    tbl = struct.unpack_from('<2048I', mat, mat_table_offset(mat))
    used = [i for i, v in enumerate(tbl) if v]
    if not used:
        raise LookupError("material table is empty")
    new_idx = max(used) + 1
    if new_idx >= len(tbl):
        raise LookupError(f"material table full ({new_idx} >= {len(tbl)} slots)")

    tex = tex_append_copy(tex, src[0], new_txid, tex_name)[0]
    mat = mat_clone_material(mat, src_material, new_idx, new_txid, mat_name)[0]
    for cid, off, vc, vcount, f in group:
        prm = prm_set_material(prm, off, new_idx)

    return prm, mat, tex, dict(new_material=new_idx, new_txid=new_txid,
                               parts=[(cid, vc, vcount) for cid, off, vc, vcount, f in group])


def _strip_dxt1_block(tex, o):
    c0, c1 = struct.unpack_from("<HH", tex, o)
    if c0 <= c1:
        new_c0 = c0 if c0 > 0 else 1
        struct.pack_into("<HH", tex, o, new_c0, new_c0 - 1)
        struct.pack_into("<I", tex, o + 4, 0)   # every pixel -> index 0 (new_c0's color)


def force_opaque_dxt1(tex, name):
    """Neutralize any DXT1 1-bit-alpha blocks (c0<=c1, index 3 = transparent) in the named TEX
    entry, ACROSS ITS WHOLE MIP CHAIN, replacing each with a solid block referencing only c0. Used
    right after tex_append_copy on a mesh-swap target's private texture clone: the ORIGINAL shared
    weapon textures often have small legitimately-transparent regions (baked in from the original
    asset, e.g. Club_Samurai_Large_01_WPN_LN is ~5.7% cutout blocks at mip0 alone) that a custom
    imported model's own UV layout can easily land on by chance, rendering part of it invisible --
    stripping alpha from Futo's own private copy makes a mesh swap immune to this regardless of the
    import's UVs.

    MIP0-ONLY, DELIBERATELY: an earlier version walked the WHOLE declared mip chain and was proven,
    via live A/B/C/D crash-isolation testing (Tools/spawn_hammer_crash_catcher.py), to cause a
    deterministic access violation in ninja.exe at level load -- identical crash signature
    (pc=0x41e823) reproduced twice, isolated specifically to writes at mip level >= 1 (a mip0-only
    bake of the exact same byte-level edit, Test D, loaded and rendered cleanly with no crash). Root
    cause of WHY mip>=1 writes crash was never found (the offset math re-derives bx/by per level from
    the same halving the declared byte total already validates, so it isn't an obvious off-by-one) --
    this function stays mip0-only until that is understood, matching what was actually proven safe
    live rather than what looks correct statically. mip0 covers the vast majority of visible cases;
    any residual legacy cutout-alpha at mip>=1 only shows at LOD distance."""
    tex = bytearray(tex)
    MAG = b"1TXD1TXD"
    pos = 0
    # tex_append_copy pads the name with trailing '_' to match the source entry's field width, so
    # match by prefix, not equality.
    while True:
        i = tex.find(MAG, pos)
        if i < 0:
            return bytes(tex)
        pos = i + 8
        if i < 4:
            continue
        try:
            wh, m = struct.unpack_from("<II", tex, i + 12)
            w, h = wh & 0xffff, wh >> 16
            nu = tex.index(b"\0", i + 32)
            nm = tex[i + 32:nu].decode("latin-1", "replace")
        except Exception:
            continue
        if not nm.startswith(name):
            continue
        ps = nu + 1
        esz = struct.unpack_from("<I", tex, i - 4)[0]
        avail = esz - (ps - (i - 4)) - 4   # total pixel bytes across all mips, minus the H=4 field
        def chain_len(bpb, levels, w=w, h=h):
            t, ww, hh = 0, w, h
            for _ in range(levels):
                t += max(1, (ww + 3) // 4) * max(1, (hh + 3) // 4) * bpb
                ww, hh = max(1, ww // 2), max(1, hh // 2)
            return t
        if abs(avail - chain_len(8, max(1, m))) > 64:
            return bytes(tex)   # not actually DXT1 (likely DXT5) -- refuse rather than corrupt it
        px_off = ps + 4   # H=4: one u32 (mip0 byte size) before pixel data, per the rest of this file
        bx = max(1, (w + 3) // 4)
        by_n = max(1, (h + 3) // 4)
        for by in range(by_n):
            for bxi in range(bx):
                o = px_off + (by * bx + bxi) * 8   # DXT1 = 8 bytes/block; this fn is DXT1-only
                _strip_dxt1_block(tex, o)
        return bytes(tex)


def find_flute_parts(prm):
    """-> (material_index, [desc rows]) for Suzume's flute (Weapons/Blowpipe_Ninja_01_WPN) in this
    level, or (None, []) if she isn't present. Same shape as find_cover_parts, feeds split_group so a
    Blowpipe texture reskin only touches Suzume's own copy, not any other character sharing the base
    asset (e.g. a monk NPC carrying the same generic flute prop)."""
    import level_chunk_finder
    toc, num = prm_toc(prm)
    fl = level_chunk_finder.locate(bytearray(prm)).get('flute')
    if fl is None:
        return None, []
    vc, ic = fl
    rows, mat_idx = [], None
    for cid, off, w in prm_desc_chunks(prm):
        r = prm_desc_vertex_chunk(prm, w)
        if not r or r[0] != vc:
            continue
        o, s, f, p = prm_entry(prm, toc, vc)
        rows.append((cid, off, vc, r[1], f))
        if mat_idx is None:
            mat_idx = w[4] >> 16
    return mat_idx, rows


def _kunoichi_spear_piece_parts(prm, piece):
    """Shared helper for the blade/handle lookups below -- resolves one piece of the dict
    level_chunk_finder.locate() now returns for 'kunoichi_spear' ({'blade':(vc,ic), 'handle':(vc,ic)
    or None}) into (material_index, [desc rows]), same shape as find_flute_parts."""
    import level_chunk_finder
    toc, num = prm_toc(prm)
    ks = level_chunk_finder.locate(bytearray(prm)).get('kunoichi_spear')
    if not ks or not ks.get(piece):
        return None, []
    vc, ic = ks[piece]
    rows, mat_idx = [], None
    for cid, off, w in prm_desc_chunks(prm):
        r = prm_desc_vertex_chunk(prm, w)
        if not r or r[0] != vc:
            continue
        o, s, f, p = prm_entry(prm, toc, vc)
        rows.append((cid, off, vc, r[1], f))
        if mat_idx is None:
            mat_idx = w[4] >> 16
    return mat_idx, rows


def find_kunoichi_spear_parts(prm):
    """-> (material_index, [desc rows]) for Kunoichi's spear BLADE (Weapons/Sword_Ninja_01_WPN_LN,
    shared with the regular ninja sword and, in the same level, a spear-wielding samurai enemy's own
    copy) in this level, or (None, []) if she isn't present. The underlying vertex chunk was
    identified via a LIVE GPU vertex-buffer grab while playing as her (not a static guess), confirmed
    exact (bbox 14.25 x 72.89 x 3.98) against C02 vchunk 137 -- see
    level_chunk_finder.REF_CHUNKS['kunoichi_spear']. Feeds split_group so a spear reskin only touches
    her own copy, not the shared sword or the samurai's identically-shaped spear."""
    return _kunoichi_spear_piece_parts(prm, 'blade')


def find_kunoichi_spear_handle_parts(prm):
    """-> (material_index, [desc rows]) for Kunoichi's spear HANDLE (Weapons/Bow_Ninja_WPN_LN -- the
    SECOND shared texture the user originally named; the blade alone was an incomplete match). Found
    in C02 as vchunk 132, TOC-adjacent to the blade (chunk 135 vs 140) and spatially overlapping it
    (~18 units shared Y-range at the socket joint) -- see
    level_chunk_finder.REF_CHUNKS['kunoichi_spear_handle']."""
    return _kunoichi_spear_piece_parts(prm, 'handle')


def _shun_bow_piece_parts(prm, piece):
    """Shared helper for the main/piece2 lookups below -- resolves one piece of the dict
    level_chunk_finder.locate() returns for 'shun_bow' ({'main':(vc,ic), 'piece2':(vc,ic) or None})
    into (material_index, [desc rows]), same shape as find_flute_parts."""
    import level_chunk_finder
    toc, num = prm_toc(prm)
    sb = level_chunk_finder.locate(bytearray(prm)).get('shun_bow')
    if not sb or not sb.get(piece):
        return None, []
    vc, ic = sb[piece]
    rows, mat_idx = [], None
    for cid, off, w in prm_desc_chunks(prm):
        r = prm_desc_vertex_chunk(prm, w)
        if not r or r[0] != vc:
            continue
        o, s, f, p = prm_entry(prm, toc, vc)
        rows.append((cid, off, vc, r[1], f))
        if mat_idx is None:
            mat_idx = w[4] >> 16
    return mat_idx, rows


def find_shun_bow_parts(prm):
    """-> (material_index, [desc rows]) for Shun's bow MAIN piece (Weapons/Bow_Ninja_WPN_LN -- the
    SAME material Kunoichi's spear handle shares, but a separate vertex chunk). Unlike every other
    weapon target so far, this one is stride-52 SKINNED (rigged to his hand bone), confirmed via a
    live GPU vertex-buffer grab with a 0.0 max per-vertex diff against C02 vchunk 344 -- see
    level_chunk_finder.REF_CHUNKS['shun_bow']. Feeds split_group so a bow reskin only touches his own
    copy, not the regular sword/spear-handle material or any other archer sharing the same bow prop."""
    return _shun_bow_piece_parts(prm, 'main')


def find_shun_bow_2_parts(prm):
    """-> (material_index, [desc rows]) for Shun's bow SECOND piece (Weapons/Sword_Ninja_01_WPN_LN --
    the second texture name the user gave, same 2-material pattern as Kunoichi's spear blade+handle).
    Also stride-52 skinned, confirmed via a live GPU vertex-buffer grab (0.0 max per-vertex diff)
    against C02 vchunk 350 -- see level_chunk_finder.REF_CHUNKS['shun_bow_2']."""
    return _shun_bow_piece_parts(prm, 'piece2')


def find_hammer_parts(prm):
    """-> (material_index, [desc rows]) for Futo's hammer HEAD+HANDLE (both share material
    "Weapons/Club_Samurai_Large_01_WPN_LN", shared with generic samurai-enemy clubs) in this level,
    or (None, []) if not present. Deliberately excludes the 'end' chunk, which uses a separate
    material/texture ("Hammer2"/dirt). Feeds split_group so a hammer reskin only touches Futo's own
    copy, not every samurai enemy's club in the level."""
    import level_chunk_finder as L
    toc, num = prm_toc(prm)
    ch = L.locate(bytearray(prm)).get('hammer')
    if not ch:
        return None, []
    vc_head, ic_head = ch['head']
    vcs = {vc_head}
    hh = L.find_by_signature(prm, toc, num, 'hammer_handle')
    if hh:
        vcs.add(min(hh, key=lambda i: abs(i - vc_head)))
    rows, mat_idx = [], None
    for cid, off, w in prm_desc_chunks(prm):
        r = prm_desc_vertex_chunk(prm, w)
        if not r or r[0] not in vcs:
            continue
        o, s, f, p = prm_entry(prm, toc, r[0])
        rows.append((cid, off, r[0], r[1], f))
        if mat_idx is None:
            mat_idx = w[4] >> 16
    return mat_idx, rows


def find_cover_parts(prm):
    """-> (material_index, [desc rows]) for the strap the sword slides into, or (None, [])."""
    import level_chunk_finder
    toc, num = prm_toc(prm)
    vc = level_chunk_finder.locate(bytearray(prm)).get('cover_vertex')
    if vc is None:
        return None, []
    rows, mat_idx = [], None
    for cid, off, w in prm_desc_chunks(prm):
        r = prm_desc_vertex_chunk(prm, w)
        if not r or r[0] != vc:
            continue
        o, s, f, p = prm_entry(prm, toc, vc)
        rows.append((cid, off, vc, r[1], f))
        if mat_idx is None:
            mat_idx = w[4] >> 16
    return mat_idx, rows


INV_MAT_NAME = "Weapons/Sword_Hiro_INV_WPN_LN"   # glow/attack-frame variant of the reskinned sword


def _sword_inv_descs(prm, sword_vcs, normal_mat_idx):
    """The sword's SECOND (INV/glow) description pass: descs drawing 307/312 whose material is not the
    normal one. During attack animations the game flips the sword to this pass, so a reskin that only
    touched the normal material blinks out. -> (inv_material_index, [(cid, off)]) or (None, [])."""
    inv_idx, rows = None, []
    for cid, off, w in prm_desc_chunks(prm):
        r = prm_desc_vertex_chunk(prm, w)
        if not r or r[0] not in sword_vcs:
            continue
        mi = w[4] >> 16
        if mi != normal_mat_idx:
            inv_idx = mi
            rows.append((cid, off))
    return inv_idx, rows


def _next_free_slot(mat):
    tbl = struct.unpack_from('<2048I', mat, mat_table_offset(mat))
    used = [i for i, v in enumerate(tbl) if v]
    return max(used) + 1


def split_level(prm, mat, tex):
    """Give Hiro's SWORD (chunk 307 blade+guard+grip, one mesh, + collar 312) its OWN material so a
    sword reskin no longer bleeds onto the enemy samurai swords, AND carry the reskin onto the sword's
    INV/glow pass so it doesn't blink out during attack animations.

    Only 307 + 312 move onto the new material. The holster/scabbard (C01 chunk 1036) is LEFT ON the
    shared material on purpose, so editing the sword never touches the holster - the whole sword is
    treated as one editable piece (no blade/grip geometry split: an appended description chunk is not
    in Hiro's render list, so a split half simply vanishes in game).

    Hiro's sword is rendered by two description passes on the same geometry: the normal material
    (Sword_Ninja_01) and an INV/glow material (Sword_Ninja_INV, same texture, additive shader) that
    the game flips to during attack frames. We clone the INV material too, pointing its diffuse at the
    SAME reskin texture, and repoint the INV passes at it - so the reskinned sword keeps glowing
    through attacks instead of reverting to the vanilla look. Returns (prm, mat, tex, info)."""
    import level_chunk_finder
    mat_idx, parts = find_sword_material(prm)
    if not parts:
        raise LookupError("no Hiro sword parts found")

    loc = level_chunk_finder.locate(bytearray(prm))
    if not loc.get('blade') or not loc.get('sheath_vertex'):
        raise LookupError("sword blade/sheath not found in this level")
    sword_vcs = {loc['blade'][0], loc['sheath_vertex']}          # 307 (blade+grip+guard) + 312 collar
    sword = [p for p in parts if p[2] in sword_vcs]              # exclude the holster (1036)
    if not sword:
        raise LookupError("blade/guard chunks not among the sword-material parts")

    src_txid = mat_diffuse_txid(mat, mat_idx)
    src_ord = next((e[0] for e in tex_entries(tex) if e[4] == src_txid), None)

    # capture the INV/glow pass BEFORE repointing the normal pass (so the material compare is clean)
    inv_idx, inv_rows = _sword_inv_descs(prm, sword_vcs, mat_idx)

    prm, mat, tex, si = split_group(prm, mat, tex, mat_idx, sword, NEW_TEX_NAME, NEW_MAT_NAME)

    # Keep the game's natural behaviour: the sword GLOWS WHILE SWINGING. We only make that glow use the
    # reskin texture (clone the INV/glow material, swap its diffuse to the new texture) so a reskinned or
    # model-swapped sword doesn't revert to the vanilla look mid-swing. The glow-blade card (chunk 319)
    # keeps its Magic_White material - that white energy blade IS the vanilla glow.
    # Turning the swing-glow OFF is a RUNTIME choice (`glow sword off` in the dev console), not baked in:
    # repointing these at the plain material here would remove the glow for good, and forcing the blend
    # off at draw time renders the sword dark (the glow material's colour setup assumes additive).
    inv_new = None
    if inv_idx is not None and inv_rows:
        inv_new = _next_free_slot(mat)
        mat = mat_clone_material(mat, inv_idx, inv_new, si['new_txid'], INV_MAT_NAME)[0]
        for cid, off in inv_rows:
            prm = prm_set_material(prm, off, inv_new)

    return prm, mat, tex, dict(
        src_material=mat_idx, src_txid=src_txid, src_tex_ordinal=src_ord,
        new_material=si['new_material'], new_txid=si['new_txid'], parts=si['parts'],
        inv_src_material=inv_idx, inv_material=inv_new, inv_parts=len(inv_rows))
