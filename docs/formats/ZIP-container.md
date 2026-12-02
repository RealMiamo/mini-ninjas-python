# Custom ZIP container quirks (IO Interactive Glacier 1)

Mini Ninjas (and other Glacier 1 games) ship game data in `.zip` files that look like standard ZIPs but have one critical quirk that makes Python's `zipfile` module reject them after binary modification.

## The bug we hit

We wrote modified zip files using a custom binary patcher (`patch_zip_inplace`). When read back with Python's `zipfile.ZipFile().read()`:

```
zipfile.BadZipFile: Bad CRC-32 for file 'Scenes/.../*.prp'
```

…even though the game itself loaded the modified file fine.

## Root cause

The `patch_zip_inplace` function in early versions wrote the new CRC-32 to the **wrong offset in the central directory entry**:

| Field             | Local file header offset | Central directory offset |
|-------------------|--------------------------|--------------------------|
| Compression method | +8 (2 bytes)             | +10 (2 bytes)            |
| Last mod time     | +10 (2 bytes)            | +12 (2 bytes)            |
| Last mod date     | +12 (2 bytes)            | +14 (2 bytes)            |
| **CRC-32**        | **+14 (4 bytes)**        | **+16 (4 bytes)**        |
| Compressed size   | +18 (4 bytes)            | +20 (4 bytes)            |
| Uncompressed size | +22 (4 bytes)            | +24 (4 bytes)            |
| Filename length   | +26 (2 bytes)            | +28 (2 bytes)            |

Our code originally wrote the CD CRC to `+14` (the LOCAL header CRC offset). The game ignored the mismatch — Python's strict validator did not.

## Fix

In any patcher that writes back into a Glacier 1 zip, the central directory CRC update is at **offset +16**:

```python
# Local file header CRC: at +14
struct.pack_into('<I', raw, local_off + 14, new_crc)

# Central directory entry CRC: at +16  (NOT +14)
struct.pack_into('<I', raw, cd_off + 16, new_crc)
struct.pack_into('<I', raw, cd_off + 20, len(new_compressed))   # comp size
struct.pack_into('<I', raw, cd_off + 24, len(new_content))      # uncomp size
```

This is fixed in `Tools/flip_hiro_invisible.py` and the docs reference it. Many of the older `Tools/build_v*_invisible.py` scripts still have the bug — the game tolerates them.

## Compression method

Most files are stored with deflate (compression method 8). Our patchers compress with `zlib.compress(data, 9)[2:-4]` — strips zlib header (2 bytes) and Adler-32 trailer (4 bytes) to get raw deflate as expected by ZIP.

A few files are stored uncompressed (method 0). Our patchers don't currently distinguish — when patching uncompressed entries, we'd need to skip the deflate step. Not encountered as a real problem so far.

## Engine vs. Python tolerance

- The game engine: lenient — ignores CRC mismatches, accepts modified zip files even with invalid central directories as long as the data is readable.
- Python `zipfile`: strict — validates CRCs on read, fails fast.

When testing modifications, **load the modified zip with Python first** to catch errors early, then test in-game.

## Why this matters for tooling

A naive "just use Python's zipfile" approach will read original game zips fine but will refuse to read your modified zips (because of CRC mismatches in earlier-patched files). Either:

1. Use the custom `read_zip_entries` / `patch_zip_inplace` functions in `Tools/` that don't validate CRCs.
2. Always update CRCs correctly when writing.
