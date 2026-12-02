"""The GMS <-> PRP pairing: which declaration belongs to which placed object.

A level is two files describing the same entities. The PRP holds their properties as one long
instruction stream; the GMS holds a table of declarations -- name, mesh id, type, and the control
word that decides whether an entity exists at all. Nothing in either file names the other: they are
paired BY ORDER, and until that order was known an entity could be drawn but not switched on, which
is exactly why a placed prop was invisible.

The order comes from BMEdit's SceneObjectPropertiesLoader:

    [Begin(Named)Object]  properties...  [EndObject]
    [Container N]   N x ( [String name] [Begin(Named)Object] props [EndObject] )   <- controllers
    *** the object index advances HERE -- after controllers, before children ***
    [Container M]   M x <object>                                                   <- children

GMS entry i is PRP object i + 1; the extra one is the synthetic ROOT, which owns no declaration.

BMEdit and HBM_GMSTool both MAP each object's properties to do this, which needs a schema per type,
and Mini Ninjas' schemas do not match Blood Money's -- their walk dies a few instructions in. Pairing
does not need the values, only the boundaries, and the format is self-delimiting: scan to the
matching EndObject and read the two container counts. On C01 that consumes 384293 of 384294
instructions, ending exactly on EndOfStream, and the GMS's own primitiveId agrees with the PRP's
PrimId for 8454 static entities with no disagreements.
"""
import struct
import zlib

# The PRP package is vendored and only reaches sys.path once level_editor has set it up, so the
# opcodes are resolved on first use rather than at import.
_OPS = {}


def _ops():
    if not _OPS:
        import level_editor as LE
        LE._prp_available()
        from PRP import PRPOpCode as OP
        _OPS["OP"] = OP
        _OPS["BEGIN"] = (OP.BeginObject, OP.BeginNamedObject)
        _OPS["CONTAINER"] = (OP.Container, OP.NamedContainer)
    return _OPS["OP"], _OPS["BEGIN"], _OPS["CONTAINER"]


DEACTIVATED = 0x400          # ZGEOM::Activate's own flag, in the declaration's control word
CONTROL_OFF = 0x1C           # control word, within a 0x40-byte declaration
PRIMITIVE_OFF = 0x0C         # the entity's mesh id -- what pairs it with a PRP BOUNDING_Static
TYPE_OFF = 0x14


def _count_of(ins, i):
    d = ins[i].op_data

    if isinstance(d, dict):
        return d.get("length", d.get("data", 0))
    if isinstance(d, (list, tuple)):
        return d[0]
    return d


def _end_of_object(ins, i):
    OP, BEGIN, _C = _ops()
    depth = 0
    while i < len(ins):
        op = ins[i].op_code
        if op in BEGIN:
            depth += 1
        elif op == OP.EndObject:
            if depth == 0:
                return i
            depth -= 1
        i += 1
    raise ValueError("unterminated object in the PRP")


def walk(ins):
    """[(objectIndex, firstInstruction, endInstruction, depth, parentIndex, children, controllers)]"""
    OP, BEGIN, CONTAINER = _ops()
    out = []
    state = {"n": 0}

    def visit(i, depth, parent):
        start = i
        if ins[i].op_code not in BEGIN:
            raise ValueError("expected an object at %d, got %s" % (i, ins[i].op_code.name))
        i = _end_of_object(ins, i + 1) + 1
        if ins[i].op_code not in CONTAINER:
            raise ValueError("expected the controllers container at %d" % i)
        nctl = _count_of(ins, i)
        i += 1
        for _ in range(nctl):
            if ins[i].op_code != OP.String:
                raise ValueError("expected a controller name at %d" % i)
            i = _end_of_object(ins, i + 2) + 1
        idx = state["n"]
        state["n"] += 1
        if ins[i].op_code not in CONTAINER:
            raise ValueError("expected the children container at %d" % i)
        nkids = _count_of(ins, i)
        i += 1
        for _ in range(nkids):
            i, _kid = visit(i, depth + 1, idx)
        out.append((idx, start, i, depth, parent, nkids, nctl))
        return i, idx

    visit(0, 0, -1)
    out.sort(key=lambda r: r[0])
    return out


