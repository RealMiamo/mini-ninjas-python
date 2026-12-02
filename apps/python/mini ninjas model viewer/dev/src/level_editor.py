"""Level Editor backend — read a level's entity list and switch entities on or off IN THE FILE.

The whole feature rests on one fact about the GMS: every entity's declaration carries a CONTROL WORD,
and bit 0x400 means "deactivated". That is the engine's own flag -- `ZGEOM::Activate` (vtable slot 21
-> 0x4f8f90) is a thunk to `0x430b70(this, 0x400, 0)`, and its sibling clears the same bit. Setting it
in the file means the entity is off the moment the level loads: no runtime sweep, no per-frame work,
no lag. Clearing it puts the entity back.

Nothing is ever removed. The GMS entity table and the PRP property blocks are index-paired, so
deleting a record desynchronises the PRP walk for everything after it and the level crashes on load
(measured: removing ONE already-hidden prop was enough). Flipping a bit in place keeps every offset
and every pairing intact, and is reversible.

Layout, for reference:
    gms[0:4]                     -> offset of the entity table
    table[0:4]                   -> entity count
    table+4 + i*8                -> {decl_offset, unk} per entity
    4 * (decl_offset & 0xFFFFFF) -> the entity's 0x60-byte declaration
        field[0] name offset into the .buf string table
        field[5] type id
        field[7] control word  <- bit 0x400 lives here
"""
import os
import re
import struct
import zipfile
import zlib

DEACTIVATED = 0x400

# Type ids seen in C02, identified from the names their own entities carry rather than guessed.
# Anything not listed still shows up, under its raw id.
TYPE_NAMES = {
    0x00200002: "Static meshes",
    0x002000FF: "Emitters",
    0x00100001: "Groups",
    0x001000CA: "Effect groups",
    0x00200038: "HUD objects",
    0x002000CE: "Scatter / foliage",
    0x002000E5: "Scatter effects",
    0x002000E1: "Boxes",
    0x00100489: "Pickups",
    0x002007FA: "Actors",
    0x0010002E: "Dialog / HUD",
    0x00200046: "Menu art",
    0x00200012: "Sounds",
    0x00200006: "Sound zones",
    0x0020004F: "Menu frames",
    0x00800024: "Lights (spot)",
    0x00800020: "Lights (omni)",
    0x002000D6: "Merged scenery",
    0x002000CF: "Splines",
    0x00100021: "Location groups",
    0x002000D2: "Water volumes",
    0x0020001C: "Inside bounds",
}

# Never offer these for switching off -- each one crashes the level or blacks it out.
#   Actors  : the per-actor "Ground" objects INCLUDING the player's; hiding them crashes the load.
#   Lights  : without them the level is pitch black.
#   Groups  : scene-graph parents -- switching one off takes its whole subtree with it.
PROTECTED_TYPES = {0x002007FA, 0x00800024, 0x00800020, 0x00100001, 0x001000CA}

# C02's backdrop object -- the sky. There is exactly one in the base level and it ships SWITCHED ON,
# while the backdrop MESHES it would show (C02_LeavingHome_Backdrop_Day_00, DarkCloud_18) are among
# the things the emptying pass switches off. The result in a custom scene is the bare dome: a huge
# untextured grey shape that follows the camera, because a backdrop is drawn camera-relative by
# design. Found by scanning the live level for classes (`world types` reported one ZBackdrop) after
# the static survey of BOUNDING_Static geoms came up empty -- a backdrop is not one of those, which
# is also why the emptying pass never touched it.
BACKDROP_TYPE = 0x0010003F


def _inner_prefix(zf):
    """Level files live under Scenes/Locations/<CODE>/<stem>.* inside the zip."""
    for n in zf.namelist():
        if n.lower().endswith(".gms"):
            return n[:-4]
    raise ValueError("no .gms in this level")


def load_gms(raw):
    usize, bufsize, not_compressed = struct.unpack("<iib", raw[0:9])
    if not_compressed:
        return raw[9:], bufsize, True
    return zlib.decompress(raw[9:], wbits=-15), bufsize, False


def save_gms(body, bufsize, was_plain):
    if was_plain:
        return struct.pack("<iib", len(body), bufsize, 1) + body
    co = zlib.compressobj(9, zlib.DEFLATED, -15)
    return struct.pack("<iib", len(body), bufsize, 0) + co.compress(body) + co.flush()


def read_level(zip_path):
    """Every entity in the level: index, name, type and whether it is currently switched on."""
    zf = zipfile.ZipFile(zip_path)
    stem = _inner_prefix(zf)
    gms, _bufsize, _plain = load_gms(zf.read(stem + ".gms"))
    buf = zf.read(stem + ".buf")
    zf.close()

    table = struct.unpack_from("<i", gms, 0)[0]
    count = struct.unpack_from("<i", gms, table)[0]
    ents = []
    for i in range(count):
        decl = struct.unpack_from("<i", gms, table + 4 + i * 8)[0]
        addr = 4 * (decl & 0xFFFFFF)
        if addr + 0x60 > len(gms):
            continue
        f = struct.unpack_from("<8i", gms, addr)
        try:
            end = buf.index(b"\0", f[0])
            name = buf[f[0]:end].decode("latin-1")
        except Exception:
            name = "?"
        ents.append({"i": i, "name": name, "type": f[5] & 0xFFFFFFFF,
                     "on": not (f[7] & DEACTIVATED)})
    return ents


def group_by_type(ents):
    """Fold the entity list into the tree the UI shows: one row per type, with counts."""
    groups = {}
    for e in ents:
        g = groups.setdefault(e["type"], {"type": e["type"], "on": 0, "off": 0,
                                          "name": TYPE_NAMES.get(e["type"], "Type %08X" % e["type"]),
                                          "protected": e["type"] in PROTECTED_TYPES,
                                          "sample": []})
        g["on" if e["on"] else "off"] += 1
        if len(g["sample"]) < 3 and e["name"] != "?":
            g["sample"].append(e["name"])
    out = sorted(groups.values(), key=lambda g: -(g["on"] + g["off"]))
    return out


def _decl_addrs(body):
    """(index, declaration address) for every entity, in table order."""
    table = struct.unpack_from("<i", body, 0)[0]
    count = struct.unpack_from("<i", body, table)[0]
    for i in range(count):
        decl = struct.unpack_from("<i", body, table + 4 + i * 8)[0]
        addr = 4 * (decl & 0xFFFFFF)
        if addr + 0x60 <= len(body):
            yield i, addr


def _original_bits(zip_path):
    """The control bit each entity had before the editor ever touched this level, read from the
    backup. Switching a type back ON must restore these, not blanket-clear the bit: a level ships
    with entities of its own deliberately deactivated (C02 has 305 such emitters), and clearing
    them all would spawn scenery the game never intended to show."""
    backup = zip_path + ".orig"
    src = backup if os.path.exists(backup) else zip_path
    zf = zipfile.ZipFile(src)
    gms, _, _ = load_gms(zf.read(_inner_prefix(zf) + ".gms"))
    zf.close()
    return {i: bool(struct.unpack_from("<I", gms, a + 7 * 4)[0] & DEACTIVATED)
            for i, a in _decl_addrs(gms)}


def set_types(zip_path, type_ids, active):
    """Switch every entity of the given types on or off, in place, and rewrite the level zip."""
    type_ids = {int(t) & 0xFFFFFFFF for t in type_ids}
    bad = type_ids & PROTECTED_TYPES
    if bad:
        raise ValueError("refusing to switch off a protected type (%s)"
                         % ", ".join("0x%08X" % t for t in sorted(bad)))

    orig_off = _original_bits(zip_path) if active else {}

    zf = zipfile.ZipFile(zip_path)
    stem = _inner_prefix(zf)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)

    gms, bufsize, plain = load_gms(blobs[stem + ".gms"])
    body = bytearray(gms)

    changed = 0
    for i, addr in _decl_addrs(body):
        tid = struct.unpack_from("<i", body, addr + 5 * 4)[0] & 0xFFFFFFFF
        if tid not in type_ids:
            continue
        at = addr + 7 * 4
        ctl = struct.unpack_from("<I", body, at)[0]
        if active:
            off = orig_off.get(i, False)          # unknown index -> leave it deactivated
            want = (ctl | DEACTIVATED) if off else (ctl & ~DEACTIVATED)
        else:
            want = ctl | DEACTIVATED
        if want != ctl:
            struct.pack_into("<I", body, at, want)
            changed += 1

    blobs[stem + ".gms"] = save_gms(bytes(body), bufsize, plain)
    backup = zip_path + ".orig"
    if not os.path.exists(backup):
        import shutil
        shutil.copy2(zip_path, backup)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for name, _ in items:
            out.writestr(name, blobs[name])
    return changed


def restore(zip_path):
    """Put the level back to how it was when the editor first touched it."""
    backup = zip_path + ".orig"
    if not os.path.exists(backup):
        raise ValueError("no backup for this level")
    import shutil
    shutil.copy2(backup, zip_path)


# ── entity library ───────────────────────────────────────────────────────────────────────────
# The palette needs to know what can be placed. A placeable "entity" is really a MESH: dropping a
# prop means pointing an existing entity's PrimId at a different prim, so the library is a catalogue
# of prims -- id, size and which level it lives in -- harvested from the level files themselves.
# It is cached to a folder because the scan reads every level's .prm (tens of MB each).

# A .prm is a chunk archive: a 16-byte header {toc_offset, count, ...} plus a TOC of 16-byte entries
# {offset, size, flags, _}. A PrimId IS a chunk index, and the chunk it names is the placeable unit.
# Layout per Tools/build_custom_prop.py, which builds these records and is verified in game:
#     PrimId      (64B)  word0 = 0x00070100 ; word5 = description count ; word6 -> draw list
#                        words 8..13 = bbox min/max   <- the real size the palette shows
#     draw list   (16B)  up to 4 description chunk ids
#     description (64B)  word0 >> 16 == 0x0008 ; word5 = collision-type bitmask (0x70 = solid)
#
# Descriptions are NOT identified by size and field plausibility -- that test matches vertex and index
# chunks too, and produced 16k "meshes" whose bounding boxes were uninitialised memory.
PRIM_MAGIC = 0x00070100
COLLIDE_MASK = 0x70


def _prm_toc(prm):
    if len(prm) < 16:
        return 0, 0
    toc, num = struct.unpack_from("<II", prm, 0)
    if num <= 0 or toc + num * 16 > len(prm):
        return 0, 0
    return toc, num


def _chunk(prm, toc, i, want_size=None):
    """A chunk's bytes offset, or None when the index is out of range or the size is not what the
    caller expects -- every chunk id in this format comes out of another chunk and can be stale."""
    off, sz = struct.unpack_from("<II", prm, toc + i * 16)[:2]
    if off + sz > len(prm) or (want_size is not None and sz != want_size):
        return None
    return off


def _prm_prims(prm):
    """Every placeable prop in a .prm: (PrimId, bbox, solid)."""
    toc, num = _prm_toc(prm)
    out = []
    for cid in range(num):
        off = _chunk(prm, toc, cid, 64)
        if off is None:
            continue
        w = struct.unpack_from("<16I", prm, off)
        if w[0] != PRIM_MAGIC:
            continue
        bb = struct.unpack_from("<6f", prm, off + 8 * 4)
        if not all(-1e6 < v < 1e6 for v in bb):
            continue

        solid = False
        if w[5] and 0 < w[6] < num:                       # word6 -> draw list -> description
            lo = _chunk(prm, toc, w[6], 16)
            if lo is not None:
                did = struct.unpack_from("<I", prm, lo)[0]
                if 0 < did < num:
                    do = _chunk(prm, toc, did, 64)
                    if do is not None:
                        dw = struct.unpack_from("<16I", prm, do)
                        if (dw[0] >> 16) == 0x0008:
                            solid = bool(dw[5] & COLLIDE_MASK)
        out.append((cid, bb, solid))
    return out


def build_library(level_zips, out_dir, cb=None):
    """Catalogue what each level can contribute to the palette: one JSON per level, plus an index.

    Two halves, because a palette needs both:
      prims    -- the MESHES, with a real bounding size, which is what "placing a prop" repoints to.
      entities -- the NAMED entities from the GMS (props, emitters, sounds, lights...), which is what
                  the level actually calls things. Emitters get their own bucket: they are the one
                  type you place by name alone -- there is no mesh to preview.
    """
    import json
    os.makedirs(out_dir, exist_ok=True)
    index = {"levels": [], "prims": 0, "entities": 0, "emitters": 0}

    for zpath in sorted(level_zips):
        base = os.path.splitext(os.path.basename(zpath))[0]
        if cb:
            cb(base)
        prims, ents = [], []
        try:
            zf = zipfile.ZipFile(zpath)
            prm_name = next((n for n in zf.namelist() if n.lower().endswith(".prm")), None)
            prm = zf.read(prm_name) if prm_name else b""
            zf.close()
        except Exception:
            continue

        for pid, bb, solid in _prm_prims(prm):
            prims.append({"prim": pid,
                          "w": round(bb[3] - bb[0], 1), "h": round(bb[4] - bb[1], 1),
                          "d": round(bb[5] - bb[2], 1), "collides": solid})
        prims.sort(key=lambda p: p["prim"])

        try:
            for e in read_level(zpath):
                if e["name"] == "?":
                    continue
                ents.append({"name": e["name"], "type": e["type"],
                             "kind": TYPE_NAMES.get(e["type"], "Type %08X" % e["type"])})
        except Exception:
            pass

        emitters = [e for e in ents if e["type"] == 0x002000FF]
        with open(os.path.join(out_dir, base + ".json"), "w", encoding="utf-8") as f:
            json.dump({"level": base, "source": zpath, "prims": prims, "entities": ents}, f)
        index["levels"].append({"level": base, "prims": len(prims),
                                "entities": len(ents), "emitters": len(emitters)})
        index["prims"] += len(prims)
        index["entities"] += len(ents)
        index["emitters"] += len(emitters)

    with open(os.path.join(out_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, indent=1)
    return {"levels": len(index["levels"]), "prims": index["prims"],
            "entities": index["entities"], "emitters": index["emitters"], "dir": out_dir}


def library_dir_for(out_dir, level_id):
    return os.path.join(out_dir, level_id + ".json")


def palette(out_dir, level_id, query="", limit=300):
    """The placeable items the palette offers for one level, read back from the built library.

    Meshes are sorted biggest-first: the useful scenery (buildings, rocks, bridges) is large, while
    the long tail is decals and LOD stubs a few centimetres across. Emitters are listed by name --
    they have no mesh to size, and their name is the only thing that identifies them.
    """
    import json
    path = library_dir_for(out_dir, level_id)
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        d = json.load(f)

    q = (query or "").strip().lower()
    meshes = d.get("prims", [])
    if q:
        meshes = [m for m in meshes if q in str(m["prim"]) or (q == "solid" and m["collides"])]
    meshes = sorted(meshes, key=lambda m: -(m["w"] * m["h"] * m["d"]))[:limit]

    seen, emitters = set(), []
    for e in d.get("entities", []):
        if e["type"] != 0x002000FF:
            continue
        nm = e["name"]
        if nm in seen or (q and q not in nm.lower()):
            continue
        seen.add(nm)
        emitters.append(nm)
        if len(emitters) >= limit:
            break

    return {"level": level_id, "meshes": meshes, "emitters": sorted(emitters),
            "total_meshes": len(d.get("prims", []))}


# ── the editor's scene ───────────────────────────────────────────────────────────────────────
# The Level Editor does not browse the shipped levels: it edits ONE scene, the standalone custom
# level `test_level` (Scenes/Locations/TES), which already holds the test terrain. Shipped levels
# stay read-only source material -- the palette harvests them, the editor never writes to them.
SCENE_CODE = "TES"
SCENE_STEM = "test_level"

# A shipped level's folder is C plus two digits. Anything else under Scenes/Locations is a level the
# editor minted, which is what makes "my levels" discoverable with no registry file to keep in sync.
SHIPPED_DIR = re.compile(r"^C\d\d$", re.I)

# What counts as scene content, in the order the tree shows it. Everything else in the file is
# engine scaffolding -- HUD, menus, dialog, scene-graph groups, per-actor Ground objects -- which
# is reported as a single count rather than listed: it is not placed in the world and switching
# any of it off breaks the level.
SCENE_CATEGORIES = [
    ("Props",            {0x00200002}),
    ("Emitters",         {0x002000FF}),
    ("Scatter / foliage",{0x002000CE, 0x002000E5}),
    ("Lights",           {0x00800024, 0x00800020}),
    ("Sounds",           {0x00200012, 0x00200006}),
    ("Volumes & bounds", {0x002000E1, 0x0020001C, 0x002000D2}),
    ("Scenery & splines",{0x002000D6, 0x002000CF}),
    ("Pickups",          {0x00100489}),
]
SCENE_TYPES = set().union(*[t for _, t in SCENE_CATEGORIES])


def scene_path(locations_dir, code=SCENE_CODE, stem=SCENE_STEM):
    return os.path.join(locations_dir, code, stem + ".zip")


def dir_code(name):
    """A level references its own folder as "Locations/C02/" hundreds of times inside binary blobs
    at fixed offsets, so a custom folder name MUST be three characters -- the same length -- or the
    replacement shifts every offset after it."""
    letters = [c for c in name if c.isalnum()]
    if len(letters) < 3:
        raise ValueError("a level name needs at least 3 letters or digits")
    return "".join(letters[:3]).upper()


def alloc_code(root):
    """A free 3-character folder code.

    Deliberately NOT derived from the name. Deriving it meant "scene1" and "scene2" both wanted the
    folder SCE and collided, and renaming would then have had to move the level between folders and
    rewrite all 754 embedded path references. The code is an internal id; the NAME is free, and the
    console is told which name maps to which folder.
    """
    used = set()
    if os.path.isdir(root):
        used = {d.upper() for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))}
    for n in range(1, 200):
        code = "S%02d" % n
        if code not in used and not SHIPPED_DIR.match(code):
            return code
    raise ValueError("no free folder code left")


def check_name(name):
    name = (name or "").strip()
    if not name:
        raise ValueError("give the scene a name")
    if any(c in name for c in '\\/:*?"<>|'):
        raise ValueError('a scene name cannot contain \\ / : * ? " < > |')
    return name


def next_scene_name(root):
    """scene1, scene2, ... -- the next one not already taken."""
    have = {sc["name"].lower() for sc in list_scenes(root)}
    n = 1
    while ("scene%d" % n) in have:
        n += 1
    return "scene%d" % n


def rename_scene(zip_path, new_name):
    """Rename a scene, keeping it in the same folder.

    A level never references its own file STEM -- only its folder, hundreds of times -- so a rename
    just relabels this scene's own entries inside the archive and the folder code never moves. The
    sound bank and the sidecar follow the same stem.
    """
    import shutil
    new_name = check_name(new_name)
    d = os.path.dirname(zip_path)
    old = os.path.splitext(os.path.basename(zip_path))[0]
    if new_name == old:
        return {"name": old, "path": zip_path}
    root = os.path.dirname(d)
    if any(sc["name"].lower() == new_name.lower() and sc["path"] != zip_path
           for sc in list_scenes(root)):
        raise ValueError("a scene called %r already exists" % new_name)

    code = os.path.basename(d)
    old_entry = "Scenes/Locations/%s/%s" % (code, old)
    new_entry = "Scenes/Locations/%s/%s" % (code, new_name)
    out_zip = os.path.join(d, new_name + ".zip")

    zin = zipfile.ZipFile(zip_path)
    try:
        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                nm = (new_entry + info.filename[len(old_entry):]
                      if info.filename.startswith(old_entry) else info.filename)
                zout.writestr(nm, data)
    finally:
        zin.close()

    for ext in (".WAV", ".WHD"):
        src = os.path.join(d, old + ext)
        if os.path.exists(src):
            dst = os.path.join(d, new_name + ext)
            if os.path.exists(dst):
                os.remove(dst)
            os.replace(src, dst)
    # EVERY companion file moves with the archive, not just the ones named here. The draft is the
    # one that matters: unsaved edits live in it, so leaving it behind under the old stem made a
    # rename look like the scene had been emptied or deleted. Orphans also poison a later scene
    # that happens to reuse the name, which then opens already dirty.
    old_prefix = os.path.basename(zip_path) + "."
    for f in list(os.listdir(d)):
        if not f.startswith(old_prefix):
            continue
        dst = os.path.join(d, os.path.basename(out_zip) + "." + f[len(old_prefix):])
        if os.path.exists(dst):
            os.remove(dst)
        os.replace(os.path.join(d, f), dst)
    os.remove(zip_path)
    return {"name": new_name, "path": out_zip, "code": code}


def list_scenes(locations_dir):
    """Every level the editor owns, newest first."""
    out = []
    if not os.path.isdir(locations_dir):
        return out
    for code in sorted(os.listdir(locations_dir)):
        d = os.path.join(locations_dir, code)
        if not os.path.isdir(d) or SHIPPED_DIR.match(code) or code[:1] in "_.":
            continue
        for f in sorted(os.listdir(d)):
            if not f.lower().endswith(".zip"):
                continue
            p = os.path.join(d, f)
            out.append({"name": os.path.splitext(f)[0], "code": code, "path": p,
                        "mb": round(os.path.getsize(p) / 1e6, 1),
                        "edited": os.path.exists(p + ".orig"),
                        "mtime": os.path.getmtime(p)})
    out.sort(key=lambda s: -s["mtime"])
    return out


def _clear_companions(zip_path):
    """Delete any leftovers sitting under this scene's name before it is created.

    A stem gets reused -- every new scene is offered "scene1" -- so a draft or an unsaved mark left
    by an earlier scene of the same name would be adopted by the new one, which then opens with
    somebody else's edits and claims to be unsaved however often it is saved.
    """
    d = os.path.dirname(zip_path)
    prefix = os.path.basename(zip_path) + "."
    for f in list(os.listdir(d) if os.path.isdir(d) else []):
        if f.startswith(prefix):
            try:
                os.remove(os.path.join(d, f))
            except Exception:
                pass


