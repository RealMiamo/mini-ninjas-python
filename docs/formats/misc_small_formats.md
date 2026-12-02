# Misc Small Scene Formats — SUP / ZGF / SGP / SGD / RMC / RMI / SMP / SND / LOC (Glacier 1 Mini Ninjas)

**Status:** Tinies (SUP/ZGF) fully decoded. SGP/SGD/RMC/RMI/SMP header+counts actionable. SND/LOC header + high-level only (per budget; audio/text mods lower priority).

**Common loader:** All dispatched from scene bulk loader `FUN_004551a0` / `FUN_00455250` (ninja.exe). They PUSH the extension table at VA `0x0076acc4` containing the literal strings:
```
rmc\0rmi\0oct\0col\0gst\0smp\0buf\0...prp\0tex\0mat\0snd\0...zgf\0sgp\0sgd\0...
```
No per-format "LoadXXX" thunks for most; generic stream + type-specific ctor (e.g. ExplodableOctree for SGD/OCT).

## SUP (24 bytes) — Superblock / DLC marker
```
u32 0          // 0
u32 0x80000018 // size | flag (high bit)
u32 size=24
u32 ver=1
u32 fourcc=0x46434c44 "DLCF"
u32 8
```
**Note:** Self-describing size, "DLCF" fourcc (DLC File?). Appears even in base C01 (not just DLC). Quick win, fully parsed.

**Parser:** `Tools/misc_small_parser.py:MiscSmallParser.parse_sup()`

## ZGF (17 bytes) — ZGF Version Stub
```
u32 8
u32 size=0x11 (17)
u32 ver=1
u32 0x47465401 (bytes 01 54 46 47 = "TFGZ"; "ZGFT" variant / endian)
u8  0x08 ...
```
Whole file = header. Magic/version marker for ZGF subsystem (possibly "Z Geom File" or internal). Fully decoded.

**Parser:** same as SUP.

## SGP + SGD — Scene Graph Persistent / Data (Explodable Octree)
- **SGP** (~7KB): Header `23, 84, 14, 649, 46, 1.0f, ...` followed by float blobs (positions/bboxes). 23 "groups" or nodes? 649 sub-entries.
- **SGD** (~1.6KB): u32 1600 + `" ExplodableOctree\0"` + CD-padded data with floats. Augments the main ZOctree for destructible/explodable geometry.

**Link to OCT:** SGD data fed to `ZOctreeCompiled` (see below). Runtime: FUN_0045cc00 allocates ZOctreeCompiled, calls vtbl+0x14.

**Parser:** `misc_small_parser.py:parse_sgp_sgd()`

## RMC + RMI — Room Connectivity / Room Info (Portals/Zones)
Both share scene bbox vec3 at +4: `(339.47, 108984.27, 2681.45)` — same as OCT header.

- **RMC** (1560B): u32 160 + bbox + u32s + u16@0x1c `(5,0,4,10,...)`. ~5 rooms, portal connectivity graph (edges between zones for culling/AI/visibility).
- **RMI** (3820B): u32 320 + bbox + u16 `(6,0,1,11,...)`. 6 rooms, per-room info (names? props? activation; see ZRoom* RTTI 0x00778270+, ZRenderEntryRoom).

**Usage:** Portal culling, room-based audio (reverb "Small Water Room" etc in strings), AI pathing, dynamic geom (ZRoomShatterList etc).

**Parser:** `misc_small_parser.py:parse_rmc_rmi()`

**Sources:** Binary scan of C01 samples, ext list @0x76acc4, ZRoom RTTI.

## SMP (2204B) — Sample Points
Header: `110 (0x6e), 5532, ...` + vec4 floats at +4 (world positions?).

~110 points + associated data. Likely navmesh samples, spawn markers, or grass/collision probes. (Not fully walked due to budget.)

**Parser:** `misc_small_parser.py:parse_smp()`

## SND (933KB) — Sound Bank
Header: u32 `932784, 933312 (size), 3, 4` + manifests `"PC_Def.str\0PC_Eng.str\0..."` (the 4 lang str files).

Bulk after header: audio data (WAV/WHD style? openal32 buffers). 3+ langs/configs. **Header-level decode only** (full curve/wave parsing out of scope; audio mods rarely requested).

**Parser:** `misc_small_parser.py:parse_snd()`

**Loader hint:** snd entry in ext list; SoundInfo / Audio_Volume_* strings nearby.

## LOC (localization, ~75KB/lang)
Header: 3x large u32 (~12M,18M,19M), `"AllLevels\0"`, then u32 offset table (0x0d8010, 0x0dd2, ... increasing), string pool tail with NULs (~ thousands).

Per-lang (English/Dutch/...). Key->value for UI strings, mission text, names. **Partial:** header + section + offset scan sufficient for text mods (replace strings by offset or append).

**Parser:** `misc_small_parser.py:parse_loc()`

**Sources:** C01_* .LOC samples, string scan in exe.

## Open / Unknown (all)
- Exact meaning of SGP counts (23/84/649) and float layout — needs xref from SGD loader or ZSceneGraph.
- RMC/RMI full record types (portal edges vs room props) — ZPortalMonk / ZRoom* vtables would clarify.
- SMP payload after first 8B — 110 records of what size?
- SND: wave format (openal? ogg in bank?), how manifests bind to events.
- LOC: is first u32 a hash/size or compressed? Exact key encoding (before strings).
- OCT tree walk (see separate oct_format.md) — the real prize for geometry placement/collision.

**Verification (C01 samples):** All parsers run cleanly, report matching sizes/bboxes across OCT/RMC/RMI, correct manifest strings in SND, "AllLevels" + offsets in LOC, "ExplodableOctree" in SGD, DLCF/ZGFT in tinies.

**Next:** Hook FUN_0045cc00 + vtbl for live OCT queries; parse RMC portal graph for culling mods.
