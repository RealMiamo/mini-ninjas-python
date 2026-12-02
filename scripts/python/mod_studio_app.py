"""Mini Ninjas Mod Studio — desktop shell (pywebview, same stack as the Magic Mod Launcher).

Hosts mini ninjas model viewer/mod_studio.html in a WebView2 window and exposes a Python API
so the studio's Export button builds a functional launcher mod directly (via import_studio_mod).

Run from source:  python Tools/mod_studio_app.py
Build exe:        see build command in Tools/import_studio_mod.py history / ask Claude
"""
import os, sys, traceback, threading, json

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS_DIR)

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


def _asset_counts():
    ga = ism.game_assets_dir()

    def cnt(sub, ext):
        d = os.path.join(ga, sub)
        return len([f for f in os.listdir(d) if f.lower().endswith(ext)]) if os.path.isdir(d) else 0
    return cnt("textures", ".png"), cnt("models", ".obj")


class Api:
    def export_mod(self, payload):
        """payload = {manifest, meshes?, textures?, console_script?} from the studio page.
        Writes a small declarative mod (intent + assets); the launcher bakes it at install."""
        try:
            out = save_declarative(payload)
            return {"ok": True, "path": out}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": str(e)}

    # ── Settings: game path + game assets ────────────────────────────────────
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
                "home": ism.studio_home()}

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


def main():
    if not os.path.isfile(html_path()):
        raise SystemExit(f"mod_studio.html not found: {html_path()}")
    webview.create_window(
        "Mini Ninjas Mod Studio", url=injected_page(), js_api=Api(),
        width=1500, height=940, min_size=(1100, 700),
    )
    webview.start()


if __name__ == "__main__":
    main()
