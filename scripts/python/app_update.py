"""Updating the Magic Mod Launcher and the Mod Studio in place, without touching anything of yours.

THE RULE, and the only one that matters: an update may add or replace a file the app itself
installed, and may delete a file a PREVIOUS version installed and this one no longer ships. Nothing
else is writable. Not "nothing else should be written" -- nothing else CAN be written, because the
set of removable paths is computed from two records (what is installed, what is arriving) and a path
in neither is never passed to a write or a delete.

That record is the SKELETON. Each app keeps one beside itself:

    launcher_files.json / studio_files.json
    {"app": "studio", "version": "1.1", "files": ["Mini Ninjas Mod Studio.exe", ...]}

and every update zip carries the same shape as `skeleton.json` at its root, listing what the new
version owns. So:

    delete  = installed_skeleton - incoming_skeleton      (ours, dropped by the new version)
    write   = incoming_skeleton                            (ours, arriving)
    keep    = everything else on disk                      (yours, by definition)

A level you sculpted, a mod you exported, your settings, the 15-minute entity catalogue -- none of
them appear in a skeleton, so no amount of version skipping can reach them. On top of that the
PROTECTED list below refuses by name, which is belt and braces: if a release were ever built with a
careless skeleton (say it listed `levels/` because the developer had test levels in their build),
the refusal still stands and the plan says so out loud.

The launcher already kept a record of what it created (`launcher_files.json`, with a per-directory
`dirs` map), for exactly this reason -- to clean up its own leftovers without being told. That record
is read here as-is, so a launcher updating from 1.9 keeps everything it had written down.
"""

import hashlib
import json
import os
import shutil
import sys
import tempfile
import zipfile

SKELETON_IN_ZIP = "skeleton.json"

# Per app: its skeleton file, its own executable, and -- the important part -- WHAT IT OWNS.
#
# `owns` is an ALLOWLIST, matched against the first path segment (so "runtime" covers
# runtime/dev_console.js) or the whole relative path for a single file. An update may only write
# inside it. A deny-list was the first attempt and it was wrong: it has to enumerate everything the
# user might have, so the launcher's list knew nothing about `levels/` and a package aimed at the
# launcher could create one there. An allowlist fails the other way -- a path nobody thought about
# is refused rather than written -- and the test that caught this now covers both apps against both
# apps' user folders.
#
# `add_only` may be written but NEVER deleted: the release notes ship with a build, and from the
# first start they are the user's to edit.
APPS = {
    "launcher": {
        "manifest": "launcher_files.json",
        "exe": "Mini Ninjas Magic Mod Launcher.exe",
        # runtime/ is the Frida payload set, background/ and logo/ are the shipped art, fixes/ is
        # where the SSAO helper is kept. Everything else beside the launcher -- mods/, shaders/,
        # config.json, the save file, the logs -- is the user's and is not in this list.
        # ReadMe.txt as the launcher's release actually spells it. Do NOT add README.txt as
        # well: Windows is case-insensitive, so both spellings resolve to the same file, seeding
        # recorded it twice, and the spelling the package did not carry was then scheduled for
        # deletion -- which would have written the ReadMe and deleted it in the same install.
        # tools/ is the C# overlay and its injector (MiniNinjasOverlay.dll, mninject.exe,
        # mnmods.exe). It MUST be here: without it an update installs the new launcher exe and
        # refuses every file in tools/ as "not part of the launcher", leaving an install with no
        # in-game console, no achievement popup and no overlay at all -- and saying so only in the
        # plan. The interface is an embedded resource in the exe, so there is no ui/ to list.
        # webview2/ is the bundled display engine (Microsoft's Fixed Version WebView2). It MUST be
        # here for the same reason tools/ had to be: without it every one of its ~257 files is
        # refused as "not part of the launcher" and the install ends up with a launcher that cannot
        # open on exactly the PCs the engine was bundled for.
        "owns": {"Mini Ninjas Magic Mod Launcher.exe", "ReadMe.txt", "runtime",
                 "changelog", "background", "logo", "fixes", "tools", "webview2"},
        # ...and add_only, so a later release that does NOT carry the engine cannot delete the copy
        # a user already has. Per-folder delete scoping would mostly cover this, but the engine is
        # the one thing whose removal makes the launcher unopenable, so it is stated outright.
        "add_only": {"changelog", "webview2"},
    },
    "studio": {
        "manifest": "studio_files.json",
        "exe": "Mini Ninjas Mod Studio.exe",
        # The studio is ONE self-contained exe. levels/ is the user's work, "entity catalogue" costs
        # 15 minutes to rebuild, "game assets" is extracted from their install, mods/ is what they
        # exported -- none of it appears here, so none of it is reachable.
        "owns": {"Mini Ninjas Mod Studio.exe", "README.txt", "help"},
        "add_only": set(),
    },
}