def create_scene(locations_dir, name, src_zip):
    """Mint a new level by cloning an existing one under a new name and 3-character folder code.

    Cloning the editor's own scene rather than a shipped level is deliberate: the base scene is
    already emptied and already carries the terrain, so a new level starts where the last one did
    instead of as a full copy of C02 that has to be emptied again.
    """
    name = check_name(name)
    if any(sc["name"].lower() == name.lower() for sc in list_scenes(locations_dir)):
        raise ValueError("a scene called %r already exists" % name)
    code = alloc_code(locations_dir)
    out_dir = os.path.join(locations_dir, code)
    out_zip = os.path.join(out_dir, name + ".zip")

    src_code = os.path.basename(os.path.dirname(src_zip))
    src_stem = os.path.splitext(os.path.basename(src_zip))[0]
    old_dir_b = ("Locations/%s/" % src_code).encode()
    new_dir_b = ("Locations/%s/" % code).encode()
    if len(old_dir_b) != len(new_dir_b):
        raise ValueError("folder codes must be the same length")

    os.makedirs(out_dir, exist_ok=True)
    _clear_companions(out_zip)                        # never adopt a dead scene's draft
    old_entry = "Scenes/Locations/%s/%s" % (src_code, src_stem)
    new_entry = "Scenes/Locations/%s/%s" % (code, name)
    zin = zipfile.ZipFile(src_zip)
    try:
        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if old_dir_b in data:                 # same length, so every offset survives
                    data = data.replace(old_dir_b, new_dir_b)
                nm = (new_entry + info.filename[len(old_entry):]
                      if info.filename.startswith(old_entry) else info.filename)
                zout.writestr(nm, data)
    finally:
        zin.close()

    # The sound bank is found by the same stem, and every editor level carries the same one -- ~39 MB
    # of it. Hard link rather than copy: same volume, so it is instant and costs no disk at all.
    import shutil
    for ext in (".WAV", ".WHD"):
        src = os.path.join(os.path.dirname(src_zip), src_stem + ext)
        if not os.path.exists(src):
            continue
        dst = os.path.join(out_dir, name + ext)
        try:
            os.link(src, dst)
        except Exception:
            shutil.copy2(src, dst)

    return {"name": name, "code": code, "path": out_zip,
            "mb": round(os.path.getsize(out_zip) / 1e6, 1)}


def _prp_available():
    """The PRP package is vendored under Tools/HBM_GMSTool. It is only needed to read placed
    geometry, so the tree still works without it -- the terrain row just loses its position."""
    try:
        from PRP import PRPReader, PRPOpCode          # noqa: F401
        return True
    except Exception:
        pass
    import sys
    here = os.path.dirname(os.path.abspath(__file__))
    # ⚠ the shared scripts moved from <root>/Tools to <root>/scripts/python; both are tried, and the
    # walk goes one level further up because the studio is now nested under apps/python/.
    for up in range(7):
        for rel in (("scripts", "python", "HBM_GMSTool"), ("Tools", "HBM_GMSTool")):
            cand = os.path.join(here, *([".."] * up), *rel)
            if os.path.isdir(cand):
                break
        if os.path.isdir(cand):
            sys.path.insert(0, os.path.abspath(cand))
            try:
                from PRP import PRPReader, PRPOpCode  # noqa: F401
                return True
            except Exception:
                return False
    return False


def placed_geometry(zip_path):
    """Every prop actually placed in the world, from the PRP: [(PrimId, (x, y, z))].

    The PRP is the authority for placement -- a BOUNDING_Static block is
    Array(9 matrix floats) Array(3 position) Bool Int32(PrimId) Bool, and the FIRST Int32 after the
    position is the PrimId. PrimId 0 means "no mesh", and blocks sitting at the origin are character
    gear rather than scenery, so neither is world geometry.
    """
    if not _prp_available():
        return None
    from PRP import PRPReader, PRPOpCode
    OP = PRPOpCode
    code = os.path.basename(os.path.dirname(zip_path))
    stem = os.path.splitext(os.path.basename(zip_path))[0]
    zf = zipfile.ZipFile(zip_path)
    try:
        prp = zf.read("Scenes/Locations/%s/%s.prp" % (code, stem))
    finally:
        zf.close()

    import tempfile
    tmp = os.path.join(tempfile.gettempdir(), "_scene_%s.prp" % stem)
    with open(tmp, "wb") as f:
        f.write(prp)
    reader = PRPReader(tmp)
    reader.parse()
    ins = list(reader.instructions)

    out = []
    for i, x in enumerate(ins):
        if x.op_code != OP.StringOrArray_E:
            continue
        if not (isinstance(x.op_data, dict) and x.op_data.get("data") == "BOUNDING_Static"):
            continue
        j, arrays, ints = i, [], []
        while j < len(ins) and ins[j].op_code != OP.EndObject:
            if ins[j].op_code == OP.Array:
                k, floats = j + 1, []
                while k < len(ins) and ins[k].op_code == OP.Float32:
                    floats.append(k)
                    k += 1
                arrays.append(floats)
            elif ins[j].op_code == OP.Int32:
                ints.append(j)
            j += 1
        pos = next((a for a in arrays if len(a) == 3), None)
        if not (pos and ints):
            continue
        pid = ins[ints[0]].op_data
        if not isinstance(pid, int) or pid <= 0:
            continue
        xyz = tuple(ins[k].op_data[0] for k in pos)
        if max(abs(v) for v in xyz) < 100:            # at the origin => attached gear, not scenery
            continue
        out.append((pid, xyz))
    return out


def read_scene(zip_path, terrain_prim=None, query="", per_cat=400):
    """The scene tree: what is actually in the editor's scene, entity by entity."""
    ents = read_level(zip_path)
    q = (query or "").strip().lower()

    cats, listed = [], 0
    for label, types in SCENE_CATEGORIES:
        rows = [e for e in ents if e["type"] in types and e["on"]]
        if q:
            rows = [e for e in rows if q in e["name"].lower()]
        if not rows:
            continue
        listed += len(rows)
        cats.append({"name": label, "count": len(rows),
                     "items": [{"i": e["i"], "name": e["name"]} for e in rows[:per_cat]],
                     "clipped": max(0, len(rows) - per_cat)})

    engine = sum(1 for e in ents if e["on"] and e["type"] not in SCENE_TYPES)

    terrain = None
    placed = placed_geometry(zip_path)
    if placed is not None:
        want = terrain_prim if terrain_prim else max((p for p, _ in placed), default=None)
        hit = next((xyz for p, xyz in placed if p == want), None)
        if hit:
            terrain = {"prim": want, "pos": [round(v, 1) for v in hit],
                       "instances": sum(1 for p, _ in placed if p == want)}

    return {"scene": os.path.basename(zip_path), "categories": cats, "listed": listed,
            "engine": engine, "total": len(ents), "on": sum(1 for e in ents if e["on"]),
            "terrain": terrain, "placed": (len(placed) if placed is not None else None)}


def set_entities(zip_path, indices, active):
    """Switch individual entities on or off by index, in place."""
    want = {int(i) for i in indices}
    zf = zipfile.ZipFile(zip_path)
    stem = _inner_prefix(zf)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)

    gms, bufsize, plain = load_gms(blobs[stem + ".gms"])
    body = bytearray(gms)

    changed = 0
    for i, addr in _decl_addrs(body):
        if i not in want:
            continue
        tid = struct.unpack_from("<i", body, addr + 5 * 4)[0] & 0xFFFFFFFF
        if not active and tid in PROTECTED_TYPES:
            continue
        at = addr + 7 * 4
        ctl = struct.unpack_from("<I", body, at)[0]
        v = (ctl & ~DEACTIVATED) if active else (ctl | DEACTIVATED)
        if v != ctl:
            struct.pack_into("<I", body, at, v)
            changed += 1

    blobs[stem + ".gms"] = save_gms(bytes(body), bufsize, plain)
    backup = zip_path + ".orig"
    if not os.path.exists(backup):
        import shutil
        shutil.copy2(zip_path, backup)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for name, _ in items:
            out.writestr(name, blobs[name])
    return changed


def scene_palette(zip_path, query="", limit=250):
    """What can be placed in THIS scene, read from the scene's own files.

    A PrimId is an index into one level's .prm, so a palette gathered from other levels would be
    meaningless here -- prim 8283 is a different mesh in every file. The scene's own .prm is the
    only correct source, and it is also self-maintaining: clone a level and the palette follows.
    """
    zf = zipfile.ZipFile(zip_path)
    try:
        prm_name = next((n for n in zf.namelist() if n.lower().endswith(".prm")), None)
        prm = zf.read(prm_name) if prm_name else b""
    finally:
        zf.close()

    q = (query or "").strip().lower()
    meshes = []
    for pid, bb, solid in _prm_prims(prm):
        w, h, d = bb[3] - bb[0], bb[4] - bb[1], bb[5] - bb[2]
        if q and q not in str(pid) and not (q == "solid" and solid):
            continue
        meshes.append({"prim": pid, "w": round(w, 1), "h": round(h, 1), "d": round(d, 1),
                       "collides": solid})
    total = len(meshes)
    meshes.sort(key=lambda m: -(m["w"] * m["h"] * m["d"]))

    seen, emitters = set(), []
    for e in read_level(zip_path):
        if e["type"] != 0x002000FF or e["name"] in seen:
            continue
        if q and q not in e["name"].lower():
            continue
        seen.add(e["name"])
        emitters.append(e["name"])

    return {"meshes": meshes[:limit], "emitters": sorted(emitters)[:limit], "total_meshes": total}


# -- the editor document ----------------------------------------------------------------------
# What the Level Editor calls "the scene" is not the GMS entity dump. The base level is already
# emptied, and the thousands of dormant records left in the file are not things anyone placed. The
# document is the short list the editor actually owns: the terrain, the player spawn, and whatever
# is placed later. It is kept in a sidecar beside the level so the editor never re-derives it.
def sidecar_path(zip_path):
    return zip_path + ".editor.json"


