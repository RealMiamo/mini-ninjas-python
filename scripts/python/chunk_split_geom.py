"""Physically split ONE skinned mesh chunk into two draw groups along a local-space Y plane, so
each half can carry its own material (hence its own reskinnable texture).

Used to split Hiro's sword (C01 vertex chunk 307) into BLADE (local Y above the guard) and GRIP
(guard + handle, below). The two halves share the original vertex chunk; only the index buffer is
partitioned. Every triangle goes to exactly one side by its centroid Y, so the seam at the guard is
slightly jagged but every triangle is drawn once - no gaps, no double-draw.

Why it is more than a material repoint (sword_material_split can't do this): 307 is a SINGLE mesh
drawn by several description chunks (in C01: desc 310 = Sword_Ninja_01 and desc 316 = Sword_Ninja_INV,
the sheathed/shader pass), all sharing ONE mesh record -> sidecar -> index chunk. To give the grip a
different material we must physically create a second render chain (index + sidecar + mesh record +
description) pointing at the same vertex chunk but a different index subset - and we must clone EVERY
pass (normal AND INV) so the grip doesn't vanish in whichever state uses the INV material.

File-format facts this relies on (all verified against C01, see project_mini_ninjas_material_format):
  - PRM header = (toc_offset, num_entries); the TOC is a packed array of 16-byte entries
    {offset,size,flags,pad} and it sits at the VERY END of the file (toc_end == len), so the TOC can
    be grown simply by appending new chunk data then rewriting an enlarged TOC after it. Existing
    entries hold absolute offsets that stay valid as long as we only APPEND.
  - A skinned mesh vertex chunk is stride 40 here (pos@0). Local Y is the sword's long axis.
  - Index chunk: u16 header (prim_type, index_count) then index_count u16 indices at +4. The draw
    count comes from that header, NOT from the chunk size or the sidecar, so an in-place subset just
    needs its count field lowered and its indices written at the front.
  - description word10 -> mesh record (16B, [0]=sidecar) -> sidecar (16B {vertCount, vertChunk,
    usedVerts, indexChunk}); material index = high 16 bits of description word4.
"""
import struct
import sword_material_split as S


def _descs_for_vertex_chunk(prm, vc):
    """[(cid, off, words)] for every 0x0008 description chunk that draws vertex chunk `vc`."""
    out = []
    for cid, off, w in S.prm_desc_chunks(prm):
        r = S.prm_desc_vertex_chunk(prm, w)
        if r and r[0] == vc:
            out.append((cid, off, w))
    return out


