"""The level's own emitters, lights, sound zones and effect groups, placed like enemies.

None of these can be created: a level's entity list is fixed. What CAN be done is what the spawn,
the enemies and the terrain all do -- take an entity the scene already has, switch it on and move
it. So the palette lists what the base level ships, grouped by what it is (an emitter by the
particle it emits, a light by its name), and dropping one claims an instance: preferably one that
is switched off, whose ancestors are all on, so it is culled by nothing.

A placed record is {entity: kind, key, host, name, pos, yaw}. Hosts not claimed are left as they
are; a host given up is switched back to how the base level had it.
"""
import level_editor as LE

KINDS = {
    "emitter": {"types": (0x2000FF,), "label": "Emitter", "icon": "✨", "size": [60, 60, 60]},
    "light": {"types": (0x800020, 0x800024), "label": "Light", "icon": "\U0001F4A1", "size": [50, 50, 50]},
    "sound": {"types": (0x200006,), "label": "Sound zone", "icon": "\U0001F50A", "size": [80, 80, 80]},
    "effect": {"types": (0x1000CA,), "label": "Effect group", "icon": "\U0001F386", "size": [70, 70, 70]},
    # The game's own alchemy pickups: a static geom you collect by walking over it. Nothing falls
    # and nothing is simulated, which is why these work in a custom scene where dropped loot does
    # not -- a scene's floor is only solid at runtime, and a dropped item tests static collision.
    "collectable": {"types": (0x100489,), "label": "Collectable", "icon": "\U0001F33F",
                    "size": [40, 40, 40]},
}
_BY_TYPE = {t: k for k, v in KINDS.items() for t in v["types"]}


def _sval(x):
    d = x.op_data
    return d.get("data") if isinstance(d, dict) else d


def hosts(zip_path):
    """Every entity of a placeable kind that has a position: [{i, kind, name, key, label, path,
    on, chain_on, pos_idx, rot_idx}]."""
    import scene_graph as SG
    from PRP import PRPOpCode as OP
    ents = LE.read_level(zip_path)
    byi = {e["i"]: e for e in ents}
    _e, _r, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    by = {o[0]: o for o in objs}
    out = []
    for e in ents:
        kind = _BY_TYPE.get(e["type"])
        if kind is None:
            continue
        rec = by.get(e["i"] + 1)
        if rec is None:
            continue
        pe = SG.object_layout(ins, rec)[0]
        pos = rot = None
        last_str = ""
        j = rec[1]
        while j < pe:
            op = ins[j]
            if op.op_code == OP.Array:
                # Some objects carry the length in the opcode, others (the collectables among them)
                # leave it out entirely -- so the array is measured by the floats that follow it,
                # which is what makes an ingredient's position findable at all.
                n = op.op_data.get("length") if isinstance(op.op_data, dict) else None
                if not n:
                    k, n = j + 1, 0
                    while k < pe and ins[k].op_code == OP.Float32:
                        n += 1
                        k += 1
                if n == 3 and pos is None:
                    pos = j
                elif n == 9 and rot is None:
                    rot = j
            elif op.op_code == OP.String:
                v = _sval(op)
                if isinstance(v, str) and v and "\\" not in v and v not in ("Activate", "Deactivate"):
                    last_str = v
            j += 1
        if pos is None:
            continue
        chain, chain_on = [], True
        r = rec
        while r is not None and r[4] >= 0 and r[4] in by:
            r = by[r[4]]
            pe_ = byi.get(r[0] - 1)
            if pe_ is None:
                break
            chain.append(pe_["name"].split("!")[-1])
            if not pe_["on"] and pe_["type"] not in (0x100021,):
                chain_on = False
        own = e["name"].split("!")[-1]
        # Coins and fruit are a runtime POOL, not placements: all 31 coins sit at 0,0,0 under
        # CoinCTRL and the controller puts them wherever it needs them. Only the ingredients --
        # mushrooms, herbs, flowers -- are authored into the world, so only those are offered.
        if kind == "collectable" and chain and chain[0].upper().endswith("CTRL"):
            continue
        if kind == "emitter":
            key = last_str or own.split("#")[0]
            label = key
        else:
            key = own.split("#")[0]
            label = key
        parent = chain[0] if chain else ""
        out.append({"i": e["i"], "kind": kind, "name": own, "key": key, "label": label,
                    "parent": parent.split("#")[0], "path": " / ".join(reversed(chain[:3])),
                    "on": e["on"], "chain_on": chain_on, "pos_idx": pos, "rot_idx": rot})
    return out


