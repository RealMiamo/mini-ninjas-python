"""Water on the terrain: a surface you can see and a volume you can swim in.

The game's water is two things. A ZWaterBox (GMS type 0x2000D2, a ZBoxPrimitive with a scale) is
the SWIM VOLUME: where the player is inside one he is in water, wakes and splashes included. The
box registers itself with the water manager when the level loads, whether or not its entity is
switched on -- which is why an emptied level still had invisible water where its ponds used to be.
The SURFACE is an ordinary static mesh wearing one of the level's water materials (a see-through
scrolling shader, not a ground texture), so it is placed like any prop: a quad appended to the
.prm and handed to a free entity in the terrain's group.

A water record is {id, name, points: [[x, z]...], y, depth, material}: a polygon in world x/z laid
down point by point like a path, its surface at world height y, the swim volume (a box, so the
polygon's bounding box) reaching `depth` below it.
"""
import struct

import level_editor as LE

WATER_BOX_TYPE = 0x2000D2
INSIDE_BOUND_TYPE = 0x20001C                   # a room's "you are inside" volume
DEFAULT_DEPTH = 300.0
TILE = 800.0                                   # world units per texture repeat on the surface


def water_materials(zip_path):
    """The level's water surface materials: [{index, name}] (river/lake/pond looks)."""
    import asset_library as AL
    _prm, mat, _tex = AL._level_blobs(zip_path)
    out = []
    seen = set()
    for i in range(0, 4096):
        try:
            nm = AL._mat_name(mat, i)
        except Exception:
            break
        if not nm:
            continue
        short = nm.split("/")[-1]
        if ("/Water/" not in nm or not nm.startswith("Locations/") or "WaterLine" in short
                or "Foam" in short or "Fall" in short or "Alpha" in short):
            continue
        if short in seen:
            continue
        seen.add(short)
        out.append({"index": i, "name": short, "full": nm})
    return out


WATER_COLI_MATERIAL = "_Glacier/WorldColi/WC_040_Water"
WATER_COLI_FLAGS = 0x56                        # the word5 every shipped ColiObj_Water* carries


def _water_coli_material(mat):
    """The level's own water-collision material index, or None.

    A shipped lake is four things, and this is the one that makes water WATER: the visible surface
    (`Locations/C02/Water/...`, word5 0x102, not solid), a COLLISION surface wearing
    `_Glacier/WorldColi/WC_040_Water` with word5 0x56, the lake bed (same material, 0x172) and the
    ZWaterBox. Without the collision surface you simply fall through the water to whatever is
    underneath -- which is exactly what a pool built here used to do, and why the camera can go
    under our water while it cannot in the game's own levels.
    """
    import asset_library as AL
    for name in (WATER_COLI_MATERIAL, "_Glacier/Collision"):
        idx = AL.material_by_name(mat, name)
        if idx is not None:
            return idx, name
    return None, None


def _template_vertex(prm, mat, material):
    """A vertex from a shipped mesh wearing this material (its layout is what the shader wants)."""
    import asset_library as AL
    toc, num = LE._prm_toc(prm)
    for pid in range(num):
        off = LE._chunk(prm, toc, pid, 64)
        if off is None or struct.unpack_from("<I", prm, off)[0] != LE.PRIM_MAGIC:
            continue
        for p in AL.prop_parts(prm, mat, pid):
            if p["material"] == material and p["stride"] == LE.TERRAIN_STRIDE and p["vcount"]:
                return p["verts"][:p["stride"]], p
    return None, None


