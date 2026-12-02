"""Breakable containers -- barrels, vases, cages -- with the loot they drop.

A breakable is not a prop with a flag on it. It is a GROUP holding two static meshes and three
controllers, exactly as the shipped levels author it:

    PC15_ALL_Barrel_Breakable_01_04              group, BOUNDING_DynamicAutoAssign -> position
      Barrel_Breakable_Whole_01                  switched ON
          ShotActivate     -> the Remains entity, the "Breaking_Barrels" effect, itself
          SaveStateCtrl    -> remembers it was broken ("ShotActivateTriggered")
      Barrel_Breakable_Remains_01                switched OFF -- ShotActivate turns it on
          ItemChest        -> 44 Int32s: WHAT FALLS OUT

So hitting the whole barrel is `ShotActivate` swapping in the remains and firing the effect, and the
loot is the `ItemChest` controller on the remains. Its 44 slots are unnamed in the type registry but
fully named in the prototype's symbols (ZItemChest, m_iCherryBombs..m_iAlchemyKit at +0x30 step 4),
and the game's own data agrees: 157 chests hand out 3-10 Coins, 40 give one MajorHealingPotion, and
the C02 bee hive gives 3 of slot 42 -- Honey.

None of this can be created from nothing: a level's entity table is index-paired with its PRP, so
what a scene can place is what the base level already ships -- 6 barrels, 11 vases, 16 cages here.
Dropping one CLAIMS a group: move the group (the children sit at 0,0,0 inside it), switch the group
and the whole mesh on, leave the remains deactivated the way the shipped one is, and write the loot
you asked for into the chest. A claim given up goes back to how the base level had it.
"""
import level_editor as LE

SHOT = "ShotActivate"
CHEST = "ItemChest"

# ZItemChest's item fields in order, from the prototype PDB. The group is only there to keep the
# picker readable.
ITEMS = [
    ("CherryBombs", "Cherry bombs", "Weapons"),
    ("PepperBombs", "Pepper bombs", "Weapons"),
    ("Caltrops", "Caltrops", "Weapons"),
    ("Shuriken", "Shuriken", "Weapons"),
    ("SmokeBombs", "Smoke bombs", "Weapons"),
    ("TimeBomb", "Time bombs", "Weapons"),
    ("Coins", "Coins", "Coins"),
    ("Possess", "Possess", "Spells"),
    ("FireBall", "Fire ball", "Spells"),
    ("IceStorm", "Ice storm", "Spells"),
    ("MeteorStorm", "Meteor storm", "Spells"),
    ("WallOfForce", "Wall of force", "Spells"),
    ("SonicBoom", "Sonic boom", "Spells"),
    ("LightningStorm", "Lightning storm", "Spells"),
    ("Tornado", "Tornado", "Spells"),
    ("SunRays", "Sun rays", "Spells"),
    ("SlowTime", "Slow time", "Spells"),
    ("DetectShrine", "Detect shrine", "Spells"),
    ("Burdock", "Burdock", "Plants"),
    ("Anemone", "Anemone", "Plants"),
    ("BluePetal", "Blue petal", "Plants"),
    ("TigerLilly", "Tiger lilly", "Plants"),
    ("Lotus", "Lotus", "Plants"),
    ("Salvia", "Salvia", "Plants"),
    ("Oyster", "Oyster", "Plants"),
    ("MountainFire", "Mountain fire", "Plants"),
    ("HermitsCap", "Hermits cap", "Plants"),
    ("Ashida", "Ashida", "Plants"),
    ("StoneCap", "Stone cap", "Plants"),
    ("Ginseng", "Ginseng", "Plants"),
    ("WaterFlute", "Water flute", "Plants"),
    ("Mint", "Mint", "Plants"),
    ("Moss", "Moss", "Plants"),
    ("Parsley", "Parsley", "Plants"),
    ("MajorHealingPotion", "Major healing potion", "Potions"),
    ("SamuraiHealingPotion", "Samurai healing potion", "Potions"),
    ("StrongGingerPotion", "Strong ginger potion", "Potions"),
    ("WaterWalkPotion", "Water walk potion", "Potions"),
    ("BarkSkinPotion", "Bark skin potion", "Potions"),
    ("ShieldPotion", "Shield potion", "Potions"),
    ("StrangeBrewPotion", "Strange brew potion", "Potions"),
    ("FireOilPotion", "Fire oil potion", "Potions"),
    ("Honey", "Honey", "Potions"),
    ("AlchemyKit", "Alchemy kit", "Potions"),
]
SLOT = {k: n for n, (k, _l, _g) in enumerate(ITEMS)}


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
    _pe, ctl, _kids, _f = SG.object_layout(ins, rec)
    out, j = [], ctl + 1
    for _ in range(rec[6]):
        end = SG._end_of_object(ins, j + 2)
        out.append((_sval(ins[j]), j + 2, end))
        j = end + 1
    return out