# The container types that GATE visibility. A scene is emptied by setting 0x400 on every entity,
# containers included, and a child of a switched-off container is never drawn however active it is.
# 0x100001 is an ordinary group; 0x100021 is a ROOM/zone container -- and missing that one is why a
# claimed barrel in C02_Bamboo_BridgeFight stayed invisible while one in RuinedVillage (whose room
# happened to be on) worked.
CONTAINERS = (0x100001, 0x100021)


def activate_chain(gms, by, rec, types=CONTAINERS):
    """Switch on every container above this object. -> the entity indices changed."""
    done = []
    r = rec
    while r is not None and r[4] >= 0 and r[4] in by:
        r = by[r[4]]
        if r[0] >= 1 and read_field(gms, r[0] - 1, TYPE_OFF) in types:
            before, after = set_active(gms, r[0] - 1, True)
            if before != after:
                done.append(r[0] - 1)
    return done


def owner_object(objs, instruction):
    """The innermost object whose span contains this instruction."""
    best = None
    for rec in objs:
        if rec[1] <= instruction < rec[2] and (best is None or rec[3] > best[3]):
            best = rec
    return best


def object_layout(ins, rec):
    """Where an object's parts are: (propsEnd, controllersContainer, childrenContainer, firstChild).

    Re-walks one object's own header the way `walk` does, so a caller can edit its child list
    without re-deriving the format.
    """
    OP, BEGIN, CONTAINER = _ops()
    i = _end_of_object(ins, rec[1] + 1) + 1        # past the properties
    props_end = i
    ctl = i
    nctl = _count_of(ins, i)
    i += 1
    for _ in range(nctl):
        i = _end_of_object(ins, i + 2) + 1
    kids = i
    return props_end, ctl, kids, kids + 1


def last_index_in(objs, rec):
    """The highest object index inside this object's span -- its last descendant."""
    return max(o[0] for o in objs if rec[1] <= o[1] < rec[2])


# -- the GMS side ---------------------------------------------------------------------------------
# Container: <i uncompressedSize><i bufferSize><b notCompressed> then a raw deflate stream.
# bufferSize is an allocation hint carrying slack over the payload (C01 +9, test_level +2284), not
# a read length, so the slack is preserved rather than recomputed.
def gms_decompress(raw):
    size, buffer_size, plain = struct.unpack("<iib", raw[:9])
    if plain:
        return bytearray(raw[9:]), buffer_size - (len(raw) - 9)
    body = zlib.decompress(raw[9:], wbits=-15, bufsize=(size + 15) & 0xFFFFFFF0)
    return bytearray(body), buffer_size - (len(raw) - 9)


def gms_compress(body, slack):
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    payload = c.compress(bytes(body)) + c.flush()
    return struct.pack("<iib", len(body), len(payload) + max(slack, 0), 0) + payload


def declaration_offset(gms, entry):
    """Where entry N's 0x40-byte declaration lives in the decompressed GMS."""
    table = struct.unpack_from("<i", gms, 0)[0]
    count = struct.unpack_from("<i", gms, table)[0]
    if not 0 <= entry < count:
        raise IndexError("GMS entry %d out of range (%d entries)" % (entry, count))
    decl, _unk4 = struct.unpack_from("<ii", gms, table + 4 + entry * 8)
    return 4 * (decl & 0xFFFFFF)


def entry_count(gms):
    table = struct.unpack_from("<i", gms, 0)[0]
    return struct.unpack_from("<i", gms, table)[0]


def read_field(gms, entry, field):
    return struct.unpack_from("<I", gms, declaration_offset(gms, entry) + field)[0]


def write_field(gms, entry, field, value):
    struct.pack_into("<I", gms, declaration_offset(gms, entry) + field, int(value) & 0xFFFFFFFF)


