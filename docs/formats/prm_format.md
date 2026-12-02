# PRM Format Specification — Mini Ninjas (Glacier 1)

**Status:** Partial but actionable. Header/TOC + two families of metadata records + V/I buffers reverse-engineered via BMEdit cross-check + Ghidra (ZPrimControlWintel at 0x4846c0, ZPrimAccess* vtables) + live C01.prm parsing. Entity→mesh: **PrimId in PRP BOUNDING block = direct PRM chunk index** (confirmed for static props; characters use bone attachments + same mechanism for body attachments).

**Loader entry points (ninja.exe):**
- Generic resource load → raw PRM bytes (no dedicated "LoadPRM" string; uses ZFile/ZResource streams).
- Interpretation: ZBaseGeomLists + ZPrimControlWintel (FUN_004846c0 et al @ ~0x484xxx) and ZPrimAccessStandard* / Weighted* D3D classes. Stride/kind switch at 0x4846c0.
- See: Tools/ghidra_project/prim_loader.json (ZPrimControlWintel_m*), prim_access.json (vtables), rtti_classes.json (ZBaseGeomLists @ 0x0081bb48).

## File Layout
```
Offset 0:
  u32  toc_offset;      // 0x10700a0 in C01 (points near EOF)
  u32  num_chunks;      // 12047 for C01_NinjaVillage_Main.prm
  u32  toc_offset2;     // duplicate
  u32  reserved;        // 0

[0x10 ... toc_offset):  "records" / chunk data (variable, pointed by TOC)
[toc_offset ... EOF]:   TOC: num_chunks × 16-byte entries

TOC entry (16B):
  u32  offset;          // absolute file offset of chunk data
  u32  size;
  u32  flags;           // usually 0 or 1 (observed)
  u32  pad;             // 0

Chunk data at TOC.offset is one of:
  - 0x10 byte ZERO (index 0, the header itself often)
  - INDEX_BUFFER
  - VERTEX_BUFFER (raw, stride inferred)
  - DESCRIPTION_BUFFER (0x44+ or 0x40 "old" style)
  - 64-byte metadata ref record (starts 00 01 07 00)
```

## Chunk Classification (runtime + our parser)
See FUN_004846c0 (ZPrimControlWintel_m12) for stride-from-kind:

```c
switch ( *(u16*)(desc + 2) ) {  // "kind" field in desc header
case 0:  return 0x7c;  // ?
case 1:  return 0xa4;
case 4:  return 0x84;
case 7:  return 0x3c;
case 0xc: ... further switch on byte+0xc for weighted variants 0x40/0x2c/0x44/0x28
}
```

Python classify (updated for MN pack_type=1 and old 0x00070100 records) lives in `Tools/prm_parser.py`.

## Record Types

### 1. INDEX_BUFFER (triangle list)
```
u16  unk0;           // often 0 or 256 (flags?)
u16  index_count;
u16  indices[index_count];
```
Padded to 0x10 multiple in file. Used by both static and skinned.

### 2. VERTEX_BUFFER (raw, multiple formats)
Stride inferred from size % stride or description.kind:

- 0x10 (16B): simple pos? (VBF_VERTEX_10) — count = size/16. Common for LODs/props.
- 0x24 (36B): 
- 0x28 (40B): has 0xCDCDCDCD magic at +0x24 sometimes (VBF_VERTEX_28)
- 0x34 (52B): **skinned/weighted characters** (VBF_VERTEX_34). 12B pos + weights + indices + normals/UVs. See WeightedMesh unpackers in prim_loader.json (FUN_004a99f0 etc copy 13 dwords per vert).

**No per-vertex format tag in buffer** — the owning DESCRIPTION chunk's kind (+2) + boneDeclOffset tells the loader which ZPrimAccess vtable to bind (standard vs weighted D3D).

### 3. DESCRIPTION_BUFFER (modern, ~0x44+ bytes, pack_type aware)
(Used for many static meshes; some have pack=0, most MN have pack=1)

```
Offset  Size  Field
0x00    1     boneDeclOffset     (0 for static, >0 for skinned — offset into bone data?)
0x01    1     primPackType       0 (BM) or 1 (MN)
0x02    2     kind               → stride selector (see switch above)
0x04    2     textureId          → TEX index (or material hint)
0x06    2     unk6
0x08    4     nextVariation
0x0C    3     unkC/D/E
0x0F    1     currentVariation
0x10    2     ptrParts           // chunk index of INDEX or VERTEX sub-buffer
0x12    2     materialIdx        // into .MAT
0x14    4     totalVariations
0x18    2     ptrObjects_LO
0x1A    2     ptrObjects_HI      // 32-bit ptrParts? or sub-object count
0x1C    4     unk3
0x20   24     bbox (6 floats: min.xyz, max.xyz)
... (variable tail for bone decls / extra variations when boneDeclOffset > 0)
```

**MN note:** ptrParts often points at INDEX_BUFFER; vertex reached via ptrObjects or by scanning sibling chunks with matching kind.

