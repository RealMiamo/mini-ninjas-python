"""Turn any video into a Bink file the game will play.

THE PROBLEM. Mini Ninjas plays Bink and nothing else: `ZBaseVideo` refuses anything that is not one,
and `binkw32.dll` ships 72 functions, every one of them playback -- no compressor anywhere. ffmpeg
decodes Bink and cannot encode it.

WHAT THIS DOES INSTEAD OF A HAND-WRITTEN ENCODER. RAD's own encoder exists, is free to download
(RAD Video Tools, 1 MB) and is the thing every studio made .bik files with, so this drives it:

    her video --(ffmpeg, bundled)--> uncompressed AVI --(radvideo64 Bink)--> .bik (BIKi)

Both halves were measured rather than assumed:

  * fed an **AVI**, `radvideo64.exe Bink in.avi out.bik /O` runs to completion on its own -- the
    window reads "Bink Video Compressor - Done!" and the file is there. Fed an **.mp4** the same way
    it sits on a dialog waiting to be clicked, so the ffmpeg step is not a convenience, it is what
    makes the conversion unattended.
  * the result is a real Bink 1: signature `BIKi`, the version this engine reads. (RAD's newer
    Bink 2 writes `KB2` and the game cannot play it, so the output is checked.)

Old RAD tools parse a command line naively, so everything happens in a space-free working directory
under TEMP and the result is copied back.

The encoder binary is RAD's and is not ours to redistribute: `find_encoder` looks for it in the
studio's own `radtools` folder, then where the installer puts it, and `install_hint` says how to get
it when it is missing.
"""
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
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

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DOWNLOAD_URL = "http://www.radgametools.com/down/Bink/RADTools.7z"
DOWNLOAD_PAGE = "http://www.radgametools.com/bnkdown.htm"

# What the game's own movies are, so a converted file can be checked against them.
BINK1_MAGIC = b"BIKi"


def _candidates():
    here = os.path.dirname(os.path.abspath(__file__))
    roots = [
        os.path.join(_app_dir("mini ninjas model viewer"), "dev", "radtools"),
        os.path.join(here, "radtools"),
        os.path.join(os.path.dirname(sys.executable), "radtools"),
        r"C:\Program Files (x86)\RADVideo",
        r"C:\Program Files\RADVideo",
        os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), "RADVideo"),
    ]
    if getattr(sys, "frozen", False):
        roots.insert(0, os.path.join(os.path.dirname(sys.executable), "radtools"))
    for r in roots:
        for exe in ("radvideo64.exe", "radvideo32.exe"):
            p = os.path.abspath(os.path.join(r, exe))
            if os.path.isfile(p):
                yield p


def find_encoder(extra=None):
    """The RAD encoder's path, or None. `extra` is a folder the user pointed at."""
    if extra:
        for exe in ("radvideo64.exe", "radvideo32.exe"):
            p = os.path.join(extra, exe) if os.path.isdir(extra) else extra
            if os.path.isfile(p) and p.lower().endswith(".exe"):
                return p
    for p in _candidates():
        return p
    return None


def install_hint():
    return ("Bink files are made by RAD's own encoder. Download RAD Video Tools (1 MB) from "
            + DOWNLOAD_PAGE + " -- the archive's password is RAD -- and run the installer, or put "
            "radvideo64.exe in Mod Studio's radtools folder.")


def ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def probe(path):
    """(width, height, fps, seconds) for any video ffmpeg can read."""
    exe = ffmpeg_exe()
    if not exe:
        raise RuntimeError("no ffmpeg available to read the video with")
    txt = subprocess.run([exe, "-hide_banner", "-i", path], capture_output=True, text=True,
                         creationflags=NO_WINDOW).stderr
    m = re.search(r",\s(\d{2,5})x(\d{2,5})[\s,]", txt)
    if not m:
        raise RuntimeError("could not read the video's size (is it a video file?)")
    w, h = int(m.group(1)), int(m.group(2))
    fps = 30.0
    m2 = re.search(r"(\d+(?:\.\d+)?)\s*fps", txt)
    if m2:
        fps = float(m2.group(1))
    dur = None
    m3 = re.search(r"Duration:\s*(\d+):(\d\d):(\d\d(?:\.\d+)?)", txt)
    if m3:
        dur = int(m3.group(1)) * 3600 + int(m3.group(2)) * 60 + float(m3.group(3))
    return w, h, fps, dur


def bink_info(path):
    """What a .bik says about itself: {magic, frames, w, h, fps, tracks} -- or None."""
    try:
        with open(path, "rb") as f:
            d = f.read(48)
        if len(d) < 44:
            return None
        frames = struct.unpack_from("<I", d, 8)[0]
        w, h = struct.unpack_from("<2I", d, 20)
        fn, fd = struct.unpack_from("<2I", d, 28)
        return {"magic": d[:4], "frames": frames, "w": w, "h": h,
                "fps": round(fn / float(fd or 1), 2),
                "tracks": struct.unpack_from("<I", d, 40)[0]}
    except Exception:
        return None


# A 1080p60 desktop capture makes a huge Bink and the game's own movies are 1280x720/30, so this is
# what a conversion aims at unless asked otherwise.
DEFAULT_WIDTH = 640
DEFAULT_FPS = 30
MAX_SECONDS = 0                      # 0 = the whole clip


