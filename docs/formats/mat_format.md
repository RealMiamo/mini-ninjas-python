# MAT Format Specification — Mini Ninjas (Glacier 1)

**Status:** Fully reverse-engineered for read/write (render states, colors, texture refs). Used by PRM (materialIdx) + GMS entities. Tagged BIND-block layout.

**Loader entry points:**
- No single "LoadMAT" string; materials consumed via ZRender* / shader effect system after zip load.
- Cross-refs: PRM DESCRIPTION chunks (+0x12 materialIdx), entity material names in GMS/PRP.
- See docs/formats/MAT.md (root) + Tools/dump_all_materials.py, build_v33_invisible.py for patches.

## File Layout
Flat sequence of **material entries**. Each material = sequence of 12-byte BIND records.
No global TOC or count — parser scans for known tags (RSTA is reliable first tag per material).

BIND entry (12 bytes):
```
+0  char[4]  tag   (FourCC, **byte-reversed** on disk: b'ATSR' == 'RSTA')
+4  u32      val   (offset to sub-block, or literal int/float bits)
+8  u16      cnt   (sub-entry count or string length)
+10 u16      typ   (1=string ref, 2=int?, 3=vector block, 0=float)
```

## Key Tags (reversed bytes on disk)
| Disk   | Logical | Purpose |
|--------|---------|---------|
| ATSR   | RSTA    | Render state block (val → sub-block with ~9-11 BINDs for blend/alpha/cull/Z) |
| OLOC   | COLO    | Color/vector param (val → 36B sub: NAME + ENAB + VALU float4) |
| TXET   | TEXT    | Texture ref (val → sub with DIXT index or name) |
| TXID   | DIXT    | Direct texture index (val = u32 TEX id, used by PRM textureId too) |
| EMAN   | NAME    | String (val = string offset, cnt = len, typ=1) |
| ULAV   | VALU    | 16-byte float4 payload target |
| BANE   | ENAB    | Enable bool (val=0/1) |
| EVOM   | MOVE    | Animation/move ref (rare) |

## Sub-block examples
- **RSTA sub** (pointed by RSTA.val): sequence of BINDs. Common: NAME("RenderState"), ENAB, BENA (alpha blend), BMOD (string "ADD"/"SCREEN"), OPAC (float), ATST/AREF (alpha test), CULL, ZBIA/ZOFF.
- **COLO sub** (36B): NAME(constant e.g. "v4DiffuseColor"), ENAB=1, VALU → float4 RGBA.
- Many materials share default COLO (0x0DB8 = white 1,1,1,1). Redirect val for per-material override.

## Material identification
- Scan for RSTA tags (b'ATSR'). Each starts a material.
- Material **name** usually in first NAME of the RSTA sub-block (or later TEXT/DIXT).
- C01: 196944 bytes, hundreds of materials (Weapons/, Characters/, Effects/, Level/ etc).

## Cross-references
- PRM desc.materialIdx → index or name lookup into this MAT.
- .TEX indices appear via DIXT / TEXT binds (see TEX spec).
- Shader constants (COLO names) bound at runtime to HLSL .fx in Shaders/PC/.

## Editing notes (from prior patches)
- Append new float4 + COLO/RSTA sub-blocks at EOF.
- Patch BIND.val + cnt to redirect one material without affecting shared defaults.
- See root docs/formats/MAT.md for step-by-step invisible sword example.

**Parser:** `Tools/mat_parser.py` (MatReader: list_materials(), get_material(name), dump_rsta()).
**Verification:** C01 round-trips names + COLO vals; patches from dump_all_materials.py + build_* scripts succeed in-game.

**Sources:** Root docs/formats/MAT.md, dump_all_materials.py, live C01.MAT binary inspection, PRM cross-ref in prm_parser.py.