def set_active(gms, entry, on=True):
    """Switch an entity on or off. Returns the control word before and after.

    An entity switched off here is not drawn and not collided with, whatever its mesh says -- which
    is what made props handed to one of these invisible.
    """
    at = declaration_offset(gms, entry) + CONTROL_OFF
    before = struct.unpack_from("<I", gms, at)[0]
    after = (before & ~DEACTIVATED) if on else (before | DEACTIVATED)
    struct.pack_into("<I", gms, at, after)
    return before, after


# -- creating an entity ---------------------------------------------------------------------------
# An entity exists in two places and is paired by ORDER, so adding one means inserting into both at
# the same ordinal. Neither insert has to disturb what is already there:
#
#   * a table entry points at its declaration by OFFSET, so the new 0x40-byte declaration goes at
#     the end of the file and nothing moves;
#   * the entry table is reached through header +0x00, so a grown copy of it also goes at the end
#     and only that one header word changes. Growing it in place would have shifted the sections
#     after it, and the offsets into them are not all known.
#
# GeomStats (header +0x10) is a per-type budget the engine allocates from: type 0x200002 is budgeted
# 3622 against 3541 actual, so there is room, but the count is raised anyway to keep it honest.
DECL_SIZE = 0x40
NAME_OFF = 0x00
UNK4_OFF = 0x04
# The one field that is unique across every entity in the file (9290 of 9290 distinct, while no
# other field comes close). It is the engine's handle for an entity, so a clone MUST be given a
# fresh one -- duplicating it crashes the level on load.
INSTANCE_OFF = 0x30
# +0x08 is this entity's own 16-byte transform block; +0x04 points at a SHARED default one that
# thousands of entities reference, so only +0x08 is copied per entity.
XFORM_OFF = 0x08
XFORM_SIZE = 16


def next_instance_id(gms):
    """An instance id no entity is using. Cloning a declaration would otherwise duplicate one."""
    table = struct.unpack_from("<i", gms, 0)[0]
    count = struct.unpack_from("<i", gms, table)[0]
    return max(read_field(gms, i, INSTANCE_OFF) for i in range(count)) + 1


def gms_entry(gms, entry):
    table = struct.unpack_from("<i", gms, 0)[0]
    return struct.unpack_from("<ii", gms, table + 4 + entry * 8)


# The GMS header, from BMEdit's GMSSectionOffsets. Reading only the first 0x20 bytes of it is what
# made a grown entry table crash the level: PATH_FINDER_DATA at +0x34 points at the 560 KB section
# that follows the table, and leaving it 8 bytes behind its data fed the loader garbage.
# +0x0c is a constant 4, and +0x3c is the next-instance-id counter -- neither is an offset.
SECTION_OFFSETS = (0x00, 0x10, 0x14, 0x18, 0x1c, 0x20, 0x24, 0x28, 0x30, 0x34, 0x38, 0x40, 0x44)
NEXT_INSTANCE_OFF = 0x3c
ROOT_OF_GROUP = 0x1000000
DEPTH_SHIFT = 25


def gms_tree(gms):
    """The parent of every entity, as the engine derives it. entity 0 is the synthetic ROOT.

    The GMS stores the hierarchy as a stack machine in the entry's own word: the top 7 bits say how
    many levels to POP before reading the parent off the stack, and bit 24 says whether to PUSH this
    entity as a new group. Verified against the PRP walk: 9290 of 9290 parents agree.
    """
    table = struct.unpack_from("<I", gms, 0)[0]
    count = struct.unpack_from("<i", gms, table)[0]
    flags = [1 << DEPTH_SHIFT] + [struct.unpack_from("<I", gms, table + 4 + j * 8)[0]
                                  for j in range(count)]
    parent = [0] * (count + 1)
    path = [0]
    for i in range(1, count + 1):
        path = path[:len(path) - (flags[i] >> DEPTH_SHIFT)]
        parent[i] = path[-1]
        if flags[i] & ROOT_OF_GROUP:
            path.append(i)
    return parent