def triangulate(points):
    """Ear clipping of a simple polygon [(x, z)...] -> [(a, b, c)] index triples."""
    n = len(points)
    if n < 3:
        return []
    area = sum(points[i][0] * points[(i + 1) % n][1] - points[(i + 1) % n][0] * points[i][1]
               for i in range(n))
    idx = list(range(n)) if area > 0 else list(range(n))[::-1]

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    def inside(p, a, b, c):
        return (cross(a, b, p) >= 0 and cross(b, c, p) >= 0 and cross(c, a, p) >= 0)
    out = []
    guard = 0
    while len(idx) > 3 and guard < 10000:
        guard += 1
        clipped = False
        for k in range(len(idx)):
            i0, i1, i2 = idx[k - 1], idx[k], idx[(k + 1) % len(idx)]
            a, b, c = points[i0], points[i1], points[i2]
            if cross(a, b, c) <= 0:
                continue
            if any(inside(points[j], a, b, c) for j in idx if j not in (i0, i1, i2)):
                continue
            out.append((i0, i1, i2))
            del idx[k]
            clipped = True
            break
        if not clipped:                            # degenerate: fan what is left
            for k in range(1, len(idx) - 1):
                out.append((idx[0], idx[k], idx[k + 1]))
            return out
    if len(idx) == 3:
        out.append((idx[0], idx[1], idx[2]))
    return out


def polygon_mesh(points, tmpl, y=0.0):
    """A water polygon (local x, z) -> (verts, idx, vcount); wound clockwise from above."""
    tris = triangulate(points)
    verts = bytearray()
    for (x, z) in points:
        verts += LE._terrain_vertex((x, y, z), (x / TILE, z / TILE), tmpl)
    idx = bytearray(struct.pack("<HH", 1, len(tris) * 3))
    for (a, b, c) in tris:
        # EMITTED AS CLIPPED. triangulate() only accepts an ear whose 2D cross in (x, z) is
        # positive, which is the same winding the terrain's top uses -- measured both ways round:
        # a square drawn clockwise and the same square drawn anticlockwise both come back positive.
        # Flipping it here (a, c, b) was what made a point-drawn pool face DOWNWARD, visible only
        # from underneath, while the rectangular water (surface_mesh, emitted unflipped) was fine.
        idx += struct.pack("<3H", a, b, c)
    while len(idx) % 16:
        idx += bytes([0])
    while len(verts) % 16:
        verts += bytes([0])
    return bytes(verts), bytes(idx), len(points)


def surface_mesh(w, d, tmpl, y=0.0, cell=500.0):
    """A subdivided quad, w x d, centred at the local origin at height y -> (verts, idx, vcount)."""
    nx = max(1, int(round(w / cell)))
    nz = max(1, int(round(d / cell)))
    verts = bytearray()
    for iz in range(nz + 1):
        for ix in range(nx + 1):
            x = -w / 2.0 + w * ix / nx
            z = -d / 2.0 + d * iz / nz
            verts += LE._terrain_vertex((x, y, z), (x / TILE, z / TILE), tmpl)
    tris = []
    side = nx + 1
    for iz in range(nz):
        for ix in range(nx):
            a = iz * side + ix
            b = a + 1
            c = a + side
            e = c + 1
            tris += [(a, b, c), (b, e, c)]        # clockwise from above, as the terrain's top
    idx = bytearray(struct.pack("<HH", 1, len(tris) * 3))
    for t in tris:
        idx += struct.pack("<3H", *t)
    while len(idx) % 16:
        idx += bytes([0])
    while len(verts) % 16:
        verts += bytes([0])
    return bytes(verts), bytes(idx), (nx + 1) * (nz + 1)


ROOM_TYPE = 0x100021                           # a room/zone container


def _room_of(ins, by, byi, rec):
    """The room container an object lives in, by entity index -- or None."""
    import scene_graph as SG
    r = rec
    while r is not None and r[4] >= 0 and r[4] in by:
        r = by[r[4]]
        e = byi.get(r[0] - 1)
        if e is None:
            return None
        if e["type"] == ROOM_TYPE:
            return e["i"]
    return None


