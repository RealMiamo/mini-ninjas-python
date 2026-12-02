"""Append a BRAND-NEW prop mesh to a level's .prm — nothing existing is replaced.

This is the asset half of a "custom prop": the geometry has to live in the level file because the
engine's prop system reads meshes from the .prm, and there is no runtime path to hand it new vertex
data. Placement stays at runtime — the launcher clones this seed prop wherever you ask, using the
proven DuplicateInit + dynamic-geom path.

The render chain a prop needs (documented in chunk_split_geom.py, confirmed against C01):

    PrimId      (64B)  word0 = 0x00070100 ; words 8..13 = bbox min/max ; word6 -> draw list
    draw list   (16B)  up to 4 description chunk ids (a prop can have several draw passes)
    description (64B)  word0 = 0x0008???? ; word4 high 16 bits = material ; word10 -> mesh record
    mesh record (16B)  [0] -> sidecar
    sidecar     (16B)  {vertCount, vertexChunk, usedVerts, indexChunk}

The PrimId is what a live object holds at base-geom +0x68, and it drives BOTH the rendered mesh and
the collision — so `spawn <name> prim <id>` gets a custom model with collision for free.

So a new prop is seven appended chunks: VERTEX, INDEX, sidecar, mesh record, description, draw list,
PrimId header. Every chunk
is APPENDED and the TOC is grown — no existing entry is touched, which is what makes this additive
rather than a donor swap. The donor is used only as a template: its material, chunk flags and one
40-byte vertex give the new mesh the same shading setup.

Verify a build without launching the game:
    python build_custom_prop.py selftest
"""
from __future__ import annotations

import io
import struct
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "Tools"))

import sword_material_split as S           # prm_desc_chunks / prm_desc_vertex_chunk

V40_STRIDE = 40


def _toc(prm):
    return struct.unpack_from("<II", prm, 0)          # (toc offset, entry count)


def _entry(prm, toc, i):
    return struct.unpack_from("<IIII", prm, toc + i * 16)   # (off, size, flags, pad)


def find_donor(prm, want_name=None):
    """Pick a description chunk to use as a template. Any rigid V40 prop will do — we copy its
    material and flags, never its geometry."""
    for cid, off, w in S.prm_desc_chunks(prm):
        r = S.prm_desc_vertex_chunk(prm, w)
        if not r:
            continue
        vc = r[0]
        toc, num = _toc(prm)
        vo, vs, vf, vp = _entry(prm, toc, vc)
        if vs and vs % V40_STRIDE == 0 and vs // V40_STRIDE >= 8:
            return cid, off, w, vc
    raise LookupError("no V40 description chunk found to use as a template")


PRIM_MAGIC = 0x00070100
DEFAULT_MATERIAL = 7             # Wood_Boards_01_ALL — opaque, no alpha test
DEFAULT_TEMPLATE_PRIM = 59       # single-pass prop whose material (9, Wood_End_02_ALL) is OPAQUE.
                                 # The old default (3888) is alpha-tested foliage, so faces whose UVs
                                 # landed on transparent texels were discarded and looked unrendered.


def prim_headers(prm):
    """Every static prop PrimId chunk in the file: (id, offset, 16 words)."""
    toc, num = _toc(prm)
    out = []
    for cid in range(num):
        o, sz, f, p = _entry(prm, toc, cid)
        if sz != 64 or not o:
            continue
        if struct.unpack_from("<I", prm, o)[0] != PRIM_MAGIC:
            continue
        out.append((cid, o, struct.unpack_from("<16I", prm, o)))
    return out


def _resolves(prm, ph_w):
    """The description chunk this prim's draw list points at, or None.

    A template is only usable if its chain lands on a 0x0008 description -- which is what
    add_prop_mesh needs from it.
    """
    try:
        toc, _ = _toc(prm)
        lo, _, _, _ = _entry(prm, toc, ph_w[6])
        dcid = struct.unpack_from("<I", prm, lo)[0]
        for c, o, w in S.prm_desc_chunks(prm):
            if c == dcid:
                return c, o, w
    except Exception:
        pass
    return None


def find_prim_header(prm, prefer=None, usable=False):
    """A static prop's PrimId chunk: 64 bytes, word0 == 0x00070100. Used as a template only.

    `prefer` is a hint, not a requirement: DEFAULT_TEMPLATE_PRIM only exists in C01, so falling back
    lets the same pipeline run on any level.
    ⚠ With `usable`, the fallback skips prims whose chain does NOT land on a description chunk. The
    first prim in a custom level is often one of those, which is why appending a mesh there died
    with "template prim 8 -> description 5 is not a 0x0008 chunk".
    """
    heads = prim_headers(prm)
    for cid, o, w in heads:
        if prefer is not None and cid == prefer and (not usable or _resolves(prm, w)):
            return cid, o, w
    for cid, o, w in heads:
        if not usable or _resolves(prm, w):
            return cid, o, w
    raise LookupError("no usable 0x00070100 prim header found to use as a template")


