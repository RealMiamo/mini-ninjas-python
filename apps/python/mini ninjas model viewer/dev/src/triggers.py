"""Trigger zones -- the boxes that notice the player walk in and switch something on.

A trigger is not an entity type of its own. The GMS calls it a **ZBoxPrimitive** (0x2000E1), which
is only a volume: a rotation, a position and three HALF extents. What makes that volume a trigger is
a PRP **controller** hung on it, exactly the way a breakable's loot is an `ItemChest` controller:

    TriggerBox_WakeOuter                      ZBoxPrimitive, switched OFF
      controller "TriggerBox"
        9 bools, Int32 0xFFFFFFFF, 3 bools    what counts as entering (left as the level has them)
        Container{0}
        'eTGS_AllInside'                      the test: everyone inside
        Bool True
        Container{6}                          -- THE TARGET LIST --
        'ROOT\\AI!Enemies!06_BridgeFight!Squad_ArchersCliff'
        ... five more

So a zone is: claim one of these boxes, move it, resize it, write the ROOT paths it should fire, and
switch it on. The base level ships 31 of them, all deactivated -- the same supply the enemies and the
breakables draw from, and the same rules apply: nothing can be created, because the GMS entity table
and the PRP blocks are index-paired.

A controller, though, is NOT an object in that pairing -- `scene_graph.walk` numbers objects only, and
controllers live in a section of their own. That is what makes a zone's target list rewritable (the
list is a Container whose count travels with it) and what will let a VideoPlayer be added later
without touching the entity table.

One zone can be several boxes: the author plots points the way the water tool lays a shoreline, and each
point becomes a box of the zone's size, joined to the next by the editor's red line. Walking into any
box of the zone fires every target the zone names.
"""
import level_editor as LE

ZONE_TYPE = 0x2000E1                 # ZBoxPrimitive
TRIGGER_CTL = "TriggerBox"

# -- playing a video when the player walks in ----------------------------------------------------
# C01 does this with THREE boxes and no new entity type, and a custom level can do exactly the same
# because a controller is not an object in the GMS/PRP pairing:
#
#   TriggerBox_...        the zone          -> targets the activator
#   Activator_...         AIDWrapper        -> sends 'CutSequence_Start' to the player, starts OFF
#   ...!MoviePlayer       VideoPlayer       -> 'Movies/C01_FutoHug', 'FULL', switched ON
#
# Activating the AIDWrapper is what sends the message; the VideoPlayer box is on from the start and
# waits for it. That is why the chain is three boxes and not two -- a box that is merely switched on
# does not play anything (C01's own MoviePlayer boxes are on while the level loads and stay quiet).
#
# The engine plays BINK only: ZBaseVideo rejects anything else outright ("Not a Bink file"), and the
# name is stored WITHOUT the extension, as a game-relative path.
VIDEO_CTL = "VideoPlayer"
ACTIVATOR_CTL = "AIDWrapper"
# BOTH of C01's video players carry this beside the player: ZSetZDefine tagging the object
# 'MoviePlayer'. A ZDefine is a named handle other systems look an object up by, so a player that
# is not tagged may be a player nothing can find -- which is what "the HUD goes away and no video
# appears" looks like. Copied because the authored data has it, not because its reader is known.
ZDEFINE_CTL = "ZSetZDefine"
ZDEFINE_NAME = "MoviePlayer"
START_MSG = "CutSequence_Start"
VIDEO_STYLES = ("FULL", "BEFORE", "NO")

# What a zone's box is when nothing says otherwise. The shipped ones range from 350 to 4500 units
# across; this is a box a player walks into without having to aim at it.
# Measured on the shipped levels: 103 trigger boxes across TES/C01/C02 run 300 to 8938 units tall,
# median about 1020 -- there is no standard size, and the game gives itself a lot of vertical slack.
DEFAULT_SIZE = [600.0, 1000.0, 600.0]
MIN_SIZE = 50.0


def _sval(x):
    d = x.op_data
    if isinstance(d, dict):
        return d.get("data")
    if isinstance(d, tuple):
        return d[0]
    return d


