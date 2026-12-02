"""Every placeable prop in the game, once, with a picture.

usage: entity_catalogue.py [out_dir]            (default: <studio home>/entity catalogue)

Walks every level's .prm, takes each drawable prim (its visible passes: geometry, UVs and the
diffuse texture named by the level's .MAT/.TEX), and files it under a hash of that geometry -- the
same prop has a different PrimId in every level that ships it, so this is what "no duplicates"
means here. Each entry remembers every level it appears in (with the PrimId there) and every entity
name the levels give it, so the gallery can be filtered by level.

Pictures are rendered here, without a GPU: the surface is sampled into a few tens of thousands of
points, each coloured from the texture at its UV and shaded by its face normal, and splatted into
a depth-sorted image. It is not the game's renderer, but it shows what the thing is.
"""
import io
import json
import math
import os
import struct
import sys
import time
import zipfile

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import level_editor as LE                      # noqa: E402
import asset_library as AL                     # noqa: E402
import import_studio_mod as ism                # noqa: E402

THUMB = 220
POINTS = 45000


def level_zips():
    root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
    zips = sorted(ism._level_zips_in(root))
    return zips


def entity_names(zip_path):
    """{prim id: [entity names]} for a level -- what the level calls the things drawn with it."""
    import scene_graph as SG
    out = {}
    try:
        ents = LE.read_level(zip_path)
        byi = {e["i"]: e for e in ents}
        _e, _r, ins = LE._read_prp(zip_path)
        objs = SG.walk(ins)
        for _pos, i, pid in LE._bounding_blocks(ins):
            if not isinstance(pid, int) or pid <= 0:
                continue
            rec = SG.owner_object(objs, i)
            if rec is None:
                continue
            e = byi.get(rec[0] - 1)
            if e and e["name"] != "?":
                out.setdefault(pid, []).append(e["name"])
    except Exception as ex:
        print("  names failed:", ex)
    return out


def clean_name(n):
    """'AnimalCages!PC09_ALL_Cage_Small_01_00#01!Cage_Whole_03' -> 'Cage_Whole'."""
    import re
    n = n.split("!")[-1]
    n = re.sub(r"#\d+$", "", n)
    n = re.sub(r"_\d{2,3}[a-z]?$", "", n)
    return n