def convert(src, dst, width=DEFAULT_WIDTH, fps=DEFAULT_FPS, seconds=MAX_SECONDS,
            audio=False, encoder=None, cb=None, timeout=1800):
    """Any video -> a Bink 1 file at `dst`. -> info dict. Raises with a readable reason."""
    def say(m):
        if cb:
            cb(m)

    exe = find_encoder(encoder)
    if not exe:
        raise RuntimeError(install_hint())
    ff = ffmpeg_exe()
    if not ff:
        raise RuntimeError("no ffmpeg available to read the video with")
    if not os.path.isfile(src):
        raise RuntimeError("that video is not where it was: %s" % src)

    sw, sh, sfps, dur = probe(src)
    w = min(int(width), sw) & ~1
    h = int(round(sh * (w / float(sw)))) & ~1
    say("%dx%d at %.0f fps -> %dx%d at %g fps" % (sw, sh, sfps, w, h, fps))

    # RAD's command line is old and does not like spaces, so the work happens somewhere plain.
    work = os.path.join(tempfile.gettempdir(), "mn_bink")
    os.makedirs(work, exist_ok=True)
    avi = os.path.join(work, "in.avi")
    bik = os.path.join(work, "out.bik")
    for f in (avi, bik):
        if os.path.exists(f):
            os.remove(f)

    cmd = [ff, "-y", "-v", "error", "-i", src]
    if seconds:
        cmd += ["-t", str(seconds)]
    cmd += ["-vf", "scale=%d:%d,fps=%s" % (w, h, fps), "-c:v", "rawvideo", "-pix_fmt", "bgr24"]
    cmd += (["-c:a", "pcm_s16le", "-ar", "22050", "-ac", "2"] if audio else ["-an"])
    cmd += [avi]
    say("unpacking the video")
    r = subprocess.run(cmd, capture_output=True, text=True, creationflags=NO_WINDOW)
    if r.returncode or not os.path.isfile(avi):
        raise RuntimeError("could not read that video: %s" % (r.stderr or "").strip()[:300])
    say("%.0f MB of frames, compressing to Bink" % (os.path.getsize(avi) / 1e6))

    # Fed an AVI this runs by itself; fed an .mp4 it stops on a dialog, which is why the step above
    # exists. /O overwrites without asking.
    # IT DOES NOT EXIT WHEN IT IS DONE: the window stays up reading "Bink Video Compressor -
    # Done!", so waiting on the process waits forever. What says "finished" is the output file
    # holding still with a complete Bink header, and then the window is ours to close.
    # `Binkc` is the BINK 1 compressor (the tool also has Bink2c), and /V100 pins the output to
    # plain Bink 1. The tool is from 2026 and this game's runtime is from 2009, so nothing is left
    # to a default: it offers "Bink 1.1" and Bink 2 as well, and neither one plays here.
    p = subprocess.Popen([exe, "Binkc", avi, bik, "/O", "/V100"], cwd=work,
                         creationflags=NO_WINDOW)
    t0 = time.time()
    last, stable, said = -1, 0, 0
    try:
        while True:
            if time.time() - t0 > timeout:
                raise RuntimeError("the Bink encoder took longer than %d seconds" % timeout)
            time.sleep(0.5)
            size = os.path.getsize(bik) if os.path.isfile(bik) else -1
            if size > 64 and size == last:
                stable += 1
                got = bink_info(bik)
                if stable >= 6 and got and got["frames"]:
                    break
            else:
                stable = 0
            last = size
            if p.poll() is not None and size > 64:
                break
            if cb and size > 0 and time.time() - said > 4:
                said = time.time()
                say("compressing... %.1f MB" % (size / 1e6))
    finally:
        if p.poll() is None:
            try:
                p.terminate()
                time.sleep(0.3)
                if p.poll() is None:
                    p.kill()
            except Exception:
                pass
    if not os.path.isfile(bik) or os.path.getsize(bik) < 64:
        raise RuntimeError("the Bink encoder produced nothing -- open it once by hand to check it "
                           "runs: %s" % exe)

    info = bink_info(bik)
    if not info or info["magic"] != BINK1_MAGIC:
        raise RuntimeError("that came out as %r, and this game plays Bink 1 (BIKi) only"
                           % (info or {}).get("magic"))

    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    shutil.move(bik, dst)
    try:
        os.remove(avi)
    except Exception:
        pass
    info["path"] = dst
    info["bytes"] = os.path.getsize(dst)
    info["source"] = {"w": sw, "h": sh, "fps": sfps, "seconds": dur}
    say("done: %d frames, %dx%d, %.1f MB" % (info["frames"], info["w"], info["h"],
                                             info["bytes"] / 1e6))
    return info


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        print("usage: python bink_convert.py <video> <out.bik> [width] [fps] [seconds]")
        raise SystemExit(2)
    a = sys.argv
    out = convert(a[1], a[2],
                  width=int(a[3]) if len(a) > 3 else DEFAULT_WIDTH,
                  fps=float(a[4]) if len(a) > 4 else DEFAULT_FPS,
                  seconds=float(a[5]) if len(a) > 5 else 0,
                  cb=lambda m: print("   " + m))
    print(out)