def water_boxes(zip_path):
    """Every ZWaterBox entity: [{i, name, on, pos_idx, mat_idx, scale_idx, room}]."""
    import scene_graph as SG
    from PRP import PRPOpCode as OP
    ents = LE.read_level(zip_path)
    byi = {x["i"]: x for x in ents}
    _e, _r, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    by = {o[0]: o for o in objs}
    out = []
    for e in ents:
        if e["type"] != WATER_BOX_TYPE:
            continue
        rec = by.get(e["i"] + 1)
        if rec is None:
            continue
        pe = SG.object_layout(ins, rec)[0]
        arrays, floats_after = [], []
        j = rec[1]
        seen_int = False
        while j < pe:
            op = ins[j]
            if op.op_code == OP.Array:
                n = op.op_data.get("length") if isinstance(op.op_data, dict) else 0
                arrays.append((j, n))
            elif op.op_code == OP.Int32:
                seen_int = True
            elif op.op_code == OP.Float32 and seen_int:
                floats_after.append(j)
            j += 1
        pos = next((a for a, n in arrays if n == 3), None)
        rot = next((a for a, n in arrays if n == 9), None)
        if pos is None or len(floats_after) < 3:
            continue
        out.append({"i": e["i"], "name": e["name"], "on": e["on"], "pos_idx": pos, "mat_idx": rot,
                    "scale_idx": floats_after[:3], "rec": rec,
                    # spacing, speed, damping, defaultHeight, timeStep -- the ZWaterBox sim floats
                    "float_idx": floats_after[3:8],
                    "room": _room_of(ins, by, byi, rec)})
    return out


def _world_origin(ins, objs, rec):
    """Sum of the ancestors' positions (what a child's position is relative to)."""
    import scene_graph as SG
    from PRP import PRPOpCode as OP
    by = {o[0]: o for o in objs}
    origin = [0.0, 0.0, 0.0]
    anc = by.get(rec[4]) if rec[4] >= 0 else None
    while anc is not None:
        pe = SG.object_layout(ins, anc)[0]
        j = anc[1]
        while j < pe:
            if ins[j].op_code == OP.Array:
                n = ins[j].op_data.get("length") if isinstance(ins[j].op_data, dict) else 0
                if n == 3:
                    origin = [origin[k] + ins[j + 1 + k].op_data[0] for k in range(3)]
                    break
            j += 1
        anc = by.get(anc[4]) if anc[4] >= 0 else None
    return origin


def neutralise_boxes(ins, objs, boxes):
    """Every water box shrunk to nothing and dropped far below the level: the volumes register
    whether switched on or not, and an emptied level was still wet where its ponds had been."""
    for b in boxes:
        for k in range(3):
            ins[b["scale_idx"][k]].op_data = (1.0,)
        origin = _world_origin(ins, objs, b["rec"])
        for k, v in enumerate((0.0, -200000.0, 0.0)):
            ins[b["pos_idx"] + 1 + k].op_data = (float(v - origin[k]),)


