"""Grass on the terrain: the game's own scatter system, pointed at our ground.

Grass in Mini Ninjas is not a mesh of blades. A ZScatterObj entity (GMS type 0x2000CE) carries a
prim whose description (256 bytes, word0 0x00090109) names a SURFACE -- a small triangle mesh --
and the engine grows blades over that surface at load, from two blade prims and a shared placement
table. So a grass field is cheap to author: the surface is the only geometry, and the description
is copied from a field the level already ships, with the surface and its bounds swapped.

Description layout (from C02's GrassFieldPlaceholder_05, desc 9229, and every other 256-byte one):
    +0x10  material index << 16              +0x28  local centre, +0x34 local half-size
    +0x74  face count, +0x78 vertex count     +0xd4  shared placement table (5888 bytes)
    +0xe8  surface faces                      +0xec  surface vertices
Surface vertices are packed float x, y, z. Faces are 12-byte records {u8 variant, u8 quad, u8 8,
u8 8 if quad else 0, u16 a, b, c, d}: a quad is the triangles (a, b, c) and (b, d, c); a triangle
repeats an index. The engine (ninja.exe 0x4a2820) grows a FIXED number of blades per triangle from
the shared table at +0xd4: 8 variants of 45 sample points, 23 for the first triangle and 22 for the
second, so density is set by face size -- one quad per terrain cell is about what the shipped
fields use. +0xe4 is the blade total, asserted against the sum over the faces. The prim's word 15
names one more chunk: RGBA per surface vertex, then 364 bytes of variant picks (0..6), padded to
16. The prim itself is rewritten IN PLACE: a scatter prim appended under a new id crashed the
loader (0x4a2cdf) where the same bytes in the host's own prim slot load.

An entity cannot be added, so each patch takes over a scatter entity the scene already has --
one in the terrain's own group, because a group is culled as a unit and a prim handed to an entity
elsewhere never shows -- the same way the terrain and every placed prop got in.
"""
import random
import struct

import level_editor as LE

SCATTER_TYPE = 0x2000CE
DESC_MAGIC = 0x00090109
DESC_SIZE = 256
OFF_FACES, OFF_VERTS = 0xE8, 0xEC


def _toc(prm):
    return LE._prm_toc(prm)


def _chunk(prm, i):
    toc, num = _toc(prm)
    if not (0 <= i < num):
        return b""
    off, sz = struct.unpack_from("<II", prm, toc + i * 16)[:2]
    return prm[off:off + sz]


