"""Import Mini Ninjas props into Mod Studio's asset library.

WHY CONTENT ADDRESSING
    The same prop appears in several levels under a DIFFERENT PrimId each time -- a PrimId is only an
    index into one level's .prm, so it cannot identify an asset. Hiro's table is prim 4369 in C01 and
    prim 8464 in C08, and there is nothing in either file saying they are the same thing.

    So an asset is identified by its GEOMETRY: sha1 over the vertex and index bytes. Identical props
    collapse to one entry no matter how many levels they appear in, and re-running the import can
    never produce duplicates -- the id is derived from the content, not from where it was found.

    Every place a prop was found is recorded, because that matters later: putting an asset into a
    scene is cheap if the target level already carries the mesh, and expensive if it does not.

LAYOUT
    game assets/entities/index.json          every asset: id, name, size, where it was found
    game assets/entities/<id>/asset.json     that asset on its own
    game assets/entities/<id>/mesh.obj       geometry, for preview and for export
"""
import hashlib
import json
import os
import struct
import zipfile

import level_editor as LE

DESC_MAGIC_HI = 0x0008


def _prm_of(zip_path):
    zf = zipfile.ZipFile(zip_path)
    try:
        return zf.read(next(n for n in zf.namelist() if n.lower().endswith(".prm")))
    finally:
        zf.close()


def mesh_of(prm, prim):
    """A prop's geometry, walking header -> draw list -> description -> mesh record -> sidecar.

    Returns None for anything that is not a single-mesh placeable prop, which is most chunks.
    """
    toc, num = LE._prm_toc(prm)
    off = LE._chunk(prm, toc, prim, 64)
    if off is None:
        return None
    w = struct.unpack_from("<16I", prm, off)
    if w[0] != LE.PRIM_MAGIC or not w[5] or not (0 < w[6] < num):
        return None
    lo = LE._chunk(prm, toc, w[6], 16)
    if lo is None:
        return None
    did = struct.unpack_from("<I", prm, lo)[0]
    do = LE._chunk(prm, toc, did, 64) if 0 < did < num else None
    if do is None:
        return None
    dw = struct.unpack_from("<16I", prm, do)
    if (dw[0] >> 16) != DESC_MAGIC_HI:
        return None
    mo = LE._chunk(prm, toc, dw[10], 16) if 0 < dw[10] < num else None
    if mo is None:
        return None
    sid = struct.unpack_from("<I", prm, mo)[0]
    so = LE._chunk(prm, toc, sid, 16) if 0 < sid < num else None
    if so is None:
        return None
    vcount, vchunk, _used, ichunk = struct.unpack_from("<4I", prm, so)
    if not (0 < vchunk < num and 0 < ichunk < num and vcount):
        return None
    vo, vsz = struct.unpack_from("<II", prm, toc + vchunk * 16)
    io_, isz = struct.unpack_from("<II", prm, toc + ichunk * 16)
    stride = _stride_of(vsz, vcount)
    if vo + vsz > len(prm) or io_ + isz > len(prm) or not stride:
        return None
    return {"prim": prim, "desc": did, "verts": bytes(prm[vo:vo + vsz]),
            "idx": bytes(prm[io_:io_ + isz]), "vcount": vcount, "stride": stride,
            "bbox": struct.unpack_from("<6f", prm, off + 8 * 4),
            "solid": bool(dw[5] & LE.COLLIDE_MASK), "texture": dw[4] >> 16}


def content_id(mesh):
    h = hashlib.sha1()
    h.update(mesh["verts"])
    h.update(mesh["idx"])
    return h.hexdigest()[:16]


def positions(mesh):
    """Vertex positions -- the first three floats of each vertex, whatever the stride."""
    return [struct.unpack_from("<3f", mesh["verts"], i * mesh["stride"])
            for i in range(mesh["vcount"])]


def triangles(mesh):
    """The index buffer: u16 count at +2, then that many u16 indices."""
    if len(mesh["idx"]) < 4:
        return []
    count = struct.unpack_from("<H", mesh["idx"], 2)[0]
    if 4 + count * 2 > len(mesh["idx"]):
        return []
    idx = struct.unpack_from("<%dH" % count, mesh["idx"], 4)
    return [idx[i:i + 3] for i in range(0, count - 2, 3)]


def is_open_sheet(mesh):
    """True when the part has a boundary -- an edge used by exactly one triangle.

    A closed solid cannot show you its inside, whatever the winding. A sheet can, and does: the
    tents' canvas has 12 to 60 such edges per part, which is why a wall disappears depending on
    where you stand.
    """
    tris = triangles(mesh)
    if not tris:
        return False
    seen = {}
    for t in tris:
        for e in ((t[0], t[1]), (t[1], t[2]), (t[2], t[0])):
            k = (min(e), max(e))
            seen[k] = seen.get(k, 0) + 1
    return any(v == 1 for v in seen.values())


def double_sided_idx(idx_bytes):
    """The same triangle list with a reversed copy of every triangle appended.

    The chunk is [u16 unknown][u16 index count][indices], and the engine draws it as a triangle
    list, so a flipped duplicate is simply three more indices in the other order. Returns the
    original bytes unchanged if it cannot be read, or if doubling would not fit a u16 count.
    """
    if len(idx_bytes) < 4:
        return idx_bytes
    head, count = struct.unpack_from("<HH", idx_bytes, 0)
    if count % 3 or 4 + count * 2 > len(idx_bytes):
        return idx_bytes
    ix = list(struct.unpack_from("<%dH" % count, idx_bytes, 4))
    both = list(ix)
    for i in range(0, count, 3):
        both += [ix[i], ix[i + 2], ix[i + 1]]
    if len(both) > 0xFFFF:
        return idx_bytes
    return struct.pack("<HH", head, len(both)) + struct.pack("<%dH" % len(both), *both)


def to_obj(mesh, name):
    out = ["# %s -- imported from Mini Ninjas by Mod Studio" % name,
           "o %s" % name]
    for p in positions(mesh):
        out.append("v %.4f %.4f %.4f" % p)
    for t in triangles(mesh):
        if max(t) < mesh["vcount"]:
            out.append("f %d %d %d" % (t[0] + 1, t[1] + 1, t[2] + 1))   # OBJ is 1-based
    return "\n".join(out) + "\n"


def parts_id(visible):
    """The id of a prop: one hash over all of its VISIBLE passes, in order."""
    h = hashlib.sha1()
    for p in visible:
        h.update(p["verts"])
        h.update(p["idx"])
    return h.hexdigest()[:16]


def find_everywhere(level_zips, want_id, cb=None):
    """Every level and prim whose visible geometry is this asset.

    Hashed the same way the import does -- over the visible passes together -- so a prop found in
    another level is recognised as the same asset rather than imported twice.
    """
    hits = []
    for z in level_zips:
        if cb:
            cb(os.path.basename(z))
        try:
            prm, mat, _tex = _level_blobs(z)
        except Exception:
            continue
        toc, num = LE._prm_toc(prm)
        for cid in range(num):
            o = LE._chunk(prm, toc, cid, 64)
            if o is None or struct.unpack_from("<I", prm, o)[0] != LE.PRIM_MAGIC:
                continue
            parts = prop_parts(prm, mat, cid)
            vis = [p for p in parts if not p["collision"]]
            if vis and parts_id(vis) == want_id:
                hits.append({"level": os.path.splitext(os.path.basename(z))[0], "prim": cid})
    return hits


def index_path(assets_dir):
    return os.path.join(assets_dir, "entities", "index.json")


def load_index(assets_dir):
    try:
        with open(index_path(assets_dir), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"assets": {}}


