"""The .oct's global bound trees: walk them, and find the entry that belongs to a given geom.

Layout, confirmed against ZTreeGroup::LoadBoundTrees and ZNodeCompiled::RemapObjects in the
prototype (PowerPC, full symbols):

    [0x00] 4 x u32                      header
    [0x10] 13 x tree-group set          one per ZTreeGroup (the world group, then the rooms)
             5 x { u32 size, float scale, float origin[3], <16 bytes>, tree data (size, pad to 16) }
             size == 0 -> that tree type is absent and the block is 16 bytes
           tree data = ZOctreeCompiled: { u32 objectsOffset, float origin[3], float scale,
                                          ZNodeCompiled nodes[] (6B), CObjectInfo objects[] (16B) }
           node info: bit15 = last sibling, bits 3..14 = object count, bits 0..2 = octant
           CObjectInfo = { u32 geomRef, u16 min[3], u16 max[3] } quantised q=(v-origin)*scale+0x8000
    [...]  per-prim collision records, which a prim header's word7 points at (+5)

The geomRef is a RUNTIME reference: `RemapGeomIDLoad`/`RemapGeomIDSave` are both a bare `blr`, so
the saved value is used as-is and cannot be derived from the files. An entry is therefore identified
by GEOMETRY instead -- its quantised box is the geom's authored world box, which the editor knows.
"""
import struct

import bounds as BD

HEADER = 0x10
NTREES = 5


def walk(oct_, limit):
    """[[tree or None] x 5] per tree group, up to `limit` (where the per-prim records start)."""
    groups, at = [], HEADER
    while at < limit - 0x20:
        g, ok = [], True
        for _k in range(NTREES):
            if at + 16 > len(oct_):
                ok = False
                break
            size = struct.unpack_from("<I", oct_, at)[0]
            if size == 0:
                g.append(None)
                at += 16
                continue
            scale = struct.unpack_from("<f", oct_, at + 4)[0]
            org = list(struct.unpack_from("<3f", oct_, at + 8))
            tree = at + 0x20
            if not (0 < size < 400000 and 0.00001 < scale < 1000.0):
                ok = False
                break
            objoff = struct.unpack_from("<I", oct_, tree)[0]
            try:
                n = BD._object_count(oct_[tree:], objoff)
            except Exception:
                ok = False
                break
            g.append({"tree": tree, "size": size, "scale": scale, "origin": org,
                      "objoff": objoff, "count": n, "objects": tree + objoff})
            at = tree + ((size + 0xf) & ~0xf)
        if not ok:
            break
        groups.append(g)
    return groups


def entry(oct_, t, k):
    ref, x0, y0, z0, x1, y1, z1 = struct.unpack_from("<I6H", oct_, t["objects"] + k * 16)
    box = [(q - 0x8000) / t["scale"] + t["origin"][a % 3]
           for a, q in enumerate((x0, y0, z0, x1, y1, z1))]
    return ref, box


_INDEX = {}
CELL = 2000.0


