"""Mini Ninjas Mod Studio — desktop shell (pywebview, same stack as the Magic Mod Launcher).

Hosts mini ninjas model viewer/mod_studio.html in a WebView2 window and exposes a Python API
so the studio's Export button builds a functional launcher mod directly (via import_studio_mod).

Run from source:  python Tools/mod_studio_app.py
Build exe:        see build command in Tools/import_studio_mod.py history / ask Claude
"""
import os
import re, re, sys, traceback, threading, json

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS_DIR)


def _repo_tools():
    """The shared Tools/ folder, found by walking up. Holds app_update, which the launcher imports
    too -- one implementation of "which files are the app's", rather than a copy per app that
    drifts the first time only one of them is fixed."""
    # ⚠ TWO NAMES, NEW ONE FIRST: the shared scripts moved from <root>/Tools to
    # <root>/scripts/python. "Tools" stays as a fallback for an older checkout. Depth raised from 6
    # to 8 because the studio now sits two levels deeper, at
    # apps/python/mini ninjas model viewer/dev/src -- five parents from here to the project root.
    d = TOOLS_DIR
    for _ in range(8):
        for cand in (os.path.join(d, "scripts", "python"), os.path.join(d, "Tools")):
            if os.path.isdir(cand):
                return cand
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return None


_RT = _repo_tools()
if _RT and _RT not in sys.path:
    # APPENDED, not inserted. Tools/ holds a second copy of the baker (import_studio_mod and
    # friends) because the launcher freezes that one, and putting Tools/ first made the studio
    # import the launcher's copy instead of its own -- so editing dev/src and running from source
    # would have done nothing, silently. app_update lives only in Tools/, so the end of the path
    # is enough to find it.
    sys.path.append(_RT)

# Must match STUDIO_VERSION in mod_studio.html, which stamps it into exported mods. The updater
# compares THIS one, because the version a release is known by belongs with the code that ships.
STUDIO_VERSION = "1.4"

# What this build includes (Tools/make_studio_release.py rewrites build_flags.py for a release).
# ⚠ Server management has LEFT the studio. The session server is a standalone executable now
# (`mini ninjas server\MiniNinjasServer.exe`, with its source beside it: one file, its own window,
# nothing to install), so this tool does not start, stop, list or babysit one -- hosting is running
# that exe, and joining is `servers` then `join 1` in the game's own console. The flag is still read so an old build_flags.py cannot switch the
# panel back on silently; the fallback is OFF for the same reason.
try:
    from build_flags import SERVERS as FEATURE_SERVERS
except Exception:
    FEATURE_SERVERS = False

# The studio's own GameBanana page -- the release feed. The page reports every uploaded file with
# its size and MD5, so it answers "is there a new version" and "is this download intact" from one
# request. The launcher has the same arrangement on tools/23535.
STUDIO_GAMEBANANA_PAGE = "https://gamebanana.com/tools/23547"
# Picks our file if the page ever carries more than one download.
STUDIO_FILE_HINT = "studio"

import webview  # noqa: E402
import import_studio_mod as ism  # noqa: E402
from import_studio_mod import save_declarative  # noqa: E402
def _app_dir(name):
    """Locate an app folder ("magic mod launcher", "mini ninjas model viewer") whichever layout
    this checkout uses: <root>/apps/python/<name> after the reorg, <root>/<name> before it.
    ⚠ WALKS UP rather than counting "..": the shared scripts moved from <root>/Tools to
    <root>/scripts/python, and this module exists at two different depths (here and in the Mod
    Studio's own src/), so no single relative path can be correct for both."""
    import os as _os
    d = _os.path.dirname(_os.path.abspath(__file__))
    for _ in range(8):
        for cand in (_os.path.join(d, "apps", "python", name), _os.path.join(d, name)):
            if _os.path.isdir(cand):
                return cand
        p = _os.path.dirname(d)
        if p == d:
            break
        d = p
    return _os.path.join(d, name)      # last resort: let the caller's isdir/open fail normally


def _resource(name):
    """Find a bundled resource (mod_studio.html / subjects.json): PyInstaller bundle first, then
    beside this script (dev/src), then the repo's model-viewer folder."""
    cands = []
    if hasattr(sys, "_MEIPASS"):
        cands.append(os.path.join(sys._MEIPASS, name))
    cands.append(os.path.join(TOOLS_DIR, name))
    cands.append(os.path.join(_app_dir("mini ninjas model viewer"), name))
    for c in cands:
        if os.path.isfile(c):
            return c
    return cands[0]