# Known user-data paths across BOTH apps, refused whatever the app and whatever its allowlist says.
# Redundant by design: the allowlist already excludes them, and this stands if a future release adds
# something to an allowlist without thinking it through.
# "achievements" is the user's own artwork, dropped in by hand -- the PC game does not ship it and
# no release carries it, so it is listed here to be refused rather than left to the allowlist.
USER_PATHS = {"levels", "mods", "shaders", "entity catalogue", "entity library", "game assets",
              "exported level textures", "src", "ModdedGame", "achievements",
              "config.json", "mod_studio_settings.json", "staged_levels.json",
              "gamebanana_links.json", "shader_presets.json", "shader_presets_index.json",
              "globalUserSaveFile", "launcher_files.json", "studio_files.json"}


def _app(app):
    if app not in APPS:
        raise ValueError("unknown app %r (expected %s)" % (app, " or ".join(sorted(APPS))))
    return APPS[app]


# -- the skeleton ---------------------------------------------------------------------------------

def manifest_path(app_dir, app):
    return os.path.join(app_dir, _app(app)["manifest"])


def read_skeleton(app_dir, app):
    """What this install has recorded owning: {"version": str, "files": set}.

    Two shapes are accepted. The flat `files` list is what this module writes. The launcher's
    existing `dirs` map ({"runtime": ["dev_console.js", ...]}) is read as well, so the record 1.9
    wrote is not lost the first time an update runs -- those files stay deletable by a later version,
    which is the whole point of having written them down.
    """
    out = {"version": "", "files": set()}
    try:
        with open(manifest_path(app_dir, app), encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return out
    if not isinstance(d, dict):
        return out
    out["version"] = str(d.get("version") or "")
    for rel in (d.get("files") or []):
        if isinstance(rel, str):
            out["files"].add(_norm(rel))
    for rel_dir, names in (d.get("dirs") or {}).items():
        for nm in (names or []):
            if isinstance(nm, str):
                out["files"].add(_norm(os.path.join(rel_dir, nm)))
    return out


def write_skeleton(app_dir, app, version, files):
    """Record what is now installed. Keeps any other keys the app put in the same file."""
    p = manifest_path(app_dir, app)
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    d["app"] = app
    d["version"] = str(version)
    d["files"] = sorted(_norm(x) for x in files)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)
    return p


def owned_on_disk(app_dir, app):
    """The app's own NAMED files that exist beside it -- the exe, a shipped README.

    Deliberately does NOT walk the owned directories. The first version did, and the test caught it
    claiming `runtime/my_own_notes.txt` and `changelog/1.9.md`: a file the user had dropped into a
    folder the app owns, and a release note they may have edited. Claimed means deletable by the
    next version, so a walk here would quietly put user files on the chopping block -- the one thing
    this module exists to prevent.

    What lives inside an owned directory is recorded by whoever installed it: the launcher already
    writes down the runtime payloads it unpacks, and an update package declares every file it
    brings. Seeding only has to cover what those two cannot know about, which is the executable
    itself.
    """
    found = []
    for entry in sorted(_app(app)["owns"]):
        p = os.path.join(app_dir, entry)
        if os.path.isfile(p) and not _refusal(app, entry):
            found.append(_norm(entry))
    return sorted(set(found))


def seed_skeleton(app_dir, app, version, force=False):
    """Make sure this install has a skeleton, for the first update to clean against.

    Called at startup. An existing record is EXTENDED, never replaced: the launcher's own 1.9 record
    lists its runtime payloads but not its exe, and losing either half would mean a later version
    could not tidy up after this one. Returns what the record now holds.
    """
    have = read_skeleton(app_dir, app)
    files = sorted(set(have["files"]) | set(owned_on_disk(app_dir, app)))
    # Skip the write only when there is genuinely nothing new to say. The first version returned
    # early whenever a record existed at the same version, which read plausibly and was wrong: the
    # launcher's own 1.9 record lists its runtime payloads and not its exe, so the exe would never
    # have been added and an update could not have replaced it.
    if not force and files == sorted(have["files"]) and have["version"] == str(version):
        return files
    write_skeleton(app_dir, app, version, files)
    return files