def index(oct_, groups):
    """Every entry bucketed by position, so a host can be matched without walking all of them.

    A build asks about a few hundred hosts and a level holds a few thousand entries; comparing
    every pair took 16 seconds of a 40 second build, and all of it is answerable from one pass.
    """
    key = (id(oct_), len(oct_), sum(t["count"] for g in groups for t in g if t))
    hit = _INDEX.get(key)
    if hit is not None:
        return hit
    cells = {}
    for gi, g in enumerate(groups):
        for ti, t in enumerate(g):
            if not t:
                continue
            for k in range(t["count"]):
                ref, box = entry(oct_, t, k)
                c = [(box[a] + box[3 + a]) / 2.0 for a in range(3)]
                cells.setdefault(tuple(int(c[a] // CELL) for a in range(3)), []).append(
                    {"group": gi, "type": ti, "index": k, "ref": ref, "box": box, "t": t,
                     "centre": c})
    _INDEX.clear()                         # one level at a time; the trees are rewritten in place
    _INDEX[key] = cells
    return cells


def near(oct_, groups, world_box, tol):
    """The entries whose centre is within `tol` of this box's centre, via the bucket index."""
    c = [(world_box[a] + world_box[3 + a]) / 2.0 for a in range(3)]
    cells = index(oct_, groups)
    reach = int(tol // CELL) + 1
    base = [int(c[a] // CELL) for a in range(3)]
    out = []
    for dx in range(-reach, reach + 1):
        for dy in range(-reach, reach + 1):
            for dz in range(-reach, reach + 1):
                for e in cells.get((base[0] + dx, base[1] + dy, base[2] + dz), ()):
                    d = sum((e["centre"][a] - c[a]) ** 2 for a in range(3)) ** 0.5
                    if d <= tol:
                        out.append(dict(e, distance=d))
    return out


def find(oct_, groups, world_box, tol=80.0):
    """Every (group, treeType, index, ref, box) whose box centre is near this authored box."""
    c = [(world_box[a] + world_box[3 + a]) / 2.0 for a in range(3)]
    hits = []
    for gi, g in enumerate(groups):
        for ti, t in enumerate(g):
            if not t:
                continue
            for k in range(t["count"]):
                ref, box = entry(oct_, t, k)
                bc = [(box[a] + box[3 + a]) / 2.0 for a in range(3)]
                d = sum((bc[a] - c[a]) ** 2 for a in range(3)) ** 0.5
                if d <= tol:
                    hits.append({"group": gi, "type": ti, "index": k, "ref": ref, "box": box,
                                 "distance": d, "t": t})
    return hits


def set_box(oct_, t, k, box):
    """Rewrite one entry's quantised box, in place."""
    def q(v, a):
        return max(0, min(0xFFFF, int(round((v - t["origin"][a]) * t["scale"])) + 0x8000))
    struct.pack_into("<6H", oct_, t["objects"] + k * 16 + 4,
                     q(box[0], 0), q(box[1], 1), q(box[2], 2),
                     q(box[3], 0), q(box[4], 1), q(box[5], 2))


def flatten(oct_, t):
    """Make the root node claim every object and have no children.

    The nodes are a spatial subdivision built around where the geometry WAS, so an entry whose box
    has moved can land in no node at all. One root node holding every object is the shape the room
    trees are rewritten to (bounds.py) and it keeps the tree's size byte for byte -- the leftover
    node area is simply never walked.
    """
    n = min(t["count"], 0xFFF)
    struct.pack_into("<3H", oct_, t["tree"] + 20, (n << 3) | 0x8000, 0, 0)


def first_record(prm):
    """Where the per-prim collision records start -- the end of the tree-group region."""
    import level_editor as LE
    import asset_library as AL
    offs = [w[7] - 5 for _o, w in AL._prim_headers_all(prm).values() if w[7]]
    return min(offs) if offs else len(prm)


def world_box(ins, pos_idx, prim_idx, prm, prim, mats=None):
    """A geom's world box the way the collision compiler saw it: local bbox, rotated, translated."""
    import struct as _s
    import level_editor as LE
    import asset_library as AL
    o, _w = AL._prim_headers_all(prm)[prim]
    bb = _s.unpack_from("<6f", prm, o + 32)
    q = [ins[k].op_data[0] for k in pos_idx]
    mats = mats if mats is not None else LE._bounding_matrices(ins)
    row = mats.get(prim_idx)
    m = [ins[k].op_data[0] for k in row] if row else None
    lo = [1e30] * 3
    hi = [-1e30] * 3
    for cx in (bb[0], bb[3]):
        for cy in (bb[1], bb[4]):
            for cz in (bb[2], bb[5]):
                v = [cx, cy, cz]
                if m:
                    v = [m[0] * cx + m[3] * cy + m[6] * cz,
                         m[1] * cx + m[4] * cy + m[7] * cz,
                         m[2] * cx + m[5] * cy + m[8] * cz]
                for a in range(3):
                    lo[a] = min(lo[a], q[a] + v[a])
                    hi[a] = max(hi[a], q[a] + v[a])
    return lo + hi


def match(oct_, groups, authored, tol=None):
    """The one entry that belongs to this geom, or None.

    Identity is geometric: same centre, comparable size. Both halves matter -- the tolerance has to
    scale with the geom (a 16000-unit host would otherwise reach a neighbour 900 units away), and
    the size test is what stops a near miss from hijacking somebody else's collision box.
    """
    if tol is None:
        size = max(authored[3] - authored[0], authored[4] - authored[1], authored[5] - authored[2])
        tol = max(60.0, size * 0.10)
    want = [authored[3 + a] - authored[a] for a in range(3)]
    best = None
    for h in near(oct_, groups, authored, tol):
        got = [h["box"][3 + a] - h["box"][a] for a in range(3)]
        if not all(max(got[a], want[a]) <= 2.0 * max(min(got[a], want[a]), 1.0) for a in range(3)):
            continue
        if best is None or h["distance"] < best["distance"]:
            best = h
    return best


def relocate(oct_, groups, authored, new_box, tol=None):
    """Move a geom in the STATIC world: find its entry by its authored box, give it the new one.

    This is what makes a taken-over prim solid from the file. The engine finds static collision
    through these trees (ZTreeGroup::GetStaticGeomsInBound), and the box in them is where the geom
    was AUTHORED -- so a prop that has been moved is simply never a candidate, however correct its
    own collision record is. Rewriting its box, and flattening the node tree that was subdivided
    around the old position, puts it back in the query.

    -> the list of entries changed (empty when the geom is not indexed at all).
    """
    oct_ = oct_ if isinstance(oct_, bytearray) else bytearray(oct_)
    if tol is None:
        size = max(authored[3] - authored[0], authored[4] - authored[1], authored[5] - authored[2])
        tol = max(60.0, size * 0.10)
    # Props whose group is BOUNDING_DynamicAutoAssign (the breakables) are not in these trees at
    # all -- the engine assigns those to a room's dynamic tree at load -- so finding nothing here is
    # a normal outcome, not a failure.
    hit = match(oct_, groups, authored, tol)
    done = []
    for h in ([hit] if hit else []):
        set_box(oct_, h["t"], h["index"], new_box)
        flatten(oct_, h["t"])
        done.append({"group": h["group"], "type": h["type"], "index": h["index"],
                     "ref": h["ref"], "was": [round(v, 1) for v in h["box"]],
                     "now": [round(v, 1) for v in new_box],
                     "distance": round(h["distance"], 1)})
    return oct_, done
