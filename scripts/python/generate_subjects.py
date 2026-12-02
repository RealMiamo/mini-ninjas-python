"""Generate the Mod Studio's subjects (the MODEL geometry + TEXTURES) straight from a Mini Ninjas
game install, so nothing subject-related has to ship with the studio — the game path really does
pull the assets from the game.

This is verification-driven: `subjects_recipe.json` (tiny, ships) says WHAT each of the 26 parts is
(its chunk id, texture slot, stride, flags, transform), and this script extracts the geometry from
the game and checks it reproduces the reference. Run `verify` against the current subjects.json to
see per-part status while building it out.

    python Tools/generate_subjects.py verify        # compare game-extraction vs subjects.json
    python Tools/generate_subjects.py build <out>   # write subjects.json from the game
"""
import sys, os, json, struct, zipfile, glob
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sword_material_split as S
def _app_dir(name):
    """Locate an app folder ("magic mod launcher", "mini ninjas model viewer") whichever layout
    this checkout uses: <root>/apps/python/<name> after the reorg, <root>/<name> before it.
    ⚠ WALKS UP rather than counting "..": the shared scripts moved from <root>/Tools to
    <root>/scripts/python, and this module exists at two different depths (here and in the Mod
    Studio's own src/), so no single relative path can be correct for both."""
    import os as _os
    d = _os.path.dirname(_os.path.abspath(__file__))
    for _ in range(8):
        for cand in (_os.path.join(d, "apps", "python", name), _os.path.join(d, name)):
            if _os.path.isdir(cand):
                return cand
        p = _os.path.dirname(d)
        if p == d:
            break
        d = p
    return _os.path.join(d, name)      # last resort: let the caller's isdir/open fail normally

HERE = os.path.dirname(os.path.abspath(__file__))
GT = os.path.join(_app_dir("mini ninjas model viewer"), "dev", "src", "subjects.json")


def game_path():
    try:
        cfg = json.load(open(os.path.join(_app_dir("magic mod launcher"), "dev", "config.json")))
        return cfg.get("game_path", "")
    except Exception:
        return ""


def level_prm(gp, level):
    """Return the PRM bytes for a level name like 'C01' (first matching *_Main zip)."""
    for zp in glob.glob(os.path.join(gp, "Scenes", "Locations", level, "*.zip")):
        low = os.path.basename(zp).lower()
        if any(s in low for s in ("loader", "noenemies", "_ne.")):
            continue
        with zipfile.ZipFile(zp) as z:
            e = next((n for n in z.namelist() if n.upper().endswith(".PRM")), None)
            if e:
                return bytearray(z.read(e))
    return None


def read_chunk(prm, vc, stride):
    """(verts, uvs, tris) for chunk vc at the given stride. uv offset: 36 for s52, 20 for s40."""
    toc, num = S.prm_toc(prm)
    if not (0 <= vc < num):
        return None
    o, sz, f, p = S.prm_entry(prm, toc, vc)
    if sz < stride:
        return None
    n = sz // stride   # trailing padding (sz not a whole multiple) is fine — matches read_mesh
    uoff = 36 if stride == 52 else 20
    V = [struct.unpack_from("<fff", prm, o + i * stride) for i in range(n)]
    U = [struct.unpack_from("<ff", prm, o + i * stride + uoff) for i in range(n)]
    # paired index chunk via the 16-byte sidecar referencing this vc
    ic = None
    for i in range(max(0, vc - 12), min(num, vc + 13)):
        oo, ss, ff, pp = S.prm_entry(prm, toc, i)
        if ss == 16:
            a, b, c, d = struct.unpack_from("<IIII", prm, oo)
            if b == vc:
                ic = d
                break
    T = []
    if ic is not None and 0 <= ic < num:
        io_, is_, _, _ = S.prm_entry(prm, toc, ic)
        cnt = struct.unpack_from("<H", prm, io_ + 2)[0]
        if io_ + 4 + cnt * 2 <= len(prm):
            idx = struct.unpack_from(f"<{cnt}H", prm, io_ + 4)
            T = [(idx[i], idx[i + 1], idx[i + 2]) for i in range(0, cnt - 2, 3)
                 if max(idx[i], idx[i + 1], idx[i + 2]) < n]
    return V, U, T