def install_water(zip_path, terrain, waters, terrain_prim=None):
    """Build every water record into the level. -> records with {box, host, prim} or {error}."""
    import os
    import tempfile
    import zipfile
    import scene_graph as SG
    import asset_library as AL
    from PRP import PRPWriter
    entry, reader, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    gms_body, slack = SG.gms_decompress(AL._level_gms(zip_path))
    boxes = water_boxes(zip_path)
    # NOTE: a water box has no entry in the level's bound trees -- checked against all six of C02's
    # boxes once their positions were read ABSOLUTELY. An earlier version matched them by their
    # composed position, "found" an entry and moved it; what it was actually moving was some
    # neighbouring geom's collision volume. Boxes need no tree work at all.
    neutralise_boxes(ins, objs, boxes)
    # The emptied level keeps its rooms' inside-check volumes switched on. Walk the camera into
    # one and the engine decides you are in that (empty) room and draws it instead of the ground
    # you are standing on. None of them belong to a custom level.
    bounds_off = 0
    for e in LE.read_level(zip_path):
        if e["type"] == INSIDE_BOUND_TYPE and e["on"]:
            SG.set_active(gms_body, e["i"], False)
            bounds_off += 1
    # THE BOX MUST BE IN THE PLAYER'S ROOM. A water box notices who is in it from its own frame
    # update, and the collision queries behind that are per ROOM -- so a box in a room the player
    # is never in reports nobody, and the water is something you can see and cannot swim in. The
    # terrain (and every prop host, and so the player) lives in one room; C02 has six boxes and
    # only ONE of them is in that room, while the old "lowest index" pick took one two rooms away.
    tprim = terrain_prim or (terrain or {}).get("prim")
    terrain_room = None
    try:
        _ti = next((i for _p, i, pid in LE._bounding_blocks(ins) if pid == tprim), None)
        if _ti is not None:
            _ents = LE.read_level(zip_path)
            terrain_room = _room_of(ins, {o[0]: o for o in objs}, {x["i"]: x for x in _ents},
                                    SG.owner_object(objs, _ti))
    except Exception:
        terrain_room = None
    boxes.sort(key=lambda b: (b.get("room") != terrain_room, b["on"], b["i"]))
    out = []
    water_oct = None                           # the bound trees, once a surface has touched them
    prm, mat, tex = AL._level_blobs(zip_path)
    mats = {m["name"]: m for m in water_materials(zip_path)}
    tpos = [float(v) for v in ((terrain or {}).get("pos") or [0, 0, 0])]
    hosts = AL.free_hosts(zip_path, tprim, tpos) if tprim else []
    # The surface needs a host whose prim has a collision RECORD, because the water's collision
    # pass has to go somewhere the engine already queries -- the same rule placed props follow.
    hosts = [h for h in hosts if h.get("takeover")] or hosts
    used_hosts = 0
    for n, wr in enumerate(waters or []):
        row = dict(wr)
        try:
            pts = [(float(p[0]), float(p[1])) for p in (wr.get("points") or [])]
            if len(pts) < 3:
                raise ValueError("needs at least three points")
            xs, zs = [p[0] for p in pts], [p[1] for p in pts]
            x, z = (min(xs) + max(xs)) / 2.0, (min(zs) + max(zs)) / 2.0
            w, d = max(xs) - min(xs), max(zs) - min(zs)
            if w < 50 or d < 50:
                raise ValueError("too small")
            y = float(wr.get("y") or 0)
            depth = max(50.0, float(wr.get("depth") or DEFAULT_DEPTH))
            # the swim volume
            if n < len(boxes):
                b = boxes[n]
                # ZBoxPrimitive's scale is HALF extents (C02's river box: 1800 x 5000 for a
                # 3750 x 10550 collision mesh), and the box's top is the water line: the river's
                # box sits 300 below a surface at 505 with a half-height of 300.
                centre = (x, y - depth / 2.0, z)
                # ABSOLUTE. The engine does NOT add a parent's translation to a stored position:
                # `world find zwaterbox` in the running game reports every box at exactly the raw
                # value in the file, and C02's own box read that way puts its top at +0.6 against
                # its lake surface at -1. Subtracting the ancestor origin (which this did) offset
                # the box by that origin -- 393 units UP for C02's first box -- so you walked into
                # the pool and swam in mid-air.
                for k in range(3):
                    ins[b["pos_idx"] + 1 + k].op_data = (float(centre[k]),)
                for k, v in enumerate((w / 2.0, depth / 2.0, d / 2.0)):
                    ins[b["scale_idx"][k]].op_data = (float(v),)
                # m_fDefaultHeight -- the WATER SURFACE HEIGHT (ZWaterBox+0x224, the 4th of the
                # five sim floats). Every shipped box carries 0.0, which is not "unset": C02's
                # water really does sit at y ~ 0 (its lake surface is -1, its river +1). Positions
                # here are absolute, so leaving it at 0 told the engine our pool's surface was at
                # y=0 -- hundreds of units below the pool -- and nothing ever swam in it.
                _f = b.get("float_idx") or []
                if len(_f) > 3:
                    ins[_f[3]].op_data = (float(y),)
                if b["mat_idx"] is not None:
                    for k, v in enumerate((1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)):
                        ins[b["mat_idx"] + 1 + k].op_data = (float(v),)
                SG.set_active(gms_body, b["i"], True)
                # AND THE CONTAINERS ABOVE IT. A swim box is an entity like any other: C02 keeps
                # its boxes inside room containers, the emptying pass switches those off, and a box
                # in an off room is culled with it -- the water draws, and nothing swims in it.
                _brec = SG.owner_object(objs, b["pos_idx"])
                if _brec is not None:
                    SG.activate_chain(gms_body, {o[0]: o for o in objs}, _brec)
                row["box"] = b["i"]
            else:
                row["box"] = None
                row["note"] = "no water box left to swim in"
            # the surface
            m = mats.get(wr.get("material")) or (list(mats.values())[0] if mats else None)
            if m is None:
                raise ValueError("this level has no water material")
            tmpl, src_part = _template_vertex(prm, mat, m["index"])
            if tmpl is None:
                raise ValueError("no mesh wears %s" % m["name"])
            if used_hosts >= len(hosts):
                raise ValueError("no free entity in the terrain's group for the surface")
            host = hosts[used_hosts]
            used_hosts += 1
            verts, idx, vcount = polygon_mesh([(px - x, pz - z) for (px, pz) in pts], tmpl, 0.0)
            part = {"verts": verts, "idx": idx, "vcount": vcount, "stride": LE.TERRAIN_STRIDE,
                    "words": list(src_part["words"]), "sidecar": (vcount, 0, vcount, 0),
                    "material": m["index"], "name": m["full"], "txid": src_part.get("txid"),
                    "collision": False, "desc": src_part.get("desc")}
            parts = [part]
            coli_idx, coli_name = _water_coli_material(mat)
            if coli_idx is not None:
                # the same polygon again, as WATER COLLISION -- what you swim on
                ctmpl, csrc = _template_vertex(prm, mat, coli_idx)
                cv, ci, cvc = polygon_mesh([(px - x, pz - z) for (px, pz) in pts],
                                           ctmpl or tmpl, 0.0)
                parts.append({"verts": cv, "idx": ci, "vcount": cvc,
                              "stride": LE.TERRAIN_STRIDE,
                              "words": list((csrc or src_part)["words"]),
                              "sidecar": (cvc, 0, cvc, 0), "material": coli_idx,
                              "name": coli_name, "txid": (csrc or src_part).get("txid"),
                              "collision": True, "desc": (csrc or src_part).get("desc")})
            prm, ids = AL.append_prop_chunks(prm, parts, lambda q: q["material"], None)
            # The collision pass carries the water type in its description word5, written exactly
            # as the shipped ColiObj_Water meshes carry it -- the engine reads the kind of surface
            # out of these bits, and a water surface flagged as ordinary collision is something you
            # stand on rather than swim in.
            coli_desc = None
            if len(parts) > 1:
                coli_desc = ids["descs"][1]
                _po = LE._chunk(prm, LE._prm_toc(prm)[0], coli_desc, 64)
                if _po is not None:
                    _buf = bytearray(prm)
                    struct.pack_into("<I", _buf, _po + 5 * 4, WATER_COLI_FLAGS)
                    prm = bytes(_buf)
            rec = SG.owner_object(objs, host["prim_idx"])
            # take over the host's own collision record for that pass, and move the host's entry in
            # the level's bound trees to where the water now is (place_asset does both for props)
            if coli_desc is not None and host.get("objects"):
                try:
                    import oct_trees as OT
                    _oct = bytearray(AL._level_oct(zip_path)) if water_oct is None else water_oct
                    _authored = OT.world_box(ins, host["pos_idx"], host["prim_idx"], prm,
                                             host["prim"], LE._bounding_matrices(ins))
                    _po2 = LE._chunk(prm, LE._prm_toc(prm)[0], host["prim"], 64)
                    _w7 = struct.unpack_from("<16I", prm, _po2)[7] if _po2 is not None else 0
                    if _w7:
                        # The host's prim is taken over, so it has to DRAW our water and nothing
                        # else: pass count, draw list and bounds, exactly as place_asset rewrites
                        # them. Without this the prim kept the mesh it shipped with -- the pool
                        # came out as a warehouse.
                        _buf2 = bytearray(prm)
                        struct.pack_into("<I", _buf2, _po2 + 5 * 4, len(ids["descs"]))
                        struct.pack_into("<I", _buf2, _po2 + 6 * 4, ids["list"])
                        struct.pack_into("<6f", _buf2, _po2 + 8 * 4, *ids["bbox"])
                        prm = bytes(_buf2)
                        prm, _oct2 = AL.take_over_collision(prm, bytes(_oct), host["prim"],
                                                            [coli_desc], _w7)
                        _oct = bytearray(_oct2)
                        ids = dict(ids, prim=host["prim"])
                    _groups = OT.walk(_oct, OT.first_record(prm))
                    _now = [x - w / 2.0, y - 10.0, z - d / 2.0, x + w / 2.0, y + 10.0, z + d / 2.0]
                    _oct, _moved = OT.relocate(_oct, _groups, _authored, _now)
                    water_oct = _oct
                    row["solid"] = True
                except Exception as _ce:
                    row["solid_error"] = str(_ce)
            ins[host["prim_idx"]].op_data = ids["prim"]
            for k, v in enumerate((x, y, z)):
                ins[host["pos_idx"][k]].op_data = (float(v),)      # absolute, as above
            mrow = LE._bounding_matrices(ins).get(host["prim_idx"])
            if mrow:
                anc = AL.ancestor_matrix(ins, objs, host["prim_idx"])
                for k, v in zip(mrow, AL.stored_of(AL.mat_transpose(anc))):
                    ins[k].op_data = (float(v),)
            if rec is not None:
                SG.set_active(gms_body, rec[0] - 1, True)
                SG.activate_chain(gms_body, {o[0]: o for o in objs}, rec)
                SG.write_field(gms_body, rec[0] - 1, SG.PRIMITIVE_OFF, ids["prim"])
            row.update({"host": host["prim_idx"], "prim": ids["prim"], "material": m["name"]})
            row.pop("error", None)
        except Exception as e:
            row["error"] = str(e)
        out.append(row)

    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    blobs[next(nm for nm in blobs if nm.lower().endswith(".prm"))] = prm
    blobs[next(nm for nm in blobs if nm.lower().endswith(".gms"))] = SG.gms_compress(gms_body, slack)
    _on = next((nm for nm in blobs if nm.lower().endswith(".oct")), None)
    if _on and water_oct is not None:
        blobs[_on] = bytes(water_oct)

    tmp = os.path.join(tempfile.gettempdir(), "_water_%s.prp" % os.path.basename(zip_path))
    PRPWriter(tmp).write(reader.flags, reader.definitions, ins, reader.is_raw)
    with open(tmp, "rb") as f:
        blobs[entry] = f.read()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as o:
        for name, _ in items:
            o.writestr(name, blobs[name])
    return {"waters": out, "bounds_off": bounds_off, "boxes": len(boxes)}