def _controllers(ins, rec):
    """[(name, firstBodyInstruction, endInstruction)] for one object."""
    import scene_graph as SG
    ctl = SG.object_layout(ins, rec)[1]
    out, j = [], ctl + 1
    for _ in range(rec[6]):
        end = SG._end_of_object(ins, j + 2)
        out.append((_sval(ins[j]), j + 2, end))
        j = end + 1
    return out


def _box_fields(ins, rec):
    """(positionArray, rotationArray, [the three half-extent floats]) in a box's properties.

    The layout is the one every ZBoxPrimitive carries: 'BOUNDING_Static', Array(9) rotation,
    Array(3) position, a bool, an Int32, a bool, then the three extents -- read the same way
    water.py reads a ZWaterBox, by taking the floats that follow the Int32.
    """
    import scene_graph as SG
    from PRP import PRPOpCode as OP
    pe = SG.object_layout(ins, rec)[0]
    arrays, after = [], []
    seen_int = False
    for j in range(rec[1], pe):
        op = ins[j]
        if op.op_code == OP.Array:
            n = op.op_data.get("length") if isinstance(op.op_data, dict) else 0
            arrays.append((j, n))
        elif op.op_code == OP.Int32:
            seen_int = True
        elif op.op_code == OP.Float32 and seen_int:
            after.append(j)
    pos = next((a for a, n in arrays if n == 3), None)
    rot = next((a for a, n in arrays if n == 9), None)
    return pos, rot, after[:3]


def _target_list(ins, body_start, body_end):
    """(containerInstruction, firstString, count) for a TriggerBox controller's target list.

    The list is the LAST Container in the controller -- the first one, ahead of the shape enum, is
    always empty. Reading it positionally rather than by index keeps this working on a controller
    whose flag block differs.
    """
    from PRP import PRPOpCode as OP
    last = None
    for j in range(body_start, body_end):
        if ins[j].op_code in (OP.Container, OP.NamedContainer):
            last = j
    if last is None:
        return None, None, 0
    d = ins[last].op_data
    n = d.get("length", 0) if isinstance(d, dict) else int(d or 0)
    return last, last + 1, int(n)


def root_path(ins, objs, byi, rec):
    """The `ROOT\\a!b\\c` path the engine addresses an object by.

    Every level's own wiring is written in these: a trigger names its targets this way and a
    VideoPlayer names what to fire when it ends. The path is the entity NAMES down the tree from the
    root, joined with a backslash -- the '!' inside a name is part of that name, not a separator.
    """
    by = {o[0]: o for o in objs}
    parts, r = [], rec
    while r is not None and r[4] >= 0:                 # the root itself contributes nothing
        e = byi.get(r[0] - 1)
        parts.append((e or {}).get("name") or "")
        r = by.get(r[4])
    parts.reverse()
    parts = [p for p in parts if p]
    return "ROOT\\" + "\\".join(parts) if parts else "ROOT"


def hosts(zip_path):
    """Every claimable trigger box: [{i, name, path, on, pos, size, targets, room, ...indices}]."""
    import scene_graph as SG
    import water as WT
    ents = LE.read_level(zip_path)
    byi = {e["i"]: e for e in ents}
    _e, _r, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    by = {o[0]: o for o in objs}
    out = []
    for e in ents:
        if e["type"] != ZONE_TYPE:
            continue
        rec = by.get(e["i"] + 1)
        if rec is None:
            continue
        ctl = next((c for c in _controllers(ins, rec) if c[0] == TRIGGER_CTL), None)
        if ctl is None:
            continue
        pos, rot, size = _box_fields(ins, rec)
        if pos is None or len(size) < 3:
            continue
        cont, first, n = _target_list(ins, ctl[1], ctl[2])
        if cont is None:
            continue
        out.append({"i": e["i"], "name": e["name"], "on": e["on"],
                    "path": root_path(ins, objs, byi, rec),
                    "pos_idx": pos, "rot_idx": rot, "size_idx": list(size),
                    "ctl": [ctl[1], ctl[2]], "cont_idx": cont, "first_target": first,
                    "ntargets": n,
                    "targets": [_sval(ins[first + k]) for k in range(n)],
                    "room": WT._room_of(ins, by, byi, rec),
                    "pos": [round(ins[pos + 1 + k].op_data[0], 2) for k in range(3)],
                    "size": [round(ins[size[k]].op_data[0] * 2, 1) for k in range(3)]})
    return out