def _norm(rel):
    """A path as the skeleton stores it: relative, forward slashes, no trailing slash."""
    return str(rel).replace("\\", "/").strip("/")


def _refusal(app, rel):
    """Why this path may not be written, or None if it may.

    Checked before anything is opened, because the cheapest way to never write outside the app
    folder is to never turn an untrusted string into a path in the first place.
    """
    r = _norm(rel)
    if not r or r in (".", ".."):
        return "empty path"
    if r.startswith("/") or ".." in r.split("/"):
        return "path escapes the app folder"
    if os.path.isabs(r) or (len(r) > 1 and r[1] == ":"):
        return "absolute path"
    if r == SKELETON_IN_ZIP:
        return "the skeleton itself is not installed"
    top = r.split("/")[0]
    if top in USER_PATHS or r in USER_PATHS:
        return "%s is user data" % top
    owns = _app(app)["owns"]
    if r not in owns and top not in owns:
        return "%s is not part of the %s" % (top, app)
    return None


def _delete_refusal(app, rel):
    """Why this path may not be DELETED. Everything a write is refused for, plus the add-only set."""
    why = _refusal(app, rel)
    if why:
        return why
    top = _norm(rel).split("/")[0]
    if top in _app(app)["add_only"]:
        return "%s is yours to keep once it is installed" % top
    return None


# -- reading an update package -------------------------------------------------------------------

def _strip_prefix(names):
    """The single top-level folder a release zip is wrapped in, or ''.

    A zip people also extract by hand is nicer with one folder inside it -- the published 1.9 is
    `Mini Ninjas Magic Mod launcher V.1.9/...`. Accepting that layout means the file uploaded to
    GameBanana can be BOTH the thing a person unzips and the thing the updater installs, instead of
    maintaining two zips that must never drift.
    """
    tops = {n.split("/")[0] for n in names if n and not n.startswith("/")}
    if len(tops) != 1:
        return ""
    only = tops.pop()
    if any(n == only for n in names):      # a single file, not a folder
        return ""
    return only + "/"


def read_package(zip_path):
    """The skeleton an update zip declares: {"app", "version", "files"}.

    An update must say what it is and what it owns. A zip without a skeleton is not installable --
    not because it could not be unpacked, but because without it there is no way to tell which of
    the files already on disk the new version has dropped, and a guess there deletes someone's work.
    """
    with zipfile.ZipFile(zip_path) as z:
        names = [_norm(n) for n in z.namelist()]
        prefix = ""
        entry = next((n for n in names if n.lower() == SKELETON_IN_ZIP), None)
        if entry is None:
            prefix = _strip_prefix(names)
            if prefix:
                entry = next((n for n in names
                              if n.lower() == prefix.lower() + SKELETON_IN_ZIP), None)
        if entry is None:
            raise ValueError("this zip has no %s, so it is not an update package" % SKELETON_IN_ZIP)
        d = json.loads(z.read(entry).decode("utf-8"))
        declared = [_norm(x) for x in (d.get("files") or []) if isinstance(x, str)]
        present = {n[len(prefix):] for n in names if not n.endswith("/") and n.startswith(prefix)}
        return {"app": str(d.get("app") or ""), "version": str(d.get("version") or ""),
                "files": declared, "present": present, "notes": d.get("notes") or "",
                "prefix": prefix}


def version_key(v):
    """Sort versions numerically, so 1.10 lands after 1.9 rather than before it."""
    out = []
    for part in str(v).replace("-", ".").split("."):
        out.append((0, int(part)) if part.isdigit() else (1, 0))
    return tuple(out)


def is_newer(candidate, installed):
    return version_key(candidate) > version_key(installed)


# -- the plan ------------------------------------------------------------------------------------

