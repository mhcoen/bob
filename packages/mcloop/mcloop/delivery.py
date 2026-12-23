"""Install verified files without replacing a concurrent editor save."""

from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from functools import cache
from pathlib import Path

from mcloop.desktop import git


def _contents(path):
    """Compare actual checkout bytes, file type and Git's executable bit."""
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        return b"120000", os.fsencode(os.readlink(path))
    if not stat.S_ISREG(mode):
        raise RuntimeError(f"Unexpected project entry. Preserved {path.name}")
    with path.open("rb") as stream:
        return (
            b"100755" if mode & stat.S_IXUSR else b"100644",
            hashlib.file_digest(stream, "sha256").digest(),
        )


def _checkout(repo, tree, names, directory, command):
    """Materialize only task paths, with Git's checkout filters, outside the project files."""
    directory.mkdir()
    entries = command(repo, "ls-tree", "-z", tree, "--", *names)
    present = []
    for record in entries.split(b"\0"):
        if not record:
            continue
        info, path = record.split(b"\t", 1)
        if info.split()[1] != b"blob":
            raise RuntimeError("Cannot deliver a directory or submodule over an existing entry.")
        present.append(path)
    if present:
        index = directory.with_suffix(".index")
        command(repo, "read-tree", tree, index=index)
        command(
            repo,
            "checkout-index",
            "--prefix=" + str(directory) + "/",
            "-z",
            "--stdin",
            index=index,
            data=b"\0".join(present) + b"\0",
        )
    return set(map(os.fsdecode, present))


@contextmanager
def _parent(root, name):
    """Pin the destination directory and never follow a substituted parent link."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(root, flags)
    try:
        for part in Path(name).parts[:-1]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                os.mkdir(part, dir_fd=fd)
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@cache
def _exclusive_rename():
    # Python's os.rename always allows replacement on POSIX. A link/unlink
    # pair would expose a multiply linked file to concurrent document readers.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, flag = libc.renameatx_np, 4  # RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        rename, flag = libc.renameat2, 1  # RENAME_NOREPLACE
    else:
        raise RuntimeError("This platform lacks exclusive file delivery. Kept the candidate.")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    return rename, flag


def _move(source, fd, destination):
    rename, flag = _exclusive_rename()
    # The scratch path is absolute. The project leaf is relative to the pinned fd.
    if rename(fd, os.fsencode(source), fd, os.fsencode(destination), flag):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def _undo_one(root, scratch, name, installed):
    old = scratch / "old" / name
    leaf = Path(name).name
    with _parent(root, name) as fd:
        if installed is not None:
            displaced = scratch / "undo" / name
            displaced.parent.mkdir(parents=True, exist_ok=True)
            _move(leaf, fd, displaced)
            if displaced.lstat().st_ino != installed[0] or _contents(displaced) != installed[1]:
                _move(displaced, fd, leaf)
                raise RuntimeError("Edited during rollback")
        if os.path.lexists(old):
            _move(old, fd, leaf)


def _undo(root, scratch, changes):
    """One collision must not prevent restoring other files, including the checklist."""
    conflict = None
    for name, installed in reversed(changes.items()):
        try:
            _undo_one(root, scratch, name, installed)
        except (OSError, RuntimeError) as exc:
            conflict = exc
    if conflict:
        raise RuntimeError(
            f"Concurrent saves. Preserved recovery files in {scratch}"
        ) from conflict


@contextmanager
def deliver_files(work, tree, paths, command):
    """Claim each old inode, validate it, then publish only to an empty name.

    A save before rename is checked *after* capture. A later save wins the
    exclusive rename. Rollback never uses a check followed by a blind replace.
    """
    names = sorted(paths)
    if not names:
        yield
        return
    root = work.root
    scratch = Path(
        tempfile.mkdtemp(
            prefix="mcloop-delivery-", dir=git(root, "rev-parse", "--absolute-git-dir")
        )
    )
    changes = {}
    cleanup = False
    name = names[0]
    try:
        before = scratch / "before"
        after = scratch / "after"
        existing = _checkout(root, work.base, names, before, command)
        incoming = _checkout(work.path, tree, names, after, command)
        expected = {name: _contents(before / name) for name in existing}
        for name in work.included.intersection(names):
            mode = b"100755" if work.input_modes[name] & stat.S_IXUSR else b"100644"
            expected[name] = (mode, hashlib.sha256(work.inputs[name]).digest())
        for name in names:
            old = scratch / "old" / name
            leaf = Path(name).name
            source = after / name
            if name in incoming:
                installed = source.lstat().st_ino, _contents(source)
            with _parent(root, name) as fd:
                if name in expected:
                    old.parent.mkdir(parents=True, exist_ok=True)
                    mode = os.stat(leaf, dir_fd=fd, follow_symlinks=False).st_mode
                    if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                        raise RuntimeError(f"Unexpected project entry. Preserved {name}")
                    _move(leaf, fd, old)
                    changes[name] = None
                    if _contents(old) != expected[name]:
                        raise RuntimeError(f"Saved during delivery. Preserved {name}")
                if name in incoming:
                    _move(source, fd, leaf)
                    changes[name] = installed
        # Editors can write through a descriptor opened before the rename.
        for name, signature in expected.items():
            if _contents(scratch / "old" / name) != signature:
                raise RuntimeError(f"Saved during delivery. Preserved {name}")
        yield
        cleanup = True
    except BaseException as exc:
        _undo(root, scratch, changes)
        cleanup = True
        if isinstance(exc, OSError):
            raise RuntimeError(
                f"File changed or unavailable during delivery. Preserved {name}"
            ) from exc
        raise
    finally:
        if cleanup:
            shutil.rmtree(scratch, ignore_errors=True)
