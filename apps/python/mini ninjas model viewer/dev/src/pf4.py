"""Mini Ninjas PF4 navigation data: the GMS PATH_FINDER_DATA section, read and written.

Format = ReGlacier's PF4 SPF4DataBlock (ReHitman, Glacier/PF4/ZData.cpp) with Mini Ninjas' own record
sizes, taken from PF4::* in ninja.pdb and verified by tiling C01's section to the byte:

    u32 payloadSize                       (section size - 12)
    13 x int16 counts + int16 pad         (0x1C)   splitTree heightTree plane component graph node
                                                   vertex link exitDist corner subNode obstId obst
    ZSplitTree  [16] {int16 child[2]; float A,B,C}   side = x*A + z*B >= C; child<0 is a leaf:
                                                     graph tree leaf -> component = -2-child,
                                                     height tree leaf -> plane = -1-child
    ZPlaneEqn   [12] {float A,B,C}                   height = x*A + z*B + C
    ZComponent  [24] {u8 corners, subNodes, obstacleIds, pad; ptr; i16 graph, firstCorner,
                      firstSubNode, firstObstacleId, firstHeightTree; i16 pad; ptr}
    ZGraph      [52] {i16 nodes, vertices, components, exits, entrances, firstNode, firstVertex,
                      firstComponent, u16 firstExitDist, i16 splitTree, heightTree, equations;
                      i32 walkableType; float bbox[6]}
    ZNode       [20] {float x, z, height; i16 firstLink, lastLink, component; i16 pad}
    ZVertex     [20] {float x, z, height, nx, nz}
    ZLink       [10] {i16 cost, node, graph; u8 action, pad; u16 keyMask}
    ZIndex      [2]  exit distances / static obstacle ids
    ZCorner     [8]  {i16 component, vertex; i32 dividerNr}
    ZSubNode    [2]  {i16 node}
    ZStaticObst [4]  {i16 firstVertex, vertices}
"""
import struct

COUNTS = ["splitTree", "heightTree", "plane", "component", "graph", "node", "vertex", "link",
          "exitDist", "corner", "subNode", "obstId", "obst"]
SIZES = dict(zip(COUNTS, [16, 16, 12, 24, 52, 20, 20, 10, 2, 8, 2, 2, 4]))


def parse(section):
    """The section bytes (from the u32 size prefix) -> dict of typed record lists."""
    counts = dict(zip(COUNTS, struct.unpack_from("<13h", section, 4)))
    off = 4 + 0x1C
    out = {"counts": counts}

    def take(name, fmt, keys):
        nonlocal off
        n = counts[name]
        rows = []
        for i in range(n):
            vals = struct.unpack_from(fmt, section, off + i * SIZES[name])
            rows.append(dict(zip(keys, vals)))
        off += n * SIZES[name]
        out[name] = rows

    take("splitTree", "<2h3f", ("c0", "c1", "A", "B", "C"))
    take("heightTree", "<2h3f", ("c0", "c1", "A", "B", "C"))
    take("plane", "<3f", ("A", "B", "C"))
    take("component", "<4BI5hhI", ("corners", "subNodes", "obstIds", "pad0", "ptr0", "graph",
                                    "firstCorner", "firstSubNode", "firstObstId", "firstHeightTree",
                                    "pad1", "ptr1"))
    take("graph", "<8hH3hi6f", ("nodes", "vertices", "components", "exits", "entrances",
                                "firstNode", "firstVertex", "firstComponent", "firstExitDist",
                                "splitTree", "heightTree", "equations", "walkable",
                                "minx", "miny", "minz", "maxx", "maxy", "maxz"))
    take("node", "<3f4h", ("x", "z", "h", "firstLink", "lastLink", "component", "pad"))
    take("vertex", "<5f", ("x", "z", "h", "nx", "nz"))
    take("link", "<3hBBH", ("cost", "node", "graph", "action", "pad", "keyMask"))
    take("exitDist", "<h", ("v",))
    take("corner", "<2hi", ("component", "vertex", "divider"))
    take("subNode", "<h", ("node",))
    take("obstId", "<h", ("v",))
    take("obst", "<2h", ("firstVertex", "vertices"))
    out["end"] = off
    return out