def plan(app_dir, app, zip_path):
    """What an update WOULD do, without doing any of it.

    This is the thing to read before trusting the updater, and what the test asserts against: every
    path is in exactly one bucket, and `keep` is everything on disk that neither record mentions.
    """
    pkg = read_package(zip_path)
    have = read_skeleton(app_dir, app)
    if pkg["app"] and pkg["app"] != app:
        raise ValueError("this package is for the %s, not the %s" % (pkg["app"], app))

    add, replace, refused, missing = [], [], [], []
    for rel in pkg["files"]:
        why = _refusal(app, rel)
        if why:
            refused.append({"path": rel, "why": why})
            continue
        if rel not in pkg["present"]:
            missing.append(rel)          # declared but not actually in the zip
            continue
        (replace if os.path.exists(os.path.join(app_dir, rel)) else add).append(rel)

    incoming = set(pkg["files"])
    # Case-folded too: on Windows "README.txt" and "ReadMe.txt" are one file, so a package that
    # ships one spelling must never be read as having dropped the other.
    incoming_ci = {x.lower() for x in incoming}
    # Which folders this package actually ships into. A release that carries only the executable
    # says nothing about runtime/, so it must not empty it: those payloads are written by the app
    # itself on start, and an exe-only update would delete all seven and rely on the next launch to
    # put them back. A folder is only in scope for deletions when the package puts something there,
    # so dropping a payload still works -- that release ships its other runtime files alongside.
    scopes = {os.path.dirname(x) for x in pkg["files"]}

    delete, not_deleted = [], []
    for rel in sorted(have["files"] - incoming):
        if rel.lower() in incoming_ci:
            continue                       # same file, different spelling -- it is being replaced
        if os.path.dirname(rel) not in scopes:
            not_deleted.append({"path": rel, "why": "this update ships nothing into %s"
                                % (os.path.dirname(rel) or "the app folder")})
            continue
        why = _delete_refusal(app, rel)
        if why:
            # NOT a fault in the package: a new version simply stopped shipping a release note, and
            # that file is the user's to keep. Recorded so the plan can say so, and nothing more.
            not_deleted.append({"path": rel, "why": why})
            continue
        if os.path.exists(os.path.join(app_dir, rel)):
            delete.append(rel)

    # Everything else that exists beside the app: untouched, and listed so it can be checked.
    touched = set(add) | set(replace) | set(delete)
    keep = []
    for root, dirs, files in os.walk(app_dir):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for fn in files:
            rel = _norm(os.path.relpath(os.path.join(root, fn), app_dir))
            if rel not in touched:
                keep.append(rel)

    return {"app": app, "from": have["version"], "to": pkg["version"], "notes": pkg["notes"],
            "add": sorted(add), "replace": sorted(replace), "delete": delete,
            "refused": refused, "not_deleted": not_deleted,
            "declared_but_absent": missing, "keep": sorted(keep), "zip": zip_path}


# -- applying it ----------------------------------------------------------------------------------

def _running_exe():
    try:
        return os.path.realpath(sys.executable) if getattr(sys, "frozen", False) else None
    except Exception:
        return None


def apply(app_dir, app, zip_path, dry_run=False, on_step=None):
    """Install an update. Returns the plan, with what actually happened recorded on it.

    Order matters. Files are written FIRST, each to a temporary name beside its target and then
    moved into place, so a half-downloaded or half-unpacked update cannot leave a truncated exe
    behind. Deletions come last, once the new version is known to be on disk.
    """
    p = plan(app_dir, app, zip_path)
    p["dry_run"] = bool(dry_run)
    p["written"], p["deleted"], p["errors"], p["retired"] = [], [], [], []
    p["rejected"] = ""
    if p["refused"]:
        # ALL OR NOTHING. A package that asks for something it does not own is not trustworthy for
        # the parts it does own either, so none of it is installed. This also protects the skeleton:
        # the first version of this code wrote the record at the end regardless, so a package whose
        # every path was refused still erased the list of owned files and stamped its own version on
        # the install -- after which a later update could no longer clean up what 1.9 had put there.
        p["rejected"] = ("this package asks to change files that do not belong to the %s: %s"
                         % (app, ", ".join(r["path"] for r in p["refused"][:4])))
        return p
    if not (p["add"] or p["replace"] or p["delete"]):
        p["rejected"] = "this package has nothing to install"
        return p
    if dry_run:
        return p

    exe_now = _running_exe()
    prefix = read_package(zip_path).get("prefix") or ""
    with zipfile.ZipFile(zip_path) as z:
        members = {}
        for n in z.namelist():
            rel = _norm(n)
            if prefix and rel.startswith(prefix):
                rel = rel[len(prefix):]
            members[rel] = n
        for rel in p["add"] + p["replace"]:
            dst = os.path.join(app_dir, rel)
            try:
                os.makedirs(os.path.dirname(dst) or app_dir, exist_ok=True)
                tmp = dst + ".part"
                with z.open(members[rel]) as src, open(tmp, "wb") as out:
                    shutil.copyfileobj(src, out)
                # Windows will not let a running .exe be overwritten, but it WILL let it be
                # renamed. So the live one is moved aside and the new one takes its place; the
                # stale copy is removed on the next start (see sweep_retired).
                if exe_now and os.path.exists(dst) and os.path.realpath(dst) == exe_now:
                    old = dst + ".old"
                    try:
                        if os.path.exists(old):
                            os.remove(old)
                    except OSError:
                        pass
                    os.replace(dst, old)
                    p["retired"].append(_norm(os.path.relpath(old, app_dir)))
                os.replace(tmp, dst)
                p["written"].append(rel)
                if on_step:
                    on_step("installed " + rel)
            except Exception as e:
                p["errors"].append({"path": rel, "error": str(e)})
                try:
                    if os.path.exists(dst + ".part"):
                        os.remove(dst + ".part")
                except OSError:
                    pass

    # Only now, with the new files in place, drop what the new version no longer ships.
    for rel in p["delete"]:
        try:
            os.remove(os.path.join(app_dir, rel))
            p["deleted"].append(rel)
            if on_step:
                on_step("removed " + rel)
        except Exception as e:
            p["errors"].append({"path": rel, "error": str(e)})
    # A directory that is empty because everything in it was ours goes too -- but only then.
    for rel in sorted({os.path.dirname(x) for x in p["delete"] if os.path.dirname(x)},
                      key=len, reverse=True):
        d = os.path.join(app_dir, rel)
        try:
            if os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
        except OSError:
            pass

    # The record is written from what the package declared, not from what happened to succeed: a
    # file that failed to write is still the new version's to own, and the next update must be able
    # to replace it rather than treating it as the user's.
    if not p["errors"]:
        write_skeleton(app_dir, app, p["to"], [x for x in p["add"] + p["replace"]])
    else:
        write_skeleton(app_dir, app, p["from"] or p["to"],
                       sorted(set(read_skeleton(app_dir, app)["files"]) | set(p["written"])))
    return p


