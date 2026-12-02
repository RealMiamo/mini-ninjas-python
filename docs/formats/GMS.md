# GMS — Game Scene file

The `.GMS` file accompanies a `.PRP` and contains the **scene tree structure** — which objects exist, what their geometric data is, and how they're parented. Where PRP holds *property values*, GMS holds *the scene graph*.

A complete scene needs three files together: `.GMS` (tree), `.BUF` (string buffer for object names), `.PRP` (property data).

## File header

| Offset | Size | Field           | Notes                                            |
|--------|------|-----------------|--------------------------------------------------|
| 0      | 4    | `uncompressed_size` | int32 — size after decompression               |
| 4      | 4    | `buffer_size`   | int32                                            |
| 8      | 1    | `is_not_compressed` | bool                                          |
| 9      | -    | data            | Either raw or zlib-compressed (raw deflate, wbits=-15) |

Decompressed payload begins with a 4-byte `table_offset` that points to the entity table.

## Entity table

At `table_offset`:

```
table_offset+0   int32  ent_count    (number of entities)
table_offset+4   int32  decl_offset_0    (encoded: high 7 bits = depth, low 24 bits = (offset/4))
table_offset+8   int32  unk4_0
table_offset+12  int32  decl_offset_1
table_offset+16  int32  unk4_1
... ent_count pairs of (decl_offset, unk4)
```

Each entity is then a 96-byte (`0x60`) record at `decl_offset & 0xFFFFFF) * 4`.

### Entity record (96 bytes)

24 int32 fields (`fields[0..23]`):

| Field | Likely meaning                                      |
|-------|-----------------------------------------------------|
| f[0]  | Name offset in BUF (NUL-terminated ASCII)           |
| f[1]  | Header marker (always 0x60 = 96 = entry size)      |
| f[2]  | PRM directory entry reference (e.g. 208 for swords) |
| f[3]  | (varies)                                            |
| f[4]  | (often 0)                                           |
| f[5]  | **Type ID** (e.g. `0x10048d` for "trigger zone" types — used to look up type definition from `TypesRegistry.json`) |
| f[6]  | (often 0)                                           |
| f[7]  | Control flags bitmask                               |
| f[8]-f[15] | Various — depend on entity type                |
| f[10] | Per-instance variant index (Hiro=93, Samurai=94)   |
| f[12] | Per-instance ID (553, 556, 558 — sequential-ish)   |
| f[16]-f[23] | Either 8 floats (transform: matrix + position) for static placement, or indices/refs for runtime-bound entities. The encoding switches based on a flag bit in f[7]. |

### Hiro Sword example

```
gidx=537  name='Sword_Hiro_01'
  f[0]  = 90768           (name @ buf 0x16290)
  f[1]  = 96              (record size)
  f[2]  = 208             (PRM ref)
  f[5]  = 0x10048d        (type ID)
  f[7]  = 0x07000400      (flags)
  f[10] = 93
  f[12] = 553
  f[16-23] = transform floats (X=-2.27, Y=0.0046, Z=15.94 at f[16-18])
```

Compare to Samurai sword:

```
gidx=540  name='Sword_Samurai_01'
  f[5]  = 0x10048d        (same type ID — both are "trigger zone" type)
  f[7]  = 0x07200400      (flag bit 21 set — different transform encoding)
  f[10] = 94              (different variant index)
  f[12] = 556
  f[16-23] = indices/refs (NOT floats — runtime bound to samurai's hand)
```

So Hiro's instance has STATIC float transforms (placed in world space at startup); Samurai's instance has BONE-RELATIVE refs (attached at runtime to a samurai's skeleton).

## Parsing

```python
import struct, zlib

with open('mylevel.gms', 'rb') as f:
    raw = f.read()

uncompressed_size, buffer_size, is_not_compressed = struct.unpack_from('<iib', raw, 0)
if is_not_compressed:
    data = raw[9:]
else:
    real_size = (uncompressed_size + 15) & 0xFFFFFFF0
    data = zlib.decompress(raw[9:], wbits=-15, bufsize=real_size)

table_offset = struct.unpack_from('<i', data, 0)[0]
ent_count = struct.unpack_from('<i', data, table_offset)[0]

for i in range(ent_count):
    addr = table_offset + 4 + i * 8
    decl_offset, unk4 = struct.unpack_from('<ii', data, addr)
    depth = decl_offset >> 25
    self_addr = 4 * (decl_offset & 0xFFFFFF)
    raw_record = data[self_addr:self_addr + 0x60]
    fields = struct.unpack('<24i', raw_record)
    # name from BUF:
    name_offset = fields[0]
    # ...
```

## Caveats

- The `unk4` field after each `decl_offset` in the entity table is not understood — appears to be zero in most cases.
- Field interpretation for f[3], f[4], f[6], f[8], f[9], f[11], f[13]–f[15] varies by type and is not documented per-type yet.
- For dynamic-attachment entities (f[7] bit 21 set), the encoding of f[16]–f[23] as indices vs floats is unclear in detail.

## Credits

Format reverse-engineered through binary inspection of `C01_NinjaVillage_Main.gms` and cross-reference with the parsing code in `Tools/HBM_GMSTool/GMS/` (ReGlacier upstream).