def auto_stride(prm, vc, want_verts):
    """Pick the stride (52 or 40) whose vertex count matches the reference part."""
    toc, num = S.prm_toc(prm)
    if not (0 <= vc < num):
        return None
    o, sz, f, p = S.prm_entry(prm, toc, vc)
    for st in (52, 40, 36, 16):
        if sz // st == want_verts and sz >= want_verts * st:   # allow trailing padding (like read_mesh)
            return st
    return None


def _mean_err(A, B):
    if len(A) != len(B):
        return None
    n = len(A)
    return sum(abs(A[i][k] - B[i][k]) for i in range(n) for k in range(3)) / (n * 3)


def solve_affine(V, W):
    """Least-squares affine M (4x3) with [V|1] @ M ~= W. Returns (M, residual mean-abs-err).
    Exact (residual ~0) when W is a rotation/scale/translation of V — which is how the game's
    static attach-placed parts relate to their raw chunk verts."""
    import numpy as np
    A = np.hstack([np.array(V, float), np.ones((len(V), 1))])
    B = np.array(W, float)
    if not (np.isfinite(A).all() and np.isfinite(B).all()):
        return None, 1e9
    try:
        M, *_ = np.linalg.lstsq(A, B, rcond=None)
    except np.linalg.LinAlgError:
        return None, 1e9
    err = float(np.abs(A @ M - B).mean())
    return M.tolist(), err


def apply_affine(V, M):
    # M is 4x3: out[k] = x*M0k + y*M1k + z*M2k + M3k. Pure Python so the frozen studio needs no numpy.
    return [[v[0] * M[0][k] + v[1] * M[1][k] + v[2] * M[2][k] + M[3][k] for k in range(3)] for v in V]


def verify():
    gt = json.load(open(GT))
    gp = game_path()
    prm = level_prm(gp, "C01")
    print(f"game: {gp}\n")
    ok = 0
    for i, part in enumerate(gt["model"]["parts"]):
        cid = part["id"]; tex = part["tex"]; nv = len(part["verts"]); role = part.get("role", "")
        # weapons + non-C01 followers use encoded/other-level ids — skip in this C01 first pass
        if cid > 900000 or i in (18, 19, 20, 21):
            print(f"[{i:2}] {tex:8} id={cid} — deferred (other level / encoded id)")
            continue
        st = auto_stride(prm, cid, nv)
        if st is None:
            print(f"[{i:2}] {tex:8} id={cid} — no stride reproduces {nv}v (needs merge/LOD)")
            continue
        r = read_chunk(prm, cid, st)
        V = r[0]
        err = _mean_err(V, part["verts"])
        if err is not None and err < 0.01:
            ok += 1
            print(f"[{i:2}] {tex:8} id={cid} stride={st} {len(V)}v -> RAW-MATCH")
        else:
            M, aerr = solve_affine(V, part["verts"])
            tag = "AFFINE-MATCH" if aerr < 0.05 else f"differs (affineErr={aerr:.3f})"
            if aerr < 0.05:
                ok += 1
            print(f"[{i:2}] {tex:8} id={cid} stride={st} {len(V)}v -> {tag}")
    print(f"\n{ok}/26 parts reproduce from C01 (raw or via a stored affine transform).")


# ── recipe (what ships) + build (runs at Install) ─────────────────────────────
# Each part's geometry comes from the game via {level, chunks, stride, affine, bonemap}. Anything
# that doesn't reproduce byte-for-byte (a few hand-split accessories) is stored under "geom" so the
# rebuild always equals the reference — the recipe is tiny (~tens of KB) vs the 3.3MB of raw assets.
CHAR_CHUNKS = {16: ("C01", [10706, 10712]), 17: ("C02", [4441, 4456, 4424]),
               18: ("C02", [4295, 4245, 4252, 4281]), 19: ("C02", [5135, 5149, 5116]),
               20: ("C02", [4854, 4840, 4826]), 25: ("C01", [283])}
