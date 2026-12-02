# MAT — Material file

The `.MAT` file inside each scene zip contains material definitions: render states, color/texture bindings, and shader effect references. It uses a **tagged BIND-block** layout — every entry is a 4-byte FourCC tag (stored reversed so it reads correctly little-endian) plus a 12-byte payload.

## Top-level structure

A MAT file is a sequence of **material entries**. Each material is:

- A NAME bind (the material's name, e.g. `Weapons/Sword_Ninja_01_WPN_LN`)
- Several other binds: shader-effect names, texture references, color bindings, render state references

Most materials have:
- 1 RSTA bind (render state — refs a sub-block defining alpha-blend, blend mode, opacity, alpha test, etc.)
- 1+ TEXT binds (texture references)
- 1+ COLO binds (color/vector bindings to shader constants like `v4DiffuseColor`)
- DIXT binds (texture indices)

## BIND entry layout (12 bytes)

| Offset | Size | Field   | Notes                                              |
|--------|------|---------|----------------------------------------------------|
| 0      | 4    | tag     | FourCC stored byte-reversed (e.g. `'EMAN'` reads as 'NAME')|
| 4      | 4    | val     | int32 — usually an offset to a sub-block, or a literal value |
| 8      | 2    | cnt     | uint16 — count of sub-entries (for sub-blocks) or string length (for NAME) |
| 10     | 2    | typ     | uint16 — type marker (1 = string ref, 2 = int, 0 = float) |

## Common tag types

| FourCC | Reversed bytes | Meaning                                 |
|--------|---------------|-----------------------------------------|
| NAME   | `EMAN`        | Name (val = string offset, cnt = string length, typ = 1) |
| OLOC   | `COLO`        | Color/vector binding (val = sub-block offset for vector data) |
| ATSR   | `RSTA`        | Render state (val = sub-block offset)    |
| TXET   | `TEXT`        | Texture reference (val = sub-block)      |
| TXID   | `DIXT`        | Direct texture index (val = int texture ID) |
| BANE   | `ENAB`        | Enable flag                              |
| ULAV   | `VALU`        | Value (typically 4-float vector follows) |
| EVOM   | `MOVE`        | Movement / animation reference           |

## Sub-block: COLO

A COLO bind's `val` points to a 36-byte sub-block:

```
+0   NAME tag → val = string offset to constant name (e.g. "v4DiffuseColor")
+12  ENAB tag → val = 1 (enabled)
+24  VALU tag → val = offset to 16-byte float4 (RGBA values)
```

Example — Bow_Ninja_WPN_LN material in C01 has its first COLO at offset `0x026E0`:
```
0x026E0: 'OLOC' val=0x00DB8 cnt=3 typ=3
```
Sub-block at `0x00DB8` contains the default `v4DiffuseColor = (1, 1, 1, 1)`.

To make the material black/invisible, we either:
- Modify the float4 at the sub-block's `VALU` target → affects all materials sharing this sub-block
- Create a NEW float4 + sub-block at the end of the MAT, then redirect the COLO bind's `val` to point at it → only this material affected

## Sub-block: RSTA

Render state sub-block. Each entry inside is itself a 12-byte BIND. Common entries:

| Tag       | Reversed | Meaning                                                |
|-----------|----------|--------------------------------------------------------|
| NAME      | EMAN     | Block name ("RenderState")                             |
| ENAB      | BANE     | Master enable                                          |
| BENA      | ANEB     | Blend enable (D3DRS_ALPHABLENDENABLE)                  |
| BMOD      | DOMB     | Blend mode (string ref to "ADD"/"SCREEN"/etc.)         |
| OPAC      | CAPO     | Opacity (typ=0, val = float)                           |
| ATST      | TSTA     | Alpha test enable                                      |
| AREF      | FERA     | Alpha ref value (0–255)                                |
| FENA      | ANEF     | Fog enable                                             |
| CULL      | LLUC     | Cull mode (string ref: "DontCare"/"None"/"CW"/"CCW")    |
| ZBIA      | AIBZ     | Z-bias                                                 |
| ZOFF      | FFOZ     | Z-offset (typ=0, val = float)                          |

Number of entries varies; some 9-entry, some 11-entry. `RSTA.cnt` field on the parent BIND tells the parser how many to read.

## Modifying a material — recipe

To override a material's render state and color (used to make the sword invisible):

1. Append a new float4 (16 bytes of zero) to the end of the MAT.
2. Append a new COLO sub-block (36 bytes: NAME → "v4DiffuseColor" string offset, ENAB=1, VALU → new float4 offset).
3. Append a new RSTA sub-block (e.g. 11 entries: NAME, ENAB=1, BENA=1, BMOD=SCREEN, OPAC=0, ATST=1, AREF=0xFF, FENA=1, CULL=DontCare, ZBIA=0, ZOFF=0).
4. Patch the material's COLO bind `val` (at the COLO tag offset + 4) to point to the new COLO sub-block.
5. Patch the material's RSTA bind `val` (at the RSTA tag offset + 4) to point to the new RSTA sub-block, and update `cnt` to match new RSTA's entry count.

See `Tools/build_v33_invisible.py` for a working example.

## Materials that share a sub-block

Many materials in a scene share the default COLO sub-block (e.g. `0x00DB8` for the default `v4DiffuseColor=(1,1,1,1)`). Modifying this shared sub-block affects ALL materials referencing it. Modifying just the BIND `val` for one material's COLO redirects only that one.

In Mini Ninjas C01:
- `Weapons/Sword_Ninja_01_WPN_LN` and `Weapons/Bow_Ninja_WPN_LN` both reference `0x00DB8` for `v4DiffuseColor`.
- Patches that hide Hiro's sword material also affect every other material sharing `0x00DB8` — this is why our v33 mod accidentally hides samurai swords too.

## Caveats

- The MAT format uses FourCC tags stored byte-reversed. When debugging, always reverse the 4 bytes you read to make sense of them.
- We have not yet decoded the **TEXT** sub-block format in detail — it references textures via DIXT (texture indices), but the index → file mapping requires looking at the `.TEX` table.
- Some bind types (`MOVE`, `EVOM`) are observed but not yet documented.

## Credits

Reverse-engineered through binary inspection of `C01_NinjaVillage_Main.MAT` cross-referenced with shader behavior. No external documentation found for Glacier 1 MAT format.
