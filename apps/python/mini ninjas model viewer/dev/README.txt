Mini Ninjas Mod Studio
======================

TO RUN
------
Double-click  "Mini Ninjas Mod Studio.exe".

No installation and NO Python required - Python and everything it needs are bundled
inside the .exe. (The window uses Windows' built-in WebView2 runtime, on Windows 10/11.)


FIRST-TIME SETUP  (Settings - the gear button, top right)
----------------
1. Mini Ninjas game path - "Auto" tries to find it, or "Browse".
2. Click "Import subjects" - pulls the current supported subjects (Hiro, the followers,
   sword, hat, pack) out of your game so the studio has them to edit.
3. Mod launcher folder - exported mods drop straight into this launcher's "mods" folder.
4. Mods folder - where "Save As" opens for your mod projects.

If the subjects haven't been imported yet, the app opens Settings for you on startup.


WHAT THE APP CREATES  (all next to the .exe, inside this folder)
--------------------
  mod_studio_settings.json   your game path, launcher folder, mods folder
  game assets\textures\      imported subject textures (.png)

Everything the app makes stays inside this folder - you can move or zip the whole "dev"
folder and it keeps working.


FOR DEVELOPERS  (this is the working source now)
--------------
The full source is in  src\  - edit it there. Rebuild with  src\build.bat
(or:  cd src  &&  pyinstaller --noconfirm --distpath .. mod_studio.spec ).
Output is the .exe in this folder. Building is ONLY for developers - end users just
run the .exe and never need Python.

Note: src\import_studio_mod.py, extract_game_assets.py, prm_parser.py,
level_chunk_finder.py and sword_material_split.py are also used by the Mod Launcher
(from the repo's Tools\ folder); when one of those changes it has to be mirrored to
Tools\ so the launcher stays in sync. mod_studio.html and mod_studio_app.py are
studio-only.
