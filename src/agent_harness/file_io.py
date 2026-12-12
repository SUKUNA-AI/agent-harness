"""Bounded local reads which refuse links, special files and changing inputs.

Every ancestor is anchored without following links. These cooperative identity
checks are not a filesystem sandbox or a lock against an external file writer.
"""
from __future__ import annotations

import hashlib
from io import BytesIO
import os
from contextlib import contextmanager, ExitStack
from pathlib import Path
import stat

DEFAULT_MAX_BYTES = 16 * 1024 * 1024
# POSIX filesystems may coalesce rapid same-size writes into identical timestamp
# observations too. Metadata alone is never proof of an unchanged bounded read.
_VERIFY_CONTENT = True


class FileReadError(ValueError):
    """An input is unsupported, too large, or changed while being read."""



def _directory(info, path):
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise FileReadError(f"Unsupported symlink/reparse or non-directory ancestor: {path}")
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(str(path))


def directory_identity(info):
    return {"device": info.st_dev, "inode": info.st_ino}


def windows_file_id_identity(volume_serial, identifier):
    """One explicit WinAPI representation, independent of Python stat versions.

    Preserve all volume/file-ID bits. FILE_ID_128 is an opaque byte sequence,
    so encode its bytes directly rather than packing/truncating it as an inode.
    """
    if (type(volume_serial) is not int or not 0 <= volume_serial < 2**64
            or type(identifier) is not bytes or len(identifier) != 16):
        raise FileReadError("Invalid full Windows file identity")
    return {"identity_kind": "windows-file-id-info-v1", "device": f"{volume_serial:016x}",
            "inode": identifier.hex()}


def _windows_directory_identity(kernel, handle):
    import ctypes
    from ctypes import wintypes

    class FileId128(ctypes.Structure):
        _fields_ = [("Identifier", ctypes.c_ubyte * 16)]

    class FileIdInfo(ctypes.Structure):
        _fields_ = [("VolumeSerialNumber", ctypes.c_uint64), ("FileId", FileId128)]

    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                   ctypes.c_void_p, wintypes.DWORD]
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    value = FileIdInfo()
    if not kernel.GetFileInformationByHandleEx(handle, 18, ctypes.byref(value), ctypes.sizeof(value)):
        raise FileReadError("Full Windows FileIdInfo root identity is unavailable")
    return windows_file_id_identity(value.VolumeSerialNumber, bytes(value.FileId.Identifier))


