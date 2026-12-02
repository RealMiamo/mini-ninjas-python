# OCT Format Specification — Mini Ninjas (Glacier 1) ZOctree / Spatial Partition

**Status:** Header + loader (FUN_0045cc00 + dispatch 004551a0/52) + crude node child[8] u16 scan + leaf prim lists to ~75%. Full per-node bbox + exact leaf payload + vtbl[0x14] tree build ~55% (decomp shows setup only; reader in ext handler FUN_00455150 or ZOctreeCompiled vtbl not isolated). Ghidra_oct_treewalk.txt has FUNs + notes. Parser now walks crude hierarchy.

**Loader entry points (ninja.exe):**
- Scene bulk dispatch: `FUN_004551a0` / `FUN_00455250` (0x76acc4 ext list push; "oct" entry).
- Explodable/ZOctreeCompiled setup: `FUN_0045cc00` — loads "ExplodableOctree", allocs 0x18, sets `ZOctreeCompiled::vftable`, stores at +0x814 in parent, calls vtbl[0x14](&LAB_0045ca80).
- RTTI: `ZOctree` 0x0081bc38, `ZOctreeCompiled` 0x0081bc78, `ZOctreeFuskeBaseKlasse` 0x0081bc50.
- Collision consumer: `ZCollisionWintel` 0x0081e470 (and ZCollisionBase).
- SGD augments for explodables (see misc_small_formats.md).

**Related:** SGD (ExplodableOctree data), RMC/RMI (room/portal culling that likely consults the octree), PRM/PRP (geometry that gets inserted into spatial index).

## File Layout (C01_NinjaVillage_Main.oct, 298124 bytes)
```
Offset 0:
  u32[0..3]  = 1,1,1,1          // version / flags (4x1 sentinel)
  u32[4]     = 0x32d0 (13008)   // candidate: total nodes / leaf capacity / data words
  f32        @0x10              // ~0.0 or 1.8e-41 (often 0 in float view)
  vec3       @0x14              // 339.46875, 108984.265625, 2681.453125  (scene bbox min/center; EXACT match to RMC/RMI +4)
  u32[3]     @0x20 = 0,0,0
  u32        @0x34 = 0x400 (1024) // grid/bucket count? max depth? or leaf page size
  vec3       @0x38              // bbox repeated (max or extent)
  u32[6]     @0x44 = 0x10000,0,4,6881281,... // more counts / root indices
[0x50 ... ]:  node / leaf pool
  - mixed: u16 child/leaf indices (small values <0x1000 observed in scan)
  - f32 sub-bboxes for internal nodes
  - 0xcd padding (~5706 bytes total, uninit markers)
  - tail: index lists (e.g. 0x00db, 0x01e0, 0x02f refs to leaves or PRM?)
```

**Bbox sharing:** The vec3 at +0x14 / +0x38 is **identical** to RMC/RMI +4. Confirms OCT is the master spatial structure; rooms/portals are coarse overlays on the same volume.

## Node / Leaf Hypothesis (from binary scan)
- No explicit per-node "type" tag at start of every record (common Glacier pattern: stride from context or parent).
- Post-0x50 region contains runs of small u16 (0 < v < 0x1000) — candidate child pointers or leaf PrimId refs (cross to PRM?).
- 0x32d0 (13008) at +0x10 may be byte count of node data or node count * stride.
- 1024 at +0x34 suggests 2^10 uniform grid or max 1024 active leaves/buckets in root.
- Tail small integers look like packed indices (common for "which PRM chunks in this cell").

**Runtime usage (inferred):**
- Visibility culling (frustum vs octree nodes → skip PRM submeshes).
- Collision queries (ZCollisionWintel walks tree for static geo).
- Explodable destruction: SGD supplies per-node "explodable" flags + fracture data; FUN_0045cc00 wires the vtbl hook.
- AI / pathing / grass scatter also likely query it (see grass_cull.json etc in ghidra_project).

## Editing / Mod Use (High Value)
1. To place new static geometry that collides: insert its bbox into the OCT tree (or append leaf + update parent counts/indices). Current tools have no OCT writer — this spec + parser is the starting point.
2. For destructibles: patch SGD "ExplodableOctree" records + corresponding OCT leaves.
3. Culling mods: zero a subtree count to force always-visible (risky) or add nodes for custom portals.

**Safety:** Engine loads TOC-less; sizes from headers inside. Overwriting beyond 298k in zip member may need zip TOC update.

## Node / Leaf Layout (from binary + Ghidra FUN_0045cc00 + dispatch)
- Post-0x50: mixed u16 runs (child[8] groups with 0x8005+ high-bit flags likely leaf/internal). Children are u16 indices (0=null, <0x2000=pool offset or ID, 0x8000|leaf=prim list follows or separate).
- No dense 6f bboxes in early data (floats mixed; per-node bbox computed at load or stored quantized later in pool around 0x32f0+ matching scene root 339/108984/2681).
- Leaf payload: clusters of u16 <0x2000 in tail (e.g. 0x5b02,0x20..) = PRM chunk indices (cross to PRM DESCRIPTION[chunk].bbox + ptrParts for geo/collision).
- Root: likely node 0 or from u32@0x44 counts (0x10000/0/4); 0x32d0=13008 candidate node count or data bytes.
- Explodable aug: FUN_0045cc00 allocs 0x18 ZOctreeCompiled vtbl, stores @ scene+0x814, calls vtbl[0x14](&LAB_0045ca80) after SGD "ExplodableOctree" lookup. SGD supplies per-leaf fracture flags.

## Open / Unknown (priority)
- Exact node stride (variable? 0x18 + 8u16 + primcnt + list?); full bbox storage (f32 or packed).
- vtbl[0x14] / LAB_0045ca80 body + reader called from FUN_00455150(ext list) — the real tree builder from file bytes.
- Leaf vs internal discriminator (high bit on child? count field?).
- How prim indices exactly feed ZCollisionWintel / visibility (PRM chunk or sub-prim?).

**Parser:** `Tools/oct_parser.py:OCTParser` (header + bbox + count fields + tree_walk() emitting 8-child u16 groups as internal + tail u16<0x2000 clusters as leaf prims (PRM chunk refs)). dump_tree_walk() spot-tests C01. Child high-bit 0x8000 likely leaf marker; indices into node pool (root from u[4]=0x32d0 or first post-hdr). Prim lists map 1:1 to PRM DESCRIPTION chunks (bbox + ptr to vert/index buffers).

**Verification:** C01 298124B, bbox matches RMC/RMI exactly, 13008+1024 counts, ~index-like u16s in header tail, 5k+ 0xcd pads (standard).

**Sources:** Binary scan of C01.oct + RMC/RMI cross, Ghidra FindOctreeLoader.py (FUN_0045cc00 decomp + ZOctree* RTTI), scene ext list xref @0x76acc4 (FUN_004551a0), rtti_classes.json, prior SGD "ExplodableOctree" string @0x76b110.

**Next (high ROI):** Ghidra decomp of vtbl methods on ZOctreeCompiled + walk of first 0x1000 post-header bytes for node patterns; build OCT writer for geometry transplant.
