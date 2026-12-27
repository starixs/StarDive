"""Private files shared by the desktop host and Windows bridge."""

import errno
import os
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


def metadata(path: Path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PermissionError("unsafe storage path")
    return info


def _security(directory=None):
    import pywintypes
    import win32api
    import win32security as sec

    try:
        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), sec.TOKEN_QUERY)
        try:
            user = sec.GetTokenInformation(token, sec.TokenUser)[0]
        finally:
            token.Close()
        sid = sec.ConvertSidToStringSid(user)
        if directory is not None:
            sd = sec.GetFileSecurity(str(directory), sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
            acl = sd.GetSecurityDescriptorDacl()
            if acl is None or sd.GetSecurityDescriptorOwner() != user:
                raise PermissionError("untrusted data directory")
            for i in range(acl.GetAceCount()):
                (kind, flags), mask, *rest = acl.GetAce(i)
                if flags & 8 or kind == sec.ACCESS_DENIED_ACE_TYPE:  # inherit-only, or denied
                    continue
                # Add/write/delete children, change permissions/owner, generic write/all.
                if kind != sec.ACCESS_ALLOWED_ACE_TYPE or (
                    mask & 0x500D0156 and sec.ConvertSidToStringSid(rest[-1]) not in {sid, "S-1-5-18", "S-1-5-32-544"}
                ):
                    raise PermissionError("shared writable data directory")
        sa = pywintypes.SECURITY_ATTRIBUTES()
        sa.bInheritHandle = False
        sa.SECURITY_DESCRIPTOR = sec.ConvertStringSecurityDescriptorToSecurityDescriptor(
            f"O:{sid}D:P(A;OICI;FA;;;{sid})", sec.SDDL_REVISION_1
        )
        return sa
    except pywintypes.error as exc:
        raise PermissionError("cannot verify storage permissions") from exc


def prepare(directory):
    if metadata(directory.parent, directory=True) is None:
        raise PermissionError("missing service home")
    if metadata(directory, directory=True) is None:
        if os.name == "nt":
            import pywintypes
            import win32file

            try:
                win32file.CreateDirectory(str(directory), _security())
            except pywintypes.error as exc:
                if exc.winerror != 183:  # concurrent creator
                    raise PermissionError("cannot create private directory") from exc
        else:
            directory.mkdir(mode=0o700, exist_ok=True)
    info = metadata(directory, directory=True)
    if info is None:
        raise PermissionError("data directory disappeared")
    if os.name == "nt":
        _security(directory)
    elif info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise PermissionError("untrusted data directory")


def _create(path, *, lock=False):
    if os.name != "nt":
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
        return os.fdopen(os.open(path, flags if lock else flags | os.O_EXCL, 0o600), "r+b")
    import msvcrt

    import pywintypes
    import win32file as wf

    try:
        handle = wf.CreateFile(
            str(path),
            wf.GENERIC_READ | wf.GENERIC_WRITE,
            3 if lock else 0,
            _security(),
            wf.OPEN_ALWAYS if lock else wf.CREATE_NEW,
            0x00200000,
            None,  # FILE_FLAG_OPEN_REPARSE_POINT
        )
        fd = msvcrt.open_osfhandle(handle.Detach(), os.O_RDWR | os.O_BINARY)
        return os.fdopen(fd, "r+b")
    except pywintypes.error as exc:
        raise PermissionError("cannot create private file") from exc


@contextmanager
def locked(path):
    """The Rust host locks the same byte range (including byte zero)."""
    prepare(path.parent)
    lock = path.with_suffix(".lock")
    metadata(lock)
    with _create(lock, lock=True) as f:
        deadline = time.monotonic() + 2
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError("storage busy") from exc
                time.sleep(0.02)
        prepare(path.parent)
        present = metadata(path) is not None
        snapshot = read_existing(path)
        if present != (snapshot is not None):
            raise Changed("storage changed during read")
        yield snapshot  # Closing the handle releases the lock, also on exceptions.


def read_existing(path):
    if metadata(path) is None:
        return None
    # A disappearance after lstat is a failed read, not a new store.
    with path.open("rb") as f:
        return f.read()


class Changed(OSError):
    """The file read under the advisory lock is no longer current."""


@contextmanager
def _verify(path, expected):
    # Keep a read handle denying in-place writes until publication. Allow
    # delete sharing for the same-directory rename. Compare the actual bytes,
    # since legacy writers may keep both size and timestamp unchanged.
    handle = None
    if os.name == "nt":
        import pywintypes
        import win32file as wf

        try:
            handle = wf.CreateFile(str(path), wf.GENERIC_READ, 5, None, wf.OPEN_EXISTING, 0x00200000, None)
        except pywintypes.error as exc:
            raise Changed("cannot verify original file") from exc
    try:
        if read_existing(path) != expected:
            raise Changed("storage changed before replacement")
        yield
    finally:
        if handle is not None:
            handle.Close()


def replace(path, data, expected=None):
    prepare(path.parent)
    tmp = path.with_name(f".{path.name}-{uuid.uuid4().hex}.tmp")
    f = _create(tmp)
    try:
        with f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if expected is None:
            # Atomic create-only. Never replace a file that appeared after read.
            if os.name == "nt":
                os.rename(tmp, path)
            else:
                os.link(tmp, path)
        else:
            with _verify(path, expected):
                _publish(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _publish(tmp, path):
    if os.name != "nt":
        os.replace(tmp, path)
        return

    # FileRenameInfoEx permits the read guard to remain open through the
    # rename. MoveFileEx (os.replace) fails while that guard is live.
    import ctypes as c

    import pywintypes
    import win32file as wf

    size = len(str(path).encode("utf-16le"))

    class RenameInfo(c.Structure):
        _fields_ = [
            ("flags", c.c_uint32),
            ("root", c.c_void_p),
            ("size", c.c_uint32),
            ("name", c.c_wchar * (size // 2 + 1)),
        ]

    set_info = c.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
    set_info.argtypes = [c.c_void_p, c.c_int, c.c_void_p, c.c_uint32]
    info = RenameInfo(3, None, size, str(path))  # REPLACE_IF_EXISTS | POSIX_SEMANTICS
    try:
        h = wf.CreateFile(str(tmp), 0x10000, 0, None, wf.OPEN_EXISTING, 0x00200000, None)
    except pywintypes.error as exc:
        raise PermissionError("cannot publish private file") from exc
    try:
        if not set_info(int(h), 22, c.byref(info), c.sizeof(info)):
            raise c.WinError(c.get_last_error())
    finally:
        h.Close()