def _arrays(ins, rec):
    """(positionArrayIndex, rotationArrayIndex) in an object's own properties."""
    import scene_graph as SG
    from PRP import PRPOpCode as OP
    pe = SG.object_layout(ins, rec)[0]
    pos = rot = None
    for j in range(rec[1], pe):
        if ins[j].op_code != OP.Array:
            continue
        n = ins[j].op_data.get("length") if isinstance(ins[j].op_data, dict) else 0
        if n == 3 and pos is None:
            pos = j
        elif n == 9 and rot is None:
            rot = j
    return pos, rot


def _label(key):
    """PC15_ALL_Barrel_Breakable_01 -> "Barrel breakable 01"."""
    bits = [b for b in key.split("_")
            if b and b != "ALL" and not (b[:2] in ("PC", "SO") and b[2:].isdigit())]
    s = " ".join(bits).strip()
    return (s[:1].upper() + s[1:]) if s else key


def hosts(zip_path):
    """Every breakable this level ships: one row per group, with where its parts are.

    Only self-contained containers are offered -- a group holding exactly the whole/remains pair,
    with a position of its own. The bamboo and the tower legs are shot-activated too, but they hang
    off a group that sits at the origin and holds dozens of them, so moving one moves a forest.
    """
    import scene_graph as SG
    from PRP import PRPOpCode as OP
    ents = LE.read_level(zip_path)
    byi = {e["i"]: e for e in ents}
    _e, _r, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    by = {o[0]: o for o in objs}
    kids_of = {}
    for o in objs:
        kids_of.setdefault(o[4], []).append(o)
    blocks = {}
    for p, i, pid in LE._bounding_blocks(ins):
        blocks[i] = (p, pid)
    out = []
    for rec in objs:
        ctls = _controllers(ins, rec)
        if not any(c[0] == SHOT for c in ctls):
            continue
        grp = by.get(rec[4]) if rec[4] >= 0 else None
        # A container is a SMALL group: the barrel is whole + remains, the vase adds a baked shadow.
        # The bamboo and the tower legs are shot-activated too, but they hang off a group with 400
        # children -- the whole village -- so moving one would move the village.
        if grp is None or not (2 <= grp[5] <= 4):
            continue
        gpos, grot = _arrays(ins, grp)
        if gpos is None:
            continue
        if not any(abs(ins[gpos + 1 + k].op_data[0]) > 0.01 for k in range(3)):
            continue                                  # a group at the origin places nothing
        remains = None
        for sib in kids_of.get(grp[0], []):
            if sib[0] != rec[0] and any(c[0] == CHEST for c in _controllers(ins, sib)):
                remains = sib
                break
        if remains is None:
            continue
        chest = next(c for c in _controllers(ins, remains) if c[0] == CHEST)
        ge, we, re_ = byi.get(grp[0] - 1), byi.get(rec[0] - 1), byi.get(remains[0] - 1)
        if not (ge and we and re_):
            continue
        w_idx = next((i for i in range(rec[1], rec[2]) if i in blocks), None)
        r_idx = next((i for i in range(remains[1], remains[2]) if i in blocks), None)
        if w_idx is None:
            continue
        # Whether this kind's remains has an Audio_PlaySound at all. A vase does (1025936), a
        # barrel does not -- and a breakable given the TENT's meshes wants the tent's sound, so the
        # claim has to prefer a group with a sound to retune.
        snd = None
        for _cn, _ca, _cb in _controllers(ins, remains):
            if _cn != "Audio_PlaySound":
                continue
            snd = next((j for j in range(_ca, _cb) if ins[j].op_code == OP.Int32), None)
            break
        slots = [j for j in range(chest[1], chest[2]) if ins[j].op_code == OP.Int32]
        loot = {}
        for n, j in enumerate(slots[:len(ITEMS)]):
            v = _sval(ins[j])
            if v:
                loot[ITEMS[n][0]] = int(v)
        key = (ge["name"] or "").split("!")[-1].split("#")[0]
        if key.rsplit("_", 1)[-1].isdigit():
            key = key.rsplit("_", 1)[0]
        out.append({"i": ge["i"], "key": key, "label": _label(key),
                    "group": grp[0], "pos_idx": gpos, "rot_idx": grot,
                    # prim_idx is the INSTRUCTION holding the PrimId -- what a mesh swap writes to.
                    # It was computed here already and thrown away, which left anything wanting to
                    # repoint a breakable's mesh to go and find it again.
                    "whole": {"i": we["i"], "prim": blocks[w_idx][1], "on": we["on"],
                              "prim_idx": w_idx, "obj": rec[0]},
                    "remains": {"i": re_["i"], "prim": blocks[r_idx][1] if r_idx else None,
                                "prim_idx": r_idx, "obj": remains[0],
                                "sound": (_sval(ins[snd]) if snd is not None else None),
                                "on": re_["on"]},
                    "chest": [int(j) for j in slots[:len(ITEMS)]],
                    "loot": loot, "on": ge["on"],
                    "pos": [round(ins[gpos + 1 + k].op_data[0], 2) for k in range(3)]})
    return out


