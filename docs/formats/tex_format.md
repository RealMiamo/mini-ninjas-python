# TEX Format Specification — Mini Ninjas (Glacier 1)

**Status:** Container format fully reverse-engineered via pattern scan + size validation (no dedicated loader decomp needed). Textures are raw DXT1/DXT5 blocks with small header. ~80% complete (export to DDS works; full mipmap decode + format codes confirmed empirically).

**Loader entry points:**
- `ZTextureManagerD3D` (RTTI 0x0081cd80), `ZTextureAnim`.
- Resource load via zip → TEX blob → D3D texture create (DXT compressed path).
- PRM DESCRIPTION.textureId and MAT DIXT/TEXT binds cross-ref into this table (by index or name?).

## File Layout
Container of concatenated entries. No global header/TOC at start in observed samples (first magic at +0x14 in C01 82MB file).

Each entry (variable size, prefixed):
```
[offset-4]  u32   entry_size   (size of this block including magic+data)
[offset+0]  8B    magic        "1TXD1TXD"
[offset+8]  u32   variant      (streaming/LOD ID, e.g. 128; NOT width)
[offset+12] u32   w_h_packed   (u16 LE width | (u16 LE height << 16))
[offset+16] u32   mip_count
[offset+20] 12B   pad          (often zero)
[offset+32] ...   name         NUL-terminated ASCII path e.g. "Effects/Weapon Effects/Weapon_Swipe_Yellow_01"
[...]       ...   pixel_data   raw DXT (size validated vs w/h/mips)
```

- DXT1 (8B/block) vs DXT5 (16B/block) auto-detected by comparing computed total size (including all mips) vs actual pixel_bytes (±64 tolerance for rounding).
- Mip chain: standard halving until 1x1; ls = ((w+3)//4)*((h+3)//4)*bpb for level 0.
- Power-of-2 only (1..4096).

## Texture format codes / variants
- Observed: DXT1 (most opaque), DXT5 (alpha).
- No explicit fourcc in header — inferred from data size.
- variant field appears to be per-texture streaming hint (small ints or 0x80+).
- Names are unique paths; used by materials/effects.

## Extraction
- Scan whole blob for "1TXD1TXD", validate w/h power2 + size match → emit DDS.
- DDS output: standard header (DDS + DXT1/5) + raw pixels (mip 0+).
- C01 82MB → 1000+ DDS files (many shared across levels via AllLevels zips).

## Open
- Exact global header before first entry (if any) — parse_tex skips early false positives.
- Whether textureId in PRM is direct index or name hash — currently name-based lookup in practice.
- Full streaming/LOD logic for variant field (engine probably selects lower mips).

**Parser:** `Tools/tex_parser.py` (TexReader: list_textures(), extract_dds(name_or_idx, out_dir)).
**Verification:** C01 extracts 1000+ valid DDS; first entry 128x256 "Effects/..." DXT5 mips=8; round-trips to viewable textures.

**Sources:** Tools/parse_tex.py (proven scanner), binary inspection of C01.TEX inside zip, PRM/MAT cross-refs, D3D texture creation patterns.

---

## CORRECTION (2026-09-03): there IS a table of contents, at the END of the file

The "no global header/TOC" note above is wrong, and so is "no explicit fourcc". Re-derived while
building `Tools/tex_upscale.py`, verified against all 691 entries of C01:

```
+0   u32 tocRegion   = fileLen - 16384     ; entry-offset table lives at tocRegion + 512
+4   u32 auxRegion   = fileLen - 8192      ; sparse texture-ANIMATION pointers
+8   u32 0
+12  u32 4
+16  entries, each starting on a 16-byte boundary:
        u32  size          (magic .. end of entry)
        8B   magic         <- this IS the format code, not a guess from size
        u32  variant
        u32  w_h           HEIGHT in low word, WIDTH in high word (the "transposed dims")
        u32  mipCount
        12B  unknown       (final dword is often float 1.0)
        ..   name, NUL-terminated
        mips: u32 byteSize + data, x mipCount
        u32  0             terminator
tocRegion+512: u32 entryOffset x N, zero-terminated
```

**Magic = format.** C01 holds `1TXD`=DXT1 (299), `ABGR`=raw32 (358), `3TXD`=DXT3 (27),
`5TXD`=DXT5 (2), `4A61`=A4R4G4B4 (5). Reversed they read DXT1/RGBA/DXT3/DXT5/16A4 — the fourcc was
sitting in the magic the whole time, so the size-matching heuristic was never needed.

**`ABGR` pixels are literally R,G,B,A** despite the name. Confirmed against content, not assumed:
`Effects/Fire/Fire_01` decodes to orange (R179 G113 B5) under a plain RGBA reading, pink reversed and
blue as BGRA; the blue and yellow glow textures agree, and 334 of the 358 carry a real alpha mask at
byte 3 (the other 24 are opaque additive effects, correctly).

**`4A61` = D3DFMT_A4R4G4B4**, one LE u16 per texel, nibbles A,R,G,B from the top down. Identified
from the data: each such texture contains exactly 16 distinct u16 values differing ONLY in the top
nibble, with the low 12 bits pinned at 0x000 or 0xFFF — a solid black or white decal carrying a
16-level alpha mask (snow_decal_01, Samurai_Black_Glow, Firefly_Animated, Magic_KujiSign_Particle).

**The TOC is an INDEX -> offset map, not a sorted list.** The auxRegion holds a sparse parallel array
whose few non-zero slots point just past certain entries, at a small record of
`{frameCount, tocIndex x frameCount}` — texture animation (all five are `*_Animated` or water). Those
records name textures by *TOC index*, so a slot's POSITION identifies a texture and the offsets it
holds need not ascend. That is what makes appending a resized entry and repointing one slot safe.

**Mip count rule:** `log2(min(w, h)) + 1` — the chain stops when the short side reaches 1, not 1x1.
Note some textures ship with `mips=1` (Hiro's `Characters/Ninja/MiniNinja01` among them), i.e. no
mip chain at all.

**Raising resolution:** `Tools/tex_upscale.py` appends a re-encoded entry at the old tocRegion,
repoints that one TOC slot, and moves the two trailing regions, keeping `fileLen - 16384/-8192`
exact. All other entries keep their offsets and the aux region stays byte-identical. Verified:
691/691 entries re-parse, mip chains walk, DXT1 round-trip 37.6 dB PSNR.