def add_prop_mesh(prm_bytes, verts, tris, donor_desc=None):
    """Append a complete render chain for a new mesh.

    verts : [((x, y, z), (u, v)), ...]
    tris  : flat list of u16 indices
    Returns (new_prm, info) where info["desc_id"] is the PrimId a PRP entity should point at.
    """
    prm = bytearray(prm_bytes)
    toc, num = _toc(prm)

    if donor_desc is None:
        # Take the WHOLE template from one real static prop: its prim header, its draw list and the
        # description that list points at. Mixing an arbitrary description with an arbitrary prim
        # header produced a chain that resolved on paper but rendered nothing.
        ph_id, ph_off, ph_w = find_prim_header(prm, prefer=DEFAULT_TEMPLATE_PRIM, usable=True)
        lo, _, _, _ = _entry(prm, toc, ph_w[6])
        dcid = struct.unpack_from("<I", prm, lo)[0]
        rows = [(c, o, w) for c, o, w in S.prm_desc_chunks(prm) if c == dcid]
        if not rows:
            raise LookupError(f"template prim {ph_id} -> description {dcid} is not a 0x0008 chunk")
        dcid, doff, dw = rows[0]
        dvc = S.prm_desc_vertex_chunk(prm, dw)[0]
    else:
        dcid = donor_desc
        rows = [(c, o, w) for c, o, w in S.prm_desc_chunks(prm) if c == dcid]
        if not rows:
            raise LookupError(f"description chunk {dcid} not found")
        dcid, doff, dw = rows[0]
        dvc = S.prm_desc_vertex_chunk(prm, dw)[0]
        ph_id, ph_off, ph_w = find_prim_header(prm, prefer=DEFAULT_TEMPLATE_PRIM)

    # template chunks: reuse the donor's flags so the new chunks are typed identically
    mr_id = dw[10]
    mo, ms, mf, mp = _entry(prm, toc, mr_id)
    sc_id = struct.unpack_from("<I", prm, mo)[0]
    so, ss, sf, sp = _entry(prm, toc, sc_id)
    vcount, vchunk, used, ichunk = struct.unpack_from("<IIII", prm, so)
    vo, vs, vf, vp = _entry(prm, toc, vchunk)
    io_, isz, iflags, ipad = _entry(prm, toc, ichunk)
    _, _, dflags, dpad = _entry(prm, toc, dcid)
    tpl_vertex = bytes(prm[vo:vo + V40_STRIDE])       # normal/colour/tangent fields reused verbatim

    if max(tris) >= len(verts):
        raise ValueError("index out of range for the supplied vertices")

    # --- build the five new chunks ---
    vdata = bytearray()
    for p, uv in verts:
        rec = bytearray(tpl_vertex)
        struct.pack_into("<fff", rec, 0, float(p[0]), float(p[1]), float(p[2]))
        if uv is not None:
            u, v = uv
            struct.pack_into("<ff", rec, 20, float(u), 1.0 - float(v))   # OBJ v is bottom-up
        # else keep the template's UV. The cloned description brings the donor's MATERIAL with it, and
        # the donor here is foliage — alpha-tested. UV (0,0) samples a transparent corner of the tree
        # texture, so the mesh is discarded per-pixel and looks exactly like "nothing rendered".
        vdata += rec

    idata = struct.pack("<HH", 1, len(tris)) + struct.pack(f"<{len(tris)}H", *tris)
    while len(idata) % 16:                      # real index chunks are 16-padded (52 used -> size 64)
        idata += bytes(1)

    new_vertex_id = num
    new_index_id = num + 1
    new_sidecar_id = num + 2
    new_meshrec_id = num + 3
    new_desc_id = num + 4
    new_list_id = num + 5
    new_prim_id = num + 6

    # Sidecar layout, measured across 12 real props rather than assumed:
    #   field0 = vertices to draw  == max(index)+1 in EVERY sample (NOT the chunk's vertex count)
    #   field2 = something else entirely; chunk_split_geom.py guesses max+1 here and is wrong
    #            (prop 3888: max index 15, so 16 used, yet field2 = 9). Several real props carry 0,
    #            so 0 is a legal value and the safe choice until it is identified.
    sidecar = struct.pack("<IIII", max(tris) + 1, new_vertex_id, 0, new_index_id)
    meshrec = struct.pack("<IIII", new_sidecar_id, 0, 0, 0)
    desc = bytearray(prm[doff:doff + 64])
    struct.pack_into("<I", desc, 40, new_meshrec_id)          # word10 -> our mesh record
    # word5 (+0x14) is a COLLISION-TYPE BITMASK, not just a copyable header field.
    # ZCollisionWintel::GetStripVerticesFromId (retail 0x4ccdc0) gates every strip on
    #     test dword ptr [desc+0x14], <player collision mask> ; je -> skip the strip
    # The donor here is FOLIAGE, which is deliberately marked non-collidable (0x102 -- no bits in
    # common with the player's mask, shared by 514 of C01's 1082 collision meshes). Without this the
    # prop renders perfectly, is found by the collision octree, and has its strip fetched thousands of
    # times a second -- and is silently skipped one step before the triangle test, so it is not solid.
    # 0x70 promotes it to 0x172, exactly what 240 real collision meshes carry. Verified in game.
    w5 = struct.unpack_from("<I", desc, 5 * 4)[0]
    struct.pack_into("<I", desc, 5 * 4, w5 | 0x70)
    # Material stays the template's. Overriding it to a "plain opaque" one (7, Wood_Boards) made the
    # mesh vanish again — every run that actually rendered kept the donor's material, so the material
    # index is not freely swappable and needs its own investigation.

    # draw list + PrimId header — the SAME prop the description came from
    _, _, phf, php = _entry(prm, toc, ph_id)
    list_src = ph_w[6]
    _, _, lf, lp = _entry(prm, toc, list_src)

    drawlist = struct.pack("<IIII", new_desc_id, 0, 0, 0)

    xs = [v[0][0] for v in verts]; ys = [v[0][1] for v in verts]; zs = [v[0][2] for v in verts]
    prim = bytearray(prm[ph_off:ph_off + 64])
    struct.pack_into("<I", prim, 5 * 4, 1)                                 # word5 = HOW MANY descriptions
    struct.pack_into("<I", prim, 6 * 4, new_list_id)                       # word6 -> our draw list
    # word5 is the draw list's element count, not a flag: prims exist with w5 up to 95 while the list
    # chunk itself holds only 4 slots. Copying the template's w5=2 while supplying ONE description made
    # the engine read a second entry of 0 and crash on the first frames.
    struct.pack_into("<6f", prim, 8 * 4,
                     min(xs), min(ys), min(zs), max(xs), max(ys), max(zs))  # words 8..13 = bbox

    new_entries = [
        (bytes(vdata), vf, vp),
        (bytes(idata), iflags, ipad),
        (sidecar, sf, sp),
        (meshrec, mf, mp),
        (bytes(desc), dflags, dpad),
        (drawlist, lf, lp),
        (bytes(prim), phf, php),
    ]

    # --- reassemble: the TOC must NOT move ---
    # The header carries the table offset TWICE (word0 and word2, both 0x010700a0 in C01). An earlier
    # version appended data before the table, moved it, and patched only word0/word1 — leaving word2
    # pointing into the middle of the new data, which crashed the level on load. The table sits at EOF,
    # so instead extend it in place: new descriptors directly after the existing ones, chunk data after
    # those. Every existing offset, and both header pointers, stay exactly as they were.
    # Works whether or not the table is currently at EOF: keep every existing byte exactly where it is
    # (so all chunk offsets stay valid), append the new chunk DATA at EOF, then write a grown copy of
    # the table after it and repoint the header. The old table bytes become dead space, which costs
    # nothing. Both header copies of the offset must be updated -- leaving word2 stale crashed the
    # level on load once already. This also makes the function repeatable: appending a second prop no
    # longer trips on the first one having moved the table.
    out = bytearray(prm)
    entries = []
    for data, flags, pad in new_entries:
        while len(out) % 16:
            out.append(0)
        entries.append((len(out), len(data), flags, pad))
        out += data
    while len(out) % 16:
        out.append(0)
    newtoc = len(out)
    out += prm[toc: toc + num * 16]
    for o2, sz2, flags, pad in entries:
        out += struct.pack("<IIII", o2, sz2, flags, pad)
    struct.pack_into("<I", out, 0, newtoc)                          # word0: table offset
    struct.pack_into("<I", out, 4, num + len(new_entries))          # word1: chunk count
    struct.pack_into("<I", out, 8, newtoc)                          # word2: the SAME offset again

    return bytes(out), dict(desc_id=new_desc_id, vertex_id=new_vertex_id, index_id=new_index_id,
                            sidecar_id=new_sidecar_id, meshrec_id=new_meshrec_id,
                            list_id=new_list_id, prim_id=new_prim_id,
                            donor_desc=dcid, donor_prim=ph_id, material=dw[4] >> 16,
                            bbox=(min(xs), min(ys), min(zs), max(xs), max(ys), max(zs)),
                            verts=len(verts), tris=len(tris) // 3)


def verify(prm, info):
    """Walk the chain the way the engine would, starting where a live object starts: its PrimId."""
    toc, num = _toc(prm)
    po, ps, _, _ = _entry(prm, toc, info["prim_id"])
    pw = struct.unpack_from("<16I", prm, po)
    if ps != 64 or pw[0] != PRIM_MAGIC:
        return False, f"prim header is {ps}B word0=0x{pw[0]:08x}, expected 64B 0x{PRIM_MAGIC:08x}"
    if pw[6] != info["list_id"]:
        return False, f"prim word6 = {pw[6]}, expected draw list {info['list_id']}"
    lo, ls, _, _ = _entry(prm, toc, info["list_id"])
    first = struct.unpack_from("<I", prm, lo)[0]
    if first != info["desc_id"]:
        return False, f"draw list[0] = {first}, expected description {info['desc_id']}"
    rows = {c: (o, w) for c, o, w in S.prm_desc_chunks(prm)}
    if info["desc_id"] not in rows:
        return False, "new description is not a 0x0008 description chunk"
    off, w = rows[info["desc_id"]]
    if w[10] != info["meshrec_id"]:
        return False, f"description word10 = {w[10]}, expected {info['meshrec_id']}"
    mo, ms, _, _ = _entry(prm, toc, info["meshrec_id"])
    sc = struct.unpack_from("<I", prm, mo)[0]
    if sc != info["sidecar_id"]:
        return False, f"mesh record -> {sc}, expected {info['sidecar_id']}"
    so, ss, _, _ = _entry(prm, toc, info["sidecar_id"])
    drawn, vchunk, _f2, ichunk = struct.unpack_from("<IIII", prm, so)
    if vchunk != info["vertex_id"] or ichunk != info["index_id"]:
        return False, f"sidecar -> v{vchunk}/i{ichunk}, expected v{info['vertex_id']}/i{info['index_id']}"
    vo, vs, _, _ = _entry(prm, toc, vchunk)
    if vs // V40_STRIDE != info["verts"]:
        return False, f"vertex chunk holds {vs // V40_STRIDE} verts, expected {info['verts']}"
    return True, "chain resolves: PrimId -> draw list -> description -> mesh record -> sidecar -> vertex+index"


C01_ZIP = REPO / "mini ninjas copy" / "Scenes" / "Locations" / "C01" / "C01_NinjaVillage_Main.zip"
C01_PRM = "Scenes/Locations/C01/C01_NinjaVillage_Main.prm"


def selftest():
    if not C01_ZIP.exists():
        print("reference level not found:", C01_ZIP)
        return 1
    with zipfile.ZipFile(C01_ZIP) as z:
        prm = z.read(C01_PRM)
    toc, num = _toc(prm)
    print(f"C01 .prm: {len(prm):,} bytes, {num} chunks, TOC @0x{toc:x}")

    # a unit cube, so the result is obviously ours if it ever renders
    P = [(-50, 0, -50), (50, 0, -50), (50, 100, -50), (-50, 100, -50),
         (-50, 0, 50), (50, 0, 50), (50, 100, 50), (-50, 100, 50)]
    verts = [(p, (0.0, 0.0)) for p in P]
    tris = [0, 1, 2, 0, 2, 3, 4, 6, 5, 4, 7, 6, 0, 4, 5, 0, 5, 1,
            1, 5, 6, 1, 6, 2, 2, 6, 7, 2, 7, 3, 3, 7, 4, 3, 4, 0]

    out, info = add_prop_mesh(prm, verts, tris)
    ntoc, nnum = _toc(out)
    print(f"appended 7 chunks -> {nnum} chunks ({nnum - num} added), "
          f"{len(out) - len(prm):,} bytes larger, TOC @0x{ntoc:x}")
    print(f"  template description {info['donor_desc']}, prim {info['donor_prim']}, material -> {DEFAULT_MATERIAL}")
    print(f"  new: vertex {info['vertex_id']}  index {info['index_id']}  sidecar {info['sidecar_id']}"
          f"  meshrec {info['meshrec_id']}  desc {info['desc_id']}  list {info['list_id']}")
    b = info["bbox"]
    print(f"  bbox min({b[0]:.0f},{b[1]:.0f},{b[2]:.0f}) max({b[3]:.0f},{b[4]:.0f},{b[5]:.0f})")
    print(f"  >>> PrimId {info['prim_id']}   ->   spawn hiro_table prim {info['prim_id']}")

    ok, why = verify(out, info)
    print(("  OK  " if ok else "  FAIL ") + why)

    # nothing existing may have moved
    same = all(_entry(prm, toc, i) == _entry(out, ntoc, i) for i in range(num))
    print("  OK   every pre-existing TOC entry is byte-identical" if same
          else "  FAIL an existing chunk entry changed — this must be purely additive")
    return 0 if (ok and same) else 1



GAME_ZIP = Path(r"F:\SteamLibrary\steamapps\common\Mini Ninjas") / "Scenes" / "Locations" / "C01" / "C01_NinjaVillage_Main.zip"
BACKUP = Path(str(GAME_ZIP) + ".ORIG")


def _load_obj(path):
    """Minimal OBJ reader: positions + optional UVs, triangulated."""
    pos, uv, vmap, verts, tris = [], [], {}, [], []
    for line in io.open(path, encoding="utf-8", errors="ignore"):
        t = line.split()
        if not t:
            continue
        if t[0] == "v":
            pos.append((float(t[1]), float(t[2]), float(t[3])))
        elif t[0] == "vt":
            uv.append((float(t[1]), float(t[2])))
        elif t[0] == "f":
            face = []
            for tok in t[1:]:
                bits = (tok.split("/") + ["", ""])[:3]
                vi = int(bits[0]) - 1
                ti = int(bits[1]) - 1 if bits[1] else -1
                key = (vi, ti)
                if key not in vmap:
                    vmap[key] = len(verts)
                    verts.append((pos[vi], uv[ti] if 0 <= ti < len(uv) else (0.0, 0.0)))
                face.append(vmap[key])
            for k in range(1, len(face) - 1):
                tris += [face[0], face[k], face[k + 1]]
    return verts, tris


def _cube(half=60.0, height=120.0, bbox=None):
    """A box with PER-FACE vertices (24, not 8).

    Sharing 8 corners means UVs cannot differ per face, and the donor material is alpha-tested — so
    some faces sampled transparent texels and simply vanished, which looked like a half-drawn box.
    Four vertices per face lets every face carry its own UV. All of them keep the template texel
    (uv=None) so the whole box samples one known-opaque point and reads as a solid colour.
    """
    if bbox:
        x0, y0, z0, x1, y1, z1 = bbox
    else:
        x0, y0, z0, x1, y1, z1 = -half, 0.0, -half, half, height, half

    faces = [
        [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0)],   # -Z
        [(x1, y0, z1), (x0, y0, z1), (x0, y1, z1), (x1, y1, z1)],   # +Z
        [(x0, y0, z1), (x0, y0, z0), (x0, y1, z0), (x0, y1, z1)],   # -X
        [(x1, y0, z0), (x1, y0, z1), (x1, y1, z1), (x1, y1, z0)],   # +X
        [(x0, y1, z0), (x1, y1, z0), (x1, y1, z1), (x0, y1, z1)],   # +Y (top)
        [(x0, y0, z1), (x1, y0, z1), (x1, y0, z0), (x0, y0, z0)],   # -Y (bottom)
    ]
    verts, tris = [], []
    for f in faces:
        b = len(verts)
        for pt, uv in zip(f, ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))):
            verts.append((pt, uv))              # real per-face UVs: all-identical UVs give a face zero
                                                # UV area, which is what made the last build vanish
        tris += [b, b + 1, b + 2, b, b + 2, b + 3]
        tris += [b, b + 2, b + 1, b, b + 3, b + 2]   # both windings, so nothing is culled away
    return verts, tris


