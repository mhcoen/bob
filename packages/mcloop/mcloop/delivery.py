"""Install verified files without replacing a concurrent editor save."""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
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
        return "120000:" + hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    if not stat.S_ISREG(mode):
        raise RuntimeError(f"Unexpected project entry. Preserved {path.name}")
    with path.open("rb") as stream:
        prefix = "100755:" if mode & stat.S_IXUSR else "100644:"
        return prefix + hashlib.file_digest(stream, "sha256").hexdigest()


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


def _staging(root, names, command):
    entries = command(root, "ls-files", "--stage", "-z", "--", *names)
    return hashlib.sha256(entries).hexdigest()


def _journal(work, intent, scratch, expected, incoming, command, patch):
    """Publish recovery evidence in the private session before the first rename."""
    if patch is not None:
        (scratch / "manual.patch").write_bytes(patch)
    work.session.publish(
        install=intent,
        handoff=dict(
            revision=intent["revision"],
            directory=scratch.name,
            inode=scratch.stat().st_ino,
            before=expected,
            after={name: _contents(scratch / "after" / name) for name in incoming},
            staging=_staging(work.root, intent["paths"], command),
            manual=hashlib.sha256(patch).hexdigest() if patch is not None else None,
        ),
    )


@contextmanager
def deliver_files(work, tree, paths, command, *, intent=None, patch=None):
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
            mode = "100755:" if work.input_modes[name] & stat.S_IXUSR else "100644:"
            expected[name] = mode + hashlib.sha256(work.inputs[name]).hexdigest()
        if intent:
            _journal(work, intent, scratch, expected, incoming, command, patch)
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
    except BaseException as exc:
        _undo(root, scratch, changes)
        cleanup = True
        if isinstance(exc, OSError):
            raise RuntimeError(
                f"File changed or unavailable during delivery. Preserved {name}"
            ) from exc
        raise
    else:
        if intent:
            work.session.publish(handoff=None)
        cleanup = True
    finally:
        if cleanup:
            shutil.rmtree(scratch, ignore_errors=True)


def _backup_path(scratch, area, name):
    # Never follow a redirected directory in a project-controlled Git folder.
    path = scratch / area / name
    for parent in path.parents:
        if parent == scratch:
            break
        if parent.is_symlink():
            raise ValueError("The delivery backup directory changed.")
    return path


def _resume_file(root, scratch, name, before, after):
    """The exclusive renames themselves record which steps already happened."""
    old = _backup_path(scratch, "old", name)
    incoming = _backup_path(scratch, "after", name)
    undo = _backup_path(scratch, "undo", name)
    leaf = Path(name).name
    with _parent(root, name) as fd:
        try:
            mode = os.stat(leaf, dir_fd=fd, follow_symlinks=False).st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                raise ValueError(f"Unexpected project entry. Preserved {name}")
            present = True
        except FileNotFoundError:
            present = False

        # A save may have arrived just before capture, or through an open
        # descriptor afterwards. Return those exact bytes to a vacant name.
        for path, expected in ((undo, after), (old, before)):
            if os.path.lexists(path) and _contents(path) != expected:
                if present:
                    raise ValueError(
                        f"Two saved versions of {name}. Review {path} before continuing."
                    )
                _move(path, fd, leaf)
                return

        if os.path.lexists(undo) and after:
            # A second interruption can also occur while undoing a failed
            # transfer. The verified file may have been moved aside again.
            if not present:
                _move(undo, fd, leaf)
            return
        if after and not os.path.lexists(incoming):
            # This file was installed. Leave later saves and deletions alone.
            return
        if before and not os.path.lexists(old):
            if not present:
                return  # Deleted independently before the worker reached it.
            old.parent.mkdir(parents=True, exist_ok=True)
            _move(leaf, fd, old)
            if _contents(old) != before:
                _move(old, fd, leaf)
                return
            present = False
        if after and not present:
            _move(incoming, fd, leaf)


def resume_handoff(root, intent, journal, command, *, staged):
    """Complete an interrupted transfer under the project and worker locks."""
    revision = intent["revision"]
    names = intent["paths"]
    before, after = journal["before"], journal["after"]
    paths = before.keys() | after.keys()
    directory = journal["directory"]
    if (
        journal["revision"] != revision
        or not re.fullmatch(r"mcloop-delivery-[a-z0-9_]+", directory)
        or not paths <= set(names)
        or (not journal["manual"] and paths != set(names))
        or intent["plan"] not in after
    ):
        raise ValueError("The recorded file handoff changed.")
    scratch = Path(git(root, "rev-parse", "--absolute-git-dir")) / directory
    if scratch.is_symlink() or not scratch.is_dir() or scratch.stat().st_ino != journal["inode"]:
        raise ValueError("The delivery backup directory changed. Inspect the checkout.")
    if not staged and _staging(root, names, command) != journal["staging"]:
        raise ValueError("Staged task files changed. Kept all edits.")
    patch = None
    if journal["manual"]:
        source = scratch / "manual.patch"
        if source.is_symlink() or not source.is_file():
            raise ValueError("Missing manual staging patch.")
        patch = source.read_bytes()
        if hashlib.sha256(patch).hexdigest() != journal["manual"]:
            raise ValueError("The manual staging patch changed.")
    for name, signature in after.items():
        source = _backup_path(scratch, "after", name)
        if os.path.lexists(source) and _contents(source) != signature:
            raise ValueError(f"The verified replacement changed for {name}.")
    for name in sorted(paths):
        _resume_file(root, scratch, name, before.get(name), after.get(name))
    # Do not discard a second save through an old open descriptor, even if
    # it arrived while another file was being recovered.
    for area, versions in (("old", before), ("undo", after)):
        for name, signature in versions.items():
            backup = _backup_path(scratch, area, name)
            if os.path.lexists(backup) and _contents(backup) != signature:
                raise ValueError(f"Another save arrived. Review {backup} before continuing.")
    plan = root / intent["plan"]
    if not plan.is_file() or plan.is_symlink() or _contents(plan) != after[intent["plan"]]:
        raise ValueError(
            f"Preserved {plan.name}. Reconcile it with {revision[:12]} before finishing."
        )
    if not staged:
        stage_files(root, intent["base"], revision, patch, command)
    return scratch


def stage_files(root, base, revision, patch, command):
    if patch is None:
        # Git's two-tree merge holds the index lock and refuses overlapping staging.
        command(root, "read-tree", "-i", "-m", base, revision)
    else:
        command(root, "apply", "--cached", "-", data=patch)
