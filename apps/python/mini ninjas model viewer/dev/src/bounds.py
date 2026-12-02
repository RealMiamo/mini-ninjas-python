"""Where the level ends: the room trees that decide how far the world is drawn.

Glacier draws the world one ROOM at a time, and which rooms you are in is a lookup, not a guess:
every level ships two compiled octrees -- `.rmi`, the ROOM INSIDE tree (which rooms am I standing
in) and `.rmc`, the ROOM COLLISION tree -- and the engine asks them for the room list at the
player's position (ZCollisionBase::GetInsideRoomsLst -> ZOctreeCompiled::CheckPoint). Walk past the
last room volume and that list comes back with nothing but the backdrop, so the level -- the player
included -- stops being drawn.

That is the invisible wall in a custom level: the scene is a copy of C02, so its room volumes are
the ones C02's designers drew around their village, and a terrain bigger than that room reaches
past the edge of the world the engine believes in.

Format (ReHitman's ZOctreeCompiled / ZNodeCompiled / CObjectInfo, checked byte for byte against
C02's own trees):

    +0x00  u32   objectsOffset      where the CObjectInfo array starts
    +0x04  float origin[3]          quantisation: q = (v - origin) * scale + 0x8000
    +0x10  float scale
    +0x14  node[]                   6B {u16 info, u16 firstChild, u16 firstObject}
                                    info: bit15 = last of this sibling run, bits 3..14 = object
                                    count, bits 0..2 = octant; firstChild == 0 means no children
    +objectsOffset   CObjectInfo[]  16B {u32 volumeOffset, u16 min[3], u16 max[3]}, quantised box
    volumeOffset ->  volume         84B {u32 axisAligned, float matrix[9], float centre[3],
                                         float pivot[3], float half[3], u32 roomRef, u32 objectRef}

`volumeOffset` is a byte offset from the START of the file, and the volumes sit immediately after
the CObjectInfo array, which is how the two arrays' lengths are recovered -- neither is stored.

The tree written back here is deliberately flat: one root node listing every volume. The engine
then tests each volume's own box, which for the two dozen a level has costs nothing, and no point
can land in a node that was subdivided around geometry that is no longer there.
"""
import struct
import zipfile

HEADER = 20
NODE = 6
INFO = 16
VOLUME = 84