class ParentDirectory:
    """Pin every ancestor; POSIX operations use dirfd, Windows denies retarget.

    Windows directory handles deliberately omit FILE_SHARE_DELETE. This pins
    the inspected chain while path-based Windows metadata/replace APIs run.
    No resolution of an untrusted path is used to expand ownership.
    """
    def __init__(self, path, *, create=False):
        self.path = Path(os.path.abspath(path))
        self.fd = None
        self._fds, self._handles, self._chain = [], [], []
        try:
            current = Path(self.path.anchor)
            self._pin(current, None)
            for part in self.path.parts[1:-1]:
                current = current / part
                if create:
                    try:
                        if self.fd is not None:
                            os.mkdir(part, dir_fd=self.fd)
                        else:
                            current.mkdir()
                    except FileExistsError:
                        pass
                self._pin(current, part)
            self.check()
        except BaseException:
            self.close()
            raise

    def _pin(self, path, part):
        before = path.lstat()
        _directory(before, path)
        if os.name == "posix" and hasattr(os, "O_NOFOLLOW"):
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
            descriptor = os.open(part if part is not None else path, flags,
                                 **({"dir_fd": self.fd} if part is not None else {}))
            self._fds.append(descriptor)
            opened = os.fstat(descriptor)
            self.fd = descriptor
        elif os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                          wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            kernel.CreateFileW.restype = wintypes.HANDLE
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.CreateFileW(str(path), 0, 3, None, 3, 0x02200000, None)
            if handle == wintypes.HANDLE(-1).value:
                raise FileReadError("Cannot pin Windows ancestor: " + str(path))
            self._handles.append((kernel, handle))
            opened = path.lstat()
        else:
            raise FileReadError("Physical directory anchoring is unavailable on this platform")
        _directory(opened, path)
        if directory_identity(before) != directory_identity(opened):
            raise FileReadError("Ancestor changed while opening: " + str(path))
        self._chain.append((path, directory_identity(opened)))

    def physical_identity(self):
        """Identity of the pinned directory, with complete Windows FileIdInfo."""
        self.check()
        if os.name == "nt":
            kernel, handle = self._handles[-1]
            value = _windows_directory_identity(kernel, handle)
        else:
            value = directory_identity(os.fstat(self.fd))
        self.check()
        return value

    @property
    def binding(self):
        return [{"path": str(path), **identity} for path, identity in self._chain]

    def check(self):
        for path, identity in self._chain:
            try:
                info = path.lstat()
                _directory(info, path)
            except OSError as error:
                raise FileReadError("Ancestor changed: " + str(path)) from error
            if directory_identity(info) != identity:
                raise FileReadError("Ancestor physical identity changed: " + str(path))

    def open(self, flags, mode=0o600, *, name=None):
        self.check()
        name = self.path.name if name is None else name
        if Path(name).name != name:
            raise FileReadError("Anchored operation requires a leaf name")
        return os.open(name if self.fd is not None else self.path.parent / name,
                       flags | getattr(os, "O_NOFOLLOW", 0), mode,
                       **({"dir_fd": self.fd} if self.fd is not None else {}))

    def replace(self, staged):
        self.check()
        if self.fd is not None:
            os.replace(staged, self.path.name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        else:
            os.replace(self.path.parent / staged, self.path)
        self.sync()
        self.check()

    def unlink(self, name=None, *, missing_ok=False):
        name = self.path.name if name is None else name
        if Path(name).name != name:
            raise FileReadError("Anchored operation requires a leaf name")
        self.check()
        try:
            os.unlink(name if self.fd is not None else self.path.parent / name,
                      **({"dir_fd": self.fd} if self.fd is not None else {}))
            self.sync()
        except FileNotFoundError:
            if not missing_ok:
                raise
        self.check()

    def sync(self):
        if self.fd is not None:
            os.fsync(self.fd)
        # Windows directory FlushFileBuffers is not supported by this API.
        # No durable=true claim is made by this primitive on Windows.

    def close(self):
        for fd in reversed(self._fds):
            os.close(fd)
        for kernel, handle in reversed(self._handles):
            kernel.CloseHandle(handle)
        self._fds, self._handles = [], []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def parent_binding(path):
    """Inspect existing ancestors without creating any directory."""
    path = Path(os.path.abspath(path))
    while not path.parent.exists() and not path.parent.is_symlink():
        path = path.parent
    with ParentDirectory(path) as parent:
        return parent.binding


@contextmanager
def _directory_address(path):
    """Pin the existing directory chain, retaining any not-yet-created suffix."""
    with ExitStack() as anchors:
        pinned = []
        original = Path(path).absolute()
        if '..' in original.parts:
            current = Path(original.anchor)
            for part in original.parts[1:]:
                if part == '..':
                    # abspath would erase this prefix. Inspect it first so
                    # alias/.. cannot hide a link or a nonexistent ancestor.
                    pinned.append(anchors.enter_context(ParentDirectory(current / '.directory-address')))
                current = current / part
        path = Path(os.path.abspath(original))
        suffix = []
        while True:
            try:
                path.lstat()
                break
            except FileNotFoundError:
                suffix.insert(0, path.name)
                if path == path.parent:
                    raise
                path = path.parent
        # The sentinel is never opened. Inspect and pin path itself as well
        # as every ancestor before resolution can hide a link.
        parent = anchors.enter_context(ParentDirectory(path / '.directory-address'))
        yield parent, tuple(suffix)
        for anchor in pinned:
            anchor.check()


def canonical_directory(path):
    """Expand Windows aliases only after refusing links/reparse ancestors.

    Missing directory suffixes are supported for private runs not yet created.
    This is an address representation, not a replacement for stored identities.
    """
    with _directory_address(path) as (parent, suffix):
        resolved = parent.path.parent.resolve(strict=True)
        with ParentDirectory(resolved / '.directory-address') as physical:
            if parent.physical_identity() != physical.physical_identity():
                raise FileReadError('Directory changed during path canonicalization: ' + str(path))
        parent.check()
        return resolved.joinpath(*suffix)


def same_directory(left, right):
    """Compare pinned physical identities, including historical 8.3 spellings."""
    with _directory_address(left) as (first, left_suffix), _directory_address(right) as (second, right_suffix):
        # Uncreated names have no physical identity yet. Keep their exact
        # spelling: Windows also supports directories with case sensitivity.
        equal = (first.physical_identity() == second.physical_identity()
                 and left_suffix == right_suffix)
        first.check()
        second.check()
        return equal


def verify_parent_binding(path, binding):
    current = parent_binding(path)
    if current[:len(binding)] != binding:
        raise FileReadError("Installation parent physical identity changed: " + str(path))


def _regular(info, path):
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
        raise FileReadError(f"Unsupported symlink/reparse file input: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise FileReadError(f"Input is not a regular file: {path}")


def _stamp(info, *, cross_api=False):
    mode = info.st_mode
    # CPython Windows path stat synthesizes execute bits from executable
    # suffixes; fstat has no filename and reports only the attribute-derived
    # mode. These bits are not ACL permissions. Keep all other fields, and
    # compare the complete mode between observations from the same API.
    if cross_api and os.name == "nt":
        mode &= ~0o111
    value = (info.st_dev, info.st_ino, mode, info.st_size,
             info.st_mtime_ns, info.st_nlink, info.st_uid, info.st_gid)
    # Windows stat() can expose birth time as ctime, while fstat() exposes
    # change time. Compare ctime only between observations using the same API.
    return value if cross_api else (*value, info.st_ctime_ns)


_BLOCK = 256 * 1024


def _read_bounded(fd, limit):
    # Size comes from the pinned regular file, never from a caller's (possibly
    # much larger) budget. In the ordinary case os.read returns the final bytes
    # directly. Handle short reads without retaining a list of all chunks.
    data = os.read(fd, limit) if 0 < limit <= 0x7fffffff else b""
    if len(data) < limit:
        with BytesIO() as output:
            output.write(data)
            del data
            while output.tell() < limit:
                chunk = os.read(fd, min(_BLOCK, limit - output.tell()))
                if not chunk:
                    break
                output.write(chunk)
            data = output.getvalue()
    if len(data) != limit or os.read(fd, 1):
        raise FileReadError("File input changed while reading or exceeds its byte limit")
    return data


def _matches_bytes(fd, data):
    position = 0
    while position < len(data):
        chunk = os.read(fd, min(_BLOCK, len(data) - position))
        if not chunk or chunk != data[position:position + len(chunk)]:
            return False
        position += len(chunk)
    return not os.read(fd, 1)


def _hash_bounded(fd, size):
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        chunk = os.read(fd, min(_BLOCK, remaining))
        if not chunk:
            raise FileReadError("File input changed during content verification")
        digest.update(chunk)
        remaining -= len(chunk)
    if os.read(fd, 1):
        raise FileReadError("File input changed during content verification")
    return digest.hexdigest()


def _read_regular_file(path, max_bytes=DEFAULT_MAX_BYTES, missing_ok=False, *, parent, hash_only=False) -> bytes | str | None:
    """Read a file of at most max_bytes; only a missing path may produce None.

    O_NONBLOCK prevents a raced FIFO from blocking before fstat rejects it.
    Both the opened descriptor and the final directory entry must retain the
    original identity and remain ordinary files throughout the bounded read.
    Timestamps may be deferred or coalesced, so compare a second bounded pass
    from the same descriptor before final checks on every platform.
    """
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("max_bytes must be a nonnegative integer")
    path = Path(path)
    try:
        before = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    _regular(before, path)
    if before.st_size > max_bytes:
        raise FileReadError(f"File input exceeds the {max_bytes} byte limit: {path}")
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    fd = parent.open(flags)
    try:
        data = _verify_descriptor(fd, path, before, hash_only)
        parent.check()
        return data
    finally:
        os.close(fd)


def _verify_descriptor(fd, path, before, hash_only):
    opened = os.fstat(fd)
    _regular(opened, path)
    if _stamp(before, cross_api=True) != _stamp(opened, cross_api=True):
        raise FileReadError(f"File input changed before reading: {path}")
    data = (_hash_bounded if hash_only else _read_bounded)(fd, opened.st_size)
    after = os.fstat(fd)
    verified = after
    if _VERIFY_CONTENT:
        os.lseek(fd, 0, os.SEEK_SET)
        matches = _hash_bounded(fd, opened.st_size) == data if hash_only else _matches_bytes(fd, data)
        if not matches:
            raise FileReadError(f"File input changed during content verification: {path}")
        verified = os.fstat(fd)
    last = path.lstat()
    _regular(last, path)
    if (_stamp(opened) != _stamp(after) or _stamp(after) != _stamp(verified)
            or _stamp(before) != _stamp(last)
            or _stamp(verified, cross_api=True) != _stamp(last, cross_api=True)):
        raise FileReadError(f"File input changed while reading or exceeds its byte limit: {path}")
    return data


def _check_drive_path(path):
    # Match the native hash operation's local-drive, no-ADS/no-device rules.
    if (len(path.drive) != 2 or not path.drive[0].isascii() or not path.drive[0].isalpha()
            or len(path.parts) > 512):
        raise FileReadError("Package path must be a local drive path")
    for part in path.parts[1:]:
        stem = part.split(".", 1)[0].rstrip(" ").upper()
        if (part.endswith((".", " ")) or ":" in part or "\0" in part
                or stem in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
                or len(stem) == 4 and stem[:3] in ("COM", "LPT") and stem[3] in "0123456789\u00b9\u00b2\u00b3"):
            raise FileReadError("Invalid Windows package path component")


class _WindowsBatch:
    """Hold only per-directory WinAPI bindings, never reusable file results."""

    def __init__(self, parent):
        import ctypes
        from ctypes import wintypes

        class BasicInfo(ctypes.Structure):
            _fields_ = [(name, ctypes.c_int64) for name in ("created", "access", "write", "change")] + [
                ("attributes", wintypes.DWORD)]

        self.basic_info = BasicInfo
        self.buffer = ctypes.create_unicode_buffer(32768)
        self.kernel = kernel = parent._handles[-1][0]
        kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                       ctypes.c_void_p, wintypes.DWORD]
        kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
        kernel.GetFileType.argtypes = [wintypes.HANDLE]
        kernel.GetFileType.restype = wintypes.DWORD
        kernel.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        kernel.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        for _, handle in parent._handles:
            self._stamp(handle, directory=True)

    def _stamp(self, handle, *, directory=False):
        import ctypes
        info = self.basic_info()
        if not self.kernel.GetFileInformationByHandleEx(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if (info.attributes & 0x400 or bool(info.attributes & 0x10) != directory
                or self.kernel.GetFileType(handle) != 1):
            raise FileReadError("Unsupported Windows package handle")
        return info.created, info.write, info.change, info.attributes

    def _check_path(self, handle, path):
        length = self.kernel.GetFinalPathNameByHandleW(handle, self.buffer, len(self.buffer), 0)
        if not 0 < length < len(self.buffer):
            raise FileReadError("Cannot verify opened package path")
        actual = Path(self.buffer.value.removeprefix("\\\\?\\"))
        if actual != path and actual != path.resolve(strict=True):  # 8.3 alias
            raise FileReadError("Opened package path changed")

    @contextmanager
    def open(self, path):
        import ctypes
        import msvcrt
        from ctypes import wintypes

        # GENERIC_READ, FILE_SHARE_READ only, OPEN_EXISTING, OPEN_REPARSE_POINT.
        handle = self.kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            before = self._stamp(handle)
            self._check_path(handle, path)
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
        except BaseException:
            self.kernel.CloseHandle(handle)
            raise
        try:
            yield descriptor
            if self._stamp(handle) != before:
                raise FileReadError("Package file changed during verification")
            self._check_path(handle, path)
        finally:
            os.close(descriptor)  # CRT owns the handle after open_osfhandle.


def hash_regular_siblings(paths, *, max_bytes):
    """Hash one absolute sibling group with fresh descriptors and two passes.

    The directory chain stays pinned until every leaf has been verified. No
    anchor or observation is shared between calls. Return actual verified sizes.
    """
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("max_bytes must be a nonnegative integer")
    if not paths:
        return []
    folder = paths[0].parent
    for path in paths:
        if not path.is_absolute() or ".." in path.parts or str(path.parent) != str(folder) or not path.name:
            raise FileReadError("Expected normalized absolute sibling paths")
        if os.name == "nt":
            _check_drive_path(path)
    rows = []
    with ParentDirectory(paths[0]) as parent:
        windows = _WindowsBatch(parent) if os.name == "nt" else None
        for path in paths:
            before = path.lstat()
            _regular(before, path)
            if before.st_size > max_bytes:
                raise FileReadError(f"File input exceeds the {max_bytes} byte limit: {path}")
            if windows:
                parent.check()
                with windows.open(path) as fd:
                    sha256 = _verify_descriptor(fd, path, before, True)
            else:
                fd = parent.open(os.O_RDONLY | os.O_NONBLOCK, name=path.name)
                try:
                    sha256 = _verify_descriptor(fd, path, before, True)
                finally:
                    os.close(fd)
            parent.check()
            rows.append(dict(path=str(path), bytes=before.st_size, sha256=sha256))
    return rows


def _anchored_read(path, max_bytes, missing_ok, *, hash_only):
    try:
        with ParentDirectory(path) as parent:
            return _read_regular_file(Path(path), max_bytes, missing_ok, parent=parent, hash_only=hash_only)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise


def read_regular_file(path, max_bytes=DEFAULT_MAX_BYTES, missing_ok=False) -> bytes | None:
    """Return verified bytes without a second file-sized allocation."""
    return _anchored_read(path, max_bytes, missing_ok, hash_only=False)


def hash_regular_file(path, max_bytes=DEFAULT_MAX_BYTES, missing_ok=False) -> str | None:
    """SHA-256 hex of two matching, bounded passes under the same bindings."""
    return _anchored_read(path, max_bytes, missing_ok, hash_only=True)
