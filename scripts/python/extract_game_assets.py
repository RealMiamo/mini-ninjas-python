"""Bulk-extract the game's SUPPORTED assets into plain files the Mod Studio can load without any
PRM/TEX parsing at browse time:

  * textures -> PNG   (every unique DXT1/DXT5 texture, decoded transpose-correct)
  * models   -> OBJ   (every static mesh we can pair VERTEX+INDEX for, positions + UVs where the
                       vertex stride tells us the layout; geometry only — no skinning/material)

"Supported files only": textures decode fully; meshes are the paired-buffer static geometry that
export_prm_obj2 already proved coherent. Skinned characters, material bindings and exotic vertex
formats are intentionally skipped for now (the studio can't use them yet).

Output layout (under a game-assets root):
  <root>/textures/<name>.png          + textures.json  [{name,w,h,file}]
  <root>/models/model_<sig>.obj       + models.json    [{id,file,verts,tris,stride,uv,bbox,levels}]

Reused by the Mod Studio (mod_studio_app.extract_assets). Run standalone:
  python Tools/extract_game_assets.py <game_or_assets_root> [out_root]
"""
import sys, os, json, struct, zipfile, hashlib, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from PIL import Image
from prm_parser import PRMReader

_EXCLUDE = ("loader", "noenemies", "_ne.")


# ── textures (self-contained DXT decode; no tex_to_png import side effects) ────
def _c565(c):
    r = (c >> 11) & 31; g = (c >> 5) & 63; b = c & 31
    return (r << 3 | r >> 2, g << 2 | g >> 4, b << 3 | b >> 2)


