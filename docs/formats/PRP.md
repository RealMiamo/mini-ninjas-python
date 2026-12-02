# PRP — Property byte-stream

The `.PRP` file is the heart of a Glacier 1 scene. It contains the **property data** for every object instance in a level, encoded as a sequence of opcoded instructions. The instruction stream needs to be paired with a **type registry** to decode meaningfully — otherwise it's just typed bytes.

## File header

| Offset | Size | Field            | Notes                                          |
|--------|------|------------------|------------------------------------------------|
| 0      | 14   | Magic            | `"IOPacked v0.1\0"`                            |
| 14     | 1    | `is_raw`         | Bool                                           |
| 15     | 4    | Flags            | Bit-flags. Bit 3 controls token-vs-inline strings. Mini Ninjas C01 has flags=`0xD`. |
| 19     | 4    | (reserved)       |                                                |
| 23     | 4    | `total_keys`     | Number of strings in the symbol table          |
| 27     | 4    | `data_offset`    | Offset where the byte-stream data begins       |
| 31     | -    | Symbol table     | NUL-terminated ASCII strings, `total_keys+1` of them |
| -      | 4    | Object count     | Number of `BeginObject` markers in the data    |
| -      | 1    | Container opcode | Marker (`0x4`) for the ZDefinitions block      |
| -      | 4    | `n_definitions`  | Number of ZDefinition entries                  |
| ...    | ...  | ZDefinitions     | Each: `0xC` opcode + 4-byte string token + `0x9` opcode + 4-byte int32 (kind) + payload |
| ...    | ...  | Instruction stream | Sequence of opcoded properties (the actual scene data) |

## Opcodes

Single-byte opcodes; many have a "named" variant (high bit set) where a name token precedes the value:

| Opcode | Name              | Payload                                         |
|--------|-------------------|-------------------------------------------------|
| `0x01` | Array             | int32 length, followed by N values, ends with `0x7C` (EndArray) |
| `0x02` | BeginObject       | (no payload)                                    |
| `0x03` | Reference         | (not handled by HBM_GMSTool writer yet)         |
| `0x04` | Container         | int32 length                                    |
| `0x05` | Char              | 1 byte                                          |
| `0x06` | Bool              | 1 byte (0 or 1)                                 |
| `0x07` | Int8              | 1 byte                                          |
| `0x08` | Int16             | 2 bytes                                         |
| `0x09` | Int32             | 4 bytes                                         |
| `0x0A` | Float32           | 4 bytes                                         |
| `0x0B` | Float64           | 8 bytes                                         |
| `0x0C` | String            | If flags bit 3: 4-byte token index. Else: 4-byte length + ASCII + NUL. |
| `0x0D` | RawData           | 4-byte length + N bytes                          |
| `0x0E` | StringOrArray (E) | Like String but variant marker                   |
| `0x0F` | StringArray       | Variable                                         |
| `0x10` | Bitfield          | 4 bytes                                          |
| `0x7C` | EndArray          | (closes Array)                                   |
| `0x7D` | SkipMark          | (no payload)                                     |
| `0x7E` | EndObject         | (closes BeginObject)                             |
| `0x7F` | EndOfStream       | (no payload)                                     |
| `0x81` - `0x8F` | Named variants of `0x01`-`0x0F` | Same payload, but a name token precedes the value |

See `Tools/HBM_GMSTool/PRP/PRPOpCode.py` for the canonical enum.

## Instance structure (example: ZSTDOBJ)

A typical scene object instance looks like this in the instruction stream:

```
BeginObject              <-- start of instance
StringOrArray_E "BOUNDING_Static"
Array(9)                 <-- ZGEOM.Matrix (9 floats — 3x3 rotation matrix)
  Float32 ...x9
EndArray
Array(3)                 <-- ZGEOM.Position (3 floats)
  Float32 x
  Float32 y
  Float32 z
EndArray
Bool                     <-- ZGEOM.IsInactive
Int32                    <-- ZGEOM.PrimId
Bool                     <-- ZSTDOBJ.Invisible
EndObject                <-- end of instance
```

The order and types of properties are determined by the type registry — the parser walks the type tree (ZSTDOBJ inherits from ZGEOM, so ZGEOM properties come first, then ZSTDOBJ-specific ones).

## Real example from C01: Hiro's sword (`Sword_Hiro_01`)

In `C01_NinjaVillage_Main.prp`, instructions 51168..51189 are:

```
[51168] BeginObject
[51169] StringOrArray_E   'BOUNDING_Static'
[51170] Array(9)
[51171] Float32 0.99999...   (matrix [0])
[51172] Float32 0.00118...   (matrix [1])
... (9 floats total)
[51179] Float32
[51180] EndArray
[51181] Array(3)             (Position)
[51182] Float32 -2.27        (X)
[51183] Float32  0.0046      (Y)
[51184] Float32 15.94        (Z)
[51185] EndArray
[51186] Bool False           <-- IsInactive
[51187] Int32 305            <-- PrimId
[51188] Bool False           <-- Invisible (could be flipped to hide the instance)
[51189] EndObject
```

This is a **scene-template instance** — the spawn template for the in-world Sword_Hiro_01. Note: setting `Invisible=True` here hides the *static spawn instance*, but Mini Ninjas' character system attaches a runtime-rendered sword to Hiro's hand bone via a different mechanism, so this doesn't fix the carried weapon visibility (see `docs/investigation/carried-sword-problem.md`).

## ZIP container quirks

PRP files inside Mini Ninjas zips have a custom CRC layout that breaks Python's standard `zipfile` module:

- Local file header CRC at offset `+14` ✓ (standard)
- Central directory CRC at offset `+16` ✓ (standard)

But the engine itself doesn't validate CRCs — modified files load fine even with stale CRCs. Many of the build scripts in `Tools/build_v*_invisible.py` historically wrote CRC at the wrong offset (`+14` in the central directory) which the game tolerated but Python's `zipfile.read()` would reject as "BadZipFile". Fixed in `flip_hiro_invisible.py` and downstream tools.

## Reading and writing

```python
from PRP import PRPReader, PRPWriter, PRPOpCode

reader = PRPReader('mylevel.prp')
reader.parse()

# Find an instruction by content
for i, ins in enumerate(reader.instructions):
    if isinstance(ins.op_data, dict) and ins.op_data.get('data') == 'Sword_Hiro_01':
        print(f'found at {i}')

# Modify (e.g. flip a bool)
reader.instructions[51188]._set_op_data(True)

# Write back
writer = PRPWriter('mylevel_modified.prp')
writer.write(reader.flags, reader.definitions, reader.instructions,
             is_raw=reader.is_raw, unk0x13=0)
```

## Limitations

- The PRP writer rebuilds the symbol table from scratch on output. As long as the same set of strings appears in both the original and modified data, indices remap correctly. We have not seen this break in practice.
- `Reference` and `NamedReference` opcodes (`0x03` / `0x83`) are not implemented in the writer. None observed in Mini Ninjas C01 PRP.
- PyGhidra (Python 3) is the default for Ghidra 12+; legacy `.py` Ghidra scripts must declare `#@runtime Jython` to use the embedded Jython 2.7.

## Credits

PRP format reverse engineering and the reader/writer code originate from [ReGlacier/HBM_GMSTool](https://github.com/ReGlacier/HBM_GMSTool). This document is a Mini Ninjas adaptation with our notes and example data added.