def _prim_shape(zip_path, prim, cache):
    """(assetId, visible bbox) for a prim in this level -- what the editor draws for a breakable."""
    if prim in cache:
        return cache[prim]
    res = (None, None)
    try:
        import asset_library as AL
        prm, mat, _tex = AL._level_blobs(zip_path)
        parts = AL.prop_parts(prm, mat, prim)
        vis = [p for p in parts if not p.get("collision")]
        pts = [q for p in vis for q in AL.positions(p)]
        if vis and pts:
            bb = ([min(q[k] for q in pts) for k in range(3)]
                  + [max(q[k] for q in pts) for k in range(3)])
            res = (AL.parts_id(vis), [round(v, 2) for v in bb])
    except Exception:
        pass
    cache[prim] = res
    return res


def catalogue(zip_path):
    """What the palette shows: one row per kind, with the loot the level's own copies carry."""
    rows, cache = {}, {}
    for h in hosts(zip_path):
        r = rows.setdefault(h["key"], {"key": h["key"], "label": h["label"], "count": 0,
                                       "loot": {}, "asset": None, "bbox": None,
                                       "whole_prim": h["whole"]["prim"],
                                       "has_sound": h["remains"].get("sound") is not None})
        r["count"] += 1
        if not r["loot"]:
            r["loot"] = dict(h["loot"])
        if r["asset"] is None:
            r["asset"], r["bbox"] = _prim_shape(zip_path, h["whole"]["prim"], cache)
    out = sorted(rows.values(), key=lambda r: r["label"].lower())
    for r in out:
        bb = r.get("bbox") or [0, 0, 0, 60, 60, 60]
        r["size"] = [round(bb[3] - bb[0], 1), round(bb[4] - bb[1], 1), round(bb[5] - bb[2], 1)]
    return out


# The tent's own sound, read off C06's Tent_Remains and Tent_Destroyed. A vase's is 1025936.
TENT_SOUND = 1014000


def asset_meshes(prm, mat_blob, asset_id, assets_dir, level_zips, tex_blob=None):
    """Append one library asset's passes to this level's .prm. -> (prm, ids, mat_blob, tex_blob).

    The same route place_asset takes, materials included: find a level that ships the prop, read its
    passes, keep this level's own material wherever the name matches, and IMPORT the texture and
    material for the rest. Nothing is repointed here -- the caller decides what draws it.

    A name match alone is not enough. The tent's five passes are two woods C01 already owns and
    three fabrics it does not, and the fabrics fell back to whatever material the first same-stride
    mesh used: a canvas with no blending and one-sided culling, which is the black tent. Importing
    carries the asset's own render state (BENA/BMOD='TRANS'/OPAC/CULL='TwoSided') with it.
    """
    import json
    import os
    import struct
    import asset_library as AL
    with open(os.path.join(assets_dir, "entities", asset_id, "asset.json"), encoding="utf-8") as fh:
        rec = json.load(fh)
    by_stem = {os.path.splitext(os.path.basename(z))[0].lower(): z for z in (level_zips or [])}
    parts = words = None
    src_mat = src_tex = None
    for where in (rec.get("found_in") or []):
        cand = by_stem.get(str(where.get("level", "")).lower())
        if not cand:
            continue
        sprm, smat, stex = AL._level_blobs(cand)
        allp = AL.prop_parts(sprm, smat, where["prim"])
        vis = [q for q in allp if not q["collision"]]
        if vis and AL.parts_id(vis) == asset_id:
            toc, _n = LE._prm_toc(sprm)
            po = LE._chunk(sprm, toc, where["prim"], 64)
            parts, words = allp, list(struct.unpack_from("<16I", sprm, po))
            src_mat, src_tex = smat, stex
            break
    if not parts:
        raise ValueError("could not read %s out of any level it was found in"
                         % (rec.get("name") or asset_id))
    chosen, mat_blob, tex_blob = AL.resolve_materials(
        prm, mat_blob, tex_blob, parts, src_mat, src_tex, (rec.get("name") or "asset")[:20])
    prm, ids = AL.append_prop_chunks(prm, parts, lambda q: chosen[id(q)], words)
    return prm, ids, mat_blob, tex_blob


