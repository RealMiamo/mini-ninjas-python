"""Build an update package for the Magic Mod Launcher or the Mod Studio.

    python Tools/make_update_package.py studio 1.2
    python Tools/make_update_package.py launcher 2.0 --add runtime/dev_console.js --notes "..."

The zip holds the files plus `skeleton.json`, which is what makes it installable: it tells the
installed app which files the new version owns, and therefore which of the old version's files are
safe to remove. Without it a package is refused rather than guessed at.

BY DEFAULT ONLY THE EXECUTABLE IS SHIPPED. That is not a shortcut -- both apps carry their payloads
inside the exe and write them out on start (the launcher's runtime/ hooks, the studio's whole UI), so
the exe is the release. Extra files are opt-in with --add precisely because an owned FOLDER can also
hold files the user put there, and sweeping a folder into a release would ship someone's own
background image or notes to everybody.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app_update as U
def _app_dir(name):
    """Locate an app folder ("magic mod launcher", "mini ninjas model viewer", "mini ninjas
    server") whichever layout this checkout uses: <root>/apps/{python,csharp}/<name> after the
    reorg, <root>/<name> before it. WALKS UP instead of counting levels, because the shared scripts
    moved from <root>/Tools to <root>/scripts/python and every hand-written relative path to an app
    was therefore one level short."""
    import os as _os
    d = _os.path.dirname(_os.path.abspath(__file__))
    for _ in range(8):
        for mid in (("apps", "python"), ("apps", "csharp"), ()):
            cand = _os.path.join(d, *mid, name)
            if _os.path.isdir(cand):
                return cand
        p = _os.path.dirname(d)
        if p == d:
            break
        d = p
    return _os.path.join(d, name)

def _proj_root():
    """The project root, FOUND not counted: the ancestor holding both apps/ and scripts/.
    ⚠ This used to be dirname(dirname(__file__)), which was correct while this file lived in
    <root>/Tools. It now lives in <root>/scripts/python, so that expression stops at <root>/scripts
    and every path built on it pointed at nothing. The old expression is the fallback, so a flat
    pre-reorg checkout behaves exactly as before."""
    import os as _o
    d = _o.path.dirname(_o.path.abspath(__file__))
    for _ in range(8):
        if _o.path.isdir(_o.path.join(d, "apps")) and _o.path.isdir(_o.path.join(d, "scripts")):
            return d
        p = _o.path.dirname(d)
        if p == d:
            break
        d = p
    return _o.path.dirname(_o.path.dirname(_o.path.abspath(__file__)))


ROOT = _proj_root()
DEFAULT_DIRS = {
    "launcher": os.path.join(_app_dir("magic mod launcher"), "dev"),
    "studio": os.path.join(_app_dir("mini ninjas model viewer"), "dev"),
}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("app", choices=sorted(U.APPS))
    ap.add_argument("version")
    ap.add_argument("--from", dest="src", default=None,
                    help="the app folder to build from (default: this repo's dev folder)")
    ap.add_argument("--out", default=None, help="where to write the zip")
    ap.add_argument("--add", action="append", default=[],
                    help="another file to ship, relative to the app folder (repeatable)")
    ap.add_argument("--add-dir", action="append", default=[], dest="add_dir",
                    help="ship every file under this owned folder (repeatable). Use for runtime/ "
                         "or changelog/ in a full release zip; remember that an owned folder can "
                         "also hold files the USER put there, so check what it sweeps up.")
    ap.add_argument("--folder", default=None,
                    help="wrap everything in this folder inside the zip, the way the published "
                         "releases are laid out. The installer strips it, so one zip serves both "
                         "a hand extraction and the updater.")
    ap.add_argument("--notes", default="", help="one line shown in the install plan")
    a = ap.parse_args(argv)

    src = a.src or DEFAULT_DIRS[a.app]
    exe = U.APPS[a.app]["exe"]
    files = [exe] + [U._norm(x) for x in a.add]
    for d in a.add_dir:
        base = os.path.join(src, d)
        if not os.path.isdir(base):
            ap.error("not a folder in %s: %s" % (src, d))
        for root, dirs, fs in os.walk(base):
            dirs[:] = [x for x in dirs if x != "__pycache__"]
            for fn in sorted(fs):
                # Never ship working files. A first run of this swept runtime/dev_console.log,
                # runtime/hooks.log and a dev-only patch script into a release -- logs are the
                # user's machine talking about itself, and they do not belong in anyone's download.
                if fn.lower().endswith((".log", ".part", ".old", ".tmp", ".bak")):
                    continue
                files.append(U._norm(os.path.relpath(os.path.join(root, fn), src)))
    files = list(dict.fromkeys(files))
    missing = [f for f in files if not os.path.isfile(os.path.join(src, f))]
    if missing:
        ap.error("not in %s: %s" % (src, ", ".join(missing)))

    out = a.out or os.path.join(ROOT, "Temp", "updates",
                                "%s_%s.zip" % (a.app, a.version.replace(" ", "_")))
    U.build_package(a.app, a.version, src, files, out, notes=a.notes, folder=a.folder or "")
    print("built %s" % out)
    print("  %.1f MB, %d file(s): %s" % (os.path.getsize(out) / 1048576.0, len(files),
                                         ", ".join(files)))
    # Read it straight back through the installer's own eyes, so a package is never published
    # without having been parsed by the code that will have to install it.
    pkg = U.read_package(out)
    print("  skeleton: app=%s version=%s declared=%d present=%d"
          % (pkg["app"], pkg["version"], len(pkg["files"]), len(pkg["present"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