# -- what a zone can fire -------------------------------------------------------------------------
# A target is any ROOT path the level answers to. The useful ones in a custom scene are the things
# the editor itself places: the enemy SQUADS (a squad is what brings its soldiers up -- see
# level_editor.squad_scripts) and the emitters, lights and sound zones from entities.py. Everything
# else in the base level is switched off and would need claiming of its own, so it is not offered.

def scene_squads(zip_path, placed):
    """The squads that actually HOLD this scene's enemies, as object indices.

    An enemy is placed by claiming one of the donor level's actors, and that actor sits under one of
    the donor's squads -- so a scene's own squads are exactly the squads of the actors it claimed.
    """
    keep = set()
    want = set()
    for w in (placed or []):
        if not isinstance(w, dict):
            continue
        a = w.get("host_actor")
        if a is not None:
            want.add(int(a))
    if not want:
        return keep
    for h in LE.enemy_hosts(zip_path):
        if h["actor"] in want and h.get("squad") is not None:
            keep.add(h["squad"] + 1)
    return keep


def target_catalogue(zip_path, placed=None):
    """[{path, label, kind}] -- what a zone can be pointed at in this scene.

    A squad is only worth firing if it HOLDS one of the enemies this scene placed. Every other squad
    belongs to the donor level the scene was built from -- thirty of them, named after C01's own
    fights (Squad_Invaders, 02_ForestEntrance!Squad_SpearHunters, 06_BridgeFight!...) -- and firing
    one does nothing whatever: its soldiers stand nowhere and the empty-level bake cleared its
    m_bStartActive. They were all offered anyway, so the list read as the base level's own
    checkpoints rather than as anything in this scene. Those are LEVEL SPECIFIC and are now left
    out; pass the scene's `placed` entries and its own squads are what comes back.

    (They are still reachable: `apply_zones` writes whatever paths a zone carries, so a path typed
    or kept from another scene is honoured -- this only decides what the editor OFFERS.)
    """
    import scene_graph as SG
    ents = LE.read_level(zip_path)
    byi = {e["i"]: e for e in ents}
    _e, _r, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    out = []
    squads = LE.squad_scripts(ins, objs)
    mine = scene_squads(zip_path, placed) if placed is not None else None
    for oi in sorted(squads):
        if mine is not None and oi not in mine:
            continue                           # the donor level's, not this scene's
        rec = next((o for o in objs if o[0] == oi), None)
        if rec is None:
            continue
        e = byi.get(oi - 1)
        if e is None:
            continue
        out.append({"path": root_path(ins, objs, byi, rec), "kind": "squad",
                    "label": (e.get("name") or "").split("!")[-1] or "squad"})
    return out


def _dedupe(paths):
    seen, out = set(), []
    for p in paths:
        p = str(p or "").strip()
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _write_targets(ins, host, paths):
    """Rewrite one trigger's target list in place. Returns how many instructions were added."""
    import scene_graph as SG
    from PRP import PRPInstruction, PRPOpCode as OP
    cont, first, n = host["cont_idx"], host["first_target"], host["ntargets"]
    rows = [PRPInstruction(OP.String, {"length": len(p), "data": p}) for p in paths]
    ins[first:first + n] = rows
    d = ins[cont].op_data
    ins[cont].op_data = dict(d, length=len(rows)) if isinstance(d, dict) else len(rows)
    return len(rows) - n


def _ins(op_name, data):
    from PRP import PRPInstruction, PRPOpCode as OP
    return PRPInstruction(getattr(OP, op_name), data)


def _str(text):
    return _ins("String", {"length": len(text), "data": str(text)})


def _enum(text):
    return _ins("StringOrArray_E", {"length": len(text), "data": str(text)})


def video_body(movie, style="FULL", done_target=""):
    """A VideoPlayer controller's properties, in C01's own order.

    `movie` is a game-relative path with NO extension -- 'Movies/C01_FutoHug'. Style FULL plays it
    full screen; C01's other one uses BEFORE. The two empty strings are the subtitle collection and
    the dialogue path, both of which a shipped player leaves blank.
    """
    if style not in VIDEO_STYLES:
        style = "FULL"
    return [_str(movie), _ins("Bool", False), _ins("Bool", False), _str(""), _enum(style),
            _ins("Float32", (0.0,)), _ins("Float32", (0.0,)), _ins("Bool", False),
            _str(done_target or ""), _str("AITrigger"), _str(""), _enum("NO")]


