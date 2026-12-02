"""Cut a Mod Studio RELEASE: a build without the unfinished bits, and its update package.

    python Tools/make_studio_release.py 1.4
    python Tools/make_studio_release.py 1.4 --keep-servers     (a release WITH the session browser)

What it does, and why each step is there:

* **Builds into a staging folder, never over the dev exe.** The dev exe is what gets tested all day;
  a release build dropping on top of it would silently take the dev features away.
* **Turns the session browser off** by rewriting `src/build_flags.py`, and puts the file back
  afterwards whatever happens -- so the dev build is always the full one. A release with a
  half-working multiplayer button is worse than a release without the button.
* **Packages with Tools/make_update_package.py**, which writes the `skeleton.json` that makes the
  zip installable: it names the files the new version owns, and therefore which of the old
  version's files may be removed.
* **Checks the built exe** really is the release shape (flag off, version right) before packaging,
  because the failure mode otherwise is a release that quietly still has the feature in it.
"""
from __future__ import annotations

import argparse
import io
import os
import shutil
import subprocess
import sys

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
STUDIO = os.path.join(ROOT, "mini ninjas model viewer")
SRC = os.path.join(STUDIO, "dev", "src")
FLAGS = os.path.join(SRC, "build_flags.py")
RELEASES = os.path.join(STUDIO, "released versions")
STAGE = os.path.join(RELEASES, "_staging")
EXE_NAME = "Mini Ninjas Mod Studio.exe"


def write_flags(servers: bool) -> None:
    io.open(FLAGS, "w", encoding="utf-8").write(
        '"""What this BUILD includes. Rewritten by Tools/make_studio_release.py, which puts it '
        "back\nafterwards, so the dev build is always the full one.\n\n"
        "SERVERS -- the session browser and host panel (Tools/mp). Off in a release while it is "
        "unfinished:\na half-working multiplayer button in a published tool is worse than no "
        'button.\n"""\nSERVERS = %s\n' % ("True" if servers else "False"))


def studio_version() -> str:
    txt = io.open(os.path.join(SRC, "mod_studio_app.py"), encoding="utf-8").read()
    for line in txt.splitlines():
        if line.startswith("STUDIO_VERSION"):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("version", help="the version being released, e.g. 1.4")
    ap.add_argument("--keep-servers", action="store_true",
                    help="leave the session browser IN this release")
    ap.add_argument("--notes", default="", help="release notes for skeleton.json")
    ap.add_argument("--no-package", action="store_true", help="build only, do not zip")
    args = ap.parse_args(argv)

    declared = studio_version()
    if declared != args.version:
        print("STUDIO_VERSION is %r but you asked for %r -- set them the same first."
              % (declared, args.version))
        return 1

    want_servers = bool(args.keep_servers)
    print("Mod Studio %s release: session browser %s"
          % (args.version, "INCLUDED" if want_servers else "left out"))
    had = io.open(FLAGS, encoding="utf-8").read() if os.path.isfile(FLAGS) else None
    os.makedirs(STAGE, exist_ok=True)
    try:
        write_flags(want_servers)
        cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm",
               "--distpath", STAGE, "--workpath", os.path.join(SRC, "build_release"),
               "mod_studio.spec"]
        print("building...")
        r = subprocess.run(cmd, cwd=SRC, capture_output=True, text=True)
        if r.returncode != 0:
            print(r.stdout[-2000:])
            print(r.stderr[-2000:])
            return 1
    finally:
        if had is not None:
            io.open(FLAGS, "w", encoding="utf-8").write(had)       # the dev build stays full
            print("build_flags.py restored (dev build keeps every feature)")

    exe = os.path.join(STAGE, EXE_NAME)
    if not os.path.isfile(exe):
        print("the build produced no exe at %s" % exe)
        return 1

    # ⚠ Ship the README too. A package says which files the new version OWNS, and the installer
    # removes what the old version owned and the new one does not -- so an exe-only package DELETES
    # the README.txt that 1.3 installed. Measured against a copy of the 1.3 install before this was
    # here. Anything else the studio owns and the dev folder has goes the same way.
    extras = []
    for name in ("README.txt",):
        src_file = os.path.join(STUDIO, "dev", name)
        if os.path.isfile(src_file):
            shutil.copy2(src_file, os.path.join(STAGE, name))
            extras.append(name)
    help_dir = os.path.join(STUDIO, "dev", "help")
    if os.path.isdir(help_dir):
        dst_help = os.path.join(STAGE, "help")
        shutil.rmtree(dst_help, ignore_errors=True)
        shutil.copytree(help_dir, dst_help)
        for base, _d, files in os.walk(dst_help):
            for f in files:
                extras.append(os.path.relpath(os.path.join(base, f), STAGE).replace("\\", "/"))
    if extras:
        print("  shipping alongside the exe: %s" % ", ".join(extras))

    # ...and prove the exe is the shape we asked for, rather than trusting the build
    try:
        from PyInstaller.archive.readers import CArchiveReader
        a = CArchiveReader(exe)
        page = a.extract("mod_studio.html")
        if isinstance(page, tuple):
            page = page[1]
        html = page.decode("utf-8", "replace")
        has_panel = 'id="mpov"' in html
        print("  bundled page carries the servers panel: %s" % has_panel)
        print("  (the panel markup is harmless; what matters is the FLAG, checked next)")
    except Exception as e:
        print("  could not inspect the exe: %s" % e)

    probe = subprocess.run([exe, "--print-features"], capture_output=True, text=True, timeout=120)
    out = (probe.stdout or "") + (probe.stderr or "")
    if out.strip():
        print("  exe reports: %s" % out.strip().splitlines()[0])
        if ("servers=False" in out) != (not want_servers):
            print("  the exe's own report disagrees with what was asked -- stopping.")
            return 1

    if args.no_package:
        print("\nbuilt: %s" % exe)
        return 0

    pkg = [sys.executable, os.path.join(ROOT, "Tools", "make_update_package.py"),
           "studio", args.version, "--from", STAGE]
    for name in extras:
        pkg += ["--add", name]
    if args.notes:
        pkg += ["--notes", args.notes]
    print("packaging...")
    r = subprocess.run(pkg, capture_output=True, text=True)
    print(r.stdout.strip() or r.stderr.strip())
    if r.returncode:
        return r.returncode

    # And lay the release out the way every previous one is: a folder under "released versions"
    # plus a FOLDER-WRAPPED zip. read_package strips that prefix, so the one zip serves both as
    # the hand extraction and as the in-app update.
    import zipfile
    built = os.path.join(ROOT, "Temp", "updates", "studio_%s.zip" % args.version)
    if not os.path.isfile(built):
        print("packaged, but %s is not where it was expected" % built)
        return 0
    folder_name = "Mini Ninjas Mod Studio V%s" % args.version
    out_dir = os.path.join(RELEASES, folder_name)
    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(out_dir, exist_ok=True)
    with zipfile.ZipFile(built) as z:
        z.extractall(out_dir)
    wrapped = os.path.join(RELEASES, folder_name + ".zip")
    with zipfile.ZipFile(wrapped, "w", zipfile.ZIP_DEFLATED) as z:
        for base, _d, files in os.walk(out_dir):
            for f in sorted(files):
                full = os.path.join(base, f)
                z.write(full, "%s/%s" % (folder_name, os.path.relpath(full, out_dir)
                                         .replace("\\", "/")))
    print("release folder: %s" % out_dir)
    print("release zip   : %s (%.1f MB, folder-wrapped)"
          % (wrapped, os.path.getsize(wrapped) / 1e6))
    return 0


if __name__ == "__main__":
    sys.exit(main())