def sweep_retired(app_dir, app):
    """Delete the `.old` copy an update moved aside, once the app is no longer running from it.

    Called at startup. Nothing else in the folder is considered: only the app's own executable name
    with `.old` appended, and only when the live file is there beside it.
    """
    gone = []
    exe = os.path.join(app_dir, _app(app)["exe"])
    old = exe + ".old"
    if os.path.isfile(old) and os.path.isfile(exe):
        try:
            os.remove(old)
            gone.append(os.path.basename(old))
        except OSError:
            pass                            # still locked; next start will get it
    return gone


# -- fetching ------------------------------------------------------------------------------------

def fetch_text(url, timeout=10):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "MiniNinjasModTools"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace").strip()


# -- GameBanana ----------------------------------------------------------------------------------
# Both apps are published as a file on a GameBanana page, so that page is the release feed: it
# reports every uploaded file with its size and MD5, which is enough to check for a new version AND
# to verify the download before installing it.

GAMEBANANA_API = "https://gamebanana.com/apiv11"


def parse_page_url(url):
    """('Tool', 23535) from a gamebanana.com link, or (None, None).

    Accepts the page URL as a person would paste it -- /tools/23535, /mods/700810, with or without a
    trailing slug -- because asking someone for a numeric id and a submission type is asking them to
    read the API docs.
    """
    import re
    m = re.search(r"gamebanana\.com/(tools?|mods?|wips?)/(\d+)", str(url or ""), re.I)
    if not m:
        m = re.fullmatch(r"\s*(\d+)\s*", str(url or ""))
        return ("Tool", int(m.group(1))) if m else (None, None)
    kind = {"tool": "Tool", "tools": "Tool", "mod": "Mod", "mods": "Mod",
            "wip": "Wip", "wips": "Wip"}[m.group(1).lower()]
    return kind, int(m.group(2))


def version_from_filename(name):
    """The version in a release filename, or None.

    Two spellings are in use and both have to work. `..._v1.9.zip` is unambiguous. `..._v19.zip` is
    how the launcher's own 1.9 upload is actually named -- and the launcher's parser required the dot,
    so it never matched its own file and quietly fell back to the Dropbox version file. An undotted
    run of digits is read with the LAST digit as the minor part (v19 -> 1.9, v110 -> 1.10), which is
    what that naming means in this project; it is a convention, not a deduction, so callers show the
    parsed number rather than acting on it silently.
    """
    import re
    s = str(name or "")
    m = re.search(r"v(\d{1,2}\.\d{1,3})", s, re.I)
    if m:
        return m.group(1)
    m = re.search(r"v(\d{2,4})(?=[^\d]|$)", s, re.I)
    if m:
        d = m.group(1)
        return "%s.%s" % (d[:-1], d[-1])
    return None


