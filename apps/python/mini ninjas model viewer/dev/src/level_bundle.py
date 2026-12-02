"""One copy of a level archive, held open for a whole build.

Building a scene is a dozen passes over the same 39 MB zip -- terrain, position, navmesh, water,
bounds, grass, entities, enemies, a prop at a time, the spawn -- and every one of them was reading
the archive, changing two or three members, and writing all thirty back out. Measured on a bare
rebuild: six full rewrites, 34 seconds, and one more rewrite per placed prop.

Nothing about those passes needs to touch the disk in between. This keeps the members in memory for
the duration and writes the archive ONCE at the end, without changing a single call site: the
passes go on calling `zipfile.ZipFile(level)` exactly as before, and while a bundle is open those
calls are served from the cache. Any other path (the base level, a mod zip, an export) is handed
the real zipfile, so the interception is limited to the one archive being built.

    with level_bundle.open_bundle(zip_path):
        ... every existing pass, unchanged ...
    # written here, once

Nesting is allowed and only the outermost `with` writes. If a pass raises, the bundle is discarded
without writing, which leaves the level exactly as it was rather than half-built.
"""
import os
import threading
import zipfile

_real_zipfile = zipfile.ZipFile
_lock = threading.RLock()
_open = {}                      # normalised path -> _Bundle


def _key(path):
    try:
        return os.path.normcase(os.path.abspath(path))
    except Exception:
        return None


class _Bundle(object):
    def __init__(self, path):
        self.path = path
        self.depth = 0
        self.dirty = False
        # The PRP is parsed once and shared. Re-parsing it per pass was 1.3 s a time, seven times
        # in a rebuild; the passes already hand their edits back through the same instruction list,
        # so one parse in and one serialise out is the same result for a seventh of the work.
        self.prp = None            # (entry, reader, instructions)
        self.prp_dirty = False
        self.serialise = None      # set by whoever parsed it
        with _real_zipfile(path) as z:
            self.order = [i.filename for i in z.infolist()]
            self.blobs = {n: z.read(n) for n in self.order}

    def info(self, name):
        zi = zipfile.ZipInfo(name)
        zi.file_size = len(self.blobs.get(name) or b"")
        zi.compress_type = zipfile.ZIP_DEFLATED
        return zi

    def write(self):
        tmp = self.path + ".bundle.tmp"
        with _real_zipfile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
            for name in self.order:
                out.writestr(name, self.blobs[name])
        os.replace(tmp, self.path)


class _ReadShim(object):
    """What `zipfile.ZipFile(level)` hands back while a bundle is open."""

    def __init__(self, bundle):
        self._b = bundle

    def namelist(self):
        return list(self._b.order)

    def infolist(self):
        return [self._b.info(n) for n in self._b.order]

    def getinfo(self, name):
        if name not in self._b.blobs:
            raise KeyError("There is no item named %r in the archive" % name)
        return self._b.info(name)

    def read(self, name):
        name = getattr(name, "filename", name)
        if name not in self._b.blobs:
            raise KeyError("There is no item named %r in the archive" % name)
        return self._b.blobs[name]

    def open(self, name, mode="r", *a, **k):
        import io
        if mode != "r":
            raise ValueError("a bundled level is read-only through open()")
        return io.BytesIO(self.read(name))

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _WriteShim(object):
    """A `zipfile.ZipFile(level, "w")` that rewrites the cache instead of the disk."""

    def __init__(self, bundle):
        self._b = bundle
        self._order = []
        self._blobs = {}

    def writestr(self, name_or_info, data, *a, **k):
        name = getattr(name_or_info, "filename", name_or_info)
        if name not in self._blobs:
            self._order.append(name)
        self._blobs[name] = data if isinstance(data, (bytes, bytearray)) else str(data).encode()

    def write(self, filename, arcname=None, *a, **k):
        with open(filename, "rb") as f:
            self.writestr(arcname or os.path.basename(filename), f.read())

    def close(self):
        if not self._order:
            return
        self._b.order = list(self._order)
        self._b.blobs = {k: bytes(v) for k, v in self._blobs.items()}
        self._b.dirty = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if exc[0] is None:
            self.close()
        return False


def _factory(file, mode="r", *a, **k):
    b = None
    if isinstance(file, str):
        with _lock:
            b = _open.get(_key(file))
    if b is None:
        return _real_zipfile(file, mode, *a, **k)
    if mode in ("r", None):
        return _ReadShim(b)
    if mode == "w":
        return _WriteShim(b)
    return _real_zipfile(file, mode, *a, **k)      # "a" and the rest go to the real thing


class _Session(object):
    def __init__(self, path):
        self.key = _key(path)
        self.path = path
        self.outer = False

    def __enter__(self):
        with _lock:
            b = _open.get(self.key)
            if b is None:
                b = _Bundle(self.path)
                _open[self.key] = b
                self.outer = True
                if zipfile.ZipFile is not _factory:
                    zipfile.ZipFile = _factory
            b.depth += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        with _lock:
            b = _open.get(self.key)
            if b is None:
                return False
            b.depth -= 1
            if b.depth > 0:
                return False
            _open.pop(self.key, None)
            if not _open:
                zipfile.ZipFile = _real_zipfile
        if exc_type is None and b.prp_dirty and b.serialise:
            b.serialise(b)            # the one serialise
        if exc_type is None and b.dirty:
            b.write()                 # the one write
        return False


def open_bundle(zip_path):
    """Hold this level in memory until the block ends, then write it once."""
    return _Session(zip_path)


def bundle_for(zip_path):
    """The open bundle for this level, or None."""
    with _lock:
        return _open.get(_key(zip_path))


def is_open(zip_path):
    with _lock:
        return _key(zip_path) in _open


def flush(zip_path):
    """Write what is cached right now without closing the bundle (for a mid-build checkpoint)."""
    with _lock:
        b = _open.get(_key(zip_path))
    if b is not None and b.dirty:
        b.write()
        b.dirty = False
        return True
    return False