def zdefine_body(name=ZDEFINE_NAME):
    """A ZSetZDefine controller: the bool, then the name to register under."""
    return [_ins("Bool", False), _str(name)]


def activator_body(player_path):
    """An AIDWrapper that tells one VideoPlayer to start."""
    return [_ins("Container", {"length": 1}), _str(player_path), _str(START_MSG),
            _ins("Bool", False)]


def _insert_controller(ins, ctl_idx, name, body):
    """Hang a controller on an object. -> how many instructions were added.

    A controller lives in a section of its own, counted by the Container at `ctl_idx`, and
    `scene_graph.walk` does not number them -- so adding one does NOT shift the object indices the
    GMS entity table is paired with. That is the whole reason a custom level can have a video player
    at all: the entity table cannot grow, and this does not need it to.
    """
    rows = [_str(name), _ins("BeginObject", None)] + list(body) + [_ins("EndObject", None)]
    ins[ctl_idx + 1:ctl_idx + 1] = rows
    d = ins[ctl_idx].op_data
    n = (d.get("length", 0) if isinstance(d, dict) else int(d or 0)) + 1
    ins[ctl_idx].op_data = dict(d, length=n) if isinstance(d, dict) else n
    return len(rows)


def addressable(path):
    """Can the engine find this object by name? Only if its path does not cross a scene include.

    An included level file appears in the tree as an object whose NAME is the path of the zip
    ('Locations/TES/C02_....zip'), and a ROOT path through one carries slashes that nothing in the
    shipped data ever uses.
    """
    p = str(path or "")
    return bool(p) and "/" not in p and ".zip" not in p.lower()


def spare_boxes(zip_path):
    """Box primitives nothing in the level uses: no controller of their own, and no OWNER above them.

    "No controller" is not enough, and assuming it was is what killed a level: #2574 is the box a
    spear squad forms up on and #2653 is a hunt behaviour's search box. Neither carries a controller
    -- their PARENT does, and reads the box. So a parent with any controller disqualifies the box,
    and in the base level that leaves the character breath-emitter positions, which are owned by
    their characters just as plainly. Treat a non-empty result here with suspicion.
    """
    import scene_graph as SG
    import water as WT
    ents = LE.read_level(zip_path)
    byi = {e["i"]: e for e in ents}
    _e, _r, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    by = {o[0]: o for o in objs}
    out = []
    for e in ents:
        if e["type"] != ZONE_TYPE or e["on"]:
            continue
        rec = by.get(e["i"] + 1)
        if rec is None or rec[6]:
            continue
        pos, rot, size = _box_fields(ins, rec)
        if pos is None or len(size) < 3:
            continue
        parent = by.get(rec[4]) if rec[4] >= 0 else None
        if parent is not None and parent[6]:
            continue                               # its parent drives it: a behaviour's own box
        out.append({"i": e["i"], "name": e["name"], "path": root_path(ins, objs, byi, rec),
                    "pos_idx": pos, "rot_idx": rot, "size_idx": list(size),
                    "ctl_idx": SG.object_layout(ins, rec)[1],
                    "room": WT._room_of(ins, by, byi, rec)})
    return out


def plan(zones, available):
    """Which host each zone's points get, without touching the file.

    One box per point, so a three-point zone costs three hosts. The nearest hosts are NOT chosen --
    a trigger box is moved wholesale, so any of them will do, and taking them in index order keeps a
    rebuild handing out the same boxes it did last time.
    """
    free = list(available)
    out = []
    for z in (zones or []):
        pts = [p for p in (z.get("points") or []) if isinstance(p, (list, tuple)) and len(p) >= 2]
        row = {"id": z.get("id"), "name": z.get("name"), "points": len(pts), "hosts": [],
               "error": None}
        if not pts:
            row["error"] = "no points yet"
        for _ in pts:
            if not free:
                row["error"] = "this scene has no trigger box left (%d in all)" % len(available)
                break
            row["hosts"].append(free.pop(0)["i"])
        out.append(row)
    return out