def swap_breakable_meshes(prm, mat_blob, ins, host, row, assets_dir, level_zips, tex_blob=None):
    """Point a claimed group's whole/remains at library meshes, and retune its sound.

    -> (prm, note, mat_blob, tex_blob). The group keeps every controller it has: that is what a tent needs, because a
    vase already carries the ShotActivate, SaveStateCtrl and ItemChest that make one work.
    """
    from PRP import PRPOpCode as OP
    import scene_graph as SG
    wid, rid = row.get("whole_asset"), row.get("remains_asset")
    if not wid:
        return prm, None, mat_blob, tex_blob
    prm, ids_w, mat_blob, tex_blob = asset_meshes(prm, mat_blob, wid, assets_dir, level_zips,
                                                  tex_blob)
    if host["whole"].get("prim_idx") is None:
        raise ValueError("this breakable's whole mesh has no PrimId to repoint")
    ins[host["whole"]["prim_idx"]].op_data = ids_w["prim"]
    note = {"whole_prim": ids_w["prim"]}
    if rid and host["remains"].get("prim_idx") is not None:
        prm, ids_r, mat_blob, tex_blob = asset_meshes(prm, mat_blob, rid, assets_dir, level_zips,
                                                      tex_blob)
        ins[host["remains"]["prim_idx"]].op_data = ids_r["prim"]
        note["remains_prim"] = ids_r["prim"]
    # The sound. The remains already carries an Audio_PlaySound -- the vase's -- and the shipped
    # tent's is a different id, so this is one instruction.
    snd = row.get("sound")
    if snd:
        objs = SG.walk(ins)
        for which in ("remains", "whole"):
            oi = host[which].get("obj")
            rec = next((o for o in objs if o[0] == oi), None)
            if rec is None:
                continue
            for name, a, b in _controllers(ins, rec):
                if name != "Audio_PlaySound":
                    continue
                for j in range(a, b):
                    if ins[j].op_code == OP.Int32:
                        ins[j].op_data = int(snd)
                        note["sound"] = int(snd)
                        break
                break
    return prm, note, mat_blob, tex_blob


