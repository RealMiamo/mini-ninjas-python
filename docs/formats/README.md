# File format documentation

Mini Ninjas (Glacier 1) uses several proprietary file formats inside its scene zips. This folder documents what we know about each.

## Quick reference

| Format | Status | Doc |
|--------|--------|-----|
| **PRP** — scene property byte-stream | ✅ Read+Write | [PRP.md](PRP.md) |
| **GMS** — scene tree / entity table | ✅ Read | [GMS.md](GMS.md) |
| **MAT** — materials, render states, textures | ✅ Read+Write | [MAT.md](MAT.md) |
| **PRM** — geometry/mesh data | ⚠️ Partial | [PRM.md](PRM.md) |
| **ZIP container** — IOI's slightly non-standard zip layout | ✅ Read+Write | [ZIP-container.md](ZIP-container.md) |
| **BUF** — string buffer (object names) | Read-only, NUL-terminated ASCII | (no doc — trivial) |
| **TEX** — textures | Not yet decoded | (need QuickBMS or similar) |
| **ANM** — animations | Not yet decoded | |
| **SND/WAV/WHD** — audio | ✅ Decoded + extractor written | [SND.md](SND.md) |

## What goes in a level zip

A level like `C01_NinjaVillage_Main.zip` contains:

```
Scenes/Locations/C01/
├── C01_NinjaVillage_Main.gms       Scene tree (entities)
├── C01_NinjaVillage_Main.buf       String buffer (entity names)
├── C01_NinjaVillage_Main.prp       Property data (entity field values)
├── C01_NinjaVillage_Main.MAT       Materials (render states + colors + textures)
├── C01_NinjaVillage_Main.prm       Geometry (vertex/index data)
├── C01_NinjaVillage_Main.tex       Textures
├── C01_NinjaVillage_Main.ANM       Animations
├── C01_NinjaVillage_Main.SND       Sound references
├── C01_NinjaVillage_Main.zgf       (?)
├── C01_NinjaVillage_Main.sup       (?)
├── C01_NinjaVillage_Main.oct       (Octree?)
├── ... and others
└── menu/                            UI XMLs
Shaders/PC/FX/                       HLSL .fx files
```

Plus the level's PRP/GMS/MAT/PRM are the **scene data** (what we focus on for editing). Other files are textures, animations, sounds, UI XML — we haven't decoded those yet.

## Data flow

Loading a level:

1. Engine opens the zip.
2. Reads `Loader_Sequence.zip` first if present (in `Scenes/AllLevels/`) — has shared assets.
3. Reads the level's `.gms` to build the scene tree (entity hierarchy + their type IDs and per-instance fields).
4. Reads the level's `.prp` — per-entity property values, decoded using the type registry to know property names/types.
5. Reads the `.mat` — material definitions; each entity references materials by name.
6. Reads the `.prm` — vertex/index data for meshes; each entity references PRM chunks by index (PrimId in GMS).
7. Compiles `.fx` shaders (or uses `%LOCALAPPDATA%/Temp/*.fx*` cache).
8. Renders.

## Modder's mental model

To make a complete edit, you usually need to coordinate across formats:

- **Move an entity:** edit its `f[16]-f[18]` floats in GMS (if statically placed) OR find the corresponding ZGEOM property in PRP and edit Position there.
- **Change material color:** edit the COLO sub-block in MAT.
- **Make an entity invisible:** edit its ZSTDOBJ `Invisible` Bool in PRP. (Caveat: doesn't affect runtime-instantiated entities like carried weapons — see `docs/investigation/carried-sword-problem.md`.)
- **Add a new entity:** insert a new BeginObject..EndObject sequence in PRP, add a corresponding entity record in GMS, ensure the type ID is registered. (Not yet built into our tools.)
- **Replace a mesh:** modify PRM data. (Not yet possible — we don't fully understand PRM.)