def gms_rebuild_flags(gms, objs):
    """Rewrite every entry's depth bits and group flag from the PRP tree.

    Deriving them beats patching one: inserting an entity changes the stack the entries AFTER it pop
    from, so its neighbours' pop counts change too. Recomputing the lot cannot leave a stale one.
    Verified to reproduce an untouched level's bits exactly, 9290 of 9290.
    """
    gms = bytearray(gms)
    table = struct.unpack_from("<I", gms, 0)[0]
    count = struct.unpack_from("<i", gms, table)[0]
    ordered = sorted(objs, key=lambda r: r[0])
    kids = {}
    for o in ordered:
        kids[o[4]] = kids.get(o[4], 0) + 1
    path = [0]
    for o in ordered:
        i = o[0]
        if i == 0:
            continue
        parent = o[4]
        idx = len(path) - 1 - path[::-1].index(parent)
        rd = len(path) - idx - 1
        path = path[:idx + 1]
        is_group = kids.get(i, 0) > 0
        at = table + 4 + (i - 1) * 8
        word = struct.unpack_from("<I", gms, at)[0]
        word = (word & 0x00FFFFFF) | (rd << DEPTH_SHIFT) | (ROOT_OF_GROUP if is_group else 0)
        struct.pack_into("<I", gms, at, word)
        if is_group:
            path.append(i)
    return bytes(gms)