def _nodes(data, objoff):
    return [struct.unpack_from("<3H", data, HEADER + i * NODE)
            for i in range((objoff - HEADER) // NODE)]


def _object_count(data, objoff):
    """How many CObjectInfo entries there are: the highest index the tree walks, plus one."""
    nodes = _nodes(data, objoff)
    seen, top = set(), 0
    stack = [0]
    while stack:
        i = stack.pop()
        if i in seen or i >= len(nodes):
            continue
        seen.add(i)
        info, first_child, first_obj = nodes[i]
        top = max(top, first_obj + ((info >> 3) & 0xFFF))
        if first_child:
            j = first_child
            while j < len(nodes):
                stack.append(j)
                if nodes[j][0] & 0x8000:
                    break
                j += 1
    return top


def read(data):
    """A room tree -> {origin, scale, volumes: [{aligned, matrix, cen, half, pivot, room, obj}]}."""
    objoff, ox, oy, oz, scale = struct.unpack_from("<I3ff", data, 0)
    n = _object_count(data, objoff)
    vols = []
    for i in range(n):
        off = struct.unpack_from("<I", data, objoff + i * INFO)[0]
        if off + VOLUME > len(data):
            continue
        aligned = struct.unpack_from("<I", data, off)[0]
        room, obj = struct.unpack_from("<2I", data, off + 0x4C)
        vols.append({"aligned": aligned,
                     "matrix": list(struct.unpack_from("<9f", data, off + 0x04)),
                     "cen": list(struct.unpack_from("<3f", data, off + 0x28)),
                     "pivot": list(struct.unpack_from("<3f", data, off + 0x34)),
                     "half": list(struct.unpack_from("<3f", data, off + 0x40)),
                     "room": room, "obj": obj})
    return {"origin": [ox, oy, oz], "scale": scale, "volumes": vols}


def build(tree):
    """{origin, scale, volumes} -> tree bytes: one root node holding every volume."""
    origin, scale = tree["origin"], tree["scale"]
    vols = tree["volumes"]
    n = len(vols)
    objoff = HEADER + NODE
    while objoff % 4:
        objoff += 1
    out = bytearray(struct.pack("<I3ff", objoff, origin[0], origin[1], origin[2], scale))
    out += struct.pack("<3H", (min(n, 0xFFF) << 3) | 0x8000, 0, 0)   # a leaf, last of its run
    while len(out) < objoff:
        out += bytes([0])

    first = objoff + INFO * n

    def q(v, a):
        return max(0, min(0xFFFF, int(round((v - origin[a]) * scale)) + 0x8000))

    for i, v in enumerate(vols):
        lo = [q(v["cen"][a] - abs(v["half"][a]), a) for a in range(3)]
        hi = [q(v["cen"][a] + abs(v["half"][a]), a) for a in range(3)]
        out += struct.pack("<I6H", first + i * VOLUME, lo[0], lo[1], lo[2], hi[0], hi[1], hi[2])
    for v in vols:
        out += struct.pack("<I", v["aligned"])
        out += struct.pack("<9f", *v["matrix"])
        out += struct.pack("<3f", *v["cen"])
        out += struct.pack("<3f", *v["pivot"])
        out += struct.pack("<3f", *v["half"])
        out += struct.pack("<2I", v["room"], v["obj"])
    return bytes(out)


ROOM_TYPE = 0x100021


def _box(v):
    return ([v["cen"][a] - abs(v["half"][a]) for a in range(3)],
            [v["cen"][a] + abs(v["half"][a]) for a in range(3)])


def room_at(zip_path, point):
    """The room you stand in at `point`: the ref of the SMALLEST volume containing it.

    Asking the tree the same question the engine asks needs no pairing between the trees' room
    handles and the level's room entities -- nothing in the files pairs them, and guessing the
    order is wrong. The biggest volume is skipped: that is the backdrop, which covers the world.
    """
    zf = zipfile.ZipFile(zip_path)
    try:
        nm = next((n for n in zf.namelist() if n.lower().endswith(".rmi")), None)
        if not nm:
            return None
        vols = read(zf.read(nm))["volumes"]
    finally:
        zf.close()
    if not vols:
        return None

    def size(v):
        return abs(v["half"][0] * v["half"][1] * v["half"][2])
    inside = [v for v in vols if all(abs(point[a] - v["cen"][a]) <= abs(v["half"][a])
                                     for a in range(3))]
    if not inside:
        return None
    biggest = max(vols, key=size)
    inside = [v for v in inside if v is not biggest] or inside
    return min(inside, key=size)["room"]


def set_bounds(zip_path, terrain, terrain_prim=None, margin=4000.0, height=8000.0):
    """Grow the room the terrain sits in so the whole level is inside it.

    The room keeps every volume it shipped with and gains one around the terrain: adding is enough
    to be inside the room everywhere we build, and nothing that already worked changes.
    """
    pos = [float(v) for v in ((terrain or {}).get("pos") or [0, 0, 0])]
    ref = room_at(zip_path, pos)
    if ref is None:
        return {"ok": False, "error": "the terrain is not inside any of this scene's rooms"}
    w, d = float(terrain.get("w") or 0), float(terrain.get("d") or 0)
    heights = terrain.get("heights") or []
    top = max(heights) if heights else float(terrain.get("h") or 0)
    cen = [pos[0], pos[1] + (top + height) / 2.0, pos[2]]
    half = [w / 2.0 + margin, (top + height) / 2.0 + margin, d / 2.0 + margin]

    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    did = {}
    # ONLY the inside tree. The `.rmc` is the room COLLISION tree: it decides which room's static
    # geometry is tested where you stand, and the terrain is solid through exactly that path, so a
    # rewritten one is a way to fall through the floor. Drawing is the inside tree alone.
    for ext in (".rmi",):
        nm = next((n for n in blobs if n.lower().endswith(ext)), None)
        if not nm:
            continue
        tree = read(blobs[nm])
        if not tree["volumes"]:
            continue
        mine = [v for v in tree["volumes"] if v["room"] == ref]
        template = mine[0] if mine else tree["volumes"][0]
        box = {"aligned": 1, "matrix": list(template["matrix"]), "cen": list(cen),
               "pivot": [0.0, 0.0, 0.0], "half": list(half), "room": ref, "obj": 0}
        # An earlier pass's box is replaced rather than stacked: a build starts from the base
        # level, but a scene can be handed to this twice.
        keep = [v for v in tree["volumes"]
                if not (v["room"] == ref and v["pivot"] == [0.0, 0.0, 0.0]
                        and abs(v["cen"][0] - pos[0]) < 1e-3 and abs(v["cen"][2] - pos[2]) < 1e-3)]
        tree["volumes"] = keep + [box]
        blobs[nm] = build(tree)
        did[ext] = {"volumes": len(tree["volumes"]), "room_had": len(mine)}

    if did:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
            for name, _ in items:
                out.writestr(name, blobs[name])
    return {"ok": bool(did), "ref": ref, "trees": did,
            "box": {"min": [round(cen[a] - half[a], 1) for a in range(3)],
                    "max": [round(cen[a] + half[a], 1) for a in range(3)]}}


def describe(zip_path):
    """Every room volume in the level's trees, in world coordinates."""
    out = {}
    zf = zipfile.ZipFile(zip_path)
    try:
        for ext in (".rmi", ".rmc"):
            nm = next((n for n in zf.namelist() if n.lower().endswith(ext)), None)
            if not nm:
                continue
            t = read(zf.read(nm))
            rows = []
            for v in t["volumes"]:
                lo, hi = _box(v)
                rows.append({"room": v["room"], "min": [round(x, 1) for x in lo],
                             "max": [round(x, 1) for x in hi]})
            out[ext] = rows
    finally:
        zf.close()
    return out