def mesh_arrays(parts, mat=None):
    """Visible passes -> list of (pos (N,3), uv (N,2), tris (M,3), txid, transparent).

    `mat` is the level's .MAT: with it, each pass says whether its material draws with transparency,
    which is what decides how a DXT1 texture decodes. Guessing that from the texels drew the holes
    as BLACK on anything subtle -- a tent canvas is 5.4% punch-through texels, under the heuristic.
    """
    out = []
    for p in parts:
        # Collision AND the rest of the engine's `_Glacier/` helpers -- a pine tree's Coverbox is a
        # solid white box that the game never draws.
        if p.get("collision") or AL.is_helper_material(p.get("name")):
            continue
        n = p["vcount"]
        if n < 3 or p["stride"] < 12:
            continue
        buf = np.frombuffer(p["verts"], dtype=np.uint8)
        if len(buf) < n * p["stride"]:
            continue
        rows = buf[:n * p["stride"]].reshape(n, p["stride"])
        pos = rows[:, :12].copy().view(np.float32).reshape(n, 3)
        uv = (rows[:, 20:28].copy().view(np.float32).reshape(n, 2) if p["stride"] >= 28
              else np.zeros((n, 2), np.float32))
        idx = p["idx"]
        if len(idx) < 4:
            continue
        cnt = struct.unpack_from("<H", idx, 2)[0]
        cnt = min(cnt, (len(idx) - 4) // 2)
        tri = np.frombuffer(idx, dtype=np.uint16, count=cnt, offset=4)
        tri = tri[:cnt - cnt % 3].reshape(-1, 3).astype(np.int64)
        tri = tri[(tri < n).all(axis=1)]
        if not len(tri) or not np.isfinite(pos).all():
            continue
        clear = False
        if mat is not None:
            try:
                clear = AL.mat_transparent(mat, p["material"])
            except Exception:
                clear = False
        out.append((pos, uv, tri, p.get("txid") or 0, clear))
    return out


def world_poses(zip_path):
    """{prim id: world orientation} for one level, from a single parse of its .PRP."""
    import scene_graph as SG
    try:
        _e, _r, ins = LE.read_prp_source(zip_path)
        return AL.world_poses(ins, SG.walk(ins))
    except Exception as ex:
        print("  no orientations for %s: %s" % (os.path.basename(zip_path), ex))
        return {}


class Textures(object):
    def __init__(self, tex_bytes, cache_dir, level):
        self.tex, self.dir, self.level, self.cache = tex_bytes, cache_dir, level, {}

    def get(self, txid, punch=None):
        key = (txid, bool(punch))
        if key in self.cache:
            return self.cache[key]
        arr = None
        if txid:
            path = os.path.join(self.dir, "%s_%d%s.png"
                                % (self.level, txid, "_a" if punch else ""))
            try:
                if not os.path.isfile(path):
                    AL._texture_png(self.tex, txid, path, punch=punch or None)
                if os.path.isfile(path):
                    im = Image.open(path).convert("RGBA")
                    if im.width > 128:
                        im = im.resize((128, max(1, im.height * 128 // im.width)))
                    arr = np.asarray(im, dtype=np.float32)
            except Exception:
                arr = None
        self.cache[key] = arr
        return arr


def render(meshes, textures, size=THUMB, points=POINTS, pose=None):
    """-> RGBA uint8 image, or None.

    `pose` is the prop's world orientation (asset_library.pose_of a stored matrix): the picture is
    drawn STANDING THE WAY THE GAME STANDS IT. Without it the picture showed the authored mesh in
    its own space, which is only upright for the props whose modeller happened to work Y-up -- a
    Z-up model like PC46_ALL_BonsaiTree_01 lay on its side, and whether a prop looked right was
    pure luck of how it was modelled.
    """
    if pose is not None and len(pose) == 9:
        P = np.array(pose, np.float32).reshape(3, 3)
        meshes = [(pos @ P.T, uv, tri, txid, clear) for pos, uv, tri, txid, clear in meshes]
    allpos = np.concatenate([m[0] for m in meshes])
    lo, hi = allpos.min(axis=0), allpos.max(axis=0)
    centre = (lo + hi) / 2.0
    # view from front-right and above: yaw 35 degrees, pitch 28
    ya, pa = math.radians(35), math.radians(28)
    ry = np.array([[math.cos(ya), 0, math.sin(ya)], [0, 1, 0], [-math.sin(ya), 0, math.cos(ya)]])
    rx = np.array([[1, 0, 0], [0, math.cos(pa), -math.sin(pa)], [0, math.sin(pa), math.cos(pa)]])
    R = (rx @ ry).astype(np.float32)
    light = np.array([0.4, 0.8, 0.45], np.float32)
    light /= np.linalg.norm(light)

    # budget the sample points by triangle area across the passes
    tri_areas = []
    for pos, uv, tri, _tx, _clear in meshes:
        a, b, c = pos[tri[:, 0]], pos[tri[:, 1]], pos[tri[:, 2]]
        tri_areas.append(0.5 * np.linalg.norm(np.cross(b - a, c - a), axis=1))
    total = sum(float(t.sum()) for t in tri_areas)
    if total <= 0:
        return None
    P, C, D = [], [], []
    for (pos, uv, tri, txid, clear), area in zip(meshes, tri_areas):
        k = np.maximum(1, np.round(area / total * points)).astype(np.int64)
        rep = np.repeat(np.arange(len(tri)), k)
        r1, r2 = np.random.rand(len(rep)).astype(np.float32), np.random.rand(len(rep)).astype(np.float32)
        s = np.sqrt(r1)
        w0, w1, w2 = 1 - s, s * (1 - r2), s * r2
        t = tri[rep]
        p = pos[t[:, 0]] * w0[:, None] + pos[t[:, 1]] * w1[:, None] + pos[t[:, 2]] * w2[:, None]
        u = uv[t[:, 0]] * w0[:, None] + uv[t[:, 1]] * w1[:, None] + uv[t[:, 2]] * w2[:, None]
        n = np.cross(pos[tri[:, 1]] - pos[tri[:, 0]], pos[tri[:, 2]] - pos[tri[:, 0]])
        nl = np.linalg.norm(n, axis=1)
        n = n / np.maximum(nl, 1e-9)[:, None]
        shade = 0.55 + 0.45 * np.abs(n[rep] @ light)
        tex = textures.get(txid, clear)
        if tex is not None:
            th, tw = tex.shape[:2]
            ui = (np.floor((u[:, 0] % 1.0) * tw).astype(np.int64)) % tw
            vi = (np.floor((u[:, 1] % 1.0) * th).astype(np.int64)) % th
            col = tex[vi, ui]
            keep = col[:, 3] > 96
            col = col[:, :3]
        else:
            col = np.full((len(p), 3), 165.0, np.float32)
            keep = np.ones(len(p), bool)
        col = col * shade[:, None]
        P.append(p[keep])
        C.append(col[keep])
    p = np.concatenate(P)
    c = np.concatenate(C)
    if not len(p):
        return None
    v = (p - centre) @ R.T
    ext = max(float(np.abs(v[:, 0]).max()), float(np.abs(v[:, 1]).max()), 1e-6)
    scale = (size * 0.44) / ext
    x = np.clip(np.round(v[:, 0] * scale + size / 2).astype(np.int64), 0, size - 1)
    y = np.clip(np.round(size / 2 - v[:, 1] * scale).astype(np.int64), 0, size - 1)
    z = v[:, 2]
    order = np.argsort(z)                      # far first; nearer points overwrite
    img = np.zeros((size, size, 4), np.uint8)
    spl = 2 if len(p) < 20000 else 1
    for dy in range(-spl, spl + 1):
        for dx in range(-spl, spl + 1):
            xx = np.clip(x[order] + dx, 0, size - 1)
            yy = np.clip(y[order] + dy, 0, size - 1)
            img[yy, xx, :3] = np.clip(c[order], 0, 255).astype(np.uint8)
            img[yy, xx, 3] = 255
    return img


def main(out_dir=None):
    out_dir = out_dir or os.path.join(ism.studio_home(), "entity catalogue")
    thumbs = os.path.join(out_dir, "thumbs")
    texcache = os.path.join(out_dir, "_textures")
    for d in (out_dir, thumbs, texcache):
        os.makedirs(d, exist_ok=True)
    zips = level_zips()
    print("%d levels" % len(zips))
    cat = {}
    t0 = time.time()
    for zpath in zips:
        level = os.path.splitext(os.path.basename(zpath))[0]
        code = os.path.basename(os.path.dirname(zpath))
        print("==", level, flush=True)
        try:
            prm, mat, tex = AL._level_blobs(zpath)
        except Exception as ex:
            print("  skipped:", ex)
            continue
        names = entity_names(zpath)
        poses = world_poses(zpath)
        textures = Textures(tex, texcache, code)
        toc, num = LE._prm_toc(prm)
        seen_here = 0
        new_here = 0
        for pid in range(num):
            off = LE._chunk(prm, toc, pid, 64)
            if off is None or struct.unpack_from("<I", prm, off)[0] != LE.PRIM_MAGIC:
                continue
            try:
                parts = AL.prop_parts(prm, mat, pid)
            except Exception:
                continue
            visible = [p for p in parts if not p.get("collision")]
            if not visible:
                continue
            meshes = mesh_arrays(visible, mat)
            pose = poses.get(pid)
            if not meshes:
                continue
            key = AL.parts_id(visible)
            seen_here += 1
            ent = cat.get(key)
            if ent is None:
                allpos = np.concatenate([m[0] for m in meshes])
                lo, hi = allpos.min(axis=0), allpos.max(axis=0)
                ent = cat[key] = {
                    "id": key,
                    "names": [],
                    "materials": sorted(set((p.get("name") or "").split("/")[-1] for p in visible)),
                    "size": [round(float(v), 1) for v in (hi - lo)],
                    "tris": int(sum(len(m[2]) for m in meshes)),
                    "passes": len(visible),
                    "solid": bool(any(p.get("collision") for p in parts)),
                    "levels": {},
                    "thumb": None,
                }
                new_here += 1
                tp = os.path.join(thumbs, key + ".png")
                if not os.path.isfile(tp):
                    try:
                        img = render(meshes, textures, pose=pose)
                        if img is not None:
                            Image.fromarray(img, "RGBA").save(tp, optimize=True)
                    except Exception as ex:
                        print("  render failed for prim %d: %s" % (pid, ex))
                if os.path.isfile(tp):
                    ent["thumb"] = "thumbs/" + key + ".png"
            ent["levels"].setdefault(level, []).append(pid)
            for nm in names.get(pid, []):
                cn = clean_name(nm)
                if cn and cn not in ent["names"]:
                    ent["names"].append(cn)
        print("  %d props, %d new  (%.0fs)" % (seen_here, new_here, time.time() - t0), flush=True)

    entries = sorted(cat.values(), key=lambda e: -(e["size"][0] * e["size"][1] * e["size"][2]))
    for e in entries:
        e["name"] = (e["names"][0] if e["names"]
                     else (e["materials"][0].replace("_ALL", "") if e["materials"] else e["id"]))
    levels = [os.path.splitext(os.path.basename(z))[0] for z in zips]
    with open(os.path.join(out_dir, "catalogue.json"), "w", encoding="utf-8") as f:
        json.dump({"levels": levels, "entries": entries}, f)
    write_gallery(out_dir, levels, entries)
    print("done: %d unique props from %d levels in %.0fs -> %s"
          % (len(entries), len(levels), time.time() - t0, out_dir))


GALLERY = """<!doctype html>
<html><head><meta charset="utf-8"><title>Mini Ninjas entity catalogue</title>
<style>
body{margin:0;background:#1b1d22;color:#ddd;font:13px system-ui,sans-serif}
header{position:sticky;top:0;background:#23262d;padding:10px 16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap;border-bottom:1px solid #333;z-index:2}
header input,header select{background:#15171b;color:#eee;border:1px solid #444;border-radius:6px;padding:6px 8px;font:inherit}
header select{max-width:260px}
#count{color:#9aa;margin-left:auto}
#grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(232px,1fr));gap:10px;padding:12px 16px}
.card{background:#24272e;border:1px solid #33363e;border-radius:10px;padding:8px;display:flex;flex-direction:column;gap:5px}
.card img{width:100%;aspect-ratio:1;background:
  linear-gradient(45deg,#2b2e35 25%,transparent 25%,transparent 75%,#2b2e35 75%),
  linear-gradient(45deg,#2b2e35 25%,transparent 25%,transparent 75%,#2b2e35 75%);
  background-size:20px 20px;background-position:0 0,10px 10px;background-color:#33363d;border-radius:6px;image-rendering:auto}
.nm{font-weight:600;color:#fff;word-break:break-all}
.dim{color:#9aa;font-size:12px}
.lv{display:flex;flex-wrap:wrap;gap:3px}
.lv span{background:#3a3f4a;border-radius:4px;padding:1px 5px;font-size:11px;cursor:pointer}
.lv span:hover{background:#4f5668}
.solid{color:#8fd48f}
</style></head><body>
<header>
  <b>Entity catalogue</b>
  <input id="q" placeholder="search name / material / prim id" size="34">
  <select id="lv"><option value="">every level</option></select>
  <select id="sort"><option value="size">biggest first</option><option value="name">by name</option><option value="levels">most shared</option></select>
  <label><input type="checkbox" id="solid"> solid only</label>
  <span id="count"></span>
</header>
<div id="grid"></div>
<script>
const DATA=__DATA__;
const lv=document.getElementById("lv");
for(const L of DATA.levels){ const o=document.createElement("option"); o.value=L; o.textContent=L+"  ("+DATA.entries.filter(e=>e.levels[L]).length+")"; lv.appendChild(o); }
function draw(){
  const q=document.getElementById("q").value.trim().toLowerCase(), L=lv.value, sort=document.getElementById("sort").value, solid=document.getElementById("solid").checked;
  let rows=DATA.entries.filter(e=>{
    if(L && !e.levels[L]) return false;
    if(solid && !e.solid) return false;
    if(!q) return true;
    if(e.name.toLowerCase().includes(q) || e.names.some(n=>n.toLowerCase().includes(q)) || e.materials.some(m=>m.toLowerCase().includes(q))) return true;
    if(/^\\d+$/.test(q)){ for(const k in e.levels) if(e.levels[k].includes(+q)) return true; }
    return false;
  });
  if(sort==="name") rows.sort((a,b)=>a.name.localeCompare(b.name));
  else if(sort==="levels") rows.sort((a,b)=>Object.keys(b.levels).length-Object.keys(a.levels).length);
  document.getElementById("count").textContent=rows.length+" of "+DATA.entries.length;
  const g=document.getElementById("grid"); g.innerHTML="";
  const frag=document.createDocumentFragment();
  for(const e of rows.slice(0,1500)){
    const c=document.createElement("div"); c.className="card";
    const lvs=Object.keys(e.levels).map(k=>'<span title="prim '+e.levels[k].join(", ")+' in '+k+'" onclick="pick(\\''+k+'\\')">'+k.replace(/_.*$/,"")+'</span>').join("");
    const prim=L&&e.levels[L]?(" · prim "+e.levels[L].join(", ")):"";
    c.innerHTML='<img loading="lazy" src="'+(e.thumb||"")+'" alt="">'+
      '<div class="nm">'+e.name+'</div>'+
      '<div class="dim">'+e.size.map(Math.round).join(" × ")+' · '+e.tris+' tris · '+e.passes+' pass'+(e.passes===1?"":"es")+(e.solid?' · <span class="solid">solid</span>':"")+prim+'</div>'+
      (e.names.length>1?'<div class="dim">'+e.names.slice(0,6).join(", ")+(e.names.length>6?" …":"")+'</div>':"")+
      '<div class="dim">'+e.materials.slice(0,3).join(", ")+'</div>'+
      '<div class="lv">'+lvs+'</div>';
    frag.appendChild(c);
  }
  g.appendChild(frag);
}
function pick(L){ lv.value=L; draw(); }
for(const id of ["q","lv","sort","solid"]) document.getElementById(id).addEventListener("input",draw);
draw();
</script></body></html>
"""


def write_gallery(out_dir, levels, entries):
    slim = [{k: e[k] for k in ("id", "name", "names", "materials", "size", "tris", "passes",
                               "solid", "levels", "thumb")} for e in entries]
    html = GALLERY.replace("__DATA__", json.dumps({"levels": levels, "entries": slim}))
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
