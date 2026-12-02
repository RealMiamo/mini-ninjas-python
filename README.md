# Mini Ninjas modding — Python apps

Source for the Python side of a Mini Ninjas (PC, 2009) modding project. This is the older version
of the tools; the C# versions live in the companion repo, `mini-ninjas-csharp`.

| Folder | What it is |
|---|---|
| `apps/python/magic mod launcher/dev/` | **Mod launcher** (`HiroInvisMod.py`, pywebview UI) |
| `apps/python/magic mod launcher/dev/runtime/` | Frida hooks + the in-game dev console (`dev_console.js`) |
| `apps/python/mini ninjas model viewer/dev/src/` | **Mod Studio** (`mod_studio_app.py` + `mod_studio.html`): model viewer, reskins, Level Editor, level builder |
| `scripts/python/` | The shared scripts the two apps import or run (mod baker, Texmod support, updater, ...) |

Keep the folder layout: the apps find `scripts/python/` by walking up from their own folder.

## Running

- Python 3 on Windows.
- `pip install pywebview frida pillow keyboard numpy` (+ `imageio-ffmpeg` for the studio's video conversion)
- Launcher: `python "apps/python/magic mod launcher/dev/HiroInvisMod.py"`
- Mod Studio: `python "apps/python/mini ninjas model viewer/dev/src/mod_studio_app.py"`
- Each app has a PyInstaller `.spec` to build an exe.

## Game files

**No game files are included.** You need your own copy of Mini Ninjas; the apps read everything
from it. All game assets belong to IO Interactive / Square Enix.

All addresses in the code are for the Steam PC `ninja.exe` (MD5 `4c252794572b1bb534e48c4a928cb9d6`).

## Credits

- **greyshim** — reverse engineering of the samurai AI's targeting, perception, team and combat-slot
  systems.
- **[ReGlacier](https://github.com/ReGlacier)** — Glacier 1 tooling (HBM_GMSTool, BMEdit, ReHitman)
  this work builds on. `scripts/python/HBM_GMSTool/` is their
  [HBM_GMSTool](https://github.com/ReGlacier/HBM_GMSTool), included with credit and small
  Mini Ninjas changes — see its [CREDIT.md](scripts/python/HBM_GMSTool/CREDIT.md).
