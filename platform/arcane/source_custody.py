#!/usr/bin/env python3
"""Relocate a stopped Arcane project into private source custody."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import stat
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable

RENAME_NOREPLACE = 1
MAX_PROJECT_OBJECTS = 256
MAX_PROJECT_FILES = 256
MAX_PROJECT_TOTAL_BYTES = 16 * 1024 * 1024
MAX_PROJECT_DEPTH = 16
MAX_PATH_BYTES = 4096
MAX_COMPONENT_BYTES = 255
MAX_CUSTODY_SESSIONS = 256
_READ_BYTES = 64 * 1024
_SESSION_RE = re.compile(r"[0-9a-f]{32}\Z")
_NOFOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
_NOFOLLOW_FILE = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
_TEST_FAULT_INJECTOR: Callable[[str, str | None], None] | None = None


class CustodyError(Exception):
    pass


@dataclass(frozen=True)
class SourceCustodyLimits:
    elapsed_seconds: float = 15.0
    entries: int = MAX_PROJECT_OBJECTS * 10 + 128
    files: int = MAX_PROJECT_FILES * 4
    bytes: int = MAX_PROJECT_TOTAL_BYTES * 4
    objects: int = MAX_PROJECT_OBJECTS
    depth: int = MAX_PROJECT_DEPTH


@dataclass
class SourceCustodyBudget:
    limits: SourceCustodyLimits = field(default_factory=SourceCustodyLimits)
    started: float = field(default_factory=time.monotonic)
    entries: int = 0
    files: int = 0
    bytes: int = 0
    objects: int = 0

    @classmethod
    def for_tests(cls, *, entries: int) -> SourceCustodyBudget:
        return cls(SourceCustodyLimits(
            elapsed_seconds=60.0,
            entries=entries,
            files=MAX_PROJECT_FILES * 4,
            bytes=MAX_PROJECT_TOTAL_BYTES * 4,
            objects=MAX_PROJECT_OBJECTS,
            depth=MAX_PROJECT_DEPTH,
        ))

    def check(self) -> None:
        if time.monotonic() - self.started > self.limits.elapsed_seconds:
            raise CustodyError

    def charge_entry(self) -> None:
        self.check()
        self.entries += 1
        if self.entries > self.limits.entries:
            raise CustodyError

    def charge_object(self, depth: int) -> None:
        self.check()
        if depth > self.limits.depth:
            raise CustodyError
        self.objects += 1
        if self.objects > self.limits.objects:
            raise CustodyError

    def charge_file(self, size: int) -> None:
        self.check()
        self.files += 1
        self.bytes += size
        if self.files > self.limits.files or self.bytes > self.limits.bytes:
            raise CustodyError

    def charge_bytes(self, amount: int) -> None:
        self.check()
        self.bytes += amount
        if self.bytes > self.limits.bytes:
            raise CustodyError


def _fault(event: str, name: str | None = None) -> None:
    callback = _TEST_FAULT_INJECTOR
    if callback is not None:
        callback(event, name)


def _canonical_component(component: str) -> None:
    try:
        encoded = component.encode("utf-8", "strict")
    except UnicodeError as exc:
        raise CustodyError from exc
    forbidden = False
    for character in component:
        codepoint = ord(character)
        category = unicodedata.category(character)
        if (category.startswith(("C", "Z")) or
                0xFE00 <= codepoint <= 0xFE0F or
                0xE0100 <= codepoint <= 0xE01EF):
            forbidden = True
            break
    if (not component or component in (".", "..") or len(encoded) > MAX_COMPONENT_BYTES or
            unicodedata.normalize("NFC", component) != component or
            component != component.strip() or forbidden):
        raise CustodyError


def _canonical_absolute(value: str) -> tuple[str, ...]:
    if type(value) is not str or not value.startswith("/") or value == "/":
        raise CustodyError
    try:
        encoded = value.encode("utf-8", "strict")
    except UnicodeError as exc:
        raise CustodyError from exc
    if len(encoded) > MAX_PATH_BYTES:
        raise CustodyError
    if value.endswith("/") or "//" in value or "\\" in value or os.path.normpath(value) != value:
        raise CustodyError
    components = tuple(value[1:].split("/"))
    for component in components:
        _canonical_component(component)
    return components


def _signature(value: os.stat_result) -> tuple[int, ...]:
    return (
        value.st_dev, value.st_ino, stat.S_IFMT(value.st_mode),
        stat.S_IMODE(value.st_mode), value.st_nlink, value.st_uid, value.st_gid,
        value.st_size, value.st_mtime_ns, value.st_ctime_ns,
    )


def _identity(value: os.stat_result) -> tuple[int, int, int]:
    return value.st_dev, value.st_ino, stat.S_IFMT(value.st_mode)


@dataclass
class _DirectoryChain:
    components: tuple[str, ...]
    fds: list[int]
    snapshots: list[os.stat_result]

    @property
    def fd(self) -> int:
        return self.fds[-1]

    @property
    def identities(self) -> tuple[tuple[int, int, int], ...]:
        return tuple(_identity(item) for item in self.snapshots)

    def revalidate(self) -> None:
        for index, name in enumerate(self.components, start=1):
            observed = os.stat(name, dir_fd=self.fds[index - 1], follow_symlinks=False)
            actual = os.fstat(self.fds[index])
            if _signature(observed) != _signature(self.snapshots[index]):
                raise CustodyError
            if _signature(actual) != _signature(self.snapshots[index]):
                raise CustodyError

    def refresh_final(self) -> None:
        if not self.components:
            raise CustodyError
        observed = os.stat(
            self.components[-1], dir_fd=self.fds[-2], follow_symlinks=False,
        )
        actual = os.fstat(self.fds[-1])
        baseline = self.snapshots[-1]
        if (_identity(observed) != _identity(baseline) or
                _identity(actual) != _identity(baseline) or
                stat.S_IMODE(observed.st_mode) != stat.S_IMODE(baseline.st_mode) or
                observed.st_uid != baseline.st_uid):
            raise CustodyError
        self.snapshots[-1] = actual

    def close(self) -> None:
        for fd in reversed(self.fds):
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds.clear()


def _open_directory_chain(components: tuple[str, ...]) -> _DirectoryChain:
    root_fd = os.open("/", _NOFOLLOW_DIR)
    fds = [root_fd]
    snapshots = [os.fstat(root_fd)]
    try:
        for component in components:
            parent_fd = fds[-1]
            observed = os.stat(component, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISDIR(observed.st_mode):
                raise CustodyError
            _fault("before_component_open", component)
            child_fd = os.open(component, _NOFOLLOW_DIR, dir_fd=parent_fd)
            _fault("after_component_open", component)
            actual = os.fstat(child_fd)
            if _signature(observed) != _signature(actual):
                os.close(child_fd)
                raise CustodyError
            fds.append(child_fd)
            snapshots.append(actual)
        chain = _DirectoryChain(components, fds, snapshots)
        chain.revalidate()
        return chain
    except BaseException:
        for fd in reversed(fds):
            try:
                os.close(fd)
            except OSError:
                pass
        raise


def _scan_bounded(fd: int, budget: SourceCustodyBudget, *, local_limit: int) -> list[str]:
    names: list[str] = []
    with os.scandir(fd) as iterator:
        for entry in iterator:
            budget.charge_entry()
            names.append(entry.name)
            if len(names) > local_limit:
                raise CustodyError
    return names


def _require_empty(fd: int, budget: SourceCustodyBudget) -> None:
    if _scan_bounded(fd, budget, local_limit=0):
        raise CustodyError


def _require_exact_names(fd: int, expected: set[str], budget: SourceCustodyBudget,
                         *, local_limit: int) -> None:
    names = _scan_bounded(fd, budget, local_limit=local_limit)
    if len(names) != len(expected) or set(names) != expected:
        raise CustodyError


def _require_session_source(fd: int, expected: os.stat_result,
                            budget: SourceCustodyBudget) -> None:
    names = _scan_bounded(fd, budget, local_limit=1)
    if names != ["source"]:
        raise CustodyError
    observed = os.stat("source", dir_fd=fd, follow_symlinks=False)
    if _signature(observed) != _signature(expected):
        raise CustodyError


def _digest_fd(fd: int, budget: SourceCustodyBudget, size: int, *, reverse: bool) -> str:
    budget.charge_file(size)
    digest = hashlib.sha256()
    if not reverse:
        os.lseek(fd, 0, os.SEEK_SET)
        remaining = size
        while remaining:
            budget.check()
            chunk = os.read(fd, min(_READ_BYTES, remaining))
            if not chunk:
                raise CustodyError
            digest.update(chunk)
            remaining -= len(chunk)
    else:
        end = size
        chunks: list[bytes] = []
        while end:
            budget.check()
            start = max(0, end - _READ_BYTES)
            chunk = os.pread(fd, end - start, start)
            if len(chunk) != end - start:
                raise CustodyError
            chunks.append(chunk)
            end = start
        for chunk in reversed(chunks):
            digest.update(chunk)
    if os.fstat(fd).st_size != size:
        raise CustodyError
    return digest.hexdigest()


@dataclass
class _TreeNode:
    name: str
    fd: int
    parent_fd: int
    initial: os.stat_result
    digest: str | None = None
    children: list[_TreeNode] = field(default_factory=list)
    sealed: os.stat_result | None = None

    @property
    def directory(self) -> bool:
        return stat.S_ISDIR(self.initial.st_mode)

    def close(self) -> None:
        for child in reversed(self.children):
            child.close()
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.fd = -1


def _validate_entry_name(name: str) -> None:
    if type(name) is not str:
        raise CustodyError
    _canonical_component(name)


def _capture_tree(directory_fd: int, budget: SourceCustodyBudget, *, depth: int) -> list[_TreeNode]:
    observations: list[tuple[str, os.stat_result]] = []
    folded: set[str] = set()
    with os.scandir(directory_fd) as iterator:
        for entry in iterator:
            budget.charge_entry()
            budget.charge_object(depth)
            if len(observations) >= MAX_PROJECT_OBJECTS:
                raise CustodyError
            _validate_entry_name(entry.name)
            folded_name = entry.name.casefold()
            if folded_name in folded:
                raise CustodyError
            folded.add(folded_name)
            observations.append((entry.name, entry.stat(follow_symlinks=False)))
    observations.sort(key=lambda item: item[0].encode("utf-8"))
    nodes: list[_TreeNode] = []
    try:
        for name, observed in observations:
            if stat.S_ISDIR(observed.st_mode):
                flags = _NOFOLLOW_DIR
            elif stat.S_ISREG(observed.st_mode) and observed.st_nlink == 1:
                flags = _NOFOLLOW_FILE
            else:
                raise CustodyError
            _fault("before_entry_open", name)
            child_fd = os.open(name, flags, dir_fd=directory_fd)
            _fault("after_entry_open", name)
            actual = os.fstat(child_fd)
            if _signature(observed) != _signature(actual):
                os.close(child_fd)
                raise CustodyError
            node = _TreeNode(name, child_fd, directory_fd, actual)
            nodes.append(node)
            if node.directory:
                node.children = _capture_tree(child_fd, budget, depth=depth + 1)
            else:
                if actual.st_size > MAX_PROJECT_TOTAL_BYTES:
                    raise CustodyError
                node.digest = _digest_fd(child_fd, budget, actual.st_size, reverse=False)
        _revalidate_namespace(directory_fd, nodes, budget, sealed=False)
        return nodes
    except BaseException:
        for node in reversed(nodes):
            node.close()
        raise


def _expected(node: _TreeNode, sealed: bool) -> os.stat_result:
    if sealed:
        if node.sealed is None:
            raise CustodyError
        return node.sealed
    return node.initial


def _revalidate_namespace(directory_fd: int, nodes: list[_TreeNode],
                          budget: SourceCustodyBudget, *, sealed: bool) -> None:
    observed: dict[str, os.stat_result] = {}
    with os.scandir(directory_fd) as iterator:
        for entry in iterator:
            budget.charge_entry()
            if len(observed) >= MAX_PROJECT_OBJECTS:
                raise CustodyError
            _validate_entry_name(entry.name)
            if entry.name in observed:
                raise CustodyError
            observed[entry.name] = entry.stat(follow_symlinks=False)
    if set(observed) != {node.name for node in nodes}:
        raise CustodyError
    for node in nodes:
        expected = _expected(node, sealed)
        if _signature(observed[node.name]) != _signature(expected):
            raise CustodyError
        if _signature(os.fstat(node.fd)) != _signature(expected):
            raise CustodyError


def _revalidate_tree(directory_fd: int, nodes: list[_TreeNode],
                     budget: SourceCustodyBudget, *, sealed: bool,
                     reverse: bool) -> None:
    _revalidate_namespace(directory_fd, nodes, budget, sealed=sealed)
    ordered = reversed(nodes) if reverse else iter(nodes)
    for node in ordered:
        expected = _expected(node, sealed)
        membership = os.stat(node.name, dir_fd=node.parent_fd, follow_symlinks=False)
        if _signature(membership) != _signature(expected):
            raise CustodyError
        if node.directory:
            _revalidate_tree(node.fd, node.children, budget,
                             sealed=sealed, reverse=reverse)
        else:
            if _digest_fd(node.fd, budget, expected.st_size, reverse=reverse) != node.digest:
                raise CustodyError
            if _signature(os.fstat(node.fd)) != _signature(expected):
                raise CustodyError


def _seal_tree(directory_fd: int, nodes: list[_TreeNode], budget: SourceCustodyBudget) -> None:
    for node in nodes:
        budget.check()
        if _signature(os.fstat(node.fd)) != _signature(node.initial):
            raise CustodyError
        if node.directory:
            _seal_tree(node.fd, node.children, budget)
            os.fchmod(node.fd, 0o500)
        else:
            os.fchmod(node.fd, 0o500 if node.initial.st_mode & 0o111 else 0o400)
        os.fsync(node.fd)
        node.sealed = os.fstat(node.fd)
        if _identity(node.sealed) != _identity(node.initial):
            raise CustodyError
    os.fchmod(directory_fd, 0o500)
    os.fsync(directory_fd)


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


def _same_object_at(fd: int, name: str, expected: os.stat_result) -> bool:
    try:
        return _identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) == _identity(expected)
    except OSError:
        return False


def _same_signature_at(fd: int, name: str, expected: os.stat_result) -> bool:
    try:
        return _signature(os.stat(name, dir_fd=fd, follow_symlinks=False)) == _signature(expected)
    except OSError:
        return False


def _absent_at(fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _roots_are_disjoint(arcane: _DirectoryChain, source_parent: _DirectoryChain,
                        custody: _DirectoryChain, transaction: _DirectoryChain) -> None:
    arcane_identity = arcane.identities[-1]
    if arcane_identity not in source_parent.identities:
        raise CustodyError
    custody_identity = custody.identities[-1]
    transaction_identity = transaction.identities[-1]
    if custody_identity == transaction_identity:
        raise CustodyError
    if custody_identity in transaction.identities or transaction_identity in custody.identities:
        raise CustodyError
    source_parent_identity = source_parent.identities[-1]
    if (custody_identity in source_parent.identities or
            transaction_identity in source_parent.identities or
            source_parent_identity in custody.identities or
            source_parent_identity in transaction.identities):
        raise CustodyError
    if custody_identity in arcane.identities or arcane_identity in custody.identities:
        raise CustodyError
    if transaction_identity in arcane.identities or arcane_identity in transaction.identities:
        raise CustodyError


def _revalidate_chains(*chains: _DirectoryChain) -> None:
    for chain in chains:
        chain.revalidate()


@dataclass(frozen=True)
class _Arguments:
    source: str
    arcane_root: str
    custody_root: str
    transaction_root: str
    session_id: str


def relocate(args: object) -> dict[str, str]:
    if type(args) is not _Arguments:
        raise CustodyError
    values = tuple(object.__getattribute__(args, name) for name in (
        "source", "arcane_root", "custody_root", "transaction_root", "session_id",
    ))
    if any(type(value) is not str for value in values):
        raise CustodyError
    args = _Arguments(*values)
    source_components = _canonical_absolute(args.source)
    arcane_components = _canonical_absolute(args.arcane_root)
    custody_components = _canonical_absolute(args.custody_root)
    transaction_components = _canonical_absolute(args.transaction_root)
    if type(args.session_id) is not str or not _SESSION_RE.fullmatch(args.session_id):
        raise CustodyError
    source_name = source_components[-1]
    session_name = "custody-" + args.session_id
    budget = SourceCustodyBudget()
    chains: list[_DirectoryChain] = []
    source_fd = -1
    session_fd = -1
    tree: list[_TreeNode] = []
    source_before: os.stat_result | None = None
    try:
        arcane = _open_directory_chain(arcane_components)
        chains.append(arcane)
        source_parent = _open_directory_chain(source_components[:-1])
        chains.append(source_parent)
        custody = _open_directory_chain(custody_components)
        chains.append(custody)
        transaction = _open_directory_chain(transaction_components)
        chains.append(transaction)
        _roots_are_disjoint(arcane, source_parent, custody, transaction)
        for private in (custody, transaction):
            details = os.fstat(private.fd)
            if details.st_uid != os.geteuid() or stat.S_IMODE(details.st_mode) != 0o700:
                raise CustodyError
        _require_empty(transaction.fd, budget)
        custody_names = _scan_bounded(
            custody.fd, budget, local_limit=MAX_CUSTODY_SESSIONS,
        )
        if len({name.casefold() for name in custody_names}) != len(custody_names):
            raise CustodyError
        if any(name.casefold() == session_name.casefold() for name in custody_names):
            raise CustodyError
        if os.fstat(source_parent.fd).st_dev != os.fstat(custody.fd).st_dev:
            raise CustodyError

        observed = os.stat(source_name, dir_fd=source_parent.fd, follow_symlinks=False)
        if not stat.S_ISDIR(observed.st_mode):
            raise CustodyError
        _fault("before_source_open", source_name)
        source_fd = os.open(source_name, _NOFOLLOW_DIR, dir_fd=source_parent.fd)
        _fault("after_source_open", source_name)
        source_before = os.fstat(source_fd)
        if _signature(observed) != _signature(source_before):
            raise CustodyError
        tree = _capture_tree(source_fd, budget, depth=1)
        _fault("before_pre_rename_revalidation")
        _revalidate_tree(source_fd, tree, budget, sealed=False, reverse=False)
        _revalidate_chains(arcane, source_parent, custody, transaction)
        if (_signature(os.fstat(source_fd)) != _signature(source_before) or
                not _same_signature_at(source_parent.fd, source_name, source_before)):
            raise CustodyError
        _require_empty(transaction.fd, budget)

        os.mkdir(session_name, 0o700, dir_fd=custody.fd)
        session_observed = os.stat(session_name, dir_fd=custody.fd, follow_symlinks=False)
        session_fd = os.open(session_name, _NOFOLLOW_DIR, dir_fd=custody.fd)
        if _signature(session_observed) != _signature(os.fstat(session_fd)):
            raise CustodyError
        _require_empty(session_fd, budget)
        os.fsync(custody.fd)
        custody.refresh_final()
        expected_custody_names = set(custody_names) | {session_name}
        _require_exact_names(
            custody.fd, expected_custody_names, budget,
            local_limit=MAX_CUSTODY_SESSIONS + 1,
        )
        _revalidate_chains(arcane, source_parent, custody, transaction)
        _revalidate_tree(source_fd, tree, budget, sealed=False, reverse=True)
        if (_signature(os.fstat(source_fd)) != _signature(source_before) or
                not _same_signature_at(source_parent.fd, source_name, source_before)):
            raise CustodyError
        _require_empty(transaction.fd, budget)
        _require_empty(session_fd, budget)

        _rename_noreplace(source_parent.fd, source_name, session_fd, "source")
        if not _absent_at(source_parent.fd, source_name):
            raise CustodyError
        if not _same_object_at(session_fd, "source", source_before):
            raise CustodyError
        relocated_root = os.fstat(source_fd)
        if (_identity(relocated_root) != _identity(source_before) or
                stat.S_IMODE(relocated_root.st_mode) !=
                stat.S_IMODE(source_before.st_mode)):
            raise CustodyError
        _require_session_source(session_fd, relocated_root, budget)
        source_parent.refresh_final()
        if source_parent.identities[-1] == arcane.identities[-1]:
            arcane.refresh_final()
        _seal_tree(source_fd, tree, budget)
        sealed_root = os.fstat(source_fd)
        if (_identity(sealed_root) != _identity(source_before) or
                stat.S_IMODE(sealed_root.st_mode) != 0o500):
            raise CustodyError
        _fault("before_final_revalidation")
        if _signature(os.fstat(source_fd)) != _signature(sealed_root):
            raise CustodyError
        _revalidate_tree(source_fd, tree, budget, sealed=True, reverse=True)
        if _signature(os.fstat(source_fd)) != _signature(sealed_root):
            raise CustodyError
        _revalidate_chains(arcane, source_parent, custody, transaction)
        if not _absent_at(source_parent.fd, source_name):
            raise CustodyError
        if not _same_object_at(session_fd, "source", sealed_root):
            raise CustodyError
        _require_session_source(session_fd, sealed_root, budget)
        _require_exact_names(
            custody.fd, expected_custody_names, budget,
            local_limit=MAX_CUSTODY_SESSIONS + 1,
        )
        _require_empty(transaction.fd, budget)
        os.fsync(source_parent.fd)
        os.fsync(session_fd)
        os.fsync(custody.fd)
        _fault("before_return_revalidation")
        _revalidate_chains(arcane, source_parent, custody, transaction)
        if (_signature(os.fstat(source_fd)) != _signature(sealed_root) or
                not _absent_at(source_parent.fd, source_name)):
            raise CustodyError
        _require_session_source(session_fd, sealed_root, budget)
        _require_exact_names(
            custody.fd, expected_custody_names, budget,
            local_limit=MAX_CUSTODY_SESSIONS + 1,
        )
        _require_empty(transaction.fd, budget)
        return {"result": "relocated", "session": session_name}
    except BaseException:
        if source_before is not None and session_fd >= 0:
            old_exact = _same_object_at(chains[1].fd, source_name, source_before)
            destination_absent = _absent_at(session_fd, "source")
            if old_exact and destination_absent:
                emergency = SourceCustodyBudget.for_tests(entries=1)
                try:
                    _require_empty(session_fd, emergency)
                    os.close(session_fd)
                    session_fd = -1
                    os.rmdir(session_name, dir_fd=chains[2].fd)
                    os.fsync(chains[2].fd)
                except BaseException:
                    pass
        raise
    finally:
        for node in reversed(tree):
            node.close()
        if source_fd >= 0:
            try:
                os.close(source_fd)
            except OSError:
                pass
        if session_fd >= 0:
            try:
                os.close(session_fd)
            except OSError:
                pass
        for chain in reversed(chains):
            chain.close()


_CLI_OPTIONS = {
    "--source": "source",
    "--arcane-root": "arcane_root",
    "--custody-root": "custody_root",
    "--transaction-root": "transaction_root",
    "--session-id": "session_id",
}


def _parse_arguments(argv: list[str]) -> _Arguments:
    if len(argv) != 11 or argv[0] != "relocate":
        raise CustodyError
    values: dict[str, str] = {}
    index = 1
    while index < len(argv):
        option = argv[index]
        if option not in _CLI_OPTIONS or option in values or index + 1 >= len(argv):
            raise CustodyError
        value = argv[index + 1]
        if type(value) is not str or value.startswith("--") or value == "-":
            raise CustodyError
        values[option] = value
        index += 2
    if set(values) != set(_CLI_OPTIONS):
        raise CustodyError
    return _Arguments(**{
        field: values[option] for option, field in _CLI_OPTIONS.items()
    })


def main() -> int:
    if sys.argv[1:] == ["--help"]:
        sys.stdout.write(
            "usage: source_custody.py relocate --source PATH --arcane-root PATH "
            "--custody-root PATH --transaction-root PATH --session-id HEX32\n"
        )
        return 0
    try:
        args = _parse_arguments(sys.argv[1:])
        result = relocate(args)
    except BaseException:
        sys.stdout.write('{"result":"relocation-refused"}\n')
        return 2
    sys.stdout.write(json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