TEXNAME = {"Hiro": "Characters/Ninja/MiniNinja01", "Hat": "Characters/Ninja/Hat_01",
           "Sword": "Weapons/Sword_Ninja_01_WPN_LN", "Pack": "Characters/Ninja/Hiro_Scroll_01",
           "Master": "Characters/Ninja/Master", "Futo": "Characters/Ninja/Futo_01",
           "Suzume": "Characters/Ninja/Suzume", "Tora": "Characters/Ninja/Tora",
           "Kunoichi": "Characters/Ninja/Kunoichi_01", "Hammer": "Weapons/Club_Samurai_Large_01_WPN_LN",
           "Shun": "Characters/Ninja/Sniper_01", "Holster": "Weapons/Sword_Ninja_01_WPN_LN",
           "Hammer2": "Locations/All_Levels/Dirt/Dirt_Ground_02_ALL",
           "KunoichiSpear": "Weapons/Sword_Ninja_01_WPN_LN",
           # NOTE: the TEX entry's own internal name has "01" that the MATERIAL name
           # ("Weapons/Bow_Ninja_WPN_LN") doesn't -- material vs texture names diverge in this
           # engine (see also Hammer2 above). Use the TEX-entry name here, not the material name.
           "KunoichiSpearHandle": "Weapons/Bow_Ninja_01_WPN_LN",
           "ShunBow": "Weapons/Bow_Ninja_01_WPN_LN",
           "ShunBow2": "Weapons/Sword_Ninja_01_WPN_LN"}
SMALL = {"verts", "uvs", "tris", "bones", "wts"}
# Parts that were hand-split from a character's mesh in the studio: their verts+UVs are an exact
# subset of these source chunks, so they extract from the game via an index list (only the tri
# connectivity, which duplicate verts make non-unique, is stored).
SUBSET_SRC = {21: ("C02", [5022, 5004, 5058]), 22: ("C02", [5135, 5149, 5116]),
              23: ("C02", [5022, 5004, 5058])}


def _subset_source(prms, level, chunks):
    prm = prms.get(level)
    if prm is None:
        return None
    V, U, T = [], [], []
    for c in chunks:
        r = read_chunk(prm, c, 52)
        if r is None:
            return None
        base = len(V)
        V += r[0]; U += r[1]; T += [(a + base, b + base, c + base) for (a, b, c) in r[2]]
    return V, U, T


def _subset_indices(g, V, U):
    """Ordered source index for each part vertex, matched by position+UV. None if any miss."""
    from collections import defaultdict
    look = defaultdict(list)
    for j, (v, u) in enumerate(zip(V, U)):
        look[(round(v[0], 1), round(v[1], 1), round(v[2], 1))].append(j)
    idx = []
    for pv, pu in zip(g["verts"], g["uvs"]):
        cand = look.get((round(pv[0], 1), round(pv[1], 1), round(pv[2], 1)), [])
        best, bd = None, 1e9
        for j in cand:
            d = (abs(V[j][0] - pv[0]) + abs(V[j][1] - pv[1]) + abs(V[j][2] - pv[2])
                 + abs(U[j][0] - pu[0]) + abs(U[j][1] - pu[1]))
            if d < bd:
                bd, best = d, j
        idx.append(best if bd < 0.02 else None)
    return None if any(x is None for x in idx) else idx


def _subset_tris(idx, T):
    inv = {s: l for l, s in enumerate(idx)}
    ks = set(idx)
    out = []
    for a, b, c in T:
        if a in ks and b in ks and c in ks:
            out += [inv[a], inv[b], inv[c]]
    return out


def _extract_part(prms, level, chunks, stride):
    """Concatenate the given chunks (from `level`) at `stride` -> (verts, uvs, tris, raw_bones, wts)."""
    prm = prms.get(level)
    if prm is None:
        return None
    toc, num = S.prm_toc(prm)
    V, U, T, BN, WT = [], [], [], [], []
    for cid in chunks:
        r = read_chunk(prm, cid, stride)
        if r is None:
            return None
        base = len(V)
        V += r[0]; U += r[1]; T += [(a + base, b + base, c + base) for (a, b, c) in r[2]]
        o, sz, f, p = S.prm_entry(prm, toc, cid)
        n = sz // stride
        for i in range(n):
            BN.append(list(struct.unpack_from("<4B", prm, o + i * stride + 24)))
            WT.append(list(struct.unpack_from("<fff", prm, o + i * stride + 12)) + [0.0])
    return V, U, T, BN, WT


def _tris_flat(T):
    return [x for t in T for x in t]