def build(d):
    """dict of record lists (as parse() returns) -> section bytes, size-prefixed and padded."""
    body = bytearray()
    counts = [len(d.get(k, [])) for k in COUNTS]
    body += struct.pack("<13hh", *(counts + [0]))
    fmts = {"splitTree": ("<2h3f", ("c0", "c1", "A", "B", "C")),
            "heightTree": ("<2h3f", ("c0", "c1", "A", "B", "C")),
            "plane": ("<3f", ("A", "B", "C")),
            "component": ("<4BI5hhI", ("corners", "subNodes", "obstIds", "pad0", "ptr0", "graph",
                                       "firstCorner", "firstSubNode", "firstObstId",
                                       "firstHeightTree", "pad1", "ptr1")),
            "graph": ("<8hH3hi6f", ("nodes", "vertices", "components", "exits", "entrances",
                                    "firstNode", "firstVertex", "firstComponent", "firstExitDist",
                                    "splitTree", "heightTree", "equations", "walkable",
                                    "minx", "miny", "minz", "maxx", "maxy", "maxz")),
            "node": ("<3f4h", ("x", "z", "h", "firstLink", "lastLink", "component", "pad")),
            "vertex": ("<5f", ("x", "z", "h", "nx", "nz")),
            "link": ("<3hBBH", ("cost", "node", "graph", "action", "pad", "keyMask")),
            "exitDist": ("<h", ("v",)),
            "corner": ("<2hi", ("component", "vertex", "divider")),
            "subNode": ("<h", ("node",)),
            "obstId": ("<h", ("v",)),
            "obst": ("<2h", ("firstVertex", "vertices"))}
    for k in COUNTS:
        fmt, keys = fmts[k]
        for row in d.get(k, []):
            body += struct.pack(fmt, *[row.get(x, 0) for x in keys])
    while (len(body) + 4) % 16 != 0:            # C01's section ends on 8 zero bytes: 16-aligned
        body += b"\0"
    return struct.pack("<I", len(body) + 8) + bytes(body)