def movie_path(name):
    """'C:/x/My Clip.bik' or 'Movies/C01_Master' -> 'Movies/My Clip'.

    The engine wants a game-relative path with no extension: ZBaseVideo appends .bik itself.
    """
    import os
    s = str(name or "").replace("\\", "/").strip().strip("/")
    if not s:
        return ""
    s = os.path.splitext(s)[0]
    if "/" in s:
        head, tail = s.rsplit("/", 1)
        return "Movies/" + tail if head.lower() != "movies" else "Movies/" + tail
    return "Movies/" + s


def stale_video_boxes(zip_path, keep=()):
    """Boxes carrying a VideoPlayer or AIDWrapper that is not wanted any more.

    -> [{i, movie_idx}] : the entity to switch off, and the instruction holding the movie name so it
    can be blanked. A controller cannot be deleted (the stream is index-paired with the GMS), so
    making it harmless is the only way back from a bad build.
    """
    import scene_graph as SG
    ents = LE.read_level(zip_path)
    _e, _r, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    by = {o[0]: o for o in objs}
    out = []
    for e in ents:
        if e["type"] != ZONE_TYPE or e["i"] in set(keep):
            continue
        rec = by.get(e["i"] + 1)
        if rec is None or not rec[6]:
            continue
        for name, a, _b in _controllers(ins, rec):
            if name == VIDEO_CTL:
                out.append({"i": e["i"], "movie_idx": a})       # its first property is the path
            elif name == ACTIVATOR_CTL:
                out.append({"i": e["i"], "movie_idx": None})
    return out