def save_index(assets_dir, index):
    p = index_path(assets_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(index, f, indent=1)
    return p


# Reading a level's .prm/.mat/.tex means decompressing tens of megabytes. Placing three props from
# the same source level did it three times over, and every prop re-read the level it is being
# written into as well. The key includes mtime and size, so a rewritten archive is never served
# stale.
_BLOB_CACHE = {}


def SG_walk(ins):
    import scene_graph as SG
    return SG.walk(ins)


def _dist(a, b):
    return max(abs(a[i] - b[i]) for i in range(3))


def _record_objects(zip_path, prim):
    """How many collision objects a prim's octree record holds -- 0 if it has none."""
    try:
        prm, _m, _t = _level_blobs(zip_path)
        oct_ = _level_gms and _level_oct(zip_path)
        toc, _num = LE._prm_toc(prm)
        o = LE._chunk(prm, toc, prim, 64)
        if o is None:
            return 0
        w = struct.unpack_from("<16I", prm, o)
        if w[0] != LE.PRIM_MAGIC or not w[7]:
            return 0
        off = w[7] - 5
        size = struct.unpack_from("<I", oct_, off)[0]
        if size < 0x40 or off + size > len(oct_):
            return 0
        ob = struct.unpack_from("<I", oct_, off + 0x20)[0]
        return (off + size - (off + 0x20 + ob)) // 16
    except Exception:
        return 0


def _level_gms(zip_path):
    zf = zipfile.ZipFile(zip_path)
    try:
        n = next((x for x in zf.namelist() if x.lower().endswith(".gms")), None)
        return zf.read(n) if n else None
    finally:
        zf.close()


def _level_blobs(zip_path):
    # This cache is keyed on the file's timestamp -- which does not move while a build holds the
    # level in memory, so every pass after the first was handed the .prm as it was BEFORE the
    # build started and wrote that stale copy back. That is how a finished terrain came out as the
    # house its host entity used to draw. Inside a build the bundle is the only truth, and reading
    # from it costs nothing because it is already in memory.
    import level_bundle
    if level_bundle.is_open(zip_path):
        zf = zipfile.ZipFile(zip_path)
        try:
            def pick0(ext):
                n = next((x for x in zf.namelist() if x.lower().endswith(ext)), None)
                return zf.read(n) if n else b""
            return (pick0(".prm"), pick0(".mat"), pick0(".tex"))
        finally:
            zf.close()
    try:
        st = os.stat(zip_path)
        key = (os.path.abspath(zip_path), st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is not None and key in _BLOB_CACHE:
        return _BLOB_CACHE[key]
    zf = zipfile.ZipFile(zip_path)
    try:
        def pick(ext):
            n = next((x for x in zf.namelist() if x.lower().endswith(ext)), None)
            return zf.read(n) if n else b""
        out = (pick(".prm"), pick(".mat"), pick(".tex"))
    finally:
        zf.close()
    if key is not None:
        if len(_BLOB_CACHE) > 6:                  # a handful of levels, not the whole game
            _BLOB_CACHE.clear()
        _BLOB_CACHE[key] = out
    return out


def import_prop(assets_dir, level_zips, source_zip, prim, name, cb=None, found_in=None):
    """Import one prop -- all of its passes, with textures.

    A prop is not one mesh: the table is a collision proxy plus two visible meshes with different
    materials. The visible passes are the model; the collision pass is kept separately because it is
    what makes the prop solid rather than something to draw.

    Re-importing the same geometry updates the entry instead of adding one: the id is the content.
    """
    prm, mat, tex = _level_blobs(source_zip)
    parts = prop_parts(prm, mat, prim)
    if not parts:
        raise ValueError("prim %s in %s is not a placeable prop"
                         % (prim, os.path.basename(source_zip)))
    visible = [p for p in parts if not p["collision"]]
    if not visible:
        raise ValueError("prim %s has nothing visible to import -- only a collision mesh" % prim)

    aid = parts_id(visible)

    d = os.path.join(assets_dir, "entities", aid)
    os.makedirs(d, exist_ok=True)

    lo = [1e30] * 3
    hi = [-1e30] * 3
    pinfo = []
    for n, part in enumerate(visible):
        for q in positions(part):
            for k in range(3):
                lo[k] = min(lo[k], q[k])
                hi[k] = max(hi[k], q[k])
        # Whether this pass draws with transparency, straight off its material. It decides both how
        # the texture is decoded (DXT1's 3-colour mode = holes, not black) and how the editor's
        # viewer draws it, so it is recorded with the asset rather than guessed twice.
        clear = mat_transparent(mat, part["material"])
        rec = {"index": n, "material": part["material"], "material_name": part["name"],
               "verts": part["vcount"], "tris": len(triangles(part)), "txid": part["txid"],
               "transparent": bool(clear), "cull": _rsta_cull(mat, part["material"]),
               "helper": is_helper_material(part["name"])}
        if part["txid"]:
            png = os.path.join(d, "tex%d.png" % n)
            info = _texture_png(tex, part["txid"], png, punch=clear or None)
            if info:
                rec["texture"] = os.path.basename(png)
                rec["texture_name"] = info["name"]
                rec["texture_size"] = [info["w"], info["h"]]
        pinfo.append(rec)

    coll = next((p for p in parts if p["collision"]), None)
    hdr = mesh_of(prm, prim)
    bb = hdr["bbox"] if hdr else (lo + hi)
    basis = source_pose(source_zip, prim)      # the facing the game gives this prop

    rec = {"id": aid, "name": name,
           "size": [round(hi[0] - lo[0], 1), round(hi[1] - lo[1], 1), round(hi[2] - lo[2], 1)],
           "bbox": [round(v, 2) for v in bb],
           "vbbox": [round(v, 3) for v in (lo + hi)],
           "verts": sum(p["vcount"] for p in visible),
           "tris": sum(len(triangles(p)) for p in visible),
           "parts": pinfo,
           "solid": bool(coll),
           "basis": [round(v, 6) for v in basis] if basis else None,
           "pose_order": POSE_ORDER,
           "collision_verts": coll["vcount"] if coll else 0,
           "found_in": (found_in if found_in is not None else find_everywhere(level_zips, aid, cb))}

    with open(os.path.join(d, "asset.json"), "w", encoding="utf-8") as f:
        json.dump(rec, f, indent=1)
    with open(os.path.join(d, "mesh.obj"), "w", encoding="utf-8") as f:
        f.write(to_obj_parts(visible, name))

    index = load_index(assets_dir)
    index.setdefault("assets", {})[aid] = {k: rec[k] for k in
                                           ("id", "name", "size", "verts", "tris", "solid")}
    if rec.get("experimental"):
        index["assets"][aid]["experimental"] = True
    index["assets"][aid]["levels"] = len(rec["found_in"])
    save_index(assets_dir, index)
    return rec


def to_obj_parts(parts, name):
    """All visible passes as one OBJ, each pass its own group so its texture can be applied."""
    out = ["# %s -- imported from Mini Ninjas by Mod Studio", "o %s" % name]
    out[0] = "# %s -- imported from Mini Ninjas by Mod Studio" % name
    base = 0
    for n, part in enumerate(parts):
        pts = positions(part)
        uv = uvs(part)
        out.append("g part%d" % n)
        for q in pts:
            out.append("v %.4f %.4f %.4f" % q)
        for t in uv:
            out.append("vt %.5f %.5f" % t)
        for t in triangles(part):
            if max(t) < part["vcount"]:
                out.append("f %d/%d %d/%d %d/%d"
                           % (base + t[0] + 1, base + t[0] + 1,
                              base + t[1] + 1, base + t[1] + 1,
                              base + t[2] + 1, base + t[2] + 1))
        base += part["vcount"]
    return "\n".join(out) + "\n"


def list_assets(assets_dir):
    return sorted(load_index(assets_dir).get("assets", {}).values(),
                  key=lambda a: a.get("name") or "")


# -- putting an asset INTO a level ----------------------------------------------------------------
# An asset is only placeable in a level whose .prm actually carries the mesh. Hiro's table lives in
# C01 and C08; a scene cloned from test_level (a C02 copy) has never heard of it. So the mesh has to
# be added to the target level first, and only then can an entity point at it.
#
# Appending is safe as long as nothing that already exists moves. The .prm header holds the table
# offset TWICE (word0 and word2): new chunk DATA goes at EOF, a grown copy of the table goes after
# it, and BOTH header pointers are repointed. Every existing chunk offset stays exactly as it was,
# the old table bytes become harmless dead space, and a second append does not trip over the first.
# (Leaving word2 stale crashed a level on load once already, which is why it is called out here.)
# Materials belonging to CHARACTERS and their weapons. These are drawn through the skinned path:
# the vertex shader reads the bone palette, which during a frame holds whatever the engine last put
# there -- the player's. A static prop wearing one is therefore transformed by Hiro's skeleton and
# moves with his animation, huge and untextured, which is exactly what one did. Hiro's own meshes use
# these names (see the sword/bow work: Sword_Ninja_01_WPN_LN, Bow_Ninja_WPN_LN).
SKINNED_MATERIAL_PREFIXES = ("weapons/", "characters/", "character/")


def _is_skinned_material(mat, idx):
    """True if that material index belongs to a character or a weapon."""
    if mat is None or not idx:
        return False
    try:
        import sword_material_split as SM
        nm = (SM.mat_material(mat, int(idx)) or {}).get("name") or ""
    except Exception:
        return False
    nm = nm.lower()
    return nm.startswith(SKINNED_MATERIAL_PREFIXES)


def _first_scenery_material(mat):
    """The level's first ordinary world material -- a safe thing for a prop to draw with.

    Only reached when an imported prop's own material could not be resolved or cloned AND the only
    stride match was a weapon. The texture will be wrong; that is a cosmetic problem, where drawing
    through the player's skeleton is not.
    """
    if mat is None:
        return None
    try:
        import sword_material_split as SM
        tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
    except Exception:
        return None
    for i, v in enumerate(tbl):
        if not v:
            continue
        nm = ((SM.mat_material(mat, i) or {}).get("name") or "")
        if nm.lower().startswith("locations/") and not _is_skinned_material(mat, i):
            return i
    return None


def _find_donor_desc(prm, stride, mat=None):
    """A description chunk whose mesh uses the same vertex stride -- we copy its material and flags,
    never its geometry. Matching the stride matters: the material's shader expects that layout.

    `mat` lets the search skip character and weapon materials. Stride 40 is shared by scenery and by
    Hiro's weapons, so the FIRST match could be a weapon -- and its material then became the fallback
    for an imported prop, which drew the prop through the player's bone palette.
    """
    toc, num = LE._prm_toc(prm)
    for cid in range(num):
        o = LE._chunk(prm, toc, cid, 64)
        if o is None:
            continue
        w = struct.unpack_from("<16I", prm, o)
        if (w[0] >> 16) != DESC_MAGIC_HI:
            continue
        mo = LE._chunk(prm, toc, w[10], 16) if 0 < w[10] < num else None
        if mo is None:
            continue
        sid = struct.unpack_from("<I", prm, mo)[0]
        so = LE._chunk(prm, toc, sid, 16) if 0 < sid < num else None
        if so is None:
            continue
        vc, vch, _u, _ic = struct.unpack_from("<4I", prm, so)
        if not (vc and 0 < vch < num):
            continue
        _vo, vsz = struct.unpack_from("<II", prm, toc + vch * 16)
        if vc and vsz // vc == stride:
            if _is_skinned_material(mat, w[4] >> 16):
                continue                       # never hand a static prop a skinned material
            return cid, w
    return None, None


def append_asset(prm, mesh):
    """Append an asset's mesh as its own prop. Returns (new prm bytes, ids)."""
    toc, num = LE._prm_toc(prm)
    if not num:
        raise ValueError("this level has no chunk table")
    donor_id, dw = _find_donor_desc(prm, mesh["stride"])
    if donor_id is None:
        raise ValueError("no material donor with a %d-byte vertex layout in this level"
                         % mesh["stride"])

    vertex_id = num
    index_id = num + 1
    sidecar_id = num + 2
    meshrec_id = num + 3
    desc_id = num + 4
    list_id = num + 5
    prim_id = num + 6

    tris = triangles(mesh)
    used = max((max(t) for t in tris), default=0) + 1
    sidecar = struct.pack("<IIII", used, vertex_id, 0, index_id)
    meshrec = struct.pack("<IIII", sidecar_id, 0, 0, 0)

    desc = bytearray(struct.pack("<16I", *dw))
    struct.pack_into("<I", desc, 10 * 4, meshrec_id)          # word10 -> our mesh record
    # word5 is a COLLISION-TYPE bitmask, not a plain flag: foliage donors are marked
    # non-collidable, and 0x70 is what 240 real collision meshes carry.
    struct.pack_into("<I", desc, 5 * 4, dw[5] | LE.COLLIDE_MASK)
    drawlist = struct.pack("<IIII", desc_id, 0, 0, 0)

    prim = bytearray(64)
    struct.pack_into("<I", prim, 0, LE.PRIM_MAGIC)
    struct.pack_into("<I", prim, 5 * 4, 1)                    # word5 = how many descriptions
    struct.pack_into("<I", prim, 6 * 4, list_id)              # word6 -> our draw list
    struct.pack_into("<6f", prim, 8 * 4, *mesh["bbox"])       # words 8..13 = bbox

    new_entries = [(mesh["verts"], 1, 0), (mesh["idx"], 1, 0), (sidecar, 1, 0), (meshrec, 1, 0),
                   (bytes(desc), 1, 0), (drawlist, 1, 0), (bytes(prim), 1, 0)]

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
    out += prm[toc:toc + num * 16]                            # every existing entry, unchanged
    for o2, sz2, flags, pad in entries:
        out += struct.pack("<IIII", o2, sz2, flags, pad)
    struct.pack_into("<I", out, 0, newtoc)                    # word0: table offset
    struct.pack_into("<I", out, 4, num + len(new_entries))    # word1: chunk count
    struct.pack_into("<I", out, 8, newtoc)                    # word2: the same offset again

    return bytes(out), {"prim": prim_id, "desc": desc_id, "vertex": vertex_id,
                        "index": index_id, "donor_desc": donor_id}


def add_asset_to_level(zip_path, assets_dir, asset_id, level_zips):
    """Put an imported asset's mesh into a level. Returns the PrimId it can now be referenced by."""
    d = os.path.join(assets_dir, "entities", asset_id)
    with open(os.path.join(d, "asset.json"), encoding="utf-8") as f:
        rec = json.load(f)
    src = rec.get("found_in") or []
    if not src:
        raise ValueError("%s was not found in any level" % rec.get("name"))

    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    prm_name = next(n for n in blobs if n.lower().endswith(".prm"))
    prm = blobs[prm_name]

    # Already there? Then nothing needs appending -- reference the copy the level has.
    toc, num = LE._prm_toc(prm)
    for cid in range(num):
        o = LE._chunk(prm, toc, cid, 64)
        if o is None or struct.unpack_from("<I", prm, o)[0] != LE.PRIM_MAGIC:
            continue
        m = mesh_of(prm, cid)
        if m and content_id(m) == asset_id:
            return {"prim": cid, "appended": False}

    # Read the mesh back from a level that has it. The scene itself lives outside the game, so the
    # source levels are handed in rather than inferred from the scene's own path.
    by_stem = {os.path.splitext(os.path.basename(z))[0].lower(): z for z in level_zips}
    mesh = None
    for where in src:
        cand = by_stem.get(str(where.get("level", "")).lower())
        if not cand:
            continue
        m = mesh_of(_prm_of(cand), where["prim"])
        if m and content_id(m) == asset_id:
            mesh = m
            break
    if mesh is None:
        raise ValueError("could not read %s from any level it was found in" % rec.get("name"))

    new_prm, ids = append_asset(prm, mesh)
    blobs[prm_name] = new_prm
    import shutil
    if not os.path.exists(zip_path + ".orig"):
        shutil.copy2(zip_path, zip_path + ".orig")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for name, _ in items:
            out.writestr(name, blobs[name])
    ids["appended"] = True
    return ids


# -- placing an asset in a scene ------------------------------------------------------------------
# Adding a NEW entity to a level is the long-standing blocker: the GMS entity table and the PRP
# property blocks are index-paired, so inserting a record desynchronises everything after it, and the
# PRP->GMS assignment is a recursive tree walk rather than an index that could simply be extended.
#
# This sidesteps it. A prop's prim header points at a DRAW LIST of description chunks -- one per pass
# -- and the engine already ships props with many: 95 on one prim in this very level, with the list
# chunk sized to match. So a placed asset becomes an extra pass on a prop that is already in the
# scene and already active: the terrain. No entity is created, nothing is inserted, and the GMS is
# not touched at all.
#
# The cost is that every pass shares the host prop's transform, so the asset's vertices are
# translated into the terrain's local space on the way in. That is exact for placement; it does mean
# a placed asset moves if the terrain does, which is why the terrain's own position is read-only.
def _apply(m, v):
    """m is row-major 3x3; returns m . v."""
    return [m[0] * v[0] + m[1] * v[1] + m[2] * v[2],
            m[3] * v[0] + m[4] * v[1] + m[5] * v[2],
            m[6] * v[0] + m[7] * v[1] + m[8] * v[2]]


def _transpose(m):
    return [m[0], m[3], m[6], m[1], m[4], m[7], m[2], m[5], m[8]]


def _translate(mesh, delta, rot=None):
    """A copy of the vertex buffer, optionally rotated, then shifted. Position is the first three
    floats of each vertex.

    `rot` is the INVERSE of the host's transform. The engine applies the host's matrix to every pass
    the prop draws, and this host carries a 90 degree yaw -- so without pre-cancelling it, a prop
    placed here came out turned in game while the editor drew it straight, and landed somewhere
    other than where it was dropped.
    """
    v = bytearray(mesh["verts"])
    for i in range(mesh["vcount"]):
        at = i * mesh["stride"]
        p = list(struct.unpack_from("<3f", v, at))
        if rot:
            p = _apply(rot, p)
        struct.pack_into("<3f", v, at, p[0] + delta[0], p[1] + delta[1], p[2] + delta[2])
    return bytes(v)


# How big a prop may be before a generated hull is a bad idea. A backdrop, a cloud layer or a
# mountain would become an invisible wall across the level, and those are exactly the things that
# ship without a hull on purpose.
HULL_MAX_SIZE = 4000.0


def box_hull_part(parts):
    """A collision pass built from an asset's visible bounds, for a prop that ships without one.

    43 of the 128 assets in the library carry no `_Glacier/Collision` pass -- the author's fence among them
    -- and none of them lost it on import: the shipped levels compile their static collision OFFLINE
    against the props as authored, so a fence is solid in its own level with nothing of its own to
    inherit. A copy placed elsewhere has nothing to register, which is why you walk through it.

    So one is made. A BOX: twelve triangles is a single strip, which fits any collision record, where
    using the prop's own mesh would need as many strips as it has triangles and might not fit. The
    structure (stride, description words) is copied from a visible pass of the same prop, which is
    what shipped hulls look like -- stride 40, word5 0x70, material `_Glacier/Collision`.
    """
    vis = [p for p in parts if not p.get("collision") and not p.get("helper")]
    if not vis:
        return None
    pts = [q for p in vis for q in positions(p)]
    if not pts:
        return None
    lo = [min(q[k] for q in pts) for k in range(3)]
    hi = [max(q[k] for q in pts) for k in range(3)]
    if max(hi[k] - lo[k] for k in range(3)) > HULL_MAX_SIZE:
        return None                      # a backdrop or a mountain: leave it walk-through
    d = max(vis, key=lambda p: p["vcount"])
    stride = d["stride"]
    corners = [(lo[0], lo[1], lo[2]), (hi[0], lo[1], lo[2]), (hi[0], lo[1], hi[2]),
               (lo[0], lo[1], hi[2]), (lo[0], hi[1], lo[2]), (hi[0], hi[1], lo[2]),
               (hi[0], hi[1], hi[2]), (lo[0], hi[1], hi[2])]
    verts = bytearray()
    for c in corners:
        v = bytearray(stride)
        struct.pack_into("<3f", v, 0, *c)
        verts += v
    # outward-facing triangles, the winding a hull is read with
    faces = [(0, 2, 1), (0, 3, 2),        # bottom
             (4, 5, 6), (4, 6, 7),        # top
             (0, 1, 5), (0, 5, 4),        # -z
             (1, 2, 6), (1, 6, 5),        # +x
             (2, 3, 7), (2, 7, 6),        # +z
             (3, 0, 4), (3, 4, 7)]        # -x
    flat = [i for f in faces for i in f]
    idx = struct.pack("<HH", 1, len(flat)) + struct.pack("<%dH" % len(flat), *flat)
    words = list(d["words"])
    words[5] = 0x70                      # what a shipped hull carries; place_asset ORs in 0x102
    return {"verts": bytes(verts), "idx": idx, "vcount": 8, "stride": stride,
            "words": words, "sidecar": (8, 0, 8, 0),
            "material": d["material"], "txid": 0, "name": COLLISION_MATERIAL,
            "collision": True, "generated_hull": True}


def place_asset(zip_path, assets_dir, asset_id, world_pos, level_zips, host_prim, host_pos,
                host_matrix=None, used_hosts=None, host_pick=None, yaw=0,
                collision="own"):
    """Place an asset as a real prop: its own prim, carried by an entity already in the scene.

    Repointing an existing entity is the only way to get a prop into a level -- adding one is not
    possible, because the GMS entity table and the PRP blocks are index-paired. It is exactly how
    the terrain got here, which is why the terrain renders and behaves correctly and passes bolted
    onto its prim did not.
    """
    d = os.path.join(assets_dir, "entities", asset_id)
    with open(os.path.join(d, "asset.json"), encoding="utf-8") as f:
        rec = json.load(f)

    by_stem = {os.path.splitext(os.path.basename(z))[0].lower(): z for z in level_zips}
    src_zip, parts = None, []
    for where in (rec.get("found_in") or []):
        cand = by_stem.get(str(where.get("level", "")).lower())
        if not cand:
            continue
        sprm, smat, _stex = _level_blobs(cand)
        allp = prop_parts(sprm, smat, where["prim"])
        vis = [q for q in allp if not q["collision"]]
        if vis and parts_id(vis) == asset_id:
            # EVERY pass, collision included: the shipped prop lists its collision description in
            # the draw list, so a copy with only the visible passes is not the same prop.
            src_zip, parts, src_prim = cand, allp, where["prim"]
            break
    if not parts:
        raise ValueError("could not read %s from any level it was found in" % rec.get("name"))
    # A prop that ships without a hull gets one made, so it is solid where it is dropped instead of
    # something you walk through. Skipped for anything backdrop-sized, and for a level that has no
    # collision material to name it with.
    made_hull = False
    if collision != "none" and not any(p.get("collision") for p in parts):
        _hull = box_hull_part(parts)
        if _hull is not None:
            parts = list(parts) + [_hull]
            made_hull = True
    sprm, src_mat, src_tex = _level_blobs(src_zip)
    _toc, _num = LE._prm_toc(sprm)
    _po = LE._chunk(sprm, _toc, src_prim, 64)
    src_prim_words = list(struct.unpack_from("<16I", sprm, _po))

    # A prop gets an entity OF ITS OWN. Taking one over was only ever a workaround for not being
    # able to add entities: it costs the level an entity per prop and caps a scene at however many
    # happen to be usable. host_pick still names one explicitly, for diagnostics, and borrowing
    # remains the fallback so a scene stays placeable if creating an entity fails.
    # Prefer an entity that SHIPPED with the level, and create one only when none are left.
    #
    # Creating entities works -- the level loads and the prop draws -- but no created entity has
    # ever been confirmed solid, while the terrain, which sits on a repointed original entity, is
    # solid in these very scenes. Until that is settled, placement uses the arrangement that is
    # known to work; the terrain's group holds 320 usable entities, so this is not a real ceiling.
    # How much collision this prop needs, in the units the records are made of. A record cannot be
    # resized, so a host whose record holds fewer object slots than our hull has strips can only
    # carry PART of it -- the rest of the prop stays walk-through, which is exactly how a well ends
    # up solid on one side and open on the other. Hosts with room come first.
    # EVERY collision pass, not the first: the house's stairs are a second one, and a prop with
    # three hulls needs the strips for all three.
    need = 0
    try:
        for _cp in [q for q in parts if q.get("collision")]:
            need += max(1, -(-len(triangles(_cp)) // TRIS_PER_STRIP))
    except Exception:
        need = 0

    hosts = []
    if host_pick:
        hosts = [host_pick]
    else:
        hosts = free_hosts(zip_path, host_prim, host_pos, used_hosts, world_pos)
        if need > 1 and hosts:
            roomy = [h for h in hosts if (h.get("objects") or 0) >= need]
            if roomy:
                hosts = roomy + [h for h in hosts if h not in roomy]
        if not hosts:
            try:
                hosts = [create_host(zip_path, host_prim, world_pos,
                                     "%s_%s" % ((rec.get("name") or "prop")[:16], asset_id[:6]))]
            except Exception:
                hosts = []
    if not hosts:
        raise ValueError("this scene has no entity left to carry a prop "
                         "(%d already used)" % len(set(used_hosts or [])))
    host = hosts[0]
    short = need > 1 and 0 < (host.get("objects") or 0) < need

    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    prm_name = next(n for n in blobs if n.lower().endswith(".prm"))
    mat_name = next((n for n in blobs if n.lower().endswith(".mat")), None)
    # Where the level's bound trees think this host is. Static collision is only offered for a prim
    # whose box in those trees covers it, so the box has to travel with the prop -- and it can only
    # be matched against the host as AUTHORED, before the prim is rewritten below.
    import oct_trees as OT
    host_authored = None
    try:
        _e0, _r0, ins0 = _read_prp(zip_path)
        host_authored = OT.world_box(ins0, host["pos_idx"], host["prim_idx"], blobs[prm_name],
                                     host["prim"], LE._bounding_matrices(ins0))
    except Exception:
        host_authored = None
    tex_name = next((n for n in blobs if n.lower().endswith(".tex")), None)
    prm = blobs[prm_name]
    mat_blob = blobs.get(mat_name) if mat_name else None
    tex_blob = blobs.get(tex_name) if tex_name else None

    # Materials first: reuse this level's own where the name matches, import the rest.
    chosen, mat_blob, tex_blob = resolve_materials(
        prm, mat_blob, tex_blob, parts, src_mat, src_tex,
        (rec.get('name') or 'asset')[:20])

    new_prm, ids = append_prop_chunks(prm, parts, lambda q: chosen[id(q)], src_prim_words)

    # TAKE OVER THE HOST'S OWN PRIM where it has a usable collision record, instead of using the
    # prim we just appended. The level's static collision world is compiled offline against the
    # props as authored: it knows prim 6003 and has no idea prim 14240 exists, so an appended prim
    # is never queried however perfect its own octree record is. Rewriting an existing prim's draw
    # list, bbox and record keeps the identity the collision was compiled around while changing
    # what it draws and what it collides with.
    hijack = host.get("prim") if host.get("takeover") else None
    if hijack:
        po = LE._chunk(new_prm, LE._prm_toc(new_prm)[0], hijack, 64)
        if po is None:
            hijack = None
        else:
            buf = bytearray(new_prm)
            struct.pack_into("<I", buf, po + 5 * 4, len(ids["descs"]))
            struct.pack_into("<I", buf, po + 6 * 4, ids["list"])
            struct.pack_into("<6f", buf, po + 8 * 4, *ids["bbox"])
            new_prm = bytes(buf)
            ids = dict(ids, prim=hijack)
            # Everything else pointing at this prim now draws OUR prop. Those entities are
            # switched off (that is the condition for taking a shared record at all), but they
            # must never be handed to a later prop: two props on one prim means the second
            # rewrites the first's draw list and only one of them is ever seen.
            spent = list(host.get("shares") or [])
    blobs[prm_name] = new_prm
    if mat_name and mat_blob is not None:
        blobs[mat_name] = mat_blob
    if tex_name and tex_blob is not None:
        blobs[tex_name] = tex_blob

    # Hand the prop to the host entity: its own prim, standing at the requested spot. The mesh keeps
    # its authored local coordinates, so no transform has to be cancelled -- the entity carries it.
    # Collision: the prop gets a record of its OWN, appended to the .oct, shaped after the record
    # the shipped instance of this same prop uses. Borrowing the host's record worked structurally
    # but tied every placed prop to a donor, and there are only so many donors in a scene.
    oct_name = next((n for n in blobs if n.lower().endswith(".oct")), None)
    coll = [ids["descs"][k] for k, q in enumerate(parts) if q.get("collision")] or None
    template = source_record(src_zip, src_prim_words[7])
    coll_note = None
    if oct_name and coll is not None:
        try:
            if collision == "host":
                po = LE._chunk(new_prm, LE._prm_toc(new_prm)[0], host.get("prim"), 64)
                w7 = struct.unpack_from("<16I", new_prm, po)[7] if po is not None else 0
                if not w7:
                    raise ValueError("this entity has no collision record to take over")
                new_prm, new_oct = take_over_collision(new_prm, blobs[oct_name], ids["prim"],
                                                       coll, w7)
            elif hijack:
                # The prim we took over brought its own record. Rewrite it in place for our hull:
                # same record, same slot, same prim -- everything the compiled collision world
                # already refers to -- now describing our mesh.
                for _d in coll:
                    new_prm = set_desc_flags(new_prm, _d, 0x102)
                po = LE._chunk(new_prm, LE._prm_toc(new_prm)[0], hijack, 64)
                w7 = struct.unpack_from("<16I", new_prm, po)[7]
                new_prm, new_oct = take_over_collision(new_prm, blobs[oct_name], hijack, coll, w7)
            else:
                # Shape the record after the TERRAIN's, not after the shipped prop's. The terrain is
                # the one thing in these levels proven solid, and its record is minimal: 80 bytes,
                # one object, one node, covering its whole collision mesh. Copying the shipped
                # table's record instead gave 8 objects across a multi-node tree, two of whose
                # strips point at descriptions with no solid bits (0x102) -- the engine skips those.
                # Match the terrain's collision flags too, not just its record shape: it carries
                # word5 0x172 where our imported hull carries 0x70. Both have the solid bits, but
                # 0x172 is what the one proven-solid prop in these levels uses, and what 240 of
                # C01's collision meshes use.
                for _d in coll:
                    new_prm = set_desc_flags(new_prm, _d, 0x102)
                terr_rec = level_record(blobs[oct_name], new_prm, host_prim)
                if not terr_rec:
                    raise ValueError("this scene has no terrain record to shape collision after")
                new_prm, new_oct = own_collision(new_prm, blobs[oct_name], ids["prim"], coll,
                                                 terr_rec)
            blobs[oct_name] = new_oct
            blobs[prm_name] = new_prm
        except Exception as e:
            coll_note = str(e)                  # a prop you can walk through beats no prop
    elif coll is None:
        coll_note = "this asset has no collision mesh"


    entry, reader, ins = _read_prp(zip_path)
    # What the prop STANDS ON is its visible geometry. ids["bbox"] spans every appended pass, the
    # collision hull included, and a hull that reaches below the model (the well's goes 20 units
    # down) lifted the prop by exactly that much -- in the air, and disagreeing with the editor,
    # which previews from the visible bounds.
    vis = [q for part in parts if not part.get("collision") for q in positions(part)]
    if vis:
        bb = [min(q[k] for q in vis) for k in range(3)] + [max(q[k] for q in vis) for k in range(3)]
    else:
        bb = ids["bbox"]
    # World orientation we want: the shipped instance's, turned by the requested yaw. What goes in
    # the file is that WITH THE ANCESTORS' CONTRIBUTION CANCELLED, since the engine multiplies the
    # chain -- store the world matrix directly and the ancestors would turn it a second time.
    world = compose_yaw(source_world_pose(src_zip, src_prim) or source_pose(src_zip, src_prim), yaw)
    anc = ancestor_matrix(ins, SG_walk(ins), host["prim_idx"])
    # own . anc == world, so own = world . anc^-1, and an orthonormal matrix inverts by transposing.
    mtx = mat_mul(world, mat_transpose(anc))
    obb = oriented_bbox(bb, world)
    stand = [world_pos[0], world_pos[1] - obb[1], world_pos[2]]
    ins[host["prim_idx"]].op_data = ids["prim"]
    for n in range(3):
        ins[host["pos_idx"][n]].op_data = (float(stand[n]),)
    # The entity we took over brought its own rotation. Start from how the SHIPPED instance of this
    # prop is turned and add the requested yaw to it, so a table dropped at yaw 0 faces the way the
    # ones already in the game face.
    mats = LE._bounding_matrices(ins)
    mrow = mats.get(host["prim_idx"])
    if mrow:
        for n, v in enumerate(stored_of(mtx)):      # back into the engine's column-major order
            ins[mrow[n]].op_data = (float(v),)

    # THE STATIC WORLD: give the host its new box, so the engine queries this prop where it now
    # stands. Without this a placed prop is solid only because the dev console re-registers it as a
    # dynamic geom at load -- which the player reads but a dropped item does not, so loot fell
    # through the world.
    static_moved = []
    oct_name2 = next((n for n in blobs if n.lower().endswith(".oct")), None)
    if oct_name2 and host_authored:
        try:
            oct2 = bytearray(blobs[oct_name2])
            groups = OT.walk(oct2, OT.first_record(blobs[prm_name]))
            now = [stand[a] + obb[a] for a in range(3)] + [stand[a] + obb[3 + a] for a in range(3)]
            oct2, static_moved = OT.relocate(oct2, groups, host_authored, now)
            blobs[oct_name2] = bytes(oct2)
        except Exception as e:
            static_moved = [{"error": str(e)}]

    # Switch the host entity ON. Two of the four entities a scene can hand a prop to are marked
    # deactivated in the GMS (control word bit 0x400), and free_hosts offers the ones NEAREST the
    # terrain first -- which are exactly those two. A prop given to a switched-off entity is not
    # drawn and not collided with however correct its mesh, prim and octree record are, which is
    # why placed tables were invisible while the terrain, sitting on an active entity, was fine.
    # Being able to name the declaration that belongs to a PRP object is what makes this possible.
    host_note = None
    try:
        import scene_graph as SG
        gms_name = next((n for n in blobs if n.lower().endswith(".gms")), None)
        if gms_name:
            objs = SG.walk(ins)
            owner = SG.owner_object(objs, host["prim_idx"])
            if owner is not None:
                gms_body, slack = SG.gms_decompress(blobs[gms_name])
                gms_entry = owner[0] - 1           # the ROOT owns no declaration
                # Give the host the SAME control word the terrain's entity has, not merely the
                # deactivated bit cleared. That field carries far more than one flag -- 93 distinct
                # values across the level -- and hosts picked for their prim's collision record came
                # with 0x270 or 0x20182 where a drawing, colliding entity of this type has 0x201f2.
                # Clearing 0x400 alone left four placed props as two visible and one solid.
                want_ctl = None
                try:
                    t_i = next((i for _p, i, pid in _bounding_blocks(ins) if pid == host_prim), None)
                    if t_i is not None:
                        t_rec = SG.owner_object(objs, t_i)
                        if t_rec is not None:
                            want_ctl = SG.read_field(gms_body, t_rec[0] - 1, SG.CONTROL_OFF)
                except Exception:
                    want_ctl = None
                before = SG.read_field(gms_body, gms_entry, SG.CONTROL_OFF)
                if want_ctl:
                    SG.write_field(gms_body, gms_entry, SG.CONTROL_OFF, want_ctl)
                    after = want_ctl
                else:
                    before, after = SG.set_active(gms_body, gms_entry, True)
                # The declaration carries its own copy of the mesh id. The engine takes the PRP's --
                # that is how the terrain renders -- but leaving the two disagreeing serves nothing.
                SG.write_field(gms_body, gms_entry, SG.PRIMITIVE_OFF, ids["prim"])
                blobs[gms_name] = SG.gms_compress(gms_body, slack)
                host_note = ("host entity switched on" if before != after
                             else "host entity was already on")
    except Exception as e:
        host_note = "could not switch the host on: %s" % e

    import tempfile
    from PRP import PRPWriter
    out_prp = os.path.join(tempfile.gettempdir(), "_place_%s.prp" % os.path.basename(zip_path))
    PRPWriter(out_prp).write(reader.flags, reader.definitions, ins, reader.is_raw)
    with open(out_prp, "rb") as f:
        if not isinstance(entry, str):
            raise RuntimeError("the PRP entry name was overwritten (%r) -- the edited PRP would be "
                               "dropped and the level written with the original" % (entry,))
        blobs[entry] = f.read()

    import shutil
    if not os.path.exists(zip_path + ".orig"):
        shutil.copy2(zip_path, zip_path + ".orig")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z2:
        for name, _ in items:
            z2.writestr(name, blobs[name])

    return {"asset": asset_id, "name": rec.get("name"), "prim": ids["prim"],
            "host_shipped_active": bool(host.get("active", True)),
            "desc": ids["descs"][0], "descs": ids["descs"], "host": host["prim_idx"],
            "at": [round(v, 1) for v in world_pos], "size": rec.get("size"),
            "matrix": [round(v, 6) for v in world], "origin": [round(v, 2) for v in stand],
            "box": {"min": [round(stand[k] + obb[k], 2) for k in range(3)],
                    "max": [round(stand[k] + obb[3 + k], 2) for k in range(3)]},
            "static": static_moved,
            "hull": "box" if made_hull else None,
            "solid": coll_note is None, "collision_note": (
                coll_note if coll_note is not None else
                ("only %d of %d collision strips fit this entity's record -- part of it is "
                 "walk-through" % (host.get("objects") or 0, need)) if short else None),
            "collision": collision,
            "host_note": host_note}


def unplace_asset(zip_path, host_prim, desc_id, descs=None):
    """Take a placed asset out again by removing its draw pass from the host.

    The appended chunks are left where they are: every chunk id after them would shift otherwise,
    and dead chunks cost nothing but space. What matters is that the host stops drawing the pass.
    """
    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    prm_name = next(n for n in blobs if n.lower().endswith(".prm"))
    prm = bytearray(blobs[prm_name])
    toc, num = LE._prm_toc(prm)
    ho = LE._chunk(prm, toc, host_prim, 64)
    if ho is None:
        raise ValueError("host prim %d is missing" % host_prim)
    hw = struct.unpack_from("<16I", prm, ho)
    lo, lsz = struct.unpack_from("<II", prm, toc + hw[6] * 16)
    drop = set(descs or [desc_id])
    passes = [d for d in struct.unpack_from("<%dI" % (lsz // 4), prm, lo)[:max(hw[5], 1)]
              if d not in drop]
    if not passes:
        raise ValueError("that would leave the terrain with nothing to draw")
    slots = lsz // 4
    struct.pack_into("<%dI" % slots, prm, lo, *(passes + [0] * (slots - len(passes))))
    struct.pack_into("<I", prm, ho + 5 * 4, len(passes))

    blobs[prm_name] = bytes(prm)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for name, _ in items:
            out.writestr(name, blobs[name])
    return {"passes": len(passes)}


# -- a prop is several passes -----------------------------------------------------------------
# A prop's prim points at a DRAW LIST, and each entry is a separate mesh with its own material.
# Hiro's table has three: a 24-vertex collision proxy, and two visible meshes of 101 and 35
# vertices. Importing only the first pass -- as the first version did -- gave a crude box wearing a
# collision material, which is why it looked wrong and had no sensible texture.
#
# So an asset keeps every pass: the visible ones are what gets drawn, and the collision one is kept
# apart because it is what makes the prop solid, not something to render.
COLLISION_MATERIAL = "_Glacier/Collision"


def _mat_name(mat, idx):
    try:
        import sword_material_split as SM
        m = SM.mat_material(mat, idx)
        return (m or {}).get("name") or ""
    except Exception:
        return ""


def _diffuse_txid(mat, idx):
    try:
        import sword_material_split as SM
        return SM.mat_diffuse_txid(mat, idx)
    except Exception:
        return None


def _stride_of(vsz, vcount):
    """Vertex stride, allowing for the 8-byte trailer a V40 chunk carries.

    The chunk is not always an exact multiple of the vertex count: the table's 101-vertex mesh is
    4048 bytes, which is 101*40 + 8. Insisting on an exact multiple silently rejected every real
    mesh and left only the collision proxy, whose 24*40 happens to divide exactly.
    """
    for trailer in (0, 8):
        if vcount and (vsz - trailer) % vcount == 0:
            st = (vsz - trailer) // vcount
            if 12 <= st <= 64:
                return st
    return 0


def _mesh_from_desc(prm, toc, num, did):
    """The geometry a single description draws."""
    do = LE._chunk(prm, toc, did, 64)
    if do is None:
        return None
    dw = struct.unpack_from("<16I", prm, do)
    if (dw[0] >> 16) != DESC_MAGIC_HI:
        return None
    mo = LE._chunk(prm, toc, dw[10], 16) if 0 < dw[10] < num else None
    if mo is None:
        return None
    sid = struct.unpack_from("<I", prm, mo)[0]
    so = LE._chunk(prm, toc, sid, 16) if 0 < sid < num else None
    if so is None:
        return None
    vcount, vchunk, _used, ichunk = struct.unpack_from("<4I", prm, so)
    if not (0 < vchunk < num and 0 < ichunk < num and vcount):
        return None
    vo, vsz = struct.unpack_from("<II", prm, toc + vchunk * 16)
    io_, isz = struct.unpack_from("<II", prm, toc + ichunk * 16)
    stride = _stride_of(vsz, vcount)
    if vo + vsz > len(prm) or io_ + isz > len(prm) or not stride:
        return None
    return {"desc": did, "verts": bytes(prm[vo:vo + vsz]), "idx": bytes(prm[io_:io_ + isz]),
            "vcount": vcount, "stride": stride, "material": dw[4] >> 16,
            "flags": dw[5], "words": dw,
            # the whole sidecar, not just the counts: field 2 carries something per-mesh (73 and 179
            # for the table's two passes) that a rebuilt record cannot reinvent, so it travels along
            "sidecar": struct.unpack_from("<4I", prm, so)}


HELPER_PREFIX = "_Glacier/"


def is_helper_material(name):
    """Is this pass the engine's own helper geometry rather than something it draws?

    Everything under `_Glacier/` is: Collision, **Coverbox** (where a ninja can hide), InsideBound,
    and the typed collision surfaces WorldColi/WC_030_Wood ... WC_160_Plaster. The game draws none
    of them. The editor only ever filtered the plain `_Glacier/Collision`, so a pine tree showed its
    cover volume as a solid WHITE BOX that is nowhere to be seen in the game.

    This is for DISPLAY only. The passes stay in the asset and are still written into a level --
    they are part of the prop, and `parts_id` (an asset's identity) still counts them, so no id
    changes and nothing in the library has to be re-imported.
    """
    return bool(name) and str(name).startswith(HELPER_PREFIX)


def prop_parts(prm, mat, prim):
    """Every pass of a prop: [{mesh fields..., material, name, txid, collision, helper}]."""
    toc, num = LE._prm_toc(prm)
    off = LE._chunk(prm, toc, prim, 64)
    if off is None:
        return []
    w = struct.unpack_from("<16I", prm, off)
    if w[0] != LE.PRIM_MAGIC or not w[5] or not (0 < w[6] < num):
        return []
    lo, lsz = struct.unpack_from("<II", prm, toc + w[6] * 16)
    if lo + lsz > len(prm):
        return []
    ids = struct.unpack_from("<%dI" % (lsz // 4), prm, lo)[:max(w[5], 1)]
    out = []
    for did in ids:
        m = _mesh_from_desc(prm, toc, num, did)
        if not m:
            continue
        nm = _mat_name(mat, m["material"])
        m["name"] = nm
        m["txid"] = _diffuse_txid(mat, m["material"])
        m["collision"] = (nm == COLLISION_MATERIAL)
        m["helper"] = is_helper_material(nm)
        out.append(m)
    return out


def uvs(mesh):
    """Texture coordinates -- two floats at +20 of each vertex, the layout the import path writes."""
    if mesh["stride"] < 28:
        return []
    return [struct.unpack_from("<2f", mesh["verts"], i * mesh["stride"] + 20)
            for i in range(mesh["vcount"])]


def _texture_png(tex_bytes, txid, out_path, punch=None):
    """Write one texture, found by its TXID, as a PNG. The id lives at the entry magic + 8.

    `punch` passes a caller's knowledge of whether this texture is used with transparency through to
    the DXT1 decoder (see mat_transparent); None leaves it to the decoder's own heuristic.
    """
    import extract_game_assets as X
    from PIL import Image
    for mag, fc in X._TEX_MAGICS.items():
        pos = 0
        while True:
            i = tex_bytes.find(mag, pos)
            if i < 0:
                break
            pos = i + 8
            try:
                if struct.unpack_from("<I", tex_bytes, i + 8)[0] != txid:
                    continue
                wh = struct.unpack_from("<I", tex_bytes, i + 12)[0]
                w, h = wh & 0xffff, wh >> 16
                nu = tex_bytes.index(b"\0", i + 32)
                ls0 = struct.unpack_from("<I", tex_bytes, nu + 1)[0]
                px = tex_bytes[nu + 5:nu + 5 + ls0]
                if len(px) < ls0:
                    continue
                # dimensions are stored TRANSPOSED
                rgba = X._decode_entry(px, h, w, fc, punch=punch)
                Image.frombytes("RGBA", (h, w), rgba).save(out_path)
                return {"name": tex_bytes[i + 32:nu].decode("latin-1", "replace"),
                        "w": h, "h": w, "format": fc}
            except Exception:
                continue
    return None


# -- textures and materials -----------------------------------------------------------------------
# A description references its material by an index into the LEVEL's .MAT, and that material
# references its texture by a TXID into the LEVEL's .TEX. Both are per-level. So a prop appended
# into a scene cannot keep the material it had in C01 -- that index means something else here, which
# is why a placed prop wore whatever the donor material happened to use.
#
# Importing means carrying both across: copy the texture entry into this level's .TEX under a free
# TXID, clone a local material that already renders correctly and point its mapDiffuse at that TXID,
# then set the appended description to the new material.
def tex_insert_entry(tex, blob, new_txid):
    """Insert a texture entry taken from ANOTHER level's .TEX, under a new TXID.

    Same shape as the in-level copy: entries live before the header's tail regions, so inserting at
    header[0] leaves every existing entry offset valid. The TXID->offset lookup table must also get
    the new slot -- without it the engine resolves the texture to nothing and the mesh renders black
    as soon as something forces a re-bind.
    """
    import sword_material_split as SM
    tex = bytearray(tex)
    blob = bytearray(blob)
    struct.pack_into("<I", blob, 4 + 8, new_txid)          # TXID lives at magic+8

    h = list(struct.unpack_from("<4I", tex, 0))
    insert_at = h[0]
    if not (0 < insert_at <= len(tex)):
        raise ValueError("unexpected .TEX header layout")
    out = bytearray(tex[:insert_at]) + blob + bytearray(tex[insert_at:])
    delta = len(blob)
    for k in (0, 1):
        if h[k]:
            struct.pack_into("<I", out, k * 4, h[k] + delta)
    if h[3] > 0x1000:
        struct.pack_into("<I", out, 12, h[3] + delta)

    table = h[0] + delta
    slots = (h[1] - h[0]) // 4
    if not (0 <= new_txid < slots):
        raise ValueError("TXID %d outside the %d-slot .TEX lookup table" % (new_txid, slots))
    struct.pack_into("<I", out, table + new_txid * 4, insert_at)
    return bytes(out)


def _src_tex_blob(src_tex, txid):
    """The complete .TEX entry carrying this TXID, ready to be inserted elsewhere.

    Every format's magic is scanned, not just DXT1's: a snow texture stored as DXT5 was "not in
    the source level" when only the one magic was looked for.
    """
    import extract_game_assets as X
    for mag in X._TEX_MAGICS:
        pos = 0
        while True:
            i = src_tex.find(mag, pos)
            if i < 0:
                break
            pos = i + 8
            if i < 4 or struct.unpack_from("<I", src_tex, i + 8)[0] != txid:
                continue
            size = struct.unpack_from("<I", src_tex, i - 4)[0]
            start = i - 4
            if size <= 0 or start + size > len(src_tex):
                continue
            try:
                nu = src_tex.index(bytes([0]), i + 32)
                name = src_tex[i + 32:nu].decode("latin-1", "replace")
            except ValueError:
                name = ""
            return bytes(src_tex[start:start + size]), name
    return None, None


def material_by_name(mat, name):
    """The index of a material with this exact name, or None.

    Scenery materials under Locations/All_Levels are shared between levels, so an asset's own
    material is often ALREADY in the target level. Using it is better than cloning something local
    and swapping its texture: a clone inherits the donor's blending, which is how a solid prop ended
    up half transparent.
    """
    import sword_material_split as SM
    if not name:
        return None
    tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
    for i, v in enumerate(tbl):
        if not v:
            continue
        m = SM.mat_material(mat, i)
        if m and m.get("name") == name:
            return i
    return None


def mat_rsta(mat, idx):
    """The bytes of a material's RSTA sub-block -- its render state.

    Two scenery materials in the same level differ in almost nothing else: the 20 BIND entries and
    most of their pointers are shared, and only mapDiffuse and RSTA vary. RSTA is what decides
    blending, so cloning a donor with the wrong one is what made a solid prop half see-through.
    """
    import sword_material_split as SM
    m = SM.mat_material(mat, idx)
    if not m:
        return None
    for k in range(m["count"]):
        t, v, x = struct.unpack_from("<III", mat, m["block"] + k * 12)
        if SM.tag_of(t) == "RSTA":
            n = x & 0xFFFF
            return bytes(mat[v:v + n * 12])
    return None


def _stride_materials(prm, stride):
    """Every material this level uses on a mesh with the given vertex layout, in file order."""
    toc, num = LE._prm_toc(prm)
    out, seen = [], set()
    for cid in range(num):
        o = LE._chunk(prm, toc, cid, 64)
        if o is None:
            continue
        w = struct.unpack_from("<16I", prm, o)
        if (w[0] >> 16) != DESC_MAGIC_HI:
            continue
        mo = LE._chunk(prm, toc, w[10], 16) if 0 < w[10] < num else None
        if mo is None:
            continue
        sid = struct.unpack_from("<I", prm, mo)[0]
        so = LE._chunk(prm, toc, sid, 16) if 0 < sid < num else None
        if so is None:
            continue
        vc, vch, _u, _ic = struct.unpack_from("<4I", prm, so)
        if not (vc and 0 < vch < num):
            continue
        _vo, vsz = struct.unpack_from("<II", prm, toc + vch * 16)
        if vsz // vc == stride:
            m = w[4] >> 16
            if m not in seen:
                seen.add(m)
                out.append(m)
    return out


def donor_by_rsta(dst_mat, src_mat, src_idx, candidates):
    """A donor whose render state matches the asset's own -- chosen only from `candidates`.

    Cloning needs a donor from the target file, because a material's entries point into their own
    file, and the clone keeps everything except the texture: pick one with the wrong render state
    and the prop draws half transparent.

    The candidates MUST be materials already used with this vertex layout. Searching the whole
    table instead found `Weapons/Sword_Ninja_01_WPN_LN` -- a skinned-mesh material -- for a static
    prop, and the level crashed on load, exactly as _find_donor_desc's own note warns: the
    material's shader expects that layout.
    """
    want = mat_rsta(src_mat, src_idx)
    if want is None:
        return None
    import sword_material_split as SM
    hit = [i for i in candidates if mat_rsta(dst_mat, i) == want]
    # Prefer scenery. Weapons and characters share the render state and the vertex layout, but a
    # static prop cloned from `Weapons/Sword_Ninja_01_WPN_LN` crashes the level on load.
    for i in hit:
        nm = (SM.mat_material(dst_mat, i) or {}).get("name") or ""
        if nm.startswith("Locations/"):
            return i
    return hit[0] if hit else None


def import_material(tex, mat, src_tex, src_txid, donor_material, label, rsta_from=None):
    """Carry one texture + material into this level. Returns (tex, mat, new material index).

    `rsta_from=(source .mat bytes, index)` ports the asset's OWN render state onto the clone. The
    donor only lends its property block, and a donor's blending is not the asset's: the tent canvas
    came out black and one-sided because the nearest donor was wood (no blending, culled one side)
    and C01 owns no material with fabric's state at all.
    """
    import sword_material_split as SM
    blob, name = _src_tex_blob(src_tex, src_txid)
    if blob is None:
        raise ValueError("texture %s is not in the source level" % src_txid)

    ents = SM.tex_entries(tex)
    used_tx = max([e[4] for e in ents] + list(SM.mat_used_txids(mat) or {0}))
    new_txid = used_tx + 1
    tex = tex_insert_entry(tex, blob, new_txid)

    # The material table is DENSE: the engine walks it until it hits a zero, so a new material has
    # to go at last_used + 1. Appending at a fixed index leaves a gap and the mesh silently vanishes.
    tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
    used = [i for i, v in enumerate(tbl) if v]
    if not used:
        raise ValueError("this level has no material table")
    new_idx = max(used) + 1
    if new_idx >= len(tbl):
        raise ValueError("material table is full")
    mat = SM.mat_clone_material(mat, donor_material, new_idx, new_txid, label,
                                rsta_from=rsta_from)[0]
    return tex, mat, new_idx




def mat_state(mat, idx):
    """A material's render state as {tag: value}: BENA/ATST/FENA ints, OPAC a float, BMOD and CULL
    text ('TRANS', 'TwoSided'). Strings are resolved because their offsets mean nothing elsewhere."""
    import sword_material_split as SM
    r = mat_rsta(mat, idx)
    if not r:
        return {}
    out = {}
    for k in range(len(r) // 12):
        t, v, x = struct.unpack_from("<III", r, k * 12)
        tag = SM.tag_of(t)
        if (x >> 16) == 1 and v:
            out[tag] = SM.cstr(mat, v)
        elif (x >> 16) == 0:
            out[tag] = struct.unpack_from("<f", r, k * 12 + 4)[0]
        else:
            out[tag] = v
    return out


def mat_transparent(mat, idx):
    """Does this material draw with transparency -- blended or alpha-tested?

    This is the authority on whether a DXT1 texture's 3-colour mode means holes. Guessing it from
    the texels fails on exactly the art that needs it: the tent canvas has 5.4% punch-through
    texels, under the decoder's 10% heuristic, so it decoded opaque and its see-through parts came
    out black.
    """
    try:
        st = mat_state(mat, idx)
    except Exception:
        return False
    return bool(st.get("BENA") or st.get("ATST") or st.get("BMOD") == "TRANS")


def _rsta_cull(mat, idx):
    """A material's CULL mode as text ('TwoSided', 'OneSided', 'DontCare'), or None."""
    try:
        return mat_state(mat, idx).get("CULL")
    except Exception:
        return None


def resolve_materials(prm, mat_blob, tex_blob, parts, src_mat, src_tex, label):
    """Pick a material in THIS level for each of an asset's passes.

    -> (chosen {id(part): material index}, mat_blob, tex_blob), the blobs having grown by any
    material and texture that had to be imported.

    Shared by placing an asset as a prop and by giving a breakable library meshes. The
    breakable path used to do the name match alone and fall back to whatever material the
    first same-stride mesh in the level happened to use, which is why an imported tent drew
    its canvas in a local material -- black."""
    chosen = {}
    for part in parts:
        donor_id, dw = _find_donor_desc(prm, part["stride"], mat_blob)
        material = (dw[4] >> 16) if donor_id is not None else 0
        same = material_by_name(mat_blob, part.get("name")) if mat_blob is not None else None
        decided = False               # did the pass get ITS OWN material, by name or by import?
        if same is not None:
            material = same
            decided = True
        elif mat_blob is not None and tex_blob is not None and part.get("txid"):
            try:
                # A sibling pass of the SAME asset whose material this level already has is the
                # best donor there is. Collision passes are skipped: taking the first sibling that
                # resolved picked `_Glacier/Collision`, and cloning a visible mesh from a collision
                # material is what made placed props draw half see-through.
                sib = None
                for other in parts:
                    if other is part or other.get("collision"):
                        continue
                    hit = material_by_name(mat_blob, other.get("name"))
                    if hit is not None:
                        sib = hit
                        break
                # Prefer a donor whose RENDER STATE matches the asset's own material: the clone
                # keeps the donor's blending, and a mismatch is what made placed props draw
                # half transparent in levels that do not already own the material.
                by_state = donor_by_rsta(mat_blob, src_mat, part["material"],
                                         _stride_materials(prm, part["stride"]))
                if _is_skinned_material(mat_blob, by_state):
                    by_state = None            # same rule for the render-state donor
                donor = sib if sib is not None else by_state
                tex_blob, mat_blob, material = import_material(
                    tex_blob, mat_blob, src_tex, part["txid"],
                    donor if donor is not None else material,
                    label,
                    rsta_from=(src_mat, part["material"]))
                decided = True
            except Exception:
                pass
        if not decided and _is_skinned_material(mat_blob, material):
            # ONLY for the fallback. Nothing resolved and the only stride match was a weapon, so
            # draw with the level's own scenery material rather than through the player's skeleton:
            # a wrong texture is cosmetic, a prop riding Hiro's animation is not.
            #
            # It must NOT apply to a material the pass resolved for itself. The temple's hanging
            # sign is `Characters/Ninja/HatSign_01` -- a Characters/ name, so this rejected it even
            # though the level already owned that very material (216) and the game draws the temple
            # with it. The sign was handed `Ceramic_Flask_Healing_01_ALL` instead and vanished from
            # in front of the building, while the editor, which draws the asset's own texture, kept
            # showing it.
            material = _first_scenery_material(mat_blob) or 0
        chosen[id(part)] = material
        # Whether the material itself draws both faces. A sheet whose material culls 'TwoSided'
        # needs no mirrored triangles, and mirroring one would blend the canvas over itself.
        try:
            part["mat_two_sided"] = (_rsta_cull(mat_blob, material) == "TwoSided")
        except Exception:
            part["mat_two_sided"] = False
    return chosen, mat_blob, tex_blob

# -- placing an asset as a prop of its own --------------------------------------------------------
# The draw-pass approach put an asset's meshes into the TERRAIN's prim. That renders, but the prop
# is not a prop: it has no prim of its own, so it inherits the terrain's transform and can never
# have collision, because collision hangs off a prim's own octree record.
#
# Both things that already work do it the other way. The baked terrain is a real prop -- own prim,
# own entity -- and the console's runtime clone gives each copy its own description chunk for the
# same reason. So this builds a genuine prop and hands it to an entity that is already in the scene
# and already active, by repointing that entity's PrimId. That is exactly what baking the terrain
# did, and it is why the terrain looks right.
def append_prop_chunks(prm, parts, material_for, src_prim_words=None):
    """Append a complete prop: meshes, descriptions, a draw list and a prim header of its own.

    The header is COPIED from the prop's own prim rather than built from scratch. Comparing the
    table in the two levels that ship it showed why: both carry word3=2 and a non-zero word4, and so
    does the terrain prim that works, while a hand-built header had zeros there. Whatever those
    words mean, every prop that renders has them and the ones I wrote did not.
    """
    toc, num = LE._prm_toc(prm)
    out = bytearray(prm)
    entries = []
    next_id = num
    desc_ids = []
    lo = [1e30] * 3
    hi = [-1e30] * 3

    for part in parts:
        vertex_id, index_id, sidecar_id, meshrec_id, desc_id = (next_id, next_id + 1, next_id + 2,
                                                                next_id + 3, next_id + 4)
        next_id += 5
        src_sc = part.get("sidecar") or (part["vcount"], 0, 0, 0)
        sidecar = struct.pack("<IIII", src_sc[0], vertex_id, src_sc[2], index_id)
        meshrec = struct.pack("<IIII", sidecar_id, 0, 0, 0)

        sw = list(part["words"])
        desc = bytearray(struct.pack("<16I", *sw))
        struct.pack_into("<I", desc, 10 * 4, meshrec_id)
        struct.pack_into("<I", desc, 4 * 4, (sw[4] & 0xFFFF) | (material_for(part) << 16))

        # A SHEET GETS ITS BACK. Without this, a wall of the tent is culled away or shows its
        # black inside depending on which way the prop ended up facing. Not needed once the pass
        # carries a material that culls 'TwoSided' itself -- and mirroring the triangles of a
        # blended sheet would draw it over itself.
        idx = part["idx"]
        if part.get("mat_two_sided"):
            pass
        elif part.get("double_sided", True) and is_open_sheet(part):
            idx = double_sided_idx(idx)
        for data in (part["verts"], idx, sidecar, meshrec, bytes(desc)):
            while len(out) % 16:
                out.append(0)
            entries.append((len(out), len(data), 1, 0))
            out += data
        desc_ids.append(desc_id)

        for q in positions(part):
            for k in range(3):
                lo[k] = min(lo[k], q[k])
                hi[k] = max(hi[k], q[k])

    slots = max(4, len(desc_ids))
    if slots % 4:
        slots += 4 - (slots % 4)
    drawlist = struct.pack("<%dI" % slots, *(desc_ids + [0] * (slots - len(desc_ids))))
    while len(out) % 16:
        out.append(0)
    list_id = next_id
    entries.append((len(out), len(drawlist), 1, 0))
    out += drawlist
    next_id += 1

    prim = bytearray(struct.pack("<16I", *(src_prim_words or [LE.PRIM_MAGIC] + [0] * 15)))
    struct.pack_into("<I", prim, 0, LE.PRIM_MAGIC)
    struct.pack_into("<I", prim, 5 * 4, len(desc_ids))     # how many passes it draws
    struct.pack_into("<I", prim, 6 * 4, list_id)
    struct.pack_into("<I", prim, 7 * 4, 0)                 # no collision record of its own yet
    struct.pack_into("<6f", prim, 8 * 4, lo[0], lo[1], lo[2], hi[0], hi[1], hi[2])
    while len(out) % 16:
        out.append(0)
    prim_id = next_id
    entries.append((len(out), len(prim), 1, 0))
    out += bytes(prim)

    while len(out) % 16:
        out.append(0)
    newtoc = len(out)
    out += prm[toc:toc + num * 16]
    for o2, sz2, flags, pad in entries:
        out += struct.pack("<IIII", o2, sz2, flags, pad)
    struct.pack_into("<I", out, 0, newtoc)
    struct.pack_into("<I", out, 4, num + len(entries))
    struct.pack_into("<I", out, 8, newtoc)
    return bytes(out), {"prim": prim_id, "descs": desc_ids, "list": list_id,
                        "bbox": lo + hi}


# The base level leaves exactly three world-placed static meshes switched on, and they are all the
# same stone: prim 5348. The terrain was made by taking one of them over, which is why the terrain
# renders. The other two are the only entities in an emptied scene that are known to be ACTIVE, so
# they are the only safe hosts for a placed prop -- a prop given to a switched-off entity is simply
# invisible, which is what happened when any nearby block was used.
#
# Two hosts is a real ceiling. Lifting it needs the GMS-to-PRP pairing, so that a chosen entity can
# be switched on to order; the entity order is a recursive tree walk, not an index, and counting
# types does not recover it (a count that matched exactly still mapped the terrain to the wrong
# entity).
BASE_HOST_PRIM = 5348


def _host_rank(h):
    """A record this prop can take over, an entry the static world can follow, switched on, near.

    The first key used to be "sole user of its prim". Taking over a record SHARED with entities
    that are all switched off is just as safe and there are nine times as many of them.
    """
    return (not h.get("takeover"), not h.get("static"), not h["active"], h["distance"])


def _spend(rows, used):
    """Drop the hosts that are spoken for -- including the ones that share a taken prim.

    Two entities pointing at one prim cannot both carry a prop: whichever is written second
    rewrites the first's draw list, and one of the two props vanishes. So a prim is spent as a
    whole, not per entity.
    """
    used = set(x for x in (used or []) if x is not None)
    gone = set()
    for h in rows:
        if h["prim_idx"] in used:
            gone.add(h.get("prim"))
    return [dict(h) for h in rows
            if h["prim_idx"] not in used and (h.get("prim") not in gone or not h.get("prim"))]


def free_hosts(zip_path, terrain_prim, terrain_pos, used=None, near=None):
    """Entities that can carry a placed prop.

    A host has to be an entity that is already in the scene, because entities cannot be added. What
    makes one usable was established the hard way:

    * It must be in the TERRAIN'S OWN GROUP. A group is culled as a unit, so a prop handed to an
      entity from another group never appears however active it is and however near it is moved.
    * It must be the same kind of entity as the terrain's own host (GMS type 0x200002 here) --
      a static geometry entity rather than a trigger, sound or light.
    * It has to be switched on. Most are not, in a level that was emptied by switching them off.

    Matching on "already carries the stone mesh" gave four candidates, two of them in other groups,
    so a scene could hold one prop. The terrain's group holds 321 entities of the right type.
    """
    used = set(x for x in (used or []) if x is not None)
    # The survey below -- walk the scene graph, decompress the GMS, read every candidate's
    # collision record -- depends on the level, not on which props have already been placed, and it
    # costs about three seconds. Placing three props ran it three times. Inside a build it is done
    # once and then filtered, which is all the later calls ever needed.
    import level_bundle
    _b = level_bundle.bundle_for(zip_path)
    _cached = getattr(_b, "host_survey", None) if _b is not None else None
    if _cached is not None and _cached[0] == terrain_prim:
        out = _spend(_cached[1], used)
        for h in out:
            h["distance"] = round(_dist(h["pos"], near or terrain_pos))
        out.sort(key=_host_rank)
        if out:
            return out
    _e, _r, ins = _read_prp(zip_path)
    blocks = _bounding_blocks(ins)
    try:
        import scene_graph as SG
        objs = SG.walk(ins)
        gms_body, _slack = SG.gms_decompress(_level_gms(zip_path))
        terr_i = next((i for _p, i, pid in blocks if pid == terrain_prim), None)
        trec = SG.owner_object(objs, terr_i) if terr_i is not None else None
        if trec is None:
            raise ValueError("the terrain's entity could not be located")
        group = trec[4]
        want_type = SG.read_field(gms_body, trec[0] - 1, SG.TYPE_OFF)
        # WHICH entities share each prim, not just how many. A record shared with entities that
        # are all switched off is as good as a sole-user one -- nothing else in the scene draws or
        # collides with that prim -- and that distinction is the difference between 20 solid props
        # and about 200: of 310 hosts, 270 have a collision record but only 79 hold it alone.
        users = {}
        for _p, _i, pid in blocks:
            if isinstance(pid, int) and pid > 0:
                users.setdefault(pid, []).append(_i)
        # Which hosts the level's STATIC collision trees can still follow. A prop is only solid
        # from the file if its entry in those trees can be identified and moved with it, so a host
        # that can be matched is worth far more than one that merely sits nearby.
        import oct_trees as OT
        prm_now = _prm_of(zip_path)
        try:
            tree_groups = OT.walk(prm_now and _level_oct(zip_path) or b"", OT.first_record(prm_now))
        except Exception:
            tree_groups = []
        oct_now = _level_oct(zip_path)
        mats_now = LE._bounding_matrices(ins)
        out = []
        for p, i, pid in blocks:
            if i == terr_i:
                continue
            rec = SG.owner_object(objs, i)
            if rec is None or rec[4] != group:
                continue
            # An entity with CONTROLLERS of its own is not an empty shell: FoamPlane_Anim carries
            # MatPosAnim, so the barrel handed to it slid back and forth across the terrain. Whatever
            # the controller animates -- position, vertices, state -- it animates our prop too.
            if rec[6]:
                continue
            e = rec[0] - 1
            if SG.read_field(gms_body, e, SG.TYPE_OFF) != want_type:
                continue
            q = [ins[k].op_data[0] for k in p]
            # The co-users of this prim, and whether EVERY one of them is switched off. A co-user
            # that is on would lose its mesh to our prop, so those records stay off limits.
            shares = [j for j in users.get(pid, []) if j != i]
            co_off = True
            for j in shares:
                rc = SG.owner_object(objs, j)
                if rc is None or not (SG.read_field(gms_body, rc[0] - 1, SG.CONTROL_OFF)
                                      & SG.DEACTIVATED):
                    co_off = False
                    break
            static_ok = False
            if tree_groups:
                try:
                    wb = OT.world_box(ins, p, i, prm_now, pid, mats_now)
                    static_ok = OT.match(oct_now, tree_groups, wb) is not None
                except Exception:
                    static_ok = False
            _objs = _record_objects(zip_path, pid)
            out.append({"static": static_ok,
                        "shares": shares,
                        # a record this prop may rewrite: it is either ours alone, or shared only
                        # with entities the emptying pass switched off
                        "takeover": bool(_objs) and (len(shares) == 0 or co_off),
                        "pos_idx": p, "prim_idx": i, "prim": pid,
                        "active": not (SG.read_field(gms_body, e, SG.CONTROL_OFF)
                                       & SG.DEACTIVATED),
                        "empty": pid == 0,
                        "objects": _objs,
                        "sole_user": len(users.get(pid, [])) == 1,
                        "pos": [round(v, 2) for v in q],
                        "distance": round(_dist(q, near or terrain_pos))})
        # A host whose prim ALREADY has a collision record, and which no other entity shares, comes
        # first: taking that prim over -- rather than appending a new one -- keeps the prim identity
        # the level's collision was compiled against, which is the only way a placed prop can be
        # solid from the file.
        #
        # Then the one NEAREST WHERE THE PROP IS GOING. Collision is baked against a prop's authored
        # position: moving the entity carries its mesh but leaves its registration behind, so the
        # further a host is dragged the more likely it is to end up visible and not solid. Four props
        # taken from hosts 1474, 2488, 2488 and 2682 units away gave exactly one solid prop -- the
        # nearest. Sorting by distance from the terrain's centre instead of from the drop point was
        # what made that a lottery.
        # a record to take over, an entry the static world can follow, switched on, then nearest
        out.sort(key=_host_rank)
        if out and _b is not None:
            # keep the survey itself, including the hosts this call filtered out as used
            _b.host_survey = (terrain_prim, [dict(h) for h in out])
        out = _spend(out, used)
        if out:
            return out
    except Exception:
        pass
    # Without the scene graph, fall back to the entities known to carry the base level's stone.
    out = []
    for p, i, pid in blocks:
        if pid != BASE_HOST_PRIM or i in used:
            continue
        q = [ins[k].op_data[0] for k in p]
        out.append({"pos_idx": p, "prim_idx": i, "prim": pid, "active": True, "empty": False,
                    "pos": [round(v, 2) for v in q],
                    "distance": round(max(abs(q[a] - terrain_pos[a]) for a in range(3)))})
    out.sort(key=lambda h: h["distance"])
    return out


def _bounding_blocks(ins):
    return LE._bounding_blocks(ins)


def _read_prp(zip_path):
    return LE._read_prp(zip_path)


# -- collision ------------------------------------------------------------------------------------
# A prop is solid because its prim header's word7 points at an octree record in the .oct, and that
# record's object entries point into a substrip array naming a DESCRIPTION chunk. Collision comes
# from that chain alone: it is separate from drawing, which is why adding draw passes never made
# anything solid, and why word7 = 0 leaves a prop you can walk through.
#
# Records cannot be added or resized -- the loader walks them with `ptr += size`, so any change to a
# record's length desynchronises every prop after it. What CAN be done is take over the record that
# already belongs to the prop we are replacing: same size, same place, repointed at our own
# collision mesh. That is exactly how the terrain was made solid.
#
# Layout (from Tools/build_prop_collision.py, confirmed by disassembly there):
#   record +0x00 u32 size      +0x08 float origin[3]  +0x14 float scale
#          +0x20 u32 objOffset +0x24 origin[3]        +0x30 scale
#          +0x34 nodes 6B each                        objects at +0x20+objOffset, 16B each
#   object { u32 ref, u16 quantisedAABB[6] }, ref -> substrip { u32 triangleStart, u32 descChunk }
#   quantisation: q = (v - origin) * scale + 32768
def _prim_headers_all(prm):
    toc, num = LE._prm_toc(prm)
    out = {}
    for cid in range(num):
        o = LE._chunk(prm, toc, cid, 64)
        if o is None:
            continue
        w = struct.unpack_from("<16I", prm, o)
        if w[0] == LE.PRIM_MAGIC:
            out[cid] = (o, w)
    return out


def _records_end(prm, oct_):
    """Base of the substrip array: past the last record, plus the 0xffffffff separator."""
    offs = sorted(w[7] - 5 for _o, w in _prim_headers_all(prm).values() if w[7])
    if not offs:
        return None
    last = offs[-1]
    end = last + struct.unpack_from("<I", oct_, last)[0]
    if struct.unpack_from("<I", oct_, end)[0] == 0xFFFFFFFF:
        end += 4
    return end


# A collision "strip" is 32 TRIANGLES. Read off the shipped data rather than assumed: the table's
# three meshes hold 14, 150 and 52 triangles and are split into 1, 5 and 2 strips, which only
# ceil(triangles / 32) produces. Measuring them in index-chunk BYTES instead wrote a 14-triangle hull
# as two strips whose second began at triangle 32 -- past the end of the mesh.
TRIS_PER_STRIP = 32


def _coll_mesh(prm, toc, coll_desc):
    """Resolve a description chunk down to its vertices and indices, the way drawing does."""
    do = LE._chunk(prm, toc, coll_desc, 64)
    dw = struct.unpack_from("<16I", prm, do)
    mo = LE._chunk(prm, toc, dw[10], 16)
    sid = struct.unpack_from("<I", prm, mo)[0]
    so = LE._chunk(prm, toc, sid, 16)
    vc, vch, _u, ich = struct.unpack_from("<4I", prm, so)
    vo, vsz = struct.unpack_from("<II", prm, toc + vch * 16)
    io_, _isz = struct.unpack_from("<II", prm, toc + ich * 16)
    return vo, _stride_of(vsz, vc), vc, io_, struct.unpack_from("<H", prm, io_ + 2)[0] // 3


def _strips(prm, toc, coll_descs):
    """Every 32-triangle strip of EVERY collision mesh: [{desc, start, verts}].

    A prop can carry more than one `_Glacier/Collision` pass, and most of the bigger ones do:
    Farm_House_01 has two -- 30 triangles for the shell and 52 for the stairs and porch. Using only
    the first one is what made a placed house solid everywhere except its steps.
    """
    out = []
    for desc in coll_descs:
        vo, stride, vc, io_, tris = _coll_mesh(prm, toc, desc)
        for st in range(0, max(tris, 1), TRIS_PER_STRIP):
            verts = []
            for t in range(st, min(st + TRIS_PER_STRIP, tris)):
                for k in range(3):
                    j = struct.unpack_from("<H", prm, io_ + 4 + (t * 3 + k) * 2)[0]
                    if j < vc:
                        verts.append(struct.unpack_from("<3f", prm, vo + j * stride))
            out.append({"desc": desc, "start": st, "verts": verts})
    return out


def _quantiser(strips):
    """(origin, scale, q) for a set of strips -- the record's own coordinate frame."""
    allv = [v for s in strips for v in s["verts"]]
    if not allv:
        raise ValueError("no vertices resolved from the collision mesh")
    xs = [v[0] for v in allv]
    ys = [v[1] for v in allv]
    zs = [v[2] for v in allv]
    org = ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0, (min(zs) + max(zs)) / 2.0)
    span = max(max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs), 1e-3)
    scale = 65536.0 / (span * 1.10)          # a loose box costs tests; a tight one clips

    def q(v, axis):
        return max(0, min(65535, int(round((v - org[axis]) * scale)) + 32768))

    return org, scale, q, allv


def _desc_list(coll_desc):
    return list(coll_desc) if isinstance(coll_desc, (list, tuple)) else [coll_desc]


def source_strips(src_zip, word7, id_map):
    """The shipped prop's own collision layout, read out whole.

    Our meshes ARE its meshes, with the same local coordinates, so the triangle ranges and the
    quantised boxes it ships with are already correct for us and are copied verbatim. Only the
    description ids change. Re-deriving them instead covered the collision hull alone, where the
    shipped prop puts strips on all three of its meshes.
    """
    src_prm, _m, _t = _level_blobs(src_zip)
    oct_ = _level_oct(src_zip)
    if not oct_ or not word7:
        return None
    base = _records_end(src_prm, oct_)
    off = word7 - 5
    size = struct.unpack_from("<I", oct_, off)[0]
    obj_base = off + 0x20 + struct.unpack_from("<I", oct_, off + 0x20)[0]
    n = (off + size - obj_base) // 16
    if base is None or n <= 0:
        return None
    plan = []
    for i in range(n):
        ref = struct.unpack_from("<I", oct_, obj_base + i * 16)[0]
        start, sdesc = struct.unpack_from("<II", oct_, base + ref)
        if sdesc not in id_map:
            return None                       # a strip on a mesh we did not copy: not reproducible
        plan.append({"aabb": bytes(oct_[obj_base + i * 16 + 4:obj_base + i * 16 + 16]),
                     "start": start, "desc": id_map[sdesc]})
    return plan


def own_collision(prm, oct_, our_prim, coll_desc, template, plan=None):
    """Give the prop a collision record OF ITS OWN -- appended, not borrowed from another prop.

    Taking over a donor's record was never necessary. Records cannot be RESIZED in place, because
    the loader walks them with `ptr += size`, but they can be ADDED: that same walk is bounded by
    the region rather than by a count, so a record inserted before the region's 0xffffffff sentinel
    gets walked like any other. Nothing already in the file has to move -- every existing word7
    points before the insertion point, and every substrip ref is an offset from the array's base,
    which shifts with it.

    `template` is the record belonging to the SHIPPED instance of this prop, copied byte for byte
    and then given our origin, scale, AABBs and strip references. Its node tree is kept verbatim: a
    minimal one-node record blocks the player at the sides but lets him sink through the top, so the
    tree's shape matters and is not worth re-deriving.
    """
    prm = bytearray(prm)
    oct_ = bytearray(oct_)
    toc, _num = LE._prm_toc(prm)
    base = _records_end(prm, oct_)
    if base is None:
        raise ValueError("this level has no collision records to append to")
    sentinel = base - 4

    strips = _strips(prm, toc, _desc_list(coll_desc))
    org, scale, q, allv = _quantiser(strips)

    rec = bytearray(template)
    size = struct.unpack_from("<I", rec, 0)[0]
    if size != len(rec) or size < 0x40:
        raise ValueError("the shipped record for this prop is not usable as a template")
    obj_base = 0x20 + struct.unpack_from("<I", rec, 0x20)[0]
    nobj = (size - obj_base) // 16
    if nobj <= 0:
        raise ValueError("the shipped record for this prop carries no collision objects")
    struct.pack_into("<4f", rec, 0x08, org[0], org[1], org[2], scale)
    struct.pack_into("<4f", rec, 0x24, org[0], org[1], org[2], scale)

    old_entries = (len(oct_) - base) // 8
    new_sub = bytearray()
    if plan and len(plan) == nobj:
        # The shipped layout, reproduced exactly: its origin and scale are already in the template,
        # so nothing here is re-derived.
        struct.pack_into("<4f", rec, 0x08, *struct.unpack_from("<4f", template, 0x08))
        struct.pack_into("<4f", rec, 0x24, *struct.unpack_from("<4f", template, 0x24))
        for i, e in enumerate(plan):
            struct.pack_into("<I", rec, obj_base + i * 16, (old_entries + i) * 8)
            rec[obj_base + i * 16 + 4:obj_base + i * 16 + 16] = e["aabb"]
            new_sub += struct.pack("<II", e["start"], e["desc"])
    else:
        for i in range(nobj):
            sp = strips[min(i, len(strips) - 1)]   # more slots than strips: repeat the last
            vv = sp["verts"] or allv
            vx = [v[0] for v in vv]
            vy = [v[1] for v in vv]
            vz = [v[2] for v in vv]
            struct.pack_into("<I6H", rec, obj_base + i * 16, (old_entries + i) * 8,
                             q(min(vx), 0), q(min(vy), 1), q(min(vz), 2),
                             q(max(vx), 0), q(max(vy), 1), q(max(vz), 2))
            # {triangleStart, descriptionChunk} -- the mesh THIS strip belongs to
            new_sub += struct.pack("<II", sp["start"], sp["desc"])

    out = bytes(oct_[:sentinel]) + bytes(rec) + bytes(oct_[sentinel:]) + bytes(new_sub)
    po = LE._chunk(prm, toc, our_prim, 64)
    struct.pack_into("<I", prm, po + 7 * 4, sentinel + 5)   # word7 carries the +5 tag
    return bytes(prm), out


def take_over_collision(prm, oct_, our_prim, coll_desc, donor_word7):
    """Rewrite a record that ALREADY EXISTS for our collision mesh, instead of adding one.

    This is how the terrain became solid, so it is the only collision path proven in this game. It
    costs a donor and it is limited to that record's object slots, because records cannot be resized
    -- the loader walks them with `ptr += size`. Kept alongside own_collision so the two can be
    compared in one build: the appended record is verified on paper but not yet in game.
    """
    prm = bytearray(prm)
    oct_ = bytearray(oct_)
    toc, _num = LE._prm_toc(prm)
    base = _records_end(prm, oct_)
    off = donor_word7 - 5
    size = struct.unpack_from("<I", oct_, off)[0]
    obj_base = off + 0x20 + struct.unpack_from("<I", oct_, off + 0x20)[0]
    nobj = (off + size - obj_base) // 16
    if base is None or nobj <= 0:
        raise ValueError("that entity's record carries no collision objects")

    strips = _strips(prm, toc, _desc_list(coll_desc))
    org, scale, q, allv = _quantiser(strips)

    for at in (off + 8, off + 0x24):
        struct.pack_into("<4f", oct_, at, org[0], org[1], org[2], scale)
    # FLATTEN the node tree onto the root. Leaving the donor's tree in place left its child nodes
    # pointing at the slots we did not rewrite -- strips that still name the donor's own collision
    # meshes, now measured against OUR quantisation origin, so the engine was testing nonsense
    # boxes alongside our hull. A root that claims our strips and has no children is exactly the
    # shape the terrain's own record has, and it is the only geometry we want queried.
    struct.pack_into("<3H", oct_, off + 0x34,
                     ((min(nobj, len(strips)) << 3) | 0x8000), 0, 0)
    for i in range(min(nobj, len(strips))):
        ref = struct.unpack_from("<I", oct_, obj_base + i * 16)[0]
        sp = strips[i]
        vv = sp["verts"] or allv
        vx = [v[0] for v in vv]
        vy = [v[1] for v in vv]
        vz = [v[2] for v in vv]
        struct.pack_into("<I6H", oct_, obj_base + i * 16, ref,
                         q(min(vx), 0), q(min(vy), 1), q(min(vz), 2),
                         q(max(vx), 0), q(max(vy), 1), q(max(vz), 2))
        struct.pack_into("<II", oct_, base + ref, sp["start"], sp["desc"])

    po = LE._chunk(prm, toc, our_prim, 64)
    struct.pack_into("<I", prm, po + 7 * 4, donor_word7)
    return bytes(prm), bytes(oct_)


def set_desc_flags(prm, desc, bits):
    """OR extra bits into a description chunk's word5 -- the collision-type mask."""
    prm = bytearray(prm)
    toc, _num = LE._prm_toc(prm)
    o = LE._chunk(prm, toc, desc, 64)
    if o is not None:
        at = o + 5 * 4
        struct.pack_into("<I", prm, at, struct.unpack_from("<I", prm, at)[0] | bits)
    return bytes(prm)


def level_record(oct_, prm, prim):
    """The octree record a prim in THIS level uses, lifted whole."""
    toc, _num = LE._prm_toc(prm)
    o = LE._chunk(prm, toc, prim, 64)
    if o is None:
        return None
    w7 = struct.unpack_from("<16I", prm, o)[7]
    if not w7:
        return None
    off = w7 - 5
    if off < 0 or off + 4 > len(oct_):
        return None
    size = struct.unpack_from("<I", oct_, off)[0]
    if size < 0x40 or off + size > len(oct_):
        return None
    return bytes(oct_[off:off + size])


def source_record(zip_path, word7):
    """The octree record a shipped prop uses, lifted whole from the level it lives in."""
    oct_ = _level_oct(zip_path)
    if not oct_ or not word7:
        return None
    off = word7 - 5
    if off < 0 or off + 4 > len(oct_):
        return None
    size = struct.unpack_from("<I", oct_, off)[0]
    if size < 0x40 or off + size > len(oct_):
        return None
    return oct_[off:off + size]


def source_pose(zip_path, prim):
    """How a shipped instance of this prop is actually turned, straight out of its own level."""
    try:
        _e, _r, ins = LE.read_prp_source(zip_path)
        mats = LE._bounding_matrices(ins)
        for _pos, pidx, pid in LE._bounding_blocks(ins):
            if pid == prim and mats.get(pidx):
                return pose_of([float(ins[k].op_data[0]) for k in mats[pidx]])
    except Exception:
        pass
    return None


def _level_oct(zip_path):
    zf = zipfile.ZipFile(zip_path)
    try:
        for n in zf.namelist():
            if n.lower().endswith(".oct"):
                return zf.read(n)
    finally:
        zf.close()
    return None


POSE_ORDER = "math"      # what `basis`/`world_basis` in an asset.json are in, once upgraded


def _upgrade_pose(f, rec):
    """Bring a record written before the stored order was understood up to date.

    `basis` is one instance's own matrix, so transposing it IS the conversion -- no level has to be
    reopened. `world_basis` is a product, and the old code multiplied the chain the wrong way round
    as well, so a transpose would not fix it: it is dropped and recomputed from the level the asset
    was found in, which asset_world_basis already knows how to do.
    """
    if rec.get("pose_order") == POSE_ORDER or not (rec.get("basis") or rec.get("world_basis")):
        return rec
    if rec.get("basis"):
        rec["basis"] = [round(v, 6) for v in pose_of(rec["basis"])]
    rec.pop("world_basis", None)
    rec["pose_order"] = POSE_ORDER
    try:
        with open(f, "w", encoding="utf-8") as fh:
            json.dump(rec, fh, indent=1)
    except Exception:
        pass
    return rec


def asset_basis(assets_dir, asset_id, level_zips):
    """The shipped facing of an asset, filled in for anything imported before it was recorded."""
    f = os.path.join(assets_dir, "entities", asset_id, "asset.json")
    with open(f, encoding="utf-8") as fh:
        rec = json.load(fh)
    rec = _upgrade_pose(f, rec)
    if rec.get("basis"):
        return rec["basis"]
    by_stem = {os.path.splitext(os.path.basename(z))[0].lower(): z for z in (level_zips or [])}
    for where in (rec.get("found_in") or []):
        cand = by_stem.get(str(where.get("level", "")).lower())
        if not cand:
            continue
        b = source_pose(cand, where["prim"])
        if b:
            rec["basis"] = [round(v, 6) for v in b]
            rec["pose_order"] = POSE_ORDER
            with open(f, "w", encoding="utf-8") as fh:
                json.dump(rec, fh, indent=1)
            return rec["basis"]
    return None


# Every container in every level carries [0,0,1, 0,1,0, 1,0,0], in the base level and in C01 alike:
# this format's NEUTRAL orientation. Every shipped entity matrix has determinant -1 (8454 of 8455 in
# C01, ~73% exactly the neutral value), because what is stored is a rotation composed with a fixed
# basis change. So the engine really does draw the mesh through a det -1 transform, and anything that
# reads these matrices has to do the same rather than "fixing" the handedness -- undoing it put the
# editor's prop a quarter turn from where the game puts it.
NEUTRAL = [0.0, 0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 0.0]


def apply_matrix(m, v):
    """The world direction of a local point: exactly what the engine does with the stored matrix."""
    if not m or len(m) != 9:
        return list(v)
    x, y, z = v
    return [m[0] * x + m[1] * y + m[2] * z,
            m[3] * x + m[4] * y + m[5] * z,
            m[6] * x + m[7] * y + m[8] * z]


def asset_world_basis(assets_dir, asset_id, level_zips):
    """The asset's WORLD orientation where it ships -- its own matrix with its ancestors' folded in.

    This is what the editor draws with and measures its box against, because it is what the game
    shows. The entity's own matrix alone is a different thing entirely: it is that world orientation
    with the chain divided back out.
    """
    f = os.path.join(assets_dir, "entities", asset_id, "asset.json")
    with open(f, encoding="utf-8") as fh:
        rec = json.load(fh)
    rec = _upgrade_pose(f, rec)
    if rec.get("world_basis"):
        return rec["world_basis"]
    by_stem = {os.path.splitext(os.path.basename(z))[0].lower(): z for z in (level_zips or [])}
    for where in (rec.get("found_in") or []):
        cand = by_stem.get(str(where.get("level", "")).lower())
        if not cand:
            continue
        w = source_world_pose(cand, where["prim"])
        if w:
            rec["world_basis"] = [round(v, 6) for v in w]
            rec["pose_order"] = POSE_ORDER
            with open(f, "w", encoding="utf-8") as fh:
                json.dump(rec, fh, indent=1)
            return rec["world_basis"]
    return asset_basis(assets_dir, asset_id, level_zips)


def oriented_bbox(bb, m):
    """The world-axis bounds of a local box once the prop's matrix has turned it.

    A turned table has its length along a different axis, so the box the editor picks with and draws
    has to be turned too -- otherwise selection and the game disagree.
    """
    if not m or len(m) != 9:
        return list(bb)
    lo = [1e30] * 3
    hi = [-1e30] * 3
    for cx in (bb[0], bb[3]):
        for cy in (bb[1], bb[4]):
            for cz in (bb[2], bb[5]):
                w = apply_matrix(m, (cx, cy, cz))
                for r in range(3):
                    lo[r] = min(lo[r], w[r])
                    hi[r] = max(hi[r], w[r])
    return lo + hi


# THE STORED MATRIX IS COLUMN-MAJOR. The engine's world vector is S^T . v, not S . v, where S is
# the nine floats as they sit in the PRP. Measured, not assumed: across all 22 levels, of the props
# placed more than once at genuinely different angles, 36 have ONE consistent local "up" only when
# the array is read column-major and NOT ONE only when it is read row-major. A model cannot have two
# ups, so that settles it. C01's bonsai (prim 4395) is one of the 36 -- read row-major its canopy
# points at the floor, which is exactly how the editor drew it.
#
# Everything in here does its arithmetic in the ordinary row-major sense, so a stored matrix is
# transposed on the way IN and on the way OUT. Reading and writing the same matrix is therefore
# unchanged (two transposes), which is why placing a prop at yaw 0 still writes back exactly what
# the level shipped.
def pose_of(stored):
    """A stored PRP matrix as a matrix our maths can use (world = M . v)."""
    return mat_transpose(stored) if stored and len(stored) == 9 else stored


def stored_of(pose):
    """Back the other way, for writing into a level."""
    return mat_transpose(pose) if pose and len(pose) == 9 else pose


def mat_mul(a, b):
    return [sum(a[r * 3 + k] * b[k * 3 + c] for k in range(3)) for r in range(3) for c in range(3)]


def mat_transpose(m):
    return [m[0], m[3], m[6], m[1], m[4], m[7], m[2], m[5], m[8]]


def ancestor_matrix(ins, objs, prim_idx):
    """The product of an entity's ANCESTORS' matrices, root first.

    The engine composes the whole chain, and every stored matrix has determinant -1, so the -1s
    cancel in pairs going up: C01's crate stack sits under three neutral matrices and its own, and
    the four multiply out to the identity -- the prop is drawn unrotated in world space. Reading only
    the entity's own matrix is what made the editor show a table swapped end for end against the
    game, and it is why a det -1 matrix looked like a mirror that needed correcting.
    """
    import scene_graph as SG
    mats = LE._bounding_matrices(ins)
    by = {o[0]: o for o in objs}
    rec = SG.owner_object(objs, prim_idx)
    chain = []
    rec = by.get(rec[4]) if rec is not None and rec[4] >= 0 else None
    while rec is not None:
        for pidx, row in mats.items():
            if rec[1] <= pidx < rec[2] and SG.owner_object(objs, pidx)[0] == rec[0]:
                chain.append(pose_of([ins[k].op_data[0] for k in row]))
                break
        rec = by.get(rec[4]) if rec[4] >= 0 else None
    # THE CHAIN COMPOSES CHILD FIRST: world = M_own . M_parent . M_grandparent, which is the
    # row-vector form that goes with column-major storage. Measured on C01's two bonsai trees,
    # whose canopy (known from their own passes: pot, then bark, then leaves) comes out pointing
    # +Y under own . anc and sideways under anc . own, at both instances. `chain` is already in
    # child-first order from walking up, so the product grows to the right.
    out = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
    for m in chain:
        out = mat_mul(out, m)
    return out


def world_poses(ins, objs):
    """{prim id: world orientation} for a whole level, in ONE pass.

    ancestor_matrix answers for a single prop and costs about 0.16 s doing it -- it scans every
    object to find the owner and every matrix to find each ancestor's. Asking it for all 8455
    blocks of C01 would take twenty minutes, which is what made the catalogue build sit there.
    This indexes the owners once, remembers each object's accumulated chain, and does the same job
    for a level in about a second.
    """
    import bisect
    import scene_graph as SG
    mats = LE._bounding_matrices(ins)
    starts = sorted(((o[1], n) for n, o in enumerate(objs)))
    skeys = [k for k, _n in starts]

    def owner(i):
        k = bisect.bisect_right(skeys, i) - 1
        while k >= 0:
            o = objs[starts[k][1]]
            if o[1] <= i < o[2]:
                return o
            k -= 1
        return None

    ident = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
    own_of = {}
    owner_of = {}
    for pidx, row in mats.items():
        o = owner(pidx)
        owner_of[pidx] = o
        if o is not None and o[0] not in own_of:
            own_of[o[0]] = pose_of([float(ins[k].op_data[0]) for k in row])

    by = {o[0]: o for o in objs}
    memo = {}

    def chain(oid):
        """This object's own matrix with its ancestors' folded in, child first."""
        seen = []
        cur = oid
        while cur is not None and cur >= 0 and cur not in memo:
            seen.append(cur)
            o = by.get(cur)
            cur = o[4] if o is not None and o[4] >= 0 else None
        acc = memo.get(cur, ident) if cur is not None and cur >= 0 else ident
        for oid2 in reversed(seen):
            acc = memo[oid2] = mat_mul(own_of.get(oid2, ident), acc)
        return memo.get(oid, ident) if oid is not None and oid >= 0 else ident

    out = {}
    for _pos, pidx, pid in LE._bounding_blocks(ins):
        if pid in out or pidx not in mats:
            continue
        o = owner_of.get(pidx)
        anc = chain(o[4]) if o is not None and o[4] >= 0 else ident
        out[pid] = mat_mul(pose_of([float(ins[k].op_data[0]) for k in mats[pidx]]), anc)
    return out


def source_world_pose(zip_path, prim):
    """How a shipped instance of this prop is turned IN WORLD SPACE, chain included."""
    try:
        _e, _r, ins = LE.read_prp_source(zip_path)
        import scene_graph as SG
        objs = SG.walk(ins)
        for p, i, pid in LE._bounding_blocks(ins):
            if pid == prim:
                own = source_pose(zip_path, prim)
                if own:
                    return mat_mul(own, ancestor_matrix(ins, objs, i))
                break
    except Exception:
        pass
    return None


def compose_yaw(basis, deg):
    """Turn an authored orientation by `deg` about Y, keeping the facing it shipped with.

    yaw_matrix(a) is Ry(-a) . diag(1, 1, -1), so pre-multiplying an authored matrix by Ry(-deg) adds
    deg to whatever that instance was already turned to. Building the matrix from scratch instead
    threw the shipped facing away -- which is why a placed table stood the right way up and lay flat,
    but pointed somewhere other than the one beside it.
    """
    import math
    if not basis or len(basis) != 9:
        return yaw_matrix(deg)
    a = math.radians(float(deg or 0))
    c, s = math.cos(a), math.sin(a)
    ry = [c, 0.0, -s, 0.0, 1.0, 0.0, s, 0.0, c]              # Ry(-deg)
    return [sum(ry[r * 3 + k] * basis[k * 3 + col] for k in range(3))
            for r in range(3) for col in range(3)]


def yaw_matrix(deg):
    """The engine's rotation basis, read back off an authored matrix rather than assumed:
    [c, 0, s, 0, 1, 0, s, 0, -c]. It has determinant -1 -- a left-handed basis -- so the textbook
    Y-rotation does not fit, in either row or column order."""
    import math
    a = math.radians(float(deg or 0))
    c, s = math.cos(a), math.sin(a)
    return [c, 0.0, s, 0.0, 1.0, 0.0, s, 0.0, -c]


# -- creating a host entity -----------------------------------------------------------------------
# Placing a prop used to mean taking over an entity that was already in the level, because entities
# are paired with GMS declarations BY ORDER and nothing in either file names the other. With that
# order known, one can be added: a copy of an existing static entity goes in as the last child of the
# terrain's group, and a matching declaration goes into the GMS at the same ordinal.
#
# Everything already in the file keeps its number -- the copy is appended after the group's existing
# children, so only objects after that group shift, and they shift by exactly one on both sides.
def create_host(zip_path, terrain_prim, pos, name="EditorProp", at_end=True):
    """Add a static entity to the terrain's group. -> {prim_idx, pos_idx, entry, object}.

    The entity carries no mesh and stands where it is told; `place_asset` then points it at a prop
    exactly as it would an entity that shipped with the level.
    """
    import tempfile
    import scene_graph as SG
    from PRP import PRPWriter

    entry_name, reader, ins = _read_prp(zip_path)
    objs = SG.walk(ins)
    blocks = _bounding_blocks(ins)
    terr_i = next((i for _p, i, pid in blocks if pid == terrain_prim), None)
    trec = SG.owner_object(objs, terr_i) if terr_i is not None else None
    if trec is None:
        raise ValueError("this scene has no terrain to attach a new entity to")
    # The entity joins the TERRAIN'S OWN GROUP: a group is culled as a unit, so one parented
    # elsewhere would never be drawn. Renumbering the objects after it is safe now that both
    # hierarchies are derived rather than patched -- the GMS's depth bits are recomputed for every
    # entry from the PRP tree, so the two cannot drift apart.
    group = next(o for o in objs if o[0] == trec[4])

    # A template from the same group and the same GMS type, whose unk4 is 0: that field is not
    # understood, and 0 is what most entities carry, so a copy of one cannot duplicate a meaningful
    # per-entity value.
    gms_raw = _level_gms(zip_path)
    gms_body, slack = SG.gms_decompress(gms_raw)
    want_type = SG.read_field(gms_body, trec[0] - 1, SG.TYPE_OFF)
    tmpl = None
    for p, i, pid in blocks:
        rec = SG.owner_object(objs, i)
        if rec is None or rec[4] != group[0] or rec[0] == trec[0]:
            continue                                  # a sibling of where the new one will sit
        e = rec[0] - 1
        if SG.read_field(gms_body, e, SG.TYPE_OFF) != want_type:
            continue
        if SG.gms_entry(gms_body, e)[1] != 0:
            continue
        tmpl = (rec, p, i)
        break
    if tmpl is None:
        raise ValueError("no entity in the terrain's group is usable as a template")
    trec2, tmpl_pos, tmpl_prim = tmpl

    new_ins, ordinal = SG.prp_insert_child(ins, objs, group, trec2)
    at = group[2]                                    # where the copy was spliced in
    prim_idx = at + (tmpl_prim - trec2[1])
    pos_idx = [at + (k - trec2[1]) for k in tmpl_pos]
    new_ins[prim_idx].op_data = 0                    # no mesh until a prop is placed on it
    for n in range(3):
        new_ins[pos_idx[n]].op_data = (float(pos[n]),)

    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    gms_name = next(n for n in blobs if n.lower().endswith(".gms"))
    buf_name = next(n for n in blobs if n.lower().endswith(".buf"))
    # the walk of the level as it will BE, so the hierarchy bits are derived from the real tree
    new_objs = SG.walk(new_ins)
    # The terrain's own entity is the reference for what a drawing entity of this type looks like:
    # its declaration is copied wholesale, so every flag that matters for rendering comes across.
    gms_body, newbuf = SG.gms_insert_entity(gms_body, blobs[buf_name], ordinal - 1, trec2[0] - 1,
                                            name, new_objs, primitive=0, active=True,
                                            decl_entry=trec[0] - 1)
    # Count the new entity into its group's census. Every entity is counted once there, and the
    # totals are what the engine allocates from -- adding one without this is a crash on load.
    gms_body = SG.cluster_bump(gms_body, group[0],
                               SG.read_field(gms_body, trec2[0] - 1, SG.TYPE_OFF),
                               SG.read_field(gms_body, trec2[0] - 1, SG.BLOCK_FIELD))
    blobs[gms_name] = SG.gms_compress(gms_body, slack)
    blobs[buf_name] = newbuf
    out_prp = os.path.join(tempfile.gettempdir(), "_host_%s.prp" % os.path.basename(zip_path))
    PRPWriter(out_prp).write(reader.flags, reader.definitions, new_ins, reader.is_raw)
    with open(out_prp, "rb") as f:
        blobs[entry_name] = f.read()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z2:
        for nm, _ in items:
            z2.writestr(nm, blobs[nm])
    return {"prim_idx": prim_idx, "pos_idx": pos_idx, "entry": ordinal - 1, "object": ordinal,
            "pos": [round(float(v), 2) for v in pos], "prim": 0,
            "active": True, "empty": True, "distance": 0, "created": True}
