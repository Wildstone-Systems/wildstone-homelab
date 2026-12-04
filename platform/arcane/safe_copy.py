#!/usr/bin/env python3
"""Bounded descriptor-relative copier for reviewed Arcane definitions."""
from __future__ import annotations

import argparse
import os
from pathlib import Path, PurePosixPath
import secrets
import stat
import sys
import unicodedata
from collections.abc import Callable

MAX_ALLOWLIST_BYTES = 64 * 1024
MAX_FILES = 128
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_COMPONENT_BYTES = 255
MAX_PATH_BYTES = 4096
OPEN_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
OPEN_FILE = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
OPEN_PATH = getattr(os, "O_PATH", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
OPEN_VERIFIED_FILE = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)


class SafeCopyError(RuntimeError):
    pass


def _identity(metadata: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
    return (
        metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_nlink,
        metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns,
    )


def _directory_identity(metadata: os.stat_result) -> tuple[int, int, int]:
    return metadata.st_dev, metadata.st_ino, metadata.st_mode


def _refuse(condition: bool) -> None:
    if condition:
        raise SafeCopyError("refused")


def _read_allowlist(path: Path, operation_budget=None) -> tuple[tuple[str, ...], ...]:
    descriptor = os.open(path, OPEN_FILE)
    try:
        metadata = os.fstat(descriptor)
        _refuse(not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > MAX_ALLOWLIST_BYTES)
        if operation_budget is not None:
            operation_budget.charge_file_operation()
            operation_budget.ensure_filesystem_bytes(metadata.st_size)
        raw = os.read(descriptor, MAX_ALLOWLIST_BYTES + 1)
        if operation_budget is not None:
            operation_budget.charge_filesystem_bytes(len(raw))
        _refuse(len(raw) != metadata.st_size)
    finally:
        os.close(descriptor)
    text = raw.decode("utf-8", "strict")
    lines = text.splitlines()
    _refuse(not lines or len(lines) > MAX_FILES)
    parsed: list[tuple[str, ...]] = []
    exact: set[tuple[str, ...]] = set()
    folded: set[tuple[str, ...]] = set()
    for line in lines:
        _refuse(not line or line.startswith("/") or "\\" in line or "//" in line)
        _refuse(any(unicodedata.category(character).startswith("C") for character in line))
        _refuse(len(line.encode("utf-8")) > MAX_PATH_BYTES)
        pure = PurePosixPath(line)
        parts = pure.parts
        _refuse(str(pure) != line or not parts or any(part in {"", ".", ".."} for part in parts))
        _refuse(any(len(part.encode("utf-8")) > MAX_COMPONENT_BYTES for part in parts))
        lower = tuple(part.casefold() for part in parts)
        _refuse(parts in exact or lower in folded)
        sensitive = ("secret", "token", "password", "database", "volume", "state", "log", "socket")
        _refuse(any(part == ".git" or part.endswith((".env", ".key")) or any(word in part for word in sensitive) for part in lower))
        exact.add(parts); folded.add(lower); parsed.append(parts)
    for index, left in enumerate(parsed):
        for right in parsed[index + 1:]:
            left_fold = tuple(part.casefold() for part in left)
            right_fold = tuple(part.casefold() for part in right)
            _refuse(left_fold == right_fold[:len(left_fold)] or right_fold == left_fold[:len(right_fold)])
    return tuple(sorted(parsed))


def _open_chain(
    root_descriptor: int,
    components: tuple[str, ...],
    *,
    create: bool,
    component_hook: Callable[[tuple[str, ...]], None] | None = None,
    operation_budget=None,
) -> list[tuple[int, str, int, tuple[int, int, int]]]:
    chain: list[tuple[int, str, int, tuple[int, int, int]]] = []
    current = root_descriptor
    try:
        for index, component in enumerate(components):
            if create:
                try:
                    if operation_budget is not None:
                        operation_budget.charge_namespace_entry()
                    os.mkdir(component, 0o700, dir_fd=current)
                    if operation_budget is not None:
                        operation_budget.charge_durable_inspection()
                    os.fsync(current)
                except FileExistsError:
                    pass
            child = os.open(component, OPEN_DIRECTORY, dir_fd=current)
            metadata = os.fstat(child)
            _refuse(not stat.S_ISDIR(metadata.st_mode))
            chain.append((current, component, child, _directory_identity(metadata)))
            if component_hook is not None:
                component_hook(components[:index + 1])
            named = os.stat(component, dir_fd=current, follow_symlinks=False)
            _refuse(_directory_identity(named) != _directory_identity(metadata))
            current = child
        return chain
    except BaseException:
        for _parent, _name, descriptor, _expected in reversed(chain):
            os.close(descriptor)
        raise


def _revalidate_chain(chain: list[tuple[int, str, int, tuple[int, int, int]]]) -> None:
    for parent, name, descriptor, expected in chain:
        _refuse(_directory_identity(os.fstat(descriptor)) != expected)
        _refuse(_directory_identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != expected)


def _close_chain(chain: list[tuple[int, str, int, tuple[int, int, int]]]) -> None:
    for _parent, _name, descriptor, _expected in reversed(chain):
        os.close(descriptor)


def _read_source(
    root_descriptor: int, parts: tuple[str, ...], component_hook, file_hook,
    operation_budget=None,
) -> bytes:
    chain = _open_chain(
        root_descriptor, parts[:-1], create=False,
        component_hook=component_hook, operation_budget=operation_budget,
    )
    parent = chain[-1][2] if chain else root_descriptor
    descriptor = -1
    path_descriptor = -1
    try:
        _revalidate_chain(chain)
        _refuse(not getattr(os, "O_PATH", 0))
        path_descriptor = os.open(parts[-1], OPEN_PATH, dir_fd=parent)
        before = os.fstat(path_descriptor)
        mode = stat.S_IMODE(before.st_mode)
        _refuse(not stat.S_ISREG(before.st_mode) or before.st_nlink != 1)
        _refuse(not mode & stat.S_IRUSR or bool(mode & ~0o644))
        _refuse(before.st_size > MAX_FILE_BYTES)
        if operation_budget is not None:
            operation_budget.charge_file_operation()
            operation_budget.ensure_filesystem_bytes(before.st_size)
        if file_hook is not None:
            file_hook(parts)
        descriptor = os.open(f"/proc/self/fd/{path_descriptor}", OPEN_VERIFIED_FILE)
        _refuse(_identity(os.fstat(descriptor)) != _identity(before))
        chunks: list[bytes] = []
        remaining = before.st_size
        while remaining:
            chunk = os.read(descriptor, min(65536, remaining))
            _refuse(not chunk)
            if operation_budget is not None:
                operation_budget.charge_filesystem_bytes(len(chunk))
            chunks.append(chunk); remaining -= len(chunk)
        _refuse(bool(os.read(descriptor, 1)))
        after = os.fstat(descriptor)
        _refuse(_identity(before) != _identity(after))
        _revalidate_chain(chain)
        named = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        _refuse(_identity(named) != _identity(after))
        return b"".join(chunks)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if path_descriptor >= 0:
            os.close(path_descriptor)
        _close_chain(chain)


def _publish_destination(
    root_descriptor: int, parts: tuple[str, ...], content: bytes,
    operation_budget=None,
) -> None:
    chain = _open_chain(
        root_descriptor, parts[:-1], create=True,
        operation_budget=operation_budget,
    )
    parent = chain[-1][2] if chain else root_descriptor
    temporary = f".arcane-copy-{secrets.token_hex(16)}"
    descriptor = -1
    try:
        _revalidate_chain(chain)
        if operation_budget is not None:
            operation_budget.charge_file_operation()
            operation_budget.ensure_filesystem_bytes(len(content))
            operation_budget.charge_namespace_entry()
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600, dir_fd=parent)
        view = memoryview(content)
        while view:
            written = os.write(descriptor, view)
            _refuse(written <= 0)
            if operation_budget is not None:
                operation_budget.charge_filesystem_bytes(written)
            view = view[written:]
        if operation_budget is not None:
            operation_budget.charge_durable_inspection()
        os.fsync(descriptor); os.close(descriptor); descriptor = -1
        _revalidate_chain(chain)
        if operation_budget is not None:
            operation_budget.charge_namespace_entry()
        os.link(temporary, parts[-1], src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        if operation_budget is not None:
            operation_budget.charge_namespace_entry()
        os.unlink(temporary, dir_fd=parent)
        if operation_budget is not None:
            operation_budget.charge_durable_inspection()
        os.fsync(parent)
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
        raise
    finally:
        _close_chain(chain)


def copy_allowlisted(
    source: Path,
    destination: Path,
    allowlist: Path,
    *,
    component_hook: Callable[[tuple[str, ...]], None] | None = None,
    file_hook: Callable[[tuple[str, ...]], None] | None = None,
    operation_budget=None,
) -> None:
    paths = _read_allowlist(allowlist, operation_budget)
    source_descriptor = os.open(source, OPEN_DIRECTORY)
    destination_descriptor = os.open(destination, OPEN_DIRECTORY)
    try:
        source_identity = _directory_identity(os.fstat(source_descriptor))
        destination_identity = _directory_identity(os.fstat(destination_descriptor))
        _refuse(source_identity[:2] == destination_identity[:2])
        total = 0
        for parts in paths:
            if operation_budget is not None:
                for _component in parts:
                    # One source traversal and one destination traversal.
                    operation_budget.charge_filesystem_entry()
                    operation_budget.charge_filesystem_entry()
                    operation_budget.charge_validation_object()
            content = _read_source(
                source_descriptor, parts, component_hook, file_hook,
                operation_budget,
            )
            total += len(content); _refuse(total > MAX_TOTAL_BYTES)
            _refuse(_directory_identity(os.fstat(source_descriptor)) != source_identity)
            _refuse(_directory_identity(os.fstat(destination_descriptor)) != destination_identity)
            _publish_destination(
                destination_descriptor, parts, content, operation_budget,
            )
        _refuse(_directory_identity(os.fstat(source_descriptor)) != source_identity)
        _refuse(_directory_identity(os.fstat(destination_descriptor)) != destination_identity)
        if operation_budget is not None:
            operation_budget.charge_durable_inspection()
        os.fsync(destination_descriptor)
    finally:
        os.close(destination_descriptor)
        os.close(source_descriptor)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--allowlist", required=True, type=Path)
    try:
        arguments = parser.parse_args(argv)
        copy_allowlisted(arguments.source, arguments.destination, arguments.allowlist)
    except (SafeCopyError, OSError, UnicodeError, ValueError):
        print("safe copy refused", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