def apply_zones(zip_path, zones, previous=None):
    """Write the document's trigger zones into the level.

    Boxes claimed before and no longer wanted go back to how the base level had them. Rewriting a
    target list changes the length of the instruction stream, so the hosts are written back to
    FRONT -- editing a box further down the file first would move every index found for the ones
    above it.
    """
    import scene_graph as SG
    import asset_library as AL
    import water as WT
    all_hosts = hosts(zip_path)
    by_i = {h["i"]: h for h in all_hosts}
    entry, reader, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    by = {o[0]: o for o in objs}
    gms, slack = SG.gms_decompress(AL._level_gms(zip_path))

    # The terrain's room first: a volume that notices the player is queried per room, which is why
    # water.py sorts its boxes the same way -- a box in a room the player is never in reports
    # nobody at all.
    terrain_room = None
    try:
        doc = LE.read_doc(zip_path)
        tprim = (doc.get("terrain") or {}).get("prim")
        ti = next((i for _p, i, pid in LE._bounding_blocks(ins) if pid == tprim), None)
        if ti is not None:
            ents = LE.read_level(zip_path)
            terrain_room = WT._room_of(ins, by, {x["i"]: x for x in ents},
                                       SG.owner_object(objs, ti))
    except Exception:
        terrain_room = None
    ranked = sorted(all_hosts, key=lambda h: (h["room"] != terrain_room, h["on"], h["i"]))


    # Boxes nothing drives, for the video chains: a different pool from the trigger boxes, which
    # have to TRIGGER. Ranked so a box the engine can address by a plain `ROOT\Group!Sub\Object`
    # path comes first -- not one of the level's own 64 trigger targets crosses a scene include.
    spares = [b for b in spare_boxes(zip_path)
              if b["i"] not in {h["i"] for h in all_hosts}]
    spares.sort(key=lambda b: (not addressable(b["path"]), b["room"] != terrain_room, b["i"]))

    used, out, edits, ctls = set(), [], [], []
    for z in (zones or []):
        row = dict(z)
        pts = [[float(p[0]), float(p[1])] for p in (z.get("points") or [])
               if isinstance(p, (list, tuple)) and len(p) >= 2]
        row["points"] = pts
        targets = _dedupe(z.get("targets") or [])
        size = [max(MIN_SIZE, float((z.get("size") or DEFAULT_SIZE)[k])) for k in range(3)]
        y = float(z.get("y") or 0)
        # A zone with three or more points is an AREA: it is covered with as few boxes as the shape
        # allows (cover_polygon), rather than one box per point.
        boxes = zone_boxes(dict(z, points=pts, size=size), budget=max(1, len(all_hosts) // 3))
        floor, tall = zone_vertical(z, (LE.read_doc(zip_path) or {}).get("terrain"))
        row["boxes"] = boxes
        row["floor"] = floor
        row["tall"] = tall
        claimed, err = [], None
        if not pts:
            err = "no points"
        for bx in boxes:
            h = next((c for c in ranked if c["i"] not in used), None)
            if h is None:
                err = "no trigger box left in this scene (it ships %d)" % len(all_hosts)
                break
            used.add(h["i"])
            claimed.append(h["i"])
            origin = WT._world_origin(ins, objs, by[h["i"] + 1])
            # The box's own middle: the footprint's centre, and vertically the middle of the span
            # it covers.
            centre = (bx["x"], floor + tall / 2.0, bx["z"])
            edits.append({"host": h, "centre": [centre[k] - origin[k] for k in range(3)],
                          "size": [bx["w"], tall, bx["d"]], "targets": targets})
            SG.set_active(gms, h["i"], True)
            SG.activate_chain(gms, by, by[h["i"] + 1])
        # The video. Built as C01 builds it -- a VideoPlayer on one box, an AIDWrapper on another
        # that turns the trigger's message into the player's start command, and the zone firing the
        # wrapper. Only for a BINK file: a player naming a movie that does not exist takes the level
        # down with it, and that is the whole of what went wrong the first time.
        vid = z.get("video") if isinstance(z.get("video"), dict) else None
        row["video_hosts"] = []
        if vid and vid.get("file"):
            # The .bik is the file the engine opens; the original may be an .mp4 that was converted
            # into it (bink_convert.py), and that original is only kept for the editor to show.
            playable = str(vid.get("bik") or vid.get("file") or "")
            movie = movie_path(playable)
            row["video"] = {"file": vid.get("file"), "bik": vid.get("bik"),
                            "style": vid.get("style") or "FULL", "movie": movie}
            # PARKED. Wiring the engine's own player is what hung the level: it goes into cutscene
            # mode (HUD gone, no control) and never asks for the file -- proven with the game's own
            # .bik, with auto-start and no trigger at all, and on a box the level itself owns. The
            # attachment is kept with the zone; nothing is written into the level, so a zone can
            # never hang a level again.
            if True:
                row["video_note"] = ("kept with the zone; the engine's in-level player does not run "
                                     "in a custom scene, so nothing is wired into the level")
            elif not playable.lower().endswith(".bik"):
                row["video_note"] = ("kept with the zone, not played: the engine plays Bink only "
                                     "and this is not a .bik")
            elif len(spares) < 2:
                row["video_note"] = "no box left in this scene to put a video player on"
            else:
                player, wrapper = spares.pop(0), spares.pop(0)
                row["video_hosts"] = [player["i"], wrapper["i"]]
                row["video"].update({"player": player["path"], "wrapper": wrapper["path"]})
                row.pop("video_note", None)
                # ZSetZDefine goes on first so the finished order reads VideoPlayer then
                # ZSetZDefine, exactly as C01 has it (each insert lands directly after the
                # controller container, so the last one written ends up first).
                ctls.append({"ctl_idx": player["ctl_idx"], "name": ZDEFINE_CTL,
                             "body": zdefine_body()})
                ctls.append({"ctl_idx": player["ctl_idx"], "name": VIDEO_CTL,
                             "body": video_body(movie, row["video"]["style"])})
                ctls.append({"ctl_idx": wrapper["ctl_idx"], "name": ACTIVATOR_CTL,
                             "body": activator_body(player["path"])})
                for b in (player, wrapper):
                    SG.set_active(gms, b["i"], True)
                    SG.activate_chain(gms, by, by[b["i"] + 1])
                # the zone fires the WRAPPER, not the player
                targets = _dedupe(targets + [wrapper["path"]])
                for ed in edits:
                    if ed["host"]["i"] in claimed:
                        ed["targets"] = targets
        else:
            row.pop("video", None)
            row.pop("video_note", None)
        row["hosts"] = claimed
        row["was_on"] = [by_i[i]["on"] for i in claimed]
        # What the box pointed at before we took it over. Without this a zone that is deleted
        # leaves its box switched off but still wired to whatever the last Save wrote -- harmless
        # while it is off, and a trap the moment anything switches it back on.
        row["was_targets"] = [by_i[i]["targets"] for i in claimed]
        row["targets"] = targets
        row["size"] = size
        row["y"] = y
        if err:
            row["error"] = err
        else:
            row.pop("error", None)
        out.append(row)

    # hosts given up
    for p in (previous or []):
        olds = p.get("was_targets") or []
        for n, (i, was) in enumerate(zip(p.get("hosts") or [], p.get("was_on") or [])):
            if i in used:
                continue
            if was is False:
                SG.set_active(gms, i, False)
            if n < len(olds) and i in by_i:
                edits.append({"host": by_i[i], "centre": None, "size": None,
                              "targets": olds[n]})
        # A video chain's boxes are switched off again too. The CONTROLLER stays on the box -- a
        # rebuild starts from the base level, and a Save cannot remove instructions without moving
        # every index after them -- so the player it leaves behind is a box nothing points at.
        for i in (p.get("video_hosts") or []):
            if i not in {q for r in out for q in (r.get("video_hosts") or [])}:
                SG.set_active(gms, i, False)

    # ONE back-to-front pass over every edit: a rewritten target list and an inserted controller
    # both change the length of the instruction stream, so each edit is applied only after every
    # edit further down the file -- otherwise the indices found for the ones above it have moved.
    work = ([{"at": e["host"]["first_target"], "edit": e} for e in edits]
            + [{"at": c["ctl_idx"], "ctl": c} for c in ctls])
    for item in sorted(work, key=lambda w: w["at"], reverse=True):
        if item.get("ctl"):
            c = item["ctl"]
            _insert_controller(ins, c["ctl_idx"], c["name"], c["body"])
            continue
        ed = item["edit"]
        h = ed["host"]
        if ed["centre"] is None:                   # a host being handed back: targets only
            _write_targets(ins, h, ed["targets"])
            continue
        for k in range(3):
            ins[h["pos_idx"] + 1 + k].op_data = (float(ed["centre"][k]),)
        for k in range(3):
            # stored as HALF extents, and a Float32's data is a one-tuple like every other read
            ins[h["size_idx"][k]].op_data = (float(ed["size"][k]) / 2.0,)
        if h["rot_idx"] is not None:                                        # square to the world
            for k, v in enumerate((1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)):
                ins[h["rot_idx"] + 1 + k].op_data = (float(v),)
        _write_targets(ins, h, ed["targets"])

    # Any video controller from an earlier build that is not one of ours: switched off, and its
    # movie name blanked so there is nothing to open even if the engine reaches it.
    mine = {i for r in out for i in (r.get("video_hosts") or [])}
    for st in stale_video_boxes(zip_path, keep=mine):
        SG.set_active(gms, st["i"], False)
        if st["movie_idx"] is not None and st["movie_idx"] < len(ins):
            LE._set_str(ins, st["movie_idx"], "")

    import zipfile
    zf = zipfile.ZipFile(zip_path)
    gms_name = next(n for n in zf.namelist() if n.lower().endswith(".gms"))
    zf.close()
    LE._write_prp(zip_path, entry, reader, ins, extra={gms_name: SG.gms_compress(gms, slack)})
    return out


# -- a zone is an AREA, not a row of boxes ---------------------------------------------------------
# The author draws a trigger zone the way she draws water: points laid round a shape, and the middle is the
# zone. The engine only has axis-aligned boxes, so the shape has to be COVERED by them -- and there
# are only 31 trigger boxes in the whole level, so the cover has to be frugal: the finest grid whose
# merged rectangles still fit the budget.

def point_in_poly(x, z, pts):
    inside = False
    n = len(pts)
    for i in range(n):
        x1, z1 = pts[i]
        x2, z2 = pts[(i + 1) % n]
        if (z1 > z) != (z2 > z):
            xx = x1 + (z - z1) * (x2 - x1) / ((z2 - z1) or 1e-9)
            if x < xx:
                inside = not inside
    return inside


def cover_polygon(points, budget=8, min_cell=120.0):
    """Axis-aligned boxes covering the polygon: [{x, z, w, d}] in world units.

    Fewer, bigger boxes beat a faithful outline -- every box spent here is one the rest of the level
    cannot have. A shape that needs more rectangles than the budget is covered more coarsely until
    it fits, and three points or fewer are simply their own bounding box.
    """
    pts = [(float(p[0]), float(p[1])) for p in (points or [])]
    if len(pts) < 3:
        return []
    xs = [p[0] for p in pts]
    zs = [p[1] for p in pts]
    x0, x1, z0, z1 = min(xs), max(xs), min(zs), max(zs)
    w, d = max(x1 - x0, 1.0), max(z1 - z0, 1.0)
    best = [{"x": (x0 + x1) / 2.0, "z": (z0 + z1) / 2.0, "w": w, "d": d}]

    for n in range(2, 13):
        cw, cd = w / n, d / n
        if cw < min_cell or cd < min_cell:
            break
        grid = []
        for iz in range(n):
            row = []
            for ix in range(n):
                cx = x0 + (ix + 0.5) * cw
                cz = z0 + (iz + 0.5) * cd
                # the centre, or any corner -- a thin shape would fall between centres otherwise
                hit = point_in_poly(cx, cz, pts)
                if not hit:
                    for ox in (-0.49, 0.49):
                        for oz in (-0.49, 0.49):
                            if point_in_poly(cx + ox * cw, cz + oz * cd, pts):
                                hit = True
                                break
                        if hit:
                            break
                row.append(hit)
            grid.append(row)
        # merge each row's runs into one rectangle, then merge identical runs vertically
        rects = []
        for iz in range(n):
            ix = 0
            while ix < n:
                if not grid[iz][ix]:
                    ix += 1
                    continue
                run = ix
                while run + 1 < n and grid[iz][run + 1]:
                    run += 1
                rects.append([ix, run, iz, iz])
                ix = run + 1
        merged = []
        for r in rects:
            prev = next((m for m in merged
                         if m[0] == r[0] and m[1] == r[1] and m[3] == r[2] - 1), None)
            if prev:
                prev[3] = r[3]
            else:
                merged.append(list(r))
        if not merged or len(merged) > budget:
            break
        best = [{"x": x0 + (m[0] + (m[1] - m[0] + 1) / 2.0) * cw,
                 "z": z0 + (m[2] + (m[3] - m[2] + 1) / 2.0) * cd,
                 "w": (m[1] - m[0] + 1) * cw,
                 "d": (m[3] - m[2] + 1) * cd} for m in merged]
    return best


# A drawn zone is a FOOTPRINT: you say where, not how tall. By default it spans the level, so a
# player cannot walk under or over it; a zone that wants a specific height says so.
LEVEL_HEIGHT = 8000.0
SINK = 500.0                 # the floor starts below the ground, for slopes and dips


def zone_vertical(zone, terrain=None):
    """(floor y, height) for a zone -- the level's full span unless it was given a height."""
    size = [float(v) for v in (zone.get("size") or DEFAULT_SIZE)]
    ground = 0.0
    top = LEVEL_HEIGHT
    if isinstance(terrain, dict):
        pos = terrain.get("pos") or [0, 0, 0]
        try:
            ground = float(pos[1])
        except (TypeError, ValueError, IndexError):
            ground = 0.0
        bh = terrain.get("bounds_height")
        if bh:
            try:
                top = max(2000.0, float(bh))
            except (TypeError, ValueError):
                pass
    if zone.get("height_auto", True):
        return ground - SINK, top + SINK
    return float(zone.get("y") or 0), max(MIN_SIZE, size[1])


def zone_boxes(zone, budget=8):
    """The boxes one zone becomes: a drawn AREA is covered, a line of one or two points is kept
    as a box per point (which is what a doorway or a spot wants)."""
    pts = [p for p in (zone.get("points") or []) if isinstance(p, (list, tuple)) and len(p) >= 2]
    size = [float(v) for v in (zone.get("size") or DEFAULT_SIZE)]
    if len(pts) >= 3:
        got = cover_polygon(pts, budget=budget)
        if got:
            return [{"x": g["x"], "z": g["z"], "w": g["w"], "d": g["d"]} for g in got]
    return [{"x": float(p[0]), "z": float(p[1]), "w": size[0], "d": size[2]} for p in pts]
