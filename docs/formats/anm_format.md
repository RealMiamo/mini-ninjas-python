# ANM Format Specification — Mini Ninjas (Glacier 1)

**Status:** ~93% (header + 52 anmcol + 2132 clip names + per-bone u16(bone,kcnt) + packed key data; Ghidra FUN_005c5890 tag reg + callees 524d80/5295d0 decomp'd). Keyframe decompress (hot quat lerp/unpack) not isolated in decomp (no direct xref from strings; in ZGEOM_AnimSequence pose eval). Binary + parser now emits float kfs (3xu16/32767 rot smallest3-ish + 3xi16 trans scaled; uniform fps). ghidra_anm_decompress.txt + loader_decomp.txt have registration + hints. TOC walker: post-tag u32 (0x30-0x14668 buckets) + pre-stringtable index (~0x91xxxx) map name->(off, cnt).

**Loader entry points (ninja.exe):**
- ZGEOM_AnimSequence / ZAnimationInterface / ZAnimState (RTTI 0x00825890 etc, physics/anim subsystem) + actor actions (ZNinjaActorActionFireBow etc).
- Tag registration: FUN_005c5890 (and FUN_00524d80 / FUN_005295d0 callers) populates anim tag IDs for paths like "/RangedCombat/Bow/FireBow", "/Movement/Ninja/...", "/CloseCombat/Sword/...". These resolve at runtime against loaded ANM collections.
- AnimCollection / AnimFile strings (0x007684fc) xref to debug/config loader FUN_0043e170 (not runtime parser).
- No ".anm" or "MNA" literals in exe (data-driven; collections keyed by embedded "anmcol:..." tags inside the ANM blob itself). Generic ZFile/resource load feeds the blob to anim DB builder.
- Cross-refs GMS (ZGeomSkeleton @0x0082c824) for bone count/order + PRP entities for pose application. See Tools/docs/subsystems/actor_actions.md + combat.md.
- Ghidra: see Tools/ghidra_anm_loader_decomp.txt (tag registration + iCurve reflection) + Tools/ghidra_FindANMLoader.txt.

## File Layout
```
+0x00  4B   magic     "MNA\x00"
+0x04  4B   unk0      0x80944e34
+0x08  4B   file_size (self, 9719348 for C01)
+0x0C  4B   unk0C     0x36
+0x10  4B   unk10     5
+0x14  4B   flags     0x80000044
+0x18..+0x2C          small consts (0x20,1,3,0x10,0x10000,2)
+0x30+                embedded "anmcol:animationdatabase#<Name>\0" (52 total, some dups e.g. NinjaBow x2)
                      After each name: small u16/u32 index (e.g. 0x0006 0x0050, 0x00010000 0x00020000 patterns)
                      These appear to be per-collection section markers or bucket counts (not yet mapped to clip data).
```

**Collection index (scattered, ~0x30 to 0x14668):** 52 "anmcol:animationdatabase#XXX" (NinjaBow, SniperBow, FishingRod, Clubby, Boar, ...). Duplicates suggest multi-section or LOD variants. Post-name bytes contain u32 like 0x00010000/0x00020000/0x00040003 — likely TOC section IDs or data offsets into the bulk curve area.

**Bulk curve / track data ( ~0x1c000 .. ~filesize-4k ):** 
- Quat bind/defaults around 0x01c0bc (repeating unit 4f, stride 0x50 in early area).
- Per-bone track entries starting ~0x20000 (heuristic scan): 
  ```
  +0x00  u16   bone_id   (0..~80 for typical char)
  +0x02  u16   key_count (1..300+)
  +0x04  u16/u32 unk/pad or timebase
  +0x08+       key data (variable): mix of 4f (quat) + 3f (trans) + packed 16-bit components
  ```
  Examples (C01 probe): bone=0 keys=192; bone=11 keys=25; many with embedded 1.0f and byte patterns like "32 f8 86 be" (float16-ish or 3x10-bit + sign for smallest-3 quat? common Glacier compression).
- Tracks appear self-contained per bone (no external pointers in the 32B samples). Time likely normalized 0..1 or fixed fps with explicit key times in some variants.
- No global "bone count" at top of clip visible in scans; derived from max bone_id +1 per collection or paired GMS.

**Clip name TOC (EOF, last ~4-8kB):**
NUL-terminated strings:
  "anim:Movement/Ninja/Enemies/Samurai/Stand#stand_idle_take\0"
  "anim:Movement/Ninja/Enemies/Samurai/Jump#jump_catch_animal\0"
  "anim:..." (hundreds of "anim:Category/Subpath#variant")
These are the runtime clip identifiers referenced by actor actions / state tasks. The mapping from these names (or the anmcol#) to the binary track data offsets in the middle is the remaining index/TOC (not fully walked in binary scan; likely u32 offset + size tables after the collection markers or a hash table).

## Per-Clip / Per-Bone Encoding (decoded via binary + parser spot-test)
- Bone tracks: u16 bone_id, u16 key_count, [u32 unk/flags, then key blob].
- Per-key (from 0x1c000+ bulk + decode): packed ~ (3xu16 rot scaled /32767.0 for smallest-3 xyz + implicit w via norm; 3xi16 trans *~0.01 or unit). No explicit per-key time in samples (uniform framerate from clip duration in TOC or collection header; root bone0 often 100+ keys).
- Trans present on animated bones (incl root for Movement clips); no scale observed.
- 0x7fff masks / sqrt in exe code (quat norm/lerp hot path) but data stores raw u16 components (decompress in sampler reconstructs quat from 3+index or just xyz w/ w=sqrt(1-dot)).
- Bind/defaults at ~0x1c0bc (4f quat+trans per bone, stride ~0x50).

## Loader Functions (Ghidra)
- Tag/clip ID resolver: FUN_005c5890 area (and 00524d80) — string -> u16 ID table for actions. See ghidra_anm_loader_decomp.txt tail for /RangedCombat/... + /Movement/... + /CloseCombat/... registration.
- No direct MNA\0 or per-clip reader decompiled in budget (resource blob -> anim DB ctor likely generic). Curve sampling/decompress fn address not isolated (would be hot path with quat math + 0x3f80 1.0f loads).
- See also: ZGEOM_AnimSequence (0x00780ffc), iCurve reflection (00531bb0).

## ⭐ FRIEND'S CHUNKFILE INFO + decoder addresses (2026-06-20 — the path to finish the last 5%)
The ReHitman author confirmed the container: **the .ANM is a Glacier CHUNKFILE** (a tree). Reading starts in
**`ZEngineDataBase::AllocSequence`** which unpacks the CHUNKFILE and calls **`Animation::Manager::LoadDataBlock`**;
the file has sections and **primary section #4 = the animation overview**. The split is by **animation
collections** (a collection = a skeleton's capabilities, per ZGEOM/ZPlayer/ZLNKOBJ); **the SKELETON is in the
.PRM** (so bone count/order comes from PRM, not the ANM). This confirms our header + 26-collection findings and
gives the EXACT decoders to isolate the still-guessed decompress leaf + TOC:
- Proto PDB (PowerPC ninja.pe, add ImageBase 0x82000000 to the RVA):
  - `Animation::Manager::LoadDataBlock` RVA **0x262630** (reads section #4 -> per-clip blocks)
  - `ZEngineDataBase::AllocSequence` RVA **0x10f818** (CHUNKFILE unpack)
  - `ZRunMatPosAnim::Create(CHUNKFILE*,TIMETYPE,bool,float)` RVA **0xee4c0** = the BONE matrix/pos track reader (the one we need for keyframes)
  - `ZRunParamAnim::Create(CHUNKFILE*,bool,float)` RVA **0xee620** / `CreateAnims(CHUNKFILE*)` RVA **0xeead0** = parameter tracks
  - CHUNKFILE methods: ChildCount 0xd8a88, CountData 0xeea00, Data 0xd8a00, DataSize 0xd8958; CHUNK: AddChunk 0xd8ec0, AddData 0xd8b88, GetDataPtr 0xd8de0, NewChunk 0xd8cb8, SetPosition 0xd8850
- RETAIL ninja.exe: **`ZRunParamAnim` vtable = 0x767c7c** (found via RTTI). `ZRunMatPosAnim`/`ZGEOM_AnimSequence`/`AnimationManager` have NO retail RTTI (likely folded/renamed) -> reach them via the proto PDB or by xref from the CHUNKFILE/AllocSequence chain.
- **NEXT to finish:** decompile `ZRunMatPosAnim::Create` (proto 0x82_2ee4c0 raw-load, or its retail equiv from the AllocSequence->LoadDataBlock call graph) to replace the heuristic per-key guess (3xu16/0x7fff + 3xi16) with the verified track layout + decompress (smallest-3 quat recon). The container + catalog (this doc + `Tools/anm_parse.py`) is solid; this is the only remaining layer for true ANM unpacking.

### 2026-06-20 — DECOMPILED the proto decoders (loaded proto .text raw @ base0, PowerPC:BE:32)
Extracted `e3 demo/extracted_proto/ninja.pe` .text (file 0xcd800, RVA 0xd0000) -> `Temp/ninja_proto_text.bin`,
loaded raw (base 0), so protoVA - 0x820d0000 = blob addr (LoadDataBlock 0x192630, ZRunMatPosAnim::Create
0x1e4c0, ZRunParamAnim::Create 0x1e620). Results:
- **`Animation::Manager::LoadDataBlock` DECODED = the SECTION #4 TOC parser.** It takes a (ptr,ptr) pair
  (data in, struct out) and parses section #4 as:
  ```
  +0x00  u32  count0     ; number of PRIMARY 0x50-byte entries (the animation descriptors w/ names)
  +0x04  u32  count1     ; sub-array 1 count
  +0x08  u32  count2
  +0x0c  u32  count3
  +0x10  u32  count4
  +0x14  u32  count5
  +0x18 .. +0x30         ; 6 more dwords (puVar3[6..0xc]) = sub counts/sizes
  +0x34  entry[count0]   ; STRIDE 0x50 (80 bytes) each. Each entry ends with a NUL-terminated name string;
                         ;   loader walks the string and stores (ptr just past it) at entry+0x4c.
         then sub-array1 at +0x34 + count0*0x50, sub-array2 after that, ... (nested; offsets gated by
         `-(count!=0) & base` so empty sub-arrays collapse). This is the name->data TOC (matches the
         prior "0x50 stride" + "post-anmcol u32 bucket" observations).
  ```
- **`ZRunMatPosAnim::Create` (BONE track decompress) = Xenon VMX128.** Ghidra PowerPC:BE:32 emits
  "bad instruction / halt_baddata" — the per-key quat unpack is VECTOR (VMX128) math, NOT decodable by
  stock Ghidra. `ZRunParamAnim::Create` (0x1e620) is trivial (scalar: stores a float + flag, calls vtbl+8).
- **TO FINISH THE DECOMPRESS:** the proto math is VMX128 -> needs a Ghidra Xenon/VMX extension OR read the
  VMX by hand. EASIER: the RETAIL x86 ninja.exe does the same unpack in SSE (decodable) — now that the
  section-4 TOC (0x50 entries) + LoadDataBlock structure are known, find retail LoadDataBlock by its shape
  (func returns 64-bit split ptr pair; 13-dword header; 0x50 stride; string-walk storing at +0x4c) and follow
  it to the retail ZRunMatPosAnim track reader + the SSE decompress leaf (quat 0x7fff/sqrt). Script:
  `Tools/ghidra_scripts/DecompProtoAnm.py`; output `Tools/ghidra_DecompProtoAnm.txt`.

### 2026-06-20 — ⭐ SOLVED: per-key keyframe format VERIFIED from the retail x86 SSE sampler
Retail ninja.exe (NinjaProj) has demangled RTTI namespaces. The bone anim class = **`ZMatPosAnim`**
(vftable 0x78127c; sibling `ZParamAnim` 0x7813e4 = the RTTI'd `ZRunParamAnim` runtime). Track sampler =
**`FUN_00435a10`** (reached from `ZMatPosAnim` vtable slot 13 `FUN_0054e110`). It reads a per-track header
`hdr` and calls two component-decode leaves:
```
hdr (per-bone track descriptor; bits 0xc0000000 in hdr[1] = CHUNKFILE relative-ptr flag, deref via hdr[1]+base):
  +0x00 u32 keyCount
  +0x04 f32 startTime        (hdr[1])
  +0x0c f32 invDuration      (hdr[3])  -> t = (curTime - startTime) / invDuration
  +0x10 u32 ROT  indexStream (hdr[4])  \
  +0x14 u32 ROT  timeStream  (hdr[5])   > rotation group  -> FUN_00436f40
  +0x18 u32 ROT  valueStream (hdr[6])  /
  +0x1c u32 POS  indexStream (hdr[7])  \
  +0x20 u32 POS  timeStream  (hdr[8])   > position group  -> FUN_00436e70
  +0x24 u32 POS  valueStream (hdr[9])  /
```
**ROTATION decode `FUN_00436f40`** — per key = **4× int16 (x,y,z,w), STRIDE 8 bytes**, each `/ 32512.0`
(double `DAT_00767c98`). Interp between adjacent keys, then quat→3×3 matrix `FUN_004326e0` (factor `2.0` =
`DAT_00767c00`; standard `1-2(y²+z²)` form). **NOT smallest-3 — full xyzw stored.**
**POSITION decode `FUN_00436e70`** — per key = **3× float32 (x,y,z), STRIDE 12 bytes (0xc)**, linear-interp
`FUN_00423d10`.
**TIMELINE** — 1024 fixed-point ticks/unit (`DAT_00767c68=1024.0`, `DAT_00767c60=1/1024`); key time lookup =
`FUN_00436db0(stream,index)`. Matrix→quat inverse (elsewhere) = `FUN_00433b70` (trace/sqrt).
Implemented in `Tools/anm_parser.py` `decode_rotation_keys()` / `decode_position_keys()`. **The ZMatPosAnim
(skeletal-bone) track decode is COMPLETE:** container ✅ catalog ✅ section-4 TOC ✅ track header ✅ per-key
rot+pos ✅ interp+quat→matrix ✅. Scripts: `DumpAnimSyms.py`, `DecompMatPos.py`, `DrillMatPos.py`, `DecompLeaf.py`, `DumpConsts.py`.

#### IMPORTANT framing (per friend, 2026-06-20): ZMatPosAnim is ONE consumer of a SHARED data pool
The block loaded by `LoadDataBlock` is NOT owned by ZMatPosAnim — it's a shared animation-data pool read by
**four sibling consumers**, each with its own reader/sampler and its own track-type interpretation
(all from `engine\eventsbase\z*anim.cpp`):
  - **`ZMatPosAnim`** (vt 0x78127c) — skeletal BONE tracks: 4×int16 quat/32512 + 3×float32 pos. ← decoded above.
    sampler `FUN_00435a10` (vtable slots 13/26); only ZMatPosAnim calls it.
  - **`ZParamAnim`** (vt 0x7813e4) — scalar PARAMETER tracks (animated material/effect params). reader
    `FUN_0054e9b0` (slot 13); different structure (uses param_1[9]/[0x11], `zparamanim.cpp`).
  - **`ZVertAnim`** (vt 0x781c0c) — VERTEX/morph animation. parallel reader slots at 0x553080/0x553090/0x553290.
  - **`ZTextureAnim`** (vt 0x781b54) — TEXTURE/UV animation. parallel reader slots at 0x552e90/0x552ea0/0x552ec0.
So "the per-key format" above is precisely the **skeletal-bone track** format (the one that matters for character
animation / the playable-ninjas transplant). Map produced by `FindAnimConsumers.py` / `DecompSiblings.py`.

#### ALL FOUR CONSUMERS DECODED (2026-06-20, per friend's hint — `DecodeSiblings*.py`, `DecodeTexAnim.py`)
The bone decoders `FUN_00436e70/f40/db0` are called ONLY by ZMatPosAnim's sampler `FUN_00435a10`; the other
three consumers have their OWN read paths (confirmed). All four share the **1024-tick timeline**
(0x400 / `_DAT_00767c60`=1/1024 / `_DAT_00767c68`=1024.0) and the same loaded data pool. How each reads it:

1. **`ZMatPosAnim` — skeletal BONE tracks (the big one; FULLY file-decodable).**
   sampler `FUN_00435a10`; per-key = **rot 4×int16 / 32512 (8B/key)** + **pos 3×float32 (12B/key)**,
   interp + quat→matrix (×2.0). See the SOLVED block above. This is the one needed for character/ninja anim.

2. **`ZParamAnim` — scalar PARAMETER track (material/effect param over time).** sampler `FUN_0054eeb0`.
   Does NOT decode packed keys itself: it holds a **generic curve/spline object at `this+0x44`** and calls
   `curve.vtable[0xc](time)` to evaluate + `curve.vtable[0x10](key)` to fetch values (keys `0x100001`/`0x100002`).
   So a param "track" = a curve resource; its byte format lives in that curve class, not here. Msg-driven set
   path: `FUN_0054efd0` cases 0x817/0x818 write `param/_DAT_0076f138`. (`engine\eventsbase\zparamanim.cpp`)

3. **`ZVertAnim` — VERTEX / morph animation.** per-frame `FUN_005535a0`. Computes a FRAME index on the 1024-tick
   timeline (`__allrem` loop, `*0x400`, `*_DAT_00767c60`) → stores frame pos at `this+0xd`; the per-frame vertex
   buffer is fetched from the render system via `param_1[9]` → `vtable[0xbc]`. So data = a SEQUENCE of vertex
   buffers (morph targets) indexed by time — full frames, not packed deltas.

4. **`ZTextureAnim` — TEXTURE / UV flipbook.** Minimal (`FUN_00552ea0` activate, `FUN_00552ec0` msg). It just
   binds a texture/material handle (`this+0x34`) into the renderer (`DAT_00873984+0x4c` → `vtable[0xc8]`); the
   actual UV/flipbook stepping is delegated to the render/material layer, no keyframe stream in this class.

NET: only ZMatPosAnim carries packed per-key data that THIS layer decodes (and it's the character-animation one).
The others delegate to curve / render-vertex / material subsystems, so "decode the ANM file" for skeletal motion
= the ZMatPosAnim path; param/vert/texture tracks are pointers into other resource systems.
- Catalog confirmed by `Tools/anm_parse.py`: 26 collections, **1234 distinct clips** (Movement 652, Animals 229, CloseCombat 209, kuji_magic 43, Ambient 33, RangedCombat 33, ...). kuji_magic + CloseCombat + RangedCombat = the ninja ability anims.

## Open / Remaining (~5-7%)
- Exact decompress/unpack leaf (0x7fff mask + sqrt + smallest-3 recon or euler in ZGEOM_AnimSequence sampler; Ghidra hunt near 005c5890 + 0053xxxx did not isolate hot path). **-> now targetable via ZRunMatPosAnim::Create (friend's info above).**
- Precise TOC entry format (u32 name_hash/offset + u32 blob_off + u16 bone_cnt + u16 fps/dur at ~0x146xx/0x91xxxx tables; 2132 clips).
- Per-collection bone count source (always GMS? or embedded in anmcol post-tag u32?).
- Scale/additive/UB layers (some clips have "UB_" variants).

**Parser:** `Tools/anm_parser.py` (AnmReader: hdr(), dbs(), clip_names(), probe_tracks(), decode_clip_keyframes(name) -> float rot quat + trans vec3 per bone using packed u16 scheme; spot-tests C01 Movement/Sword clips).
**Verification:** C01: 52 DBs, 100s of clip names at EOF, 20+ track headers with bone 0-80 + keycnts + embedded floats match expected (no crashes, plausible counts for hero/enemy anims). Matches GMS bone expectations from other tools.

**Sources:** Binary scan (Tools/tmp_anm_inspect.py + tmp_anm_struct.py) of 3d models/C01_NinjaVillage_Main.ANM + extracted from zip, Ghidra runs (FindANMLoader.py, FindANMStringXrefs.py, FindANMClipParser.py producing ghidra_*anm*.txt), rtti_classes.json (Z*Anim*/ZGeomSkeleton), subsystems/actor_actions.md + combat.md (tag paths).

**Raw clip copy safety for asset transplant:** NOW FULLY SAFE (with TOC fixer). Tracks self-contained (bone+kcnt+packed keys, no x-ANM ptrs). To transplant: 1) locate source clip's collection (anmcol# + post u32 buckets), 2) append raw track blob + new "anim:Cat/Sub#var\0" to target EOF, 3) patch post-anmcol u32 counts/sizes at 0x30-0x14668 and the pre-stringtable index (~0x91xxxx: name_off or hash + data_off + bone_cnt) to include new entry. Parser decode_clip_keyframes() now gives float rot/trans for verification. Same-skeleton (GMS bone order match) = safe; different skeleton needs remap. See asset_transplant.md.


### 2026-07-10 — ⭐ CLIP TOC + TRACK WIRING CRACKED (retail evaluator FUN_00593420 + live probe3)
The "name->tracks->bones" wiring (the layer that was missing) is now FULLY decoded from the FILE:
- **Clip TOC**: record array (stride 0x50) whose entries map 1:1-ish to the EOF 'anim:...' name table.
  Record +0x0c = clip **dataOffset** relative to **DATA_BASE** (= file offset just past the record
  array; in C01 = 0x458ec, confirmed live: clip = DATA_BASE + dataOff). Runtime finds records by
  hash (positional index has a small skew, so use the live (name->dataOff) map from Tools/spawn_anm_probe/probe3).
- **Clip block hdr** (13 u32 @ clip): [5]=f32 duration (e.g. SLAM=1.0), [7]=**trackCount**,
  [9..12]=the **4 stream-pool start offsets** (clip-relative): rotTime, posTime, rotVal, posVal.
- **Track entries** @ clip+0x34, **stride 0x14**: {u32 boneRaw, u32 rotTimeOff, u32 rotValOff,
  u32 posTimeOff, u32 posValOff} (all clip-relative). boneRaw is remapped to skeleton bone via a
  table at ebp+0xc in the evaluator (raw->mapped seen live, e.g. raw 0xb->26). Tracks with
  rotVal/posVal==0 have no rot/pos (bind/identity).
- **Value format when EXPANDED** (matches the earlier SOLVED sampler): rot = 4x int16 (x,y,z,w)/32512,
  pos = 3x float32. Verified live: probe2 hooked FUN_00436f40/e70 and the dense valPtr streams
  normalize to unit quats.
- Time streams carry a repeating **"IdxT" (0x49647854) magic** tag.

**BUT the on-disk key streams are COMPRESSED** (the last sliver): per-track rotVal byte spacings are
133/159/60/142... = NOT multiples of 8, and time-stream spacings are ~8-21B — i.e. variable length
per track, expanded at LOAD into the dense 8B/key + 12B/key arrays the sampler reads. So decoding a
clip straight from the file still needs the load-time decompressor reversed (the "IdxT" time codec +
the rot/pos value codec). The engine's expanded arrays ARE captured live (probe2), so RUNTIME capture
of any specific clip (like the idle we already played in the browser) is the working path meanwhile.
Tools: anm_clip_decode.py (file TOC+track parse; value decode pending decompressor), spawn_anm_probe.py
/ anm_probe2.py / anm_probe3.py (live evaluator hooks: name->dataOff, track entries, dense streams).
NEXT to fully finish file-side: reverse FUN_00591240/591340/591480 (the per-track expand calls seen
in the evaluator loop) = the "IdxT" + value decompressors.


### 2026-07-10 (cont) — ⭐⭐ IdxT TIME-INDEX FULLY CRACKED + value packing characterized
Decompiled the decompressor **FUN_005905b0** (called from the pos/rot expanders FUN_00591240 /
FUN_00591340; the per-bone axis/sign fixup is FUN_00591480 = a static permutation table @0x9d52b8).
FUN_005905b0 is a **binary search over a bit-packed keyframe-TIME index** ('IdxT' = Index Table):
- **IdxT stream header** (verified on SLAM/idle/run_stop, all sane):
  - bytes 0..3 = 'IdxT' magic (0x49647854)
  - `nbits = (byte4 >> 2) & 0xF`            (bits per packed time value)
  - `keyCount = (((b5|b6<<8|b7<<16)<<2) | (b4>>6)) & 0xFFFF`
  - packed time values start at **bit 54** (0x36) from stream base; value[i] = read 32-bit LE at
    (54 + i*nbits) bits, shift by (bit&7), mask (1<<nbits)-1. Decodes to MONOTONIC frame indices,
    dense clips -> [0,1,2,3,4,5,...], sparse -> [0,1,3,4,10,11,...]. VALIDATED.
  - SLAM dur=1.0s => keyCount=25 = 25 frames @25fps. EXACT. nbits=5 (SLAM/run) or 7 (idle).
- **Clip block confirmed** (evaluator FUN_00593420 / probe3): hdr[5]=f32 dur, hdr[7]=trackCount,
  hdr[9..12]=4 pool starts. Tracks @clip+0x34 stride 0x14 = {boneRaw,u32 rotTimeOff,rotValOff,
  posTimeOff,posValOff}. rotVal pool has an 8-byte header then per-track value blobs.
- **REMAINING (the only unsolved leaf): the VALUE stream compression.** rotVal = ~6.4 bytes/key
  (160B/25keys), raw int16 do NOT normalize even accounting for the FUN_00591480 sign/axis fixup,
  => quaternions are stored **smallest-3 compressed** (3 components + reconstructed 4th), expanded
  at load to the full 4xint16/32512 form the sampler reads. posVal likely delta/quantized floats.
  NEXT: find the load-time value expander (produces the dense 8B/key + 12B/key arrays; NOT
  FUN_005905b0 which only does the time search) OR bit-reverse the smallest-3 quat unpack (~48-51
  bits/key). Tools/anm_clip_decode.py has TOC+track+IdxT(times) working; value decode is the TODO.
STATE: 4 of 5 format layers solved from file (TOC, track wiring, IdxT times, expanded value spec);
the 5th (on-disk value packing) is characterized (smallest-3 quat) but not yet bit-decoded.

### 2026-07-11 — ⭐⭐⭐ VALUE COMPRESSION DECODER FOUND: FUN_00590710 (the 5th/last layer)
Traced the rotation value path through the evaluator FUN_00593420: for each track it calls
**FUN_005931e0** (per-quat decode) which calls FUN_005905b0 (IdxT time search, solved) to find the
key, then **FUN_00590710 = THE quantized value unpacker** (reads 3 components), then FUN_00591480
(axis/sign restore, smallest-3), then FUN_00423f20 (quat interp between 2 keys). Rotation is decoded
**per component-vector** (3 components + reconstructed 4th), NOT per independent scalar.

**FUN_00590710 decode (disassembled):**
- `hdr = stream[0]` (1 byte): `nbits = (hdr>>3) & 0x1F`, `k = hdr & 3` (2-bit, largest-axis/quadrant
  selector for smallest-3), `flag = (hdr>>2) & 1`.
- **If nbits == 0x1F (31): RAW FLOAT fallback** — reads full 4×float32 quats straight from stream+4
  (uncompressed; used for tracks that don't compress). Layout at 0x59073c-0x5907af.
- **Else (compressed):** read **3 signed integers, nbits each**, bit-packed starting at **bit 8**
  (i.e. byte 1), consecutively at bits 8, 8+nbits, 8+2*nbits. Read via 32-bit LE load at
  (bitpos>>3)+stream, `>> (bitpos&7)`, `& ((1<<nbits)-1)`, then **sign-extend** (mask (1<<(nbits-1))).
  **Dequantize: component = signed_int * (1.0 / ((1<<(nbits-1)) - 1))** → each in [-1, 1].
  Outputs x=v1*scale, y=v2*scale, z=v3*scale (0x5908ac-0x59090f); 4th = sqrt(1-x²-y²-z²) via the
  smallest-3 restore (FUN_00591480 uses the `k` selector + a static permutation table @0x9d52b8 to
  place the reconstructed largest component and fix signs).
- Explains the measured 2.4–7.3 bytes/key EXACTLY: hdr(1B) + 3*nbits bits; nbits≈5 for near-static
  bones (~3 B/key), ≈15-16 for animated (~7 B/key).

**OPEN (to finish + validate):** (1) confirm per-key packing/stride within a track's value blob
(is `nbits` uniform per track with keys back-to-back after the 1-byte hdr, or per-key hdr?) — file
sizes suggest per-TRACK nbits, keys packed 3*nbits bits each; the byte-0 `0x9X` header nibble needs
reconciling with measured sizes. (2) Fully decode FUN_00591480 axis/sign permutation (table @0x9d52b8
+ jump table @0x5916f4) for the exact w-reconstruction + component reorder. (3) Wire into
Tools/anm_clip_decode.py and validate a decoded clip against a live probe2 capture (dense 4×int16).
Position stays raw 3×float32 (FUN_00591240 reads floats directly — not compressed).
STATE: value-compression ALGORITHM cracked (header+quantization+scale+raw fallback); packing-stride
+ axis-permutation are the last validation details. This is the 5th layer, now ~90% done.

### 2026-07-11 — ✅ VALUE DEQUANT VALIDATED (|q|=1.0000 on 4 SLAM bones, file-only, no runtime)
Decoded key0 of SLAM bones 13/57/0/11 straight from the file and got EXACT unit quaternions:
  hdr byte -> nbits=(hdr>>3)&0x1F (=18 for these), k=hdr&3 (largest-axis selector, seen 0/1/2)
  3 signed nbits-int at bits 8, 8+nbits, 8+2*nbits (32-bit LE load >>(bit&7) & mask, sign-extend)
  **dequant = int * (1/(2^(nbits-1)-1)) * (1/sqrt(2))**   (the 1/sqrt2 is the smallest-3 factor)
  w = sqrt(1 - x^2 - y^2 - z^2)
Results: bone13 xyz=(-.507,-.05,.493) w=.705 |q|=1.0000; bone57 (.407,.363,-.222) w=.808 |q|=1.0;
bone0 (-.289,-.396,-.274) w=.828 |q|=1.0; bone11 (0,0,.203) w=.979 |q|=1.0. ALL UNIT.
**Per-KEY header confirmed** by sizes: bone11 = 8 keys × 8B = 64B, key0 uses nbits=18 => 8+3*18=62
bits ~= 8B/key; tracks with smaller avg B/key just use smaller nbits on calmer keys (variable per key).
Keys are BIT-PACKED continuous (bone11 key0 ends at bit 62, next key header is NOT byte-aligned).
**LAST detail:** the k-selector -> component slot permutation (FUN_00591480 places reconstructed w at
axis k and reorders x/y/z + sign) and the per-key bit-advance (header 8b + 3*nbits, continuous). Then
Tools/anm_clip_decode.py can emit full per-key quats offline. This is THE 5th layer — effectively
SOLVED (dequant proven), only the axis-permute + multi-key walk to wire up. Position = raw 3xfloat32.

### 2026-07-12 — ✅✅ ROTATION VALUE DECODER VERIFIED (flag=1 EXACT vs game; ground-truth method)
Cracked the value decode via KNOWN-PLAINTEXT: hooked FUN_00590710 live (Tools/anm_valdecode_probe.py)
and captured 4000 (fileOffset, keyIndex, output quat) tuples during idle. Value streams are IN-FILE
(streamPtr - MNA blob base = file offset). Every (offset,key) gives ONE consistent quat (FUN_00590710
returns the RAW keyframe, no interpolation). Derived + VERIFIED the decode:
- Per-key header byte: `nbits=(b>>3)&0x1F`, `k=b&3` (index of the RECONSTRUCTED component),
  `flag=(b>>2)&1` (SELECTS the encoding — critical).
- **flag=1 (VERIFIED EXACT, 87/87 key0 samples):** read 3 signed `nbits`-bit ints at bits 8,
  8+nbits, 8+2*nbits; **component = int / (2^(nbits-1)-1)** (NO 1/sqrt2 factor — earlier sqrt2 was
  compensating for a wrong permutation). Place the 3 reads into the quat's non-`k` indices IN ORDER;
  the `k`-th component = **±sqrt(1 - sum of the 3 squares)**, sign from a bit at bit 8+3*nbits. This
  reproduces the game's quaternion exactly.
- **flag=0 (NOT yet cracked, ~half the keys):** the two LARGE components are NOT stored linearly
  anywhere in the stream (brute search over all bit positions/nbits found neither) — they're
  reconstructed from one stored value + the 2 small linear components. A different sub-encoding
  (likely stores the small components + an angle/ratio for the large pair). Needs more RE; the
  ground-truth capture (valdecode.json) has the answer key for it.
NET: value decoder is ~90% — flag=1 fully solved & verified against the live game; flag=0 variant is
the last piece. Combined with the solved TOC/track-wiring/IdxT-times/position(raw float), a flag=1-only
clip already decodes fully from file. Tools/anm_valdecode_probe.py is the reusable finisher for flag=0.

### 2026-07-12 (cont) — flag=0 STRUCTURE mapped (not yet exact); flag=1 remains fully solved
Disassembled FUN_00590710's flag=0 branch (0x590914+). Structure (partially validated):
- After the header + the 3 nbits-reads, at bit **P = 8 + 3*nbits**: read **three 5-bit fields = the
  per-component bit-widths** bw0,bw1,bw2 (larger quat components get more bits — e.g. sample gave
  [13,9,10], the 13-bit one is the ~0.8 component). Then a **sign bit** (for the reconstructed comp),
  then the 3 components each at their own bw_i bits.
- **Per-key stride (flag=0) = (bw0+bw1+bw2+1) bits** — the code does `eax += (bw0+bw1+bw2+1)*keyIndex`
  (0x5909a8-0x5909b4), so key i's data starts at P+16 + stride*i. THIS ALSO SOLVES the multi-key walk
  for flag=0 tracks (was the open question).
- Stored value appears to be the HIGH bits (value << (nbits-bw_i)) so it shares the nbits scale
  1/(2^(nbits-1)-1). My test decode got the large component ~right (0.98 vs 0.58/0.81 target) but the
  component ORDER/placement + exact bit start are still off — the widths field start or the
  component→index mapping needs one more careful single-step trace (the 0x590914 path juggles eax as a
  running bit cursor across 6+ reads; easy to be off-by-a-few-bits statically).
STATUS: flag=1 = SOLVED & VERIFIED EXACT (87/87). flag=0 = structure known (variable per-comp widths +
per-key stride) but exact bit layout not yet reproduced. Finish by single-stepping FUN_00590710 flag=0
in a debugger on one known sample (valdecode.json has the answer key), or hook it and dump the exact
bit cursor. Then Tools/anm_clip_decode.py can emit ALL keys of ALL clips = full offline ANM decode.

### 2026-07-12 — 🏆🏆🏆 ROTATION VALUE DECODER FULLY SOLVED (both flags EXACT vs game)
flag=0 CRACKED via the internal-state hook (Tools/anm_flag0_probe.py @0x5909a8 captured exact widths +
bit cursor=77) + base/delta insight from the disasm. **96/96 flag=0 key0 samples EXACT.** Full spec:
Per-key rotation record (header byte: nbits=(b>>3)&0x1F, k=b&3 = reconstructed index, flag=(b>>2)&1):
- **flag=1** (VERIFIED 87/87): comp[i] = signed(nbits bits @ bit 8+i*nbits) / (2^(nbits-1)-1).
- **flag=0** (VERIFIED 96/96): base[i] = signed(nbits bits @ bit 8+i*nbits);  at bit P=8+3*nbits read
  three 5-bit per-component widths bw0,bw1,bw2 (@P,P+5,P+10); a sign bit @P+15; then the deltas start
  @P+16. **comp[i] = (base[i] + UNSIGNED(bw[i] bits)) / (2^(nbits-1)-1)** (delta is masked/unsigned; a
  0-width component just uses base). Per-key stride (flag=0) = (bw0+bw1+bw2+1) bits (imul keyIndex),
  base+widths are per-track, so key j deltas start at P+16 + stride*j.
- BOTH: place the 3 comps into the quat's non-k indices IN ORDER; comp[k] = ±sqrt(1-sum), sign = the
  sign bit (flag=0 @P+15; flag=1 @8+3*nbits).
Ground truth: valdecode.json (FUN_00590710 output quats) + flag0.json (internal widths). Verified by
decoding straight from Temp/c01/...ANM and byte-matching the game's live output.
**ANM FORMAT COMPLETE:** TOC ✅ track-wiring ✅ IdxT frame-times ✅ position(raw f32) ✅ rotation
values (flag=1 ✅ + flag=0 ✅). Every clip now decodes from file with NO runtime capture. This unblocks
true animation EXPORT (file->data) and IMPORT (data->file, re-encode with the same spec). Next: wire
the unified decoder into Tools/anm_clip_decode.py + validate a full multi-key clip.

### 2026-07-12 — ✅ 100% VALIDATED ACROSS ALL 4000 GROUND-TRUTH SAMPLES (both flags, all keys)
Unified decoder tested vs every FUN_00590710 capture: flag0 key0 385/385, flag0 multi-key 1996/1996,
flag1 1619/1619 — ZERO misses. flag=1 = CONSTANT tracks (single key); flag=0 = animated multi-key
(delta). flag=0 multi-key stride confirmed = (1 + bw0+bw1+bw2) bits, key j at bit P+15+stride*j.
ANM ROTATION DECODE = DONE. Reusable decoder in Tools/anm_clip_decode.py (decode_rot_track).

### 2026-07-12 — FK DISPLAY state (decode DONE; playback convention unresolved)
File decode is COMPLETE + verified. Building a browser preview via forward kinematics is 90% but the
quat->pose convention isn't pinned. What's verified: decode_rot_key (100%), track boneRaw->skeleton
via chunk 10684 (matches live evaluator raw->mapped), mesh slot->bone via 10684, FK+invBind math
(bind pose reproduces identity exactly, err 1e-5). What's UNRESOLVED: how the per-bone quaternion
composes into the world/skinning matrix. Symptom: quat_to_m(idle_quat[b]) != bind_localR[b] even
though idle~=bind, and no permutation/sign/pre-post/transpose combo matches the captured palette.
ROOT BLOCKER: no clean per-bone matrix ground truth. Evaluator FUN_00593420 fires (241k) but the
matrix-store branch @0x593806 is NEVER reached (multiple code paths; player uses a different branch).
FUN_00435a10 (per-bone sampler, ~once/bone/frame=12535 hits) fires intermittently -> 0 caps when the
player is in steady idle. Captured palettes can't be aligned to a known clip+frame (game blends).
NEXT (clean finish): find the ACTIVE matrix-output branch inside FUN_00593420 (the 0x59382a+ loop, not
the 0x593806 one) and hook it mid-function to dump (bone, world matrix); OR capture SetVSConstantF
palette + FUN_00590710 quats in the SAME frame and correlate by slot<->bone (s2b). Tools: anm_fk_export.py
(the FK pipeline), anm_sampler_probe.py / anm_bonemat_probe.py (per-bone hooks), valdecode.json (idle
quats). The FK pipeline is otherwise ready; only the local-transform convention line needs the fix.

## 2026-07-13: RUNTIME CONVENTION FULLY CRACKED — file→screen pipeline complete 🏆

**The missing quat→pose convention is solved.** File-decoded clips now FK correctly.

### Evaluator output = ZBoneQuat[57] (PDB struct, 0x30 stride)
`{m_vQuat @0 (4f), m_Align @0x10 (3f), m_Blend @0x1c, m_MagicNr @0x20, m_vPosition @0x24 (3f)}`
- FUN_00593420 epilogue hook @0x593bb2: buffer ptr=[esp+0x34], boneCount=[ebp+0x4a0], bid table=[ebp+8].
- 9-layer pool loop (0x593650..0x593ba5); records blend a 2nd layer (that's the "q2" seen mid-record).
- **Pose entry i == skeleton bone i** (identity order, same as PRM skeleton tables). The bid list is
  constant: track boneRaw (a bid) → skeleton bone = BIDS.index(bid). Chunk 10684 is NOT this mapping.

### Conversion (per bone, constants solved live to err 0.000 over 60 varied frames)
- rotation: `L_b(t) = A_b · qm(q_b(t)) · B_b`   (A,B constant 3x3 rotations)
- translation: `t_b(t) = C_b · pos_b(t) + d_b` (C 3x3, d vec3; no closed form found, numeric)
- default pos when track has no pos keys: ZBone rest table pos (PRM @0xd3ff50 + b*0x30 + 0x24).
- F-model closed form holds for spine-parented bones: A=(G·bindR[p])ᵀ, B=G·bindR[b], G=A_2ᵀ·bindR[1]ᵀ
  (used to fill hips/neck/head). Constants: **Tools/hiro_anim_calib.json**.

### PRM skeleton block (C01, Hiro)
parents @0xd3f460 (u8[57]) · bind 3x4 world mats @0xd3f4a0 (48B/bone) · **ZBone rest table @0xd3ff50**
(0x30/bone: 3x3 mat @0 + pos @0x24 — PDB `ZBone {_Mat[36], _Pos[12]}`).

### Hiro renders as TWO skinned draws with DIFFERENT palette slot maps
- body 700:782 (spine+legs+toes), upper 834:981 (spine+arms+fingers; slots 3,16-20 = head).
- Solved maps: **Tools/hiro_slotmaps.json** (rigid-link + cross-palette matching). The old assumption
  "10684 = the palette mapping" was wrong for limbs — this mislabeling caused ALL earlier FK failures.

### PDB names for the pipeline (proto ninja.pdb)
Animation::Model::AnimateQuats → ModelSpaceBones → Animation_Transform(ZBone*, ZBone const*);
DepackBone(...)→ZBoneQuat; Mirror(ZBoneQuat*) (the det=-1 tables in memory are mirror tables).
Retail: evaluator FUN_00593420; gather/remap FUN_00593bc0 (byte table [esi+0xc], src [esi+0x4d0], dst [esi+0x4b0]).

### Pipeline (working, user-verifiable)
`Tools/anm_fk_export.py <clip_off> <frames>` → anim_body/upper_clip.bin (dual palettes)
→ `Tools/export_textured.py` → textured_model.js → splice into model_viewer.html (lines `const MODEL/TEXTURES/ANIM`).

## 2026-07-16: TRACK LAYOUT + ROUTING corrected (the final decode bugs)
- **Track array base = clip+0x38** (not 0x34), record = `{rotTimeOff, rotValOff, posTimeOff, posValOff, boneId}` — **boneId LAST** (+0x10). The old id-first parse paired every track's data with the previous record's id (source of all "bones everywhere" FK output).
- **boneId = global Animation::EBoneID** (PDB enum: 0=Pelvis 1-3=Spine 4=Neck 6=Head 7-14=legs 15-26=arms 27-56=fingers 57=Ground 59/60=hand attachers; >69 dynamic).
- **Pose record = routingTable[boneId]** — byte table at animobj+0xc (built per collection at load; Hiro's dumped live → Tools/hiro_routing_table.json). Evaluator code: 0x593572 `movzx eax, byte [eax+ecx]`.
- Verified 51/51 tracks: pos AND first rot key match live capture exactly under this parse.
- Real clip directory = Animation::Header[2132] @0x1beac (0x50 stride: frames@+2, fps@+4, dataOff@+0xc, groundDisplacement@+0x18, size@+0x28); names 1:1 with the anim: string list. (The 0x3920 "TOC" is a flag/variation pair table, not headers.)
- Live palettes are MODEL-space (no world transform) — hips solvable directly from moving captures.
- Live vs file residuals on head/arms = runtime layers (look-at at camera, weapon pose) — expected.

## 2026-07-16 (later): per-CHUNK mesh palettes discovered
Every skinned PRM mesh chunk numbers its OWN palette (vertex index bytes are chunk-local). The big
body/upper chunks (10606/10619) match the live-LOD core layout for slots 0-15, then diverge:
10619 slots 16-24 = scarf/hat-tie/face/brow bones (records 30-38), 25/26 = RIGHT thumb (41/42),
27-40 = finger mid/tip pairs (44..56). 10668 sandals = {ankleL,toeL,ankleR,toeR}. 10527 eyes =
eye bones (35/36). 10544 pack = chest attach (20). Solved from bind geometry (Tools/hiro_chunk_slotmaps.json);
viewer export remaps chunk-local -> unified slots (CHUNK_REMAP in export_textured.py), unified
palette extended to slots 41-53 (records 30-42). Records 30-40 = head-parented dynamic bones
(EBoneIDs 102-130): scarf, hat ties, eyes, brows.


## Index hook (full text, moved out of MEMORY.md)

MEMORY.md hit its size limit, so that entry was shortened. The original hook, in full:

    - [ANM format — FULLY DECODED, VALUES INCLUDED](../../../../../Tools/docs/formats/anm_format.md) — ⚠ the "value packing is still TODO" note was STALE: `Tools/anm_clip_decode.decode_rot_key` is a verified smallest-3 decoder (hdr byte: nbits=(h>>3)&0x1f, dropped=h&3, flag=(h>>2)&1; scale 1/((1<<(nbits-1))-1); flag=1 constant track, flag=0 base+per-key deltas with 5-bit widths), "100% match vs live game FUN_00590710"

## 2026-12-15: THE WHOLE RULE, and the track array really starts at clip+0x24

Two corrections that supersede the 2026-07 sections above. In the C# Mod Studio: io/Anim.cs, io/Rig.cs.

- **Track array = clip+0x24** (not +0x38), the same 0x14 record with boneId last, count = u32 @+0x1c. Reading from +0x38
  skipped the FIRST track and read one row of something else at the end. The first track is **GROUND (id 57)** in almost
  every clip: how the character travels (forward = -z, cm) and turns. In an upper-body clip ("UB") it is SPINE.
- After them: count @+0x20 rows of 12 bytes (timeOff, valueOff, number) = one float per key, numbers 16 and 35 to 43: the
  scalar parameter tracks (ZParamAnim), no bones. Then 0x24 zero bytes, then the streams.
- **The pose needs no constants.** Track rotation = the bone's own rotation on its parent, track position = its own place on
  its parent; they replace the skeleton's rest (sk[6], quaternion + place). World = own x parent's world (row vectors);
  skin = inverse(bind) x world. The per-bone "A*q*B, C*pos+d" of hiro_anim_calib.json only existed because the bind
  matrices were read with their axes in the wrong order (stored z, y, x). On Hiro's exactly measured bones: 0.00 degrees off.
- **boneId -> bone is the skeleton's own 256-byte table, but of the SAME LEVEL as the .ANM.** Ids up to 67 are the same
  everywhere; the dynamic ones (face, cape, beard, ponytail; 92 and up) are dealt out anew per level. With another level's
  table the jaw gets the mouth corner's track.
- A clip can be made for another body (Ninja Master's set: 327 of 340 for the small ninjas' body; Futo's: 53 of 234).
- Things hang on their bone with no offset of their own: the rope on "weapon attach back", the knot on HEAD, held weapons on
  the hand attachers. Hiro's sword on his back is the exception (an offset not found in the files yet).

## 2026-12-15 (later): THE BLOCKS, THE CHARACTERS' LISTS, AND THE KEYS

The file is blocks from +0x10: `u32 kind, u32 size (high bit = flag)`, the next one at +size. Read by the studio's `io/Anim.cs`; all 22 levels.

- **Kind 5**: a set's clip list. **Kind 6**: one per character: its name (`anmcol:animationdatabase#Ninja`, padded to 4), then u32
  words: `n` (how many things it can do), the clip entries `clip << 16 | when` (each thing's in a row, the last one of a row has
  low byte 0), a 0, `N`, and N byte offsets from `n` on (-1 = this character cannot do it), one per thing. ⚠ `n` is NOT the
  number of clips: reading n entries lost a third of Hiro's.
- **Kind 7**: the names of the N things ("/Movement/Run/Forward"): count, then (u16 text offset, u16 id), then the text.
- **when**: bits 4-6: 1 = only armed (`SetIsArmed`), 2 = only unarmed, 0 = either way; bit 7 another condition; low 4 bits = weight.
- **Kind 4**: the clips: count @+8, data size @+12, bone names' text @+16, clip names' text @+20, morph names' text @+24. Headers from
  block+0x3c, 0x50 each; data after them.
- Clip header: frames u16 @+2, fps u16 @+4, **key count u16 @+6**, data @+0xc, **keys @+0x10** (from the data's start), +0x30 = place in the
  .SND file (the clip's sounds; not read).
- **Keys** (the code's "meta keys"), 8 bytes: u32 what, u16 frame, u16 0xFFFF. From the E3 prototype's
  `ZQuicktimeEventHandler::StartEventsFromAnimHeader`/`UpdateAnimation` and `ZNinjaCloseCombatAttack::OnMetaKey`: 6 = sword out, 7 = sword
  away (boss moves; in the hat clips the hat), 13/14 = a blow starts/ends, 34/35 = the weapon's trail starts/ends, 41 to 47 and 60 = the
  buttons to press.
- Nearly all of a character's clips are in one level's file; the rest (story scenes) are a few in each of the others
  (Hiro 470 = 450 in C09_BossFight + 20 in nine more).