def gamebanana_latest(page_url, name_hint=None, timeout=12):
    """The newest release file on a GameBanana page: version, download URL, size and MD5.

    `name_hint` picks between files when a page carries more than one download (the launcher and the
    studio could share a page), by requiring the hint in the filename.
    """
    import json as _json
    import urllib.request
    kind, pid = parse_page_url(page_url)
    if not kind:
        raise ValueError("that does not look like a GameBanana page link")
    req = urllib.request.Request("%s/%s/%d/ProfilePage" % (GAMEBANANA_API, kind, pid),
                                 headers={"User-Agent": "Mozilla/5.0"})
    d = _json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore"))
    files = [f for f in (d.get("_aFiles") or []) if (f.get("_sFile") or "").lower().endswith(".zip")]
    if name_hint:
        hinted = [f for f in files if name_hint.lower() in (f.get("_sFile") or "").lower()]
        files = hinted or []
    best = None
    for f in files:
        v = (f.get("_sVersion") or "").strip() or version_from_filename(f.get("_sFile"))
        if not v:
            continue
        if best is None or version_key(v) > version_key(best["version"]):
            best = {"version": v, "file": f.get("_sFile"), "url": f.get("_sDownloadUrl"),
                    "size": f.get("_nFilesize"), "md5": (f.get("_sMd5Checksum") or "").lower()}
    return {"page": d.get("_sProfileUrl") or page_url, "name": d.get("_sName") or "",
            "latest": best, "files": [f.get("_sFile") for f in (d.get("_aFiles") or [])]}


def download(url, dest_dir=None, timeout=60, on_step=None, expect_size=None, expect_md5=None):
    """Fetch an update zip to a temporary file and return its path."""
    import urllib.request
    dest_dir = dest_dir or tempfile.mkdtemp(prefix="mn_update_")
    os.makedirs(dest_dir, exist_ok=True)
    dst = os.path.join(dest_dir, "update.zip")
    req = urllib.request.Request(url, headers={"User-Agent": "MiniNinjasModTools"})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dst, "wb") as out:
        shutil.copyfileobj(r, out)
    if on_step:
        on_step("downloaded %.1f MB" % (os.path.getsize(dst) / 1048576.0))
    # Verified BEFORE the caller is allowed to unpack it. A GameBanana page reports the size and
    # MD5 of every file it hosts, so a dropped connection or a corrupted transfer is caught here --
    # not discovered after an executable has already been replaced with half of one.
    got = os.path.getsize(dst)
    if expect_size and got != expect_size:
        raise ValueError("download is incomplete (%d of %d bytes) -- check your connection "
                         "and try again" % (got, expect_size))
    if expect_md5:
        h = hashlib.md5()
        with open(dst, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        if h.hexdigest().lower() != str(expect_md5).lower():
            raise ValueError("download failed its checksum -- it may have been corrupted in "
                             "transit; try again")
    if not zipfile.is_zipfile(dst):
        raise ValueError("that link did not return a zip (a Dropbox link needs dl=1)")
    return dst


# -- building a package (developer side) ---------------------------------------------------------

def build_package(app, version, root, files, out_zip, notes="", folder=""):
    """Make an update zip: the files, plus the skeleton that says what they are.

    Used by the release step and by the test, so the format has exactly one implementation.
    """
    files = [_norm(f) for f in files]
    bad = [(f, _refusal(app, f)) for f in files if _refusal(app, f)]
    if bad:
        raise ValueError("these paths may not be shipped in an update: %s"
                         % "; ".join("%s (%s)" % b for b in bad))
    os.makedirs(os.path.dirname(os.path.abspath(out_zip)) or ".", exist_ok=True)
    # `folder` wraps everything in one directory, which is how the published zips are laid out --
    # pleasant to extract by hand, and read_package strips it, so one file serves both uses.
    pre = (folder.strip("/") + "/") if folder else ""
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(pre + SKELETON_IN_ZIP, json.dumps(
            {"app": app, "version": str(version), "files": files, "notes": notes}, indent=1))
        for rel in files:
            z.write(os.path.join(root, rel), pre + rel)
    return out_zip


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def snapshot(app_dir):
    """Every file beside the app and its hash -- what a test compares before and after."""
    out = {}
    for root, dirs, files in os.walk(app_dir):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for fn in files:
            full = os.path.join(root, fn)
            rel = _norm(os.path.relpath(full, app_dir))
            try:
                out[rel] = digest(full)
            except OSError:
                out[rel] = "?"
    return out
