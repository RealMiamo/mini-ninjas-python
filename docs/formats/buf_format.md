# BUF Format Specification — Mini Ninjas (Glacier 1)

**Status:** Fully reverse-engineered. Trivial flat string pool. Used exclusively for entity/object names referenced by byte offset from GMS.

**Loader entry points:**
- `ZBufferReader` (RTTI 0x0081ce74). Simple stream wrapper over the .buf blob.
- GMS entity records (f[0]) hold direct byte offsets into the paired .buf for NUL-terminated ASCII names.
- No dedicated "LoadBUF"; treated as raw auxiliary buffer alongside GMS (see scene_loader.json, common_entities.py, add_one_follower.py for usage).

## File Layout
- No meaningful header for string data. The file is a **flat append-only buffer** of NUL-terminated ASCII strings mixed with other binary pools (floats, small tables at start).
- Strings referenced **by absolute byte offset** from start of file.
- End of file typically contains the bulk of entity names (e.g. "Sword_Hiro_01\0", "NinjaVillage_Gate\0").
- Leading bytes often: `"0123456789abcdef\0"` + padding + float vectors + small counts (observed 4113 ents in C01, other counts at 0x150/0x188).
- Total NUL count ~53k in 291KB C01 sample (high density of short names + \xcd padding in some regions).

## Usage (GMS cross-ref)
In decompressed GMS:
- Entity record (96B @ decl_offset): `fields[0] = name_offset` (i32)
- `buf[name_offset : buf.find(b'\0', name_offset)]` → ASCII name
- Confirmed: 90768 → "Sword_Hiro_01"; 74992 → "AllLevels/mainsceneincludes.zip" etc.
- 9124 entities in C01 reference ~thousands of unique names in BUF.

## Editing / Appending
- To add a name: append `b"NewName\0"` at EOF, record the byte offset, write that offset into GMS f[0] for a new/existing entity slot.
- Existing patches (add_one_follower.py, rename_to_follower.py) do exactly this: read BUF, append name, patch GMS/PRP references.
- Padding: engine tolerates appended data; no TOC or size field for strings.

## Open / Unknown
- Leading binary region (pre ~0x5100) contains floats/unknown tables (possibly animation defaults, bbox caches or ZBufferReader internal pools). Not required for name resolution.
- Exact other uses of BUF besides GMS names (if any) — ZBufferReader suggests generic "any data" buffer but observed usage is name strings only.

**Parser:** `Tools/buf_parser.py` (BufReader: offset→str, list_all_strings(), find_by_name()).
**Verification:** C01 291168B, 9124 GMS ents all resolve cleanly, strings match observed entity names in PRP/GMS dumps.

**Sources:** GMS.md (f[0] spec), live parse of C01.buf + GMS, ZBufferReader RTTI, multiple mod scripts that append names.