def desc_of_prim(prm, prim):
    """The scatter description a prim draws, or None when the prim is not a scatter."""
    p = _chunk(prm, prim)
    if len(p) != 64 or struct.unpack_from("<I", p, 0)[0] != LE.PRIM_MAGIC:
        return None
    w = struct.unpack_from("<16I", p, 0)
    dl = _chunk(prm, w[6])
    for did in struct.unpack_from("<%dI" % (len(dl) // 4), dl, 0):
        d = _chunk(prm, did)
        if len(d) == DESC_SIZE and struct.unpack_from("<I", d, 0)[0] == DESC_MAGIC:
            return did
    return None


def desc_material(prm, mat, did):
    import asset_library as AL
    d = _chunk(prm, did)
    return AL._mat_name(mat, struct.unpack_from("<I", d, 0x10)[0] >> 16)


def scatter_entities(zip_path):
    """Every scatter entity: [{i, name, on, prim, desc, material, group}] (desc None = not grass)."""
    import scene_graph as SG
    import asset_library as AL
    from PRP import PRPOpCode as OP
    ents = LE.read_level(zip_path)
    _e, _r, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    by = {o[0]: o for o in objs}
    prm, mat, _tex = AL._level_blobs(zip_path)
    out = []
    for e in ents:
        if e["type"] != SCATTER_TYPE:
            continue
        rec = by.get(e["i"] + 1)
        if rec is None:
            continue
        pe = SG.object_layout(ins, rec)[0]
        prim = next((ins[j].op_data for j in range(rec[1], pe) if ins[j].op_code == OP.Int32), None)
        if isinstance(prim, (list, tuple)):
            prim = prim[0]
        did = desc_of_prim(prm, prim) if isinstance(prim, int) else None
        out.append({"i": e["i"], "name": e["name"], "on": e["on"], "prim": prim, "desc": did,
                    "material": desc_material(prm, mat, did) if did is not None else None,
                    "group": rec[4]})
    return out


def local_kinds(zip_path):
    """The kinds of grass this scene ships: one template description per scatter material."""
    seen = {}
    for s in scatter_entities(zip_path):
        if s["desc"] is None or not s["material"]:
            continue
        nm = s["material"].split("/")[-1]
        if "Scatter" not in nm:
            continue
        seen.setdefault(nm, {"name": nm, "material": s["material"], "desc": s["desc"],
                             "prim": s["prim"], "count": 0, "local": True})
        seen[nm]["count"] += 1
    return sorted(seen.values(), key=lambda k: (-k["count"], k["name"]))


def grass_catalogue(level_zips, cache_dir=None):
    """Every scatter (grass, flower, leaf) material in the GAME: [{name, material, level, index,
    txid}], one per name. Read from the .MAT tables alone, so it is quick, and cached."""
    import json
    import os
    import asset_library as AL
    import sword_material_split as SM
    stems = sorted(os.path.splitext(os.path.basename(z))[0] for z in level_zips)
    cache = os.path.join(cache_dir, "grass_catalogue.json") if cache_dir else None
    if cache and os.path.isfile(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                d = json.load(f)
            if d.get("levels") == stems:
                return d["kinds"]
        except Exception:
            pass
    out = {}
    for z in sorted(level_zips):
        stem = os.path.splitext(os.path.basename(z))[0]
        try:
            _prm, mat, _tex = AL._level_blobs(z)
            tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
        except Exception:
            continue
        for i, v in enumerate(tbl):
            if not v:
                continue
            try:
                nm = AL._mat_name(mat, i) or ""
            except Exception:
                continue
            short = nm.split("/")[-1]
            if "Scatter" not in short or "/Plant/" not in nm or short in out:
                continue
            txid = AL._diffuse_txid(mat, i) or 0
            if not txid:
                continue
            out[short] = {"name": short, "material": nm, "level": stem, "index": i, "txid": txid}
    kinds = sorted(out.values(), key=lambda k: k["name"])
    if cache:
        try:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache, "w", encoding="utf-8") as f:
                json.dump({"levels": stems, "kinds": kinds}, f)
        except Exception:
            pass
    return kinds


def grass_kinds(zip_path, level_zips=None, cache_dir=None):
    """This scene's own kinds first, then every other kind the game ships (imported when used)."""
    local = local_kinds(zip_path)
    have = set(k["name"] for k in local)
    extra = [k for k in grass_catalogue(level_zips or [], cache_dir) if k["name"] not in have]
    return local + [dict(k, local=False) for k in extra]


def _import_kind(prm, mat, tex, kind, template, level_zips):
    """A material index in THIS level for a kind shipped elsewhere: texture copied in, a local
    scatter material cloned onto it. -> (mat, tex, index)."""
    import os
    import asset_library as AL
    label = kind.get("material") or kind["name"]
    try:
        local = AL.material_by_name(mat, label)
    except Exception:
        local = None
    if isinstance(local, int) and local > 0:
        return mat, tex, local
    src = next((z for z in (level_zips or [])
                if os.path.splitext(os.path.basename(z))[0] == kind.get("level")), None)
    if src is None:
        raise ValueError("%s comes from a level that is not installed" % kind["name"])
    _sp, _sm, src_tex = AL._level_blobs(src)
    donor = struct.unpack_from("<I", _chunk(prm, template), 0x10)[0] >> 16
    tex, mat, idx = AL.import_material(tex, mat, src_tex, int(kind["txid"]), donor, label)
    return mat, tex, idx


def surface_from_cells(cell_ids, heights, cells, w, d, lift=0.0):
    """Painted cells -> (verts [(x, y, z)] in the terrain's local space, tris [(a, b, c)]).

    Each cell is the two triangles the terrain mesh has for it, so the blades stand on the ground
    exactly, sculpted or not.
    """
    n = int(cells)
    side = n + 1
    sx, sz = w / float(n), d / float(n)
    index = {}
    verts = []

    def vid(ix, iz):
        k = iz * side + ix
        if k not in index:
            index[k] = len(verts)
            verts.append((-w / 2.0 + ix * sx, float(heights[k]) + lift, -d / 2.0 + iz * sz))
        return index[k]

    faces = []
    for c in sorted(set(int(c) for c in cell_ids)):
        ix, iz = c % n, c // n
        if not (0 <= ix < n and 0 <= iz < n):
            continue
        a, b = vid(ix, iz), vid(ix + 1, iz)
        c2, d2 = vid(ix, iz + 1), vid(ix + 1, iz + 1)
        faces.append((a, b, c2, d2))               # one quad per cell: 45 blades
    return verts, faces


BLADES = [(23, 22), (24, 21), (22, 23), (25, 20), (25, 20), (23, 22), (25, 20), (21, 24)]


def face_records(faces, seed=1):
    """faces: (a, b, c) triangles or (a, b, c, d) quads -> (record bytes, blade total)."""
    rnd = random.Random(seed)
    out = bytearray()
    total = 0
    for f in faces:
        v = rnd.randrange(8)
        if len(f) == 4:
            out += bytes([v, 1, 8, 8]) + struct.pack("<4H", *f)
            total += BLADES[v][0] + BLADES[v][1]
        else:
            a, b, c = f
            out += bytes([v, 0, 8, 0]) + struct.pack("<4H", a, b, b, c)
            total += BLADES[v][0]
    while len(out) % 16:
        out.append(0)
    return bytes(out), total


def append_scatter_prim(prm, template_desc, verts, tris, seed=1, colour=(0x10, 0x33, 0x33, 0xFF),
                        into_prim=None, material=None):
    """Append surface + description + draw list (+ prim unless `into_prim`, the host's own prim
    chunk, is rewritten in place), cloned from `template_desc`. -> (prm, prim)."""
    toc, num = _toc(prm)
    tmpl = _chunk(prm, template_desc)
    if len(tmpl) != DESC_SIZE:
        raise ValueError("scatter template %d is not a scatter description" % template_desc)
    if len(verts) > 65535:
        raise ValueError("a grass patch is limited to 65535 surface vertices")
    vbytes = bytearray()
    for (x, y, z) in verts:
        vbytes += struct.pack("<3f", x, y, z)
    while len(vbytes) % 16:
        vbytes.append(0)
    fbytes, blades = face_records(tris, seed)
    lo = [min(v[k] for v in verts) for k in range(3)]
    hi = [max(v[k] for v in verts) for k in range(3)]
    rnd = random.Random(seed * 7919 + 1)
    colours = bytearray()
    for _v in verts:
        colours += bytes(colour)
    colours += bytes(rnd.randrange(7) for _ in range(364))
    while len(colours) % 16:
        colours.append(0)

    out = bytearray(prm)
    entries = []

    def add(data):
        while len(out) % 16:
            out.append(0)
        entries.append((len(out), len(data), 1, 0))
        out.extend(data)
        return num + len(entries) - 1

    faces_id = add(fbytes)
    verts_id = add(bytes(vbytes))
    desc = bytearray(tmpl)
    if material is not None:
        w4 = struct.unpack_from("<I", desc, 0x10)[0]
        struct.pack_into("<I", desc, 0x10, (w4 & 0xFFFF) | (int(material) << 16))
    # centre and half-size, not min and max: C02's field has its centre here and the prim its box
    struct.pack_into("<6f", desc, 0x28, *([(lo[k] + hi[k]) / 2.0 for k in range(3)]
                                          + [(hi[k] - lo[k]) / 2.0 for k in range(3)]))
    struct.pack_into("<I", desc, OFF_FACES, faces_id)
    struct.pack_into("<I", desc, OFF_VERTS, verts_id)
    struct.pack_into("<II", desc, 0x74, len(tris), len(verts))
    struct.pack_into("<I", desc, 0xE4, blades)
    desc_id = add(bytes(desc))
    colour_id = add(bytes(colours))
    list_id = add(struct.pack("<4I", desc_id, 0, 0, 0))
    # the prim header, as append_prop_chunks writes one: word3/word4 as every drawn prop has them
    src = _chunk(prm, into_prim if into_prim is not None else template_prim_of(prm, template_desc)) or b""
    prim = bytearray(src if len(src) == 64 else struct.pack("<16I", LE.PRIM_MAGIC, 0, 0, 2, 7,
                                                            *([0] * 11)))
    struct.pack_into("<I", prim, 0, LE.PRIM_MAGIC)
    struct.pack_into("<I", prim, 5 * 4, 1)
    struct.pack_into("<I", prim, 6 * 4, list_id)
    struct.pack_into("<I", prim, 7 * 4, 0)
    struct.pack_into("<I", prim, 15 * 4, colour_id)
    struct.pack_into("<6f", prim, 8 * 4, lo[0], lo[1], lo[2], hi[0], hi[1], hi[2])
    if into_prim is not None and len(src) == 64:
        po = struct.unpack_from("<I", prm, toc + into_prim * 16)[0]
        out[po:po + 64] = bytes(prim)
        prim_id = into_prim
    else:
        prim_id = add(bytes(prim))

    while len(out) % 16:
        out.append(0)
    newtoc = len(out)
    out += prm[toc:toc + num * 16]
    for o2, sz2, flags, pad in entries:
        out += struct.pack("<IIII", o2, sz2, flags, pad)
    struct.pack_into("<I", out, 0, newtoc)
    struct.pack_into("<I", out, 4, num + len(entries))
    struct.pack_into("<I", out, 8, newtoc)
    return bytes(out), prim_id


def template_prim_of(prm, desc_id):
    """A prim that draws this description (its header is the model for the new one)."""
    toc, num = _toc(prm)
    for i in range(num):
        p = _chunk(prm, i)
        if len(p) == 64 and struct.unpack_from("<I", p, 0)[0] == LE.PRIM_MAGIC:
            w = struct.unpack_from("<16I", p, 0)
            dl = _chunk(prm, w[6])
            if len(dl) >= 4 and desc_id in struct.unpack_from("<%dI" % (len(dl) // 4), dl, 0):
                return i
    return None


def install_grass(zip_path, terrain, patches, terrain_prim=None, level_zips=None, cache_dir=None):
    """Grow the document's grass: patches = [{kind, cells, seed}] over the terrain `terrain`
    ({w, d, pos, heights, cells}). A kind this level does not ship is imported from the level
    that does. -> [{kind, cells, host, prim, verts, tris} or {error}]."""
    import zipfile
    import tempfile
    import scene_graph as SG
    import asset_library as AL
    from PRP import PRPWriter
    if not patches:
        return []
    kinds = {k["name"]: k for k in grass_kinds(zip_path, level_zips, cache_dir)}
    template = next((k["desc"] for k in kinds.values() if k.get("local")), None)
    prm, mat, tex = AL._level_blobs(zip_path)
    mat0, tex0 = mat, tex
    entry, reader, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    gms_body, slack = SG.gms_decompress(AL._level_gms(zip_path))
    blocks = LE._bounding_blocks(ins)
    prim_idx_of = {}                                 # entity -> PrimId instruction
    for _p, i, _pid in blocks:
        rec = SG.owner_object(objs, i)
        if rec is not None:
            prim_idx_of[rec[0] - 1] = (i, _p)
    tprim = terrain_prim or terrain.get("prim")
    ti = next((i for _p, i, pid in blocks if pid == tprim), None)
    trec = SG.owner_object(objs, ti) if ti is not None else None
    group = trec[4] if trec is not None else None
    hosts = [s for s in scatter_entities(zip_path)
             if s["group"] == group and s["i"] in prim_idx_of]
    hosts.sort(key=lambda s: (s["on"], s["i"]))    # the ones already off first: nothing lost
    pos = [float(v) for v in (terrain.get("pos") or [0, 0, 0])]
    w, d = float(terrain["w"]), float(terrain["d"])
    heights, cells = terrain.get("heights"), int(terrain.get("cells") or LE.TERRAIN_CELLS)
    if not heights:
        heights = LE.flat_heights(float(terrain.get("h") or 0), cells)
    out = []
    used = 0
    for n, patch in enumerate(patches):
        row = dict(patch)
        kind = kinds.get(patch.get("kind")) or (list(kinds.values())[0] if kinds else None)
        if kind is None or template is None:
            row["error"] = "this scene has no grass to copy"
            out.append(row)
            continue
        material = None
        if not kind.get("local"):
            try:
                mat, tex, material = _import_kind(prm, mat, tex, kind, template, level_zips)
            except Exception as e:
                row["error"] = "could not import %s: %s" % (kind["name"], e)
                out.append(row)
                continue
        verts, tris = surface_from_cells(patch.get("cells") or [], heights, cells, w, d)
        if not tris:
            row["error"] = "nothing painted"
            out.append(row)
            continue
        if used >= len(hosts):
            row["error"] = "no free scatter entity left in the terrain's group"
            out.append(row)
            continue
        host = hosts[used]
        used += 1
        prm, prim = append_scatter_prim(prm, kind.get("desc") or template, verts, tris,
                                        int(patch.get("seed") or n + 1),
                                        into_prim=host["prim"] if isinstance(host["prim"], int) else None,
                                        material=material)
        pidx, pos_idx = prim_idx_of[host["i"]]
        ins[pidx].op_data = prim
        for k in range(3):
            ins[pos_idx[k]].op_data = (pos[k],)
        mats = LE._bounding_matrices(ins)
        mrow = mats.get(pidx)
        if mrow:
            anc = AL.ancestor_matrix(ins, objs, pidx)
            for k, v in zip(mrow, AL.stored_of(AL.mat_transpose(anc))):
                ins[k].op_data = (float(v),)
        SG.set_active(gms_body, host["i"], True)
        SG.write_field(gms_body, host["i"], SG.PRIMITIVE_OFF, prim)
        row.update({"host": host["i"], "prim": prim, "verts": len(verts), "tris": len(tris),
                    "kind": kind["name"]})
        row.pop("error", None)
        out.append(row)

    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    blobs[next(nm for nm in blobs if nm.lower().endswith(".prm"))] = prm
    blobs[next(nm for nm in blobs if nm.lower().endswith(".gms"))] = SG.gms_compress(gms_body, slack)
    if mat is not mat0:
        blobs[next(nm for nm in blobs if nm.lower().endswith(".mat"))] = mat
    if tex is not tex0:
        blobs[next(nm for nm in blobs if nm.lower().endswith(".tex"))] = tex
    import os
    tmp = os.path.join(tempfile.gettempdir(), "_grass_%s.prp" % os.path.basename(zip_path))
    PRPWriter(tmp).write(reader.flags, reader.definitions, ins, reader.is_raw)
    with open(tmp, "rb") as f:
        blobs[entry] = f.read()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as o:
        for name, _ in items:
            o.writestr(name, blobs[name])
    return out