def section_bounds(gms_body):
    """(start, end) of PATH_FINDER_DATA in a decompressed GMS body."""
    hdr = struct.unpack_from("<20I", gms_body, 0)
    start = hdr[0x34 // 4]
    later = [h for h in hdr[:18] if h > start and h < len(gms_body)]
    return start, (min(later) if later else len(gms_body))


# -- a navmesh for the heightfield terrain --------------------------------------------------------
# One graph. One component per grid cell, wound clockwise in (x, z) like every one of C01's 1976,
# with the neighbour across each edge on the corner that starts it (-1 at the rim). The height tree
# of a cell is a single split along the diagonal the mesh is triangulated on, with a plane per
# triangle, so the navmesh height IS the ground height. Vertices are shared like the shipped data
# shares them, normals averaged from the inward edge normals. No nodes: C01 leaves 1458 of its
# 1976 components without one, so the search cannot depend on them.
def _plane(p, q, r):
    """y = A*x + B*z + C through three (x, y, z) points."""
    (x1, y1, z1), (x2, y2, z2), (x3, y3, z3) = p, q, r
    det = (x2 - x1) * (z3 - z1) - (x3 - x1) * (z2 - z1)
    if abs(det) < 1e-9:
        return (0.0, 0.0, float(y1))
    a = ((y2 - y1) * (z3 - z1) - (y3 - y1) * (z2 - z1)) / det
    b = ((x2 - x1) * (y3 - y1) - (x3 - x1) * (y2 - y1)) / det
    return (a, b, y1 - a * x1 - b * z1)


def terrain_navmesh(w, d, pos, heights, cells):
    """-> record dict for build(): a walkable graph covering the whole terrain surface."""
    import math
    n = int(cells)
    side = n + 1
    x0, z0 = pos[0] - w / 2.0, pos[2] - d / 2.0
    cw, cd = w / float(n), d / float(n)

    def wx(ix):
        return x0 + cw * ix

    def wz(iz):
        return z0 + cd * iz

    def wy(ix, iz):
        return pos[1] + float(heights[iz * side + ix])

    vertices = [{"x": wx(ix), "z": wz(iz), "h": wy(ix, iz), "nx": 0.0, "nz": 0.0}
                for iz in range(side) for ix in range(side)]

    def vid(ix, iz):
        return iz * side + ix

    normal_acc = [[0.0, 0.0] for _ in vertices]
    corners, components, htrees, planes = [], [], [], []
    for iz in range(n):
        for ix in range(n):
            ci = iz * n + ix
            # corners clockwise in (x, z): (x0,z0) -> (x0,z1) -> (x1,z1) -> (x1,z0)
            ring = [(ix, iz), (ix, iz + 1), (ix + 1, iz + 1), (ix + 1, iz)]
            # neighbour across the edge that STARTS at each corner
            nb = [ci - 1 if ix > 0 else -1,                 # (x0,z0)->(x0,z1): west
                  ci + n if iz < n - 1 else -1,             # (x0,z1)->(x1,z1): north (+z)
                  ci + 1 if ix < n - 1 else -1,             # (x1,z1)->(x1,z0): east
                  ci - n if iz > 0 else -1]                 # (x1,z0)->(x0,z0): south
            first = len(corners)
            for j, (cx, cz) in enumerate(ring):
                corners.append({"component": nb[j], "vertex": vid(cx, cz), "divider": 0})
                # inward normal of the edge j -> j+1 (right-hand side of a clockwise edge)
                nx_, nz_ = ring[(j + 1) % 4]
                dx, dz = wx(nx_) - wx(cx), wz(nz_) - wz(cz)
                L = math.hypot(dx, dz) or 1.0
                inward = (dz / L, -dx / L)
                for (ax, az) in ((cx, cz), (nx_, nz_)):
                    normal_acc[vid(ax, az)][0] += inward[0]
                    normal_acc[vid(ax, az)][1] += inward[1]
            # the mesh's own triangulation: (a,b,c) and (b,e,c) with the diagonal b-c
            a = (wx(ix), wy(ix, iz), wz(iz))
            b = (wx(ix + 1), wy(ix + 1, iz), wz(iz))
            c = (wx(ix), wy(ix, iz + 1), wz(iz + 1))
            e = (wx(ix + 1), wy(ix + 1, iz + 1), wz(iz + 1))
            p0 = len(planes)
            planes.append(dict(zip("ABC", _plane(a, b, c))))
            planes.append(dict(zip("ABC", _plane(b, e, c))))
            # beyond the diagonal (toward e) when x/cw + z/cd >= 1 + x0/cw + z0/cd
            htrees.append({"c0": -1 - p0, "c1": -1 - (p0 + 1),
                           "A": 1.0 / cw, "B": 1.0 / cd,
                           "C": 1.0 + wx(ix) / cw + wz(iz) / cd})
            components.append({"corners": 4, "subNodes": 0, "obstIds": 0, "pad0": 0, "ptr0": 0,
                               "graph": 0, "firstCorner": first, "firstSubNode": 0,
                               "firstObstId": 0, "firstHeightTree": ci, "pad1": 0, "ptr1": 0})
    for v, acc in zip(vertices, normal_acc):
        L = math.hypot(acc[0], acc[1])
        if L > 1e-6:
            v["nx"], v["nz"] = acc[0] / L, acc[1] / L

    # k-d split tree over the cells; leaves are -2 - component, children global indices
    split = []

    def kd(ix0, ix1, iz0, iz1):
        """cells [ix0, ix1) x [iz0, iz1) -> a child value (tree index or leaf)"""
        if ix1 - ix0 == 1 and iz1 - iz0 == 1:
            return -2 - (iz0 * n + ix0)
        me = len(split)
        split.append(None)
        if ix1 - ix0 >= iz1 - iz0:
            mid = (ix0 + ix1) // 2
            lo = kd(ix0, mid, iz0, iz1)
            hi = kd(mid, ix1, iz0, iz1)
            split[me] = {"c0": lo, "c1": hi, "A": 1.0, "B": 0.0, "C": wx(mid)}
        else:
            mid = (iz0 + iz1) // 2
            lo = kd(ix0, ix1, iz0, mid)
            hi = kd(ix0, ix1, mid, iz1)
            split[me] = {"c0": lo, "c1": hi, "A": 0.0, "B": 1.0, "C": wz(mid)}
        return me

    kd(0, n, 0, n)
    ys = [v["h"] for v in vertices]
    graph = {"nodes": 0, "vertices": len(vertices), "components": len(components),
             "exits": 0, "entrances": 0, "firstNode": 0, "firstVertex": 0, "firstComponent": 0,
             "firstExitDist": 0, "splitTree": 0, "heightTree": len(htrees),
             "equations": len(planes), "walkable": 0,
             "minx": x0, "miny": min(ys) - 600.0, "minz": z0,
             "maxx": x0 + w, "maxy": max(ys) + 600.0, "maxz": z0 + d}
    return {"splitTree": split, "heightTree": htrees, "plane": planes, "component": components,
            "graph": [graph], "node": [], "vertex": vertices, "link": [], "exitDist": [],
            "corner": corners, "subNode": [], "obstId": [], "obst": []}


def install_navmesh(gms_body, records):
    """Append a PF4 block to a decompressed GMS body and point PATH_FINDER_DATA at it.

    The old block stays where it is (nothing else refers into it); the header word is the only
    thing that moves, the same way the grown entity table was handled.
    """
    body = bytearray(gms_body)
    while len(body) % 16:
        body.append(0)
    at = len(body)
    body += build(records)
    struct.pack_into("<I", body, 0x34, at)
    return bytes(body)