def _dxt_decode(data, w, h, dxt5, punch=False):
    out = bytearray(w * h * 4); bpb = 16 if dxt5 else 8; bx = (w + 3) // 4
    for by in range((h + 3) // 4):
        for bxi in range(bx):
            o = (by * bx + bxi) * bpb
            if o + bpb > len(data):
                break
            if dxt5:
                a0, a1 = data[o], data[o + 1]; abits = int.from_bytes(data[o + 2:o + 8], 'little'); co = o + 8
            else:
                co = o
            c0, c1 = struct.unpack_from('<HH', data, co); bits = struct.unpack_from('<I', data, co + 4)[0]
            col = [_c565(c0), _c565(c1)]
            if c0 > c1 or dxt5:
                col.append(tuple((2 * col[0][i] + col[1][i]) // 3 for i in range(3)))
                col.append(tuple((col[0][i] + 2 * col[1][i]) // 3 for i in range(3)))
            else:
                col.append(tuple((col[0][i] + col[1][i]) // 2 for i in range(3))); col.append((0, 0, 0))
            for py in range(4):
                for px in range(4):
                    x = bxi * 4 + px; y = by * 4 + py
                    if x >= w or y >= h:
                        continue
                    ci = (bits >> (2 * (py * 4 + px))) & 3; r, g, b = col[ci]
                    a = 255
                    if punch and (not dxt5) and c0 <= c1 and ci == 3:
                        a = 0   # DXT1 1-bit-alpha mode: index 3 is transparent, not opaque black
                    if dxt5:
                        ac = (abits >> (3 * (py * 4 + px))) & 7
                        if a0 > a1:
                            a = [a0, a1, (6 * a0 + a1) // 7, (5 * a0 + 2 * a1) // 7, (4 * a0 + 3 * a1) // 7,
                                 (3 * a0 + 4 * a1) // 7, (2 * a0 + 5 * a1) // 7, (a0 + 6 * a1) // 7][ac]
                        else:
                            a = [a0, a1, (4 * a0 + a1) // 5, (3 * a0 + 2 * a1) // 5, (2 * a0 + 3 * a1) // 5,
                                 (a0 + 4 * a1) // 5, 0, 255][ac]
                    p = (y * w + x) * 4; out[p:p + 4] = bytes((r, g, b, a))
    return bytes(out)


def _tex_entries(data):
    """Raw 1TXD scan (from tex_extract): returns [{nm,w,h,fc,ps,H,bpb}]."""
    MAG = b'1TXD1TXD'; pos = 0; out = []
    while True:
        i = data.find(MAG, pos)
        if i < 0:
            break
        pos = i + 8
        if i < 4:
            continue
        try:
            esz = struct.unpack_from('<I', data, i - 4)[0]
            wh, m = struct.unpack_from('<II', data, i + 12); w, h = wh & 0xffff, wh >> 16
            if not (w and h and (w & (w - 1)) == 0 and (h & (h - 1)) == 0 and w <= 4096 and h <= 4096):
                continue
            nu = data.index(b'\0', i + 32); nm = data[i + 32:nu].decode('latin-1', 'replace')
        except Exception:
            continue
        ps = nu + 1; pb = esz - (ps - (i - 4))
        if pb <= 0:
            continue
        H = 4; avail = pb - H

        def chain(bpb, levels, w=w, h=h):
            t = 0; ww, hh = w, h
            for _ in range(levels):
                t += max(1, (ww + 3) // 4) * max(1, (hh + 3) // 4) * bpb; ww = max(1, ww // 2); hh = max(1, hh // 2)
            return t
        c1, c5 = chain(8, max(1, m)), chain(16, max(1, m))
        if abs(avail - c1) <= 64:
            bpb, fc = 8, 'DXT1'
        elif abs(avail - c5) <= 64:
            bpb, fc = 16, 'DXT5'
        else:
            continue
        out.append({'nm': nm, 'w': w, 'h': h, 'fc': fc, 'ps': ps, 'H': H, 'bpb': bpb})
    return out


# The textures for the studio's current supported subjects (Hiro + gear + the followers). Used by
# the "Import subjects" flow so it pulls only these from the game, not the whole 2000-mesh library.
SUBJECT_TEXTURES = {
    "Characters/Ninja/MiniNinja01",      # Hiro body
    "Characters/Ninja/Hat_01",           # hat
    "Characters/Ninja/Hiro_Scroll_01",   # backpack
    "Characters/Ninja/Futo_01",
    "Characters/Ninja/Master",
    "Characters/Ninja/Kunoichi_01",
    "Characters/Ninja/Suzume",
    "Characters/Ninja/Tora",
    "Weapons/Sword_Ninja_01_WPN_LN",     # sword
    "Weapons/Bow_Ninja_01_WPN_LN",       # Shun's bow
    "Weapons/Club_Samurai_Large_01_WPN_LN",  # Futo's hammer head
}


def extract_textures(tex_bytes, out_dir, seen, manifest, allow=None):
    n = 0
    for e in _tex_entries(tex_bytes):
        if allow is not None and e['nm'] not in allow:
            continue
        if e['nm'] in seen:
            continue
        # dims are stored TRANSPOSED -> decode at (h, w) (square unaffected)
        w, h = e['h'], e['w']
        ls0 = max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * e['bpb']
        start = e['ps'] + e['H']
        px = tex_bytes[start:start + ls0]
        if len(px) < ls0:
            continue
        try:
            rgba = _dxt_decode(px, w, h, e['fc'] == 'DXT5')
        except Exception:
            continue
        seen.add(e['nm'])
        safe = e['nm'].replace('/', '_').replace('\\', '_') + f"_{w}x{h}.png"
        Image.frombytes('RGBA', (w, h), rgba).save(os.path.join(out_dir, safe))
        manifest.append({"name": e['nm'], "w": w, "h": h, "file": "textures/" + safe})
        n += 1
    return n


# ── complete texture export (every format, not just DXT1) ────────────────────
# _tex_entries above scans for the 1TXD magic only, so it sees 299 of C01's 691 textures and misses
# the 358 stored as raw 32-bit plus the DXT3/DXT5 ones. That is fine for the subjects import (which
# asks for named DXT1 character sheets) and generate_subjects.py depends on its exact behaviour, so
# the complete scan lives here separately rather than changing it underneath them.
#
# The magic IS the format code, stored reversed the way a little-endian DWORD read of a fourcc comes
# out: 1TXD=DXT1, 3TXD=DXT3, 5TXD=DXT5, ABGR=RGBA. Channel order for the raw format was confirmed
# empirically rather than assumed -- Effects/Fire/Fire_01 decodes orange (R179 G113 B5) as plain
# RGBA, while a reversed reading makes it pink and a BGRA reading makes it blue.
#
# 4A61 reads back as "16A4" = 16-bit, 4-bit alpha, i.e. D3DFMT_A4R4G4B4. Identified from the data
# rather than the name: every such texture holds exactly 16 distinct u16 values that differ ONLY in
# the top nibble, with the low 12 bits pinned at 0x000 or 0xFFF — a solid black or white decal
# carrying a 16-level alpha mask, which is precisely A4R4G4B4 with a constant colour.
_TEX_MAGICS = {b'1TXD1TXD': 'DXT1', b'3TXD3TXD': 'DXT3', b'5TXD5TXD': 'DXT5',
               b'ABGRABGR': 'ABGR', b'4A614A61': 'A4R4G4B4'}
_TEX_BPB = {'DXT1': 8, 'DXT3': 16, 'DXT5': 16}          # per 4x4 block
_TEX_BPP = {'ABGR': 4, 'A4R4G4B4': 2}                   # per pixel (uncompressed)


def _tex_entries_all(data):
    """Every texture entry, of every format. Each entry's mip 0 is length-prefixed, so the real
    size is read rather than inferred, and an entry whose prefix disagrees with its dimensions is
    skipped as a false positive."""
    out = []
    for mag, fc in _TEX_MAGICS.items():
        pos = 0
        while True:
            i = data.find(mag, pos)
            if i < 0:
                break
            pos = i + 8
            if i < 4:
                continue
            try:
                wh = struct.unpack_from('<I', data, i + 12)[0]
                w, h = wh & 0xffff, wh >> 16
                if not (w and h and (w & (w - 1)) == 0 and (h & (h - 1)) == 0
                        and w <= 4096 and h <= 4096):
                    continue
                nu = data.index(b'\0', i + 32)
                nm = data[i + 32:nu].decode('latin-1', 'replace')
                ls0 = struct.unpack_from('<I', data, nu + 1)[0]
            except Exception:
                continue
            bpp = _TEX_BPP.get(fc)
            want = (w * h * bpp) if bpp else \
                max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * _TEX_BPB[fc]
            if ls0 != want:
                continue
            out.append({'nm': nm, 'w': w, 'h': h, 'fc': fc, 'ps': nu + 1, 'H': 4,
                        'bpb': bpp or _TEX_BPB[fc], 'ls0': ls0})
    return out


def _dxt3_decode(data, w, h):
    """DXT3 = 8 bytes of 4-bit-per-texel alpha, then a DXT1 colour block (always 4-colour mode)."""
    out = bytearray(_dxt_decode(bytes(data), w, h, True))     # colours land right; alpha does not
    bx = (w + 3) // 4
    for by in range((h + 3) // 4):
        for bxi in range(bx):
            o = (by * bx + bxi) * 16
            if o + 16 > len(data):
                break
            abits = int.from_bytes(data[o:o + 8], 'little')
            for py in range(4):
                for px in range(4):
                    x, y = bxi * 4 + px, by * 4 + py
                    if x >= w or y >= h:
                        continue
                    a4 = (abits >> (4 * (py * 4 + px))) & 0xF
                    out[(y * w + x) * 4 + 3] = a4 * 17        # 0..15 -> 0..255
    return bytes(out)


def _argb4_decode(data, w, h):
    """D3DFMT_A4R4G4B4: one LE u16 per texel, nibbles A R G B from the top down."""
    n = w * h
    out = bytearray(n * 4)
    for i, v in enumerate(struct.unpack_from('<%dH' % n, data, 0)):
        o = i * 4
        out[o] = ((v >> 8) & 0xF) * 17          # 0..15 -> 0..255
        out[o + 1] = ((v >> 4) & 0xF) * 17
        out[o + 2] = (v & 0xF) * 17
        out[o + 3] = ((v >> 12) & 0xF) * 17
    return bytes(out)


_PUNCH_MIN = 0.10


def _dxt1_punch_fraction(data, w, h):
    """Share of texels that DXT1's 3-colour mode would mark transparent.

    Whether that mode MEANS transparency is a property of the material, not the texture, so it can't
    be read off a .TEX -- but the two cases separate cleanly by volume. Measured over C01: real cutout
    art (grass, debris, bees, water rings) sits above 20%, while solid objects rendered opaque (Hiro
    0.09%, barrels, swords, Master, wall paintings) stay under 5%, where the handful of index-3 texels
    are just dark detail the encoder happened to store in 3-colour mode. Decoding those as holes
    speckles an otherwise opaque texture, which is what makes an exported character look broken.
    """
    n = min(len(data) // 8, max(1, (w + 3) // 4) * max(1, (h + 3) // 4))
    if n <= 0:
        return 0.0
    vals = struct.unpack_from('<%dI' % (n * 2), data, 0)
    hits = 0
    for i in range(n):
        cc = vals[i * 2]                                  # c0 in the low word, c1 in the high
        if (cc & 0xFFFF) <= (cc >> 16):
            b = vals[i * 2 + 1]
            # count 2-bit fields equal to 3, without visiting all 16 individually
            hits += bin(b & (b >> 1) & 0x55555555).count('1')
    return hits / float(n * 16)


def _decode_entry(px, w, h, fc, punch=None):
    """`punch`: None asks the heuristic above; True/False is a caller that KNOWS.

    The material is the authority -- whether DXT1's 3-colour mode means transparency is a property
    of how the texture is used, not of the texture. The tent canvas is 5.4% punch-through texels and
    the flag 4.9%, both under the heuristic's 10%, so both decoded opaque and their transparent
    texels came out BLACK (index 3 of a 3-colour block is black). Their material says BENA=1,
    BMOD='TRANS', so a caller who has read the .MAT can simply say so.
    """
    if fc == 'DXT1':
        if punch is None:
            punch = _dxt1_punch_fraction(px, w, h) >= _PUNCH_MIN
        return _dxt_decode(px, w, h, False, punch=bool(punch))
    if fc == 'ABGR':
        return bytes(px[:w * h * 4])
    if fc == 'A4R4G4B4':
        return _argb4_decode(px, w, h)
    if fc == 'DXT3':
        return _dxt3_decode(px, w, h)
    return _dxt_decode(px, w, h, fc == 'DXT5')


def extract_textures_all(tex_bytes, out_dir, seen, manifest):
    """Every texture in one .TEX to PNG, skipping names already in `seen`. Pass one shared `seen`
    across levels and repeats between levels collapse to a single file."""
    n = 0
    # The game's texture names are case-sensitive and a few differ ONLY by case
    # (Userinterface/Osd/Inventory_scrolls_diagonal vs .../inventory_scrolls_diagonal), which on
    # Windows means the second silently overwrites the first. Track taken filenames case-insensitively
    # and suffix a clash. Derived from `manifest` so the scope follows the caller: per level for a
    # single export, across all levels when one manifest is shared.
    taken = {m['file'].lower() for m in manifest}
    for e in _tex_entries_all(tex_bytes):
        if e['nm'] in seen:
            continue
        w, h = e['h'], e['w']                 # dims are stored TRANSPOSED (square unaffected)
        px = tex_bytes[e['ps'] + 4:e['ps'] + 4 + e['ls0']]
        if len(px) < e['ls0']:
            continue
        try:
            rgba = _decode_entry(px, w, h, e['fc'])
            img = Image.frombytes('RGBA', (w, h), rgba)
        except Exception:
            continue
        seen.add(e['nm'])
        stem = e['nm'].replace('/', '_').replace('\\', '_') + f"_{w}x{h}"
        safe = stem + ".png"
        k = 2
        while safe.lower() in taken:
            safe = f"{stem}_{k}.png"
            k += 1
        taken.add(safe.lower())
        img.save(os.path.join(out_dir, safe))
        manifest.append({"name": e['nm'], "w": w, "h": h, "fmt": e['fc'], "file": safe})
        n += 1
    return n


# ── models (paired VERTEX+INDEX static geometry, +UV by stride) ───────────────
_UV_OFF = {0x28: 20, 0x34: 36}   # V40 (weapons) uv@20 v-flipped, V52 (skinned) uv@36


def _verts_uvs(chunk_data, stride, count):
    pos = []; uvs = []; uoff = _UV_OFF.get(stride)
    for k in range(count):
        b = k * stride
        if b + 12 > len(chunk_data):
            break
        pos.append(struct.unpack_from('<fff', chunk_data, b))
        if uoff is not None and b + uoff + 8 <= len(chunk_data):
            u, v = struct.unpack_from('<ff', chunk_data, b + uoff)
            uvs.append((u, 1.0 - v))          # game V is flipped vs OBJ
    return pos, (uvs if uoff is not None and len(uvs) == len(pos) else None)


def _best_index(r, vidx, vcount, window=18):
    best = None; best_score = -1
    lo = max(0, vidx - window); hi = min(len(r.chunks), vidx + window + 1)
    for j in range(lo, hi):
        ch = r.chunks[j]
        if ch.recognized != "INDEX":
            continue
        idx = ch.header.get("indices", [])
        if len(idx) < 6 or len(idx) % 3:
            continue
        mx = max(idx)
        if mx >= vcount:
            continue
        coverage = (mx + 1) / vcount
        score = coverage * 1000 - abs(j - vidx)
        if coverage >= 0.5 and score > best_score:
            best_score = score; best = idx
    return best


def _sig(pos, tris, stride):
    bb = [min(p[i] for p in pos) for i in range(3)] + [max(p[i] for p in pos) for i in range(3)]
    h = hashlib.md5()
    h.update(struct.pack('<iiI', len(pos), len(tris), stride))
    for v in bb:
        h.update(struct.pack('<f', v))
    for k in (0, len(pos) // 2, len(pos) - 1):     # a few sample verts disambiguate same-count meshes
        h.update(struct.pack('<fff', *pos[k]))
    return h.hexdigest()[:12], [round(x, 3) for x in bb]


def extract_models_from_prm(prm_path, out_dir, seen_sigs, manifest, level):
    r = PRMReader(prm_path).parse()
    n = 0
    for ch in r.chunks:
        if not ch.recognized.startswith("VERTEX"):
            continue
        vc = ch.header.get("count", 0)
        if vc < 16:
            continue
        idx = _best_index(r, ch.index, vc)
        if not idx:
            continue
        stride = ch.header.get("stride", 0)
        pos, uvs = _verts_uvs(ch.data, stride, vc)
        if len(pos) < 16 or len(idx) < 12:
            continue
        # skip degenerate/garbage geometry (NaN/inf or absurd coordinates)
        if not all(all(-1e6 < c < 1e6 for c in p) for p in pos):
            continue
        sig, bbox = _sig(pos, idx, stride)
        if sig in seen_sigs:
            seen_sigs[sig]["levels"].append(level) if level not in seen_sigs[sig]["levels"] else None
            continue
        fn = f"model_{sig}.obj"
        with open(os.path.join(out_dir, fn), "w") as f:
            f.write(f"# Mini Ninjas static mesh (stride {stride}, {len(pos)} v / {len(idx)//3} tris)\n")
            for x, y, z in pos:
                f.write("v %.5f %.5f %.5f\n" % (x, y, z))
            if uvs:
                for u, v in uvs:
                    f.write("vt %.5f %.5f\n" % (u, v))
            for t in range(0, len(idx) - 2, 3):
                a, b, c = idx[t] + 1, idx[t + 1] + 1, idx[t + 2] + 1
                if uvs:
                    f.write(f"f {a}/{a} {b}/{b} {c}/{c}\n")
                else:
                    f.write(f"f {a} {b} {c}\n")
        rec = {"id": sig, "file": "models/" + fn, "verts": len(pos), "tris": len(idx) // 3,
               "stride": stride, "uv": bool(uvs), "bbox": bbox, "levels": [level]}
        seen_sigs[sig] = rec
        manifest.append(rec)
        n += 1
    return n


# ── driver ────────────────────────────────────────────────────────────────────
def _level_zips(root):
    import glob
    return [p for p in glob.glob(os.path.join(root, "Scenes", "Locations", "C*", "*.zip"))
            if not any(s in os.path.basename(p).lower() for s in _EXCLUDE)]


def extract_all(root, out_root=None, cb=None, subjects_only=False):
    """Extract textures + models from every level zip under `root` into `out_root` (default `root`).
    subjects_only=True imports ONLY the current supported subjects' textures (SUBJECT_TEXTURES) and
    skips the full model dump — fast, and all the studio's built-in subjects actually use.
    Returns {textures, models, levels}."""
    out_root = out_root or root
    tex_dir = os.path.join(out_root, "textures"); mdl_dir = os.path.join(out_root, "models")
    os.makedirs(tex_dir, exist_ok=True); os.makedirs(mdl_dir, exist_ok=True)
    zips = _level_zips(root)
    if not zips:
        raise FileNotFoundError(f"no level zips under {root}\\Scenes\\Locations")
    allow = SUBJECT_TEXTURES if subjects_only else None

    tex_seen = set(); tex_manifest = []
    sig_seen = {}; mdl_manifest = []
    for zp in zips:
        level = os.path.splitext(os.path.basename(zp))[0]
        if cb:
            cb(f"{'Importing' if subjects_only else 'Extracting'} {level}…")
        with zipfile.ZipFile(zp) as z:
            names = z.namelist()
            tex_entry = next((n for n in names if n.upper().endswith(".TEX")), None)
            prm_entry = next((n for n in names if n.upper().endswith(".PRM")), None)
            if tex_entry:
                extract_textures(z.read(tex_entry), tex_dir, tex_seen, tex_manifest, allow=allow)
            if prm_entry and not subjects_only:
                with tempfile.NamedTemporaryFile(suffix=".prm", delete=False) as tf:
                    tf.write(z.read(prm_entry)); tmp = tf.name
                try:
                    extract_models_from_prm(tmp, mdl_dir, sig_seen, mdl_manifest, level)
                finally:
                    os.remove(tmp)

    json.dump(sorted(tex_manifest, key=lambda x: x["name"]),
              open(os.path.join(out_root, "textures.json"), "w"), indent=1)
    json.dump(sorted(mdl_manifest, key=lambda x: (-x["verts"], x["id"])),
              open(os.path.join(out_root, "models.json"), "w"), indent=1)
    return {"textures": len(tex_manifest), "models": len(mdl_manifest), "levels": len(zips)}


def main():
    if len(sys.argv) < 2:
        print(__doc__); sys.exit(1)
    root = sys.argv[1]; out = sys.argv[2] if len(sys.argv) > 2 else root
    res = extract_all(root, out, cb=lambda m: print("  " + m))
    print(f"done: {res['textures']} textures, {res['models']} models from {res['levels']} levels -> {out}")


if __name__ == "__main__":
    main()