def apply(obj_path=None):
    """Write the new prop into the GAME's C01, keeping a .ORIG backup so it is fully reversible."""
    if not GAME_ZIP.exists():
        print("game level not found:", GAME_ZIP)
        return 1
    if not BACKUP.exists():
        BACKUP.write_bytes(GAME_ZIP.read_bytes())
        print("backed up original ->", BACKUP.name)

    with zipfile.ZipFile(BACKUP) as z:          # always build from the pristine level
        names = z.namelist()
        prm = z.read(C01_PRM)
        prp = z.read(C01_PRP)
        others = {n: z.read(n) for n in names if n not in (C01_PRM, C01_PRP)}

    verts, tris = _load_obj(obj_path) if obj_path else _cube()
    print(f"model: {len(verts)} verts, {len(tris)//3} tris" + (f"  ({obj_path})" if obj_path else "  (test cube)"))
    out, info = add_prop_mesh(prm, verts, tris)
    ok, why = verify(out, info)
    if not ok:
        print("REFUSING to write:", why)
        return 1

    prp_out, anc = _anchor_prp(prp, info["prim_id"], real_prims=_all_prim_headers(prm))
    print(f"  anchor: entity @instr {anc['instr']} (one of {anc['siblings']} using prim {anc['old_prim']}), "
          f"{anc['dist']:.0f}u from spawn at ({anc['pos'][0]:.0f}, {anc['pos'][1]:.0f}, {anc['pos'][2]:.0f})")
    print(f"          repointed {anc['old_prim']} -> {info['prim_id']} so the engine loads our mesh")

    tmp = GAME_ZIP.with_suffix(".zip.new")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.writestr(n, out if n == C01_PRM else (prp_out if n == C01_PRP else others[n]))
    tmp.replace(GAME_ZIP)
    print(f"wrote {GAME_ZIP.name}  (+{len(out)-len(prm)} bytes in the .prm)")
    print(f"  in game:  spawn hiro_table prim {info['prim_id']}")
    return 0