def load_doc(zip_path):
    import json
    try:
        with open(sidecar_path(zip_path), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_doc(zip_path, doc):
    import json
    with open(sidecar_path(zip_path), "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)
    return doc


def _prp_entry_name(zip_path):
    code = os.path.basename(os.path.dirname(zip_path))
    stem = os.path.splitext(os.path.basename(zip_path))[0]
    return "Scenes/Locations/%s/%s.prp" % (code, stem)


def _prp_serialise(bundle):
    """Put the shared instruction list back into the bundle's archive copy, once."""
    import tempfile
    from PRP import PRPWriter
    entry, reader, ins = bundle.prp
    out = os.path.join(tempfile.gettempdir(), "_ed_out_%s.prp" % os.path.basename(bundle.path))
    PRPWriter(out).write(reader.flags, reader.definitions, ins, reader.is_raw)
    with open(out, "rb") as f:
        bundle.blobs[entry] = f.read()
    if entry not in bundle.order:
        bundle.order.append(entry)
    bundle.prp_dirty = False
    bundle.dirty = True


# Parsed SOURCE levels, kept between calls. Placing a prop asks the level it came from how that
# prop is turned and how its collision is laid out, which means parsing a 2 MB PRP -- three props
# from the same level parsed it six times over. These are never written to, so one parse serves
# every read; the archive's timestamp is the key, so an edited level is re-read.
_SRC_PRP = {}
_SRC_PRP_MAX = 3


def read_prp_source(zip_path):
    """Parse a level we only READ (the one a prop is copied from), reusing the last few parses."""
    import level_bundle
    if level_bundle.is_open(zip_path):
        return _read_prp(zip_path)        # a level being BUILT is never served from a stale parse
    try:
        stamp = os.path.getmtime(zip_path)
    except OSError:
        return _read_prp(zip_path)
    key = os.path.normcase(os.path.abspath(zip_path))
    hit = _SRC_PRP.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    parsed = _read_prp(zip_path)
    _SRC_PRP[key] = (stamp, parsed)
    while len(_SRC_PRP) > _SRC_PRP_MAX:
        _SRC_PRP.pop(next(iter(_SRC_PRP)))
    return parsed


def _read_prp(zip_path):
    import tempfile
    if not _prp_available():
        raise RuntimeError("the PRP reader is unavailable, so placed geometry cannot be read")
    from PRP import PRPReader
    import level_bundle
    b = level_bundle.bundle_for(zip_path)
    if b is not None and b.prp is not None:
        return b.prp                       # the same list every pass has been editing
    entry = _prp_entry_name(zip_path)
    zf = zipfile.ZipFile(zip_path)
    try:
        data = zf.read(entry)
    finally:
        zf.close()
    tmp = os.path.join(tempfile.gettempdir(), "_ed_%s.prp" % os.path.basename(zip_path))
    with open(tmp, "wb") as f:
        f.write(data)
    reader = PRPReader(tmp)
    reader.parse()
    parsed = (entry, reader, list(reader.instructions))
    if b is not None:
        b.prp = parsed
        b.serialise = _prp_serialise
    return parsed


def _write_prp(zip_path, entry, reader, ins, extra=None):
    """Rewrite the level with a modified PRP. PRPWriter round-trips byte-identically, so an
    untouched instruction list produces the file it came from. `extra` is {member: bytes} for
    anything else that changed alongside it -- one 23 MB rewrite instead of one per file."""
    import shutil
    import tempfile
    import level_bundle
    from PRP import PRPWriter
    b = level_bundle.bundle_for(zip_path)
    if b is not None and b.prp is not None and b.prp[2] is ins:
        # Inside a build: the edits are already in the shared list, so they are serialised once
        # when the bundle closes. Only the other members have to be put in now.
        for k, v in (extra or {}).items():
            if k not in b.order:
                b.order.append(k)
            b.blobs[k] = v
        b.prp_dirty = True
        b.dirty = True
        return
    out = os.path.join(tempfile.gettempdir(), "_ed_out_%s.prp" % os.path.basename(zip_path))
    PRPWriter(out).write(reader.flags, reader.definitions, ins, reader.is_raw)
    with open(out, "rb") as f:
        new_prp = f.read()

    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    blobs[entry] = new_prp
    for k, v in (extra or {}).items():
        blobs[k] = v

    if not os.path.exists(zip_path + ".orig"):
        shutil.copy2(zip_path, zip_path + ".orig")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out_zip:
        for name, _ in items:
            out_zip.writestr(name, blobs[name])


def _float_triples(ins):
    """Every 3-float Array in the PRP, as (index, [x, y, z]) -- positions live in these."""
    from PRP import PRPOpCode as OP
    out = []
    n = len(ins)
    for i in range(n):
        if ins[i].op_code != OP.Array:
            continue
        vals, k = [], i + 1
        while k < n and ins[k].op_code == OP.Float32 and len(vals) < 4:
            vals.append(ins[k].op_data[0])
            k += 1
        if len(vals) == 3:
            out.append((i, vals))
    return out


def _bounding_matrices(ins):
    """The 9-float transform of each BOUNDING_Static block, keyed by its PrimId instruction."""
    from PRP import PRPOpCode as OP
    out = {}
    for i, x in enumerate(ins):
        if x.op_code != OP.StringOrArray_E:
            continue
        if not (isinstance(x.op_data, dict) and x.op_data.get("data") == "BOUNDING_Static"):
            continue
        j, arrays, ints = i, [], []
        while j < len(ins) and ins[j].op_code != OP.EndObject:
            if ins[j].op_code == OP.Array:
                k, floats = j + 1, []
                while k < len(ins) and ins[k].op_code == OP.Float32:
                    floats.append(k)
                    k += 1
                arrays.append(floats)
            elif ins[j].op_code == OP.Int32:
                ints.append(j)
            j += 1
        m = next((a for a in arrays if len(a) == 9), None)
        if ints and m:
            out[ints[0]] = m
    return out


def _bounding_blocks(ins):
    """Every BOUNDING_Static block as (position float indices, primid index, primid)."""
    from PRP import PRPOpCode as OP
    out = []
    for i, x in enumerate(ins):
        if x.op_code != OP.StringOrArray_E:
            continue
        if not (isinstance(x.op_data, dict) and x.op_data.get("data") == "BOUNDING_Static"):
            continue
        j, arrays, ints = i, [], []
        while j < len(ins) and ins[j].op_code != OP.EndObject:
            if ins[j].op_code == OP.Array:
                k, floats = j + 1, []
                while k < len(ins) and ins[k].op_code == OP.Float32:
                    floats.append(k)
                    k += 1
                arrays.append(floats)
            elif ins[j].op_code == OP.Int32:
                ints.append(j)
            j += 1
        pos = next((a for a in arrays if len(a) == 3), None)
        if pos and ints:
            out.append((pos, ints[0], ins[ints[0]].op_data))
    return out


# The player start is ONE authored float triple in the PRP, and nothing in the file marks it as
# such -- it looks exactly like the thousands of other positions. It was pinned by diffing the level
# against its own pre-edit backup, which is the only way to identify it without solving the GMS/PRP
# entity pairing: instruction 145185 in the base level. Every editor level is a byte-for-byte clone
# of that base, so the index carries over unchanged, and it is written into each level's sidecar the
# first time the level is opened rather than being searched for again.
SPAWN_IDX = 145185


# The start's facing lives in the 9-float Array immediately before its position, inside the same
# BOUNDING_DynamicAutoAssign block. The engine's convention was read back off the authored matrix
# rather than assumed: [c, 0, s, 0, 1, 0, s, 0, -c] reproduces it to 0.0001, where c/s are the
# cosine/sine of the yaw. It has determinant -1 -- a left-handed basis -- which is why the textbook
# Y-rotation (either row- or column-major) does NOT fit and would have pointed the player wrongly.
def _rot_idx(ins, spawn_idx):
    """The 9-float Array just before the position, or None if the block is not shaped as expected."""
    from PRP import PRPOpCode as OP
    j = spawn_idx - 1
    if j < 1 or ins[j].op_code != OP.EndArray:
        return None
    k = j - 1
    n = 0
    while k > 0 and ins[k].op_code == OP.Float32:
        n += 1
        k -= 1
    if n != 9 or ins[k].op_code != OP.Array:
        return None
    return k


def _yaw_of(ins, rot):
    import math
    m0 = ins[rot + 1].op_data[0]
    m2 = ins[rot + 3].op_data[0]
    return round(math.degrees(math.atan2(m2, m0)), 1)


def _write_yaw(ins, rot, deg):
    import math
    a = math.radians(float(deg))
    c, s = math.cos(a), math.sin(a)
    for n, v in enumerate([c, 0.0, s, 0.0, 1.0, 0.0, s, 0.0, -c]):
        ins[rot + 1 + n].op_data = (float(v),)


HERO_ENTITY = "AI!Allies!Hero!Hero_01"       # the player start, named the same in every level


def locate_spawn(zip_path, ins=None):
    """The instruction index of the player start, found by WHOSE it is.

    SPAWN_IDX is a raw instruction index measured in one level, and an index does not survive a
    level that has had entities created in it: the author's scene had 394131 instructions against its own
    base's 394158, so the recorded 145185 pointed at a Bool in the base and the rebuild raised
    "the recorded player start no longer looks like a position" -- which, because the step was not
    guarded, threw away the terrain, the props and the zones with it. The game then loaded the bare
    base level, which is the "test terrain" that turned up instead of her level.

    The entity itself is stable: GMS entry i <-> PRP object i+1 (the pairing), the start is always
    `AI!Allies!Hero!Hero_01`, and inside that object the spawn is the first float triple that is a
    WORLD position rather than a unit direction.
    """
    from PRP import PRPOpCode as OP
    import scene_graph as SG
    try:
        if ins is None:
            _e, _r, ins = _read_prp(zip_path)
        ents = read_level(zip_path)
        hero = next((e for e in ents if (e.get("name") or "") == HERO_ENTITY), None)
        if hero is None:
            hero = next((e for e in ents if "!Hero!" in (e.get("name") or "")), None)
        if hero is None:
            return None
        objs = SG.walk(ins)
        rec = next((o for o in objs if o[0] == hero["i"] + 1), None)
        if rec is None:
            return None
        for k in range(rec[1], max(rec[1], rec[2] - 3)):
            if ins[k].op_code != OP.Array:
                continue
            if any(ins[k + 1 + n].op_code != OP.Float32 for n in range(3)):
                continue
            v = [ins[k + 1 + n].op_data[0] for n in range(3)]
            if max(abs(x) for x in v) > 100.0:        # a position, not a direction
                return k
    except Exception:
        pass
    return None


def _find_spawn(ins, idx=SPAWN_IDX):
    """The player start, if the recorded instruction still holds a position."""
    from PRP import PRPOpCode as OP
    if idx + 3 >= len(ins) or ins[idx].op_code != OP.Array:
        return None
    if any(ins[idx + 1 + n].op_code != OP.Float32 for n in range(3)):
        return None
    out = {"idx": idx,
           "pos": [round(ins[idx + 1 + n].op_data[0], 2) for n in range(3)]}
    rot = _rot_idx(ins, idx)
    if rot is not None:
        out["yaw"] = _yaw_of(ins, rot)
    return out


# How far above the ground a spawn is put. The engine ground-snaps the player on load, so this only
# has to keep him from starting inside the surface; it used to be 40, which was a visible drop.
SPAWN_LIFT = 8.0


def terrain_height_at(terrain, x, z):
    """The SCULPTED ground height at a world XZ, read the way the editor draws it.

    A sculpted terrain's surface is its height grid, not the top face of the slab the grid replaced.
    Returns None when there is no grid (the top face is then the surface) or the point is off it.
    """
    t = terrain or {}
    H = t.get("heights")
    n = int(t.get("cells") or 0)
    if not H or n <= 0 or len(H) != (n + 1) * (n + 1):
        return None
    try:
        w = float(t.get("w") or 0)
        d = float(t.get("d") or 0)
        px, py, pz = [float(v) for v in t["pos"]]
    except (TypeError, ValueError, KeyError):
        return None
    if w <= 0 or d <= 0:
        return None
    u = (float(x) - (px - w / 2.0)) / w
    v = (float(z) - (pz - d / 2.0)) / d
    if u < 0.0 or u > 1.0 or v < 0.0 or v > 1.0:
        return None
    side = n + 1
    fx = min(n - 1e-6, max(0.0, u * n))
    fz = min(n - 1e-6, max(0.0, v * n))
    ix, iz = int(fx), int(fz)
    tx, tz = fx - ix, fz - iz
    a = H[iz * side + ix]
    b = H[iz * side + ix + 1]
    c = H[(iz + 1) * side + ix]
    e = H[(iz + 1) * side + ix + 1]
    hi = a + (b - a) * tx
    lo = c + (e - c) * tx
    return py + hi + (lo - hi) * tz


def ground_y(terrain, x, z, size=None):
    """Where the ground is under a point: the sculpted surface if there is one, else the slab's top
    face, else the terrain's own height."""
    g = terrain_height_at(terrain, x, z)
    if g is not None:
        return g
    t = terrain or {}
    try:
        base = float(t["pos"][1])
    except (TypeError, ValueError, KeyError, IndexError):
        return None
    if size and size.get("max"):
        return base + float(size["max"][1])
    return base + float(t.get("h") or 0)


# A prop hanging by more than this was put there on purpose; one hanging by less is a prop whose
# ground moved out from under it (a 40-thick slab replaced by a flat grid is the usual 40).
PROP_FOLLOW_MAX = 220.0


def prop_follow_ground(terrain, w):
    """Where a placed prop belongs now, given the ground it was standing on when it was dropped.

    -> (pos, moved_by, ground_now). **The caller must store `ground_now` back on the record**, and
    that is not bookkeeping -- it is the whole bug this function used to have. `w["ground"]` was
    written once when the prop was dropped and never again, so every Build & Play re-applied the
    same difference: three props in the author's S12 scene had been dropped on ground at 2145, the terrain
    was sculpted to 2105, and four rebuilds later they sat at 2145 - 4 x 40 = 1985, which is 120
    units UNDER the surface. Hence "some of the assets apear under the terrain".

    A prop at or below the surface is SEATED ON IT. The old code only ever dropped a prop (`gap <=
    0.5` returned it untouched), so anything that had sunk stayed sunk for good. Lifting is capped
    at PROP_FOLLOW_MAX so a backdrop authored 31000 units below the world -- the clouds in that same
    scene -- is left exactly where it belongs rather than dragged up to the grass.
    """
    pos = list(w.get("pos") or [])
    if len(pos) < 3 or not terrain:
        return pos, 0.0, w.get("ground")
    now = ground_y(terrain, pos[0], pos[2])
    if now is None:
        return pos, 0.0, w.get("ground")
    box = w.get("box") or {}
    bottom = (box.get("min") or [None, None, None])[1]
    bottom = float(bottom) if bottom is not None else pos[1]
    gap = bottom - now                            # how far it floats above the surface now
    if -PROP_FOLLOW_MAX <= gap <= 0.5:
        # on the ground, or sunk into it: seat it, which also heals a record that has drifted
        return [pos[0], round(pos[1] - gap, 2), pos[2]], -gap, now
    was = w.get("ground")
    if was is None:
        if gap > PROP_FOLLOW_MAX:
            return pos, 0.0, now                  # up there on purpose (or a backdrop)
        return [pos[0], round(pos[1] - gap, 2), pos[2]], -gap, now
    d = now - float(was)
    if abs(d) < 0.01:
        return pos, 0.0, now
    return [pos[0], round(pos[1] + d, 2), pos[2]], d, now


def spawn_snap(terrain, pos, size=None):
    """Put a spawn ON the ground under it.

    The player STARTED IN THE AIR and dropped -- 80 units in every recent scene, which is what
    "teleporting in the air for a moment" was. The spawn was recorded against the slab's top face
    and never revisited when the terrain was sculpted or resized underneath it, so it is put back on
    the surface here, every time it is written into a level.
    """
    if not pos or len(pos) < 3 or not terrain:
        return pos
    g = ground_y(terrain, pos[0], pos[2], size)
    if g is None:
        return pos
    return [round(float(pos[0]), 2), round(g + SPAWN_LIFT, 2), round(float(pos[2]), 2)]


def spawn_on_terrain(terrain, size, lift=None):
    """Where a spawn goes when it is dropped onto the terrain: centred, standing on the ground --
    the sculpted surface where there is one, not the top face of the slab it replaced."""
    x, z = terrain["pos"][0], terrain["pos"][2]
    g = ground_y(terrain, x, z, size)
    if g is None:
        g = terrain["pos"][1] + (size["max"][1] if size else 0.0)
    return [x, round(g + (SPAWN_LIFT if lift is None else lift), 2), z]


def discover_doc(zip_path, terrain_prim=None):
    """Work the document out from the level itself, the first time the editor opens it.

    The terrain is the placed prop carrying the terrain mesh. The spawn is the player start, which
    the bake left standing ON the terrain -- so it is the float triple directly above it. Both are
    then recorded by index, so neither has to be guessed again.
    """
    if not _prp_available():
        return {}
    _entry, _reader, ins = _read_prp(zip_path)

    terrain = None
    blocks = [(p, i, pid) for p, i, pid in _bounding_blocks(ins)
              if isinstance(pid, int) and pid > 0]
    mats = _bounding_matrices(ins)
    want = terrain_prim
    if want is None:
        far = [(pid, p) for p, i, pid in blocks
               if max(abs(ins[k].op_data[0]) for k in p) > 100]
        want = max((pid for pid, _ in far), default=None)
    for p, i, pid in blocks:
        if pid != want:
            continue
        xyz = [ins[k].op_data[0] for k in p]
        if max(abs(v) for v in xyz) < 100:
            continue
        terrain = {"prim": pid, "pos": [round(v, 2) for v in xyz]}
        mrow = mats.get(i)
        if mrow:
            # The host carries a transform of its own -- this one is a 90 degree yaw -- and the
            # engine applies it to every pass the prop draws. Anything placed on it inherits that,
            # so the matrix has to travel with the terrain.
            terrain["matrix"] = [round(ins[k].op_data[0], 5) for k in mrow]
        try:
            b = terrain_bounds(zip_path, pid)
            terrain.update({"w": b["w"], "h": b["h"], "d": b["d"]})
        except Exception:
            pass
        break

    spawn = _find_spawn(ins)

    doc = {"terrain": terrain, "spawn": spawn}
    if terrain is None:
        # DISCOVERY FAILED -- say so, but do not write it down. The terrain is found through the
        # prim it was baked onto, and that hint goes stale: a built scene's grid sits on the band
        # hosts it took over, not on the prim the launcher last baked a platform with. Saving
        # "terrain: null" turns one bad hint into a permanent record, and the next rebuild reads it
        # as "the editor deleted the terrain" and removes the real one from the level. A scene that
        # was sculpted and built then comes back flat. Returning without saving leaves the sidecar
        # alone and lets the next read, with a better hint, succeed.
        return doc
    return save_doc(zip_path, doc)


def read_doc(zip_path, terrain_prim=None):
    doc = load_doc(zip_path)
    if not doc:
        return discover_doc(zip_path, terrain_prim)
    # Sidecars written before the spawn carried a facing have no yaw; fill it in rather than
    # showing the editor a rotation of zero that the level does not actually have.
    tr = doc.get("terrain")
    if tr and not tr.get("w"):
        try:
            b = terrain_bounds(zip_path, tr["prim"])
            tr.update({"w": b["w"], "h": b["h"], "d": b["d"]})
            save_doc(zip_path, doc)
        except Exception:
            pass
    sp = doc.get("spawn")
    if sp and "yaw" not in sp:
        try:
            _e, _r, ins = _read_prp(zip_path)
            fresh = _find_spawn(ins, sp.get("idx", SPAWN_IDX))
            if fresh:
                doc["spawn"] = fresh
                save_doc(zip_path, doc)
        except Exception:
            pass
    return doc


def terrain_size(zip_path, prim):
    """The terrain's real size, from its own mesh -- so the viewer draws the slab that is there."""
    zf = zipfile.ZipFile(zip_path)
    try:
        nm = next((n for n in zf.namelist() if n.lower().endswith(".prm")), None)
        prm = zf.read(nm) if nm else b""
    finally:
        zf.close()
    for pid, bb, _solid in _prm_prims(prm):
        if pid == prim:
            return {"min": [round(v, 1) for v in bb[:3]], "max": [round(v, 1) for v in bb[3:]]}
    return None


def delete_terrain(zip_path):
    """Remove the terrain by clearing its PrimId.

    PrimId 0 means "no mesh", and it takes the collision with it -- static-prop collision comes from
    the prim, not from the entity. This is the same edit the bake already applies to thousands of
    props in this level, not a new kind of operation. The RECORD stays: removing it would
    desynchronise the GMS/PRP pairing and the level would stop loading.
    """
    doc = load_doc(zip_path) or {}
    t = doc.get("terrain")
    if not t:
        raise ValueError("this level has no terrain")
    entry, reader, ins = _read_prp(zip_path)

    want = [float(v) for v in t["pos"]]
    hit = None
    for p, i, pid in _bounding_blocks(ins):
        if pid != t["prim"]:
            continue
        here = [ins[k].op_data[0] for k in p]
        if max(abs(here[n] - want[n]) for n in range(3)) <= 2.0:
            hit = i
            break
    if hit is None:
        raise ValueError("could not find the terrain in the level file")

    ins[hit].op_data = 0
    _write_prp(zip_path, entry, reader, ins)
    doc["terrain"] = None
    save_doc(zip_path, doc)
    return True


def set_spawn(zip_path, pos=None, yaw=None):
    """Move and/or turn the player start. A level has exactly one: the engine authors a single start.

    The record is never removed -- deleting a spawn in the editor is a document-level act (the file
    keeps its authored values, which are harmless), because taking the instruction out would
    desynchronise the PRP for everything after it.
    """
    doc = load_doc(zip_path) or {}
    sp = doc.get("spawn") or {"idx": SPAWN_IDX}
    i = sp.get("idx", SPAWN_IDX)
    entry, reader, ins = _read_prp(zip_path)
    from PRP import PRPOpCode as OP

    def looks_right(k):
        return (k is not None and 0 <= k + 3 < len(ins) and ins[k].op_code == OP.Array
                and all(ins[k + 1 + n].op_code == OP.Float32 for n in range(3)))

    if not looks_right(i):
        # The index was measured in a DIFFERENT copy of this level -- a rebuild starts from the
        # base, whose instructions sit elsewhere. Find the start by its entity instead.
        i = locate_spawn(zip_path, ins)
        if not looks_right(i):
            raise ValueError("the recorded player start no longer looks like a position")

    if pos is not None:
        for n in range(3):
            ins[i + 1 + n].op_data = (float(pos[n]),)
    if yaw is not None:
        rot = _rot_idx(ins, i)
        if rot is None:
            raise ValueError("this player start has no rotation to set")
        _write_yaw(ins, rot, yaw)

    _write_prp(zip_path, entry, reader, ins)
    out = _find_spawn(ins, i)
    doc["spawn"] = out
    save_doc(zip_path, doc)
    return out


def delete_spawn(zip_path):
    """Forget the spawn. The level file is untouched -- the editor simply stops treating it as
    placed, and Build & Play refuses until one is dropped back in."""
    doc = load_doc(zip_path) or {}
    doc["spawn"] = None
    save_doc(zip_path, doc)
    return True


# -- enemies ------------------------------------------------------------------------------------
# An enemy is not a mesh to append: it is an actor the level already authors, complete with its AI
# controller, weapon and animation set, sitting inside a GROUP that carries its position and facing.
# The scene keeps every one the source level had, switched off. Placing one means switching an
# unused actor back on and moving its group -- the same hijack the spawn and the terrain use, so
# nothing has to be created and the engine sees exactly what it shipped with.
ACTOR_TYPE = 0x2007FA
ENEMY_KINDS = {
    "samurai_sword": {"label": "Samurai (sword)", "group": "Enemy_Samurai_Small",
                      "weapon": "Sword_Samurai_01", "prim": 3005,
                      # stands where he is put until he notices you; a patroller (eIdlePatrol)
                      # would go looking for a route that does not exist on custom ground
                      "idle": "eIdleStand",
                      # its pieces in the .prm carry several skins; this is the one it wears, plus
                      # the glowing eyes that ARE the face on these masks
                      "skin": "Samurai_Small_01", "extra": ("Samurai_Eyes_Glow",)},
}


SQUAD_SIG = "Bool Bool Container Container Container Container Container Container Bool"


def squad_scripts(ins, objs):
    """{objectIndex: instruction of m_bStartActive} for every object carrying a ZSquadScript.

    A soldier is brought up by its SQUAD, not by its own flag: ZSquadScript::Init2 starts the
    soldiers under it when m_bStartActive is set. The test level cleared that on every squad (that
    is how it was emptied without crashing), so an actor switched on under a stopped squad simply
    never appears -- its group stands at the right spot with nobody in it.
    """
    OP, BEGIN, CONTAINER = _sg_ops()
    out = {}
    for rec in objs:
        _pe, ctl, _kids, _first = __import__("scene_graph").object_layout(ins, rec)
        n = __import__("scene_graph")._count_of(ins, ctl)
        i = ctl + 1
        for _ in range(n):
            nm = ins[i].op_data
            nm = nm.get("data") if isinstance(nm, dict) else nm
            start = i + 1
            end = __import__("scene_graph")._end_of_object(ins, start + 1)
            # Matched by the controller's NAME: the body varies with what its event tables hold
            # (a squad wired to an event carries a String inside one), and the shape-signature
            # missed 4 of the 30 squads that way. The first Bool is m_bStartActive either way.
            if nm == "ZSquadScript" and ins[start + 1].op_code == OP.Bool:
                out[rec[0]] = start + 1
            i = end + 1
    return out


def _sg_ops():
    import scene_graph as SG
    return SG._ops()


# -- patrols --------------------------------------------------------------------------------------
# A patrol is a property of the SQUAD, not of a soldier: the squad carries a PatrolBehaviour entity
# whose PatrolBehaviourRout controller names the route (ePath eCircularPath = go round, eLinearPath
# = walk to the end and back), the pace (eWALK / eRUN), whether it starts by itself and whether it
# is the base behaviour the squad returns to after losing the player. The route itself is a child
# entity of type SPLINE_TYPE holding a "1TPW" blob of waypoints, each RELATIVE to that entity's
# world position (checked on C02: the offsets land the waypoints on the navmesh, the raw values
# do not). Every soldier under the squad follows in formation behind a leader the engine picks.
#
# The editor's route is a path with no texture. Enemies linked to the same route are put into one
# patrol-owning squad, the route is written over that squad's spline and the squad set going.
SPLINE_TYPE = 0x2000CF
PATROL_MODES = {"loop": "eCircularPath", "line": "eLinearPath"}
PATROL_SPEEDS = {"walk": "eWALK", "run": "eRUN"}


def _set_str(ins, idx, text):
    d = ins[idx].op_data
    if isinstance(d, dict):
        ins[idx].op_data = dict(d, length=len(text), data=text)
    else:
        ins[idx].op_data = text


def patrol_squads(ins, objs, ents):
    """{squadObjectIndex: {...}} for every squad that owns a PatrolBehaviour with a spline.

    pb / spline: object indexes; mode, auto, base, minicut, speed, sync, end_idle, leader, spline_ref:
    instruction indexes inside PatrolBehaviourRout; raw: the spline's RawData instruction;
    pb_pos / spline_pos: the two entities' position triples; origin: the world position of the
    spline entity's ANCESTORS above the PatrolBehaviour (what the waypoints are relative to once
    both entities sit at their local zero).
    """
    import scene_graph as SG
    from PRP import PRPOpCode as OP
    by = {o[0]: o for o in objs}
    types = {e["i"] + 1: e["type"] for e in ents}

    def sval(x):
        d = x.op_data
        return d.get("data") if isinstance(d, dict) else d

    def pos_idx(rec):
        pe = SG.object_layout(ins, rec)[0]
        j = rec[1]
        while j < pe:
            if ins[j].op_code == OP.Array:
                n = ins[j].op_data.get("length") if isinstance(ins[j].op_data, dict) else 0
                if n == 3:
                    return j
            j += 1
        return None

    def local_pos(rec):
        p = pos_idx(rec)
        return [ins[p + 1 + k].op_data[0] for k in range(3)] if p is not None else [0.0, 0.0, 0.0]

    out = {}
    for rec in objs:
        pe, ctl, _kids, _first = SG.object_layout(ins, rec)
        n = SG._count_of(ins, ctl)
        i = ctl + 1
        rout = None
        for _ in range(n):
            nm = sval(ins[i])
            start = i + 1
            end = SG._end_of_object(ins, start + 1)
            if nm == "PatrolBehaviourRout":
                ops = [j for j in range(start + 1, end)
                       if ins[j].op_code in (OP.String, OP.StringOrArray_E, OP.Bool)]
                # ePath, auto, base, minicut, moveset, sync, end-as-idle, leader, spline
                if len(ops) >= 9:
                    rout = dict(zip(("mode", "auto", "base", "minicut", "speed", "sync",
                                     "end_idle", "leader", "spline_ref"), ops[:9]))
            i = end + 1
        if rout is None or rec[4] < 0:
            continue
        spline = next((c for c in objs if c[4] == rec[0] and types.get(c[0]) == SPLINE_TYPE), None)
        if spline is None:
            continue
        raw = next((j for j in range(spline[1], spline[2]) if ins[j].op_code == OP.RawData), None)
        pb_p, sp_p = pos_idx(rec), pos_idx(spline)
        if raw is None or pb_p is None or sp_p is None:
            continue
        origin = [0.0, 0.0, 0.0]
        anc = by.get(rec[4])
        while anc is not None:
            lp = local_pos(anc)
            origin = [origin[k] + lp[k] for k in range(3)]
            anc = by.get(anc[4]) if anc[4] >= 0 else None
        out[rec[4]] = dict(rout, pb=rec[0], spline=spline[0], raw=raw, pb_pos=pb_p,
                           spline_pos=sp_p, origin=origin)
    return out


def patrol_spline_blob(points, loop, old=None):
    """Waypoints (x, y, z) -> the spline entity's RawData ("1TPW" + count + flag + records + names).

    Each record is x, y, z, the heading of the segment arriving at it (negated atan2(dz, dx), as
    the shipped ones hold), a constant 10.0 and 0xCDCDCDCD; the names after them are packed
    "Waypoint_N" strings padded with 0xCD to 32 bytes per point. Flag 1 rides with eCircularPath
    and 0 with eLinearPath in every shipped squad that uses the pair.
    """
    import math
    n = len(points)
    body = bytearray(b"1TPW") + struct.pack("<II", n, 1 if loop else 0)
    for i, (x, y, z) in enumerate(points):
        if i == 0 and not loop:
            a = 0.0
        else:
            px, _py, pz = points[i - 1]
            a = -math.atan2(z - pz, x - px)
        body += struct.pack("<5fI", float(x), float(y), float(z), a, 10.0, 0xCDCDCDCD)
    names = b"".join(("Waypoint_%d" % i).encode() + bytes([0]) for i in range(n))
    names = names[:n * 32]
    body += names + bytes([0xCD]) * (n * 32 - len(names))
    return bytes(body)


def route_points_world(route, terrain):
    """A route's (x, z) points -> (x, y, z) on the terrain (or at its base height off the grid)."""
    pts = []
    tr = terrain or {}
    pos = [float(v) for v in (tr.get("pos") or [0, 0, 0])]
    w, d = float(tr.get("w") or 0), float(tr.get("d") or 0)
    heights, cells = tr.get("heights"), int(tr.get("cells") or TERRAIN_CELLS)
    for p in (route.get("points") or []):
        x, z = float(p[0]), float(p[1])
        y = pos[1] + float(tr.get("h") or 0)
        if heights and w > 0 and d > 0:
            lx = min(max(x - pos[0], -w / 2.0), w / 2.0)
            lz = min(max(z - pos[2], -d / 2.0), d / 2.0)
            y = pos[1] + terrain_height_local(heights, cells, w, d, lx, lz)
        pts.append((x, y, z))
    return pts


def enemy_hosts(zip_path):
    """Every enemy actor of a known kind in the level, on or off.

    [{kind, actor, group, gobj, pos_idx, rot_idx, pos, on, squad, squad_on, squad_flag}] --
    pos_idx/rot_idx are the group's position triple and 9-float facing in the PRP, which is where
    the engine reads them; squad is the entry of the squad above it (or None) and squad_flag the
    PRP instruction holding that squad's m_bStartActive.
    """
    import scene_graph as SG
    import asset_library as AL
    from PRP import PRPOpCode as OP
    ents = read_level(zip_path)
    byi = {e["i"]: e for e in ents}
    gms, _slack = SG.gms_decompress(AL._level_gms(zip_path))
    parent = SG.gms_tree(gms)
    _entry, _reader, ins = _read_prp(zip_path)
    objs = SG.walk(ins)

    def sval(x):
        d = x.op_data
        return d.get("data") if isinstance(d, dict) else d

    squads = squad_scripts(ins, objs)              # object index -> flag instruction
    patrols = patrol_squads(ins, objs, ents)       # squad object index -> route wiring
    out = []
    for e in ents:
        if e["type"] != ACTOR_TYPE:
            continue
        g = parent[e["i"] + 1] - 1
        if g < 0:
            continue
        gname = byi[g]["name"]
        squad = squad_flag = None                  # nearest squad above the actor
        t = parent[e["i"] + 1]
        while t > 0:
            if t in squads:
                squad, squad_flag = t - 1, squads[t]
                break
            t = parent[t]
        rec = objs[e["i"] + 1]
        strings = [sval(ins[j]) for j in range(rec[1], rec[2])
                   if ins[j].op_code in (OP.String, OP.StringOrArray_E)]
        weapons = [w.split("\\")[-1] for w in strings if isinstance(w, str) and "Weapon" in w]
        kind = next((k for k, spec in ENEMY_KINDS.items()
                     if gname.startswith(spec["group"]) and weapons == [spec["weapon"]]
                     and (not spec.get("idle") or spec["idle"] in strings)), None)
        if kind is None:
            continue
        grec = objs[g + 1]
        props_end = SG.object_layout(ins, grec)[0]
        rot_idx = pos_idx = None
        j = grec[1]
        while j < props_end:
            if ins[j].op_code == OP.Array:
                n = ins[j].op_data.get("length") if isinstance(ins[j].op_data, dict) else 0
                if n == 9 and rot_idx is None:
                    rot_idx = j
                elif n == 3 and pos_idx is None:
                    pos_idx = j
            j += 1
        if pos_idx is None or rot_idx is None:
            continue
        out.append({"kind": kind, "actor": e["i"], "group": g, "gobj": g + 1,
                    "pos_idx": pos_idx, "rot_idx": rot_idx,
                    "pos": [ins[pos_idx + 1 + k].op_data[0] for k in range(3)],
                    "on": e["on"], "squad": squad, "squad_flag": squad_flag,
                    "squad_on": bool(squad_flag is not None and ins[squad_flag].op_data),
                    "patrol": (squad + 1) in patrols if squad is not None else False})
    # Hosts whose squad is already running come first: starting a squad is one more thing that
    # can go wrong, and an already-active one is proven by the level loading at all. Patrol
    # squads come last among the rest, kept for routes; squadless actors never come up at all.
    out.sort(key=lambda h: (h["squad"] is None, not h["squad_on"], h["patrol"], h["actor"]))
    return out


def apply_enemies(zip_path, wanted, routes=None, terrain=None):
    """Write the document's enemies into the level; everything else of those kinds is switched off.

    Each record keeps the host it had when it can, so a saved scene re-applies to the same actors.
    Enemies whose "route" names one of `routes` ({id, name, points, loop, speed}) are given a patrol
    squad between them, with the route written over its spline (heights from `terrain`).
    -> the records with host_actor/host_group filled in (or an error on the ones that got none).
    """
    import scene_graph as SG
    import asset_library as AL
    hosts = enemy_hosts(zip_path)
    entry, reader, ins = _read_prp(zip_path)
    objs = SG.walk(ins)
    patrols = patrol_squads(ins, objs, read_level(zip_path))
    gms, slack = SG.gms_decompress(AL._level_gms(zip_path))
    by_actor = {h["actor"]: h for h in hosts}
    used = set()
    out = []
    # Routes first: a route needs ALL its enemies inside one patrol squad, so those squads are
    # spoken for before the standing enemies take what is left.
    routes = {r["id"]: r for r in (routes or []) if r.get("id")}
    wanted = [dict(w) for w in wanted]
    by_route = {}
    for w in wanted:
        rid = w.get("route")
        if rid in routes and len(routes[rid].get("points") or []) >= 2 and w.get("enemy") in ENEMY_KINDS:
            by_route.setdefault(rid, []).append(w)
        elif rid and rid not in routes:
            w.pop("route", None)
    squad_of = {}                                  # route id -> squad object index
    for rid, group in by_route.items():
        need = len(group)
        pools = {}
        for h in hosts:
            if h["patrol"] and h["squad"] is not None:
                pools.setdefault(h["squad"] + 1, []).append(h)
        fit = sorted([(len(v), k) for k, v in pools.items()
                      if all(x["kind"] == group[0]["enemy"] for x in v) and len(v) >= need])
        if not fit:
            for w in group:
                w["error"] = "no patrol squad with room for %d in this scene" % need
            continue
        sq = fit[0][1]
        squad_of[rid] = sq
        for w, h in zip(group, pools[sq]):
            w["host_actor"] = h["actor"]           # the ordinary loop below writes it
            used.add(h["actor"])
        # the rest of that squad stands nowhere: switched off with the other unused hosts
        used.update(h["actor"] for h in pools[sq][need:])
    used = set()
    for w in wanted:
        kind = ENEMY_KINDS.get(w.get("enemy"))
        if not kind:
            w["error"] = "unknown enemy kind %r" % w.get("enemy")
            out.append(w)
            continue
        if w.get("error"):
            out.append(w)
            continue
        taken_squads = set(squad_of.values())
        h = by_actor.get(w.get("host_actor"))
        if h is not None and w.get("route") not in squad_of and h["squad"] is not None                 and h["squad"] + 1 in taken_squads:
            h = None                               # its old host now belongs to a route
        if h is None or h["kind"] != w["enemy"] or h["actor"] in used:
            if w.get("route") in squad_of:
                w["error"] = "lost its place in the patrol squad"
                out.append(w)
                continue
            # a standing enemy avoids the squads the routes took
            h = next((c for c in hosts if c["kind"] == w["enemy"] and c["actor"] not in used
                      and (c["squad"] is None or c["squad"] + 1 not in taken_squads)), None)
        if h is None:
            w["error"] = "no unused %s left in this scene" % kind["label"]
            out.append(w)
            continue
        used.add(h["actor"])
        for k in range(3):
            ins[h["pos_idx"] + 1 + k].op_data = (float(w["pos"][k]),)
        _write_yaw(ins, h["rot_idx"], w.get("yaw") or 0)
        SG.set_active(gms, h["actor"], True)
        SG.set_active(gms, h["group"], True)
        if h.get("squad_flag") is not None:
            ins[h["squad_flag"]].op_data = True    # the squad is what brings him up
        w["host_actor"], w["host_group"] = h["actor"], h["group"]
        w["squad"] = h.get("squad")
        w.pop("error", None)
        out.append(w)
    for h in hosts:
        if h["actor"] not in used:
            SG.set_active(gms, h["actor"], False)
    # Every patrol squad: the ones carrying a route get it, start by themselves and have their
    # spline switched on; the others (empty, or lent to standing enemies) do not start and keep
    # their spline off, which is how the level shipped to the editor.
    sq_route = {sq: rid for rid, sq in squad_of.items()}
    _X = os.environ.get("PATROL_EXP", "")          # TEMP experiment knobs
    for sq, p in patrols.items():
        rid = sq_route.get(sq)
        if rid is None:
            if "others" not in _X:
                ins[p["auto"]].op_data = False
                SG.set_active(gms, p["spline"] - 1, False)
            continue
        r = routes[rid]
        loop = bool(r.get("loop", True))
        if "strings" not in _X:
          _set_str(ins, p["mode"], PATROL_MODES["loop" if loop else "line"])
          _set_str(ins, p["speed"], PATROL_SPEEDS["run" if r.get("speed") == "run" else "walk"])
          _set_str(ins, p["leader"], "")             # the engine picks one
        if "bools" not in _X:
          ins[p["auto"]].op_data = True
          ins[p["base"]].op_data = True
          ins[p["sync"]].op_data = True
        if "pos" not in _X:
          for k in range(3):                         # both entities at their local zero ...
            ins[p["pb_pos"] + 1 + k].op_data = (0.0,)
            ins[p["spline_pos"] + 1 + k].op_data = (0.0,)
        pts = [(x - p["origin"][0], y - p["origin"][1], z - p["origin"][2])
               for (x, y, z) in route_points_world(r, terrain)]   # ... so waypoints are world - origin
        blob = patrol_spline_blob(pts, loop)
        d = ins[p["raw"]].op_data
        if "blob" not in _X:
            ins[p["raw"]].op_data = dict(d, length=len(blob), data=blob) if isinstance(d, dict) else blob
        if "spline" not in _X:
            SG.set_active(gms, p["spline"] - 1, True)
        if "pb" not in _X:
            SG.set_active(gms, p["pb"] - 1, True)
        for w in out:
            if w.get("route") == rid and not w.get("error"):
                w["patrol_squad"] = sq - 1
    zf = zipfile.ZipFile(zip_path)
    gms_name = next(n for n in zf.namelist() if n.lower().endswith(".gms"))
    zf.close()
    _write_prp(zip_path, entry, reader, ins, extra={gms_name: SG.gms_compress(gms, slack)})
    return out


def terrain_routes(terrain):
    """The patrol routes among a terrain's paths: the ones with no texture."""
    return [p for p in ((terrain or {}).get("paths") or []) if p.get("kind") == "route"]


def enemy_mesh_parts(zip_path, kind):
    """The enemy's own pieces from the scene's .prm, for the viewport: default skin, no LOD twins."""
    import asset_library as AL
    spec = ENEMY_KINDS[kind]
    prm, mat, _tex = AL._level_blobs(zip_path)
    parts = AL.prop_parts(prm, mat, spec["prim"])
    seen = set()
    out = []
    keep = (spec["skin"],) + tuple(spec.get("extra") or ())
    for p in parts:
        nm = (p.get("name") or "").split("/")[-1]
        if nm not in keep:
            continue
        key = (nm, p["vcount"], p["verts"][:256])
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


# -- drafts -------------------------------------------------------------------------------------
# Edits do NOT go straight into the level. They accumulate in a draft beside it, and Save applies
# them in one pass. Three things fall out of that, all of which the direct-write version could not
# do: the editor knows whether there is unsaved work, closing can offer to save it, and a draft left
# on disk after a crash IS the lost progress -- recovering it is just not deleting it.
#
# It is also much faster to use: writing the PRP means rewriting a 39 MB archive, which took seconds
# per nudge. A draft write is a few hundred bytes.
def draft_path(zip_path):
    return zip_path + ".draft.json"


def load_draft(zip_path):
    import json
    try:
        with open(draft_path(zip_path), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


# -- undo / redo ----------------------------------------------------------------------------------
# Every edit the editor makes ends as a draft write, so the draft IS the undo unit: before a write
# the draft as it was is pushed, and undoing is writing it back. One mechanism covers sculpting,
# painting, paths, placements and moves, and it survives the editor being re-read, because the
# editor draws whatever the draft says. Save and Build clear the draft and the history with it.
_HISTORY = {}
UNDO_DEPTH = 60


def _hist(zip_path):
    return _HISTORY.setdefault(os.path.abspath(zip_path), {"undo": [], "redo": []})


def _write_draft(zip_path, draft):
    import json
    if draft is None:
        try:
            os.remove(draft_path(zip_path))
        except OSError:
            pass
        return None
    with open(draft_path(zip_path), "w", encoding="utf-8") as f:
        json.dump(draft, f, indent=1)
    return draft


def save_draft(zip_path, draft):
    h = _hist(zip_path)
    before = load_draft(zip_path)
    if not _same(before or {}, draft or {}):
        h["undo"].append(before)
        del h["undo"][:-UNDO_DEPTH]
        h["redo"] = []
    return _write_draft(zip_path, draft)


def undo(zip_path):
    h = _hist(zip_path)
    if not h["undo"]:
        return False
    h["redo"].append(load_draft(zip_path))
    _write_draft(zip_path, h["undo"].pop())
    return True


def redo(zip_path):
    h = _hist(zip_path)
    if not h["redo"]:
        return False
    h["undo"].append(load_draft(zip_path))
    _write_draft(zip_path, h["redo"].pop())
    return True


def clear_draft(zip_path):
    try:
        os.remove(draft_path(zip_path))
        return True
    except Exception:
        return False


def history_depth(zip_path):
    h = _hist(zip_path)
    return len(h["undo"]), len(h["redo"])


def clear_history(zip_path):
    _HISTORY.pop(os.path.abspath(zip_path), None)


def _same(a, b):
    """Compare two documents in full, ignoring key order and float noise.

    It used to look at the spawn, the terrain's size and the props' positions and nothing else --
    so a sculpt, a paint stroke, a path or a colour was never a change: no unsaved dot, and no
    undo step. Everything the document holds counts now.
    """
    def norm(v):
        if isinstance(v, float):
            return round(v, 2)
        if isinstance(v, dict):
            return {k: norm(x) for k, x in v.items()
                    if k not in ("assets_dir", "level_zips") and x is not None}
        if isinstance(v, (list, tuple)):
            return [norm(x) for x in v]
        return v
    import json
    return json.dumps(norm(a or {}), sort_keys=True) == json.dumps(norm(b or {}), sort_keys=True)


def working_doc(zip_path, terrain_prim=None):
    """What the editor should SHOW: the draft if there is one, else the saved document."""
    doc = read_doc(zip_path, terrain_prim)
    draft = load_draft(zip_path)
    if draft is None:
        return doc, False
    return draft, not _same(doc, draft)


def edit_draft(zip_path, terrain_prim=None, **changes):
    """Record a change in the draft. 'spawn' and 'terrain' may be set to None to delete them."""
    doc, _ = working_doc(zip_path, terrain_prim)
    # EVERY document-level key the editor owns has to be listed here. A key that is not carried is
    # silently dropped the next time anything else is edited -- the draft is rebuilt from this dict,
    # not merged into the old one.
    draft = {"terrain": doc.get("terrain"), "spawn": doc.get("spawn"),
             "placed": list(doc.get("placed") or []),
             "zones": list(doc.get("zones") or []),
             "textures": list(doc.get("textures") or [])}
    for k, v in changes.items():
        draft[k] = v
    return save_draft(zip_path, draft)


def apply_draft(zip_path, terrain_prim=None):
    """Write the draft into the level file. One pass, whatever changed."""
    draft = load_draft(zip_path)
    if draft is None:
        return {"changed": False}
    saved = read_doc(zip_path, terrain_prim)
    did = []

    d_sp, s_sp = draft.get("spawn"), saved.get("spawn")
    if d_sp and (not s_sp or not _same({"spawn": d_sp}, {"spawn": s_sp})):
        # ON the ground, whatever the terrain has become since the spawn was placed
        set_spawn(zip_path, spawn_snap(draft.get("terrain") or saved.get("terrain"), d_sp["pos"]),
                  d_sp.get("yaw"))
        did.append("spawn")
    elif s_sp and not d_sp:
        delete_spawn(zip_path)
        did.append("spawn removed")

    d_tr, s_tr = draft.get("terrain"), saved.get("terrain")
    if s_tr and not d_tr:
        delete_terrain(zip_path)
        did.append("terrain removed")
    elif d_tr and s_tr and any(round(float(d_tr.get(k) or 0), 1) != round(float(s_tr.get(k) or 0), 1)
                               for k in ("w", "h", "d")):
        set_terrain_size(zip_path, d_tr["prim"], d_tr.get("w"), d_tr.get("d"), d_tr.get("h"))
        did.append("terrain resized")

    # Dropping a prop only RECORDS it -- writing the mesh means rewriting a 39 MB archive, which is
    # far too slow for drag and drop. They are all written here instead, in one pass.
    placed = list(draft.get("placed") or [])
    pending = [x for x in placed if not x.get("desc") and not x.get("enemy") and not x.get("entity")]
    if pending:
        import asset_library as AL
        tr = draft.get("terrain") or saved.get("terrain")
        if tr:
            # Each prop takes over its own entity, so the hosts already spoken for are passed along.
            taken = [q.get("host") for q in placed if q.get("host") is not None]
            for x in pending:
                try:
                    r = AL.place_asset(zip_path, x["assets_dir"], x["asset"], x["pos"],
                                       x["level_zips"], tr["prim"], tr["pos"],
                                       tr.get("matrix"), taken, None, x.get("yaw") or 0)
                    x["desc"] = r["desc"]
                    x["prim"] = r.get("prim")     # what the console re-registers for collision
                    x["descs"] = r.get("descs") or [r["desc"]]   # a prop is several passes
                    x["host"] = r.get("host")
                    taken.append(r.get("host"))
                    x["box"] = r["box"]
                    # Whether it ended up solid is worth keeping: collision depends on the entity
                    # the prop was handed to, so it can succeed for one prop and not the next.
                    x["matrix"] = r.get("matrix")
                    x["origin"] = r.get("origin")
                    x["solid"] = r.get("solid")
                    x["collision_note"] = r.get("collision_note")
                    x.pop("error", None)
                except Exception as e:
                    x["error"] = str(e) or "could not be written"
                x.pop("assets_dir", None)
                x.pop("level_zips", None)
            did.append("%d prop%s placed" % (len(pending), "" if len(pending) == 1 else "s"))

    # Enemies are re-applied whole every time: hosts are switched on for the ones wanted and off
    # for the rest, so moving or deleting one needs no separate bookkeeping.
    # The level's own emitters, lights and sound zones, placed the same way (entities.py).
    ent_want = [x for x in placed if x.get("entity")]
    ent_had = [x for x in (saved.get("placed") or []) if x.get("entity")]
    if ent_want or ent_had:
        import entities as EN
        done = EN.apply_entities(zip_path, ent_want, ent_had)
        placed = [x for x in placed if not x.get("entity")] + done
        if ent_want:
            did.append("%d entit%s placed" % (len(ent_want), "y" if len(ent_want) == 1 else "ies"))

    enemies = [x for x in placed if x.get("enemy")]
    had = [x for x in (saved.get("placed") or []) if x.get("enemy")]
    if enemies or had:
        tr_now = d_tr or saved.get("terrain") or {}
        done = apply_enemies(zip_path, enemies, terrain_routes(tr_now), tr_now)
        placed = [x for x in placed if not x.get("enemy")] + done
        if enemies:
            did.append("%d enem%s placed" % (len(enemies), "y" if len(enemies) == 1 else "ies"))

    doc = read_doc(zip_path, terrain_prim)
    if not d_sp:                                   # a removed spawn is a document-level fact
        doc["spawn"] = None
    # The terrain's SHAPE lives in the document: heights, paint layers, where it was moved to. The
    # mesh is generated from them when the scene is built. Clearing the draft without carrying them
    # over is what made Save throw a sculpt away while Build & Play kept it.
    if d_tr and doc.get("terrain"):
        for k in ("w", "h", "d", "pos", "cells", "heights", "layers", "material", "ground", "tint", "uv", "paths", "grass", "water", "bounds_margin", "bounds_height"):
            if d_tr.get(k) is not None:
                doc["terrain"][k] = d_tr[k]
        for k in ("alphas", "overlay"):            # the single-overlay form, superseded by layers
            if d_tr.get(k) is not None and not d_tr.get("layers"):
                doc["terrain"][k] = d_tr[k]
        if any(round(float(d_tr.get(k) or 0), 1) != round(float(saved.get("terrain", {}).get(k) or 0), 1)
               for k in ("w", "h", "d")) or d_tr.get("heights") or d_tr.get("layers"):
            if "terrain shaped" not in did and not did.count("terrain resized"):
                did.append("terrain shaped")
    # Trigger zones, re-applied whole like the enemies: boxes are claimed for the zones wanted and
    # handed back for the rest, so moving or deleting a zone needs no separate bookkeeping.
    z_want = list(draft.get("zones") or [])
    z_had = list(saved.get("zones") or [])
    if z_want or z_had:
        import triggers as TG
        z_done = TG.apply_zones(zip_path, z_want, z_had)
        doc["zones"] = z_done
        if z_want:
            did.append("%d trigger zone%s" % (len(z_want), "" if len(z_want) == 1 else "s"))
    else:
        doc["zones"] = []
    doc["placed"] = [{k: v for k, v in x.items() if k not in ("assets_dir", "level_zips")}
                     for x in placed]
    doc["textures"] = list(draft.get("textures") or [])
    save_doc(zip_path, doc)
    clear_draft(zip_path)
    clear_history(zip_path)
    return {"changed": bool(did), "did": did}


def scenes_with_drafts(root):
    """Scenes carrying unsaved work -- what a crash leaves behind."""
    return [sc for sc in list_scenes(root) if os.path.exists(draft_path(sc["path"]))]


# -- unsaved scenes -------------------------------------------------------------------------------
# A scene the editor just made is a NEW DOCUMENT, not a committed one: it exists on disk (it has to,
# it is a 39 MB archive that Build & Play needs to stage) but it has never been saved. Closing
# without saving discards it, the same way an unsaved new file is discarded.
#
# The mark is a file rather than a flag in memory precisely so a crash leaves it behind -- that is
# what makes "restore my lost work" possible at all.
def new_mark_path(zip_path):
    return zip_path + ".unsaved"


def mark_new(zip_path):
    with open(new_mark_path(zip_path), "w", encoding="utf-8") as f:
        f.write("created but never saved\n")


def is_new(zip_path):
    return os.path.exists(new_mark_path(zip_path))


def clear_new(zip_path):
    try:
        os.remove(new_mark_path(zip_path))
        return True
    except Exception:
        return False


def unsaved_scenes(root, terrain_prim=None, base_doc=None):
    """Every scene with work that would be LOST -- not merely every scene with a file beside it.

    A draft file exists as soon as the editor touches a scene, and a scene keeps its never-saved
    mark until it is saved, so both were being reported as unsaved work even when the scene still
    held exactly what it was last saved with. What counts is a real difference:

      * a draft whose contents differ from what the level already holds, or
      * a never-saved scene that differs from the base it was cloned from -- an untouched new
        level has nothing in it worth asking about.
    """
    out = []
    for sc in list_scenes(root):
        new = is_new(sc["path"])
        drafted = os.path.exists(draft_path(sc["path"]))
        if not (new or drafted):
            continue
        try:
            saved = read_doc(sc["path"], terrain_prim)
            if drafted:
                draft = load_draft(sc["path"])
                drafted = draft is not None and not _same(saved, draft)
            if new and base_doc is not None:
                new = not _same(saved, base_doc)
        except Exception:
            pass                                   # unreadable: assume it holds something
        if new or drafted:
            out.append(dict(sc, new=new, drafted=drafted))
    return out


def archive_scene_doc(zip_path):
    """Keep a scene's DOCUMENT before its working level is removed.

    The 39 MB level is a cache and is cleared freely; the little .editor.json beside it is the
    actual work -- every placed prop, every painted patch, every zone. They sat in the same folder
    and were deleted together, so clearing the cache on the way in could take a session's work with
    it when the scene had never been written out to a .mnstudio. The document is a few kilobytes,
    so it is simply copied aside first, under the scene's own name, and the clear can no longer
    lose anything.
    """
    import shutil
    d = os.path.dirname(zip_path)
    stem = os.path.splitext(os.path.basename(zip_path))[0]
    code = os.path.basename(d)
    keep = os.path.join(os.path.dirname(d), "_recovered", "%s_%s" % (code, stem))
    kept = []
    for side in (".editor.json", ".draft.json", ".unsaved"):
        src = zip_path + side
        if not os.path.isfile(src):
            continue
        try:
            os.makedirs(keep, exist_ok=True)
            shutil.copy2(src, os.path.join(keep, stem + ".zip" + side))
            kept.append(side)
        except Exception:
            pass
    return kept


def delete_scene_files(zip_path):
    """Remove a scene and everything belonging to it -- its document copied aside first."""
    d = os.path.dirname(zip_path)
    stem = os.path.splitext(os.path.basename(zip_path))[0]
    archive_scene_doc(zip_path)
    removed = 0
    for f in list(os.listdir(d)):
        if f == stem + ".zip" or f.startswith(stem + ".zip.") or f in (stem + ".WAV", stem + ".WHD"):
            try:
                os.remove(os.path.join(d, f))
                removed += 1
            except Exception:
                pass
    try:
        if not os.listdir(d):
            os.rmdir(d)
    except Exception:
        pass
    return removed


def save_scene(zip_path, terrain_prim=None):
    """Commit a scene: write any draft into the level, and stop treating it as new."""
    r = apply_draft(zip_path, terrain_prim)
    r["was_new"] = clear_new(zip_path)
    return r


def discard_scene(zip_path):
    """Throw away unsaved work. A scene that was never saved goes entirely; one that was saved
    before keeps its saved state and only loses the draft."""
    if is_new(zip_path):
        return {"deleted": True, "removed": delete_scene_files(zip_path)}
    clear_draft(zip_path)
    return {"deleted": False}


# -- scene files ----------------------------------------------------------------------------------
# Saving writes a real FILE you can keep, move and back up: <name>.mnscene, in Mod Studio's mods
# folder next to its .mnstudio mod projects.
#
# What goes in it is the DOCUMENT, not the archive. Every scene is a clone of the launcher's
# test_level plus a short list of changes (where the spawn is, whether the terrain is there, and in
# time the props placed in it), so the 39 MB level is derived, not authored -- storing it would make
# every save 39 MB of mostly identical bytes and every "save" a minute of disk. The scene file is a
# few KB, and opening one rebuilds the working level from the base.
# A scene saves as a .mnstudio project -- the same file type Mod Studio already uses for mod
# projects, so scenes and mods sit in one folder and open through the same door. A scene project
# carries a "scene" section where a model project carries layers and textures; that key is what
# tells the two apart, so listing scenes never picks up a model mod by mistake.
SCENE_EXT = ".mnstudio"
PROJECT_FORMAT = "mn-mod-studio"
PROJECT_VERSION = 1


def scene_file_path(mods_dir, name):
    return os.path.join(mods_dir, name + SCENE_EXT)


def write_scene_file(path, name, doc, code=None):
    import datetime
    import json
    payload = {"format": PROJECT_FORMAT, "version": PROJECT_VERSION,
               "savedAt": datetime.datetime.now().isoformat(timespec="seconds"),
               "kind": "scene",
               "scene": {"name": name, "code": code,
                         "doc": {"terrain": (doc or {}).get("terrain"),
                                 "spawn": (doc or {}).get("spawn"),
                                 # placed props belong to the scene as much as the ground does;
                                 # leaving them out meant saving a project quietly lost them
                                 "placed": (doc or {}).get("placed") or [],
                                 # custom textures travel INSIDE the file, as image data
                                 "textures": (doc or {}).get("textures") or []}}}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=1)
    return path


def read_scene_file(path):
    import json
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    if d.get("format") != PROJECT_FORMAT or not isinstance(d.get("scene"), dict):
        raise ValueError("%s is not a Mod Studio scene project" % os.path.basename(path))
    sc = dict(d["scene"])
    sc["savedAt"] = d.get("savedAt")
    return sc


def list_scene_files(mods_dir):
    out = []
    if not os.path.isdir(mods_dir):
        return out
    for f in sorted(os.listdir(mods_dir)):
        if not f.lower().endswith(SCENE_EXT):
            continue
        path = os.path.join(mods_dir, f)
        try:
            d = read_scene_file(path)          # a model project has no "scene" and is skipped
        except Exception:
            continue
        out.append({"name": d.get("name") or os.path.splitext(f)[0], "path": path,
                    "code": d.get("code"), "mtime": os.path.getmtime(path)})
    out.sort(key=lambda x: -x["mtime"])
    return out


def open_scene_file(path, store_dir, base_zip, terrain_prim=None):
    """Make a working level for a saved scene, rebuilding it from the base if it is not there."""
    d = read_scene_file(path)
    name = d.get("name") or os.path.splitext(os.path.basename(path))[0]
    existing = next((sc for sc in list_scenes(store_dir) if sc["name"].lower() == name.lower()),
                    None)
    if existing:
        zip_path = existing["path"]
    else:
        if not base_zip or not os.path.isfile(base_zip):
            raise ValueError("test_level is missing, so %r cannot be rebuilt" % name)
        zip_path = create_scene(store_dir, name, base_zip)["path"]

    doc = d.get("doc") or {}
    saved = read_doc(zip_path, terrain_prim)
    if not _same(saved, doc):                       # bring the level up to what was saved
        save_draft(zip_path, {"terrain": doc.get("terrain"), "spawn": doc.get("spawn"),
                              "placed": doc.get("placed") or [],
                              "textures": doc.get("textures") or []})
        apply_draft(zip_path, terrain_prim)
    clear_new(zip_path)
    return {"name": name, "path": zip_path, "rebuilt": existing is None}


# -- terrain size ---------------------------------------------------------------------------------
# The terrain is a box: 24 vertices in one chunk, plus a prim header carrying its bounding box, plus
# one record in the .oct that gives it collision. Resizing scales the VERTICES IN PLACE -- the chunk
# keeps its byte length, so no TOC entry moves and, critically, the .oct substrip array base does not
# shift (appending geometry does shift it, which silently breaks every prop's collision that was
# already there).
#
# Collision reuses the render mesh, so scaled vertices give scaled collision. What has to follow is
# the octree record, whose object AABBs are quantised as
#       q = (v - origin) * scale + 32768
# against an origin and scale stored in the record itself. Those are recomputed for the new size, so
# growth cannot run out of the 16-bit range -- at the authored size the box already used 2979..62557
# of 0..65535, so a bigger slab would have overflowed had the fields been left alone.
def _terrain_chunks(prm, prim):
    """(vertex offset, stride, count, description id) for a prim's single mesh."""
    toc, num = _prm_toc(prm)
    off = _chunk(prm, toc, prim, 64)
    if off is None:
        raise ValueError("prim %d has no header" % prim)
    w = struct.unpack_from("<16I", prm, off)
    if w[0] != PRIM_MAGIC or not w[5] or not (0 < w[6] < num):
        raise ValueError("prim %d does not look like a placeable prop" % prim)
    lo = _chunk(prm, toc, w[6], 16)
    did = struct.unpack_from("<I", prm, lo)[0]
    do = _chunk(prm, toc, did, 64)
    dw = struct.unpack_from("<16I", prm, do)
    mo = _chunk(prm, toc, dw[10], 16)
    sid = struct.unpack_from("<I", prm, mo)[0]
    so = _chunk(prm, toc, sid, 16)
    sc = struct.unpack_from("<4I", prm, so)
    vcount, vchunk = sc[0], sc[1]
    voff, vsize = struct.unpack_from("<II", prm, toc + vchunk * 16)
    stride = vsize // vcount if vcount else 0
    return {"hdr": off, "vo": voff, "stride": stride, "count": vcount, "desc": did}


def terrain_bounds(zip_path, prim):
    zf = zipfile.ZipFile(zip_path)
    try:
        prm = zf.read(next(n for n in zf.namelist() if n.lower().endswith(".prm")))
    finally:
        zf.close()
    m = _terrain_chunks(prm, prim)
    lo = [1e30] * 3
    hi = [-1e30] * 3
    for i in range(m["count"]):
        v = struct.unpack_from("<3f", prm, m["vo"] + i * m["stride"])
        for a in range(3):
            lo[a] = min(lo[a], v[a])
            hi[a] = max(hi[a], v[a])
    return {"min": [round(x, 2) for x in lo], "max": [round(x, 2) for x in hi],
            "w": round(hi[0] - lo[0], 1), "h": round(hi[1] - lo[1], 1),
            "d": round(hi[2] - lo[2], 1)}


def set_terrain_pos(zip_path, prim, pos):
    """Move the terrain's entity. Its collision is registered at the position it was BAKED at, so a
    moved slab is only solid because the console re-registers it at load -- the same treatment every
    placed prop gets."""
    import tempfile
    from PRP import PRPWriter
    entry, reader, ins = _read_prp(zip_path)
    row = next((p for p, i, pid in _bounding_blocks(ins) if pid == prim), None)
    if not row:
        raise ValueError("this scene has no terrain to move")
    for n in range(3):
        ins[row[n]].op_data = (float(pos[n]),)
    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    tmp = os.path.join(tempfile.gettempdir(), "_terr_%s.prp" % os.path.basename(zip_path))
    PRPWriter(tmp).write(reader.flags, reader.definitions, ins, reader.is_raw)
    with open(tmp, "rb") as f:
        blobs[entry] = f.read()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for name, _ in items:
            out.writestr(name, blobs[name])
    return [round(float(v), 2) for v in pos]


def terrain_world_basis(zip_path, prim):
    """The terrain's world orientation: its own matrix with its ancestors' folded in."""
    import asset_library as AL
    import scene_graph as SG
    _e, _r, ins = _read_prp(zip_path)
    objs = SG.walk(ins)
    blocks = [(p, i, pid) for p, i, pid in _bounding_blocks(ins) if pid == prim]
    if not blocks:
        return None
    pidx = blocks[0][1]                        # the PrimId instruction keys the block's matrix
    own_row = _bounding_matrices(ins).get(pidx)
    own = (AL.pose_of([ins[k].op_data[0] for k in own_row]) if own_row
           else [1, 0, 0, 0, 1, 0, 0, 0, 1])
    return AL.mat_mul(own, AL.ancestor_matrix(ins, objs, pidx))   # child first, as the engine does


def level_terrain_basis(zip_path, prim):
    """Make the terrain's world basis the IDENTITY by setting its entity's own matrix to the
    inverse of its ancestors' product.

    The grid terrain rides a prop entity taken over for its collision record, and that entity
    keeps whatever facing the level authored it with -- Farm_House_01_05 carried a 76-degree yaw,
    which through its parent chain turned the whole terrain 13.5 degrees about its centre. A flat
    slab hides that; a sculpted one puts every hill somewhere the document does not say, and a
    navmesh built from the document misses the ground by the same angle. Every stored matrix has
    determinant -1 and orthonormal rows, so the inverse is the transpose.
    """
    import asset_library as AL
    import scene_graph as SG
    import tempfile
    from PRP import PRPWriter
    entry, reader, ins = _read_prp(zip_path)
    objs = SG.walk(ins)
    blocks = [(p, i, pid) for p, i, pid in _bounding_blocks(ins) if pid == prim]
    if not blocks:
        raise ValueError("this scene has no terrain to level")
    pidx = blocks[0][1]
    own_row = _bounding_matrices(ins).get(pidx)
    if not own_row:
        raise ValueError("the terrain's entity has no facing to set")
    anc = AL.ancestor_matrix(ins, objs, pidx)
    want = AL.mat_transpose(anc)               # anc * want == I
    for k, v in zip(own_row, AL.stored_of(want)):
        ins[k].op_data = (float(v),)
    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    tmp = os.path.join(tempfile.gettempdir(), "_tbasis_%s.prp" % os.path.basename(zip_path))
    PRPWriter(tmp).write(reader.flags, reader.definitions, ins, reader.is_raw)
    with open(tmp, "rb") as f:
        blobs[entry] = f.read()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for name, _ in items:
            out.writestr(name, blobs[name])
    return [round(v, 4) for v in want]


def set_terrain_size(zip_path, prim, width, depth=None, height=None):
    """Scale the terrain to the given footprint (and optionally thickness), collision included."""
    depth = depth if depth else width
    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    prm_name = next(n for n in blobs if n.lower().endswith(".prm"))
    oct_name = next((n for n in blobs if n.lower().endswith(".oct")), None)
    prm = bytearray(blobs[prm_name])

    m = _terrain_chunks(prm, prim)
    cur = terrain_bounds(zip_path, prim)
    if cur["w"] <= 0 or cur["d"] <= 0:
        raise ValueError("the terrain has no size to scale from")
    kx = float(width) / cur["w"]
    kz = float(depth) / cur["d"]
    ky = (float(height) / cur["h"]) if (height and cur["h"] > 0) else 1.0

    # The box is symmetric about x=0 and z=0 and sits on y=0, so scaling is about those axes: the
    # top face stays where the spawn expects it unless the thickness is deliberately changed.
    lo = [1e30] * 3
    hi = [-1e30] * 3
    for i in range(m["count"]):
        at = m["vo"] + i * m["stride"]
        x, y, z = struct.unpack_from("<3f", prm, at)
        x, y, z = x * kx, y * ky, z * kz
        struct.pack_into("<3f", prm, at, x, y, z)
        for a, v in enumerate((x, y, z)):
            lo[a] = min(lo[a], v)
            hi[a] = max(hi[a], v)

    struct.pack_into("<6f", prm, m["hdr"] + 8 * 4, lo[0], lo[1], lo[2], hi[0], hi[1], hi[2])
    blobs[prm_name] = bytes(prm)

    if oct_name:
        w = struct.unpack_from("<16I", prm, m["hdr"])
        if w[7]:
            oct_ = bytearray(blobs[oct_name])
            rec = w[7] - 5
            size = struct.unpack_from("<I", oct_, rec)[0]
            obj_off = struct.unpack_from("<I", oct_, rec + 0x20)[0]
            obj_base = rec + 0x20 + obj_off
            n = (rec + size - obj_base) // 16

            origin = [(lo[a] + hi[a]) / 2.0 for a in range(3)]
            half = max(max(hi[a] - origin[a] for a in range(3)), 1e-3)
            scale = 32767.0 / half * 0.98                # margin so rounding cannot overflow
            struct.pack_into("<3f", oct_, rec + 0x08, *origin)
            struct.pack_into("<f", oct_, rec + 0x14, scale)
            struct.pack_into("<3f", oct_, rec + 0x24, *origin)
            struct.pack_into("<f", oct_, rec + 0x30, scale)

            def q(v, a):
                return max(0, min(65535, int(round((v - origin[a]) * scale + 32768))))

            for i in range(n):
                at = obj_base + i * 16
                ref = struct.unpack_from("<I", oct_, at)[0]
                struct.pack_into("<I6H", oct_, at, ref,
                                 q(lo[0], 0), q(lo[1], 1), q(lo[2], 2),
                                 q(hi[0], 0), q(hi[1], 1), q(hi[2], 2))
            blobs[oct_name] = bytes(oct_)

    import shutil
    if not os.path.exists(zip_path + ".orig"):
        shutil.copy2(zip_path, zip_path + ".orig")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for name, _ in items:
            out.writestr(name, blobs[name])
    return terrain_bounds(zip_path, prim)


# -- rebuilding a scene ---------------------------------------------------------------------------
# The working level is DERIVED: a copy of the base plus whatever the document says. Editing it in
# place works, but it accumulates -- appended chunks from props since deleted, draw lists edited and
# re-edited, materials added on top of materials. A prop that placed cleanly in a fresh scene could
# fail in one that had been worked on for a while, which is exactly the kind of bug that is not
# worth chasing when the fix is to stop accumulating.
#
# So Build & Play throws the level away and makes it again from the base, then replays the document
# onto it. The document is small and authoritative; the 39 MB level is a build artefact.
def rebuild_from_base(zip_path, base_zip):
    """Recreate a scene's level file from the base, keeping its name and folder code."""
    import shutil
    d = os.path.dirname(zip_path)
    name = os.path.splitext(os.path.basename(zip_path))[0]
    code = os.path.basename(d)
    src_code = os.path.basename(os.path.dirname(base_zip))
    src_stem = os.path.splitext(os.path.basename(base_zip))[0]

    old_dir_b = ("Locations/%s/" % src_code).encode()
    new_dir_b = ("Locations/%s/" % code).encode()
    if len(old_dir_b) != len(new_dir_b):
        raise ValueError("folder codes must be the same length")
    old_entry = "Scenes/Locations/%s/%s" % (src_code, src_stem)
    new_entry = "Scenes/Locations/%s/%s" % (code, name)

    tmp = zip_path + ".rebuild"
    zin = zipfile.ZipFile(base_zip)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if old_dir_b in data:                 # same length, so every offset survives
                    data = data.replace(old_dir_b, new_dir_b)
                nm = (new_entry + info.filename[len(old_entry):]
                      if info.filename.startswith(old_entry) else info.filename)
                zout.writestr(nm, data)
    finally:
        zin.close()
    os.replace(tmp, zip_path)

    for ext in (".WAV", ".WHD"):                      # the sound bank follows the stem
        dst = os.path.join(d, name + ext)
        if os.path.exists(dst):
            continue
        src = os.path.join(os.path.dirname(base_zip), src_stem + ext)
        if os.path.exists(src):
            try:
                os.link(src, dst)
            except Exception:
                shutil.copy2(src, dst)
    # the level is new, so nothing in it is an "edit" any more
    for suffix in (".orig",):
        if os.path.exists(zip_path + suffix):
            os.remove(zip_path + suffix)
    return zip_path


def rebuild_scene(zip_path, base_zip, assets_dir, level_zips, terrain_prim=None):
    """Make the level again from the base and replay the document onto it."""
    import level_bundle
    doc, _dirty = working_doc(zip_path, terrain_prim)
    rebuild_from_base(zip_path, base_zip)
    # Every pass below reads and writes the same 39 MB archive. Held in memory for the whole
    # rebuild it is written once at the end instead of once per pass -- the passes themselves are
    # unchanged, they simply get the cached copy when they open the file.
    with level_bundle.open_bundle(zip_path):
        return _rebuild_scene_steps(zip_path, base_zip, assets_dir, level_zips, terrain_prim, doc)


def _rebuild_scene_steps(zip_path, base_zip, assets_dir, level_zips, terrain_prim, doc):

    fresh = discover_doc(zip_path, terrain_prim)      # the base's own terrain and spawn
    steps = []

    # Hide the sky dome. Until a scene can CHOOSE a backdrop, no sky reads better than a grey one:
    # what is left is the camera's own background colour. Switching the meshes back on instead would
    # give every custom level C02's overcast clouds and castle silhouette, which is a scene setting,
    # not a default.
    try:
        n_bd = set_types(zip_path, [BACKDROP_TYPE], False)
        if n_bd:
            steps.append("backdrop hidden")
    except Exception:
        pass

    t_want, t_have = doc.get("terrain"), fresh.get("terrain")
    # THE DOCUMENT KNOWS WHICH PRIM ITS TERRAIN IS. `terrain_prim` is only a hint for discovering a
    # scene that has no document yet, and the Studio was passing the LAUNCHER's `platform_prim`
    # (14219, left over from the console's test platform) instead of the scene's own 7409. Discovery
    # then found no terrain, every terrain branch below was skipped in silence, and the level went
    # into the game with the base's ground -- the "stretched resolution terrain" instead of her
    # level. Asking again with the prim the document states costs one parse and cannot be wrong.
    if t_want and t_want.get("prim") and (not t_have or t_have.get("prim") != t_want["prim"]):
        # ALWAYS, not just when discovery came back empty: with no hint at all it falls back to
        # "the highest prim placed", which is a guess that can land on something that is not a
        # terrain at all -- and then set_terrain_size walks a chunk that has no description.
        again = discover_doc(zip_path, t_want["prim"])
        if again.get("terrain"):
            fresh, t_have = again, again["terrain"]
    if t_want and not t_have:
        steps.append("terrain NOT built: prim %s is not in this level" % t_want.get("prim"))
    # "no terrain in the document" has two meanings and they are opposites: the editor DELETED it
    # (the key is there, set to null) or we simply do not know (no key at all, e.g. a sidecar that
    # was never written). Only the first is an instruction to remove it.
    if t_have and not t_want and "terrain" not in doc:
        steps.append("terrain kept (the document does not describe one)")
    elif t_have and not t_want:
        delete_terrain(zip_path)
        steps.append("terrain removed")
        t_have = None
    elif (t_want and t_have and t_want.get("w") and t_want.get("d")
          and any(round(float(t_want.get(k) or 0), 1) != round(float(t_have.get(k) or 0), 1)
                  for k in ("w", "h", "d"))):
        # A document that does not state a size means "as the base has it", not "resize to zero".
        try:
            set_terrain_size(zip_path, t_have["prim"], t_want.get("w"), t_want.get("d"),
                             t_want.get("h"))
            steps.append("terrain resized")
        except Exception as e:
            steps.append("terrain resize failed: %s" % e)

    # A SCULPTED terrain replaces the box entirely: the document's height array is the terrain, and
    # the grid is rebuilt from it here rather than being edited in the level as you drag a brush --
    # a stroke stays in the draft, and the 23 MB archive is written once, when the scene is built.
    # EVERY scene gets the grid terrain, sculpted or not. The base level's box has no collision
    # record of its own -- the console registers it at runtime, after the level is up -- and scenes
    # standing on it crashed on load about every other time (2 of 4 launches, with and without an
    # enemy), where the grid's file-based collision loaded 4 of 4. A flat grid at the box's own
    # height looks identical and is solid from the first frame.
    if t_want and t_have and not t_want.get("heights"):
        nc = int(t_want.get("cells") or terrain_cells_for(t_want.get("w") or t_have["w"],
                                                          t_want.get("d") or t_have["d"]))
        # A NEW terrain starts flat at its own base plane -- height ZERO -- not at the 40 the base
        # level's box happened to be. The slab's depth hangs BELOW that plane, so the ground you
        # see is the top of the ground and the first downward stroke has somewhere to go.
        t_want = dict(t_want, cells=nc, h=0.0, heights=flat_heights(0.0, nc))
        if isinstance(doc.get("terrain"), dict):
            doc["terrain"]["h"] = 0.0            # so the document agrees with the ground it has
    # POOLS, before the mesh: a water patch is a hollow filled to its rim, and the hollow is part
    # of the heightfield -- so it is dug here, while the heights still belong to the document.
    if t_want and t_have and t_want.get("heights") and t_want.get("water"):
        try:
            import water as WT0
            notes = WT0.fit_pools(t_want)
            dug = [x for x in notes if x.get("dug")]
            if notes:
                steps.append("pools: %d fitted%s" % (len(notes),
                             (", %d dug" % len(dug)) if dug else ""))
        except Exception as e:
            steps.append("pools failed: %s" % e)

    if t_want and t_have and t_want.get("heights"):
        try:
            _h = t_want.get("h")
            info = install_grid_terrain(zip_path, t_want.get("w") or t_have["w"],
                                        t_want.get("d") or t_have["d"],
                                        t_have["h"] if _h is None else _h,
                                        t_want["heights"],
                                        int(t_want.get("cells") or TERRAIN_CELLS),
                                        terrain_prim,
                                        material=(t_want.get("ground") or None),
                                        layers=terrain_layers(t_want),
                                        level_zips=level_zips,
                                        tint=terrain_tint(t_want),
                                        textures=doc.get("textures") or [],
                                        uv=t_want.get("uv"),
                                        paths=t_want.get("paths") or [])
            t_have = dict(t_have, prim=info["prim"], prims=info.get("prims"))
            steps.append("terrain %dx%d in %d band%s" % (info["cells"], info["cells"],
                                                      info["bands"], "" if info["bands"] == 1 else "s"))
            if info.get("layers"):
                steps.append("terrain painted (%d %s)"
                             % (len(info["layers"]),
                                "texture" if len(info["layers"]) == 1 else "textures"))
        except Exception as e:
            steps.append("sculpt failed: %s" % e)

    if t_want and t_have and t_want.get("pos"):
        if any(round(float(t_want["pos"][k]), 1) != round(float(t_have["pos"][k]), 1)
               for k in range(3)):
            for pr in (t_have.get("prims") or [t_have["prim"]]):
                set_terrain_pos(zip_path, pr, t_want["pos"])
            steps.append("terrain moved")

    # The navmesh: enemies path on PF4 data, which the base level compiled for its OWN ground. On
    # top of our terrain that meant a samurai walking the old village heights through the air. A
    # graph generated from the heightfield replaces it, so the walkable surface IS the terrain.
    if t_want and t_have and t_want.get("heights"):
        try:
            built_doc = read_doc(zip_path, terrain_prim).get("terrain") or {}
            install_terrain_navmesh(zip_path, dict(t_have, **{k: v for k, v in
                                                    (("w", t_want.get("w")), ("d", t_want.get("d")),
                                                     ("pos", t_want.get("pos")),
                                                     ("heights", built_doc.get("heights")),
                                                     ("cells", built_doc.get("cells")))
                                                    if v is not None}))
            steps.append("navmesh")
        except Exception as e:
            steps.append("navmesh failed: %s" % e)

    # Grass: the game's scatter system pointed at the painted cells (scatter.py).
    if t_want and t_have and t_want.get("grass"):
        try:
            import scatter as SC
            built_doc = read_doc(zip_path, terrain_prim).get("terrain") or {}
            g_tr = dict(t_have, **{k: v for k, v in
                                   (("w", t_want.get("w")), ("d", t_want.get("d")),
                                    ("h", t_want.get("h")), ("pos", t_want.get("pos")),
                                    ("heights", built_doc.get("heights") or t_want.get("heights")),
                                    ("cells", built_doc.get("cells") or t_want.get("cells")))
                                   if v is not None})
            grown = SC.install_grass(zip_path, g_tr, t_want["grass"], t_have["prim"],
                                     level_zips=level_zips,
                                     cache_dir=os.path.join(assets_dir, "ground_palette"))
            bad = [g for g in grown if g.get("error")]
            steps.append("grass: %d patch%s%s" % (len(grown) - len(bad),
                                                  "" if len(grown) - len(bad) == 1 else "es",
                                                  (" (%s)" % bad[0]["error"]) if bad else ""))
        except Exception as e:
            steps.append("grass failed: %s" % e)

    # How far the level reaches. The base scene is a copy of C02, so the volume its engine calls
    # "the room you are in" is the one C02 drew around its village: past its edge the room list
    # comes back empty and the level stops being drawn (bounds.py). The terrain we build is
    # usually bigger than that, so the room is grown to cover it.
    if t_want and t_have:
        try:
            import bounds as BD
            built_doc = read_doc(zip_path, terrain_prim).get("terrain") or {}
            b_tr = dict(t_have, **{k: v for k, v in
                                   (("w", t_want.get("w")), ("d", t_want.get("d")),
                                    ("h", t_want.get("h")), ("pos", t_want.get("pos")),
                                    ("heights", built_doc.get("heights") or t_want.get("heights")))
                                   if v is not None})
            m = t_want.get("bounds_margin")
            m = 4000.0 if m is None else float(m)
            if m <= 0:
                # an escape hatch: Reach 0 leaves the level's own room trees exactly as shipped
                binfo = {"ok": False, "error": "left as the base level has them"}
            else:
                binfo = BD.set_bounds(zip_path, b_tr, t_have["prim"], margin=m,
                                      height=float(t_want.get("bounds_height") or 8000.0))
            if binfo.get("ok"):
                steps.append("bounds %.0f x %.0f" % (binfo["box"]["max"][0] - binfo["box"]["min"][0],
                                                     binfo["box"]["max"][2] - binfo["box"]["min"][2]))
            else:
                steps.append("bounds: %s" % binfo.get("error"))
        except Exception as e:
            steps.append("bounds failed: %s" % e)

    # Water and rooms: the swim volumes the base level keeps are neutralised, its rooms' inside
    # bounds switched off, and the document's water put in (water.py).
    if t_want and t_have:
        try:
            import water as WT
            wres = WT.install_water(zip_path, dict(t_have, **{k: v for k, v in
                                                              (("pos", t_want.get("pos")),) if v is not None}),
                                    t_want.get("water") or [], t_have["prim"])
            bad = [w for w in wres["waters"] if w.get("error")]
            steps.append("water: %d%s, %d room bound%s off" % (
                len(wres["waters"]) - len(bad), (" (%s)" % bad[0]["error"]) if bad else "",
                wres["bounds_off"], "" if wres["bounds_off"] == 1 else "s"))
        except Exception as e:
            steps.append("water failed: %s" % e)

    sp = doc.get("spawn")
    if sp:
        # ON the ground: the recorded height is where the spawn was DROPPED, and the terrain has
        # usually been sculpted since.
        #
        # GUARDED, like the water step above. This one used to be bare, so a spawn that could not
        # be written -- a stale instruction index after a rebuild from base -- raised straight out
        # of the rebuild and took the TERRAIN, THE PROPS AND THE ZONES with it. The level then went
        # into the game as the untouched base, which is what the author saw as "the test terrain with
        # stretch texture" instead of her level. A level with a start in the wrong place is worth
        # saying out loud; a level with nothing in it is not worth shipping over it.
        try:
            at = spawn_snap(doc.get("terrain"), sp["pos"])
            set_spawn(zip_path, at, sp.get("yaw"))
            fell = abs(float(at[1]) - float(sp["pos"][1])) if at else 0
            steps.append("spawn" + (" (put %.0f on the ground)" % fell if fell >= 1 else ""))
        except Exception as e:
            steps.append("spawn failed: %s" % e)

    placed = []
    if doc.get("placed"):
        import asset_library as AL
        doc2 = read_doc(zip_path, terrain_prim)
        tr = doc2.get("terrain")
        taken = []
        moves = []                                 # props whose ground had moved under them
        for x in doc["placed"]:
            entry = {k: v for k, v in x.items()
                     if k not in ("desc", "descs", "host", "assets_dir", "level_zips",
                                  "solid", "collision_note", "error")}
            if x.get("enemy") or x.get("entity") or x.get("breakable"):
                # Enemies, entities and breakables are applied by their own code below, but the
                # ground moves under them just the same -- seven samurai stood 40 units up in her
                # level for exactly this reason.
                if tr:
                    at, moved, g_now = prop_follow_ground(tr, x)
                    if g_now is not None:
                        entry["ground"] = round(float(g_now), 2)   # or the move repeats next time
                    if moved:
                        entry["pos"] = at
                        moves.append((x.get("name") or "a prop", moved))
                placed.append(entry)               # applied together, below
                continue
            if tr:
                try:
                    # ON the ground it was dropped on, wherever that ground is now.
                    at, moved, g_now = prop_follow_ground(tr, x)
                    if g_now is not None:
                        # RECORD IT. Without this the same difference is applied on every build and
                        # the prop walks downwards until it is under the terrain.
                        entry["ground"] = round(float(g_now), 2)
                    if moved:
                        entry["pos"] = at
                        moves.append((x.get("name") or "a prop", moved))
                    r = AL.place_asset(zip_path, assets_dir, x["asset"], at, level_zips,
                                       tr["prim"], tr["pos"], tr.get("matrix"), taken, None,
                                       x.get("yaw") or 0)
                    entry["desc"] = r["desc"]
                    entry["prim"] = r.get("prim")
                    entry["descs"] = r.get("descs") or [r["desc"]]
                    entry["host"] = r.get("host")
                    taken.append(r.get("host"))
                    entry["box"] = r["box"]
                    entry["matrix"] = r.get("matrix")
                    entry["origin"] = r.get("origin")
                    entry["solid"] = r.get("solid")
                    entry["collision_note"] = r.get("collision_note")
                except Exception as e:
                    entry["error"] = str(e)
            placed.append(entry)
        if moves:
            steps.append("%d prop%s put back on the ground (%s)" % (
                len(moves), "" if len(moves) == 1 else "s",
                ", ".join("%s %+.0f" % (n, d) for n, d in moves[:4])))
        # Breakables before the rest: a dropped barrel claims one of the level's own container
        # groups (breakables.py) rather than being built as a prop, so it never goes near
        # place_asset -- its mesh, its collision and its ShotActivate wiring are already there.
        brk_want = [x for x in placed if x.get("breakable")]
        # A breakable whose meshes come from the library needs to be told where the library and the
        # levels are, the same way a placed prop is -- the document does not carry either.
        for _b in brk_want:
            if _b.get("whole_asset"):
                _b["assets_dir"] = assets_dir
                _b["level_zips"] = level_zips
        if brk_want:
            import breakables as BK
            done = BK.apply_breakables(zip_path, brk_want, None)
            placed = [x for x in placed if not x.get("breakable")] + done
            steps.append("%d breakable%s" % (len(done), "" if len(done) == 1 else "s"))
        ent_want = [x for x in placed if x.get("entity")]
        if ent_want:
            import entities as EN
            done = EN.apply_entities(zip_path, ent_want, None)
            placed = [x for x in placed if not x.get("entity")] + done
            steps.append("%d entit%s" % (len(done), "y" if len(done) == 1 else "ies"))
        enemies = [x for x in placed if x.get("enemy")]
        if enemies:
            tr_now = dict(tr or {}, **{k: v for k, v in (doc.get("terrain") or {}).items()
                                       if k in ("heights", "cells", "paths", "w", "d", "h", "pos")})
            done = apply_enemies(zip_path, enemies, terrain_routes(tr_now), tr_now)
            placed = [x for x in placed if not x.get("enemy")] + done
            steps.append("%d enem%s" % (len(done), "y" if len(done) == 1 else "ies"))
        nprops = len([x for x in placed if not x.get("enemy") and not x.get("entity")
                      and not x.get("breakable")])
        steps.append("%d prop%s" % (nprops, "" if nprops == 1 else "s"))

    # Trigger zones last: a zone fires SQUADS by name, and the squads only exist once the enemies
    # above have claimed their hosts.
    zones = list(doc.get("zones") or [])
    if zones:
        try:
            import triggers as TG
            zones = TG.apply_zones(zip_path, zones, None)
            bad = [z for z in zones if z.get("error")]
            nbox = sum(len(z.get("hosts") or []) for z in zones)
            steps.append("%d trigger zone%s (%d box%s)%s"
                         % (len(zones) - len(bad), "" if len(zones) - len(bad) == 1 else "s",
                            nbox, "" if nbox == 1 else "es",
                            (" -- %s" % bad[0]["error"]) if bad else ""))
            # Say plainly what happened to each attached video. The engine plays Bink and nothing
            # else, so a zone pointing at an .mp4 is wired up but silent until that is converted --
            # which is worth reading in the build log rather than discovering in game.
            for z in zones:
                v = z.get("video") or {}
                f = str(v.get("file") or "")
                if f:
                    steps.append("%s: %s kept with the zone, not played yet"
                                 % (z.get("name"), os.path.basename(f)))
        except Exception as e:
            steps.append("trigger zones failed: %s" % e)

    out = read_doc(zip_path, terrain_prim)
    out["spawn"] = doc.get("spawn")
    if not doc.get("terrain"):
        out["terrain"] = None
    elif out.get("terrain"):
        # POS as well as size: the document is read back from the saved sidecar, which still holds
        # where the terrain was before this build moved it.
        for k in ("w", "h", "d", "pos", "layers", "alphas", "overlay", "ground", "tint", "uv", "paths",
                  "grass", "water", "bounds_margin", "bounds_height", "heights", "cells"):
            v = doc["terrain"].get(k)
            if v is None:
                continue
            if k in ("heights", "cells") and out["terrain"].get("heights"):
                continue                           # the build decided these; keep its answer
            # rounded, so the document reads back identical to what the file holds
            out["terrain"][k] = ([round(float(x), 2) for x in v] if k == "pos"
                                 else v)
    out["placed"] = placed
    out["zones"] = zones if doc.get("zones") else []
    out["textures"] = list(doc.get("textures") or [])
    save_doc(zip_path, out)
    clear_draft(zip_path)
    return {"steps": steps, "placed": len(placed)}


# -- a terrain you can sculpt ---------------------------------------------------------------------
# The original terrain is a BOX: 24 vertices, 12 triangles, one material. Nothing can be sculpted or
# painted on 12 triangles, so a sculptable terrain is a heightfield -- a grid of quads whose corner
# heights are the thing you edit.
#
# The vertex format is copied exactly from the box the base level already carries (stride 40):
#     +0x00 position (3 floats)
#     +0x0c packed normal-ish field, constant across the box
#     +0x10 vertex colour BGRA -- the ALPHA byte here is what blends an overlay texture over the
#           base one, which is how this engine paints ground. 255 on a base pass.
#     +0x14 u, v (2 floats)
#     +0x1c two more packed fields, then 0xcdcdcdcd padding
#
# Triangle ORDER matters: collision covers whole 32-triangle strips, and only as many strips as the
# prim's octree record has object slots. The walkable TOP is emitted first so the strips that do
# exist are spent on the surface you stand on rather than on a skirt you never touch.
TERRAIN_STRIDE = 40
TERRAIN_CELLS = 32                    # 32x32 quads: 2048 top triangles = 64 collision strips
# The game has no "terrain thickness": its ground is a sculpted surface, and what looks like depth is
# the landscape's own rise and fall -- C02's grass spans 819 units of Y, its dirt-grass 3037. A
# floating slab needs real depth to read as ground rather than as paper, so this is the default.
TERRAIN_THICKNESS = 800.0


# The game's ground grass is a 2x2 WHITE texture times the vertex colour: C01's 13443 grass vertices
# average this olive green. A terrain left at the template's white vertices is white grass.
GRASS_TINT = (75, 93, 33)


def _terrain_vertex(pos, uv, tmpl, alpha=None, rgb=None):
    """One vertex in the level's own layout, with only position, UV and blend weight changed.

    The vertex colour sits at +0x10 as BGRA, and its ALPHA is the terrain blend weight: that is how
    the shipped levels paint one ground texture over another -- not per-pixel, per corner.
    """
    row = bytearray(tmpl)
    struct.pack_into("<3f", row, 0x00, float(pos[0]), float(pos[1]), float(pos[2]))
    struct.pack_into("<2f", row, 0x14, float(uv[0]), float(uv[1]))
    if alpha is not None:
        row[0x13] = max(0, min(255, int(round(alpha))))
    if rgb is not None:                          # BGRA
        row[0x10] = max(0, min(255, int(rgb[2])))
        row[0x11] = max(0, min(255, int(rgb[1])))
        row[0x12] = max(0, min(255, int(rgb[0])))
    return bytes(row)


DEFAULT_TILES = 8.0


def texture_dims(tex, txid):
    """(width, height) of a .TEX entry by TXID, from its header alone (stored transposed)."""
    import extract_game_assets as X
    for mag in X._TEX_MAGICS:
        pos = 0
        while True:
            i = tex.find(mag, pos)
            if i < 0:
                break
            pos = i + 8
            if struct.unpack_from("<I", tex, i + 8)[0] == txid:
                wh = struct.unpack_from("<I", tex, i + 12)[0]
                return (wh >> 16) or 1, (wh & 0xFFFF) or 1
    return 1, 1


DEFAULT_TILE_UNITS = 400.0                      # C01's ground repeats every ~376 units


def uv_mapping(cells, tiles=DEFAULT_TILES, rot=0.0, aspect=1.0, w=None, tile=None):
    """(ix, iz) -> (u, v) for a grid corner: `tiles` repeats across the terrain, turned by `rot`
    degrees about the centre, with V scaled by the texture's aspect so its texels stay square --
    a 256x128 path tile was being stretched to a square before this."""
    import math
    n = float(cells)
    a = math.radians(float(rot or 0))
    c, sn = math.cos(a), math.sin(a)
    # Repeats are set by a WORLD tile size when the footprint is known: a texture that repeated
    # 8 times over a 5000 terrain repeated 8 times over a mountain too, and read as no texture.
    if w:
        t = float(w) / float(tile or DEFAULT_TILE_UNITS)
    else:
        t = float(tiles or DEFAULT_TILES)

    def f(ix, iz):
        fx, fz = ix / n - 0.5, iz / n - 0.5
        ru, rv = fx * c - fz * sn, fx * sn + fz * c
        return (ru * t + t / 2.0, (rv * t + t / 2.0) * float(aspect or 1.0))
    return f


def terrain_grid_mesh(w, d, h, heights=None, cells=TERRAIN_CELLS, tmpl=None, alphas=None,
                      rgb=None, uvmap=None, rows=None):
    """Build a heightfield slab. -> (vertexBytes, indexBytes, bbox, cells).

    `heights` is (cells+1)^2 values, row-major in Z then X, each the height of that grid corner
    above the slab's base. None means flat at `h`.

    `alphas` is the same shape: the per-corner blend weight for a painted overlay pass. None leaves
    whatever the level's own vertex template carries, which is what an unpainted terrain wants.
    """
    if tmpl is None:
        tmpl = b"\x00" * TERRAIN_STRIDE
    n = int(cells)
    hw, hd = w / 2.0, d / 2.0
    side = n + 1
    if not heights:
        heights = [float(h)] * (side * side)
    uvmap = uvmap or uv_mapping(n)
    # A BAND is a run of grid rows; the terrain is built as several, one per collision host, so a
    # big terrain keeps its polygon density instead of stretching one host's 64 strips over it.
    r0, r1 = (rows if rows else (0, n))            # cell rows [r0, r1)
    nrows = r1 - r0                                # cells in Z
    vrows = nrows + 1                              # vertex rows

    verts = bytearray()
    for iz in range(r0, r1 + 1):
        for ix in range(side):
            x = -hw + w * (ix / float(n))
            z = -hd + d * (iz / float(n))
            y = float(heights[iz * side + ix])
            a = None if alphas is None else alphas[iz * side + ix]
            verts += _terrain_vertex((x, y, z), uvmap(ix, iz), tmpl, a, rgb)
    base_count = side * vrows

    # The underside, which also decides HOW DEEP YOU CAN DIG. It used to sit at 0 -- the same plane
    # the default surface stands 40 units above -- so a valley could only ever be 40 units deep
    # before the brush hit the bottom of the slab. It now hangs a full TERRAIN_THICKNESS below the
    # lowest point of the surface, which is both room to carve and a slab that reads as ground
    # rather than as paper from the side.
    floor_y = min(0.0, min(heights)) - TERRAIN_THICKNESS
    for iz in range(r0, r1 + 1):
        for ix in range(side):
            x = -hw + w * (ix / float(n))
            z = -hd + d * (iz / float(n))
            # The underside never wants the overlay: a painted patch is on the ground you walk on.
            a = None if alphas is None else 0
            verts += _terrain_vertex((x, floor_y, z), uvmap(ix, iz), tmpl, a, rgb)

    # WINDING, read off the box terrain rather than guessed: its top face is CLOCKWISE seen from
    # above. Wound the other way the surface faces down, and you look straight through the ground.
    tris = []
    for iz in range(nrows):                      # TOP first: these are the strips worth spending
        for ix in range(n):
            a = iz * side + ix
            b = a + 1
            c = a + side
            e = c + 1
            tris += [(a, b, c), (b, e, c)]
    off = base_count
    for iz in range(nrows):                      # underside, facing the other way
        for ix in range(n):
            a = off + iz * side + ix
            b = a + 1
            c = a + side
            e = c + 1
            tris += [(a, c, b), (b, c, e)]
    if r0 == 0:                                  # skirt along the near Z edge (terrain edge only)
        for ix in range(n):
            a, b = ix, ix + 1
            tris += [(a, b, off + a), (b, off + b, off + a)]
    if r1 == n:                                  # and the far one
        for ix in range(n):
            a2, b2 = nrows * side + ix, nrows * side + ix + 1
            tris += [(b2, a2, off + a2), (b2, off + a2, off + b2)]
    for iz in range(nrows):                      # and the two X edges
        a, b = iz * side, (iz + 1) * side
        tris += [(b, a, off + a), (b, off + a, off + b)]
        a2, b2 = iz * side + n, (iz + 1) * side + n
        tris += [(a2, b2, off + a2), (b2, off + b2, off + a2)]

    # The first u16 is 1 in every shipped mesh in the game -- over a thousand of them, without
    # exception. The hand-baked box terrain carries 0 and survives, but 36 indices read the wrong way
    # is harmless where 13056 are not, so match the shipped data rather than the one odd prop.
    idx = bytearray(struct.pack("<HH", 1, len(tris) * 3))
    for t in tris:
        idx += struct.pack("<3H", *t)
    # Every chunk in these files has a 16-ALIGNED size -- the box terrain's 36 indices occupy 76
    # bytes and its chunk is 80. Ours came out at 26116 and the level would not load.
    while len(idx) % 16:
        idx += bytes([0])
    while len(verts) % 16:
        verts += bytes([0])

    lo = [-hw, min(min(heights), 0.0), -hd]
    hi = [hw, max(max(heights), 0.0), hd]
    return bytes(verts), bytes(idx), lo + hi, n


def flat_heights(h, cells=TERRAIN_CELLS):
    side = int(cells) + 1
    return [float(h)] * (side * side)


# What the ground is MADE OF, not just what it looks like: the material decides the footstep and
# impact sounds too, which is why a terrain left on the base level's Wood_Bamboo rang like a tree.
# These are the ground materials the base level already carries, most terrain-like first -- and the
# same list a texture brush would choose from.
GROUND_PREFS = ("plant_grass_white_all", "dirt_ground_01", "dirt_path_02",
                "stone_cobbles", "stone_basic_01")


def ground_materials(zip_path):
    """[(index, name)] -- ground materials in this level usable on the terrain's vertex layout."""
    import asset_library as AL
    import sword_material_split as SM
    prm, mat, _tex = AL._level_blobs(zip_path)
    pool = set(AL._stride_materials(prm, TERRAIN_STRIDE))
    want = ("dirt", "grass", "ground", "mud", "sand", "gravel", "stone", "rock", "path")
    tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
    out = []
    for i, v in enumerate(tbl):
        if not v or i not in pool:
            continue
        m = SM.mat_material(mat, i)
        nm = (m or {}).get("name") or ""
        low = nm.lower()
        if any(k in low for k in want) and "_alpha_" not in low and not low.startswith("_"):
            out.append((i, nm))
    return out


def _overlay_from_blobs(prm, mat):
    import asset_library as AL
    import sword_material_split as SM
    pool = set(AL._stride_materials(prm, TERRAIN_STRIDE))
    tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
    out = []
    for i, v in enumerate(tbl):
        if not v or i not in pool:
            continue
        nm = (SM.mat_material(mat, i) or {}).get("name") or ""
        if "_alpha_" in nm.lower() and not nm.startswith("_"):
            out.append((i, nm))
    return out


def _ground_from_blobs(prm, mat):
    import asset_library as AL
    import sword_material_split as SM
    pool = set(AL._stride_materials(prm, TERRAIN_STRIDE))
    want = ("dirt", "grass", "ground", "mud", "sand", "gravel", "stone", "rock", "path")
    tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
    out = []
    for i, v in enumerate(tbl):
        if not v or i not in pool:
            continue
        m = SM.mat_material(mat, i)
        nm = (m or {}).get("name") or ""
        low = nm.lower()
        if any(k in low for k in want) and "_alpha_" not in low and not low.startswith("_"):
            out.append((i, nm))
    return out


def default_ground_material_from(prm, mat):
    mats = _ground_from_blobs(prm, mat)
    for pref in GROUND_PREFS:
        for i, nm in mats:
            if nm.lower().rsplit("/", 1)[-1].startswith(pref):
                return i
    return mats[0][0] if mats else None


def overlay_materials(zip_path):
    """[(index, name)] -- the level's "_Alpha_" ground materials, the ones meant to be painted ON.

    A base ground pass is opaque; the pass above it is one of these, and its vertex-colour alpha is
    what fades it in. So the palette for a paint brush is exactly this list, and it is per level --
    a material index means nothing outside the level whose table holds it.
    """
    import asset_library as AL
    import sword_material_split as SM
    prm, mat, _tex = AL._level_blobs(zip_path)
    pool = set(AL._stride_materials(prm, TERRAIN_STRIDE))
    tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
    out = []
    for i, v in enumerate(tbl):
        if not v or i not in pool:
            continue
        nm = (SM.mat_material(mat, i) or {}).get("name") or ""
        if "_alpha_" in nm.lower() and not nm.startswith("_"):
            out.append((i, nm))
    return out


GROUND_WORDS = ("dirt", "grass", "ground", "mud", "sand", "gravel", "stone", "rock", "path",
                "snow", "moss", "soil", "earth", "pebble", "cobble", "lava", "tile", "ice")
NOT_GROUND = ("backdrop", "_ps3", "_360", "armor", "magic_", "snowball", "lod", "roof",
              "mushroom", "pine", "flower", "leaf", "tombstone", "wather", "boundingwall",
              "statue", "signpost", "lamp", "stairs", "trim", "shrine", "ricehouse", "plaster",
              "wood_", "ceramic")


def texture_stem(short):
    """What a ground texture is called regardless of which material wears it:
    Dirt_Ground_01_Crack_ALL and Dirt_Ground_01_Crack_Alpha_ALL are one texture."""
    import re as _re
    st = _re.sub(r"_alpha", "", short, flags=_re.I)
    st = _re.sub(r"_(all|ml|solid|noalpha|alphaopaque|transonopaque)$", "", st, flags=_re.I)
    st = _re.sub(r"_(all|ml)$", "", st, flags=_re.I)
    return st


def ground_catalogue(level_zips, cache_dir):
    """Every paintable ground texture in the GAME, not just this scene's.

    -> {"overlay": [entry], "base": [entry]}, entry = {name, level (zip stem), index, txid, bytes}.
    One entry per texture name, taken from the level whose copy of it is largest (the same name can
    be a real 256x128 tile in one level and a 2x2 tint in another). A scene only has 11 of the 23
    overlay textures the game ships; anything else is imported into it when it is used.
    Cached beside the asset library: the scan opens 22 levels and takes a while.
    """
    import asset_library as AL
    import sword_material_split as SM
    import json
    stems = sorted(os.path.splitext(os.path.basename(z))[0] for z in level_zips)
    cache = os.path.join(cache_dir, "ground_palette.json")
    try:
        with open(cache, encoding="utf-8") as fh:
            d = json.load(fh)
        if d.get("levels") == stems:
            return d
    except Exception:
        pass
    best = {"overlay": {}, "base": {}}
    presets = {"overlay": {}, "base": {}}         # name -> [{level, rgb}] across the levels
    for z in level_zips:
        try:
            prm, mat, tex = AL._level_blobs(z)
            pool = set(AL._stride_materials(prm, TERRAIN_STRIDE))
            tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
            sizes = {e[4]: e[3] for e in SM.tex_entries(tex)}      # txid -> byte size
            tints = _material_vertex_tints(prm)                    # material -> mean RGB
        except Exception:
            continue
        stem = os.path.splitext(os.path.basename(z))[0]
        for i, v in enumerate(tbl):
            if not v or i not in pool:
                continue
            nm = (SM.mat_material(mat, i) or {}).get("name") or ""
            low = nm.lower()
            short = nm.split("/")[-1]
            if not short or low.startswith("_") or any(k in low for k in NOT_GROUND):
                continue
            kind = "overlay" if "_alpha_" in low else (
                "base" if any(k in low for k in GROUND_WORDS) else None)
            if not kind:
                continue
            txid = AL._diffuse_txid(mat, i)
            if not txid:
                continue
            size = sizes.get(txid, 0)
            rgb = tints.get(i)
            if rgb:
                lst = presets[kind].setdefault(short, [])
                if not any(max(abs(a - b) for a, b in zip(p["rgb"], rgb)) < 12 for p in lst):
                    lst.append({"level": stem, "rgb": rgb})   # one preset per distinct colour
            cur = best[kind].get(short)
            if cur is None or size > cur["bytes"]:
                best[kind][short] = {"name": short, "level": stem, "index": i,
                                     "txid": int(txid), "bytes": int(size),
                                     # the colour the artists painted under this texture: most
                                     # ground textures are neutral and the hue is vertex colour
                                     "tint": tints.get(i) or [255, 255, 255]}
    for kind in ("overlay", "base"):
        for nm, e in best[kind].items():
            e["tints"] = presets[kind].get(nm, [])
    # One list of TEXTURES. A texture that ships only as an opaque ground can still be painted
    # with, and one that ships only as an "_Alpha_" overlay can still be the ground: the build
    # imports the picture under a material of whichever kind is asked for.
    merged = {}
    for kind in ("base", "overlay"):
        for e in best[kind].values():
            stem = texture_stem(e["name"])
            m = merged.setdefault(stem, {"name": stem, "kinds": {}, "tints": []})
            m["kinds"][kind] = {"short": e["name"], "level": e["level"], "index": e["index"],
                                "txid": e["txid"], "tint": e["tint"]}
            for t in [{"level": e["level"], "rgb": e["tint"]}] + e["tints"]:
                if not any(max(abs(a - b) for a, b in zip(p["rgb"], t["rgb"])) < 12
                           for p in m["tints"]):
                    m["tints"].append(t)
    for m in merged.values():
        src = m["kinds"].get("base") or m["kinds"]["overlay"]
        m.update({"level": src["level"], "index": src["index"], "txid": src["txid"],
                  "tint": src["tint"]})
    out = {"levels": stems,
           "overlay": sorted(best["overlay"].values(), key=lambda e: e["name"].lower()),
           "base": sorted(best["base"].values(), key=lambda e: e["name"].lower()),
           "all": sorted(merged.values(), key=lambda e: e["name"].lower())}
    try:
        os.makedirs(cache_dir, exist_ok=True)
        with open(cache, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=1)
    except Exception:
        pass
    return out


def _material_vertex_tints(prm, per_mesh=400):
    """{materialIndex: [r, g, b]} -- mean vertex colour of the stride-40 meshes drawn with it."""
    toc, num = _prm_toc(prm)
    acc = {}
    for i in range(num):
        off, sz, _f, _g = struct.unpack_from("<4I", prm, toc + i * 16)
        if sz != 64 or off + 64 > len(prm):
            continue
        w = struct.unpack_from("<16I", prm, off)
        if (w[0] >> 16) != 8 or not w[10] or w[10] >= num:
            continue
        try:
            mroff, msz, _a, _b = struct.unpack_from("<4I", prm, toc + w[10] * 16)
            sc = struct.unpack_from("<4I", prm, mroff)
            sdoff, ssz, _c, _d = struct.unpack_from("<4I", prm, toc + sc[0] * 16)
            s4 = struct.unpack_from("<4I", prm, sdoff)
            vcount, vchunk = s4[0], s4[1]
            if not vcount or vchunk >= num:
                continue
            voff, vsz, _e, _h = struct.unpack_from("<4I", prm, toc + vchunk * 16)
            if vsz // vcount != TERRAIN_STRIDE:
                continue
        except Exception:
            continue
        mi = w[4] >> 16
        a = acc.setdefault(mi, [0, 0, 0, 0])
        step = max(1, vcount // per_mesh)
        for k in range(0, vcount, step):
            b, g, r = prm[voff + k * TERRAIN_STRIDE + 0x10:voff + k * TERRAIN_STRIDE + 0x13]
            a[0] += r
            a[1] += g
            a[2] += b
            a[3] += 1
    return {mi: [v[0] // v[3], v[1] // v[3], v[2] // v[3]] for mi, v in acc.items() if v[3]}


# -- custom textures --------------------------------------------------------------------------------
# A custom texture is an IMAGE the user chose, kept in the document as PNG data (so it travels inside
# the .mnstudio) and encoded into the level's .TEX at build time. There is no writer for a .TEX
# entry from scratch; instead a local DXT1 entry of the right size is cloned and every mip level's
# pixels are overwritten -- DXT1 sizes are fixed by the dimensions, so the entry's layout does not
# change. That is the same in-place patch Tools/import_tex.py proved on the sword texture.
CUSTOM_TEX_SIZE = 256


def _encode_dxt1(px, w, h):
    import struct as _st

    def c565(r, g, b):
        return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
    out = bytearray()
    for by in range(0, h, 4):
        for bx in range(0, w, 4):
            cols = [px[min(bx + i, w - 1), min(by + j, h - 1)][:3] for j in range(4) for i in range(4)]
            lum = [0.299 * r + 0.587 * g + 0.114 * b for r, g, b in cols]
            lo = cols[lum.index(min(lum))]
            hi = cols[lum.index(max(lum))]
            c0, c1 = c565(*hi), c565(*lo)
            if c0 == c1:
                out += _st.pack("<HHI", c0, c1 if c0 else 1, 0)
                continue
            if c0 < c1:
                c0, c1 = c1, c0
                hi, lo = lo, hi
            pal = [hi, lo, tuple((2 * a + b) // 3 for a, b in zip(hi, lo)),
                   tuple((a + 2 * b) // 3 for a, b in zip(hi, lo))]
            bits = 0
            for k, c in enumerate(cols):
                d = [sum((a - b) ** 2 for a, b in zip(c, p)) for p in pal]
                bits |= d.index(min(d)) << (2 * k)
            out += _st.pack("<HHI", c0, c1, bits)
    return bytes(out)


def _dxt1_template_entry(tex, size=CUSTOM_TEX_SIZE):
    """A local DXT1 entry blob of size x size, with (start, pixel offset) -- the shape to clone."""
    import sword_material_split as SM
    for e in SM.tex_entries(tex):
        _ord, magic, start, esize, _txid, _name = e
        if tex[magic:magic + 8] != b"1TXD1TXD":
            continue
        wh = struct.unpack_from("<I", tex, magic + 12)[0]
        if (wh & 0xFFFF) != size or (wh >> 16) != size:
            continue
        nu = tex.index(b"\0", magic + 32)
        if struct.unpack_from("<I", tex, nu + 1)[0] != size * size // 2:
            continue
        return bytes(tex[start:start + esize]), nu + 1 - start
    return None, None


def custom_texture_blob(tex, png_bytes):
    """A .TEX entry carrying the user's image, ready for tex_insert_entry."""
    from PIL import Image
    import io as _io
    blob, ps = _dxt1_template_entry(tex)
    if blob is None:
        raise ValueError("this level has no %dx%d DXT1 texture to model a custom one on"
                         % (CUSTOM_TEX_SIZE, CUSTOM_TEX_SIZE))
    src = Image.open(_io.BytesIO(png_bytes)).convert("RGBA")
    data = bytearray(blob)
    p, w, h = ps, CUSTOM_TEX_SIZE, CUSTOM_TEX_SIZE
    while p + 4 <= len(data):
        sz = struct.unpack_from("<I", data, p)[0]
        if sz != max(1, w // 4) * max(1, h // 4) * 8 or sz < 8:
            break
        im = src.resize((w, h), Image.LANCZOS)
        data[p + 4:p + 4 + sz] = _encode_dxt1(im.load(), w, h)
        p += 4 + sz
        if w == 1 and h == 1:
            break
        w, h = max(1, w // 2), max(1, h // 2)
    return bytes(data)


def _local_material_by_name(mat, prm, short):
    """A material index in THIS level whose name ends with `short`, or None."""
    import asset_library as AL
    import sword_material_split as SM
    pool = set(AL._stride_materials(prm, TERRAIN_STRIDE))
    tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
    for i, v in enumerate(tbl):
        if v and i in pool and ((SM.mat_material(mat, i) or {}).get("name") or "").split("/")[-1] == short:
            return i
    return None


def resolve_ground_material(prm, mat, tex, want, kind, level_zips, textures=None):
    """A material index for `want` in the level held by (mat, tex), importing it if it is not
    there. -> (mat, tex, index). `want` is an int (already local), a name, or a catalogue entry.

    A material index only means anything inside the level whose table holds it, and a rebuilt
    scene starts from the base every time, so imported materials are resolved by NAME on each
    build and appended fresh: the texture goes into the .TEX under a new TXID and a LOCAL material
    of the same kind is cloned onto it, so an overlay keeps a real overlay's blend state.
    """
    import asset_library as AL
    if isinstance(want, int):
        return mat, tex, want
    entry = want if isinstance(want, dict) else None
    short = (entry or {}).get("name") if entry else str(want)
    if entry and entry.get("custom"):
        import base64
        import asset_library as AL
        rec = next((t for t in (textures or []) if t.get("name") == short), None)
        if not rec or not rec.get("png"):
            raise ValueError("custom texture %s is not in this scene" % short)
        label = "Locations/All_Levels/Custom/" + short + ("_Alpha_ALL" if kind == "overlay" else "_ALL")
        local = _local_material_by_name(mat, prm, label.split("/")[-1])
        if local is not None:
            return mat, tex, local
        png = base64.b64decode(rec["png"].split(",", 1)[-1])
        blob = custom_texture_blob(tex, png)
        donors = ([i for i, _n in _overlay_from_blobs(prm, mat)] if kind == "overlay"
                  else [i for i, _n in _ground_from_blobs(prm, mat)])
        if not donors:
            raise ValueError("this level has no %s material to clone" % kind)
        donor = donors[0]
        if kind == "base":
            pref = default_ground_material_from(prm, mat)
            donor = pref if pref is not None else donor
        import sword_material_split as SM
        ents = SM.tex_entries(tex)
        used_tx = max([e[4] for e in ents] + list(SM.mat_used_txids(mat) or {0}))
        new_txid = used_tx + 1
        tex = AL.tex_insert_entry(tex, blob, new_txid)
        tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
        new_idx = max(i for i, v in enumerate(tbl) if v) + 1
        mat = SM.mat_clone_material(mat, donor, new_idx, new_txid, label)[0]
        return mat, tex, new_idx
    if entry and entry.get("kinds"):
        k = entry["kinds"].get(kind)
        if k:                                       # shipped in this kind somewhere
            local = _local_material_by_name(mat, prm, k["short"])
            if local is not None:
                return mat, tex, local
            entry = dict(entry, level=k["level"], index=k["index"], txid=k["txid"],
                         name=k["short"])
            short = k["short"]
        else:                                       # only the other kind exists: same picture,
            other = entry["kinds"].get("base") or entry["kinds"].get("overlay")   # new material
            short = entry["name"] + ("_Alpha_ALL" if kind == "overlay" else "_ALL")
            local = _local_material_by_name(mat, prm, short)
            if local is not None:
                return mat, tex, local
            entry = dict(entry, level=other["level"], index=other["index"], txid=other["txid"],
                         name=short)
    local = _local_material_by_name(mat, prm, short)
    if local is not None:
        return mat, tex, local
    if not entry or not entry.get("level"):
        raise ValueError("%s is not in this level and has no source to import it from" % short)
    src = next((z for z in level_zips
                if os.path.splitext(os.path.basename(z))[0].lower() == str(entry["level"]).lower()),
               None)
    if not src:
        raise ValueError("source level %s for %s is not installed" % (entry["level"], short))
    _sprm, _smat, stex = AL._level_blobs(src)
    donors = ([i for i, _n in _overlay_from_blobs(prm, mat)] if kind == "overlay"
              else [i for i, _n in _ground_from_blobs(prm, mat)])
    if not donors:
        raise ValueError("this level has no %s material to clone" % kind)
    donor = donors[0]
    if kind == "base":
        pref = default_ground_material_from(prm, mat)
        donor = pref if pref is not None else donor
    # The PICTURE may already be in this level under another material (the ground kind of a
    # texture wanted as paint, say). Then no texture is copied at all: a local material of the
    # wanted kind is cloned onto the local texture. Copying it again gave the .TEX two entries
    # with one name, which is not something the engine's texture registry was built for.
    _blob, src_name = AL._src_tex_blob(stex, int(entry["txid"]))
    local_tx = _local_txid_by_name(tex, src_name) if src_name else None
    if local_tx is not None:
        import sword_material_split as SM
        tbl = struct.unpack_from("<2048I", mat, SM.mat_table_offset(mat))
        new_idx = max(i for i, v in enumerate(tbl) if v) + 1
        mat = SM.mat_clone_material(mat, donor, new_idx, local_tx,
                                    "Locations/All_Levels/Imported/" + short)[0]
        return mat, tex, new_idx
    tex, mat, idx = AL.import_material(tex, mat, stex, int(entry["txid"]), donor,
                                       "Locations/All_Levels/Imported/" + short)
    return mat, tex, idx


def _local_txid_by_name(tex, name):
    """The TXID of a texture entry in this level with exactly this name, or None."""
    import extract_game_assets as X
    for mag in X._TEX_MAGICS:
        pos = 0
        while True:
            i = tex.find(mag, pos)
            if i < 0:
                break
            pos = i + 8
            try:
                nu = tex.index(bytes([0]), i + 32)
            except ValueError:
                continue
            if tex[i + 32:nu].decode("latin-1", "replace") == name:
                return struct.unpack_from("<I", tex, i + 8)[0]
    return None


def material_thumbnails(zip_path, indices, size=256, cache_dir=None):
    """{materialIndex: PNG bytes} -- the diffuse texture of each material, at most `size` across.

    Decoding a level's .TEX is slow enough to notice, so results are cached beside the scene, keyed
    by the archive's timestamp: a palette that has not changed is read straight back.
    """
    import asset_library as AL
    from PIL import Image
    import io as _io
    cache_dir = cache_dir or os.path.join(os.path.dirname(zip_path), ".palette")
    stamp = "%s_%d" % (os.path.splitext(os.path.basename(zip_path))[0], int(os.path.getmtime(zip_path)))
    out = {}
    want = []
    for i in indices:
        f = os.path.join(cache_dir, "%s_%d_%d.png" % (stamp, int(i), size))
        if os.path.isfile(f):
            with open(f, "rb") as fh:
                out[int(i)] = fh.read()
        else:
            want.append(int(i))
    if not want:
        return out
    _prm, mat, tex = AL._level_blobs(zip_path)
    os.makedirs(cache_dir, exist_ok=True)
    for old in os.listdir(cache_dir):                  # one stamp's worth of cache per level
        if old.startswith(stamp.split("_")[0] + "_") and not old.startswith(stamp):
            try:
                os.remove(os.path.join(cache_dir, old))
            except OSError:
                pass
    for i in want:
        txid = AL._diffuse_txid(mat, i)
        if not txid:
            continue
        tmp = os.path.join(cache_dir, "~%d.png" % i)
        try:
            if not AL._texture_png(tex, txid, tmp):
                continue
            im = Image.open(tmp).convert("RGB")
            if max(im.size) > size:
                im = im.resize((size, size) if im.width == im.height else
                               (max(1, im.width * size // max(im.size)),
                                max(1, im.height * size // max(im.size))), Image.LANCZOS)
            buf = _io.BytesIO()
            im.save(buf, "PNG")
            out[i] = buf.getvalue()
            with open(os.path.join(cache_dir, "%s_%d_%d.png" % (stamp, i, size)), "wb") as fh:
                fh.write(out[i])
        except Exception:
            continue
        finally:
            if os.path.isfile(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    return out


def default_ground_material(zip_path):
    """The most terrain-like ground material this level has, or None."""
    mats = ground_materials(zip_path)
    for pref in GROUND_PREFS:
        for i, nm in mats:
            if nm.lower().rsplit("/", 1)[-1].startswith(pref):
                return i
    return mats[0][0] if mats else None


def terrain_overlay_mesh(w, d, heights, cells, tmpl, alphas, rgb=None, uvmap=None, rows=None):
    """The painted pass: ONLY the grid cells a stroke actually touched. -> (verts, idx, vcount).

    Measured against C01 rather than assumed: all 71 of its two-pass ground prims give the "_Alpha_"
    pass its own smaller vertex chunk covering just the blended patch, never a transparent copy of
    the whole surface. Following that keeps a fully-clear sheet off the top of the terrain.
    """
    n = int(cells)
    side = n + 1
    hw, hd = w / 2.0, d / 2.0
    uvmap = uvmap or uv_mapping(n)
    verts = bytearray()
    tris = []
    seen = {}

    def vid(ix, iz):
        k = (ix, iz)
        if k not in seen:
            seen[k] = len(seen)
            x = -hw + w * (ix / float(n))
            z = -hd + d * (iz / float(n))
            verts.extend(_terrain_vertex((x, float(heights[iz * side + ix]), z),
                                         uvmap(ix, iz), tmpl, alphas[iz * side + ix], rgb))
        return seen[k]

    r0, r1 = (rows if rows else (0, n))
    for iz in range(r0, r1):
        for ix in range(n):
            corners = (iz * side + ix, iz * side + ix + 1,
                       (iz + 1) * side + ix, (iz + 1) * side + ix + 1)
            if max(alphas[c] for c in corners) <= 0:
                continue
            a, b = vid(ix, iz), vid(ix + 1, iz)
            c2, e = vid(ix, iz + 1), vid(ix + 1, iz + 1)
            tris += [(a, b, c2), (b, e, c2)]        # the top winding, same as the base pass
    if not tris:
        return None
    idx = bytearray(struct.pack("<HH", 1, len(tris) * 3))
    for t in tris:
        idx += struct.pack("<3H", *t)
    while len(idx) % 16:
        idx += bytes([0])
    while len(verts) % 16:
        verts += bytes([0])
    return bytes(verts), bytes(idx), len(seen)


MAX_PAINT_LAYERS = 6
# Polygon density, measured on the shipped ground: C01 30 triangles per 1000x1000, C02 15, C08 16,
# C10 57. The 32x32 grid on a 5000 terrain is 82; a terrain that grows keeps at least the village's.
TARGET_TRIS_PER_MU2 = 30.0
MAX_TERRAIN_CELLS = 112


def terrain_cells_for(w, d, cap=MAX_TERRAIN_CELLS):
    """Grid cells per side for a footprint: never below 32, denser than C01 beyond that."""
    import math
    area = float(w) * float(d) / 1e6
    n = int(math.ceil(math.sqrt(max(1.0, area * TARGET_TRIS_PER_MU2 / 2.0))))
    return max(TERRAIN_CELLS, min(int(cap), n))


def terrain_bands(n, hosts):
    """Split n grid rows across collision hosts: [(host, row0, row1)] largest hosts first.

    A strip is 32 triangles = 16 cells, so a host with S strips carries S*16//n rows. The bands
    are contiguous runs of rows, each its own mesh, prim, record and entity.
    """
    order = sorted(hosts, key=lambda h: -h["objects"])
    out = []
    row = 0
    for h in order:
        if row >= n:
            break
        rows = min(n - row, max(0, (h["objects"] * 32) // (2 * n)))
        if rows <= 0:
            continue
        out.append((h, row, row + rows))
        row += rows
    if row < n:
        raise ValueError("this scene's collision hosts can carry %d of %d terrain rows" % (row, n))
    return out


def resample_field(field, cells, old_w, old_d, new_w, new_d, fill=0.0, new_cells=None):
    """Re-grid a per-corner field so what was on the ground STAYS where it is in the world.

    The grid is a fixed (cells+1)^2 no matter the footprint, so a resize would otherwise stretch
    the whole shape -- and every painted stroke -- to the new size. Instead each new corner reads
    the old field at the same WORLD position (bilinear), and corners outside the old footprint get
    `fill`: a bigger terrain gains flat, unpainted ground round the edge; a smaller one is cropped.
    The terrain is centred, so the extension grows evenly on every side.
    """
    n = int(cells)
    side = n + 1
    m = int(new_cells or n)                        # the grid may change resolution too
    mside = m + 1
    if not field or len(field) != side * side:
        return field
    if abs(old_w - new_w) < 1e-6 and abs(old_d - new_d) < 1e-6 and m == n:
        return list(field)
    out = []
    for iz in range(mside):
        for ix in range(mside):
            x = -new_w / 2.0 + new_w * (ix / float(m))
            z = -new_d / 2.0 + new_d * (iz / float(m))
            u = (x + old_w / 2.0) / old_w * n          # position in the OLD grid
            v = (z + old_d / 2.0) / old_d * n
            if u < -1e-6 or u > n + 1e-6 or v < -1e-6 or v > n + 1e-6:
                out.append(fill)
                continue
            u = min(max(u, 0.0), float(n))
            v = min(max(v, 0.0), float(n))
            ix0 = min(int(u), n - 1)
            iz0 = min(int(v), n - 1)
            tx, tz = u - ix0, v - iz0
            a = field[iz0 * side + ix0]
            b = field[iz0 * side + ix0 + 1]
            c = field[(iz0 + 1) * side + ix0]
            d = field[(iz0 + 1) * side + ix0 + 1]
            out.append((a + (b - a) * tx) + ((c + (d - c) * tx) - (a + (b - a) * tx)) * tz)
    return out


def resize_terrain_doc(tr, new_w=None, new_d=None):
    """Apply a footprint change to a terrain document, keeping its shape and paint in place.

    The grid also changes resolution with the footprint, so a bigger terrain has more polygons
    rather than the same 32x32 stretched over it."""
    old_w, old_d = float(tr.get("w") or 0), float(tr.get("d") or 0)
    nw = float(new_w) if new_w is not None else old_w
    nd = float(new_d) if new_d is not None else old_d
    cells = int(tr.get("cells") or 0)
    new_cells = terrain_cells_for(nw, nd)
    if cells and old_w and old_d and tr.get("heights"):
        tr["heights"] = [round(float(v), 2) for v in
                         resample_field(tr["heights"], cells, old_w, old_d, nw, nd, 0.0, new_cells)]
        layers = []
        for l in terrain_layers(tr):
            al = resample_field(l["alphas"], cells, old_w, old_d, nw, nd, 0.0, new_cells)
            al = [max(0, min(255, int(round(v)))) for v in al]
            if any(a > 0 for a in al):
                layers.append(dict(l, alphas=al))
        tr["layers"] = layers
        tr["cells"] = new_cells
        tr.pop("alphas", None)
        tr.pop("overlay", None)
    tr["w"], tr["d"] = round(nw, 1), round(nd, 1)
    return tr


def install_terrain_navmesh(zip_path, tr):
    """Give the level a PF4 navmesh that covers the terrain, replacing the base level's."""
    import asset_library as AL
    import scene_graph as SG
    import pf4
    n = int(tr.get("cells") or TERRAIN_CELLS)
    heights = tr.get("heights") or flat_heights(tr.get("h") or 0.0, n)
    rec = pf4.terrain_navmesh(float(tr["w"]), float(tr["d"]), [float(v) for v in tr["pos"]],
                              heights, n)
    gms, slack = SG.gms_decompress(AL._level_gms(zip_path))
    gms = pf4.install_navmesh(gms, rec)
    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    blobs[next(nm for nm in blobs if nm.lower().endswith(".gms"))] = SG.gms_compress(gms, slack)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for name, _ in items:
            out.writestr(name, blobs[name])
    return {"components": len(rec["component"]), "vertices": len(rec["vertex"])}


def terrain_tint(tr):
    """The terrain's vertex colour: what the user set, else green for a tint-texture ground."""
    t = tr.get("tint")
    if t and len(t) == 3:
        return [int(v) for v in t]
    g = tr.get("ground")
    if isinstance(g, dict) and g.get("tint") and len(g["tint"]) == 3:
        return [int(v) for v in g["tint"]]
    gname = (g.get("name") if isinstance(g, dict) else str(g or "")).lower()
    if not gname or "_white" in gname:
        return list(GRASS_TINT)
    return [255, 255, 255]


def terrain_layers(tr):
    """A terrain's paint layers in draw order -- [{material, alphas}] -- oldest underneath.

    One layer per texture: switching the brush to another texture must not re-skin what is already
    on the ground, which is exactly what a single shared overlay pass did. C01 has prims with 95
    passes, so a handful of extra ones is well inside what the format expects.
    """
    out = []
    for l in (tr.get("layers") or []):
        if (l.get("material") is None and not l.get("name")) or not l.get("alphas"):
            continue
        row = {"material": (int(l["material"]) if l.get("material") is not None else None),
               "alphas": [int(a) for a in l["alphas"]]}
        for k in ("name", "source", "tint", "uv"):
            if l.get(k):
                row[k] = l[k]
        out.append(row)
    if not out and tr.get("overlay") is not None and tr.get("alphas"):
        # the single-overlay form this started as, so a draft written before layers still opens
        out.append({"material": int(tr["overlay"]), "alphas": [int(a) for a in tr["alphas"]]})
    return out[:MAX_PAINT_LAYERS]


# -- paths: a textured ribbon that follows a drawn line -----------------------------------------
# A path texture is directional, so tiling it on the grid never reads as a path. This is what the
# shipped levels do instead: a ribbon mesh along the route with U running along it and V across,
# drawn as one more overlay pass on the terrain prim. The line is smoothed (Catmull-Rom, a fixed
# number of steps per segment so the viewer and the build agree), draped on the heightfield using
# the same triangle split as the mesh, and feathered: the inner strip is opaque, the outer edge
# fades to nothing, so it blends into the ground like the painted patches do.
PATH_STEPS = 8


def path_samples(points, steps=PATH_STEPS):
    """Smooth (x, z) polyline -> list of (x, z, tx, tz) samples with unit tangents."""
    import math
    pts = [(float(p[0]), float(p[1])) for p in points]
    if len(pts) < 2:
        return []
    if len(pts) == 2:
        out = []
        (x0, z0), (x1, z1) = pts
        for k in range(steps + 1):
            t = k / float(steps)
            out.append((x0 + (x1 - x0) * t, z0 + (z1 - z0) * t))
    else:
        ext = [pts[0]] + pts + [pts[-1]]
        out = []
        for i in range(1, len(ext) - 2):
            p0, p1, p2, p3 = ext[i - 1], ext[i], ext[i + 1], ext[i + 2]
            last = (i == len(ext) - 3)
            for k in range(steps + (1 if last else 0)):
                t = k / float(steps)
                t2, t3 = t * t, t * t * t
                x = 0.5 * ((2 * p1[0]) + (-p0[0] + p2[0]) * t + (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2
                           + (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3)
                z = 0.5 * ((2 * p1[1]) + (-p0[1] + p2[1]) * t + (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2
                           + (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3)
                out.append((x, z))
    res = []
    for i, (x, z) in enumerate(out):
        a = out[max(0, i - 1)]
        b = out[min(len(out) - 1, i + 1)]
        tx, tz = b[0] - a[0], b[1] - a[1]
        L_ = math.hypot(tx, tz) or 1.0
        res.append((x, z, tx / L_, tz / L_))
    return res


def terrain_height_local(heights, cells, w, d, lx, lz):
    """Height of the terrain mesh at a LOCAL (x, z): the same two triangles per cell the mesh has."""
    n = int(cells)
    side = n + 1
    u = (lx + w / 2.0) / w * n
    v = (lz + d / 2.0) / d * n
    u = min(max(u, 0.0), n - 1e-6)
    v = min(max(v, 0.0), n - 1e-6)
    ix, iz = int(u), int(v)
    fx, fz = u - ix, v - iz

    def H(a, b):
        return float(heights[b * side + a])
    if fx + fz <= 1.0:
        return H(ix, iz) + (H(ix + 1, iz) - H(ix, iz)) * fx + (H(ix, iz + 1) - H(ix, iz)) * fz
    return (H(ix + 1, iz + 1) + (H(ix, iz + 1) - H(ix + 1, iz + 1)) * (1 - fx)
            + (H(ix + 1, iz) - H(ix + 1, iz + 1)) * (1 - fz))


def path_ribbon_mesh(path, heights, cells, w, d, pos, tmpl, rgb=None, aspect=2.0, lift=1.5):
    """A path record -> (vertexBytes, indexBytes, vcount) in the terrain's LOCAL space, or None."""
    import math
    pts = [(float(p[0]) - pos[0], float(p[1]) - pos[2]) for p in (path.get("points") or [])]
    samples = path_samples(pts)
    if len(samples) < 2:
        return None
    width = float(path.get("width") or 300.0)
    feather = min(0.95, max(0.0, float(path.get("feather") if path.get("feather") is not None else 0.35)))
    tile = float(path.get("tile") or (width * aspect))   # world length of one texture repeat
    half, inner = width / 2.0, width / 2.0 * (1.0 - feather)
    verts = bytearray()
    dist = 0.0
    prev = None
    for (x, z, tx, tz) in samples:
        if prev is not None:
            dist += math.hypot(x - prev[0], z - prev[1])
        prev = (x, z)
        nx, nz = -tz, tx                              # left-hand normal in (x, z)
        u = dist / tile
        for (off, alpha, v) in ((-half, 0, 0.0), (-inner, 255, feather / 2.0),
                                (inner, 255, 1.0 - feather / 2.0), (half, 0, 1.0)):
            px, pz = x + nx * off, z + nz * off
            px = min(max(px, -w / 2.0), w / 2.0)
            pz = min(max(pz, -d / 2.0), d / 2.0)
            py = terrain_height_local(heights, cells, w, d, px, pz) + lift
            verts += _terrain_vertex((px, py, pz), (u, v), tmpl, alpha, rgb)
    tris = []
    for i in range(len(samples) - 1):
        a = i * 4
        b = a + 4
        for k in range(3):
            # the terrain's top goes (origin, +u, +v); across is +v and along is +u here, so the
            # order is (origin, along, across) -- the other way round drew nothing in game
            tris += [(a + k, b + k, a + k + 1), (b + k, b + k + 1, a + k + 1)]
    idx = bytearray(struct.pack("<HH", 1, len(tris) * 3))
    for t in tris:
        idx += struct.pack("<3H", *t)
    while len(idx) % 16:
        idx += bytes([0])
    while len(verts) % 16:
        verts += bytes([0])
    return bytes(verts), bytes(idx), len(samples) * 4


def install_grid_terrain(zip_path, w, d, h, heights=None, cells=TERRAIN_CELLS, terrain_prim=None,
                         reuse_mesh=False, material=None, layers=None, level_zips=None,
                         tint=None, textures=None, uv=None, paths=None):
    """Replace the terrain with a sculptable heightfield. -> {prim, cells, verts, tris, strips}.

    The mesh is appended, but the PRIM is taken over from one the level's collision was compiled
    with -- an appended prim is never queried for collision, and a terrain that is not solid is not
    a terrain. It has to be one whose record has enough object slots to cover the top surface: each
    slot is 32 triangles, so a 32x32 grid needs 64 of them.
    """
    import asset_library as AL
    prm, _mat, _tex = AL._level_blobs(zip_path)
    toc, num = _prm_toc(prm)
    doc = read_doc(zip_path, terrain_prim)
    tr = doc.get("terrain")
    if not tr:
        raise ValueError("this scene has no terrain to replace")
    # Materials are resolved by NAME and imported from other levels when the scene lacks them;
    # the .mat/.tex written back below carry whatever that added.
    mat0, tex0 = _mat, _tex
    if material is not None and not isinstance(material, int):
        _mat, _tex, material = resolve_ground_material(prm, _mat, _tex, material, "base",
                                                       level_zips or [], textures)
    resolved_layers = []
    for l in (layers or []):
        want = l.get("source") or l.get("name") or l.get("material")
        if want is None:
            continue
        if isinstance(want, dict):
            want = dict(want, name=l.get("name") or want.get("name"))
        _mat, _tex, idx = resolve_ground_material(prm, _mat, _tex, want, "overlay",
                                                  level_zips or [], textures)
        resolved_layers.append(dict(l, material=idx))
    layers = resolved_layers
    resolved_paths = []
    for pth in (paths or []):
        want = pth.get("source") or pth.get("name")
        if pth.get("kind") == "route" or not want or len(pth.get("points") or []) < 2:
            continue
        if isinstance(want, dict):
            want = dict(want, name=pth.get("name") or want.get("name"))
        _mat, _tex, idx = resolve_ground_material(prm, _mat, _tex, want, "overlay",
                                                  level_zips or [], textures)
        resolved_paths.append(dict(pth, material=idx))
    old = AL.prop_parts(prm, mat0, tr["prim"])
    if not old:
        raise ValueError("the terrain's mesh could not be read")
    tmpl = old[0]["verts"][:TERRAIN_STRIDE]           # keep the level's own vertex layout
    import scene_graph as SG

    # The collision hosts, largest first, and the grid size the footprint wants -- reduced only if
    # the hosts cannot carry it. The heightfield is resampled to whatever is decided.
    hosts = [c for c in AL.free_hosts(zip_path, tr["prim"], tr["pos"])
             if c["sole_user"] and c["objects"] > 0]
    # Where the collision compiler thinks each host IS. A taken-over prim is only a candidate for
    # static collision while the box in the level's bound trees still covers it, so the box has to
    # be moved along with the geom -- and that box can only be matched before anything is rewritten.
    import oct_trees as OT
    prm0 = prm
    _e0, _r0, ins0 = _read_prp(zip_path)
    mats0 = _bounding_matrices(ins0)
    authored = {}
    for c in hosts:
        try:
            authored[c["prim_idx"]] = OT.world_box(ins0, c["pos_idx"], c["prim_idx"], prm0,
                                                   c["prim"], mats0)
        except Exception:
            pass
    capacity_cells = sum(c["objects"] for c in hosts) * 16
    # never below what the footprint deserves: a document that grew keeps its 32 otherwise
    n = max(int(cells or TERRAIN_CELLS), terrain_cells_for(w, d))
    if n * n > capacity_cells:
        import math
        n = max(8, int(math.sqrt(capacity_cells)))
    if heights and len(heights) != (n + 1) * (n + 1):
        src_n = int(round(len(heights) ** 0.5)) - 1
        heights = resample_field(heights, src_n, w, d, w, d, 0.0, n)
        for l in layers:
            if len(l["alphas"]) != (n + 1) * (n + 1):
                l["alphas"] = [max(0, min(255, int(round(v)))) for v in
                               resample_field(l["alphas"], src_n, w, d, w, d, 0.0, n)]
    heights = heights or flat_heights(h, n)
    bands = terrain_bands(n, hosts)

    base_material = (material if material is not None
                     else (default_ground_material(zip_path) or old[0]["material"]))
    m_for_dims = base_material if isinstance(base_material, int) else None
    aspect = 1.0
    if m_for_dims is not None:
        tw, th = texture_dims(_tex, AL._diffuse_txid(_mat, m_for_dims) or 0)
        aspect = tw / float(th)
    uvb = uv or {}
    base_uv = uv_mapping(n, uvb.get("tiles"), uvb.get("rot"), aspect, w=w, tile=uvb.get("tile"))
    paint = [l for l in (layers or []) if any(a > 0 for a in l["alphas"])][:MAX_PAINT_LAYERS]
    layer_uv = {}
    layer_rgb = {}
    for layer in paint:
        src = layer.get("source") or {}
        layer_rgb[id(layer)] = (layer.get("tint") if layer.get("tint") and len(layer["tint"]) == 3 else
                                (tint if "_white" in str(layer.get("name") or "").lower()
                                 else (src.get("tint") if isinstance(src, dict) and src.get("tint") else None)))
        tw, th = texture_dims(_tex, AL._diffuse_txid(_mat, int(layer["material"])) or 0)
        luv = layer.get("uv") or {}
        layer_uv[id(layer)] = uv_mapping(n, luv.get("tiles"), luv.get("rot"), tw / float(th),
                                         w=w, tile=luv.get("tile"))

    def part_from(verts, idx, vcount, material, collision):
        return {"verts": verts, "idx": idx, "vcount": vcount, "stride": TERRAIN_STRIDE,
                # sidecar field 2 is 0 on the box but NEVER 0 on any of the 48 shipped meshes over
                # 1500 vertices, so it is not "leave it blank" for a mesh this size.
                "words": list(old[0]["words"]), "sidecar": (vcount, 0, vcount, 0),
                "material": material, "name": old[0].get("name"), "txid": old[0].get("txid"),
                "collision": collision, "desc": old[0].get("desc")}

    oct_ = AL._level_oct(zip_path)
    painted = list(paint)
    built = []                                       # (host, bbox, passes, tris)
    total_verts = total_tris = 0
    for bi, (host, r0, r1) in enumerate(bands):
        verts, idx, _bb, _n = terrain_grid_mesh(w, d, h, heights, n, tmpl, rgb=tint,
                                                uvmap=base_uv, rows=(r0, r1))
        vcount = len(verts) // TERRAIN_STRIDE
        parts = [part_from(verts, idx, vcount, base_material, True)]
        for layer in paint:
            made = terrain_overlay_mesh(w, d, heights, n, tmpl, layer["alphas"],
                                        rgb=layer_rgb[id(layer)], uvmap=layer_uv[id(layer)],
                                        rows=(r0, r1))
            if made:
                ov, oidx, ovc = made
                parts.append(part_from(ov, oidx, ovc, int(layer["material"]), False))
        if bi == 0:                                  # paths ride the first band's prim
            for pth in resolved_paths:
                tw, th = texture_dims(_tex, AL._diffuse_txid(_mat, int(pth["material"])) or 0)
                src = pth.get("source") or {}
                prgb = (pth.get("tint") if pth.get("tint") and len(pth["tint"]) == 3 else
                        (src.get("tint") if isinstance(src, dict) and src.get("tint") else None))
                made = path_ribbon_mesh(pth, heights, n, w, d, [float(v) for v in tr["pos"]],
                                        tmpl, rgb=prgb, aspect=tw / float(th))
                if made:
                    rv, ri, rc = made
                    parts.append(part_from(rv, ri, rc, int(pth["material"]), False))
                    painted.append(pth)
        # the band's own bounds, from its vertices
        lo = [1e30] * 3
        hi = [-1e30] * 3
        for q in parts:
            for p3 in AL.positions(q):
                for a in range(3):
                    lo[a] = min(lo[a], p3[a])
                    hi[a] = max(hi[a], p3[a])
        # THE BOX MUST CONTAIN THE MESH. The engine derives a geom's centre and size from this box
        # (ZSTDOBJ::CalcCenSize) and the collision world is registered from it, so a box that stops
        # short of the geometry is not a cosmetic error -- it is a level that crashes on load. The
        # skirt therefore goes in, and the document's own `h` (read_doc prefers the sidecar) is what
        # keeps the terrain's height from drifting; only discover_doc reads it off this box.
        bbox = lo + hi
        prm, ids = AL.append_prop_chunks(prm, parts, lambda q: q["material"], None)
        po = _chunk(prm, _prm_toc(prm)[0], host["prim"], 64)
        buf = bytearray(prm)
        struct.pack_into("<I", buf, po + 5 * 4, len(parts))
        struct.pack_into("<I", buf, po + 6 * 4, ids["list"])
        struct.pack_into("<6f", buf, po + 8 * 4, *bbox)
        prm = bytes(buf)
        w7 = struct.unpack_from("<16I", prm, po)[7]
        prm, oct_ = AL.take_over_collision(prm, oct_, host["prim"], ids["descs"][0], w7)
        built.append((host, bbox, len(parts), struct.unpack_from("<H", idx, 2)[0] // 3))
        total_verts += vcount
        total_tris += struct.unpack_from("<H", idx, 2)[0] // 3

    # THE STATIC WORLD. Each band rides a prim the level's collision was compiled with, and the
    # bound trees still hold that prim's authored box; until it is moved, the engine never offers
    # the band as a collision candidate and the ground is solid only because the dev console
    # re-registers it at load. Moving the box is what makes the terrain solid from the FILE.
    static_moved = []
    try:
        groups = OT.walk(oct_, OT.first_record(prm))
        for host, bbox, _np, _nt in built:
            was = authored.get(host["prim_idx"])
            if not was:
                continue
            now = [float(tr["pos"][a]) + bbox[a] for a in range(3)] + \
                  [float(tr["pos"][a]) + bbox[3 + a] for a in range(3)]
            oct_, done = OT.relocate(oct_, groups, was, now)
            static_moved.extend(done)
    except Exception as e:
        print("static collision trees: %s" % e)

    zf = zipfile.ZipFile(zip_path)
    items = [(i.filename, zf.read(i.filename)) for i in zf.infolist()]
    zf.close()
    blobs = dict(items)
    blobs[next(nm for nm in blobs if nm.lower().endswith(".prm"))] = prm
    blobs[next(nm for nm in blobs if nm.lower().endswith(".oct"))] = bytes(oct_)
    if _mat is not mat0:
        blobs[next(nm for nm in blobs if nm.lower().endswith(".mat"))] = _mat
    if _tex is not tex0:
        blobs[next(nm for nm in blobs if nm.lower().endswith(".tex"))] = _tex

    # SWITCH EVERY HOST ENTITY ON, with the control word of the entity that was drawing the
    # terrain, and put each at the terrain's position. Without this the old box is blanked and
    # nothing replaces it: the hijacked entities are among the many an emptied scene leaves off.
    entry, reader, ins = _read_prp(zip_path)
    gms_body, slack = SG.gms_decompress(AL._level_gms(zip_path))
    objs = SG.walk(ins)
    old_i = next((i for _p, i, pid in _bounding_blocks(ins) if pid == tr["prim"]), None)
    want_ctl = None
    if old_i is not None:
        orec = SG.owner_object(objs, old_i)
        if orec is not None:
            want_ctl = SG.read_field(gms_body, orec[0] - 1, SG.CONTROL_OFF)
    for host, _bb, _np, _nt in built:
        hrec = SG.owner_object(objs, host["prim_idx"])
        if hrec is not None:
            he = hrec[0] - 1
            if want_ctl:
                SG.write_field(gms_body, he, SG.CONTROL_OFF, want_ctl)
            else:
                SG.set_active(gms_body, he, True)
            SG.write_field(gms_body, he, SG.PRIMITIVE_OFF, host["prim"])
        ins[host["prim_idx"]].op_data = host["prim"]
        for k2 in range(3):
            ins[host["pos_idx"][k2]].op_data = (float(tr["pos"][k2]),)
        # the host keeps the facing it was authored with; cancel it so the band sits straight
        mats = _bounding_matrices(ins)
        row = mats.get(host["prim_idx"])
        if row:
            anc = AL.ancestor_matrix(ins, objs, host["prim_idx"])
            for k2, v in zip(row, AL.stored_of(AL.mat_transpose(anc))):
                ins[k2].op_data = (float(v),)
    blobs[next(nm for nm in blobs if nm.lower().endswith(".gms"))] = SG.gms_compress(gms_body, slack)
    if old_i is not None and old_i not in [b[0]["prim_idx"] for b in built]:
        ins[old_i].op_data = 0                       # the old box is no longer anything
    import tempfile
    from PRP import PRPWriter
    tmp = os.path.join(tempfile.gettempdir(), "_grid_%s.prp" % os.path.basename(zip_path))
    PRPWriter(tmp).write(reader.flags, reader.definitions, ins, reader.is_raw)
    with open(tmp, "rb") as f:
        blobs[entry] = f.read()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for name, _ in items:
            out.writestr(name, blobs[name])
    # The DOCUMENT has to learn the new prims too. Without this the scene still names the old box,
    # so a rebuild looks for the wrong mesh and Build & Play sends the wrong prim to be registered
    # for collision -- the terrain renders and is walked through.
    first = built[0][0]
    doc2 = read_doc(zip_path, terrain_prim)
    if doc2.get("terrain"):
        doc2["terrain"]["prim"] = first["prim"]
        doc2["terrain"]["prims"] = [b[0]["prim"] for b in built]
        doc2["terrain"]["cells"] = n
        doc2["terrain"]["heights"] = [round(float(x), 2) for x in heights]
        if painted:
            doc2["terrain"]["layers"] = [l for l in painted if "points" not in l]
            doc2["terrain"].pop("alphas", None)     # the single-overlay form is gone once rebuilt
            doc2["terrain"].pop("overlay", None)
        save_doc(zip_path, doc2)
    return {"prim": first["prim"], "prims": [b[0]["prim"] for b in built], "cells": n,
            "bands": len(built), "verts": total_verts, "material": base_material,
            "static": static_moved,
            "tris": total_tris, "passes": sum(b[2] for b in built),
            "layers": [l["material"] for l in painted if "points" not in l],
            "strips": sum(-(-b[3] // AL.TRIS_PER_STRIP) for b in built)}