def split_mesh_by_y(prm, vc, split_y, above_is_first=True):
    """Split vertex chunk `vc`'s triangles at local Y == split_y.

    The ORIGINAL index chunk is rewritten in place to hold the 'above' group (blade); a fresh render
    chain (index + sidecar + mesh record + one description per original pass) is appended for the
    'below' group (grip), sharing the same vertex chunk. Returns (new_prm, info) where info has:
        blade_descs : [(cid, off, matidx)]  existing descriptions, now blade-only
        grip_descs  : [(cid, off, matidx)]  new descriptions, drawing the grip
        blade_tris, grip_tris, split_y, vc
    'blade'/'grip' == above/below split_y (swap by above_is_first=False)."""
    prm = bytearray(prm)
    toc, num = struct.unpack_from("<II", prm, 0)

    def E(i):
        return struct.unpack_from("<IIII", prm, toc + i * 16)

    descs = _descs_for_vertex_chunk(prm, vc)
    if not descs:
        raise LookupError(f"no description chunk draws vertex chunk {vc}")

    # Process the mesh record shared by the primary (lowest-id) description; clone every description
    # that points at THAT mesh record (the normal + INV passes share one in C01).
    primary_mr = descs[0][2][10]
    pass_descs = [(cid, off, w) for cid, off, w in descs if w[10] == primary_mr]

    mo, ms, _, _ = E(primary_mr)
    sc = struct.unpack_from("<I", prm, mo)[0]
    so, ss, _, _ = E(sc)
    vcount, vchunk, used, ichunk = struct.unpack_from("<IIII", prm, so)
    if vchunk != vc:
        raise ValueError(f"mesh record {primary_mr} resolves to {vchunk}, expected {vc}")

    vo, vs, _, _ = E(vchunk)
    n = vs // 40
    Y = [struct.unpack_from("<f", prm, vo + k * 40 + 4)[0] for k in range(n)]

    io_, isz, iflags, ipad = E(ichunk)
    icount = struct.unpack_from("<H", prm, io_ + 2)[0]
    idx = list(struct.unpack_from(f"<{icount}H", prm, io_ + 4))
    tris = [idx[i:i + 3] for i in range(0, icount - 2, 3)]

    def cy(t):
        return (Y[t[0]] + Y[t[1]] + Y[t[2]]) / 3.0

    above = [t for t in tris if cy(t) > split_y]
    below = [t for t in tris if cy(t) <= split_y]
    blade_tris, grip_tris = (above, below) if above_is_first else (below, above)
    if not blade_tris or not grip_tris:
        raise ValueError(f"degenerate split at Y={split_y}: {len(above)} above / {len(below)} below")

    # --- rewrite ORIGINAL index chunk in place -> blade group (leftover bytes are ignored, the
    #     engine reads only `count` indices from the front) ---
    bflat = [i for t in blade_tris for i in t]
    if 4 + len(bflat) * 2 > isz:
        raise ValueError("blade index subset does not fit the original chunk")
    struct.pack_into("<H", prm, io_ + 2, len(bflat))
    struct.pack_into(f"<{len(bflat)}H", prm, io_ + 4, *bflat)

    # --- build the appended grip chunks; ids are assigned in TOC order after the existing entries ---
    gflat = [i for t in grip_tris for i in t]
    grip_index_id = num
    grip_sidecar_id = num + 1
    grip_meshrec_id = num + 2
    grip_desc_ids = list(range(num + 3, num + 3 + len(pass_descs)))
    new_entries = []                        # (data, flags, pad) in id order

    grip_index = struct.pack("<HH", 1, len(gflat)) + struct.pack(f"<{len(gflat)}H", *gflat)
    new_entries.append((grip_index, iflags, ipad))

    grip_sidecar = struct.pack("<IIII", vcount, vchunk, max(gflat) + 1, grip_index_id)
    new_entries.append((grip_sidecar, E(sc)[2], E(sc)[3]))

    grip_meshrec = struct.pack("<IIII", grip_sidecar_id, 0, 0, 0)
    new_entries.append((grip_meshrec, E(primary_mr)[2], E(primary_mr)[3]))

    grip_descs = []
    for (cid, off, w), gid in zip(pass_descs, grip_desc_ids):
        dbytes = bytearray(prm[off:off + 64])
        struct.pack_into("<I", dbytes, 40, grip_meshrec_id)     # word10 -> grip mesh record
        _, _, dflags, dpad = E(cid)
        new_entries.append((bytes(dbytes), dflags, dpad))
        grip_descs.append((gid, w[4] >> 16))                    # (id, matidx)

    # --- assemble: data region (with in-place edits) + appended chunk data + enlarged TOC ---
    old_toc = bytes(prm[toc:toc + num * 16])
    body = bytearray(prm[:toc])
    added = []                               # (id, off, size, flags, pad)
    for k, (data, flags, pad) in enumerate(new_entries):
        while len(body) % 16:
            body.append(0)
        added.append((num + k, len(body), len(data), flags, pad))
        body += data
    while len(body) % 16:
        body.append(0)
    new_toc_off = len(body)
    new_toc = bytearray(old_toc)
    for _id, o, s, f, p in added:
        new_toc += struct.pack("<IIII", o, s, f, p)
    out = body + new_toc
    struct.pack_into("<II", out, 0, new_toc_off, num + len(new_entries))

    # resolve absolute offsets for the new grip descriptions
    off_by_id = {i: o for i, o, s, f, p in added}
    grip_desc_rows = [(gid, off_by_id[gid], mi) for gid, mi in grip_descs]
    blade_desc_rows = [(cid, off, w[4] >> 16) for cid, off, w in pass_descs]

    return bytes(out), dict(
        blade_descs=blade_desc_rows, grip_descs=grip_desc_rows,
        blade_tris=len(blade_tris), grip_tris=len(grip_tris), split_y=split_y, vc=vc)