def catalogue(zip_path):
    """What the palette shows: one row per (kind, key): {kind, key, label, parent, count, free}."""
    rows = {}
    for h in hosts(zip_path):
        k = (h["kind"], h["key"])
        r = rows.setdefault(k, {"kind": h["kind"], "key": h["key"], "label": h["label"],
                                "parents": {}, "count": 0, "free": 0})
        r["count"] += 1
        r["parents"][h["parent"]] = r["parents"].get(h["parent"], 0) + 1
        if not h["on"] or h["chain_on"]:
            r["free"] += 1
    out = []
    for r in rows.values():
        r["parent"] = max(r["parents"].items(), key=lambda kv: kv[1])[0] if r["parents"] else ""
        del r["parents"]
        out.append(r)
    out.sort(key=lambda r: (r["kind"], r["label"].lower()))
    return out


def _origin(ins, objs, by, rec):
    """Sum of the ancestors' positions: what this entity's own position is relative to."""
    import scene_graph as SG
    from PRP import PRPOpCode as OP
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


def apply_entities(zip_path, wanted, previous=None):
    """Write placed entity records into the level. Hosts previously used and no longer wanted go
    back to the state the base level had them in. -> records with host filled in (or error)."""
    import scene_graph as SG
    import asset_library as AL
    all_hosts = hosts(zip_path)
    by_i = {h["i"]: h for h in all_hosts}
    entry, reader, ins = LE._read_prp(zip_path)
    objs = SG.walk(ins)
    by = {o[0]: o for o in objs}
    gms, slack = SG.gms_decompress(AL._level_gms(zip_path))
    used = set()
    out = []
    for w in wanted:
        w = dict(w)
        h = by_i.get(w.get("host"))
        if h is None or h["kind"] != w.get("entity") or h["key"] != w.get("key") or h["i"] in used:
            cands = [c for c in all_hosts if c["kind"] == w.get("entity") and c["key"] == w.get("key")
                     and c["i"] not in used]
            cands.sort(key=lambda c: (not c["chain_on"], c["on"], c["i"]))
            h = cands[0] if cands else None
        if h is None:
            w["error"] = "no %s '%s' left in this scene" % (w.get("entity"), w.get("key"))
            out.append(w)
            continue
        used.add(h["i"])
        rec = by[h["i"] + 1]
        origin = _origin(ins, objs, by, rec)
        for k in range(3):
            ins[h["pos_idx"] + 1 + k].op_data = (float(w["pos"][k]) - origin[k],)
        if h["rot_idx"] is not None:
            LE._write_yaw(ins, h["rot_idx"], float(w.get("yaw") or 0))   # as the enemies' groups
        SG.set_active(gms, h["i"], True)
        # the containers above it too, ROOMS included: a child of a switched-off container is
        # never drawn, which is what kept claimed objects in an off room invisible
        SG.activate_chain(gms, by, rec)
        w["host"] = h["i"]
        w["was_on"] = h["on"]
        w.pop("error", None)
        out.append(w)
    for p in (previous or []):
        if p.get("host") is not None and p["host"] not in used and p.get("was_on") is False:
            SG.set_active(gms, p["host"], False)
    import zipfile
    zf = zipfile.ZipFile(zip_path)
    gms_name = next(n for n in zf.namelist() if n.lower().endswith(".gms"))
    zf.close()
    LE._write_prp(zip_path, entry, reader, ins, extra={gms_name: SG.gms_compress(gms, slack)})
    return out
