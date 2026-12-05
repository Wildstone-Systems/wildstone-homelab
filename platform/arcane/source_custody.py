#!/usr/bin/env python3
"""Relocate a stopped Arcane project into private source custody."""

from __future__ import annotations

import argparse
import ctypes
import errno
import json
import os
import re
import stat
import sys
from pathlib import Path

RENAME_NOREPLACE = 1
MAX_PROJECT_OBJECTS = 256
MAX_PROJECT_DEPTH = 16
_SESSION_RE = re.compile(r"[0-9a-f]{32}\Z")
_NOFOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
_NOFOLLOW_FILE = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW


class CustodyError(Exception):
    pass


def _canonical_absolute(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or os.path.normpath(value) != value:
        raise CustodyError
    return path


def _real(fd: int) -> Path:
    return Path(os.path.realpath(f"/proc/self/fd/{fd}"))


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _open_private_root(path: Path) -> int:
    fd = os.open(path, _NOFOLLOW_DIR)
    details = os.fstat(fd)
    if details.st_uid != os.geteuid() or stat.S_IMODE(details.st_mode) != 0o700:
        os.close(fd)
        raise CustodyError
    return fd


def _rename_noreplace(old_fd: int, old: str, new_fd: int, new: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise CustodyError
    renameat2.argtypes = (
        ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    if renameat2(old_fd, os.fsencode(old), new_fd, os.fsencode(new), RENAME_NOREPLACE):
        error = ctypes.get_errno()
        if error in (errno.EEXIST, errno.ENOTEMPTY):
            raise CustodyError
        raise CustodyError(error)


def _seal_tree(directory_fd: int, *, depth: int = 0,
               objects: list[int] | None = None) -> None:
    """Make one bounded descriptor tree read-only without following links."""
    if depth > MAX_PROJECT_DEPTH:
        raise CustodyError
    if objects is None:
        objects = [0]
    for entry in os.scandir(directory_fd):
        objects[0] += 1
        if objects[0] > MAX_PROJECT_OBJECTS:
            raise CustodyError
        details = entry.stat(follow_symlinks=False)
        if stat.S_ISLNK(details.st_mode):
            raise CustodyError
        if stat.S_ISDIR(details.st_mode):
            child = os.open(entry.name, _NOFOLLOW_DIR, dir_fd=directory_fd)
            try:
                _seal_tree(child, depth=depth + 1, objects=objects)
                os.fchmod(child, 0o500)
                os.fsync(child)
            finally:
                os.close(child)
        elif stat.S_ISREG(details.st_mode):
            if details.st_nlink != 1:
                raise CustodyError
            child = os.open(entry.name, _NOFOLLOW_FILE, dir_fd=directory_fd)
            try:
                os.fchmod(child, 0o500 if details.st_mode & 0o111 else 0o400)
                os.fsync(child)
            finally:
                os.close(child)
        else:
            raise CustodyError
    os.fchmod(directory_fd, 0o500)
    os.fsync(directory_fd)


def relocate(args: argparse.Namespace) -> dict[str, str]:
    source = _canonical_absolute(args.source)
    arcane = _canonical_absolute(args.arcane_root)
    custody = _canonical_absolute(args.custody_root)
    transaction = _canonical_absolute(args.transaction_root)
    if not _SESSION_RE.fullmatch(args.session_id):
        raise CustodyError
    if source.name in ("", ".", ".."):
        raise CustodyError

    arcane_fd = os.open(arcane, _NOFOLLOW_DIR)
    source_parent_fd = os.open(source.parent, _NOFOLLOW_DIR)
    custody_fd = _open_private_root(custody)
    transaction_fd = _open_private_root(transaction)
    session_fd = -1
    source_fd = -1
    session_name = "custody-" + args.session_id
    renamed = False
    try:
        arcane_real = _real(arcane_fd)
        source_parent_real = _real(source_parent_fd)
        custody_real = _real(custody_fd)
        transaction_real = _real(transaction_fd)
        source_real = source_parent_real / source.name
        if not _inside(source_real, arcane_real):
            raise CustodyError
        if custody_real == transaction_real:
            raise CustodyError
        custody_identity = (os.fstat(custody_fd).st_dev, os.fstat(custody_fd).st_ino)
        transaction_identity = (os.fstat(transaction_fd).st_dev,
                                os.fstat(transaction_fd).st_ino)
        if custody_identity == transaction_identity:
            raise CustodyError
        if (_inside(custody_real, transaction_real) or
                _inside(transaction_real, custody_real) or
                _inside(custody_real, arcane_real) or
                _inside(transaction_real, arcane_real)):
            raise CustodyError
        if os.listdir(transaction_fd):
            raise CustodyError
        if os.fstat(source_parent_fd).st_dev != os.fstat(custody_fd).st_dev:
            raise CustodyError
        if any(name.casefold() == session_name.casefold() for name in os.listdir(custody_fd)):
            raise CustodyError

        source_fd = os.open(source.name, _NOFOLLOW_DIR, dir_fd=source_parent_fd)
        source_before = os.fstat(source_fd)
        if not stat.S_ISDIR(source_before.st_mode):
            raise CustodyError
        os.mkdir(session_name, 0o700, dir_fd=custody_fd)
        session_fd = os.open(session_name, _NOFOLLOW_DIR, dir_fd=custody_fd)
        if os.listdir(session_fd):
            raise CustodyError
        os.fsync(custody_fd)

        # Revalidate dev, inode, type, and mode immediately before renameat2.
        source_now = os.stat(source.name, dir_fd=source_parent_fd, follow_symlinks=False)
        identity = lambda value: (
            value.st_dev, value.st_ino, stat.S_IFMT(value.st_mode),
            stat.S_IMODE(value.st_mode),
        )
        if identity(source_now) != identity(source_before):
            raise CustodyError
        if any(name.casefold() == "source" for name in os.listdir(session_fd)):
            raise CustodyError
        _rename_noreplace(source_parent_fd, source.name, session_fd, "source")
        renamed = True
        relocated = os.stat("source", dir_fd=session_fd, follow_symlinks=False)
        if identity(relocated) != identity(source_before):
            raise CustodyError
        try:
            os.stat(source.name, dir_fd=source_parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise CustodyError
        _seal_tree(source_fd)
        sealed = os.fstat(source_fd)
        if ((sealed.st_dev, sealed.st_ino, stat.S_IFMT(sealed.st_mode)) !=
                (source_before.st_dev, source_before.st_ino,
                 stat.S_IFMT(source_before.st_mode)) or
                stat.S_IMODE(sealed.st_mode) != 0o500):
            raise CustodyError
        os.fsync(source_parent_fd)
        os.fsync(session_fd)
        os.fsync(custody_fd)
        if os.listdir(transaction_fd):
            raise CustodyError
        return {"result": "relocated", "session": session_name}
    except BaseException:
        if not renamed and session_fd >= 0:
            try:
                os.close(session_fd)
            finally:
                session_fd = -1
            try:
                os.rmdir(session_name, dir_fd=custody_fd)
                os.fsync(custody_fd)
            except OSError:
                pass
        raise
    finally:
        for fd in (source_fd, session_fd, transaction_fd, custody_fd,
                   source_parent_fd, arcane_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    sub = parser.add_subparsers(dest="command", required=True)
    relocate_parser = sub.add_parser("relocate", add_help=False)
    for name in ("source", "arcane-root", "custody-root", "transaction-root", "session-id"):
        relocate_parser.add_argument("--" + name, required=True)
    return parser


def main() -> int:
    try:
        args = _parser().parse_args()
        result = relocate(args)
    except BaseException:
        sys.stdout.write('{"result":"relocation-refused"}\n')
        return 2
    sys.stdout.write(json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