POOL_DEPTH = 300.0                             # how deep a pool digs itself when nothing is carved
POOL_BANK = 320.0                              # how far from the shore the full depth is reached
POOL_MIN = 80.0                                # less hollow than this counts as flat ground


def _seg_dist(px, pz, ax, az, bx, bz):
    vx, vz, wx, wz = bx - ax, bz - az, px - ax, pz - az
    L = vx * vx + vz * vz
    t = max(0.0, min(1.0, ((wx * vx + wz * vz) / L) if L > 0 else 0.0))
    dx, dz = px - (ax + vx * t), pz - (az + vz * t)
    return (dx * dx + dz * dz) ** 0.5


def _inside(px, pz, pts):
    inside = False
    n = len(pts)
    for i in range(n):
        ax, az = pts[i]
        bx, bz = pts[(i + 1) % n]
        if (az > pz) != (bz > pz) and px < ax + (pz - az) / (bz - az + 1e-12) * (bx - ax):
            inside = not inside
    return inside


def fit_pools(terrain):
    """Make every water patch a hollow filled to its rim, in the DOCUMENT, before the terrain is
    built. -> [{water, rim, floor, dug}] for the build log.

    A pool is a hollow filled to its rim. Water drawn on flat ground has no hollow, and the two
    ways of papering over that are both wrong: leave the line on the ground and you stand exactly
    on the swim boundary (Hiro bobs on the spot and anything that floats sits in the dirt), lift the
    line instead and the water hangs in mid-air. So the outline becomes the hollow -- dug here,
    where the heightfield still belongs to the document and the terrain mesh has not been built
    yet, which is also the only place it can be tested without the editor running.
    """
    hs = list(terrain.get("heights") or [])
    n = int(terrain.get("cells") or 0)
    waters = terrain.get("water") or []
    if not hs or n <= 0 or not waters:
        return []
    side = n + 1
    if len(hs) != side * side:
        return []
    pos = [float(v) for v in (terrain.get("pos") or [0, 0, 0])]
    w = float(terrain.get("w") or 0) or 1.0
    d = float(terrain.get("d") or 0) or 1.0
    x0, z0 = pos[0] - w / 2.0, pos[2] - d / 2.0

    def corner(ix, iz):
        return (x0 + w * (ix / float(n)), z0 + d * (iz / float(n)))

    def height_at(x, z):
        u = (x - x0) / w * n
        v = (z - z0) / d * n
        if not (0 <= u <= n and 0 <= v <= n):
            return None
        ix, iz = min(n - 1, int(u)), min(n - 1, int(v))
        tx, tz = u - ix, v - iz
        a, b = hs[iz * side + ix], hs[iz * side + ix + 1]
        c, e = hs[(iz + 1) * side + ix], hs[(iz + 1) * side + ix + 1]
        return (a + (b - a) * tx) + (((c + (e - c) * tx) - (a + (b - a) * tx)) * tz)

    notes = []
    for wr in waters:
        pts = [(float(p[0]), float(p[1])) for p in (wr.get("points") or [])]
        if len(pts) < 3:
            continue
        rim = max([h for h in (height_at(x, z) for (x, z) in pts) if h is not None] or [0.0])
        inside = [(ix, iz) for iz in range(side) for ix in range(side)
                  if _inside(corner(ix, iz)[0], corner(ix, iz)[1], pts)]
        floor = min([hs[iz * side + ix] for (ix, iz) in inside] or [rim])
        dug = 0.0
        if rim - floor < POOL_MIN and inside:
            for (ix, iz) in inside:
                px, pz = corner(ix, iz)
                dist = min(_seg_dist(px, pz, pts[i][0], pts[i][1],
                                     pts[(i + 1) % len(pts)][0], pts[(i + 1) % len(pts)][1])
                           for i in range(len(pts)))
                f = min(1.0, dist / POOL_BANK)
                fall = f * f * (3 - 2 * f)         # smoothstep: nothing at the shore
                want = rim - POOL_DEPTH * fall
                k = iz * side + ix
                if want < hs[k]:
                    hs[k] = want                   # only ever digs
                    dug = POOL_DEPTH
            floor = min(hs[iz * side + ix] for (ix, iz) in inside)
        wr["y"] = round(pos[1] + rim, 2)           # the surface sits at the rim
        wr["depth"] = max(float(wr.get("depth") or 0.0), round(rim - floor, 2) + 100.0)
        notes.append({"water": wr.get("id") or wr.get("name"), "rim": round(rim, 1),
                      "floor": round(floor, 1), "dug": round(dug, 1)})
    terrain["heights"] = [round(float(v), 2) for v in hs]
    return notes