def gms_insert_entity(gms, buf, at, template_entry, name, objs, primitive=0, active=True,
                      decl_entry=None):
    """Insert an entity at ordinal `at`, cloned from `template_entry`. -> (gms, buf).

    `objs` is the PRP walk AFTER the matching object was inserted: the hierarchy bits are derived
    from it, so the two files cannot disagree about the tree.
    """
    gms = bytearray(gms)
    buf = bytearray(buf)
    table = struct.unpack_from("<I", gms, 0)[0]
    count = struct.unpack_from("<i", gms, table)[0]
    if not 0 <= at <= count:
        raise IndexError("ordinal %d out of range for %d entries" % (at, count))

    entries = [struct.unpack_from("<ii", gms, table + 4 + i * 8) for i in range(count)]
    src_decl, src_unk4 = entries[template_entry]
    # The DECLARATION is copied from an entity that provably renders, while the table entry's `unk4`
    # comes from the template chosen for having 0 there. They are separate on purpose: the control
    # word at +0x1c carries far more than the deactivated bit -- a template picked only for its type
    # gave 0x260 where every drawing entity of that type has 0x201f2, and the prop never appeared.
    decl_src = entries[decl_entry][0] if decl_entry is not None else src_decl
    src_at = 4 * (decl_src & 0xFFFFFF)
    decl = bytearray(gms[src_at:src_at + DECL_SIZE])

    # The engine keeps its own next-instance counter in the header; the id must be unique (it is the
    # one field that is distinct for all 9290 entities) and the counter has to move with it.
    instance = struct.unpack_from("<I", gms, NEXT_INSTANCE_OFF)[0]
    if instance <= max(read_field(gms, i, INSTANCE_OFF) for i in range(count)):
        instance = max(read_field(gms, i, INSTANCE_OFF) for i in range(count)) + 1
    want_type = struct.unpack_from("<I", decl, TYPE_OFF)[0]

    name_off = len(buf)
    buf += name.encode("latin-1", "replace") + bytes([0])
    while len(buf) % 4:
        buf += bytes([0])
    struct.pack_into("<I", decl, NAME_OFF, name_off)
    struct.pack_into("<I", decl, PRIMITIVE_OFF, primitive)
    struct.pack_into("<I", decl, INSTANCE_OFF, instance)
    ctl = struct.unpack_from("<I", decl, CONTROL_OFF)[0]
    struct.pack_into("<I", decl, CONTROL_OFF,
                     (ctl & ~DEACTIVATED) if active else (ctl | DEACTIVATED))

    # grow the table where it stands; declarations that live after it follow the shift
    entries.insert(at, (0, src_unk4))
    old_end = table + 4 + count * 8
    entries = [((d & 0xFF000000) | ((d & 0xFFFFFF) + 2), u)
               if d and 4 * (d & 0xFFFFFF) >= old_end else (d, u)
               for d, u in entries]
    grown = bytearray(struct.pack("<i", count + 1))
    for d, u in entries:
        grown += struct.pack("<ii", d, u)
    gms = bytearray(gms[:table]) + grown + bytearray(gms[old_end:])
    for off in SECTION_OFFSETS:
        v = struct.unpack_from("<I", gms, off)[0]
        if table < v < len(gms):
            struct.pack_into("<I", gms, off, v + 8)

    # +0x08 points at a 16-byte transform block that belongs to THIS entity -- for 1735 entities in
    # C01 it sits immediately before their own declaration, so the region is interleaved
    # [transform][declaration]. A clone left it pointing at the donor's block, so two entities shared
    # one; the level loaded but restarting it crashed. Give the new entity its own copy.
    while len(gms) % 4:
        gms += bytes([0])
    xform_src = struct.unpack_from("<I", decl, XFORM_OFF)[0]
    if 0 < xform_src and xform_src + XFORM_SIZE <= len(gms):
        xform_at = len(gms)
        gms += gms[xform_src:xform_src + XFORM_SIZE]
        struct.pack_into("<I", decl, XFORM_OFF, xform_at)
    decl_at = len(gms)
    gms += decl
    struct.pack_into("<ii", gms, table + 4 + at * 8, decl_at // 4, src_unk4)
    struct.pack_into("<I", gms, NEXT_INSTANCE_OFF, instance + 1)

    # per-type budget, then the hierarchy bits for every entry
    stats = struct.unpack_from("<i", gms, 0x10)[0]
    for i in range(struct.unpack_from("<i", gms, stats)[0]):
        t, c, _u8 = struct.unpack_from("<ili", gms, stats + 4 + i * 12)
        if (t & 0xFFFFFFFF) == want_type:
            struct.pack_into("<l", gms, stats + 4 + i * 12 + 4, c + 1)
            break
    return gms_rebuild_flags(gms, objs), bytes(buf)


def prp_insert_child(ins, objs, group_rec, template_rec):
    """Add a copy of `template_rec` as the last child of `group_rec`. -> (instructions, ordinal).

    The copy goes after the group's existing children, so every object already in the file keeps its
    number and only things AFTER the group shift -- and they shift by exactly one, which is what the
    GMS insert then mirrors.

    The group's children container is a count, so it has to be raised: miss that and the loader
    stops before the new child and the rest of the stream is read as the wrong thing.
    """
    OP, BEGIN, CONTAINER = _ops()
    _props, _ctl, kids, _first = object_layout(ins, group_rec)
    n = _count_of(ins, kids)

    block = [_clone_instruction(x) for x in ins[template_rec[1]:template_rec[2]]]
    at = group_rec[2]                                   # after the last existing child
    out = list(ins[:at]) + block + list(ins[at:])

    kid_ins = out[kids]
    if isinstance(kid_ins.op_data, dict):
        d = dict(kid_ins.op_data)
        d["length"] = n + 1
        kid_ins.op_data = d
    else:
        kid_ins.op_data = n + 1

    ordinal = last_index_in(objs, group_rec) + 1        # the new object's index in the walk
    return out, ordinal


def _clone_instruction(x):
    """A standalone copy of one instruction, so editing the copy cannot touch the original.

    Built rather than deep-copied: PRPInstruction exposes op_data as a property, which confuses
    copy.deepcopy into assigning over the descriptor.
    """
    from PRP import PRPInstruction
    d = x.op_data
    if isinstance(d, dict):
        d = dict(d)
    elif isinstance(d, list):
        d = list(d)
    return PRPInstruction(x.op_code, d)


# -- the group census (CLUSTER_INFO, header +0x14) ------------------------------------------------
# Every entity is counted once, in its PARENT GROUP's cluster: the 24 words of a cluster sum to that
# group's direct-child count, and the grand total over all clusters equals the entity count exactly
# (9124 of 9124 in C01). Groups map to the NON-EMPTY clusters in order -- 1824 of 1824 match.
#
# Within a cluster the slot is `slotOfType(typeId) + 8 * (declaration[0x34] / 256)`: three blocks of
# eight, the block chosen by that field's three values (0, 256, 512). Derived from the file itself
# and checked by rebuilding the census: 1698 groups reproduced, none wrong.
#
# Adding an entity without raising its count leaves the engine allocating for one fewer than the
# file contains, and the level crashes on load.
CLUSTER_WORDS = 24
CLUSTER_BYTES = CLUSTER_WORDS * 4
BLOCK_FIELD = 0x34


def _clusters(gms):
    at = struct.unpack_from("<I", gms, 0x14)[0]
    n = struct.unpack_from("<I", gms, at)[0]
    return at, n


def group_indices(gms):
    """Entity indices of every group, root first -- the order clusters are stored in."""
    table = struct.unpack_from("<I", gms, 0)[0]
    count = struct.unpack_from("<i", gms, table)[0]
    return [0] + [j + 1 for j in range(count)
                  if struct.unpack_from("<I", gms, table + 4 + j * 8)[0] & ROOT_OF_GROUP]


def cluster_slot_map(gms):
    """{typeId: slot within a block}, learned from groups whose children are all one kind."""
    at, n = _clusters(gms)
    table = struct.unpack_from("<I", gms, 0)[0]
    count = struct.unpack_from("<i", gms, table)[0]
    nonempty = [k for k in range(n)
                if any(struct.unpack_from("<24I", gms, at + 4 + k * CLUSTER_BYTES))]
    parent = gms_tree(gms)
    kids = {}
    for i in range(1, count + 1):
        kids.setdefault(parent[i], []).append(i)
    out = {}
    for gi, g in enumerate(group_indices(gms)):
        if gi >= len(nonempty):
            break
        words = struct.unpack_from("<24I", gms, at + 4 + nonempty[gi] * CLUSTER_BYTES)
        used = [(s, v) for s, v in enumerate(words) if v]
        sig = set()
        for k in kids.get(g, []):
            sig.add((read_field(gms, k - 1, TYPE_OFF),
                     read_field(gms, k - 1, BLOCK_FIELD) // 256))
        if len(sig) == 1 and len(used) == 1:
            (t, b), = sig
            out.setdefault(t, set()).add(used[0][0] - 8 * b)
    return {t: s.pop() for t, s in out.items() if len(s) == 1}


def cluster_bump(gms, group_entity, type_id, block_field, delta=1):
    """Count one more (or fewer) child of this kind into a group's census."""
    gms = bytearray(gms)
    at, n = _clusters(gms)
    nonempty = [k for k in range(n)
                if any(struct.unpack_from("<24I", gms, at + 4 + k * CLUSTER_BYTES))]
    groups = group_indices(gms)
    if group_entity not in groups:
        raise ValueError("entity %d is not a group" % group_entity)
    gi = groups.index(group_entity)
    if gi >= len(nonempty):
        raise ValueError("that group has no cluster")
    slot = cluster_slot_map(gms).get(type_id)
    if slot is None:
        raise ValueError("no cluster slot is known for type 0x%x" % type_id)
    slot += 8 * (block_field // 256)
    off = at + 4 + nonempty[gi] * CLUSTER_BYTES + slot * 4
    struct.pack_into("<I", gms, off, struct.unpack_from("<I", gms, off)[0] + delta)
    return bytes(gms)


def census_total(gms):
    """The grand total of every cluster -- must equal the entity count."""
    at, n = _clusters(gms)
    return sum(sum(struct.unpack_from("<24I", gms, at + 4 + k * CLUSTER_BYTES)) for k in range(n))