def replace(prim_id, obj_path=None):
    """Point an EXISTING prop's prim header at our new geometry, in place.

    The cleanest possible test of the mesh chain: that prim is already loaded and already rendering,
    so nothing depends on reachability, anchors or streaming. If the prop turns into our model, the
    appended chunks are correct and the only open problem is getting a NEW prim loaded.
    Only word6 (-> draw list) and the bbox of that one header change; its geometry chunks stay put.
    """
    prim_id = int(prim_id)
    if not GAME_ZIP.exists():
        print("game level not found:", GAME_ZIP)
        return 1
    if not BACKUP.exists():
        BACKUP.write_bytes(GAME_ZIP.read_bytes())
        print("backed up original ->", BACKUP.name)

    with zipfile.ZipFile(BACKUP) as z:
        names = z.namelist()
        prm = z.read(C01_PRM)
        others = {n: z.read(n) for n in names if n != C01_PRM}

    if obj_path:
        verts, tris = _load_obj(obj_path)
    else:
        # match the prop being replaced, just a bit taller, instead of an arbitrary size
        toc0, _n0 = _toc(prm)
        po0, _ps0, _, _ = _entry(prm, toc0, prim_id)
        bx0, by0, bz0, bx1, by1, bz1 = struct.unpack_from("<6f", prm, po0 + 8 * 4)
        # Deliberately NOT table-shaped: collision resolves PrimId -> prim header (type 7 at +2) ->
        # word6 -> the same draw list we replace, so collision may already follow our mesh. A box fitted
        # to the table's own bbox could never show that. Make it tall and narrow instead.
        cx, cz = (bx0 + bx1) / 2.0, (bz0 + bz1) / 2.0
        bx0, bx1 = cx - 25.0, cx + 25.0
        bz0, bz1 = cz - 25.0, cz + 25.0
        by1 = by0 + (by1 - by0) * 6.0
        verts, tris = _cube(bbox=(bx0, by0, bz0, bx1, by1, bz1))
        print(f"box fitted to prim {prim_id}: ({bx0:.0f},{by0:.0f},{bz0:.0f})..({bx1:.0f},{by1:.0f},{bz1:.0f}) (35% taller)")
    print(f"model: {len(verts)} verts, {len(tris)//3} tris" + (f"  ({obj_path})" if obj_path else "  (test cube)"))
    # Clone the TARGET's own description, not another prop's. Its material is by definition right for
    # this object, which avoids picking one whose shader reads the vertex fields differently — that
    # showed up as a texture sliding with the camera, and see-through faces.
    toc1, _n1 = _toc(prm)
    po1, _s1, _, _ = _entry(prm, toc1, prim_id)
    lw1 = struct.unpack_from("<16I", prm, po1)[6]
    lo1, _ls1, _, _ = _entry(prm, toc1, lw1)
    # A multi-pass prop lists several descriptions and the FIRST is not necessarily the main mesh —
    # prim 4369 lists 4357 (24 verts), 4362 (101) and 4367 (35), and cloning the first picked a minor
    # pass that drew nothing. Take the pass with the most vertices: that is the body of the prop.
    _ls1b = _entry(prm, toc1, lw1)[1]
    cand = [d for d in struct.unpack_from("<%dI" % (_ls1b // 4), prm, lo1) if d]
    def _nverts(d):
        rows = [w for c, o, w in S.prm_desc_chunks(prm) if c == d]
        if not rows:
            return -1
        vc = S.prm_desc_vertex_chunk(prm, rows[0])
        return _entry(prm, toc1, vc[0])[1] // V40_STRIDE if vc else -1
    own_desc = max(cand, key=_nverts)
    print(f"  cloning prim {prim_id}'s main pass: description {own_desc} "
          f"({_nverts(own_desc)} verts) of {len(cand)} passes {cand}")
    out, info = add_prop_mesh(prm, verts, tris, donor_desc=own_desc)
    ok, why = verify(out, info)
    if not ok:
        print("REFUSING to write:", why)
        return 1

    out = bytearray(out)
    toc, num = _toc(out)
    po, ps, _, _ = _entry(out, toc, prim_id)
    pw = struct.unpack_from("<16I", out, po)
    if ps != 64 or pw[0] != PRIM_MAGIC:
        print(f"chunk {prim_id} is {ps}B word0=0x{pw[0]:08x} — not a prim header")
        return 1
    b = info["bbox"]
    struct.pack_into("<I", out, po + 5 * 4, 1)          # our list has exactly one description
    struct.pack_into("<I", out, po + 6 * 4, info["list_id"])
    struct.pack_into("<6f", out, po + 8 * 4, *b)
    print(f"prim {prim_id}: passes {pw[5]} -> 1, draw list {pw[6]} -> {info['list_id']}, bbox -> "
          f"min({b[0]:.0f},{b[1]:.0f},{b[2]:.0f}) max({b[3]:.0f},{b[4]:.0f},{b[5]:.0f})")

    tmp = GAME_ZIP.with_suffix(".zip.new")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.writestr(n, bytes(out) if n == C01_PRM else others[n])
    tmp.replace(GAME_ZIP)
    print(f"wrote {GAME_ZIP.name} — every prop using prim {prim_id} now draws our model")
    return 0



def clonegeom(target_prim, source_prim, mysidecar=False, mygeom=False, cubepos=False, myidx=False):
    """Isolation test: build a new chain from an EXISTING prop's real geometry.

    Everything here is genuine game data — the vertex chunk, the index chunk, the description — copied
    byte for byte into NEW chunks. Only the plumbing (appending chunks, growing the TOC, the draw list
    and prim header I write) is mine. So if this crashes, the bug is in the plumbing; if it renders,
    the plumbing is sound and the bug is in the vertex/index data I generate from an OBJ.
    """
    target_prim, source_prim = int(target_prim), int(source_prim)
    if not BACKUP.exists():
        BACKUP.write_bytes(GAME_ZIP.read_bytes())
    with zipfile.ZipFile(BACKUP) as z:
        names = z.namelist()
        prm = bytearray(z.read(C01_PRM))
        others = {n: z.read(n) for n in names if n != C01_PRM}

    toc, num = _toc(prm)
    so_, ss_, _, _ = _entry(prm, toc, source_prim)
    sw = struct.unpack_from("<16I", prm, so_)
    if ss_ != 64 or sw[0] != PRIM_MAGIC:
        print(f"source {source_prim} is not a prim header"); return 1
    lo, ls, lf, lp = _entry(prm, toc, sw[6])
    src_desc = struct.unpack_from("<I", prm, lo)[0]
    do, ds, df, dp = _entry(prm, toc, src_desc)
    dw = struct.unpack_from("<16I", prm, do)
    mo, ms, mf, mp = _entry(prm, toc, dw[10])
    sc = struct.unpack_from("<I", prm, mo)[0]
    sco, scs, scf, scp = _entry(prm, toc, sc)
    vcount, vchunk, used, ichunk = struct.unpack_from("<IIII", prm, sco)
    vo, vs, vf, vp = _entry(prm, toc, vchunk)
    io2, isz, if2, ip2 = _entry(prm, toc, ichunk)
    print(f"source prim {source_prim}: desc {src_desc}, verts {vcount} (chunk {vchunk}, {vs}B), "
          f"used {used}, index chunk {ichunk} ({isz}B)")

    vdata = bytes(prm[vo:vo + vs])            # real geometry, copied verbatim
    if mygeom:
        # Same positions and UVs, but written through MY vertex builder (template vertex + overwrite
        # pos at +0 and UV at +20). If this renders, the writer is fine and the cube itself is at
        # fault; if it vanishes, the writer is.
        tpl = bytes(prm[vo:vo + V40_STRIDE])
        rebuilt = bytearray()
        for k in range(vs // V40_STRIDE):
            src = prm[vo + k * V40_STRIDE: vo + (k + 1) * V40_STRIDE]
            px, py, pz = struct.unpack_from("<fff", src, 0)
            u, v = struct.unpack_from("<ff", src, 20)
            rec = bytearray(tpl)
            struct.pack_into("<fff", rec, 0, px, py, pz)
            struct.pack_into("<ff", rec, 20, u, v)
            rebuilt += rec
        vdata = bytes(rebuilt)
        print("  vertex chunk REBUILT through my writer (same positions/UVs)")
    if cubepos:
        # Same vertex COUNT, same index chunk, same everything — only MY positions, laid out as a box
        # spanning the source's own bounding box. Isolates "positions I compute" from "index data I
        # generate", which are the only two variables left.
        tpl = bytes(prm[vo:vo + V40_STRIDE])
        n = vs // V40_STRIDE
        xs = [struct.unpack_from("<fff", prm, vo + k * V40_STRIDE)[0] for k in range(n)]
        ys = [struct.unpack_from("<fff", prm, vo + k * V40_STRIDE)[1] for k in range(n)]
        zs = [struct.unpack_from("<fff", prm, vo + k * V40_STRIDE)[2] for k in range(n)]
        x0, x1 = min(xs), max(xs); y0, y1 = min(ys), max(ys); z0, z1 = min(zs), max(zs)
        corners = [(x0,y0,z0),(x1,y0,z0),(x1,y1,z0),(x0,y1,z0),
                   (x0,y0,z1),(x1,y0,z1),(x1,y1,z1),(x0,y1,z1)]
        rebuilt = bytearray()
        for k in range(n):
            src = prm[vo + k * V40_STRIDE: vo + (k + 1) * V40_STRIDE]
            rec = bytearray(src)                       # keep this vertex's own normal/UV/tangent
            cx, cy, cz = corners[k % 8]
            struct.pack_into("<fff", rec, 0, cx, cy, cz)
            rebuilt += rec
        vdata = bytes(rebuilt)
        print(f"  positions replaced with a BOX over the source bbox "
              f"({x0:.0f}..{x1:.0f}, {y0:.0f}..{y1:.0f}, {z0:.0f}..{z1:.0f}), counts unchanged")
    idata = bytes(prm[io2:io2 + isz])
    if myidx:
        # Same box positions and vertex count as the run that WORKED — only the index chunk is now
        # built by my code instead of copied. Last variable standing.
        box = [0,1,2, 0,2,3, 4,6,5, 4,7,6, 0,4,5, 0,5,1,
               1,5,6, 1,6,2, 2,6,7, 2,7,3, 3,7,4, 3,4,0]
        box = box + [box[i + j] for i in range(0, len(box), 3) for j in (0, 2, 1)]
        idata = struct.pack("<HH", 1, len(box)) + struct.pack("<%dH" % len(box), *box)
        while len(idata) % 16:
            idata += bytes(1)
        print(f"  index chunk BUILT by my code: {len(box)} indices, {len(idata)} bytes")

    ids = [num + k for k in range(7)]
    nv, ni, nsc, nmr, nd, nl, npr = ids
    if mysidecar:
        # real geometry, but MY computed sidecar — isolates the sidecar convention from the mesh bytes
        idx = struct.unpack_from("<%dH" % struct.unpack_from("<H", prm, io2 + 2)[0], prm, io2 + 4)
        sidecar = struct.pack("<IIII", max(idx) + 1, nv, 0, ni)
        print(f"  using MY sidecar: draw={max(idx)+1} field2=0  (real prop had {vcount} / {used})")
    else:
        sidecar = struct.pack("<IIII", vcount, nv, used, ni)
    meshrec = struct.pack("<IIII", nsc, 0, 0, 0)
    desc = bytearray(prm[do:do + 64]); struct.pack_into("<I", desc, 40, nmr)
    drawlist = struct.pack("<IIII", nd, 0, 0, 0)
    prim = bytearray(prm[so_:so_ + 64])
    struct.pack_into("<I", prim, 5 * 4, 1)
    struct.pack_into("<I", prim, 6 * 4, nl)

    entries = [(vdata, vf, vp), (idata, if2, ip2), (sidecar, scf, scp), (meshrec, mf, mp),
               (bytes(desc), df, dp), (drawlist, lf, lp), (bytes(prim), 1, 0)]
    out = bytearray(prm)                       # table stays put; see add_prop_mesh
    descb, datab = bytearray(), bytearray()
    data_base = len(prm) + len(entries) * 16
    for k, (data, flags, pad) in enumerate(entries):
        while (data_base + len(datab)) % 16: datab.append(0)
        descb += struct.pack("<IIII", data_base + len(datab), len(data), flags, pad)
        datab += data
    out += descb + datab
    struct.pack_into("<I", out, 4, num + len(entries))
    new_toc = toc

    to, ts, _, _ = _entry(out, new_toc, target_prim)
    tw = struct.unpack_from("<16I", out, to)
    struct.pack_into("<I", out, to + 5 * 4, 1)
    struct.pack_into("<I", out, to + 6 * 4, nl)
    struct.pack_into("<6f", out, to + 8 * 4, *struct.unpack_from("<6f", prm, so_ + 8 * 4))
    print(f"prim {target_prim}: passes {tw[5]} -> 1, list {tw[6]} -> {nl}, bbox copied from {source_prim}")

    tmp = GAME_ZIP.with_suffix(".zip.new")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.writestr(n, bytes(out) if n == C01_PRM else others[n])
    tmp.replace(GAME_ZIP)
    print(f"wrote {GAME_ZIP.name} — prop {target_prim} should now look like prop {source_prim}")
    return 0


def restore():
    if not BACKUP.exists():
        print("no backup to restore")
        return 1
    GAME_ZIP.write_bytes(BACKUP.read_bytes())
    print("restored the original C01")
    return 0

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "selftest"
    if cmd == "apply":
        sys.exit(apply(sys.argv[2] if len(sys.argv) > 2 else None))
    if cmd == "replace":
        sys.exit(replace(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None))
    if cmd == "clonegeom":
        sys.exit(clonegeom(sys.argv[2], sys.argv[3], "mysidecar" in sys.argv, "mygeom" in sys.argv, "cubepos" in sys.argv, "myidx" in sys.argv))
    if cmd == "restore":
        sys.exit(restore())
    sys.exit(selftest())