def make_recipe(out_path):
    """Derive subjects_recipe.json from the reference subjects.json + the game, storing per part the
    smallest spec that rebuilds it exactly (falling back to raw geom for hand-split parts)."""
    import numpy as np
    gt = json.load(open(GT)); gp = game_path()
    levels = sorted({os.path.basename(os.path.dirname(z))
                     for z in glob.glob(os.path.join(gp, "Scenes", "Locations", "C*", "*.zip"))})
    prms = {lv: level_prm(gp, lv) for lv in levels}
    parts_rec = []
    n_game = n_store = 0
    for i, p in enumerate(gt["model"]["parts"]):
        meta = {k: v for k, v in p.items() if k not in SMALL}
        want = len(p["verts"])
        level, chunks = CHAR_CHUNKS.get(i, ("C01", [p["id"]]))
        st = auto_stride(prms.get(level) or prms["C01"], chunks[0], want) if len(chunks) == 1 else 52
        rec = {"meta": meta}
        got = _extract_part(prms, level, chunks, st) if st else None
        ok = False
        if got:
            V, U, T, BN, WT = got
            if len(V) == want:
                M, err = solve_affine(V, p["verts"])
                if M is not None and err < 0.02:
                    Vt = [[round(x, 3) for x in v] for v in apply_affine(V, M)]
                    lens_ok = len(U) == want and len(BN) == want and len(WT) == want
                    # verify uvs + tris + weights; derive bone remap
                    def _close(a, b, tol=1e-3):    # length-safe row-wise compare
                        return len(a) == len(b) and all(
                            all(abs(a[j][k] - b[j][k]) < tol for k in range(min(len(a[j]), len(b[j]))))
                            for j in range(len(b)))
                    Uf = [[u[0], 1.0 - u[1]] for u in U]
                    uv_raw = lens_ok and _close(U, p["uvs"])
                    uv_flip = lens_ok and _close(Uf, p["uvs"])
                    uv_ok = uv_raw or uv_flip
                    tris_ok = _tris_flat(T) == p["tris"]
                    # weights are float32 in-game but rounded in the reference — a loose tol is fine
                    wt_ok = ("wts" not in p) or (lens_ok and _close(WT, p["wts"], 0.06))
                    bmap = {}
                    bok = lens_ok
                    if "bones" in p:
                        if not (lens_ok and len(p["bones"]) == want):
                            bok = False
                        else:
                            for j in range(want):
                                raw = BN[j][0]; g = p["bones"][j][0]
                                if raw in bmap and bmap[raw] != g:
                                    bok = False; break
                                bmap[raw] = g
                    verr = _mean_err(Vt, p["verts"])
                    verts_ok = verr is not None and verr < 0.003   # within vertex rounding (0.001)
                    # A part is "from game" as long as its POSITIONS extract; any sub-component that
                    # doesn't reproduce (uvs/tris/bones — all small) is stored alongside.
                    if verts_ok:
                        rec.update(level=level, chunks=chunks, stride=st,
                                   affine=[[round(x, 6) for x in row] for row in M], uvflip=uv_flip)
                        if not uv_ok:
                            rec["uvs"] = p["uvs"]
                        if not tris_ok:
                            rec["tris"] = p["tris"]
                        if "bones" in p:
                            rec["bonemap" if bok else "bones"] = (
                                {str(k): v for k, v in bmap.items()} if bok else p["bones"])
                        ok = True
                    else:
                        reason = "verts"
                else:
                    reason = "affine"
            else:
                reason = "count"
        if not ok and i in SUBSET_SRC:   # hand-split part -> extract verts+UVs from its source chunks
            lv, chunks = SUBSET_SRC[i]
            src = _subset_source(prms, lv, chunks)
            if src:
                idx = _subset_indices(p, src[0], src[1])
                if idx:
                    rec.update(level=lv, chunks=chunks, stride=52, idx=idx)
                    if _subset_tris(idx, src[2]) != p["tris"]:
                        rec["tris"] = p["tris"]     # connectivity isn't unique -> store it (small)
                    ok = True
        if not ok:
            rec["geom"] = {k: p[k] for k in SMALL if k in p}   # fallback: ship this part's geometry
            n_store += 1
            print(f"  stored [{i:2}] {meta.get('tex'):8} ({locals().get('reason','?')})")
        else:
            n_game += 1
        parts_rec.append(rec)

    tex_rec = {slot: {"name": TEXNAME[slot]} if slot in TEXNAME else {"data": uri}
               for slot, uri in gt["textures"].items()}
    json.dump({"parts": parts_rec, "textures": tex_rec}, open(out_path, "w"))
    print(f"wrote {out_path}: {n_game} parts from game, {n_store} stored, "
          f"{len([s for s in tex_rec.values() if 'name' in s])} textures from game, "
          f"{os.path.getsize(out_path):,} bytes")