### 4. "OLD" 64-byte metadata records (00 01 07 00 family) — for swords/tables/props
```
+0x00: u32  magic = 0x00070100
+0x04: u32  unk0
+0x08: u32  unk1
+0x0C: u32  sub_count
+0x10: u32  sub0_idx
+0x14: u32  sub0_unk
+0x18: u32  sub1_idx
... (repeats for sub_count; refs other chunk indices)
+0x3C?: u32  ... possibly bbox or material hints (exact layout varies)
```
Example (chunk 305 "Sword_Hiro_01" metadata): starts 00 01 07 00 ... count=2, refs 304/0x130 etc. These compose a renderable Prim from V/I subchunks. **PrimId in PRP points here.**

### 5. Skeletal / LOD / Material
- Bone data: follows boneDeclOffset in DESCRIPTION (skinned only; 0x34 verts have per-vert bone indices/weights).
- LOD: handled via "nextVariation"/"totalVariations" + separate description chunks (some with kind selecting lower-detail V/I).
- Materials: materialIdx indexes the sibling .MAT file (see docs/formats/MAT.md). TextureId is cross-ref to .TEX.

## Entity → PRM Chunk Mapping (the crucial piece)
**Static props / placed geometry:**
- In PRP instruction stream, every BOUNDING_Static (or _Dynamic) ZSTDOBJ-derived instance emits:
  ... Matrix[9], Position[3], IsInactive (bool), **PrimId (i32)**, Invisible (bool), ...
- The i32 PrimId **is the chunk index** of the DESCRIPTION (or 64B metadata) record in the level's .prm.
- Example: Sword_Hiro_01 → PrimId=305 → chunk 305 (64B meta → sub V/I at ~304/300 area).

**Characters (Hiro/Suzume etc):**
- Body mesh shared (tex 79/80 = Characters/Ninja/MiniNinja01). Different attachments (hat vs hair) are separate PrimIds attached at runtime via bone hierarchy in GMS/ANM.
- The "entity" (ZGEOM) for the hero does **not** carry a static PrimId for the body (position is bone-driven, garbage in GMS snapshot).
- To swap: target the attachment PrimIds or the shared body description's materialIdx + texture swap in .TEX (easiest path today).

## Swapping Meshes
1. Locate source entity's PrimId via PRP dump (prp_entity_blocks.py or GMS f[2] for some).
2. In PRM: copy the full DESCRIPTION (or 64B meta) + all transitively referenced VERTEX/INDEX chunks.
3. Destination: overwrite target PrimId's description bytes + its sub-buffers (or repoint ptrParts/ptrObjects). Update TOC sizes if lengths change.
4. For skinned: also copy boneDecl data and ensure skeleton bone count matches (Hiro/Suzume compatible for body; hats are rigid).
5. Edge: some chunks shared across levels (persistent heroes); edit the common ones or per-level .prm in the zip.

**Safety:** Engine uses TOC size only at load; runtime sizes come from headers inside buffers. Zeroing esz in TOC does **not** hide mesh (empirical).

## Open / Unknown
- Exact layout of bone decl tail after 0x44 in skinned DESCRIPTION (needs more Ghidra on ZPrimAccessWeighted + sample 0x34 chunks with known skeleton).
- Full meaning of ptrObjects_HI/LO vs ptrParts (sometimes one points to vert, one to index).

### 2026-06-20 CORRECTION (de-risk session) — parser reference fields are WRONG; file ref model still open
The Python `prm_parser` DESCRIPTION ref fields `ptrParts(+0x10)` / `ptrObjects(+0x18)` / `materialIdx(+0x12)` /
`bbox(+0x20)` are all UNRELIABLE (tested on the C04 Tora-cohort 121 chunks: refs resolve to garbage/oob).
Decompiling the loader `FUN_00484fb0` (ZPrimControlWintel_m0, vertex-stream copy) shows the chunk resolver is
**`ZPrimControl::vtable[4]` (this+0x10): chunkIndex -> pointer**, and the RUNTIME mesh struct has
vtx-source-index @+0x3c, count @+0x40, stride @+0x50, kind @+2. BUT those are RUNTIME-struct offsets, not file
offsets (reading them off raw file bytes = garbage). So the FILE->runtime parse (which reads the file
DESCRIPTION and resolves its child chunk indices) is a SEPARATE function not yet isolated; static analysis
hasn't converged on the file reference layout. **Decisive path: runtime-capture** — Frida-hook the resolver
vtable[4] on ZPrimControlWintel while loading C04 (a level where Tora renders) and log (caller, resolved index)
to reconstruct the authoritative per-mesh chunk reference graph directly, instead of guessing file offsets.
Note: the 121 Tora-cohort chunks (band 8694-9395 in C04) are mostly raw VERTEX/INDEX buffers; only a handful
are structural; several small structural chunks reference LOW shared indices (144/384/720) = engine-base chunks.
- Variation/LOD selection logic (nextVariation fields).
- How GMS "f[2]" or other fields feed into PrimId for dynamic spawns (some entities use it, some don't).

**Parser:** `Tools/prm_parser.py:PRMReader` (see source). Can dump verts/indices for any chunk index or PrimId-resolved mesh.
**Verification:** C01 12047 chunks, ~366+ descs (pack=0/1), 2083 V, 9597 I.

**Sources:** BMEdit/GameLib/PRM/* (ReGlacier), Ghidra NinjaProj (ZPrim* 0x4846c0+), prior memory/project_mini_ninjas_prm_format.md, live parse of C01.prm + PRP cross-ref.