def _studio_log(line):
    """One line in studio.log, beside the exe.

    A windowed build has nowhere to print, so an API call that misbehaves leaves no trace -- which
    is what made a file browser that never appeared indistinguishable from one that was cancelled.
    """
    try:
        import datetime
        with open(os.path.join(ism.studio_home(), "studio.log"), "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (datetime.datetime.now().strftime("%H:%M:%S"), line))
    except Exception:
        pass


def html_path():
    return _resource("mod_studio.html")


def _subjects_file():
    return os.path.join(ism.game_assets_dir(), "subjects.json")


def get_injected_html():
    """The studio page with its subjects injected ONLY when a valid game path is set AND the subjects
    have been extracted from the game (game assets/subjects.json, produced by Install). No game / not
    extracted → no subjects. Nothing subject-related ships in the html/js; the geometry comes from
    the player's own game via generate_subjects."""
    html = open(html_path(), encoding="utf-8").read()
    # Once the subjects have been extracted, always show them — the game path is only needed to
    # Install (extract), not to display what's already installed.
    if os.path.isfile(_subjects_file()):
        try:
            data = open(_subjects_file(), encoding="utf-8").read()
            data = data.replace("</", "<\\/")   # never break out of the <script> tag
            html = html.replace("<script>/*__SUBJECTS_INJECT__*/</script>",
                                "<script>window.__SUBJECTS__=" + data + ";</script>")
        except Exception:
            traceback.print_exc()
    return html


def injected_page():
    """Write the injected page to a temp file and return its path. We load from a FILE, not via
    create_window(html=...), because WebView2's NavigateToString caps at ~2MB and the injected page
    (subjects inlined) is larger — a string load just renders blank."""
    import tempfile
    path = os.path.join(tempfile.gettempdir(), "mn_mod_studio_page.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(get_injected_html())
    return path


_extract = {"running": False, "done": 0, "total": 0, "current": "", "result": None, "error": None}

# Export-all runs on its own progress record rather than sharing _extract, so a texture dump and a
# game-asset import can't overwrite each other's counters.
_exall = {"running": False, "done": 0, "total": 0, "current": "", "count": 0,
          "dir": "", "error": None, "finished": False}


# Drafts present when the studio STARTS are unsaved work from a session that never closed cleanly.
# A clean exit always saves or discards, so whatever is here is what a crash cost.
_startup_drafts = []


def _entity_library_dir():
    """Where the Level Editor's entity catalogue lives: a folder beside the studio, like the
    texture dumps. It is a cache -- deleting it only costs a rebuild."""
    return os.path.join(ism.studio_home(), "entity library")


def _exported_tex_dir():
    """Where level texture dumps go: a folder beside the studio, created on first use."""
    d = os.path.join(ism.studio_home(), "exported level textures")
    os.makedirs(d, exist_ok=True)
    return d


def _author_name(settings):
    """The name to pre-fill on a new mod: whatever was used last, else the name set in the Magic Mod
    Launcher's Settings, so the two apps credit you identically without typing it twice."""
    nm = (settings.get("author_name") or "").strip()
    if nm:
        return nm
    lp = (settings.get("mod_launcher_path") or "").strip()
    if lp:
        try:
            with open(os.path.join(lp, "config.json"), encoding="utf-8") as f:
                return (json.load(f).get("author_name") or "").strip()
        except Exception:
            pass
    return ""


def _asset_counts():
    ga = ism.game_assets_dir()

    def cnt(sub, ext):
        d = os.path.join(ga, sub)
        return len([f for f in os.listdir(d) if f.lower().endswith(ext)]) if os.path.isdir(d) else 0
    return cnt("textures", ".png"), cnt("models", ".obj")


class Api:
    # The launcher version a mod needs in order to install LEVELS: that installer arrived in 1.10,
    # so an older launcher would copy nothing and the level would silently not appear.
    LEVELS_NEED_LAUNCHER = "2.0"

    def launcher_info(self, payload=None):
        """The Mod Launcher this studio is pointed at: its folder and its VERSION.

        Read from the launcher itself rather than assumed. Its skeleton file carries the version it
        last started as (every launcher writes one, 1.9 included); failing that, the newest release
        note in its changelog names it. Returns version "" when the folder is not a launcher, so
        the page can say "not found" instead of printing a number nobody checked.
        """
        try:
            lp = (ism.load_studio_settings().get("mod_launcher_path") or "").strip()
            need = self.LEVELS_NEED_LAUNCHER
            if not lp or not os.path.isdir(lp):
                return {"ok": True, "path": lp, "version": "", "source": "none",
                        "levels_need": need}
            f = os.path.join(lp, "launcher_files.json")
            if os.path.isfile(f):
                try:
                    with open(f, encoding="utf-8") as fh:
                        v = str((json.load(fh) or {}).get("version") or "").strip()
                    if v:
                        return {"ok": True, "path": lp, "version": v,
                                "source": "launcher_files.json", "levels_need": need}
                except Exception:
                    pass
            cl = os.path.join(lp, "changelog")
            if os.path.isdir(cl):
                vers = []
                for fn in os.listdir(cl):
                    stem = os.path.splitext(fn)[0]
                    if re.fullmatch(r"\d+(\.\d+)*", stem):
                        vers.append(stem)
                if vers:
                    vers.sort(key=lambda v: [int(x) for x in v.split(".")])
                    return {"ok": True, "path": lp, "version": vers[-1],
                            "source": "changelog", "levels_need": need}
            return {"ok": True, "path": lp, "version": "", "source": "unknown",
                    "levels_need": need}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def export_levels(self, payload=None):
        """The levels this project could ship in a mod, with their size.

        A level is a built scene zip, so it has to have been BUILT -- a document on its own is not
        something the game can load. Anything only drafted is offered with built=False so the page
        can say why it is not available rather than silently leaving it out.
        """
        try:
            import level_editor as LE
            out = []
            for sc in LE.list_scenes(self._store_dir()):
                p = sc["path"]
                code = os.path.basename(os.path.dirname(p))
                sz = os.path.getsize(p) if os.path.isfile(p) else 0
                extras = [f for f in (sc["name"] + ".WAV", sc["name"] + ".WHD")
                          if os.path.isfile(os.path.join(os.path.dirname(p), f))]
                out.append({"name": sc["name"], "code": code, "built": sz > 0,
                            "mb": round(sz / 1048576.0, 1), "extras": len(extras),
                            "include": sc["name"].lower() in {n.lower()
                                                              for n in self._export_ticked()}})
            return {"ok": True, "levels": out}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _level_paths_for(self, names):
        """Turn level NAMES into the files that make them up.

        The page sends names, never paths: a page should not be able to name a file on disk for the
        exporter to read, and the studio already knows where its own levels live.
        """
        import level_editor as LE
        want = {str(n).strip().lower() for n in (names or []) if str(n).strip()}
        recs = []
        for sc in LE.list_scenes(self._store_dir()):
            if sc["name"].lower() not in want or not os.path.isfile(sc["path"]):
                continue
            d = os.path.dirname(sc["path"])
            paths = {os.path.basename(sc["path"]): sc["path"]}
            for ext in (".WAV", ".WHD"):
                p = os.path.join(d, sc["name"] + ext)
                if os.path.isfile(p):
                    paths[sc["name"] + ext] = p
            recs.append({"name": sc["name"], "code": os.path.basename(d), "paths": paths})
        return recs

    def export_mod(self, payload):
        """payload = {manifest, meshes?, textures?, console_script?, levels?} from the studio page.
        Writes a small declarative mod (intent + assets); the launcher bakes it at install.

        `levels` is a list of level NAMES to carry. Each one is copied into the mod whole and the
        launcher installs it into the game's own Locations folder, so a mod can deliver one or
        several playable levels -- which is the only way a level reaches someone else's game.
        """
        try:
            payload = dict(payload or {})
            # The page may still name levels explicitly; with nothing named, the TICK BOXES decide.
            # Letting the page be the authority is what allowed a stale panel to drop a level that
            # was plainly ticked in the editor.
            names = payload.pop("levels", None)
            if not names:
                names = self._export_names()
            manifest = dict(payload.get("manifest") or {})
            # Which launcher this was MADE with -- the one installed, not a constant in the page.
            lv = (self.launcher_info() or {}).get("version") or ""
            if lv:
                manifest["made_with_launcher"] = lv
            # ...and the minimum one it NEEDS. A level mod needs 1.10's installer; anything else
            # keeps the floor the studio declares.
            floor = str(manifest.get("min_launcher") or "").strip()
            if names:
                import app_update as _AU
                if not floor or _AU.is_newer(self.LEVELS_NEED_LAUNCHER, floor):
                    floor = self.LEVELS_NEED_LAUNCHER
            if floor:
                manifest["min_launcher"] = floor
            payload["manifest"] = manifest
            if names:
                payload["levels"] = self._level_paths_for(names)
                # Where the base level lives, so the exporter can tell that a scene's sound bank is
                # just the base's and leave it out of the mod.
                base = self._base_zip()
                if base:
                    payload.setdefault("base_audio_dir", os.path.dirname(base))
            out = save_declarative(payload)
            return {"ok": True, "path": out,
                    "levels": [r["name"] for r in (payload.get("levels") or [])]}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    # ── Settings: game path + game assets ────────────────────────────────────
    # ── level texture export ─────────────────────────────────────────────────
    def list_levels(self):
        """Every level in the game, for the Export level picker. Reads the imported copy when one
        exists (faster, and works if the game path is offline), else the game folder itself."""
        import extract_game_assets as X
        root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
        if not (root and os.path.isdir(root)):
            return {"ok": False, "error": "Set a valid game path first."}
        zips = ism._level_zips_in(root)
        if not zips:
            return {"ok": False, "error": "No level files found in the game path."}
        out = []
        for z in sorted(zips):
            base = os.path.splitext(os.path.basename(z))[0]
            folder = os.path.basename(os.path.dirname(z))
            done = os.path.isdir(os.path.join(_exported_tex_dir(), base))
            out.append({"id": base, "level": folder, "name": base.replace("_", " "),
                        "path": z, "exported": done})
        return {"ok": True, "levels": out, "dest": _exported_tex_dir()}

    # ── Level Editor ─────────────────────────────────────────────────────────
    # Switching entities off IN THE FILE via the GMS control bit 0x400 -- the engine's own
    # "deactivated" flag, so the level simply loads without them. Nothing is deleted: the GMS entity
    # table and the PRP blocks are index-paired, and removing a record desynchronises the PRP walk
    # for everything after it (one removed prop was enough to crash the load).
    def _store_dir(self):
        """Where the editor keeps its levels: with the studio, NOT in the game.

        A level being edited is not a mod yet, so it has no business sitting in the game install.
        It is staged in for a play session and taken out again when the game closes; exporting is
        what makes it permanent.
        """
        d = os.path.join(ism.studio_home(), "levels")
        os.makedirs(d, exist_ok=True)
        return d

    def _staged_file(self):
        return os.path.join(ism.studio_home(), "staged_levels.json")

    def _unstage_all(self):
        """Remove anything a previous play session left in the game install.

        Recorded in a manifest rather than inferred, so this can only ever delete files the editor
        put there itself -- never a level that legitimately lives in the game.
        """
        f = self._staged_file()
        try:
            with open(f, encoding="utf-8") as fh:
                staged = json.load(fh)
        except Exception:
            return 0
        n = 0
        for path in staged.get("files", []):
            try:
                if os.path.isfile(path):
                    os.remove(path)
                    n += 1
            except Exception:
                pass
        for d in staged.get("dirs", []):
            try:
                if os.path.isdir(d) and not os.listdir(d):
                    os.rmdir(d)
            except Exception:
                pass
        try:
            os.remove(f)
        except Exception:
            pass
        return n

    def _stage_all(self, game):
        """Put every scene into the game so any of them can be loaded, and record what was put
        there. One manifest for the lot, so leaving takes all of them out again."""
        import level_editor as LE
        import shutil
        self._unstage_all()
        files, dirs = [], []
        for sc in LE.list_scenes(self._store_dir()):
            zpath = sc["path"]
            # Rebuild the level from the base and replay the document onto it, rather than staging
            # whatever the working copy has accumulated. Editing in place accumulates: appended
            # chunks from props since deleted, draw lists edited and re-edited, materials stacked on
            # materials -- which is why a prop could place cleanly in a new scene and misbehave in
            # one that had been worked on. The document is authoritative; the level is a build.
            try:
                base = self._base_zip()
                if base:
                    root = ism.game_assets_dir() if ism.game_assets_ready() \
                        else ism.studio_game_path()
                    LE.rebuild_scene(zpath, base, self._assets_dir(),
                                     sorted(ism._level_zips_in(root)),
                                     self._scene_terrain_prim(zpath))
                else:
                    LE.apply_draft(zpath, self._scene_terrain_prim(zpath))
            except Exception:
                traceback.print_exc()
                _studio_log("stage: rebuilding %s FAILED: %s"
                            % (os.path.basename(zpath),
                               traceback.format_exc().strip().splitlines()[-1]))
            code = os.path.basename(os.path.dirname(zpath))
            stem = os.path.splitext(os.path.basename(zpath))[0]
            dest_dir = os.path.join(game, "Scenes", "Locations", code)
            if not os.path.isdir(dest_dir):
                dirs.append(dest_dir)
            os.makedirs(dest_dir, exist_ok=True)
            # Keep the exact build the game is given. A scene that crashes the load is usually
            # discarded on the way out, which left nothing to look at; this copy survives that.
            try:
                keep = os.path.join(self._store_dir(), "_last_played")
                os.makedirs(keep, exist_ok=True)
                shutil.copy2(zpath, os.path.join(keep, stem + ".zip"))
                for side in (".editor.json",):
                    if os.path.isfile(zpath + side):
                        shutil.copy2(zpath + side, os.path.join(keep, stem + ".zip" + side))
            except Exception:
                traceback.print_exc()
            for ext in (".zip", ".WAV", ".WHD"):
                src = os.path.join(os.path.dirname(zpath), stem + ext)
                if not os.path.isfile(src):
                    continue
                dst = os.path.join(dest_dir, stem + ext)
                if os.path.exists(dst):
                    try:
                        if os.path.samefile(src, dst):
                            files.append(dst)
                            continue
                    except OSError:
                        pass
                    os.remove(dst)
                try:
                    os.link(src, dst)              # same volume: instant, no extra disk
                except Exception:
                    shutil.copy2(src, dst)
                files.append(dst)

        # The movies the zones play. A VideoPlayer names a game-relative path, so the file has to
        # BE in the game's Movies folder; it is recorded here like every other staged file, so
        # closing the session takes it out again and nothing is left behind in the install.
        try:
            for zpath in [sc["path"] for sc in LE.list_scenes(self._store_dir())]:
                doc, _d = LE.working_doc(zpath, self._terrain_prim())
                for z in (doc.get("zones") or []):
                    v = z.get("video") or {}
                    src = str(v.get("bik") or v.get("file") or "")
                    if not src.lower().endswith(".bik") or not os.path.isfile(src):
                        continue
                    mv = os.path.join(game, "Movies")
                    if not os.path.isdir(mv):
                        dirs.append(mv)
                    os.makedirs(mv, exist_ok=True)
                    dst = os.path.join(mv, os.path.basename(src))
                    if os.path.abspath(dst).lower() == os.path.abspath(src).lower():
                        continue                   # already the game's own movie: leave it alone
                    if os.path.exists(dst):
                        os.remove(dst)
                    try:
                        os.link(src, dst)
                    except Exception:
                        shutil.copy2(src, dst)
                    files.append(dst)
        except Exception:
            traceback.print_exc()

        with open(self._staged_file(), "w", encoding="utf-8") as fh:
            json.dump({"files": files, "dirs": dirs}, fh, indent=1)
        return files

    def _stage_level(self, zpath, game):
        """Put a stored level into the game so it can be loaded, and record what was put there.

        Hard links, not copies: the level and its sound bank are ~78 MB, both on the same volume, so
        a link is instant and costs nothing. Falls back to copying across volumes.
        """
        import shutil
        self._unstage_all()
        code = os.path.basename(os.path.dirname(zpath))
        stem = os.path.splitext(os.path.basename(zpath))[0]
        dest_dir = os.path.join(game, "Scenes", "Locations", code)
        made_dir = not os.path.isdir(dest_dir)
        os.makedirs(dest_dir, exist_ok=True)

        files = []
        for ext in (".zip", ".WAV", ".WHD"):
            src = os.path.join(os.path.dirname(zpath), stem + ext)
            if not os.path.isfile(src):
                continue
            dst = os.path.join(dest_dir, stem + ext)
            if os.path.exists(dst):
                try:
                    if os.path.samefile(src, dst):     # already linked from a previous session
                        files.append(dst)
                        continue
                except OSError:
                    pass
                os.remove(dst)
            try:
                os.link(src, dst)
            except Exception:
                shutil.copy2(src, dst)
            files.append(dst)

        with open(self._staged_file(), "w", encoding="utf-8") as fh:
            json.dump({"files": files, "dirs": [dest_dir] if made_dir else []}, fh, indent=1)
        return dest_dir

    def _launcher_game_path(self):
        """The game the Magic Mod Launcher is pointed at -- the install that actually gets run."""
        try:
            lp = (ism.load_studio_settings().get("mod_launcher_path") or "").strip()
            if lp:
                f = os.path.join(lp, "config.json")
                if os.path.isfile(f):
                    with open(f, encoding="utf-8") as fh:
                        return json.load(fh).get("game_path") or ""
        except Exception:
            pass
        return ""

    def _locations_dir(self):
        """Where the editor's own scenes live. Just the store: test_level is NOT a scene.

        test_level is the launcher's default level -- it lives in the game, the launcher creates it,
        and the editor only ever reads it as the template a new scene is cloned from.
        """
        return [self._store_dir()]

    def _base_zip(self):
        """The template every new scene is cloned from: the launcher's test_level."""
        import level_editor as LE
        for g in (self._launcher_game_path(), ism.studio_game_path()):
            g = (g or "").strip()
            if g and ism.is_valid_game(g):
                cand = LE.scene_path(os.path.join(g, "Scenes", "Locations"))
                if os.path.isfile(cand):
                    return cand
        return None

    def _active_scene(self):
        """The scene the editor has open: the remembered one if it still exists, else the newest."""
        import level_editor as LE
        want = (ism.load_studio_settings().get("editor_scene") or "").strip()
        if want and os.path.isfile(want):
            return want, None
        scenes = LE.list_scenes(self._store_dir())
        if scenes:
            return scenes[0]["path"], None
        return None, "No scenes yet — press + New scene."

    def _scene_zip(self):
        return self._active_scene()

    def _python_for_hooks(self):
        """An interpreter that can run runtime_hooks.py. Frozen, sys.executable is Mod Studio
        itself, so fall back to whatever Python is on PATH -- pythonw first, so no console window
        flashes up behind the game."""
        import shutil
        if not getattr(sys, "frozen", False):
            cand = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
            return cand if os.path.isfile(cand) else sys.executable
        for nm in ("pythonw.exe", "python.exe"):
            p = shutil.which(nm)
            if p:
                return p
        return None

    def le_play(self, payload=None):
        """Build & Play: start the game with every scene in place and loadable.

        It no longer jumps into one level. The console's `load <name>` (Tab completes) opens any of
        them, which is what makes trying several in one session possible. 'Build' is still a no-op
        by design -- the editor writes its changes into the level as they are made, so what is on
        disk IS the build.
        """
        try:
            import subprocess
            import time
            import level_editor as LE
            game = ""
            for g in (self._launcher_game_path(), ism.studio_game_path()):
                if g and ism.is_valid_game(g):
                    game = g
                    break
            if not game:
                return {"ok": False, "error": "Set a valid game path in Settings first."}

            lp = (ism.load_studio_settings().get("mod_launcher_path") or "").strip()
            hooks = os.path.join(lp, "runtime", "runtime_hooks.py") if lp else ""
            if not os.path.isfile(hooks):
                return {"ok": False, "error": "Point Settings at the Magic Mod Launcher folder \u2014 "
                                              "Build & Play starts the game through its dev console."}
            py = self._python_for_hooks()
            if not py:
                return {"ok": False, "error": "No Python found to start the game hooks with."}

            scenes = LE.list_scenes(self._store_dir())
            if not scenes:
                return {"ok": False, "error": "No scenes to play \u2014 make one first."}
            # Close any running game FIRST. Staging replaces the files in the game folder and a
            # running game holds them open -- without this, clicking Build & Play again after an
            # edit would leave the old level in place and look like the change did nothing.
            # The launcher's "Allow a second copy" switch governs this too: with it on, a running
            # game is another player's window, not something to close. Staging still replaces the
            # level files, so the copy already running keeps the level it loaded -- start the second
            # copy first and build after, if both need the new one.
            second = False
            try:
                with open(os.path.join(lp, "config.json"), encoding="utf-8") as fh:
                    second = bool((json.load(fh).get("shader") or {}).get("allow_second_instance"))
            except Exception:
                second = False
            if not second:
                subprocess.run(["taskkill", "/F", "/IM", "ninja.exe"], capture_output=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                time.sleep(1.0)
            staged = self._stage_all(game)

            # The zones' videos, for the console to play: the engine's own in-level player does not
            # run in a custom scene, so the runtime opens the .bik itself when the player walks in.
            zone_file = ""
            try:
                zv = []
                for sc in LE.list_scenes(self._store_dir()):
                    doc, _d = LE.working_doc(sc["path"], self._terrain_prim())
                    for z in (doc.get("zones") or []):
                        v = z.get("video") or {}
                        src = str(v.get("bik") or v.get("file") or "")
                        if not src.lower().endswith(".bik"):
                            continue
                        inside = os.path.join(game, "Movies", os.path.basename(src))
                        size = z.get("size") or [600, 600, 600]
                        for p in (z.get("points") or []):
                            zv.append({"name": z.get("name") or "zone",
                                       "path": inside if os.path.isfile(inside) else src,
                                       "x": float(p[0]), "y": float(z.get("y") or 0),
                                       "z": float(p[1]),
                                       "w": float(size[0]), "h": float(size[1]),
                                       "d": float(size[2])})
                if zv:
                    zone_file = os.path.join(ism.studio_home(), "zone_videos.json")
                    with open(zone_file, "w", encoding="utf-8") as fh:
                        json.dump(zv, fh, indent=1)
            except Exception:
                traceback.print_exc()

            # A scene with no spawn will not put the player anywhere sensible. Worth saying, but not
            # worth refusing the whole session over -- the others are still playable.
            missing = []
            for sc in scenes:
                doc, _d = LE.working_doc(sc["path"], self._terrain_prim())
                if not doc.get("spawn"):
                    missing.append(sc["name"])

            # Which prims the placed props ride. Their collision data is correct in the file, but
            # it is registered where each host prop was AUTHORED -- dropping one somewhere else
            # leaves that registration behind. The console re-registers them on the main room's
            # dynamic tree at load, the same way it does the terrain, at no measurable cost.
            solid = []
            for sc in scenes:
                try:
                    doc, _d = LE.working_doc(sc["path"], self._terrain_prim())
                    for x in (doc.get("placed") or []):
                        pr = x.get("prim")
                        if isinstance(pr, int) and pr > 0:
                            solid.append(pr)
                    tr = doc.get("terrain")
                    if tr and tr.get("prim"):
                        solid.append(tr["prim"])
                    for pr in ((tr or {}).get("prims") or []):   # every band of the terrain
                        solid.append(pr)
                except Exception:
                    pass
            exe = os.path.join(game, "ninja.exe")
            # --fast-input: the game asks DirectInput for every device on the PC at startup and a
            # device that never answers is waited out, which was 40 of the 41 seconds before the
            # window appeared on the author's machine. The hook fails only the NAME lookups during that
            # scan, so every device is still found. The launcher passes this too.
            cmd = [py, hooks, "--dev-console", "--fast-input",
                   "--game-exe", exe, "--game-cwd", game]
            if second:
                cmd.append("--allow-second-instance")
            if solid:
                cmd += ["--solid-prims", ",".join(str(v) for v in sorted(set(solid)))]
            # Parked at the author's call: the overlay player works (she watched her own clip play) but
            # the engine route is what she wants, so Build & Play does not arm it. The runtime side
            # stays in place -- passing --zone-video turns it back on.
            if zone_file and ism.load_studio_settings().get("zone_video_overlay"):
                cmd += ["--zone-video", zone_file]
            subprocess.Popen(cmd, cwd=os.path.dirname(hooks),
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, close_fds=True)
            if staged:
                threading.Thread(target=self._unstage_when_closed, daemon=True).start()
            return {"ok": True, "game": game, "count": len(scenes),
                    "scenes": [sc["name"] for sc in scenes], "no_spawn": missing}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _unstage_when_closed(self):
        """Take the level back out once the game exits.

        The manifest is also cleared on the next stage and on startup, so a studio closed mid-game
        still cannot leave the level behind permanently.
        """
        import subprocess
        import time
        deadline = time.time() + 180
        seen = False
        while time.time() < deadline:
            try:
                out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq ninja.exe"],
                                     capture_output=True, text=True,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
                running = "ninja.exe" in out
            except Exception:
                return
            if running:
                seen = True
            elif seen:
                break
            time.sleep(2.0)
        while True:                                  # it is running: wait for it to finish
            try:
                out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq ninja.exe"],
                                     capture_output=True, text=True,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            except Exception:
                break
            if "ninja.exe" not in out:
                break
            time.sleep(3.0)
        self._unstage_all()

    def _ensure_scene(self):
        """Nothing. A level exists because you made one.

        This used to mint a scratch scene whenever the Level Editor opened, and -- in the same
        pass -- delete every scene that was saved and carried no draft. Both hurt: the scratch
        scene was counted as unsaved work the moment you opened the editor, and the deletion
        matched exactly what a level restored from a mod project looks like, so switching back to
        the editor threw the mod's own levels away.
        """
        return None

    def le_all_docs(self, payload=None):
        """Every scene the editor owns, as documents -- what a mod project has to carry.

        Drafts are included, so scenes with edits that were never committed still travel: the
        project file is a snapshot of the studio, not of the last Save.
        """
        try:
            import level_editor as LE
            out = []
            active, _err = self._active_scene()
            for sc in LE.list_scenes(self._store_dir()):
                try:
                    doc, _dirty = LE.working_doc(sc["path"], self._terrain_prim())
                except Exception:
                    continue
                out.append({"name": sc["name"], "code": sc.get("code"), "doc": doc,
                            "active": bool(active and os.path.normcase(active) == os.path.normcase(sc["path"]))})
            return {"ok": True, "scenes": out}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_restore_status(self, payload=None):
        """How far the level rebuild has got. Each level is a 39 MB archive rebuilt from its
        document, which takes the better part of a minute, so the page has to be able to say so."""
        return dict({"ok": True}, **getattr(self, "_restore", {"busy": False, "done": 0, "total": 0,
                                                              "name": None}))

    def le_scenes_from_docs(self, payload=None):
        """Restore every scene carried in a project file. -> what came back, and what failed."""
        try:
            scenes = (payload or {}).get("scenes") or []
            done, failed, active = [], [], None
            self._restore = {"busy": True, "done": 0, "total": len(scenes), "name": None}
            for sc in scenes:
                self._restore["name"] = sc.get("name")
                r = self.le_scene_from_doc({"scene": sc})
                self._restore["done"] = len(done) + len(failed) + 1
                if r.get("ok"):
                    done.append(r["name"])
                    if sc.get("active") or active is None:
                        active = r["path"]
                else:
                    failed.append("%s: %s" % (sc.get("name") or "?", r.get("error")))
            if active:
                st = ism.load_studio_settings()
                st["editor_scene"] = active
                ism.save_studio_settings(st)
            self._restore = {"busy": False, "done": len(done), "total": len(scenes), "name": None}
            return {"ok": True, "scenes": done, "failed": failed}
        except Exception as e:
            self._restore = {"busy": False, "done": 0, "total": 0, "name": None}
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_commit_all(self, payload=None):
        """Write every scene's pending edits into its level and stop treating any as new work.

        This is what "saving the mod" means for the level side: the project file carries every
        scene's document, so once it is written there is nothing left unsaved -- the drafts beside
        the working levels are only the editor's scratch copies.
        """
        try:
            import level_editor as LE
            done = []
            for sc in LE.list_scenes(self._store_dir()):
                drafted = os.path.exists(LE.draft_path(sc["path"]))
                if drafted:
                    LE.apply_draft(sc["path"], self._terrain_prim())
                if drafted or LE.is_new(sc["path"]):
                    LE.clear_new(sc["path"])
                    done.append(sc["name"])
            return {"ok": True, "scenes": done}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_scene_from_doc(self, payload=None):
        """Restore a scene carried inside a project file.

        The project stores the scene as a DOCUMENT -- terrain, spawn, placed props -- not as a 39 MB
        level, for the same reason the standalone scene file does: the level is derived. Restoring
        rebuilds it from the base and replays the document, which is the same path Build & Play uses.
        """
        try:
            import level_editor as LE
            sc = (payload or {}).get("scene") or {}
            name = (sc.get("name") or "").strip() or "scene1"
            doc = sc.get("doc") or {}
            base = self._base_zip()
            if not base:
                return {"ok": False, "error": "test_level is missing, so the scene cannot be built."}

            store = self._store_dir()
            hit = next((x for x in LE.list_scenes(store) if x["name"].lower() == name.lower()), None)
            if hit:
                zip_path = hit["path"]
            else:
                zip_path = LE.create_scene(store, name, base)["path"]
                LE.mark_new(zip_path)

            # EVERY document key, or opening a project quietly drops what is not listed -- this
            # is where a scene's trigger zones were being lost on the way back in.
            LE.save_draft(zip_path, {"terrain": doc.get("terrain"), "spawn": doc.get("spawn"),
                                     "placed": doc.get("placed") or [],
                                     "zones": doc.get("zones") or [],
                                     "textures": doc.get("textures") or []})
            root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
            LE.rebuild_scene(zip_path, base, self._assets_dir(),
                             sorted(ism._level_zips_in(root)), self._scene_terrain_prim(zip_path))
            LE.clear_draft(zip_path)               # the document is in the level now
            LE.clear_new(zip_path)                 # and it came from a file, so it is not new work
            st = ism.load_studio_settings()
            st["editor_scene"] = zip_path
            ism.save_studio_settings(st)
            return {"ok": True, "name": name, "path": zip_path}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def close_cancelled(self, payload=None):
        """The page chose to keep working, so a later close should ask again."""
        self._asking_close = False
        return {"ok": True}

    def close_now(self, payload=None):
        """Let the page finish a close it interrupted to ask about unsaved work."""
        try:
            self._closing_ok = True
            for w in webview.windows:
                w.destroy()
            return {"ok": True}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_discard_all(self, payload=None):
        """Throw away every scene's unsaved work: never-saved scenes go, saved ones lose the draft."""
        try:
            import level_editor as LE
            gone = []
            for sc in self._unsaved():
                r = LE.discard_scene(sc["path"])
                gone.append({"name": sc["name"], "deleted": bool(r.get("deleted"))})
            st = ism.load_studio_settings()
            if not LE.list_scenes(self._store_dir()):
                st["editor_scene"] = ""
                ism.save_studio_settings(st)
            return {"ok": True, "scenes": gone}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_ensure_scene(self, payload=None):
        """Called when the Level Editor opens, so there is always something to build in."""
        try:
            r = self._ensure_scene()
            return {"ok": True, "created": bool(r), "name": (r or {}).get("name")}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_new(self, payload=None):
        """Start over: close every scene and drop the working levels.

        Saved .mnstudio scene files are deliberately KEPT -- they are the user's documents, and
        "New" in an editor closes work rather than deleting it. What goes is the derived state: the
        39 MB working levels, their drafts, and the never-saved scenes that only existed in them.
        """
        try:
            import level_editor as LE
            store = self._store_dir()
            closed, deleted = 0, 0
            for sc in LE.list_scenes(store):
                if LE.is_new(sc["path"]):
                    deleted += 1              # never saved: it only ever existed here
                else:
                    closed += 1
                LE.delete_scene_files(sc["path"])
            self._unstage_all()
            st = ism.load_studio_settings()
            st["editor_scene"] = ""
            ism.save_studio_settings(st)
            kept = len(LE.list_scene_files(ism.mod_projects_dir()))
            return {"ok": True, "closed": closed, "discarded": deleted, "saved_files": kept,
                    "scene": None}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    # Which levels this mod ships, by scene name. Kept in settings rather than in the page so the
    # two tick boxes (Level Editor and export panel) and the exporter all read ONE answer.
    def _export_names(self):
        """The levels this mod ships: the ticked ones, unless levels are switched off entirely.

        The switch lives here rather than in the page so that the exporter, the Level Editor's tick
        boxes and the export panel cannot disagree about it.
        """
        st = ism.load_studio_settings()
        if not st.get("export_levels_on", True):
            return []
        got = st.get("export_levels")
        return [str(x) for x in got] if isinstance(got, list) else []

    def _export_ticked(self):
        """The ticked level names, ignoring the master switch -- what the tick boxes show."""
        got = ism.load_studio_settings().get("export_levels")
        return [str(x) for x in got] if isinstance(got, list) else []

    def le_export_levels_on(self, payload=None):
        """Turn "ship levels with this mod" on or off, without losing which ones are ticked."""
        try:
            on = bool((payload or {}).get("on"))
            st = ism.load_studio_settings()
            st["export_levels_on"] = on
            ism.save_studio_settings(st)
            return {"ok": True, "on": on, "levels": self._export_names()}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def le_export_flag(self, payload=None):
        """Tick or untick a scene for export. Returns the whole list, so a caller can repaint."""
        try:
            p = payload or {}
            name = str(p.get("name") or "").strip()
            if not name:
                return {"ok": False, "error": "which level?"}
            on = bool(p.get("on"))
            names = [n for n in self._export_names() if n.lower() != name.lower()]
            if on:
                names.append(name)
            st = ism.load_studio_settings()
            st["export_levels"] = sorted(names)
            ism.save_studio_settings(st)
            return {"ok": True, "levels": st["export_levels"], "name": name, "on": on}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def features(self, payload=None):
        """What this build includes, so the page can leave out what is not there.

        A release ships without the session browser while it is unfinished; the dev build has it.
        The page hides the button rather than showing one that cannot work.
        """
        return {"ok": True, "servers": bool(FEATURE_SERVERS)}

    # ---------------------------------------------------------------- multiplayer sessions
    # The Servers panel draws; everything it does lives in Tools/mp, so the same calls work from
    # here, from the Mod Launcher and from a terminal when something needs checking by hand.

    def _mp(self):
        """The Tools/mp package, imported from wherever this build keeps Tools."""
        import importlib
        # ⚠ _repo_tools() is the one walk-up that knows BOTH names (scripts/python and the old
        # Tools), so it goes first; the hand-counted "../../../../Tools" below was relative to the
        # pre-reorg depth and now lands on apps/python, so it is counted from the project root
        # instead and tries both names.
        _here = os.path.dirname(os.path.abspath(__file__))
        _root = os.path.join(_here, "..", "..", "..", "..", "..")      # -> the project root
        for base in (_repo_tools(),
                     ism.tools_dir() if hasattr(ism, "tools_dir") else None,
                     os.path.join(_root, "scripts", "python"),
                     os.path.join(_root, "Tools"),
                     os.path.join(os.path.dirname(sys.executable), "scripts", "python"),
                     os.path.join(os.path.dirname(sys.executable), "Tools")):
            if not base:
                continue
            base = os.path.abspath(base)
            if os.path.isdir(os.path.join(base, "mp")):
                parent = os.path.dirname(base)
                if parent not in sys.path:
                    sys.path.insert(0, parent)
                if base not in sys.path:
                    sys.path.insert(0, base)
                break
        return importlib.import_module("mp.manager")

    def _mp_cfg(self):
        """Where a Supabase project's url and anon key live, if one has been set up. The anon key
        is designed to be public and can only touch the lobby table, so the studio settings file is
        the right place for it."""
        return {"supabase": (ism.load_studio_settings().get("mp_supabase") or {})}

    def mp_config(self, payload=None):
        if not FEATURE_SERVERS:
            return {"ok": False, "error": "Sessions are not in this build.",
                    "servers": []}
        """Read, or write, the Supabase lobby settings. Empty values mean local servers only."""
        try:
            d = ism.load_studio_settings()
            if payload and payload.get("save"):
                d["mp_supabase"] = {"url": (payload.get("url") or "").strip(),
                                    "anon_key": (payload.get("anon_key") or "").strip()}
                ism.save_studio_settings(d)
            sb = d.get("mp_supabase") or {}
            return {"ok": True, "url": sb.get("url", ""), "anon_key": sb.get("anon_key", ""),
                    "where": "supabase" if (sb.get("url") and sb.get("anon_key")) else "local"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def mp_servers(self, payload=None):
        if not FEATURE_SERVERS:
            return {"ok": False, "error": "Sessions are not in this build.",
                    "servers": []}
        """Every server, with its player count, its level and its ping."""
        try:
            return self._mp().list_servers(self._mp_cfg())
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e), "servers": []}

    def mp_sources(self, payload=None):
        if not FEATURE_SERVERS:
            return {"ok": False, "error": "Sessions are not in this build.",
                    "servers": []}
        """What a session can be hosted on: the launcher's mods that carry levels, and the levels
        in the project open right now (which is what exists before a mod has been exported)."""
        out = {"ok": True, "mods": [], "project": []}
        try:
            lp = (ism.load_studio_settings().get("mod_launcher_path") or "").strip()
            out["launcher"] = lp
            out["mods"] = self._mp().mods_with_levels(lp)
        except Exception as e:
            out["mods_error"] = str(e)
        try:
            scenes = self.le_scenes()
            out["project"] = [{"name": sc["name"], "code": sc.get("code") or "",
                               "built": bool(sc.get("built"))}
                              for sc in (scenes.get("scenes") or [])]
        except Exception as e:
            out["project_error"] = str(e)
        # VANILLA: the levels the game ships with. Listed so the host panel can offer all three
        # sources; hosting on one is not wired up yet (a shipped level has no body placed in it).
        try:
            import level_editor as LE
            game = ""
            for g in (self._launcher_game_path(), ism.studio_game_path()):
                if g and ism.is_valid_game(g):
                    game = g
                    break
            vanilla = []
            loc = os.path.join(game or "", "Scenes", "Locations")
            if os.path.isdir(loc):
                for code in sorted(os.listdir(loc)):
                    d = os.path.join(loc, code)
                    if not re.match(r"^C\d\d$", code, re.I) or not os.path.isdir(d):
                        continue
                    for f in sorted(os.listdir(d)):
                        if f.lower().endswith(".zip"):
                            vanilla.append({"name": os.path.splitext(f)[0], "code": code})
            out["vanilla"] = vanilla
        except Exception as e:
            out["vanilla_error"] = str(e)
        return out

    def mp_toggle(self, payload=None):
        """Turn THE server on or off. -> {ok, running, port, ...}

        the author: "shouldnt a server just be on a port? then innside mod studio have a button too turn it
        on and off". So the host side is one server, not a list to curate: if one of ours is up this
        stops it, otherwise it starts one on the port given (0 = let the OS pick). Everything else --
        the level list, the player count -- is just what that server is started with.
        """
        if not FEATURE_SERVERS:
            return {"ok": False, "error": "Sessions are not in this build."}
        p = payload or {}
        try:
            mp = self._mp()
            # REPLACE, not toggle. Stopping is per server now (its own row has a Stop beside Join),
            # so this only ever starts one -- except while editing, when the server being edited is
            # stopped first and started again with the new settings.
            replace = (p.get("replace") or "").strip()
            if replace:
                try:
                    mp.delete_server(replace)
                except Exception as e:
                    _studio_log("mp_toggle: could not stop %s first: %s" % (replace, e))
            r = mp.create_server(p.get("name") or "Mini Ninjas", int(p.get("max") or 2),
                                 p.get("mod") or "", p.get("levels") or [],
                                 copies=int(p.get("copies") or 1), port=int(p.get("port") or 0),
                                 python_exe=self._python_for_hooks(), cfg=self._mp_cfg())
            if not r.get("ok"):
                return r
            sv = r.get("server") or {}
            return {"ok": True, "running": True, "port": sv.get("port"), "server": sv}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def mp_create(self, payload=None):
        if not FEATURE_SERVERS:
            return {"ok": False, "error": "Sessions are not in this build.",
                    "servers": []}
        """Start a server. `levels` is in play order -- the session opens on the first."""
        p = payload or {}
        try:
            return self._mp().create_server(
                p.get("name") or "Mini Ninjas", int(p.get("max") or 2), p.get("mod") or "",
                p.get("levels") or [], copies=int(p.get("copies") or 1),
                python_exe=self._python_for_hooks(), cfg=self._mp_cfg())
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def mp_delete(self, payload=None):
        if not FEATURE_SERVERS:
            return {"ok": False, "error": "Sessions are not in this build.",
                    "servers": []}
        try:
            return self._mp().delete_server((payload or {}).get("id") or "", self._mp_cfg())
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def mp_level(self, payload=None):
        if not FEATURE_SERVERS:
            return {"ok": False, "error": "Sessions are not in this build.",
                    "servers": []}
        p = payload or {}
        try:
            return self._mp().set_level(p.get("id") or "", p.get("level") or "", self._mp_cfg())
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def mp_open_copies(self, payload=None):
        if not FEATURE_SERVERS:
            return {"ok": False, "error": "Sessions are not in this build.",
                    "servers": []}
        """Open game copies with no server chosen -- the session is picked IN GAME.

        Same preconditions and the same level staging as mp_launch, so a custom level is in place
        before anybody tries to load it; the copies are started with --mp-browse, which arms the
        console's `servers` and `join N`.
        """
        import subprocess                     # not a module-level import in this file
        p = payload or {}
        try:
            copies = max(1, min(4, int(p.get("copies") or 2)))
            lp = (ism.load_studio_settings().get("mod_launcher_path") or "").strip()
            hooks = os.path.join(lp, "runtime", "runtime_hooks.py") if lp else ""
            if not os.path.isfile(hooks):
                return {"ok": False, "error": "the Mod Launcher's runtime_hooks.py was not found; "
                                              "set the launcher path in Settings"}
            game = self._launcher_game_path()
            exe = os.path.join(game, "ninja.exe") if game else ""
            if not exe or not os.path.isfile(exe):
                return {"ok": False, "error": "the game was not found; set the game path in Settings"}
            py = self._python_for_hooks()
            if not py:
                return {"ok": False, "error": "no Python found to run the hooks with"}
            staged = self._stage_all(game)
            cmd = [py, hooks, "--dev-console", "--fast-input",
                   "--game-exe", exe, "--game-cwd", game,
                   "--copies", str(copies), "--allow-second-instance", "--mp-browse",
                   "--mp-name", (p.get("player") or "player")]
            _studio_log("mp_open_copies: %d copy(ies), staged=%s" % (copies, bool(staged)))
            subprocess.Popen(cmd, cwd=os.path.dirname(hooks),
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            if staged:
                threading.Thread(target=self._unstage_when_closed, daemon=True).start()
            return {"ok": True, "copies": copies, "staged": bool(staged)}
        except Exception as e:
            traceback.print_exc()
            _studio_log("mp_open_copies FAILED: %s" % e)
            return {"ok": False, "error": str(e)}

    def _stage_mod_levels(self, game, mod_id):
        """Put a launcher mod's levels into the game, so a session on one just works.

        The author: "i just want mod studio too do it for me when i launch frouh it". A mod carries its
        levels as `levels/<CODE>/...` inside its zip -- the same layout the launcher installs into
        Scenes/Locations when the mod is enabled -- so hosting on a mod's level otherwise needs the
        mod enabled in the launcher first, which is a step nobody should have to remember. This is
        the same copy the launcher would make, and it leaves the mod's enabled state alone.
        -> the level names put in place.
        """
        import zipfile
        lp = (ism.load_studio_settings().get("mod_launcher_path") or "").strip()
        name = mod_id if mod_id.lower().endswith(".zip") else mod_id + ".zip"
        src = os.path.join(lp, "mods", name)
        if not os.path.isfile(src):
            _studio_log("mp_launch: mod %r not found at %s" % (mod_id, src))
            return []
        out, dest_root = [], os.path.join(game, "Scenes", "Locations")
        with zipfile.ZipFile(src) as z:
            for n in z.namelist():
                parts = n.replace("\\", "/").split("/")
                if n.endswith("/") or len(parts) < 3 or parts[0].lower() != "levels":
                    continue
                d = os.path.join(dest_root, parts[1])
                os.makedirs(d, exist_ok=True)
                with z.open(n) as fh, open(os.path.join(d, os.path.basename(n)), "wb") as w:
                    w.write(fh.read())
                if n.lower().endswith(".zip"):
                    out.append(os.path.splitext(os.path.basename(n))[0])
        if out:
            _studio_log("mp_launch: staged %d level(s) from mod %s: %s"
                        % (len(out), mod_id, ", ".join(out)))
        return out

    def mp_launch(self, payload=None):
        if not FEATURE_SERVERS:
            return {"ok": False, "error": "Sessions are not in this build.",
                    "servers": []}
        """Start game copies that join a server -- how a session is tested on one PC.

        It reuses the two-windows work: one hook worker spawns every copy (`--copies N`), because
        two workers kill each other's game, and that worker is what keeps an unfocused copy
        playing. Each copy joins the session by itself via --mp.
        """
        import subprocess                     # not a module-level import in this file
        p = payload or {}
        try:
            host, port = (p.get("host") or "127.0.0.1"), int(p.get("port") or 0)
            copies = max(1, min(4, int(p.get("copies") or 2)))
            lp = (ism.load_studio_settings().get("mod_launcher_path") or "").strip()
            hooks = os.path.join(lp, "runtime", "runtime_hooks.py") if lp else ""
            if not os.path.isfile(hooks):
                return {"ok": False, "error": "the Mod Launcher's runtime_hooks.py was not found; "
                                              "set the launcher path in Settings"}
            game = self._launcher_game_path()
            exe = os.path.join(game, "ninja.exe") if game else ""
            if not exe or not os.path.isfile(exe):
                return {"ok": False, "error": "the game was not found; set the game path in Settings"}
            py = self._python_for_hooks()
            if not py:
                return {"ok": False, "error": "no Python found to run the hooks with"}
            # The session's level has to BE in the game before a copy can load it. A custom scene
            # only exists there once it is staged into Scenes/Locations -- the same step Build &
            # Play makes. Without it the copies join the session, fail to load the level and sit in
            # the menu, which looks exactly like not having joined at all.
            staged = self._stage_all(game)
            # a MOD's level goes in too, so hosting on one needs no trip to the launcher first
            mod_id = (p.get("mod") or "").strip()
            if mod_id:
                try:
                    self._stage_mod_levels(game, mod_id)
                except Exception as e:
                    _studio_log("mp_launch: could not stage the mod's levels: %s" % e)
            cmd = [py, hooks, "--dev-console", "--fast-input",
                   "--game-exe", exe, "--game-cwd", game,
                   "--copies", str(copies), "--allow-second-instance",
                   "--mp", "%s:%d" % (host, port),
                   "--mp-name", (p.get("player") or "player")]
            _studio_log("mp_launch: %d copy(ies) -> %s:%d, staged=%s"
                        % (copies, host, port, bool(staged)))
            subprocess.Popen(cmd, cwd=os.path.dirname(hooks),
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            if staged:
                threading.Thread(target=self._unstage_when_closed, daemon=True).start()
            return {"ok": True, "copies": copies, "host": host, "port": port,
                    "staged": bool(staged)}
        except Exception as e:
            traceback.print_exc()
            _studio_log("mp_launch FAILED: %s" % e)
            return {"ok": False, "error": str(e)}

    def le_scenes(self):
        """Every scene the editor owns, plus which one is open. test_level is not among them."""
        try:
            import level_editor as LE
            saved = {sf["name"].lower(): sf for sf in LE.list_scene_files(ism.mod_projects_dir())}
            pending = {sc["name"].lower() for sc in self._unsaved()}
            out = []
            for sc in LE.list_scenes(self._store_dir()):
                row = {k: sc[k] for k in ("name", "code", "path", "mb", "edited")}
                row["new"] = LE.is_new(sc["path"])          # created but never saved
                row["drafted"] = os.path.exists(LE.draft_path(sc["path"]))
                # "unsaved" means work that would be lost, not just a scratch file lying beside it
                row["unsaved"] = sc["name"].lower() in pending
                # whether this level goes into the mod when it is exported
                row["include"] = sc["name"].lower() in {n.lower() for n in self._export_ticked()}
                # a level has to have been BUILT to ship: the mod carries the scene itself
                row["built"] = os.path.getsize(sc["path"]) > 0 if os.path.isfile(sc["path"]) else False
                sf = saved.pop(sc["name"].lower(), None)
                row["file"] = sf["path"] if sf else None
                out.append(row)
            # Saved scenes with no working copy are NOT listed: they are documents, reached with
            # Open, and listing them made "New" look as if it had left everything behind.
            active, _ = self._active_scene()
            return {"ok": True, "scenes": out, "active": active,
                    # whether levels travel with the mod at all -- the panel's single switch
                    "levels_on": bool(ism.load_studio_settings().get("export_levels_on", True)),
                    "base": bool(self._base_zip()),
                    "next": LE.next_scene_name(self._store_dir())}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_scene_new(self, payload=None):
        """Mint a new scene, cloned from the launcher's test_level.

        Every scene starts from that base rather than from whatever is open: it is the emptied level
        that carries the test terrain and a working player start, so a new scene is ready to build
        in. Its sidecar comes across too, which is what keeps the player-start index valid.
        """
        try:
            import level_editor as LE
            import shutil
            name = ((payload or {}).get("name") or "").strip()
            if not name:
                name = LE.next_scene_name(self._store_dir())      # scene1, scene2, ...
            base = self._base_zip()
            if not base:
                return {"ok": False, "needs_base": True,
                        "error": "test_level is missing from the game. The Magic Mod Launcher "
                                 "creates it, and the editor clones it for every new scene."}
            r = LE.create_scene(self._store_dir(), name, base)
            LE.mark_new(r["path"])              # exists on disk, but never saved
            src_doc = LE.sidecar_path(base)
            if os.path.isfile(src_doc):
                shutil.copy2(src_doc, LE.sidecar_path(r["path"]))
            st = ism.load_studio_settings()
            st["editor_scene"] = r["path"]
            ism.save_studio_settings(st)
            return dict({"ok": True, "from": os.path.splitext(os.path.basename(base))[0]}, **r)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_scene_rename(self, payload=None):
        """Rename a scene. The folder code is an internal id and does not move."""
        try:
            import level_editor as LE
            p = payload or {}
            path = (p.get("path") or "").strip()
            if not os.path.isfile(path):
                return {"ok": False, "error": "That scene is gone."}
            old_name = os.path.splitext(os.path.basename(path))[0]
            r = LE.rename_scene(path, p.get("name") or "")
            old_file = LE.scene_file_path(ism.mod_projects_dir(), old_name)
            if os.path.isfile(old_file):
                doc = LE.read_doc(r["path"], self._terrain_prim())
                LE.write_scene_file(LE.scene_file_path(ism.mod_projects_dir(), r["name"]),
                                    r["name"], doc, code=r.get("code"))
                os.remove(old_file)
            st = ism.load_studio_settings()
            if (st.get("editor_scene") or "").lower() == path.lower():
                st["editor_scene"] = r["path"]
                ism.save_studio_settings(st)
            return dict({"ok": True}, **r)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_scene_file_open(self, payload=None):
        """Open a saved scene, rebuilding its working level from the base if it is not there."""
        try:
            import level_editor as LE
            path = ((payload or {}).get("file") or "").strip()
            if not os.path.isfile(path):
                return {"ok": False, "error": "That scene file is gone."}
            r = LE.open_scene_file(path, self._store_dir(), self._base_zip(), self._terrain_prim())
            st = ism.load_studio_settings()
            st["editor_scene"] = r["path"]
            ism.save_studio_settings(st)
            return dict({"ok": True}, **r)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_scene_open(self, payload=None):
        """Switch the editor to one of the levels it owns."""
        try:
            path = ((payload or {}).get("path") or "").strip()
            if not os.path.isfile(path):
                return {"ok": False, "error": "That level is gone."}
            st = ism.load_studio_settings()
            st["editor_scene"] = path
            ism.save_studio_settings(st)
            return {"ok": True, "path": path}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _scene_terrain_prim(self, zpath):
        """The terrain prim THIS scene recorded, which is the only one that means anything for it.

        `_terrain_prim()` reads the LAUNCHER's `platform_prim` -- the console's test platform -- and
        handing that to a rebuild made it discover no terrain at all and skip the terrain, the
        navmesh and the bounds without a word. Every scene carries its own in its document.
        """
        try:
            import level_editor as LE
            tr = (LE.load_doc(zpath) or {}).get("terrain") or {}
            if tr.get("prim"):
                return tr["prim"]
        except Exception:
            pass
        return self._terrain_prim()

    def _terrain_prim(self):
        """Which prim the scene's terrain uses, as recorded when it was baked. Falls back to the
        highest prim placed in the scene, which is what a fresh bake always produces."""
        try:
            lp = (ism.load_studio_settings().get("mod_launcher_path") or "").strip()
            if lp:
                f = os.path.join(lp, "globalUserSaveFile")
                if os.path.isfile(f):
                    with open(f, encoding="utf-8") as fh:
                        return json.load(fh).get("platform_prim")
        except Exception:
            pass
        return None

    def le_scene(self, payload=None):
        """The scene as the editor currently has it -- draft included -- and whether it is unsaved."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            doc, dirty = LE.working_doc(z, self._terrain_prim())
            terrain = doc.get("terrain")
            # The viewer draws the size the DOCUMENT says, so a pending resize shows immediately
            # instead of only after saving.
            size = None
            if terrain:
                w = float(terrain.get("w") or 0)
                h = float(terrain.get("h") or 0)
                d = float(terrain.get("d") or 0)
                size = ({"min": [-w / 2, 0, -d / 2], "max": [w / 2, h, d / 2]}
                        if w and d else LE.terrain_size(z, terrain["prim"]))
            return {"ok": True, "path": z,
                    "file": self._scene_file_for(z),
                    "new": LE.is_new(z),
                    "name": os.path.splitext(os.path.basename(z))[0],
                    "code": os.path.basename(os.path.dirname(z)),
                    "dirty": dirty,
                    "terrain": terrain, "size": size, "spawn": doc.get("spawn"),
                    "placed": doc.get("placed") or [],
                    "zones": doc.get("zones") or [],
                    "textures": [{"name": t.get("name")} for t in (doc.get("textures") or [])]}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _scene_file_for(self, zip_path):
        """Where this scene was last saved, if it has been. Kept in settings, keyed by scene name,
        so Save writes back to the file you chose instead of guessing a location every time."""
        name = os.path.splitext(os.path.basename(zip_path))[0]
        known = (ism.load_studio_settings().get("scene_files") or {}).get(name.lower())
        return known if known and os.path.isdir(os.path.dirname(known)) else None

    def _remember_scene_file(self, zip_path, path):
        name = os.path.splitext(os.path.basename(zip_path))[0]
        st = ism.load_studio_settings()
        files = dict(st.get("scene_files") or {})
        files[name.lower()] = path
        st["scene_files"] = files
        ism.save_studio_settings(st)

    def _ask_scene_file(self, zip_path):
        """The Save-As dialog: name it and choose where it goes, exactly like a mod project."""
        name = os.path.splitext(os.path.basename(zip_path))[0]
        win = webview.windows[0]
        path = win.create_file_dialog(webview.SAVE_DIALOG,
                                      directory=ism.mod_projects_dir(),
                                      save_filename=name + ".mnstudio",
                                      file_types=("Mod Studio project (*.mnstudio)",
                                                  "All files (*.*)"))
        if not path:
            return None
        if isinstance(path, (list, tuple)):
            path = path[0]
        if not path.lower().endswith(".mnstudio"):
            path += ".mnstudio"
        return path

    def _save_scene_to_file(self, zip_path, path=None, ask=True):
        """Commit a scene AND write its .mnstudio project.

        Both the Save button and the close prompt go through here. They used to be separate, and the
        close path only committed the draft -- so answering "save" on the way out produced no file,
        which is the bug that hid behind having two code paths.
        """
        import level_editor as LE
        if path is None:
            path = self._scene_file_for(zip_path)
        if path is None and ask:
            path = self._ask_scene_file(zip_path)
            if path is None:
                return {"cancelled": True}
        if path is None:                       # no dialog available: fall back to the mods folder
            path = LE.scene_file_path(ism.mod_projects_dir(),
                                      os.path.splitext(os.path.basename(zip_path))[0])

        r = LE.save_scene(zip_path, self._terrain_prim())
        doc = LE.read_doc(zip_path, self._terrain_prim())
        name = os.path.splitext(os.path.basename(zip_path))[0]
        r["file"] = LE.write_scene_file(path, name, doc,
                                        code=os.path.basename(os.path.dirname(zip_path)))
        r["name"] = name
        self._remember_scene_file(zip_path, r["file"])
        return r

    def le_save(self, payload=None):
        """Write the draft into the level file."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            r = self._save_scene_to_file(z, ask=True)
            if r.get("cancelled"):
                return {"ok": False, "cancelled": True, "error": "Save cancelled"}
            return dict({"ok": True}, **r)
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_save_as(self, payload=None):
        """Save this scene to a new file of your choosing."""
        try:
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            path = self._ask_scene_file(z)
            if path is None:
                return {"ok": False, "cancelled": True, "error": "Save cancelled"}
            return dict({"ok": True}, **self._save_scene_to_file(z, path=path))
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_discard(self, payload=None):
        """Throw the draft away and go back to the last saved state."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            r = LE.discard_scene(z)
            if r.get("deleted"):
                st = ism.load_studio_settings()
                if (st.get("editor_scene") or "").lower() == z.lower():
                    st["editor_scene"] = ""
                    ism.save_studio_settings(st)
            return dict({"ok": True}, **r)
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _base_doc(self):
        """The document a brand-new scene starts with, to tell an untouched one from real work."""
        import level_editor as LE
        base = self._base_zip()
        if not base:
            return None
        try:
            return LE.read_doc(base, self._terrain_prim())
        except Exception:
            return None

    def _unsaved(self):
        import level_editor as LE
        return LE.unsaved_scenes(self._store_dir(), self._terrain_prim(), self._base_doc())

    def le_unsaved(self, payload=None):
        """Which scenes carry unsaved work. Used on the way out and on the way back in."""
        try:
            return {"ok": True, "scenes": [sc["name"] for sc in self._unsaved()]}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_recovered(self, payload=None):
        """Drafts found at STARTUP -- i.e. work the last session never saved, because it crashed or
        was killed. A clean exit saves or discards, so anything here is genuinely lost progress."""
        return {"ok": True, "scenes": list(_startup_drafts)}

    def le_recover(self, payload=None):
        """Keep the recovered drafts (default) or throw them away."""
        try:
            import level_editor as LE
            keep = bool((payload or {}).get("keep"))
            names = list(_startup_drafts)
            if not keep:
                for sc in LE.list_scenes(self._store_dir()):
                    if sc["name"] in names:
                        LE.discard_scene(sc["path"])
            _startup_drafts.clear()
            return {"ok": True, "kept": keep, "scenes": names}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_scene_delete(self, payload=None):
        """Delete a scene and everything that belongs to it. Only ever inside the editor's store."""
        try:
            import level_editor as LE
            path = ((payload or {}).get("path") or "").strip()
            store = os.path.abspath(self._store_dir())
            if not os.path.isfile(path):
                return {"ok": False, "error": "That scene is gone."}
            if os.path.commonpath([os.path.abspath(path), store]) != store:
                return {"ok": False, "error": "That is not one of the editor's scenes."}
            d = os.path.dirname(path)
            stem = os.path.splitext(os.path.basename(path))[0]
            removed = 0
            for f in list(os.listdir(d)):
                if f == stem + ".zip" or f.startswith(stem + ".zip.") or \
                        f in (stem + ".WAV", stem + ".WHD"):
                    try:
                        os.remove(os.path.join(d, f))
                        removed += 1
                    except Exception:
                        pass
            try:
                if not os.listdir(d):
                    os.rmdir(d)
            except Exception:
                pass
            f = LE.scene_file_path(ism.mod_projects_dir(), stem)
            if os.path.isfile(f):
                os.remove(f)
                removed += 1
            st = ism.load_studio_settings()
            if (st.get("editor_scene") or "").lower() == path.lower():
                st["editor_scene"] = ""
                ism.save_studio_settings(st)
            return {"ok": True, "removed": removed, "name": stem}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_unsaved_state(self, payload=None):
        """Is the open scene actually different from what is saved? Cheap, and the truth.

        The editor marks itself unsaved optimistically when it writes something, which is right for
        responsiveness and wrong when the write turned out to change nothing. This lets the page
        confirm the mark instead of leaving a label that cannot be cleared.
        """
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            _doc, dirty = LE.working_doc(z, self._terrain_prim())
            return {"ok": True, "dirty": bool(dirty), "new": LE.is_new(z)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def le_delete(self, payload=None):
        """Remove one or MORE things from the scene (in the draft -- Save writes it).

        `what` is a single id; `ids` is a list. Several ids are removed in ONE read-modify-write,
        which is the whole point: the page used to call this once per selected item through
        Promise.all, and because each call read the document, dropped its own id and wrote the
        document back, twenty concurrent deletions left nineteen of them undone. One item at a time
        hid the bug completely.
        """
        try:
            import level_editor as LE
            p = payload or {}
            what = (p.get("what") or "").strip()
            ids = [str(x).strip() for x in (p.get("ids") or []) if str(x).strip()]
            if what and what not in ids:
                ids.append(what)
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            placed_ids = [i for i in ids if i and i[0] in "pneb" and i[1:].isdigit()]
            if placed_ids:
                import asset_library as AL
                doc, _dd = LE.working_doc(z, self._terrain_prim())
                placed = list(doc.get("placed") or [])
                by_id = {x.get("id"): x for x in placed}
                hits = [by_id[i] for i in placed_ids if i in by_id]
                missing = [i for i in placed_ids if i not in by_id]
                if not hits:
                    return {"ok": False, "error": "Nothing in this scene matched that selection.",
                            "missing": missing}
                t = doc.get("terrain")
                # Props already written into the level have their draw passes taken back out of it
                # one at a time; that part is file surgery and has to stay sequential.
                if t:
                    for hit in hits:
                        if hit.get("desc"):
                            try:
                                AL.unplace_asset(z, t["prim"], hit["desc"], hit.get("descs"))
                            except Exception as e:
                                traceback.print_exc()
                                return {"ok": False,
                                        "error": "could not unplace %s: %s"
                                                 % (hit.get("name") or hit.get("id"), e)}
                gone = {h.get("id") for h in hits}
                LE.edit_draft(z, self._terrain_prim(),
                              placed=[x for x in placed if x.get("id") not in gone])
                return {"ok": True, "removed": sorted(gone), "count": len(gone),
                        "missing": missing}
            if len(ids) == 1:
                what = ids[0]
            if what not in ("terrain", "spawn"):
                return {"ok": False, "error": "Nothing selected to delete."}
            LE.edit_draft(z, self._terrain_prim(), **{what: None})
            return {"ok": True}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_move(self, payload=None):
        """Set a scene object's world position and/or facing, in the draft."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            p = payload or {}
            which = p.get("id") or "spawn"
            doc, _d = LE.working_doc(z, self._terrain_prim())
            if which == "terrain":
                tr = dict(doc.get("terrain") or {})
                if not tr:
                    return {"ok": False, "error": "This scene has no terrain."}
                if p.get("pos") is not None:
                    tr["pos"] = [round(float(v), 2) for v in p["pos"]]
                LE.edit_draft(z, self._terrain_prim(), terrain=tr)
                return {"ok": True, "terrain": tr}
            if which != "spawn":
                return {"ok": False, "error": "That object cannot be moved yet."}
            sp = dict(doc.get("spawn") or {"idx": LE.SPAWN_IDX, "pos": [0, 0, 0], "yaw": 0})
            if p.get("pos") is not None:
                sp["pos"] = [round(float(v), 2) for v in p["pos"]]
            if p.get("yaw") is not None:
                sp["yaw"] = round(float(p["yaw"]), 1)
            LE.edit_draft(z, self._terrain_prim(), spawn=sp)
            return {"ok": True, "spawn": sp}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_resize_terrain(self, payload=None):
        """Set the terrain's footprint (and optionally its thickness), in the draft."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            tr = dict(doc.get("terrain") or {})
            if not tr:
                return {"ok": False, "error": "This scene has no terrain."}
            p = payload or {}
            for k in ("w", "h", "d"):
                if p.get(k) is not None:
                    v = float(p[k])
                    if v <= 0 or v > 200000:
                        return {"ok": False, "error": "That size is out of range."}
            if p.get("h") is not None:
                tr["h"] = round(float(p["h"]), 1)
            # The footprint change re-grids the shape and the paint so they stay put in the world;
            # the new ground round the edge comes in flat and bare instead of a stretched copy.
            tr = LE.resize_terrain_doc(tr,
                                       None if p.get("w") is None else float(p["w"]),
                                       None if p.get("d") is None else float(p["d"]))
            LE.edit_draft(z, self._terrain_prim(), terrain=tr)
            return {"ok": True, "terrain": tr}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_drop_spawn(self, payload=None):
        """Place the player spawn. A level has exactly one, so a second drop is refused."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            if doc.get("spawn") and not (payload or {}).get("move"):
                return {"ok": False, "already": True, "error": "Already a spawn point in this scene."}
            terrain = doc.get("terrain")
            pos = (payload or {}).get("pos")
            if not pos:
                if not terrain:
                    return {"ok": False, "error": "Nothing to stand on \u2014 the terrain is gone."}
                pos = LE.spawn_on_terrain(terrain, LE.terrain_size(z, terrain["prim"]))
            sp = {"idx": LE.SPAWN_IDX, "pos": [round(float(v), 2) for v in pos], "yaw": 0}
            LE.edit_draft(z, self._terrain_prim(), spawn=sp)
            return {"ok": True, "spawn": sp}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _assets_dir(self):
        """Where imported game assets live.

        `studio_home()` resolves to the exe's folder when frozen and to a nested path when run from
        source, so the same 'game assets' folder is not reachable both ways by one route. Prefer
        whichever candidate actually holds a library; fall back to the canonical one so a first
        import still has somewhere to go.
        """
        cands = [ism.game_assets_dir(),
                 os.path.join(os.path.dirname(TOOLS_DIR), "game assets"),
                 os.path.join(TOOLS_DIR, "game assets")]
        for c in cands:
            if os.path.isfile(os.path.join(c, "entities", "index.json")):
                return c
        return cands[0]

    # -- the entity catalogue: every prop in the game, with a picture, filterable by level ---------
    # Built by entity_catalogue.py into <studio home>/entity catalogue. The palette browses it and
    # imports a prop into the asset library the moment it is dropped, so nothing is copied for props
    # that are only looked at.
    def _catalogue_dir(self):
        return os.path.join(ism.studio_home(), "entity catalogue")

    def _catalogue(self):
        import json as _json
        f = os.path.join(self._catalogue_dir(), "catalogue.json")
        if not os.path.isfile(f):
            return None
        st = os.path.getmtime(f)
        if getattr(self, "_cat_cache", None) and self._cat_cache[0] == st:
            return self._cat_cache[1]
        with open(f, encoding="utf-8") as fh:
            d = _json.load(fh)
        for e in d.get("entries", []):
            e["_q"] = (" ".join([e.get("name") or ""] + (e.get("names") or []) +
                                (e.get("materials") or []))).lower()
        self._cat_cache = (st, d)
        return d

    def le_catalogue(self, payload=None):
        """A page of the catalogue: {q, level, offset, limit, solid}."""
        try:
            p = payload or {}
            d = self._catalogue()
            if d is None:
                return {"ok": True, "has": False, "building": bool(getattr(self, "_cat_thread", None)
                                                                     and self._cat_thread.is_alive()),
                        "progress": getattr(self, "_cat_progress", "")}
            q = (p.get("q") or "").strip().lower()
            level = (p.get("level") or "").strip()
            rows = d["entries"]
            if level:
                rows = [e for e in rows if level in e.get("levels", {})]
            if p.get("solid"):
                rows = [e for e in rows if e.get("solid")]
            if q:
                if q.isdigit():
                    n = int(q)
                    rows = [e for e in rows if q in e["_q"] or
                            any(n in v for v in e.get("levels", {}).values())]
                else:
                    rows = [e for e in rows if all(t in e["_q"] for t in q.split())]
            off = max(0, int(p.get("offset") or 0))
            lim = max(1, min(200, int(p.get("limit") or 60)))
            page = [{"id": e["id"], "name": e["name"], "size": e["size"], "tris": e["tris"],
                     "solid": e.get("solid"), "levels": e.get("levels", {}),
                     "thumb": bool(e.get("thumb"))} for e in rows[off:off + lim]]
            return {"ok": True, "has": True, "total": len(rows), "all": len(d["entries"]),
                    "levels": d.get("levels", []), "rows": page, "offset": off}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_catalogue_thumb(self, payload=None):
        try:
            import base64
            cid = re.sub(r"[^0-9a-f]", "", (payload or {}).get("id") or "")
            f = os.path.join(self._catalogue_dir(), "thumbs", cid + ".png")
            if not cid or not os.path.isfile(f):
                return {"ok": False}
            with open(f, "rb") as fh:
                return {"ok": True, "uri": "data:image/png;base64," + base64.b64encode(fh.read()).decode("ascii")}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def _cat_names(self):
        """{lower name: catalogue id} for every name the catalogue knows, aliases included."""
        d = self._catalogue()
        if d is None:
            return {}
        st = os.path.getmtime(os.path.join(self._catalogue_dir(), "catalogue.json"))
        if getattr(self, "_cat_names_cache", None) and self._cat_names_cache[0] == st:
            return self._cat_names_cache[1]
        by = {}
        for e in d.get("entries", []):
            if not e.get("thumb"):
                continue
            for n in [e.get("name")] + (e.get("names") or []):
                k = str(n or "").strip().lower()
                if k:
                    by.setdefault(k, e["id"])
        self._cat_names_cache = (st, by)
        return by

    def _small_thumb(self, cid, path, side=144):
        """A catalogue thumb cut down to palette size, as a data URI, remembered once made.

        The stored thumbs are 256px PNGs of 12-76 KB -- 60 KB of base64 apiece, which made a palette
        of eighty rows several megabytes of chatter. 144px is what the rows cap at on screen, and
        costs about 13 KB, so the whole palette can still be loaded as it is drawn.
        """
        import base64
        cache = getattr(self, "_thumb_small", None)
        if cache is None:
            cache = self._thumb_small = {}
        if cid in cache:
            return cache[cid]
        try:
            from PIL import Image
            import io as _io
            im = Image.open(path)
            im = im.convert("RGBA")
            im.thumbnail((side, side), Image.LANCZOS)
            buf = _io.BytesIO()
            im.save(buf, "PNG", optimize=True)
            data = buf.getvalue()
        except Exception:
            with open(path, "rb") as fh:          # Pillow missing or a thumb it cannot read
                data = fh.read()
        uri = "data:image/png;base64," + base64.b64encode(data).decode("ascii")
        cache[cid] = uri
        return uri

    def le_thumb(self, payload=None):
        """The catalogue's rendered picture of a model, found by NAME.

        The palette's rows name their props, and the catalogue has already rendered every prop in
        every level -- so matching the two puts a picture of the actual model in the palette where
        a glyph used to be. 74 of the 78 library assets match one. A name arrives in a few shapes:
        one name, or several comma-separated ones for a prop that is placed under more than one, so
        each part is tried in turn. No match is a normal answer -- an emitter or a sound zone has no
        model to draw -- and the row keeps its glyph.
        """
        try:
            import base64
            p = payload or {}
            name = str(p.get("name") or "").strip()
            # BY ID FIRST. An asset is content-addressed and the catalogue is keyed the same way, so
            # an id names exactly one model -- which matters because the level files give different
            # props the same name (two tents are both Tent_Whole, eight stems are FruitTree_Stem).
            cid0 = re.sub(r"[^0-9a-f]", "", str(p.get("id") or ""))
            if cid0:
                f0 = os.path.join(self._catalogue_dir(), "thumbs", cid0 + ".png")
                if os.path.isfile(f0):
                    return {"ok": True, "id": cid0, "uri": self._small_thumb(cid0, f0)}
            if not name:
                return {"ok": True, "uri": None}
            by = self._cat_names()
            cid = None
            for part in [name] + [p.strip() for p in name.split(",")]:
                cid = by.get(part.lower())
                if cid:
                    break
            if not cid:
                return {"ok": True, "uri": None}
            f = os.path.join(self._catalogue_dir(), "thumbs", cid + ".png")
            if not os.path.isfile(f):
                return {"ok": True, "uri": None}
            return {"ok": True, "id": cid, "uri": self._small_thumb(cid, f)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_catalogue_build(self, payload=None):
        """Build (or rebuild) the catalogue in the background: ~15 minutes for 22 levels."""
        try:
            import threading
            if getattr(self, "_cat_thread", None) and self._cat_thread.is_alive():
                return {"ok": True, "building": True}
            out_dir = self._catalogue_dir()

            def run():
                import builtins
                import entity_catalogue as EC
                self._cat_progress = "starting"
                real_print = builtins.print

                def prog(*a, **k):
                    msg = " ".join(str(x) for x in a)
                    if msg.startswith("=="):
                        self._cat_progress = msg[3:].strip()
                    real_print(*a, **k)
                EC.print = prog
                try:
                    EC.main(out_dir)
                    self._cat_progress = "done"
                except Exception as e:
                    self._cat_progress = "failed: %s" % e
            self._cat_thread = threading.Thread(target=run, daemon=True)
            self._cat_thread.start()
            return {"ok": True, "building": True}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_place_catalogue(self, payload=None):
        """Drop a catalogue prop: import it into the library if it is not there, then place it."""
        try:
            import asset_library as AL
            p = payload or {}
            cid = (p.get("id") or "").strip()
            d = self._catalogue()
            e = next((x for x in (d or {}).get("entries", []) if x["id"] == cid), None)
            if e is None:
                return {"ok": False, "error": "That prop is not in the catalogue."}
            f = os.path.join(self._assets_dir(), "entities", cid, "asset.json")
            if not os.path.isfile(f):
                root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
                zips = sorted(ism._level_zips_in(root))
                stems = {os.path.splitext(os.path.basename(z))[0]: z for z in zips}
                src = None
                for stem, prims in e.get("levels", {}).items():
                    if stem in stems:
                        src = (stems[stem], prims[0])
                        break
                if src is None:
                    return {"ok": False, "error": "None of the levels that ship this prop are installed."}
                found = [{"level": stem, "prim": pr} for stem, prims in e["levels"].items() for pr in prims]
                AL.import_prop(self._assets_dir(), zips, src[0], int(src[1]), e["name"], found_in=found)
            return self.le_place_asset({"asset": cid, "pos": p.get("pos")})
        except Exception as ex:
            traceback.print_exc()
            return {"ok": False, "error": str(ex)}

    def le_assets(self, payload=None):
        """The imported asset library."""
        try:
            import asset_library as AL
            return {"ok": True, "assets": AL.list_assets(self._assets_dir()),
                    "dir": os.path.join(self._assets_dir(), "entities")}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_asset_import(self, payload=None):
        """Import one prop from a level into the library.

        Identified by geometry, not by PrimId: the same prop has a different PrimId in every level,
        so re-importing it from anywhere lands on the same entry instead of making a duplicate.
        """
        try:
            import asset_library as AL
            p = payload or {}
            name = (p.get("name") or "").strip()
            prim = int(p.get("prim"))
            want = (p.get("level") or "").strip().lower()
            root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
            zips = sorted(ism._level_zips_in(root))
            if not zips:
                return {"ok": False, "error": "No level files found."}
            src = next((z for z in zips if want in os.path.basename(z).lower()), None) if want                 else None
            if src is None:
                return {"ok": False, "error": "Say which level to take it from."}
            rec = AL.import_prop(self._assets_dir(), zips, src, prim, name or ("prim %d" % prim))
            return {"ok": True, "asset": {k: rec[k] for k in
                                          ("id", "name", "size", "verts", "tris", "solid")},
                    "levels": len(rec["found_in"]),
                    "found_in": rec["found_in"]}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _enemy_basis(self):
        """The facing an enemy draws with at yaw 0: its group's matrix times its actor's own.

        The group's parents (the squad, the root) both carry the fixed basis swap and cancel, as
        every ancestor chain in these files does; what is left is the group's yaw matrix and the
        actor's swap, and their product is a proper rotation.
        """
        import asset_library as AL
        swap = [0.0, 0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 0.0]
        return AL.mat_mul(AL.yaw_matrix(0), swap)

    def _enemy_mesh(self, kind):
        """An enemy's bind-pose pieces from the scene's own .prm, textured, for the viewport."""
        try:
            import base64
            import struct
            import level_editor as LE
            import asset_library as AL
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            spec = LE.ENEMY_KINDS.get(kind)
            if not spec:
                return {"ok": False, "error": "Unknown enemy."}
            parts = LE.enemy_mesh_parts(z, kind)
            _prm, _mat, tex = AL._level_blobs(z)
            pngs = {}
            groups = []
            for p in parts:
                verts = [list(v) for v in AL.positions(p)]
                tris = [list(t) for t in AL.triangles(p)]
                # a skinned vertex (stride 52) keeps its UVs at +0x24, after the bone data. Its V
                # already runs the way the viewer's character meshes expect (Hiro draws with it
                # untouched), while the prop path flips V once for everything it is handed -- so
                # it is flipped here first, and the two cancel.
                uvo = 0x24 if p["stride"] == 52 else 20
                uvs = [list(struct.unpack_from("<2f", p["verts"], i * p["stride"] + uvo))
                       for i in range(p["vcount"])] if p["stride"] >= uvo + 8 else []
                if p["stride"] == 52:
                    uvs = [[u, 1.0 - v] for u, v in uvs]
                g = {"verts": verts, "tris": tris, "uvs": uvs}
                tx = p.get("txid")
                if tx:
                    if tx not in pngs:
                        tmp = os.path.join(_exported_tex_dir(), "~enemy_%d.png" % tx)
                        pngs[tx] = None
                        if AL._texture_png(tex, tx, tmp):
                            with open(tmp, "rb") as fh:
                                pngs[tx] = ("data:image/png;base64,"
                                            + base64.b64encode(fh.read()).decode("ascii"))
                            os.remove(tmp)
                    if pngs.get(tx):
                        g["texture"] = pngs[tx]
                groups.append(g)
            return {"ok": True, "parts": groups, "name": spec["label"],
                    "basis": [round(v, 6) for v in self._enemy_basis()]}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_entity_catalogue(self, payload=None):
        """The base level's placeable emitters, lights, sound zones and effect groups."""
        try:
            import entities as EN
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            key = (z, os.path.getmtime(z))
            if getattr(self, "_ent_cat", None) and self._ent_cat[0] == key:
                rows = self._ent_cat[1]
            else:
                rows = EN.catalogue(z)
                self._ent_cat = (key, rows)
            return {"ok": True, "rows": rows,
                    "kinds": {k: {"label": v["label"], "icon": v["icon"]} for k, v in EN.KINDS.items()}}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_place_entity(self, payload=None):
        """Drop one of the level's own entities: {kind, key, pos}. Written on save/build."""
        try:
            import level_editor as LE
            import entities as EN
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            p = payload or {}
            kind, key = (p.get("kind") or "").strip(), (p.get("key") or "").strip()
            if kind not in EN.KINDS or not key:
                return {"ok": False, "error": "Unknown entity."}
            pos = [float(v) for v in (p.get("pos") or [0, 0, 0])]
            doc, _d = LE.working_doc(z, self._terrain_prim())
            placed = list(doc.get("placed") or [])
            have = sum(1 for x in placed if x.get("entity") == kind and x.get("key") == key)
            cat = self.le_entity_catalogue().get("rows") or []
            row = next((r for r in cat if r["kind"] == kind and r["key"] == key), None)
            if row is None:
                return {"ok": False, "error": "That entity is not in this scene."}
            if have >= row["count"]:
                return {"ok": False, "error": "This scene can hold %d of that." % row["count"]}
            sz = EN.KINDS[kind]["size"]
            entry = {"id": "n%d" % (1 + max([int(x["id"][1:]) for x in placed
                                             if x.get("id", "").startswith("n")] or [0])),
                     "entity": kind, "key": key, "asset": "entity:" + kind,
                     "name": row["label"], "pos": [round(v, 2) for v in pos], "yaw": 0,
                     "box": {"min": [round(pos[0] - sz[0] / 2, 2), round(pos[1], 2), round(pos[2] - sz[2] / 2, 2)],
                             "max": [round(pos[0] + sz[0] / 2, 2), round(pos[1] + sz[1], 2), round(pos[2] + sz[2] / 2, 2)]},
                     "matrix": [1, 0, 0, 0, 1, 0, 0, 0, 1],
                     "origin": [round(v, 2) for v in pos]}
            placed.append(entry)
            LE.edit_draft(z, self._terrain_prim(), placed=placed)
            return {"ok": True, "name": entry["name"], "at": entry["pos"], "box": entry["box"],
                    "id": entry["id"], "left": row["count"] - have - 1}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _entity_mesh(self, kind):
        """A marker box for a placed emitter/light/sound: there is no mesh to show."""
        import entities as EN
        spec = EN.KINDS.get(kind)
        if not spec:
            return {"ok": False, "error": "Unknown entity kind."}
        w, h, d = spec["size"]
        x0, x1, z0, z1 = -w / 2.0, w / 2.0, -d / 2.0, d / 2.0
        v = [[x0, 0, z0], [x1, 0, z0], [x1, 0, z1], [x0, 0, z1], [x0, h, z0], [x1, h, z0], [x1, h, z1], [x0, h, z1]]
        t = [[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4], [1, 2, 6], [1, 6, 5],
             [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]]
        return {"ok": True, "parts": [{"verts": v, "tris": t, "uvs": []}], "name": spec["label"],
                "vbbox": [x0, 0, z0, x1, h, z1], "basis": [1, 0, 0, 0, 1, 0, 0, 0, 1]}

    # -- breakables: the level's own barrels and vases, with the loot they drop ------------------
    def le_breakables(self, payload=None):
        """What this scene can break open, and what the game's own copies of it hand out."""
        try:
            import breakables as BK
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            key = (z, os.path.getmtime(z))
            if getattr(self, "_brk_cat", None) and self._brk_cat[0] == key:
                rows = self._brk_cat[1]
            else:
                rows = BK.catalogue(z)
                self._brk_cat = (key, rows)
            rows = list(rows) + self._asset_breakables(rows)
            return {"ok": True, "rows": rows,
                    "items": [{"key": k, "label": l, "group": g} for k, l, g in BK.ITEMS]}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _asset_breakables(self, kinds):
        """Breakables whose MESHES come from the library: a Whole/Remains pair in the asset library.

        A tent is a vase with different meshes and a different sound -- the group it claims already
        carries everything that makes a breakable work. So any `X_Whole` with a matching `X_Remains`
        can be offered here, claiming whichever of the scene's own kinds has the most spares.
        """
        try:
            import asset_library as AL
            import breakables as BK
            if not kinds:
                return []                      # nothing to claim, nothing to offer
            # The group to claim: one with spares, and -- when the pair wants its own sound --
            # one whose remains has an Audio_PlaySound to retune. A barrel has none and a vase
            # does, so claiming the roomiest kind silently cost the tent its sound.
            def _pick(want_sound):
                cands = [r for r in kinds if (r.get("count") or 0) > 0]
                if want_sound:
                    sounded = [r for r in cands if r.get("has_sound")]
                    if sounded:
                        cands = sounded
                return max(cands, key=lambda r: r.get("count") or 0) if cands else None
            lib = AL.list_assets(self._assets_dir())
            # BY FOOTPRINT, not by name alone: the library holds two different tents, both called
            # Tent_Whole, and two Tent_Remains. Matching on the name gave the big tent the small
            # one's remains. The pair that belongs together is the one whose ground footprint
            # agrees.
            mates = {}
            for a in lib:
                nm = (a.get("name") or "")
                if nm.lower().endswith("_remains"):
                    mates.setdefault(nm[:-len("_Remains")].lower(), []).append(a)
            seen_label = {}
            out = []
            for a in lib:
                nm = (a.get("name") or "")
                if not nm.lower().endswith("_whole"):
                    continue
                stem = nm[:-len("_Whole")]
                cands = mates.get(stem.lower()) or []
                if not cands:
                    continue
                sz = a.get("size") or [60, 60, 60]

                def _off(c, sz=sz):
                    cs = c.get("size") or [0, 0, 0]
                    return abs(cs[0] - sz[0]) + abs(cs[2] - sz[2])
                mate = min(cands, key=_off)
                sound = BK.TENT_SOUND if "tent" in stem.lower() else None
                host = _pick(sound is not None)
                if host is None:
                    continue
                base = stem.replace("_", " ").strip()
                n = seen_label.get(base.lower(), 0) + 1
                seen_label[base.lower()] = n
                label = ("%s (breakable)" % base) if n == 1 else ("%s %d (breakable)" % (base, n))
                out.append({
                    "key": "pair:" + a["id"],          # its own key, so the picker can tell it apart
                    "claim": host["key"],              # the group it takes over
                    "label": label,
                    "count": host.get("count") or 0,
                    "bbox": [-sz[0] / 2, 0, -sz[2] / 2, sz[0] / 2, sz[1], sz[2] / 2],
                    "loot": dict(host.get("loot") or {}),
                    "asset": a["id"],
                    "whole_asset": a["id"], "remains_asset": mate["id"],
                    # the shipped tent's sound; anything else keeps the group's own
                    "sound": sound,
                })
            return out
        except Exception:
            traceback.print_exc()
            return []

    def le_place_breakable(self, payload=None):
        """Drop a breakable: {key, pos, loot}. It claims one of the level's container groups."""
        try:
            import asset_library as AL
            import breakables as BK
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            p = payload or {}
            key = (p.get("key") or "").strip()
            rows = (self.le_breakables() or {}).get("rows") or []
            row = next((r for r in rows if r["key"] == key), None)
            if row is None:
                return {"ok": False, "error": "That breakable is not in this scene."}
            pos = [float(v) for v in (p.get("pos") or [0, 0, 0])]
            doc, _d = LE.working_doc(z, self._terrain_prim())
            placed = list(doc.get("placed") or [])
            # A pair row claims one of the scene's OWN kinds, so the count is shared with the
            # plain row for that kind -- they compete for the same groups.
            claim = row.get("claim") or key
            have = sum(1 for x in placed if x.get("breakable") == claim)
            if have >= row["count"]:
                return {"ok": False, "error": "This scene holds %d of those." % row["count"]}
            # The viewer draws a breakable from its WHOLE mesh, which is an ordinary catalogue prop.
            # Importing it only fills the asset library so the page has geometry to show; the build
            # never places it as a prop -- it claims the group the level already has.
            aid = row.get("asset")
            if aid and not os.path.isfile(os.path.join(self._assets_dir(), "entities", aid,
                                                       "asset.json")):
                try:
                    d = self._catalogue() or {}
                    e = next((x for x in d.get("entries", []) if x["id"] == aid), None)
                    root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
                    zips = sorted(ism._level_zips_in(root))
                    stems = {os.path.splitext(os.path.basename(x))[0]: x for x in zips}
                    if e:
                        src = next(((stems[st], pr[0]) for st, pr in e["levels"].items()
                                    if st in stems), None)
                        found = [{"level": st, "prim": pr} for st, prs in e["levels"].items()
                                 for pr in prs]
                        if src:
                            AL.import_prop(self._assets_dir(), zips, src[0], int(src[1]),
                                           e["name"], found_in=found)
                except Exception:
                    traceback.print_exc()
                    aid = None
            bb = row.get("bbox") or [-30, 0, -30, 30, 60, 30]
            stand = [pos[0], pos[1] - bb[1], pos[2]]
            loot = {k: int(v) for k, v in (p.get("loot") or row.get("loot") or {}).items()
                    if str(k) in BK.SLOT and int(v or 0) > 0}
            entry = {"id": "b%d" % (1 + max([int(x["id"][1:]) for x in placed
                                             if str(x.get("id", "")).startswith("b")
                                             and str(x["id"][1:]).isdigit()] or [0])),
                     "breakable": claim, "asset": aid or ("breakable:" + claim),
                     "name": row["label"], "loot": loot,
                     "pos": [round(v, 2) for v in pos], "yaw": 0,
                     "box": {"min": [round(stand[0] + bb[0], 2), round(stand[1] + bb[1], 2),
                                     round(stand[2] + bb[2], 2)],
                             "max": [round(stand[0] + bb[3], 2), round(stand[1] + bb[4], 2),
                                     round(stand[2] + bb[5], 2)]},
                     "matrix": [1, 0, 0, 0, 1, 0, 0, 0, 1],
                     "origin": [round(v, 2) for v in stand]}
            # A library-mesh breakable (the tent): the build appends these two meshes and points the
            # claimed group's whole/remains at them, and retunes the sound it already carries.
            if row.get("whole_asset"):
                entry["whole_asset"] = row["whole_asset"]
                entry["remains_asset"] = row.get("remains_asset")
                if row.get("sound"):
                    entry["sound"] = int(row["sound"])
            placed.append(entry)
            LE.edit_draft(z, self._terrain_prim(), placed=placed)
            return {"ok": True, "name": entry["name"], "at": entry["pos"], "box": entry["box"],
                    "id": entry["id"], "loot": loot, "left": row["count"] - have - 1}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_set_loot(self, payload=None):
        """What a placed breakable drops: {id, loot: {item: count}}."""
        try:
            import breakables as BK
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            p = payload or {}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            placed = list(doc.get("placed") or [])
            hit = next((x for x in placed if str(x.get("id")) == str(p.get("id"))), None)
            if hit is None or not hit.get("breakable"):
                return {"ok": False, "error": "That is not a breakable."}
            loot = {k: max(0, min(99, int(v or 0))) for k, v in (p.get("loot") or {}).items()
                    if str(k) in BK.SLOT and int(v or 0) > 0}
            hit["loot"] = loot
            LE.edit_draft(z, self._terrain_prim(), placed=placed)
            return {"ok": True, "loot": loot}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_place_enemy(self, payload=None):
        """Drop an enemy. Recorded now, written on save -- like a prop, it costs an archive rewrite
        that has no place in a drag-and-drop."""
        try:
            import level_editor as LE
            import asset_library as AL
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            p = payload or {}
            kind = (p.get("kind") or "").strip()
            pos = p.get("pos")
            spec = LE.ENEMY_KINDS.get(kind)
            if not spec or not pos:
                return {"ok": False, "error": "Nothing to place."}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            if not doc.get("terrain"):
                return {"ok": False, "error": "Placing needs terrain to stand on."}
            placed = list(doc.get("placed") or [])
            have = sum(1 for x in placed if x.get("enemy") == kind)
            free = sum(1 for h in LE.enemy_hosts(z) if h["kind"] == kind)
            if have >= free:
                return {"ok": False, "error": "This scene can hold %d of that enemy." % free}
            pos = [float(v) for v in pos]
            mtx = AL.compose_yaw(self._enemy_basis(), 0)
            bb = self._enemy_bbox(z, kind)
            obb = AL.oriented_bbox(bb, mtx)
            base = [pos[0], pos[1] - obb[1], pos[2]]
            box = {"min": [round(base[a] + obb[a], 2) for a in range(3)],
                   "max": [round(base[a] + obb[3 + a], 2) for a in range(3)]}
            entry = {"id": "e%d" % (1 + max([int(x["id"][1:]) for x in placed
                                             if x.get("id", "").startswith("e")] or [0])),
                     "enemy": kind, "asset": "enemy:" + kind, "name": spec["label"],
                     "pos": [round(v, 2) for v in pos], "yaw": 0, "box": box,
                     "matrix": [round(v, 6) for v in mtx],
                     "origin": [round(v, 2) for v in base]}
            placed.append(entry)
            LE.edit_draft(z, self._terrain_prim(), placed=placed)
            return {"ok": True, "name": entry["name"], "at": entry["pos"], "box": box,
                    "id": entry["id"], "left": free - have - 1}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _enemy_bbox(self, zip_path, kind):
        """Bind-pose bounds of the enemy's default skin, cached per scene."""
        import level_editor as LE
        import asset_library as AL
        key = (zip_path, kind)
        cache = getattr(self, "_enemy_bb", None)
        if cache is None:
            cache = self._enemy_bb = {}
        if key not in cache:
            lo = [1e30] * 3
            hi = [-1e30] * 3
            for p in LE.enemy_mesh_parts(zip_path, kind):
                for q in AL.positions(p):
                    for a in range(3):
                        lo[a] = min(lo[a], q[a])
                        hi[a] = max(hi[a], q[a])
            cache[key] = lo + hi
        return cache[key]

    def le_asset_mesh(self, payload=None):
        """An asset's geometry for the viewer: one entry per pass, with UVs and its texture.

        Read from what the import wrote rather than reopening a 39 MB level -- the editor needs this
        while dragging, so it has to be quick. Textures come back as data URIs so the page can
        upload them straight to the GPU.
        """
        try:
            import base64
            import json as _json
            import asset_library as _AL
            AL_is_helper = _AL.is_helper_material
            aid = ((payload or {}).get("asset") or "").strip()
            if aid.startswith("enemy:"):
                return self._enemy_mesh(aid[len("enemy:"):])
            if aid.startswith("entity:"):
                return self._entity_mesh(aid[len("entity:"):])
            if aid.startswith("breakable:"):
                return self._entity_mesh("emitter")       # a marker box: the mesh is not in yet
            d = os.path.join(self._assets_dir(), "entities", aid)
            f = os.path.join(d, "asset.json")
            if not os.path.isfile(f):
                return {"ok": False, "error": "That asset is not in the library."}
            with open(f, encoding="utf-8") as fh:
                rec = _json.load(fh)

            # the OBJ keeps each pass as its own group, matching the parts in asset.json
            groups, cur = [], None
            with open(os.path.join(d, "mesh.obj"), encoding="utf-8") as fh:
                verts, uvs = [], []
                for line in fh:
                    if line.startswith("g "):
                        cur = {"verts": [], "uvs": [], "tris": []}
                        groups.append(cur)
                    elif line.startswith("v "):
                        verts.append([float(v) for v in line.split()[1:4]])
                        if cur is not None:
                            cur["verts"].append(verts[-1])
                    elif line.startswith("vt "):
                        uvs.append([float(v) for v in line.split()[1:3]])
                        if cur is not None:
                            cur["uvs"].append(uvs[-1])
                    elif line.startswith("f ") and cur is not None:
                        base = len(verts) - len(cur["verts"])
                        cur["tris"].append([int(t.split("/")[0]) - 1 - base
                                            for t in line.split()[1:4]])
            for n, g in enumerate(groups):
                part = rec["parts"][n] if n < len(rec.get("parts", [])) else {}
                # What the pass's own material says about transparency, so the viewer can cut the
                # holes out instead of drawing them (which is black). Recorded at import time and
                # backfilled by Tools/refresh_asset_alpha.py.
                g["transparent"] = bool(part.get("transparent"))
                g["cull"] = part.get("cull")
                # The engine's own helper volumes (Coverbox, InsideBound, the typed collision
                # surfaces) are in the asset but are never drawn by the game.
                g["helper"] = bool(part.get("helper")) or AL_is_helper(part.get("material_name"))
                tex = part.get("texture")
                if tex and os.path.isfile(os.path.join(d, tex)):
                    with open(os.path.join(d, tex), "rb") as fh:
                        g["texture"] = ("data:image/png;base64,"
                                        + base64.b64encode(fh.read()).decode("ascii"))
            # The facing the game gives this prop, so the viewport and the drag ghost show it the
            # way it will actually stand rather than the library's axis-aligned pose.
            import asset_library as AL
            root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
            try:
                basis = AL.asset_world_basis(self._assets_dir(), aid,
                                             sorted(ism._level_zips_in(root)))
            except Exception:
                basis = None
            return {"ok": True, "parts": groups, "name": rec.get("name"),
                    "vbbox": rec.get("vbbox"), "basis": basis}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_move_prop(self, payload=None):
        """Move a placed prop.

        A prop already written into the level is un-written first and marked pending again: its
        vertices were baked at the old position, so the mesh has to be re-made rather than nudged.
        Saving writes it back at the new place, which keeps one code path for putting props in.
        """
        try:
            import asset_library as AL
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            p = payload or {}
            pid = (p.get("id") or "").strip()
            pos = p.get("pos")
            doc, _d = LE.working_doc(z, self._terrain_prim())
            # moving without a position is a pure rotation
            placed = [dict(x) for x in (doc.get("placed") or [])]
            hit = next((x for x in placed if x.get("id") == pid), None)
            if not hit:
                return {"ok": False, "error": "That prop is not in this scene."}
            if not pos:
                pos = hit["pos"]

            t = doc.get("terrain")
            if hit.get("desc") and t:
                AL.unplace_asset(z, t["prim"], hit["desc"], hit.get("descs"))
                hit.pop("desc", None)
                hit.pop("descs", None)

            pos = [float(v) for v in pos]
            root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
            zips = sorted(ism._level_zips_in(root))
            # A prop can be turned like the spawn point can. The yaw composes onto the facing the
            # asset ships with, so 0 still means "as the game's own copies stand".
            if p.get("yaw") is not None:
                hit["yaw"] = round(float(p["yaw"]) % 360.0, 1)
            if hit.get("enemy"):
                # an enemy moves by its group's position, and stands on the point like a prop
                bb = self._enemy_bbox(z, hit["enemy"])
                mtx = AL.compose_yaw(self._enemy_basis(), hit.get("yaw") or 0)
            elif hit.get("breakable"):
                # A breakable is placed by its GROUP, which carries a plain yaw -- so the ghost is
                # turned by the yaw alone rather than composed onto a shipped prop's facing.
                import breakables as BK
                row = next((r for r in ((self.le_breakables() or {}).get("rows") or [])
                            if r["key"] == hit["breakable"]), None)
                bb = (row or {}).get("bbox") or [-30, 0, -30, 30, 60, 30]
                mtx = AL.yaw_matrix(hit.get("yaw") or 0)
            elif hit.get("entity"):
                import entities as EN
                w_, h_, d_ = EN.KINDS.get(hit["entity"], {"size": [60, 60, 60]})["size"]
                bb = [-w_ / 2.0, 0, -d_ / 2.0, w_ / 2.0, h_, d_ / 2.0]
                mtx = AL.yaw_matrix(hit.get("yaw") or 0)
            else:
                import json as _json
                with open(os.path.join(self._assets_dir(), "entities", hit["asset"],
                                       "asset.json"), encoding="utf-8") as fh:
                    rec = _json.load(fh)
                bb = rec.get("vbbox") or rec["bbox"]
                mtx = AL.compose_yaw(AL.asset_world_basis(self._assets_dir(), hit["asset"], zips),
                                     hit.get("yaw") or 0)
            obb = AL.oriented_bbox(bb, mtx)
            base = [pos[0], pos[1] - obb[1], pos[2]]
            hit["pos"] = [round(v, 2) for v in pos]
            hit["matrix"] = [round(v, 6) for v in mtx]
            hit["origin"] = [round(v, 2) for v in base]
            hit["box"] = {"min": [round(base[a] + obb[a], 2) for a in range(3)],
                          "max": [round(base[a] + obb[3 + a], 2) for a in range(3)]}
            hit["assets_dir"] = self._assets_dir()
            hit["level_zips"] = zips
            LE.edit_draft(z, self._terrain_prim(), placed=placed)
            return {"ok": True, "id": pid, "pos": hit["pos"], "box": hit["box"],
                    "yaw": hit.get("yaw") or 0, "matrix": hit["matrix"], "origin": hit["origin"]}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _breakable_for_asset(self, asset):
        """The breakable kind whose WHOLE mesh this asset is, if the scene still has one spare.

        `Barrel_Breakable_Whole` and `Vase_Whole` are in the prop catalogue like any other mesh, and
        dropping one gives you a barrel that cannot be broken -- it is only the model, with no
        ShotActivate and no chest behind it. Four of those in a scene is a trap, so a drop of that
        mesh becomes the real thing instead.
        """
        try:
            rows = (self.le_breakables() or {}).get("rows") or []
        except Exception:
            return None
        row = next((r for r in rows if r.get("asset") and r["asset"] == asset), None)
        if row is None:
            return None
        import level_editor as LE
        z, err = self._active_scene()
        if err or not z:
            return None
        doc, _d = LE.working_doc(z, self._terrain_prim())
        used = sum(1 for x in (doc.get("placed") or []) if x.get("breakable") == row["key"])
        return row if used < row["count"] else None

    def le_place_asset(self, payload=None):
        """Drop a library asset into the scene. Instant: the prop is recorded and drawn straight
        away, and its mesh is written into the level when the scene is saved or played.

        Writing on every drop meant rebuilding a 39 MB archive per prop, which is not drag and drop.
        """
        try:
            import json as _json
            import level_editor as LE
            import asset_library as AL
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            p = payload or {}
            aid = (p.get("asset") or "").strip()
            pos = p.get("pos")
            if not aid or not pos:
                return {"ok": False, "error": "Nothing to place."}
            # the mesh of a breakable becomes the breakable itself, wired up and with its chest
            brk = None if p.get("as_prop") else self._breakable_for_asset(aid)
            if brk is not None:
                r = self.le_place_breakable({"key": brk["key"], "pos": pos})
                if r.get("ok"):
                    r["became"] = brk["label"]
                return r
            doc, _d = LE.working_doc(z, self._terrain_prim())
            t = doc.get("terrain")
            if not t:
                return {"ok": False, "error": "Placing needs terrain to stand on."}

            f = os.path.join(self._assets_dir(), "entities", aid, "asset.json")
            if not os.path.isfile(f):
                return {"ok": False, "error": "That asset is not in the library."}
            with open(f, encoding="utf-8") as fh:
                rec = _json.load(fh)
            bb = rec.get("vbbox") or rec["bbox"]      # real geometry bounds when we have them
            pos = [float(v) for v in pos]
            root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
            zips = sorted(ism._level_zips_in(root))
            # The prop is turned the way the game turns it, so the viewport shows the real thing and
            # the pick box matches. The box has to be turned with it -- a table lying along X in the
            # library lies along Z once it is placed.
            mtx = AL.compose_yaw(AL.asset_world_basis(self._assets_dir(), aid, zips), 0)
            obb = AL.oriented_bbox(bb, mtx)
            # The asset stands ON the point: its base goes there, not its origin.
            base = [pos[0], pos[1] - obb[1], pos[2]]
            box = {"min": [round(base[a] + obb[a], 2) for a in range(3)],
                   "max": [round(base[a] + obb[3 + a], 2) for a in range(3)]}

            placed = list(doc.get("placed") or [])
            entry = {"id": "n%d" % (len(placed) + 1), "asset": aid, "name": rec.get("name"),
                     "pos": [round(v, 2) for v in pos], "box": box,
                     # the ground it is standing on, so it can follow the terrain if that changes
                     "ground": (lambda g: round(g, 2) if g is not None else None)(
                         LE.ground_y(doc.get("terrain"), pos[0], pos[2])),
                     "matrix": [round(v, 6) for v in mtx],
                     "origin": [round(v, 2) for v in base],
                     "size": rec.get("size"),
                     "assets_dir": self._assets_dir(),
                     "level_zips": zips}
            placed.append(entry)
            LE.edit_draft(z, self._terrain_prim(), placed=placed)
            return {"ok": True, "name": entry["name"], "at": entry["pos"], "box": box,
                    "count": len(placed)}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_sculpt(self, payload=None):
        """Store a sculpted height array for the terrain. The level is rebuilt from it on save.

        Strokes are not written into the archive as you drag: a 23 MB rewrite per brush dab would
        make sculpting unusable. The heights are the document, and the mesh follows at build time.
        """
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            p = payload or {}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            tr = dict(doc.get("terrain") or {})
            if not tr:
                return {"ok": False, "error": "This scene has no terrain."}
            cells = int(p.get("cells") or tr.get("cells") or LE.TERRAIN_CELLS)
            hs = p.get("heights")
            side = cells + 1
            if not hs or len(hs) != side * side:
                return {"ok": False, "error": "Expected %d heights for a %dx%d grid."
                                              % (side * side, cells, cells)}
            tr["cells"] = cells
            tr["heights"] = [round(float(v), 2) for v in hs]
            LE.edit_draft(z, self._terrain_prim(), terrain=tr)
            return {"ok": True, "cells": cells, "count": len(tr["heights"]),
                    "low": round(min(tr["heights"]), 1), "high": round(max(tr["heights"]), 1)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_paint(self, payload=None):
        """Store the terrain's paint layers: one blend-weight array per texture, in draw order.

        Like sculpting, this only touches the draft. The passes are built into the archive when the
        scene is rebuilt.
        """
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            p = payload or {}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            tr = dict(doc.get("terrain") or {})
            if not tr:
                return {"ok": False, "error": "This scene has no terrain."}
            cells = int(p.get("cells") or tr.get("cells") or LE.TERRAIN_CELLS)
            side = cells + 1
            layers = []
            for l in (p.get("layers") or []):
                al = l.get("alphas") or []
                if not l.get("name") or len(al) != side * side:
                    return {"ok": False, "error": "Expected %d weights per layer for a %dx%d grid."
                                                  % (side * side, cells, cells)}
                if not any(a > 0 for a in al):
                    continue                        # an empty layer is not a layer
                row = {"name": l["name"],
                       "alphas": [max(0, min(255, int(round(float(v))))) for v in al]}
                src = l.get("source") or {}
                if src.get("level") or src.get("custom"):
                    row["source"] = {k: src[k] for k in ("name", "level", "index", "txid", "tint", "custom", "kinds") if k in src}
                if l.get("tint") and len(l["tint"]) == 3:
                    row["tint"] = [max(0, min(255, int(v))) for v in l["tint"]]
                uv = l.get("uv")
                if isinstance(uv, dict):
                    row["uv"] = {"rot": float(uv.get("rot") or 0) % 360.0,
                                 "tile": max(25.0, min(20000.0, float(uv.get("tile") or LE.DEFAULT_TILE_UNITS)))}
                layers.append(row)
            if len(layers) > LE.MAX_PAINT_LAYERS:
                return {"ok": False, "error": "At most %d painted textures on one terrain."
                                              % LE.MAX_PAINT_LAYERS}
            tr["cells"] = cells
            tr["layers"] = layers
            tr.pop("alphas", None)
            tr.pop("overlay", None)
            if not tr.get("heights"):                   # painting implies the grid mesh
                tr["heights"] = LE.flat_heights(tr.get("h") or 0.0, cells)
            LE.edit_draft(z, self._terrain_prim(), terrain=tr)
            covered = set()
            for l in layers:
                covered |= {i for i, v in enumerate(l["alphas"]) if v > 8}
            return {"ok": True, "cells": cells, "layers": len(layers),
                    "coverage": round(100.0 * len(covered) / (side * side), 1)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _ground_thumb(self, entry):
        """A texture's PNG data URI, decoded from the level that holds it and cached by name."""
        import base64
        import level_editor as LE
        d = os.path.join(self._assets_dir(), "ground_palette")
        os.makedirs(d, exist_ok=True)
        f = os.path.join(d, "%s.png" % entry["name"])
        if not os.path.isfile(f):
            root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
            src = next((z for z in ism._level_zips_in(root)
                        if os.path.splitext(os.path.basename(z))[0] == entry["level"]), None)
            if not src:
                return None
            png = LE.material_thumbnails(src, [entry["index"]], cache_dir=d).get(int(entry["index"]))
            if not png:
                return None
            with open(f, "wb") as fh:
                fh.write(png)
        with open(f, "rb") as fh:
            return "data:image/png;base64," + base64.b64encode(fh.read()).decode("ascii")

    def le_ground_materials(self, payload=None):
        """Every ground texture the GAME has, for painting and for the base ground.

        A scene only ships 11 of the 23 overlay textures; the rest live in other levels' files and
        are imported into the scene when a stroke uses them. Each entry carries the level and the
        texture id it comes from, and a decoded picture of it.
        """
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
            zips = sorted(ism._level_zips_in(root))
            cat = LE.ground_catalogue(zips, self._assets_dir())
            local_over = {nm.split("/")[-1] for _i, nm in LE.overlay_materials(z)}
            local_base = {nm.split("/")[-1] for _i, nm in LE.ground_materials(z)}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            tr = doc.get("terrain") or {}

            local_all = {LE.texture_stem(n) for n in local_over | local_base}
            rows_all = []
            for e in cat.get("all", []):
                src = e["kinds"].get("base") or e["kinds"].get("overlay")
                thumb = self._ground_thumb({"name": src["short"], "level": src["level"],
                                            "index": src["index"]})
                dims = None
                try:
                    from PIL import Image
                    pf = os.path.join(self._assets_dir(), "ground_palette", "%s.png" % src["short"])
                    if os.path.isfile(pf):
                        dims = Image.open(pf).size
                except Exception:
                    dims = None
                rows_all.append(dict(e, local=(e["name"] in local_all), tex=thumb,
                                     w=(dims or (256, 256))[0], h=(dims or (256, 256))[1]))
            base_rows = rows_all
            ground = tr.get("ground")
            if ground and ground.get("custom"):
                t = next((t for t in (doc.get("textures") or []) if t.get("name") == ground["name"]), None)
                ground = dict(ground, tex=(t or {}).get("png"))
            if not ground:
                idx = LE.default_ground_material(z)
                nm = next((n for i, n in LE.ground_materials(z) if i == idx), "")
                ground = next((e for e in base_rows if e["name"] == LE.texture_stem(nm.split("/")[-1])), None)
            if ground and not ground.get("tex"):
                ground = dict(ground, tex=self._ground_thumb(ground))
            customs = [{"name": t["name"], "custom": True, "tex": t.get("png"), "tint": [255, 255, 255],
                        "tints": [], "level": "custom", "local": True}
                       for t in (doc.get("textures") or []) if t.get("name")]
            return {"ok": True, "overlay": rows_all, "base": base_rows,
                    "custom": customs, "uv": tr.get("uv") or {"rot": 0, "tile": LE.DEFAULT_TILE_UNITS},
                    "ground": ground, "tint": LE.terrain_tint(dict(tr, ground=ground or tr.get("ground"))),
                    "grass_tint": list(LE.GRASS_TINT)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_add_texture(self, payload=None):
        """Add a custom ground texture from an image file. It is stored IN the scene document as
        PNG data, so it travels inside the .mnstudio, and encoded into the level when built."""
        try:
            import base64
            import io as _io
            import level_editor as LE
            from PIL import Image
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            win = webview.windows[0]
            res = win.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False,
                                         file_types=("Images (*.png;*.jpg;*.jpeg;*.bmp;*.tga;*.dds)",
                                                     "All files (*.*)"))
            if not res:
                return {"ok": False, "cancelled": True, "error": "cancelled"}
            path = res[0] if isinstance(res, (list, tuple)) else res
            im = Image.open(path).convert("RGB")
            im = im.resize((LE.CUSTOM_TEX_SIZE, LE.CUSTOM_TEX_SIZE), Image.LANCZOS)
            buf = _io.BytesIO()
            im.save(buf, "PNG", optimize=True)
            png = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
            name = os.path.splitext(os.path.basename(path))[0]
            name = "".join(c if c.isalnum() or c in "_-" else "_" for c in name)[:40] or "texture"
            doc, _d = LE.working_doc(z, self._terrain_prim())
            texs = [t for t in (doc.get("textures") or []) if t.get("name") != name]
            rec = {"name": name, "custom": True, "png": png}
            texs.append(rec)
            LE.edit_draft(z, self._terrain_prim(), textures=texs)
            return {"ok": True, "texture": rec, "count": len(texs)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_remove_texture(self, payload=None):
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            name = (payload or {}).get("name")
            doc, _d = LE.working_doc(z, self._terrain_prim())
            texs = [t for t in (doc.get("textures") or []) if t.get("name") != name]
            LE.edit_draft(z, self._terrain_prim(), textures=texs)
            return {"ok": True, "count": len(texs)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_undo(self, payload=None):
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            done = LE.undo(z) if not (payload or {}).get("redo") else LE.redo(z)
            u, r = LE.history_depth(z)
            return {"ok": True, "done": done, "undo": u, "redo": r}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_history(self, payload=None):
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": True, "undo": 0, "redo": 0}
            u, r = LE.history_depth(z)
            return {"ok": True, "undo": u, "redo": r}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def le_set_paths(self, payload=None):
        """Store the terrain's paths: [{id, name, source, tint, width, feather, points:[[x,z]..]}].

        A path with kind "route" is a patrol route: no texture, and {loop, speed} instead of the
        ribbon fields. Enemies link to it by id (le_link_enemy).
        """
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            tr = dict(doc.get("terrain") or {})
            if not tr:
                return {"ok": False, "error": "This scene has no terrain."}
            out = []
            for p in ((payload or {}).get("paths") or []):
                pts = [[round(float(q[0]), 2), round(float(q[1]), 2)] for q in (p.get("points") or [])
                       if isinstance(q, (list, tuple)) and len(q) >= 2]
                if not p.get("name"):
                    continue
                row = {"id": str(p.get("id") or "path%d" % (len(out) + 1)), "name": p["name"],
                       "points": pts,
                       "width": max(20.0, min(3000.0, float(p.get("width") or 300))),
                       "feather": max(0.0, min(0.95, float(p.get("feather") if p.get("feather") is not None else 0.35)))}
                src = p.get("source") or {}
                if src.get("level") or src.get("custom"):
                    row["source"] = {k: src[k] for k in ("name", "level", "index", "txid", "tint", "custom", "kinds") if k in src}
                if p.get("tint") and len(p["tint"]) == 3:
                    row["tint"] = [max(0, min(255, int(v))) for v in p["tint"]]
                if p.get("tile"):
                    row["tile"] = max(10.0, float(p["tile"]))
                if p.get("kind") == "route":
                    row["kind"] = "route"
                    row["loop"] = bool(p.get("loop", True))
                    row["speed"] = "run" if p.get("speed") == "run" else "walk"
                    row.pop("source", None)
                    row.pop("tint", None)
                out.append(row)
            tr["paths"] = out
            # an enemy linked to a route that is gone stands still again
            ids = set(r["id"] for r in out if r.get("kind") == "route")
            placed = [dict(x) for x in (doc.get("placed") or [])]
            changed = False
            for x in placed:
                if x.get("route") and x["route"] not in ids:
                    x.pop("route", None)
                    changed = True
            if not tr.get("heights"):
                tr["heights"] = LE.flat_heights(tr.get("h") or 0.0, int(tr.get("cells") or LE.TERRAIN_CELLS))
                tr["cells"] = int(tr.get("cells") or LE.TERRAIN_CELLS)
            if changed:
                LE.edit_draft(z, self._terrain_prim(), terrain=tr, placed=placed)
            else:
                LE.edit_draft(z, self._terrain_prim(), terrain=tr)
            return {"ok": True, "paths": len(out)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_set_grass(self, payload=None):
        """Store the terrain's grass: {patches: [{kind, cells: [cell index...]}]}."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            tr = dict(doc.get("terrain") or {})
            if not tr:
                return {"ok": False, "error": "This scene has no terrain."}
            out = []
            for p in ((payload or {}).get("patches") or []):
                cells = sorted(set(int(c) for c in (p.get("cells") or []) if int(c) >= 0))
                if not cells:
                    continue
                out.append({"kind": str(p.get("kind") or ""), "cells": cells,
                            "seed": int(p.get("seed") or len(out) + 1)})
            tr["grass"] = out
            if not tr.get("heights"):
                tr["heights"] = LE.flat_heights(tr.get("h") or 0.0, int(tr.get("cells") or LE.TERRAIN_CELLS))
                tr["cells"] = int(tr.get("cells") or LE.TERRAIN_CELLS)
            LE.edit_draft(z, self._terrain_prim(), terrain=tr)
            return {"ok": True, "patches": len(out)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_set_bounds(self, payload=None):
        """How far past the terrain the level reaches: {margin, height} in world units."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            tr = dict(doc.get("terrain") or {})
            if not tr:
                return {"ok": False, "error": "This scene has no terrain."}
            p = payload or {}
            if p.get("margin") is not None:
                tr["bounds_margin"] = max(0.0, min(60000.0, float(p["margin"])))
            if p.get("height") is not None:
                tr["bounds_height"] = max(500.0, min(60000.0, float(p["height"])))
            LE.edit_draft(z, self._terrain_prim(), terrain=tr)
            return {"ok": True, "margin": tr.get("bounds_margin"), "height": tr.get("bounds_height")}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_bounds_info(self, payload=None):
        """What the level's room volumes are right now -- the edge the game draws to."""
        try:
            import bounds as BD
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            return {"ok": True, "trees": BD.describe(z)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_set_water(self, payload=None):
        """Store the terrain's water: {waters: [{id, name, points:[[x,z]..], y, depth, material}]}."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            tr = dict(doc.get("terrain") or {})
            if not tr:
                return {"ok": False, "error": "This scene has no terrain."}
            out = []
            for w in ((payload or {}).get("waters") or []):
                try:
                    pts = [[round(float(q[0]), 2), round(float(q[1]), 2)] for q in (w.get("points") or [])
                           if isinstance(q, (list, tuple)) and len(q) >= 2]
                    row = {"id": str(w.get("id") or "water%d" % (len(out) + 1)),
                           "name": str(w.get("name") or "Water"),
                           "points": pts,
                           "y": round(float(w.get("y")), 2),
                           "depth": round(max(50.0, float(w.get("depth") or 300)), 1),
                           "material": str(w.get("material") or "")}
                except (TypeError, ValueError):
                    continue
                out.append(row)
            tr["water"] = out
            LE.edit_draft(z, self._terrain_prim(), terrain=tr)
            return {"ok": True, "waters": len(out)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_set_zones(self, payload=None):
        """Store the scene's trigger zones: {zones: [{id, name, points:[[x,z]..], y, size, targets}]}.

        Recorded only -- the boxes are claimed when the scene is saved or built, the same way a
        dropped prop is written then rather than on every drag.
        """
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            out = []
            for n, w in enumerate(((payload or {}).get("zones") or [])):
                try:
                    pts = [[round(float(q[0]), 2), round(float(q[1]), 2)]
                           for q in (w.get("points") or [])
                           if isinstance(q, (list, tuple)) and len(q) >= 2]
                    sz = w.get("size") or [600, 600, 600]
                    row = {"id": str(w.get("id") or "zone%d" % (n + 1)),
                           "name": str(w.get("name") or "Zone %d" % (n + 1)),
                           "points": pts,
                           "y": round(float(w.get("y") or 0), 2),
                           "size": [round(max(50.0, float(sz[k])), 1) for k in range(3)],
                           "targets": [str(t) for t in (w.get("targets") or []) if str(t).strip()],
                           # a drawn zone spans the level unless it was given a height of its own
                           "height_auto": w.get("height_auto", True) is not False}
                except (TypeError, ValueError, IndexError):
                    continue
                # What the zone plays, if anything. Kept whatever the engine can be made to do with
                # it, so a zone that was given a video keeps it while the playback side is built.
                vid = w.get("video")
                if isinstance(vid, dict) and vid.get("file"):
                    row["video"] = {"file": str(vid.get("file")),
                                    "style": str(vid.get("style") or "FULL")}
                    # The .bik is what the LEVEL names; the original is kept so the panel can say
                    # where it came from.
                    if vid.get("bik"):
                        row["video"]["bik"] = str(vid.get("bik"))
                out.append(row)
            LE.edit_draft(z, self._terrain_prim(), zones=out)
            return {"ok": True, "zones": len(out), "boxes": sum(len(r["points"]) for r in out)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_log(self, payload=None):
        """Let the PAGE write a line to studio.log.

        A windowed build has no console, so an error inside a click handler is invisible unless the
        page is given somewhere to put it.
        """
        try:
            _studio_log("page: %s" % str((payload or {}).get("line") or "")[:600])
            return {"ok": True}
        except Exception:
            return {"ok": False}

    def le_pick_video(self, payload=None):
        """Browse for the video a zone plays. -> {path, name, mb, kind}.

        The path is recorded as it is, not copied: these files run to hundreds of megabytes and
        copying one on a click is not something to do behind her back. A file that has moved by the
        time the scene is built is reported then.
        """
        try:
            _studio_log("pick video: opening the file browser")
            wins = list(getattr(webview, "windows", []) or [])
            if not wins:
                _studio_log("pick video: no window to hang the dialog on")
                return {"ok": False, "error": "no window to open the file browser from"}
            got = wins[0].create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=False,
                file_types=("Video (*.mp4;*.bik;*.avi;*.mov;*.mkv;*.webm)", "All files (*.*)"))
            _studio_log("pick video: the browser returned %r" % (got,))
            if not got:
                return {"ok": True, "path": None}
            path = got[0] if isinstance(got, (list, tuple)) else got
            ext = os.path.splitext(path)[1].lower().lstrip(".")
            return {"ok": True, "path": path, "name": os.path.basename(path),
                    "mb": round(os.path.getsize(path) / 1e6, 1) if os.path.isfile(path) else 0,
                    # Bink is what the engine plays; anything else has to be converted on the way in
                    "kind": "bink" if ext == "bik" else "convert"}
        except Exception as e:
            traceback.print_exc()
            _studio_log("pick video FAILED: %s: %s" % (type(e).__name__, e))
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    def _videos_dir(self):
        d = os.path.join(ism.studio_home(), "videos")
        os.makedirs(d, exist_ok=True)
        return d

    def le_convert_video(self, payload=None):
        """Start converting a video to Bink. Returns at once; le_convert_status reports progress.

        The engine plays Bink only, so this is what makes an .mp4 usable at all. It runs on a
        thread because a few seconds of 1080p takes about a minute, and a blocked API call would
        freeze the window.
        """
        try:
            import threading
            import bink_convert as BK
            src = str((payload or {}).get("path") or "")
            if not os.path.isfile(src):
                return {"ok": False, "error": "that video is not where it was"}
            if src.lower().endswith(".bik"):
                return {"ok": True, "done": True, "bik": src, "already": True}
            if not BK.find_encoder():
                return {"ok": False, "error": BK.install_hint()}
            stem = re.sub(r"[^A-Za-z0-9_-]+", "_", os.path.splitext(os.path.basename(src))[0])[:40]
            dst = os.path.join(self._videos_dir(), (stem or "video") + ".bik")
            # Already converted and still newer than its source: nothing to do.
            if os.path.isfile(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
                info = BK.bink_info(dst) or {}
                return {"ok": True, "done": True, "bik": dst, "cached": True,
                        "frames": info.get("frames"), "w": info.get("w"), "h": info.get("h")}
            self._conv = {"state": "working", "line": "starting", "src": src, "bik": None}

            def work():
                try:
                    info = BK.convert(src, dst, cb=lambda m: self._conv.update({"line": m}))
                    self._conv.update({"state": "done", "bik": info["path"], "info": info,
                                       "line": "done"})
                except Exception as e:
                    self._conv.update({"state": "failed", "line": str(e)})

            threading.Thread(target=work, daemon=True).start()
            return {"ok": True, "done": False, "started": True}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_convert_status(self, payload=None):
        """How the conversion is going: {state: working|done|failed, line, bik}."""
        c = getattr(self, "_conv", None) or {}
        out = {"ok": True, "state": c.get("state") or "idle", "line": c.get("line") or ""}
        if c.get("bik"):
            out["bik"] = c["bik"]
            info = c.get("info") or {}
            out["frames"] = info.get("frames")
            out["w"], out["h"] = info.get("w"), info.get("h")
            out["mb"] = round((info.get("bytes") or 0) / 1e6, 1)
        return out

    def le_zone_info(self, payload=None):
        """What this scene can do with trigger zones: how many boxes it has left, and what a zone
        can be pointed at."""
        try:
            import triggers as TG
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            import level_editor as LE
            hosts = TG.hosts(z)
            # The scene's own placed enemies decide which squads are worth offering: the donor
            # level's thirty do nothing in a custom scene.
            doc, _dirty = LE.working_doc(z, self._terrain_prim())
            return {"ok": True, "boxes": len(hosts),
                    "targets": TG.target_catalogue(z, placed=doc.get("placed") or []),
                    "default_size": TG.DEFAULT_SIZE}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_water_materials(self, payload=None):
        try:
            import water as WT
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            return {"ok": True, "materials": WT.water_materials(z)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_grass_kinds(self, payload=None):
        """Every grass the game ships, this scene's own first, each with its blade texture."""
        try:
            import scatter as SC
            import asset_library as AL
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
            zips = sorted(ism._level_zips_in(root))
            cache = os.path.join(self._assets_dir(), "ground_palette")
            kinds = SC.grass_kinds(z, zips, cache)
            stem = os.path.splitext(os.path.basename(z))[0]
            _prm, mat, _tex = AL._level_blobs(z)
            out = []
            for k in kinds:
                row = {kk: k[kk] for kk in ("name", "material") if kk in k}
                row["local"] = bool(k.get("local"))
                try:
                    if k.get("local"):
                        row["tex"] = self._ground_thumb({"name": k["name"], "level": stem,
                                                         "index": AL.material_by_name(mat, k["material"])})
                    else:
                        row["tex"] = self._ground_thumb({"name": k["name"], "level": k["level"],
                                                         "index": k["index"]})
                except Exception:
                    row["tex"] = None
                out.append(row)
            return {"ok": True, "kinds": out}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_link_enemy(self, payload=None):
        """Put an enemy on a patrol route ({id, route}) or take it off (route null)."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            p = payload or {}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            placed = [dict(x) for x in (doc.get("placed") or [])]
            hit = next((x for x in placed if x.get("id") == (p.get("id") or "").strip()), None)
            if not hit or not hit.get("enemy"):
                return {"ok": False, "error": "That enemy is not in this scene."}
            routes = {r["id"] for r in LE.terrain_routes(doc.get("terrain"))}
            rid = p.get("route")
            if rid and rid not in routes:
                return {"ok": False, "error": "That route is not in this scene."}
            if rid:
                hit["route"] = rid
            else:
                hit.pop("route", None)
            hit.pop("patrol_squad", None)
            LE.edit_draft(z, self._terrain_prim(), placed=placed)
            return {"ok": True, "route": rid or None}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_set_ground(self, payload=None):
        """Choose the terrain's base ground texture (a catalogue entry). Applied on build."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No scene open."}
            p = payload or {}
            e = p.get("entry") or {}
            tint = p.get("tint")
            if not e.get("name") and not tint and not isinstance(p.get("uv"), dict):
                return {"ok": False, "error": "No texture chosen."}
            doc, _d = LE.working_doc(z, self._terrain_prim())
            tr = dict(doc.get("terrain") or {})
            if not tr:
                return {"ok": False, "error": "This scene has no terrain."}
            if e.get("name"):
                tr["ground"] = {k: e[k] for k in ("name", "level", "index", "txid", "tint", "custom", "kinds") if k in e}
                tr.pop("tint", None)                # a new ground starts from its own default
            if tint and len(tint) == 3:
                tr["tint"] = [max(0, min(255, int(v))) for v in tint]
            uv = p.get("uv")
            if isinstance(uv, dict):
                tr["uv"] = {"rot": float(uv.get("rot") or 0) % 360.0,
                            "tile": max(25.0, min(20000.0, float(uv.get("tile") or LE.DEFAULT_TILE_UNITS)))}
            if not tr.get("heights"):
                tr["heights"] = LE.flat_heights(tr.get("h") or 0.0, int(tr.get("cells") or LE.TERRAIN_CELLS))
                tr["cells"] = int(tr.get("cells") or LE.TERRAIN_CELLS)
            LE.edit_draft(z, self._terrain_prim(), terrain=tr)
            return {"ok": True, "ground": tr.get("ground"), "tint": LE.terrain_tint(tr)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_terrain_defaults(self, payload=None):
        """What a fresh sculpt starts from: grid size and the flat height."""
        try:
            import level_editor as LE
            cells = LE.TERRAIN_CELLS
            try:
                z, err = self._active_scene()
                if z and not err:
                    doc, _d = LE.working_doc(z, self._terrain_prim())
                    tr = doc.get("terrain") or {}
                    if tr.get("w") and tr.get("d"):
                        cells = int(tr.get("cells") or 0) or LE.terrain_cells_for(tr["w"], tr["d"])
                        cells = max(cells, LE.terrain_cells_for(tr["w"], tr["d"]))
            except Exception:
                pass
            return {"ok": True, "cells": cells, "thickness": LE.TERRAIN_THICKNESS}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def le_palette(self, payload=None):
        """What the palette offers: the placeable contents of the open scene's own files.

        A PrimId is an index into ONE level's .prm, so a palette gathered from other levels would
        be meaningless -- prim 8283 names a different mesh in every file.
        """
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No level open."}
            p = payload or {}
            return dict({"ok": True},
                        **LE.scene_palette(z, p.get("q") or "", int(p.get("limit") or 4000)))
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_scene_restore(self, payload=None):
        """Undo every edit: put the level back to how it was when the editor first touched it."""
        try:
            import level_editor as LE
            z, err = self._active_scene()
            if err or not z:
                return {"ok": False, "error": err or "No level open."}
            LE.restore(z)
            doc = LE.sidecar_path(z)
            if os.path.exists(doc):
                os.remove(doc)               # rediscovered from the restored level on next open
            return {"ok": True}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def le_library(self):
        """Catalogue every placeable mesh and named entity in every level into `entity library/`.
        Cached to a folder because the scan reads each level's .prm, which run to tens of MB."""
        try:
            import level_editor as LE
            root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
            if not (root and os.path.isdir(root)):
                return {"ok": False, "error": "Set a valid game path first."}
            zips = ism._level_zips_in(root)
            if not zips:
                return {"ok": False, "error": "No level files found."}
            out_dir = _entity_library_dir()
            return dict({"ok": True}, **LE.build_library(sorted(zips), out_dir))
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def export_level_textures(self, payload=None):
        """Write every texture in one level's .TEX to `exported level textures/<level>/` as PNG."""
        import zipfile
        import extract_game_assets as X
        lid = (payload or {}).get("id") or ""
        if not lid:
            return {"ok": False, "error": "No level given."}
        root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
        zpath = next((z for z in X._level_zips(root)
                      if os.path.splitext(os.path.basename(z))[0] == lid), None)
        if not zpath:
            return {"ok": False, "error": f"Level not found: {lid}"}
        out_dir = os.path.join(_exported_tex_dir(), lid)
        os.makedirs(out_dir, exist_ok=True)
        try:
            with zipfile.ZipFile(zpath) as z:
                member = next((n for n in z.namelist() if n.upper().endswith(".TEX")), None)
                if not member:
                    return {"ok": False, "error": "That level has no .TEX file."}
                tex = z.read(member)
            manifest = []
            # extract_textures_all covers every stored format; the older extract_textures scans for
            # the DXT1 magic alone and so misses over half of a level's textures.
            n = X.extract_textures_all(tex, out_dir, set(), manifest)
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}
        return {"ok": True, "count": (n if isinstance(n, int) else len(manifest)),
                "dir": out_dir, "level": lid}

    def export_all_levels(self, payload=None):
        """Every texture in the GAME, once each, into `exported level textures/All levels/`.

        Textures repeat heavily across levels (the All_Levels archives are shared), so the levels are
        walked with ONE `seen` set: the extractor skips a name it has already written, so sharing
        that set turns per-level dedup into game-wide dedup. A level that fails to read is skipped
        rather than aborting the run — one bad archive shouldn't cost you the other twenty."""
        import extract_game_assets as X
        if _exall["running"]:
            return {"ok": False, "error": "An export is already running."}
        root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
        if not (root and os.path.isdir(root)):
            return {"ok": False, "error": "Set a valid game path first."}
        zips = sorted(X._level_zips(root))
        if not zips:
            return {"ok": False, "error": "No level files found in the game path."}
        out_dir = os.path.join(_exported_tex_dir(), "All levels")
        os.makedirs(out_dir, exist_ok=True)
        _exall.update(running=True, done=0, total=len(zips), current="", count=0,
                      dir=out_dir, error=None, finished=False)

        def work():
            import zipfile
            seen, manifest, failed = set(), [], []
            try:
                for z in zips:
                    lid = os.path.splitext(os.path.basename(z))[0]
                    _exall["current"] = lid
                    try:
                        with zipfile.ZipFile(z) as zf:
                            member = next((n for n in zf.namelist()
                                           if n.upper().endswith(".TEX")), None)
                            if member:
                                before = len(manifest)
                                X.extract_textures_all(zf.read(member), out_dir, seen, manifest)
                                for m in manifest[before:]:
                                    m["level"] = lid
                    except Exception:
                        failed.append(lid)
                    _exall["done"] += 1
                    _exall["count"] = len(manifest)
                with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
                    json.dump({"textures": manifest, "levels": len(zips), "skipped": failed},
                              f, indent=1)
                _exall["current"] = "done"
            except Exception as e:
                traceback.print_exc()
                _exall["error"] = str(e)
            finally:
                _exall["running"] = False
                _exall["finished"] = True

        threading.Thread(target=work, daemon=True).start()
        return {"ok": True, "dir": out_dir, "total": len(zips)}

    def export_all_progress(self):
        return dict(_exall)

    def open_exported_textures(self, payload=None):
        d = (payload or {}).get("dir") or _exported_tex_dir()
        os.makedirs(d, exist_ok=True)
        try:
            os.startfile(d)                      # noqa: S606 - opening a folder for the user
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_settings(self):
        s = ism.load_studio_settings()
        gp = (s.get("game_path") or "").strip()
        lp = (s.get("mod_launcher_path") or "").strip()
        mf = (s.get("mod_folder") or "").strip()
        tc, mc = _asset_counts()
        return {"game_path": gp,
                "game_valid": ism.is_valid_game(gp),
                "texture_count": tc, "model_count": mc,
                "mod_launcher_path": lp,
                "launcher_valid": bool(lp and os.path.isdir(lp)),
                "mod_folder": mf,
                "author_name": _author_name(s),
                "home": ism.studio_home()}

    def set_author_name(self, payload=None):
        """Remember the author used on the last export, so the next mod starts with it filled in."""
        s = ism.load_studio_settings()
        s["author_name"] = ((payload or {}).get("name") or "").strip()[:64]
        ism.save_studio_settings(s)
        return {"ok": True, "name": s["author_name"]}

    def extract_assets(self, payload=None):
        """Kick off a background extraction of every supported model (->OBJ) and texture (->PNG)
        from the game data. Reads the imported level zips if present, else straight from the game
        path. Returns immediately; poll extract_progress()."""
        if _extract["running"]:
            return {"ok": True, "already": True}
        root = ism.game_assets_dir() if ism.game_assets_ready() else ism.studio_game_path()
        if not (root and os.path.isdir(root) and ism._level_zips_in(root)):
            return {"ok": False, "error": "No game data found — set a valid game path first."}
        threading.Thread(target=self._extract_worker, args=(root,), daemon=True).start()
        return {"ok": True, "started": True}

    def _extract_worker(self, root):
        import extract_game_assets as X
        _extract.update(running=True, done=0, total=len(X._level_zips(root)),
                        current="starting…", result=None, error=None)
        try:
            def cb(msg):
                _extract["current"] = msg
                _extract["done"] = min(_extract["done"] + 1, _extract["total"])
            # Only the current supported subjects — not the whole game library.
            _extract["result"] = X.extract_all(root, ism.game_assets_dir(), cb=cb, subjects_only=True)
            _extract["current"] = "done"
        except Exception as e:
            traceback.print_exc()
            _extract["error"] = str(e)
        finally:
            _extract["running"] = False

    def extract_progress(self):
        return dict(_extract)

    def build_subjects(self):
        """Extract the subjects from the player's game into game assets/subjects.json (what Install
        runs). The recipe (chunk ids + transforms) ships; the geometry/textures come from the game."""
        gp = ism.studio_game_path()
        if not ism.is_valid_game(gp):
            return {"ok": False, "error": "Set a valid game path first (ninja.exe not found)."}
        try:
            import generate_subjects as GS
            os.makedirs(ism.game_assets_dir(), exist_ok=True)
            GS.build(_subjects_file(), recipe_path=_resource("subjects_recipe.json"), gp=gp)
            return {"ok": True}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def reload_with_subjects(self):
        """Rewrite the temp page WITH the freshly-extracted subjects so a following JS
        location.reload() picks them up. We reload via the browser (not webview.load_url) because
        load_url on WebView2 can drop the pywebview API bridge — which broke the buttons after
        Install. A native reload re-injects the bridge cleanly."""
        try:
            injected_page()   # overwrite the same temp file (fixed name) with subjects included
            return {"ok": True}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def save_settings(self, payload):
        try:
            s = ism.load_studio_settings()
            for k in ("game_path", "mod_launcher_path", "mod_folder"):
                if payload and k in payload:
                    s[k] = (payload.get(k) or "").strip()
            ism.save_studio_settings(s)
            return {"ok": True}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def _pick_folder(self):
        win = webview.windows[0]
        res = win.create_file_dialog(webview.FOLDER_DIALOG)
        if not res:
            return None
        return res[0] if isinstance(res, (list, tuple)) else res

    def browse_game_folder(self):
        try:
            p = self._pick_folder()
            if not p:
                return {"ok": False, "error": "cancelled"}
            return {"ok": True, "path": p, "valid": ism.is_valid_game(p)}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def browse_folder(self):
        """Generic folder picker (mod launcher path / mods folder)."""
        try:
            p = self._pick_folder()
            if not p:
                return {"ok": False, "error": "cancelled"}
            return {"ok": True, "path": p}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def autodetect_game(self):
        p = ism.find_game()
        return {"ok": bool(p), "path": p or "", "valid": ism.is_valid_game(p or "")}

    def autodetect_launcher(self):
        p = ism.find_launcher()
        return {"ok": bool(p), "path": p or ""}

    def import_assets(self, payload=None):
        """Copy the level zips from the game path into the studio's 'game assets' folder."""
        try:
            gp = ((payload or {}).get("game_path") or ism.studio_game_path() or "").strip()
            if not ism.is_valid_game(gp):
                return {"ok": False, "error": "Set a valid game path first (ninja.exe not found)."}
            n = ism.import_game_assets(gp)
            return {"ok": True, "count": n, "assets_dir": ism.game_assets_dir()}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def open_file(self, payload=None):
        """Open dialog for a .mnstudio project; returns its text so the page can restore state."""
        try:
            win = webview.windows[0]
            res = win.create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=False,
                file_types=("Mod Studio project (*.mnstudio)", "All files (*.*)"))
            if not res:
                return {"ok": False, "error": "cancelled"}
            path = res[0] if isinstance(res, (list, tuple)) else res
            with open(path, "r", encoding="utf-8") as f:
                return {"ok": True, "path": path, "text": f.read()}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def save_to(self, payload):
        """payload = {path, text}; write directly to an existing path (Save, no dialog)."""
        try:
            path = payload["path"]
            with open(path, "w", encoding="utf-8") as f:
                f.write(payload.get("text", ""))
            return {"ok": True, "path": path}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def export_file(self, payload):
        """payload = {name, ext, text, directory?}; opens a save dialog and writes text content.
        Mod-project (.mnstudio) saves default to the studio's mods folder so Save As opens there."""
        try:
            name = payload.get("name", "export")
            ext = payload.get("ext", "txt")
            directory = payload.get("directory") or ""
            if not directory and ext == "mnstudio":
                directory = ism.mod_projects_dir()
            win = webview.windows[0]
            path = win.create_file_dialog(webview.SAVE_DIALOG, directory=directory,
                                          save_filename=name + "." + ext,
                                          file_types=(ext.upper() + " file (*." + ext + ")", "All files (*.*)"))
            if not path:
                return {"ok": False, "error": "cancelled"}
            if isinstance(path, (list, tuple)):
                path = path[0]
            with open(path, "w", encoding="utf-8") as f:
                f.write(payload.get("text", ""))
            return {"ok": True, "path": path}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def export_texture(self, payload):
        """payload = {name, dataURI}; opens a save dialog and writes the PNG."""
        try:
            import base64
            name = payload.get("name", "texture")
            win = webview.windows[0]
            path = win.create_file_dialog(webview.SAVE_DIALOG, save_filename=name + ".png",
                                          file_types=("PNG image (*.png)",))
            if not path:
                return {"ok": False, "error": "cancelled"}
            if isinstance(path, (list, tuple)):
                path = path[0]
            with open(path, "wb") as f:
                f.write(base64.b64decode(payload["dataURI"].split(",", 1)[1]))
            return {"ok": True, "path": path}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    # -- updating ---------------------------------------------------------------------------------
    # The studio ships as ONE self-contained exe, so an update is: replace that file, and nothing
    # else. Everything beside it -- levels/, mods/, the entity catalogue, the extracted game assets,
    # the settings -- is the user's. app_update enforces that from a skeleton rather than from care.

    def _app_update(self):
        import app_update
        return app_update

    def update_status(self, payload=None):
        """Current version, where an update would come from, and anything left to tidy."""
        try:
            U = self._app_update()
            home = ism.studio_home()
            st = ism.load_studio_settings()
            swept = U.sweep_retired(home, "studio")
            sk = U.read_skeleton(home, "studio")
            return {"ok": True, "version": STUDIO_VERSION, "dir": home,
                    "recorded": sorted(sk["files"]), "recorded_version": sk["version"],
                    "swept": swept,
                    "version_url": (st.get("studio_version_url") or "").strip(),
                    "zip_url": (st.get("studio_update_url") or "").strip(),
                    # with no hand-set links the studio updates from its GameBanana page, so the
                    # download button is always available
                    "page": (st.get("studio_gamebanana_page") or "").strip() or STUDIO_GAMEBANANA_PAGE,
                    "can_download": True}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    def update_set_urls(self, payload=None):
        """Remember where to look for updates: a version file and a direct link to the zip."""
        try:
            p = payload or {}
            st = ism.load_studio_settings()
            for key, val in (("studio_version_url", p.get("version_url")),
                             ("studio_update_url", p.get("zip_url")),
                             ("studio_gamebanana_page", p.get("page"))):
                if val is not None:
                    st[key] = str(val).strip()
            ism.save_studio_settings(st)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_check(self, payload=None):
        """Is there a newer release? Nothing is downloaded and nothing on disk changes.

        GameBanana is asked first because that is where releases actually appear; a version link set
        by hand overrides it, which is what a test build or a hand-hosted release uses.
        """
        try:
            U = self._app_update()
            st = ism.load_studio_settings()
            url = ((payload or {}).get("version_url") or (st.get("studio_version_url") or "")).strip()
            if url:
                txt = U.fetch_text(url)
                latest = txt.split()[0] if txt else ""
                return {"ok": True, "latest": latest, "current": STUDIO_VERSION, "source": "link",
                        "newer": bool(latest) and U.is_newer(latest, STUDIO_VERSION)}
            page = (st.get("studio_gamebanana_page") or "").strip() or STUDIO_GAMEBANANA_PAGE
            gb = U.gamebanana_latest(page, name_hint=STUDIO_FILE_HINT)
            best = gb.get("latest") or {}
            latest = best.get("version") or ""
            return {"ok": True, "latest": latest or STUDIO_VERSION, "current": STUDIO_VERSION,
                    "source": "gamebanana", "page": gb.get("page"), "file": best.get("file"),
                    "newer": bool(latest) and U.is_newer(latest, STUDIO_VERSION)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_plan_file(self, payload=None):
        """Pick an update zip and report EXACTLY what it would change. Nothing is written."""
        try:
            U = self._app_update()
            path = ((payload or {}).get("path") or "").strip()
            if not path:
                win = webview.windows[0]
                res = win.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False,
                                             file_types=("Update package (*.zip)",
                                                         "All files (*.*)"))
                if not res:
                    return {"ok": False, "cancelled": True}
                path = res[0] if isinstance(res, (list, tuple)) else res
            return {"ok": True, "plan": U.plan(ism.studio_home(), "studio", path), "path": path}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_plan_url(self, payload=None):
        """Download the update and report what it would change -- still without changing anything.

        A GameBanana download is checked against the size and MD5 the page reports BEFORE it is
        unpacked, so a truncated or corrupted download is rejected here rather than discovered
        after the exe has been replaced.
        """
        try:
            U = self._app_update()
            st = ism.load_studio_settings()
            url = ((payload or {}).get("zip_url") or (st.get("studio_update_url") or "")).strip()
            size = md5 = None
            if not url:
                page = (st.get("studio_gamebanana_page") or "").strip() or STUDIO_GAMEBANANA_PAGE
                best = (U.gamebanana_latest(page, name_hint=STUDIO_FILE_HINT).get("latest") or {})
                url, size, md5 = best.get("url"), best.get("size"), best.get("md5")
                if not url:
                    return {"ok": False, "no_url": True,
                            "error": "No downloadable release found on the studio's GameBanana page."}
            path = U.download(url, expect_size=size, expect_md5=md5)
            return {"ok": True, "plan": U.plan(ism.studio_home(), "studio", path), "path": path}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_apply(self, payload=None):
        """Install a package whose plan has already been shown and accepted."""
        try:
            U = self._app_update()
            path = ((payload or {}).get("path") or "").strip()
            if not path or not os.path.isfile(path):
                return {"ok": False, "error": "That update file is no longer there."}
            res = U.apply(ism.studio_home(), "studio", path)
            if res.get("rejected"):
                return {"ok": False, "error": res["rejected"], "plan": res}
            return {"ok": not res["errors"], "plan": res,
                    "error": "; ".join("%s: %s" % (e["path"], e["error"]) for e in res["errors"]),
                    "restart": bool(res["retired"])}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}


def main():
    try:
        import level_editor as LE
        _startup_drafts.extend(sc["name"] for sc in Api()._unsaved())
        if _startup_drafts:
            print("unsaved work found from a previous session: %s" % ", ".join(_startup_drafts))
    except Exception:
        traceback.print_exc()
    # The studio opens EMPTY. A working level is a 39 MB cache built from a document, and the
    # document lives in the mod project -- so last session's levels are cleared on the way in and
    # come back when their mod is opened. The exception is work that was never saved: that is kept
    # exactly as it was, which is what the recovery prompt then offers back.
    try:
        import level_editor as LE
        _api = Api()
        keep = {n.lower() for n in _startup_drafts}
        cleared = 0
        for sc in LE.list_scenes(_api._store_dir()):
            if sc["name"].lower() in keep:
                continue
            LE.delete_scene_files(sc["path"])
            cleared += 1
        if cleared:
            print("cleared %d working level(s) from the last session" % cleared)
        st = ism.load_studio_settings()
        if st.get("editor_scene") and not os.path.isfile(st["editor_scene"]):
            st["editor_scene"] = ""
            ism.save_studio_settings(st)
    except Exception:
        traceback.print_exc()
    # A level staged for a play session is meant to be temporary. If the studio was closed while the
    # game was still running, its watcher never got to clean up -- so sweep on the way in too.
    try:
        n = Api()._unstage_all()
        if n:
            print("removed %d staged level file(s) left from a previous session" % n)
    except Exception:
        traceback.print_exc()
    # The skeleton: which files beside the exe are the studio's own. Written on the way in so the
    # FIRST update has a record to clean against, and so the previous version's exe -- moved aside
    # rather than overwritten, because Windows locks a running one -- is swept up now that this
    # process is the new one.
    try:
        import app_update
        home = ism.studio_home()
        app_update.seed_skeleton(home, "studio", STUDIO_VERSION)
        for gone in app_update.sweep_retired(home, "studio"):
            print("removed the previous version's %s" % gone)
    except Exception:
        traceback.print_exc()
    if not os.path.isfile(html_path()):
        raise SystemExit(f"mod_studio.html not found: {html_path()}")
    api = Api()
    win = webview.create_window(
        "Mini Ninjas Mod Studio", url=injected_page(), js_api=api,
        width=1500, height=940, min_size=(1100, 700),
    )

    def _on_closing():
        """Hold the window open until unsaved scene work has been answered for.

        The first attempt asked with a native message box from inside this handler. It never
        appeared -- the close went through with the scene neither saved nor discarded, which is
        exactly what an exception in here looks like, and nothing is visible to say so in a windowed
        build. So the question is put to the PAGE instead, using the same in-page dialog the rest of
        the editor uses, and the close is cancelled until the answer comes back.

        If the process dies without answering, the scene is left exactly as it was -- which is what
        makes crash recovery work.
        """
        if getattr(api, "_closing_ok", False):
            return True
        try:
            pending = api._unsaved()           # only levels that really differ from their save
            if not pending:
                return True
            if getattr(api, "_asking_close", False):
                return False                   # already asking; do not stack dialogs
            api._asking_close = True
            names = json.dumps([sc["name"] for sc in pending])

            # OFF the UI thread. evaluate_js is synchronous and marshals to the UI thread -- calling
            # it from inside the closing handler, which IS the UI thread, deadlocks: the window
            # renders the dialog and then stops responding to it. Handing it to a worker lets this
            # handler return, the close cancel take effect, and the page stay interactive.
            def _ask():
                try:
                    win.evaluate_js("window.__askCloseSave && window.__askCloseSave(%s)" % names)
                except Exception:
                    traceback.print_exc()
                    api._asking_close = False
            threading.Thread(target=_ask, daemon=True).start()
            return False                       # keep the window open; the page will close it
        except Exception:
            traceback.print_exc()
            return True                        # never trap the user in a window we cannot close

    win.events.closing += _on_closing
    webview.start(debug=True)


if __name__ == "__main__":
    # ⚠ The `--mp-server` self-host relay USED TO BE HERE. It is gone with the rest of the
    # server management: the session server is `mini ninjas server\MiniNinjasServer.exe`, which has
    # its own window, and a mod editor that can still quietly be a server is the thing that was
    # asked to go away.
    # What this build includes, for the release script to CHECK rather than assume. A release that
    # quietly still carries an unfinished feature is the failure mode worth spending two lines on.
    if "--print-features" in sys.argv[1:]:
        print("studio %s servers=%s" % (STUDIO_VERSION, bool(FEATURE_SERVERS)))
        sys.exit(0)
    main()