def build(out_path, recipe_path=None, gp=None):
    """Rebuild subjects.json from the recipe by extracting the game — this is what Install runs.
    gp = game install path (passed explicitly so this works inside the frozen studio exe)."""
    recipe_path = recipe_path or os.path.join(HERE, "subjects_recipe.json")
    rec = json.load(open(recipe_path))
    gp = gp or game_path()
    levels = sorted({os.path.basename(os.path.dirname(z))
                     for z in glob.glob(os.path.join(gp, "Scenes", "Locations", "C*", "*.zip"))})
    prms = {lv: level_prm(gp, lv) for lv in levels}
    parts = []
    for pr in rec["parts"]:
        part = dict(pr["meta"])
        if "geom" in pr:
            part.update(pr["geom"])
        elif "idx" in pr:                     # hand-split subset: verts+UVs from the source chunks
            V, U, T = _subset_source(prms, pr["level"], pr["chunks"])
            idx = pr["idx"]
            part["verts"] = [[round(V[i][0], 3), round(V[i][1], 3), round(V[i][2], 3)] for i in idx]
            part["uvs"] = [[round(U[i][0], 5), round(U[i][1], 5)] for i in idx]
            part["tris"] = pr["tris"] if "tris" in pr else _subset_tris(idx, T)
        else:
            V, U, T, BN, WT = _extract_part(prms, pr["level"], pr["chunks"], pr["stride"])
            part["verts"] = [[round(x, 3) for x in v] for v in apply_affine(V, pr["affine"])]
            if "uvs" in pr:
                part["uvs"] = pr["uvs"]
            else:
                if pr.get("uvflip"):
                    U = [[u[0], 1.0 - u[1]] for u in U]
                part["uvs"] = [[round(u[0], 5), round(u[1], 5)] for u in U]
            part["tris"] = pr.get("tris", _tris_flat(T))
            if "bones" in pr:
                part["bones"] = pr["bones"]
                part["wts"] = [[round(w, 3) for w in wt] for wt in WT]
            elif "bonemap" in pr:
                bm = pr["bonemap"]
                part["bones"] = [[bm.get(str(b[0]), b[0]), 0, 0, 0] for b in BN]
                part["wts"] = [[round(w, 3) for w in wt] for wt in WT]
        parts.append(part)
    textures = {}
    for slot, tr in rec["textures"].items():
        textures[slot] = tr["data"] if "data" in tr else _extract_texture(gp, tr["name"])
    json.dump({"model": {"parts": parts}, "textures": textures}, open(out_path, "w"))
    return out_path


def _extract_texture(gp, name):
    """Find `name` in any level's .TEX, decode transpose-correct -> data URI."""
    import extract_game_assets as X
    import io as _io, base64 as _b64
    from PIL import Image
    for zp in glob.glob(os.path.join(gp, "Scenes", "Locations", "C*", "*.zip")):
        if any(s in os.path.basename(zp).lower() for s in ("loader", "noenemies", "_ne.")):
            continue
        with zipfile.ZipFile(zp) as z:
            te = next((n for n in z.namelist() if n.upper().endswith(".TEX")), None)
            if not te:
                continue
            data = z.read(te)
        for e in X._tex_entries(data):
            if e["nm"] == name:
                w, h = e["h"], e["w"]
                ls0 = max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * e["bpb"]
                px = data[e["ps"] + e["H"]:e["ps"] + e["H"] + ls0]
                rgba = X._dxt_decode(px, w, h, e["fc"] == "DXT5")
                buf = _io.BytesIO(); Image.frombytes("RGBA", (w, h), rgba).save(buf, "PNG")
                return "data:image/png;base64," + _b64.b64encode(buf.getvalue()).decode()
    return ""


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "verify"
    if cmd == "verify":
        verify()
    elif cmd == "recipe":
        make_recipe(sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "subjects_recipe.json"))
    elif cmd == "build":
        print(build(sys.argv[2] if len(sys.argv) > 2 else "Temp/subjects_built.json"))
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
