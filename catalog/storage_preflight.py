"""Read-only bounded storage evidence, not a writer fence or installer.

``policy`` is reviewed catalog authority, never request-supplied policy. Public
calls have no policy overrides or observation providers. Descriptors live only
within one call; evidence makes no claim of post-return immutability.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field, fields

from catalog.render import RenderBindings, _validated_binding_values
from catalog.schema import (InstallationBindingPolicy, InstallationPolicy,
                            ValidationError, _parse_installation_policy)


MAX_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 32_000_000
MAX_SYSCALLS = 32_000_000
MAX_SECONDS = 10.0


class _Budget:
    def __init__(self):
        self.deadline = time.monotonic() + MAX_SECONDS
        self.bytes = self.entries = self.syscalls = 0

    def check(self, *, size=0, entries=0):
        self.bytes += size
        self.entries += entries
        if (self.bytes > MAX_BYTES or self.entries > MAX_ENTRIES
                or self.syscalls > MAX_SYSCALLS or time.monotonic() >= self.deadline):
            raise StorageRefusal("storage: observation limit")

    def call(self, fn, *args, **kwargs):
        self.syscalls += 1
        self.check()
        return fn(*args, **kwargs)


class StorageRefusal(ValidationError):
    """Fixed, bounded, redacted observation refusal."""


@dataclass(frozen=True)
class _Evidence:
    authority: bytes
    sources: tuple
    paths: tuple
    free_bytes: tuple = field(compare=False)


def _inputs(policy, selections, budget):
    budget.check()
    if type(policy) is not InstallationPolicy or type(selections) is not RenderBindings:
        raise StorageRefusal("storage: invalid input")
    policies = object.__getattribute__(policy, "bindings")
    sources = object.__getattribute__(selections, "binding_sources")
    if (type(policies) is not tuple or not 1 <= len(policies) <= 256
            or type(sources) is not tuple or len(sources) > 256):
        raise StorageRefusal("storage: invalid input")
    records = []
    types = (str, str, str, bool, str, int, int, str, bool,
             (str, type(None)), tuple, (int, type(None)))
    for item in policies:
        budget.check(entries=1)
        if type(item) is not InstallationBindingPolicy:
            raise StorageRefusal("storage: invalid input")
        record = {}
        for field, expected in zip(fields(InstallationBindingPolicy), types):
            value = object.__getattribute__(item, field.name)
            allowed = expected if type(expected) is tuple else (expected,)
            if type(value) not in allowed:
                raise StorageRefusal("storage: invalid input")
            if type(value) is str and len(value) > 4096:
                raise StorageRefusal("storage: invalid input")
            if type(value) is int and not 0 <= value <= 9223372036854775807:
                raise StorageRefusal("storage: invalid input")
            if type(value) is tuple:
                if len(value) > 256 or any(type(v) is not str or len(v) > 32 for v in value):
                    raise StorageRefusal("storage: invalid input")
                value = list(value)
            record[field.name] = value
        records.append(record)
    document = {"schema_version": 3, "installation": {"bindings": records}}
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")
    budget.check(size=len(canonical))
    validated_policy = _parse_installation_policy(document["installation"])
    ids = [p.id for p in validated_policy.bindings]
    targets = [p.target for p in validated_policy.bindings]
    if len(set(ids)) != len(ids) or len(set(targets)) != len(targets):
        raise StorageRefusal("storage: invalid input")
    # Existing renderer owns closed completeness, canonical ASCII and disjointness.
    for pair in sources:
        if (type(pair) is not tuple or len(pair) != 2
                or any(type(v) is not str or len(v) > 4096 for v in pair)):
            raise StorageRefusal("storage: invalid input")
    for name in ("service_id", "designated_host", "timezone"):
        value = object.__getattribute__(selections, name)
        if type(value) is not str or len(value) > 256:
            raise StorageRefusal("storage: invalid input")
    # The inherited renderer may populate bounded timezone authority on a cold
    # cache. Reserve its entire work ceiling (also a conservative upper bound
    # on its byte/syscall costs), plus the bounded 256-binding comparison work.
    # Never grant it a fresh operation budget on each validation pass.
    from catalog.installation import _MAX_TZ_AUTHORITY_WORK
    reserve = _MAX_TZ_AUTHORITY_WORK + 100000
    budget.syscalls += reserve
    budget.check(size=reserve, entries=reserve)
    validated, _ = _validated_binding_values(selections, canonical)
    budget.check()
    return canonical, validated, validated_policy


def _identity(metadata):
    # Directory contents are mutable: entry creation/deletion changes ctime,
    # not the directory's identity or its reviewed ownership/access policy.
    return (metadata.st_dev, metadata.st_ino, metadata.st_mode,
            metadata.st_uid, metadata.st_gid)


def _proc_file(name, budget):
    # Numeric PID avoids /proc/self's intentional symlink. Only kernel-owned
    # pseudo-files are read here; no user-selected filenames or commands.
    return budget.call(os.open, f"/proc/{os.getpid()}/{name}", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)


def _read_mountinfo(fd, budget):
    budget.call(os.lseek, fd, 0, os.SEEK_SET)
    chunks = []
    total = 0
    while True:
        chunk = budget.call(os.read, fd, min(65536, 2097153 - total))
        budget.check(size=len(chunk))
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > 2097152:
            raise StorageRefusal("storage: mount evidence limit")
        chunks.append(chunk)


def _descriptor_mount_id(fd, budget):
    info = _proc_file(f"fdinfo/{fd}", budget)
    try:
        data = budget.call(os.read, info, 4097)
        budget.check(size=len(data))
        if len(data) > 4096:
            raise StorageRefusal("storage: descriptor evidence limit")
        match = re.search(rb"^mnt_id:\s*([0-9]{1,20})$", data, re.M)
        if match is None:
            raise StorageRefusal("storage: missing mount identity")
        return int(match[1])
    finally:
        os.close(info)


def _mounts(data, budget):
    if type(data) is not bytes or len(data) > 2097152:
        raise StorageRefusal("storage: mount evidence limit")
    result = []
    for line in data.splitlines():
        budget.check(entries=1)
        if len(result) >= 16384:
            raise StorageRefusal("storage: mount entry limit")
        before, separator, after = line.partition(b" - ")
        left, right = before.split(), after.split()
        if not separator or len(left) < 6 or len(right) != 3:
            raise StorageRefusal("storage: malformed mount evidence")
        # Linux mountinfo escapes spaces, tabs, newlines and backslashes.
        def decode(value):
            return re.sub(rb"\\(040|011|012|134)",
                          lambda m: bytes((int(m[1], 8),)), value).decode("ascii")
        record = tuple(decode(v) for v in left + right)
        if not re.fullmatch(r"[0-9]{1,20}", record[0]):
            raise StorageRefusal("storage: malformed mount identity")
        result.append(record)
    if not result:
        raise StorageRefusal("storage: missing mount evidence")
    return tuple(result)


def _mount_for(path, metadata, mount_id, mounts, policy, budget):
    budget.check(entries=len(mounts))
    covered = [m for m in mounts if path == m[4] or path.startswith(m[4].rstrip("/") + "/")]
    if not covered:
        raise StorageRefusal("storage: missing mount evidence")
    length = max(len(m[4]) for m in covered)
    candidates = [m for m in covered if len(m[4]) == length]
    if len(candidates) != 1:
        raise StorageRefusal("storage: ambiguous mount evidence")
    mount = candidates[0]
    if (int(mount[0]) != mount_id or mount[2] != f"{os.major(metadata.st_dev)}:{os.minor(metadata.st_dev)}"):
        raise StorageRefusal("storage: mount identity mismatch")
    if (policy.mountpoint_required and mount[4] != path
            or policy.expected_mount_source is not None and mount[-2] != policy.expected_mount_source
            or policy.allowed_filesystems and mount[-3] not in policy.allowed_filesystems):
        raise StorageRefusal("storage: mount policy")
    host_read_only = False
    for raw_options in (mount[5], mount[-1]):
        budget.check(size=len(raw_options), entries=1)
        options = raw_options.split(",")
        budget.check(entries=len(options))
        if (len(options) != len(set(options))
                or ("ro" in options) == ("rw" in options)
                or any(not option or option.startswith(("ro=", "rw="))
                       or any(not 33 <= ord(c) <= 126 for c in option)
                       for option in options)):
            raise StorageRefusal("storage: malformed mount access")
        host_read_only |= "ro" in options
    # Both the per-mount view and its superblock constrain effective writes.
    # read_only describes the application bind, not the host filesystem.
    if not policy.read_only and host_read_only:
        raise StorageRefusal("storage: host filesystem not writable")
    return mount


def _pin(path, fd, identity, budget, retained):
    if retained is None:
        return
    if path in retained:
        if retained[path][1] != identity:
            raise StorageRefusal("storage: changed shared component")
        return
    if len(retained) >= 4096:
        raise StorageRefusal("storage: descriptor limit")
    retained[path] = (budget.call(os.dup, fd), identity)


def _path(path, policy, mounts, budget, retained=None):
    fd = budget.call(os.open, "/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    identities = []
    exists = True
    try:
        identities.append(_identity(budget.call(os.fstat, fd)))
        _pin("/", fd, identities[-1], budget, retained)
        components = path.split("/")[1:]
        for index, component in enumerate(components):
            budget.check(entries=1)
            try:
                child = budget.call(os.open, component, os.O_RDONLY | os.O_DIRECTORY |
                                os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except FileNotFoundError:
                if index != len(components) - 1 or policy.create_policy != "create-leaf":
                    raise StorageRefusal("storage: missing path") from None
                exists = False
                break
            previous, fd = fd, child
            os.close(previous)
            identities.append(_identity(budget.call(os.fstat, fd)))
            _pin("/" + "/".join(components[:index + 1]), fd, identities[-1], budget, retained)
        final = budget.call(os.fstat, fd)
        if exists and (final.st_uid, final.st_gid, final.st_mode & 0o7777) != (
                policy.uid, policy.gid, int(policy.mode, 8)):
            raise StorageRefusal("storage: metadata policy")
        # Evaluate the declared application's UID/GID DAC bits, not os.access()
        # under an inspecting root process. Declared ownership was checked above.
        if exists:
            shift = 6 if final.st_uid == policy.uid else (3 if final.st_gid == policy.gid else 0)
            required = 5 if policy.read_only else 7
            if ((final.st_mode >> shift) & required) != required:
                raise StorageRefusal("storage: application access")
        space = budget.call(os.fstatvfs, fd)
        read_only_flag = space.f_flag & os.ST_RDONLY
        # For a missing leaf fd names its exact parent, so the same check applies.
        if not policy.read_only and read_only_flag:
            raise StorageRefusal("storage: host filesystem not writable")
        free = space.f_bavail * space.f_frsize
        if policy.minimum_free_bytes is not None and free < policy.minimum_free_bytes:
            raise StorageRefusal("storage: insufficient space")
        probe = path if exists else path.rsplit("/", 1)[0] or "/"
        mount = _mount_for(probe, final, _descriptor_mount_id(fd, budget), mounts, policy, budget)
        return (exists, tuple(identities), mount, space.f_fsid, read_only_flag), free
    finally:
        os.close(fd)


def _phase(name):
    """Private deterministic fault boundary; not a caller observation override."""


def _inspect(policy, selections, budget):
    """Return immutable evidence from one bounded observation boundary.

    Capture -> semantic inputs/mount check -> reverse observation -> final
    inputs/mount/namespace/retained-metadata sweep. The boundary ends with the
    last retained metadata check and deadline check. No post-return guarantee.
    Kernel I/O is read-only and nonrecursive; a stuck kernel filesystem syscall
    cannot be preempted by Python, but elapsed time is refused on return.
    """
    retained = {}
    mount_fd = None
    try:
        authority, selected, reviewed = _inputs(policy, selections, budget)
        paths = dict(selected.binding_sources)
        mount_fd = _proc_file("mountinfo", budget)
        raw = _read_mountinfo(mount_fd, budget)
        mounts = _mounts(raw, budget)
        observations, free = [], []
        final_identities = set()
        for p in reviewed.bindings:
            observed, available = _path(paths[p.id], p, mounts, budget, retained)
            if observed[0]:
                identity = observed[1][-1][:2]
                if identity in final_identities:
                    raise StorageRefusal("storage: aliased bindings")
                final_identities.add(identity)
            observations.append((p.id, paths[p.id], observed))
            free.append((p.id, available if p.minimum_free_bytes is not None else None))
        snapshot = _Evidence(authority, selected.binding_sources, tuple(observations), tuple(free))
        _phase("captured")
        if _inputs(policy, selections, budget)[:2] != (authority, selected):
            raise StorageRefusal("storage: changed authority")
        if _read_mountinfo(mount_fd, budget) != raw:
            raise StorageRefusal("storage: changed mounts")
        _phase("semantic")
        expected = {item[0]: item[2] for item in observations}
        for p in reversed(reviewed.bindings):
            if _path(paths[p.id], p, mounts, budget)[0] != expected[p.id]:
                raise StorageRefusal("storage: changed path")
        _phase("reverse")
        if _read_mountinfo(mount_fd, budget) != raw:
            raise StorageRefusal("storage: changed mounts")
        _phase("final")
        if _inputs(policy, selections, budget)[:2] != (authority, selected):
            raise StorageRefusal("storage: changed authority")
        if _read_mountinfo(mount_fd, budget) != raw:
            raise StorageRefusal("storage: changed mounts")
        for p in reviewed.bindings:
            if _path(paths[p.id], p, mounts, budget)[0] != expected[p.id]:
                raise StorageRefusal("storage: changed path")
        if _read_mountinfo(mount_fd, budget) != raw:
            raise StorageRefusal("storage: changed mounts")
        if _inputs(policy, selections, budget)[:2] != (authority, selected):
            raise StorageRefusal("storage: changed authority")
        for path, (fd, identity) in retained.items():
            if _identity(budget.call(os.fstat, fd)) != identity:
                raise StorageRefusal("storage: changed metadata")
            if path != "/":
                # A rename can leave the retained inode unchanged. Recheck its
                # named edge under the retained parent, without following links;
                # directory ctime is neither necessary nor sufficient for this.
                parent, _, name = path.rpartition("/")
                named = budget.call(os.open, name, os.O_RDONLY | os.O_DIRECTORY |
                                    os.O_NOFOLLOW | os.O_CLOEXEC,
                                    dir_fd=retained[parent or "/"][0])
                try:
                    if _identity(budget.call(os.fstat, named)) != identity:
                        raise StorageRefusal("storage: changed path")
                finally:
                    os.close(named)
        budget.check()
        return snapshot
    except StorageRefusal:
        raise
    except Exception:
        raise StorageRefusal("storage: unavailable or invalid input") from None
    finally:
        # Cleanup is unconditional, including BaseException, and never stopped
        # by an exhausted observation budget. At most 4097 retained FDs.
        _close_all(tuple(fd for fd, _ in retained.values()) +
                   (() if mount_fd is None else (mount_fd,)))


def _close_all(descriptors):
    failure = None
    for fd in descriptors:
        try:
            os.close(fd)
        except BaseException as error:
            # Retire every remaining owned descriptor even if one close reports
            # an error or interruption. Never retry close: Linux may have already
            # retired that FD, and another thread could reuse its number.
            if failure is None:
                failure = error
    if failure is not None:
        if not isinstance(failure, Exception):
            raise failure
        raise StorageRefusal("storage: descriptor cleanup") from None


def inspect(policy: InstallationPolicy, selections: RenderBindings) -> _Evidence:
    """Inspect reviewed authority and exact request binding selections read-only."""
    return _inspect(policy, selections, _Budget())


def _validate_evidence(evidence, budget):
    if type(evidence) is not _Evidence:
        raise StorageRefusal("storage: invalid evidence")
    stack = [(object.__getattribute__(evidence, f.name), 0) for f in fields(_Evidence)]
    while stack:
        value, depth = stack.pop()
        budget.check(entries=1)
        kind = type(value)
        if kind is tuple:
            if len(value) > 4096 or depth > 8:
                raise StorageRefusal("storage: invalid evidence")
            stack.extend((v, depth + 1) for v in value)
        elif kind in (str, bytes):
            budget.check(size=len(value))
        elif kind is int:
            if value.bit_length() > 128:
                raise StorageRefusal("storage: invalid evidence")
        elif kind not in (bool, type(None)):
            raise StorageRefusal("storage: invalid evidence")


def revalidate(evidence: _Evidence, policy: InstallationPolicy,
               selections: RenderBindings) -> None:
    """Reobserve under one cumulative budget; free bytes need not be equal."""
    budget = _Budget()
    try:
        _validate_evidence(evidence, budget)
        observed = _inspect(policy, selections, budget)
        if observed != evidence:
            raise StorageRefusal("storage: changed")
    except StorageRefusal:
        raise
    except Exception:
        raise StorageRefusal("storage: invalid evidence") from None