def apply_breakables(zip_path, wanted, previous=None):
    """Write the dropped breakables into the level. -> the records, with their host filled in."""
    import zipfile

    import asset_library as AL
    import entities as EN
    import scene_graph as SG
    from PRP import PRPOpCode as OP
    import struct

    import oct_trees as OT
    all_hosts = hosts(zip_path)
    by_i = {h["i"]: h for h in all_hosts}
    # The static world: a breakable's whole mesh is a collidable prim whose box in the level's
    # bound trees sits where the barrel was authored. Hitting one is an octree query
    # (ZNinjaCombatHelper::AddShotActivate takes an SOctreeChk), so the box has to move with it.
    prm, mat_blob, tex_blob = AL._level_blobs(zip_path)
    prm_edit = None                 # the .prm, once a row has asked for its own meshes
    mat_edit = tex_edit = None      # and the .mat/.tex, once a material had to be imported
    oct_ = bytearray(AL._level_oct(zip_path))
    tree_groups = OT.walk(oct_, OT.first_record(prm))
    prim_box = {}
    for _pid, (o, _w) in AL._prim_headers_all(prm).items():
        prim_box[_pid] = list(struct.unpack_from("<6f", prm, o + 32))
    static_moved = []
    entry, reader, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    by = {o[0]: o for o in objs}
    gms, slack = SG.gms_decompress(AL._level_gms(zip_path))
    used, out = set(), []
    for w in wanted:
        w = dict(w)
        h = by_i.get(w.get("host"))
        if h is None or h["key"] != w.get("breakable") or h["i"] in used:
            cands = [c for c in all_hosts if c["key"] == w.get("breakable") and c["i"] not in used]
            cands.sort(key=lambda c: c["i"])
            h = cands[0] if cands else None
        if h is None:
            w["error"] = "no %s left in this scene" % w.get("breakable")
            out.append(w)
            continue
        used.add(h["i"])
        rec = by[h["group"]]
        # What the group's position is relative to: the same ancestor sum the emitters use.
        origin = EN._origin(ins, objs, by, rec)
        pos = [float(v) for v in (w.get("pos") or h["pos"])]
        for k in range(3):
            ins[h["pos_idx"] + 1 + k].op_data = (float(pos[k]) - origin[k],)
        if h["rot_idx"] is not None:
            LE._write_yaw(ins, h["rot_idx"], float(w.get("yaw") or 0))
        # The group and the WHOLE mesh on; the remains left deactivated, which is how the shipped
        # barrel ships it -- ShotActivate is what turns the remains on when the barrel breaks.
        SG.set_active(gms, h["i"], True)
        SG.set_active(gms, h["whole"]["i"], True)
        SG.activate_chain(gms, by, rec)        # groups AND the room container above them
        # A breakable whose MESHES come from the library -- the tent. Done before the loot so that
        # a failure here leaves the claim intact and merely reports itself.
        if w.get("whole_asset"):
            try:
                prm_now, note, mat_now, tex_now = swap_breakable_meshes(
                    prm_edit if prm_edit is not None else prm,
                    mat_edit if mat_edit is not None else mat_blob, ins, h, w,
                    w.get("assets_dir"), w.get("level_zips"),
                    tex_edit if tex_edit is not None else tex_blob)
                prm_edit = prm_now
                # Only count them as edited when they actually grew: writing an 80 MB .tex back
                # unchanged is pure cost.
                if mat_now is not None and mat_now != (mat_edit if mat_edit is not None else mat_blob):
                    mat_edit = mat_now
                if tex_now is not None and tex_now != (tex_edit if tex_edit is not None else tex_blob):
                    tex_edit = tex_now
                w["mesh"] = note
            except Exception as e:
                w["mesh_error"] = str(e)
        # The loot. A breakable dropped with nothing asked for keeps what the level's copy carried.
        loot = w.get("loot")
        if isinstance(loot, dict):
            for n, j in enumerate(h["chest"]):
                if ins[j].op_code == OP.Int32:
                    ins[j].op_data = int(loot.get(ITEMS[n][0]) or 0)
        # move its static collision box from where the barrel was authored to where it now stands
        bb = prim_box.get(h["whole"]["prim"])
        if bb:
            was = [h["pos"][a] + bb[a] for a in range(3)] + [h["pos"][a] + bb[3 + a] for a in range(3)]
            now = [pos[a] + bb[a] for a in range(3)] + [pos[a] + bb[3 + a] for a in range(3)]
            try:
                oct_, done = OT.relocate(oct_, tree_groups, was, now)
                static_moved.extend(done)
                w["static"] = bool(done)
            except Exception:
                w["static"] = False
        w["host"] = h["i"]
        w["was_on"] = h["on"]
        w["whole_was_on"] = h["whole"]["on"]
        w["prim"] = h["whole"]["prim"]
        w.pop("error", None)
        out.append(w)
    for p in (previous or []):
        if p.get("host") is None or p["host"] in used:
            continue
        if p.get("was_on") is False:
            SG.set_active(gms, p["host"], False)
    zf = zipfile.ZipFile(zip_path)
    names = zf.namelist()
    gms_name = next(n for n in names if n.lower().endswith(".gms"))
    oct_name = next((n for n in names if n.lower().endswith(".oct")), None)
    zf.close()
    extra = {gms_name: SG.gms_compress(gms, slack)}
    if prm_edit is not None:        # meshes were appended for a library-mesh breakable
        prm_name = next(n for n in names if n.lower().endswith(".prm"))
        extra[prm_name] = bytes(prm_edit)
    if mat_edit is not None:        # ...and a material of its own had to be imported
        extra[next(n for n in names if n.lower().endswith(".mat"))] = bytes(mat_edit)
    if tex_edit is not None:
        extra[next(n for n in names if n.lower().endswith(".tex"))] = bytes(tex_edit)
    if oct_name and static_moved:
        extra[oct_name] = bytes(oct_)
    LE._write_prp(zip_path, entry, reader, ins, extra=extra)
    return out
