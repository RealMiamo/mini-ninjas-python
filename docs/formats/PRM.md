# PRM — Primitive (mesh) data

The `.PRM` file holds geometry — vertex buffers, index buffers, and the metadata records that point to them. **Our understanding of this format is partial.**

## File header

| Offset | Size | Field        | Notes                                          |
|--------|------|--------------|------------------------------------------------|
| 0      | 4    | `data_size`  | int32 — total size of the data section. The directory starts immediately after. |
| 4      | 4    | `count`      | int32 — number of directory entries            |
| 8      | -    | data         | Variable-size data section (vertex/index/etc.) |
| `data_size` | -| Directory    | `count` × 16-byte directory entries            |

## Directory entry (16 bytes per entry)

| Offset | Size | Field   | Notes                                          |
|--------|------|---------|------------------------------------------------|
| 0      | 4    | `eoff`  | int32 — offset into the data section            |
| 4      | 4    | `esz`   | int32 — size of the chunk in bytes              |
| 8      | 4    | `eflags`| int32 — observed: `0x1`, `0x0`                  |
| 12     | 4    | `eunk`  | int32 — observed: `0x0`                         |

## Two types of chunks

The data section contains chunks pointed to by directory entries. By size and content:

### Type A: 64-byte metadata records (small)

These start with magic `00 01 07 00` (LE: `0x00070100`). Size is consistently `0x40` (64 bytes). They reference OTHER PrimIds — i.e. they're descriptors that compose primitives from sub-chunks.

Example for PrimId 305 in C01:
```
00 01 07 00 | 00 00 00 00 | 00 00 00 00 | 02 00 00 00
              ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
              count=2 (sub-chunks?)
2a 00 00 00 | 01 00 00 00 | 30 01 00 00 | c5 cf 03 00
                            ^^^^^^^^^^^
                            0x130 = 304 (ref to PrimId 304?)
```

For PrimId 339:
```
First 32 bytes: 00 01 07 00 ... 07 00 00 00 52 01 00 00 06 00 00 00 44 01 00 00
                             count=7?  338?       count=6?  324?
```

Multiple references to other PrimIds inside each metadata record.

### Type B: vertex data (larger)

Size proportional to `vertex_count × stride`. Stride observed at 40 bytes per vertex (12 bytes XYZ + UV + color + normals?). Validation script `find_sword_chunks.py` finds these by checking if the bytes-as-floats form valid coordinates.

In C01: ~1334 valid geometry chunks out of 12047 total directory entries. Most directory entries are Type A metadata or padding.

## Patching a directory entry

Setting `esz=0` for a chunk does NOT prevent the engine from rendering it — the engine reads from the offset directly using internal size from data, not the directory size. (Verified empirically with v43/v44 mods.)

Zeroing the data bytes themselves likely corrupts the chunk and may cause crashes; we have not tested this safely.

## Caveats

- The 64-byte metadata records are only partially decoded. We know they reference other PrimIds but not the exact field layout.
- Vertex format/stride may vary per chunk (40 bytes is common but not universal).
- Index buffers (triangle lists) have not been distinguished from vertex buffers.
- We don't know how to safely add new geometry to a PRM file — appending bytes + adding a directory entry should work in theory but hasn't been validated.

## What this means for modding

**Possible today (with care):**
- Identify which PrimId an entity uses (via GMS f[2]).
- Read existing chunk data.

**Not yet possible:**
- Replace a mesh with custom geometry.
- Inject new PRM chunks the engine renders correctly.

This is the next big format frontier. Cracking PRM unlocks custom 3D model replacement (one of the main goals).

## Credits

Reverse-engineered through `Tools/find_sword_chunks.py` analysis. No external documentation found for Glacier 1 PRM format.
