# ANM Section-4 Layout — LoadDataBlock + 200KB Gap (authoritative 2026-06-23)

Sources: proto `Animation::Manager::LoadDataBlock` disasm @ `Temp/ninja_proto_text.bin:0x192630`,
existing Ghidra decomp (`Tools/ghidra_DecompProtoAnm.txt`), binary cross-check of
`Temp/C01_vanilla.ANM` and `Temp/proto_C02.ANM` (E3 prototype C02, structurally identical to retail).

## Header `+0x0c`

`+0x0c = 2 × N_collections + 2` (verified: C01 26→0x36, proto_C02 27→0x38, C08 30→0x3e).

## File regions (C01 retail, proto_C02 identical grammar)

| Region | C01 offsets | Purpose |
|--------|-------------|---------|
| A Descriptor | `0x30` .. `0x14f48` | Positional collection registration walk: 26× (INDEX-NODE + span + DAT-MARKER). **Resolver only sees collections here.** |
| B Gap / curve map | `0x14f48` .. `0x46110` | ~201 KB block-mapping tables (see below). No `anim:`/`anmcol:` strings. |
| C Keyframe pool | `pool[26]` @ `0x46110` .. EOF | bit31 chunk nodes — actual keyframe/track blobs. |
| D Clip TOC | scattered near EOF | `0x50`-stride `anim:...` entry tables + NUL clip string pool. Consumed by LoadDataBlock. |

proto_C02 cross-check (same grammar, smaller post-descriptor curve block):
- 27 strict index nodes (`size` 40–4000, `anmcol:animationdatabase#*`); last = **Koi** @ `0x1676c`
- Koi index node embeds `[06 00 00 00][datSize=0xadc]`; DAT + curve refs run `0x167b0`..`0x1746c` (~3 KB)
- First keyframe chunk after that span @ `0x1746c` (C01 analogue: `pool[26]` @ `0x46110`)
- Gap/curve bytes use the same packed pool-index refs (`hi16`); 18 refs with index ≥ 27 in proto span

## Animation::Manager::LoadDataBlock (proto 0x192630)

**Does NOT parse the descriptor region or the 200 KB gap.**

Input `r4` → blob with:

```
+0x00  u32 count0     — number of 0x50-byte named entries
+0x04  u32 count1
...
+0x30  u32 count12    — 13 dwords total
+0x34  entry[count0]  — STRIDE 0x50 (80 bytes) each
```

Per 0x50 entry (PPC loop @ 0x192764):
- Find NUL-terminated name inside entry
- Store pointer past name at **entry+0x4c**

Sub-arrays follow entry table; empty when `countN == 0` (chained via conditional offsets in decomp).

This is the **global/per-group clip-name TOC** (`anim:Category/...`), located near EOF in both C01 and proto_C02
(0x50-stride tables @ ~0x92f908+ in C01, ~0xab3628+ in proto_C02) — **not** in the gap.

## 200 KB gap format (Region B)

NOT a LoadDataBlock header (first u32 `0x013e0012` is a record field, not `count0`).

Parsed as repeating records:

```
u16  count       — number of u32 refs following
u16  tag         — collection/slot tag (e.g. 0x013e)
u32  refs[count] — packed pool refs: (keyframePoolIndex << 16) | small
```

Example (C01 @ 0x14f48): `12 00 3e 01` → count=18, tag=0x013e, then 18 packed u32s.

**Referencing model: POOL INDEX (hi16), not absolute file offset.**

Evidence:
- 3665 packed hi16 values in `[26..pool_len)` inside gap
- Zero `anim:` strings in gap
- Inserting index-node at `pool[26]` requires `+1` on all hi16 ≥ 26 in gap + descriptor DAT-markers + index-node u16 lists

## Registration vs LoadDataBlock

| Mechanism | What it registers | Where |
|-----------|-------------------|-------|
| Positional descriptor walk | `anmcol:animationdatabase#Name` collections | Region A only |
| LoadDataBlock | `anim:path#clip` clip TOC → runtime buffers | Region D (post-CHUNKFILE unpack) |
| Gap tables | keyframe pool cross-refs for curve playback | Region B |

Adding Tora: **insert descriptor in Region A** + reindex Region B refs + append keyframe blocks in Region C.
No change needed to Region D clip TOC for basic `#Tora` resolver registration (runtime swap uses collection name).

## Global pool enumeration (`Tools/anm_pool.py`)

**Node grammar (binary-proven on C01 + proto_C02; task-50 leaf hypothesis refuted):**

```
u32 sizeFlag @ offset O
  bit31 = 1           → chunk header present
  low31 = total size  → header + payload (8..0x80000, 4-aligned)

Pool walk = DFS over each byte range [start,end):
  at each 4-byte O, if valid header:
    record (O, size)
    recurse into [O+4, O+size)     ← nested headers inside parents are real slots
    continue sibling scan at O+4
Sort all recorded (O,size) by O → pool index.
```

This is **mathematically identical** to a single-pass flat bit31 scan (`Tools/anm_pool_flat.py`).
It is **not** a sibling-only `O+=size` tree walk and **not** a leaf-only walk that skips data
interiors — the latter yields ~243 nodes and thousands of OOB refs on vanilla C01; 2101/2129
collection refs land inside parent chunk spans.

| File | Pool nodes | Collections round-trip |
|------|------------|------------------------|
| `Temp/C01_vanilla.ANM` | 4594 | 26/26 PASS |
| `Temp/proto_C02.ANM` | 6487 | 27/27 PASS |

Proto PDB CHUNKFILE RVAs (`ChildCount` 0xd8a88, etc.) **do not** land on CHUNKFILE code in
`Temp/ninja_proto_text.bin` (disasm shows unrelated float math). Pool grammar is from file
cross-check only.

`Animation::Manager::LoadDataBlock` (proto blob **0x192630**, PDB **0x262630**) parses the
clip-name TOC (`13×u32` counts + `0x50`-stride entries, NUL-name scan loop @ 0x192764). It does
**not** enumerate this pool.

**Merge pitfalls (tasks 48–50):**

1. **Append index:** use `append_block_get_index` (re-scan after each EOF append), not
   `len(vanilla_pool)` arithmetic.
2. **Descriptor insert shift:** blocks appended before inserting the Tora descriptor at
   `0x14f48` move forward by `desc_len` — `off_map` must be shifted and Tora u16/DAT indices
   rebuilt via `pool_index_at(build_pool(final), final_offset)` (see `C01_register3` fix).
3. **Reindex delta:** inserting the Tora descriptor adds **+1** pool node before keyframe region
   (`pool[26]`); bump all refs `>=26` in gap + existing collections by that delta.

## Tools

- `Tools/anm_pool.py` — faithful pool enumerator + round-trip verifier
- `Tools/merge_anm_register.py` — implements Region A insert + Region B reindex (uses `anm_pool`)
- `Temp/decomp_gap_model.py` — gap record parser + cross-file analysis
- `Temp/disasm_loaddatablock.py` — PPC disasm of proto LoadDataBlock