# HBM_GMSTool — credit

This folder is **HBM_GMSTool by [ReGlacier](https://github.com/ReGlacier)**:
<https://github.com/ReGlacier/HBM_GMSTool> (a GMS/PRP scene decompiler and compiler for Hitman:
Blood Money). All credit for it goes to ReGlacier. It is included here so the Mini Ninjas tools run
out of the box; the upstream repository has no license file, so if ReGlacier would rather it not be
redistributed, it will be removed on request.

Changes made for Mini Ninjas:

- `PRP/PRPReader.py` — names are read as `latin1` instead of `ascii`.
- `PRP_BE/` — a copy of `PRP/` that reads big-endian (Xbox 360) PRP files.
- `types/g1_mn/` and `types/TypesRegistry_MiniNinjas.json` — the Mini Ninjas type registry,
  extracted from the game's `ninja.exe` for this project.
