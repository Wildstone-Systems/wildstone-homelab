#!/usr/bin/env python3
"""Actual disposable-VM reboot qualification for Audiobookshelf."""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import resource
import secrets
import selectors
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import wave

IMAGE_URL = "https://cloud-images.ubuntu.com/minimal/releases/noble/release-20261203/ubuntu-24.04-minimal-cloudimg-amd64.img"
IMAGE_SHA256 = "104057a8e744fa36b713544e6b8e73dc7af2ecbfd4fc24914b518b708906041d"
APPLICATION_IMAGE = "ghcr.io/advplyr/audiobookshelf@sha256:9bea16b9d1808a117b8a0420182d63961a1792ca4bf07c75114e42106a17a495"
DOCKER_PACKAGES = (
    "docker.io=29.1.3-0ubuntu3~24.04.2",
    "containerd=2.2.1-0ubuntu1~24.04.4",
    "runc=1.3.4-0ubuntu1~24.04.1",
    "docker-compose-v2=2.40.3+ds1-0ubuntu1~24.04.1",
)
PROJECT_SOURCE = Path(__file__).resolve().parents[1] / "bundled/projects/audiobookshelf/compose.yaml"
MAX_OUTPUT = 1024 * 1024
SAFE_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
MAX_IMAGE_BYTES = 2 * 1024**3
VM_DISK_BYTES = 8 * 1024**3
OPERATION_SECONDS = 30 * 60
CLEANUP_SECONDS = 20


class RebootError(RuntimeError):
    pass


class OperationBudget:
    def __init__(self, *, total_seconds: float = OPERATION_SECONDS, cleanup_seconds: float = CLEANUP_SECONDS):
        if type(total_seconds) not in (int, float) or type(cleanup_seconds) not in (int, float):
            raise RebootError("operation budget refused")
        if total_seconds <= 0 or cleanup_seconds <= 0 or cleanup_seconds >= total_seconds:
            raise RebootError("operation budget refused")
        self.deadline = time.monotonic() + float(total_seconds)
        self.action_deadline = self.deadline - float(cleanup_seconds)

    def remaining(self, cap: float, *, cleanup: bool = False) -> float:
        boundary = self.deadline if cleanup else self.action_deadline
        remaining = boundary - time.monotonic()
        if remaining <= 0:
            raise RebootError("operation deadline exceeded")
        return max(0.001, min(float(cap), remaining))

    def sleep(self, seconds: float, *, cleanup: bool = False) -> None:
        duration = self.remaining(seconds, cleanup=cleanup)
        if duration + 1e-6 < seconds:
            time.sleep(duration)
            raise RebootError("operation deadline exceeded")
        time.sleep(duration)


def _canonical_absolute(path: Path) -> bool:
    value = str(path)
    return (isinstance(path, Path) and value.startswith("/") and value == os.path.abspath(value)
            and "//" not in value and not value.endswith("/") and len(path.parts) <= 32)


def _open_directory_chain(path: Path, *, create_leaf: bool = False, require_private: bool = True) -> int:
    if not _canonical_absolute(path):
        raise RebootError("directory root refused")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except FileNotFoundError:
                if not create_leaf:
                    raise RebootError("directory root refused") from None
                os.mkdir(part, 0o700, dir_fd=fd)
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if (not stat.S_ISDIR(info.st_mode) or (require_private and
                (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700))):
            raise RebootError("directory root refused")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _hash_fd(fd: int, budget: OperationBudget | None = None) -> str:
    os.lseek(fd, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    total = 0
    while True:
        if budget is not None:
            budget.remaining(60)
        chunk = os.read(fd, 1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_IMAGE_BYTES:
            raise RebootError("image size refused")
        digest.update(chunk)
    os.lseek(fd, 0, os.SEEK_SET)
    return digest.hexdigest()


class CacheImage:
    def __init__(self, path: Path, directory_fd: int, fd: int, identity: tuple[int, int], root_identity: tuple[int, int]):
        self.path = path
        self.directory_fd = directory_fd
        self.fd = fd
        self.identity = identity
        self.root_identity = root_identity

    def validate_visible(self) -> None:
        visible_root_fd = _open_directory_chain(self.path.parent, require_private=False)
        try:
            visible_root = os.fstat(visible_root_fd)
        finally:
            os.close(visible_root_fd)
        root = os.fstat(self.directory_fd)
        visible = os.stat(self.path.name, dir_fd=self.directory_fd, follow_symlinks=False)
        retained = os.fstat(self.fd)
        if ((visible_root.st_dev, visible_root.st_ino) != self.root_identity
                or visible_root.st_uid != os.getuid() or stat.S_IMODE(visible_root.st_mode) != 0o700
                or (root.st_dev, root.st_ino) != self.root_identity
                or root.st_uid != os.getuid() or stat.S_IMODE(root.st_mode) != 0o700
                or not stat.S_ISREG(visible.st_mode) or visible.st_nlink != 1 or visible.st_uid != os.getuid()
                or stat.S_IMODE(visible.st_mode) != 0o600
                or (visible.st_dev, visible.st_ino) != self.identity
                or (retained.st_dev, retained.st_ino) != self.identity
                or retained.st_nlink != 1):
            raise RebootError("cache image changed")

    def close(self) -> None:
        os.close(self.fd)
        os.close(self.directory_fd)


class RootLease:
    def __init__(self, path: Path, parent_fd: int, root_fd: int, parent_identity: tuple[int, int], root_identity: tuple[int, int]):
        self.path = path
        self.parent_fd = parent_fd
        self.root_fd = root_fd
        self.parent_identity = parent_identity
        self.root_identity = root_identity
        self.children: dict[str, tuple[int, int, int]] = {}

    @classmethod
    def open(cls, path: Path) -> "RootLease":
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        parent_fd = os.open(path.parent, flags)
        try:
            root_fd = os.open(path.name, flags, dir_fd=parent_fd)
        except BaseException:
            os.close(parent_fd)
            raise
        parent = os.fstat(parent_fd); root = os.fstat(root_fd)
        if stat.S_IMODE(root.st_mode) != 0o700 or root.st_uid != os.getuid():
            os.close(root_fd); os.close(parent_fd)
            raise RebootError("qualification root refused")
        return cls(path, parent_fd, root_fd, (parent.st_dev, parent.st_ino), (root.st_dev, root.st_ino))

    def remember(self, name: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in self.children:
            raise RebootError("qualification artifact refused")
        info = os.stat(name, dir_fd=self.root_fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RebootError("qualification artifact refused")
        self.children[name] = (info.st_dev, info.st_ino, stat.S_IFREG)

    def remember_dir(self, name: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in self.children:
            raise RebootError("qualification artifact refused")
        info = os.stat(name, dir_fd=self.root_fd, follow_symlinks=False)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise RebootError("qualification artifact refused")
        self.children[name] = (info.st_dev, info.st_ino, stat.S_IFDIR)

    def create_file(self, name: str) -> int:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in self.children:
            raise RebootError("qualification artifact refused")
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=self.root_fd)
        try:
            info = os.fstat(fd)
            self.children[name] = (info.st_dev, info.st_ino, stat.S_IFREG)
            return fd
        except BaseException:
            os.close(fd)
            raise

    def validate_file(self, name: str, fd: int) -> None:
        expected = self.children.get(name)
        retained = os.fstat(fd)
        visible = os.stat(name, dir_fd=self.root_fd, follow_symlinks=False)
        if (expected is None or expected[2] != stat.S_IFREG or not stat.S_ISREG(visible.st_mode)
                or visible.st_nlink != 1 or retained.st_nlink != 1
                or (visible.st_dev, visible.st_ino, stat.S_IFREG) != expected
                or (retained.st_dev, retained.st_ino, stat.S_IFREG) != expected):
            raise RebootError("qualification artifact changed")

    @contextlib.contextmanager
    def track_creations(self, *names: str):
        if not names:
            raise RebootError("qualification artifact refused")
        for name in names:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in self.children:
                raise RebootError("qualification artifact refused")
            try:
                os.stat(name, dir_fd=self.root_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise RebootError("qualification artifact refused")
        try:
            yield
        finally:
            for name in names:
                if name in self.children:
                    continue
                try:
                    self.remember(name)
                except FileNotFoundError:
                    pass

    def close_preserve(self) -> None:
        os.close(self.root_fd)
        os.close(self.parent_fd)

    def remove(self, allowed_names: set[str], *, keep_root: bool = False) -> None:
        try:
            parent = os.stat(self.path.parent, follow_symlinks=False)
            root = os.stat(self.path.name, dir_fd=self.parent_fd, follow_symlinks=False)
            names = set(os.listdir(self.root_fd))
            if ((parent.st_dev, parent.st_ino) != self.parent_identity or (root.st_dev, root.st_ino) != self.root_identity
                    or not names.issubset(allowed_names) or names != set(self.children)):
                raise RebootError("qualification cleanup refused")
            for name in names:
                info = os.stat(name, dir_fd=self.root_fd, follow_symlinks=False)
                expected = self.children[name]
                kind = stat.S_IFMT(info.st_mode)
                if ((kind == stat.S_IFREG and info.st_nlink != 1)
                        or kind not in (stat.S_IFREG, stat.S_IFDIR)
                        or (info.st_dev, info.st_ino, kind) != expected):
                    raise RebootError("qualification cleanup refused")
            for name in names:
                if self.children[name][2] == stat.S_IFDIR:
                    child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=self.root_fd)
                    try:
                        if os.listdir(child_fd):
                            raise RebootError("qualification cleanup refused")
                    finally:
                        os.close(child_fd)
                    os.rmdir(name, dir_fd=self.root_fd)
                else:
                    os.unlink(name, dir_fd=self.root_fd)
            if not keep_root:
                os.rmdir(self.path.name, dir_fd=self.parent_fd)
        finally:
            os.close(self.root_fd)
            os.close(self.parent_fd)


def _retire_group(process: subprocess.Popen[bytes], budget: OperationBudget | None = None) -> None:
    """Retire the exact session process group, including descendants."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    remaining = max(0.001, min(0.5, budget.deadline - time.monotonic())) if budget is not None else 0.5
    deadline = time.monotonic() + remaining
    while time.monotonic() < deadline:
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    wait_timeout = max(0.001, min(5, budget.deadline - time.monotonic())) if budget is not None else 5
    try:
        process.wait(timeout=wait_timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        wait_timeout = max(0.001, min(5, budget.deadline - time.monotonic())) if budget is not None else 5
        process.wait(timeout=wait_timeout)


def run(argv: tuple[str, ...] | list[str], *, timeout: float = 120, allowed: tuple[int, ...] = (0,),
        budget: OperationBudget | None = None, pass_fds: tuple[int, ...] = (), preexec_fn=None) -> bytes:
    if type(argv) not in (tuple, list) or not argv or any(type(item) is not str or "\0" in item for item in argv):
        raise RebootError("subprocess request refused")
    if type(pass_fds) is not tuple or any(type(fd) is not int or fd < 0 for fd in pass_fds):
        raise RebootError("subprocess request refused")
    effective_timeout = budget.remaining(timeout) if budget is not None else timeout
    process = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=SAFE_ENV, close_fds=True, start_new_session=True, bufsize=0,
                               pass_fds=pass_fds, preexec_fn=preexec_fn)
    selector = selectors.DefaultSelector(); output = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + effective_timeout; failure = None
    try:
        assert process.stdout is not None and process.stderr is not None
        for stream, name in ((process.stdout, "stdout"), (process.stderr, "stderr")):
            os.set_blocking(stream.fileno(), False); selector.register(stream, selectors.EVENT_READ, name)
        while selector.get_map() or process.poll() is None:
            if time.monotonic() >= deadline:
                failure = "operation deadline exceeded" if budget is not None and time.monotonic() >= budget.action_deadline else "bounded subprocess timed out"; break
            for key, _mask in selector.select(0.05):
                try: chunk = os.read(key.fd, 65536)
                except BlockingIOError: continue
                if not chunk:
                    selector.unregister(key.fileobj); key.fileobj.close(); continue
                if sum(map(len, output.values())) + len(chunk) > MAX_OUTPUT:
                    failure = "bounded subprocess output exceeded"; break
                output[key.data].extend(chunk)
            if failure: break
        if failure is None and process.poll() is None:
            process.wait(timeout=max(0.01, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        failure = "bounded subprocess timed out"
    except BaseException:
        _retire_group(process, budget)
        raise
    finally:
        selector.close()
        for stream in (process.stdout, process.stderr):
            if stream is not None and not stream.closed: stream.close()
    _retire_group(process, budget)
    if failure:
        raise RebootError(failure)
    if process.returncode not in allowed:
        raise RebootError("bounded subprocess failed [REDACTED]")
    return bytes(output["stdout"])


def stop_qemu(process: subprocess.Popen[bytes], budget: OperationBudget | None = None) -> None:
    _retire_group(process, budget)


def _open_verified_cache_file(cache: Path, directory_fd: int, digest: str,
                              budget: OperationBudget | None = None) -> CacheImage:
    name = digest + ".img"
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or _hash_fd(fd, budget) != digest):
            raise RebootError("image checksum refused")
        root = os.fstat(directory_fd)
        result = CacheImage(cache / name, directory_fd, fd, (info.st_dev, info.st_ino), (root.st_dev, root.st_ino))
        result.validate_visible()
        return result
    except BaseException:
        os.close(fd)
        raise


def acquire_image(cache: Path, url: str = IMAGE_URL, digest: str = IMAGE_SHA256,
                  budget: OperationBudget | None = None) -> CacheImage:
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or not url.startswith("https://"):
        raise RebootError("image request refused")
    try:
        directory_fd = _open_directory_chain(cache, create_leaf=True)
    except (OSError, RebootError) as error:
        raise RebootError("cache root refused") from error
    try:
        names = os.listdir(directory_fd)
        if len(names) > 64:
            raise RebootError("cache root refused")
        for name in names:
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if (not re.fullmatch(r"[0-9a-f]{64}\.img", name) or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid() or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                raise RebootError("image checksum refused")
        if digest + ".img" in names:
            return _open_verified_cache_file(cache, directory_fd, digest, budget)
        partial_name = digest + ".partial-" + secrets.token_hex(8)
        partial_fd = os.open(partial_name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=directory_fd)
    except BaseException:
        os.close(directory_fd)
        raise
    try:
        checksum = hashlib.sha256()
        total = 0
        request_timeout = budget.remaining(60) if budget is not None else 60
        with urllib.request.urlopen(url, timeout=request_timeout) as source:
            while True:
                if budget is not None:
                    remaining = budget.remaining(60)
                    try:
                        source.fp.raw._sock.settimeout(remaining)
                    except AttributeError as error:
                        raise RebootError("image transport refused") from error
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise RebootError("image size refused")
                checksum.update(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(partial_fd, view)
                    view = view[written:]
        os.fsync(partial_fd)
        if checksum.hexdigest() != digest:
            raise RebootError("image checksum refused")
        try:
            os.link(partial_name, digest + ".img", src_dir_fd=directory_fd, dst_dir_fd=directory_fd,
                    follow_symlinks=False)
        except FileExistsError:
            pass
        os.unlink(partial_name, dir_fd=directory_fd)
        os.fsync(directory_fd)
        os.close(partial_fd)
        partial_fd = -1
        try:
            return _open_verified_cache_file(cache, directory_fd, digest, budget)
        except BaseException:
            os.close(directory_fd)
            raise
    finally:
        if partial_fd >= 0:
            os.close(partial_fd)
            try:
                os.unlink(partial_name, dir_fd=directory_fd)
                os.fsync(directory_fd)
            except FileNotFoundError:
                pass
            os.close(directory_fd)


def qemu_command(disk_fd: int, seed_fd: int, ssh_port: int) -> tuple[str, ...]:
    if type(ssh_port) is not int or not 1024 <= ssh_port <= 65535:
        raise RebootError("QEMU request refused")
    if type(disk_fd) is not int or type(seed_fd) is not int or min(disk_fd, seed_fd) < 0:
        raise RebootError("QEMU request refused")
    disk_file = json.dumps({"driver": "file", "filename": f"/proc/self/fd/{disk_fd}", "node-name": "disk-file",
                            "locking": "off"}, sort_keys=True, separators=(",", ":"))
    disk = json.dumps({"driver": "qcow2", "file": "disk-file", "node-name": "disk"}, sort_keys=True, separators=(",", ":"))
    seed = json.dumps({"driver": "vvfat", "dir": f"/proc/self/fd/{seed_fd}", "label": "cidata",
                       "node-name": "seed", "read-only": True}, sort_keys=True, separators=(",", ":"))
    return (
        "qemu-system-x86_64", "-name", "wildstone-abs-reboot", "-machine", "accel=tcg,usb=off",
        "-cpu", "max", "-smp", "1", "-m", "2048", "-nodefaults", "-display", "none",
        "-serial", "none", "-monitor", "none", "-no-user-config", "-blockdev", disk_file,
        "-blockdev", disk, "-device", "virtio-blk-pci,drive=disk", "-blockdev", seed,
        "-device", "virtio-blk-pci,drive=seed", "-device", "virtio-net-pci,netdev=net0",
        "-netdev", f"user,id=net0,ipv6=off,hostfwd=tcp:127.0.0.1:{ssh_port}-:22",
    )


def qemu_resource_limits() -> dict[int, tuple[int, int]]:
    return {
        resource.RLIMIT_CPU: (1750, 1750),
        resource.RLIMIT_AS: (6 * 1024**3, 6 * 1024**3),
        resource.RLIMIT_FSIZE: (VM_DISK_BYTES, VM_DISK_BYTES),
        resource.RLIMIT_NPROC: (512, 512),
        resource.RLIMIT_NOFILE: (128, 128),
        resource.RLIMIT_CORE: (0, 0),
    }


def apply_qemu_resource_limits() -> None:
    for which, value in qemu_resource_limits().items():
        resource.setrlimit(which, value)


def apply_helper_resource_limits() -> None:
    limits = {
        resource.RLIMIT_CPU: (300, 300),
        resource.RLIMIT_AS: (2 * 1024**3, 2 * 1024**3),
        resource.RLIMIT_FSIZE: (VM_DISK_BYTES, VM_DISK_BYTES),
        resource.RLIMIT_NPROC: (512, 512),
        resource.RLIMIT_NOFILE: (64, 64),
        resource.RLIMIT_CORE: (0, 0),
    }
    for which, value in limits.items():
        resource.setrlimit(which, value)


def qualification_run_base() -> Path:
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    base = home / ".cache/wildstone/qualification-runs"
    if not re.fullmatch(r"/[A-Za-z0-9._/-]+", str(base)) or any(part in ("", ".", "..") for part in base.parts[1:]):
        raise RebootError("qualification root refused")
    return base


def cache_base() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache/wildstone/qualification-assets"


def _qemu_image_info(fd: int, budget: OperationBudget) -> dict:
    raw = run(("qemu-img", "info", "--output=json", f"/proc/self/fd/{fd}"), timeout=30,
              budget=budget, pass_fds=(fd,), preexec_fn=apply_helper_resource_limits)
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RebootError("VM disk evidence refused") from error
    if type(value) is not dict:
        raise RebootError("VM disk evidence refused")
    return value


def prepare_vm_disk(lease: RootLease, image: CacheImage, budget: OperationBudget) -> int:
    image.validate_visible()
    source = _qemu_image_info(image.fd, budget)
    if (source.get("format") != "qcow2" or type(source.get("virtual-size")) is not int
            or not 0 < source["virtual-size"] <= VM_DISK_BYTES):
        raise RebootError("cache image format refused")
    disk_fd = lease.create_file("vm.qcow2")
    try:
        lease.validate_file("vm.qcow2", disk_fd)
        run(("qemu-img", "create", "-q", "-f", "qcow2", f"/proc/self/fd/{disk_fd}", str(VM_DISK_BYTES)),
            timeout=30, budget=budget, pass_fds=(disk_fd,), preexec_fn=apply_helper_resource_limits)
        lease.validate_file("vm.qcow2", disk_fd)
        image.validate_visible()
        run(("qemu-img", "convert", "-n", "-f", "qcow2", "-O", "qcow2",
             f"/proc/self/fd/{image.fd}", f"/proc/self/fd/{disk_fd}"), timeout=300, budget=budget,
            pass_fds=(image.fd, disk_fd), preexec_fn=apply_helper_resource_limits)
        image.validate_visible()
        lease.validate_file("vm.qcow2", disk_fd)
        output = _qemu_image_info(disk_fd, budget)
        retained = os.fstat(disk_fd)
        if (output.get("format") != "qcow2" or output.get("virtual-size") != VM_DISK_BYTES
                or retained.st_size <= 0 or retained.st_size > MAX_IMAGE_BYTES):
            raise RebootError("VM disk evidence refused")
        return disk_fd
    except BaseException:
        os.close(disk_fd)
        raise


def write_audio_fixture(path: Path) -> None:
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8000)
        frames = bytearray()
        for index in range(16000):
            sample = 12000 if (index // 10) % 2 == 0 else -12000
            frames.extend(struct.pack("<h", sample))
        output.writeframes(bytes(frames))


def validate_boot_transition(before: str, after: str) -> tuple[str, str]:
    pattern = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
    if not pattern.fullmatch(before) or not pattern.fullmatch(after):
        raise RebootError("boot identity refused")
    if before == after:
        raise RebootError("boot identity did not change")
    return before, after


def reserve_port() -> int:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    return port


def qemu_owns_port(process: subprocess.Popen[bytes], port: int) -> bool:
    if process.poll() is not None:
        return False
    inodes = set()
    try:
        for descriptor in (Path("/proc") / str(process.pid) / "fd").iterdir():
            target = os.readlink(descriptor)
            match = re.fullmatch(r"socket:\[([0-9]+)\]", target)
            if match:
                inodes.add(match.group(1))
        expected = f"0100007F:{port:04X}"
        for row in Path("/proc/net/tcp").read_text(encoding="ascii").splitlines()[1:]:
            fields = row.split()
            if len(fields) >= 10 and fields[1] == expected and fields[3] == "0A" and fields[9] in inodes:
                return True
    except (OSError, ValueError):
        return False
    return False


def pin_guest_host_key(root: Path, process: subprocess.Popen[bytes], port: int, *, timeout: float,
                       budget: OperationBudget) -> None:
    deadline = min(time.monotonic() + timeout, budget.action_deadline)
    while time.monotonic() < deadline:
        if not qemu_owns_port(process, port):
            if process.poll() is not None:
                raise RebootError("QEMU exited before SSH host-key pinning")
            budget.sleep(1); continue
        try:
            value = run(("ssh-keyscan", "-T", "5", "-p", str(port), "-t", "ed25519", "127.0.0.1"),
                        timeout=10, budget=budget).decode("ascii", "strict")
            rows = [row for row in value.splitlines() if not row.startswith("#")]
            if len(rows) == 1 and re.fullmatch(r"\[127\.0\.0\.1\]:[0-9]+ ssh-ed25519 [A-Za-z0-9+/]+={0,3}", rows[0]):
                (root / "known_hosts").write_text(rows[0] + "\n", encoding="ascii")
                return
        except RebootError:
            pass
        budget.sleep(2)
    raise RebootError("guest SSH host-key pinning timed out")


def ssh_base(key: Path, port: int) -> tuple[str, ...]:
    known_hosts = key.parent / "known_hosts"
    return ("ssh", "-i", str(key), "-p", str(port), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + str(known_hosts), "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=5", "wildstone@127.0.0.1")


def wait_ssh(key: Path, port: int, *, timeout: float, process: subprocess.Popen[bytes],
             budget: OperationBudget) -> None:
    deadline = min(time.monotonic() + timeout, budget.action_deadline)
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RebootError("QEMU exited before guest readiness")
        try:
            run((*ssh_base(key, port), "true"), timeout=10, budget=budget)
            return
        except RebootError:
            budget.sleep(2)
    raise RebootError("guest SSH readiness timed out")


def scp(source: Path, destination: str, key: Path, port: int, budget: OperationBudget) -> None:
    known_hosts = key.parent / "known_hosts"
    run(("scp", "-q", "-i", str(key), "-P", str(port), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
         "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + str(known_hosts), str(source),
         f"wildstone@127.0.0.1:{destination}"), timeout=180, budget=budget)


def cloud_config(public_key: str) -> str:
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]+={0,3}", public_key):
        raise RebootError("SSH public key refused")
    packages = " ".join("'" + item + "'" for item in DOCKER_PACKAGES)

    return f"""#cloud-config
users:
  - name: wildstone
    uid: 1000
    groups: [sudo]
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    ssh_authorized_keys:
      - {public_key}
ssh_pwauth: false
disable_root: true
package_update: true
runcmd:
  - [bash, -ceu, "DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends {packages}; systemctl enable --now docker; install -m 0600 /dev/null /var/lib/wildstone-ready"]
"""


GUEST_SCRIPT = r'''#!/usr/bin/env python3
import http.client,json,math,secrets,sys,time
from pathlib import Path
PORT=18080
CRED=Path('/var/lib/wildstone/qualification.json')
STAGE=Path('/var/lib/wildstone/api-stage')
def mark(value): STAGE.write_text(value)
def req(method,path,payload=None,token=None,allowed=(200,201),raw=False):
 c=http.client.HTTPConnection('127.0.0.1',PORT,timeout=10); body=None; headers={}
 if payload is not None: body=json.dumps(payload,separators=(',',':')); headers['Content-Type']='application/json'
 if token: headers['Authorization']='Bearer '+token
 c.request(method,path,body=body,headers=headers); r=c.getresponse(); data=r.read(1048577); status=r.status; c.close()
 if status not in allowed or len(data)>1048576: raise RuntimeError('api refused')
 if raw: return {}
 if not data or data==b'OK': return {}
 try: return json.loads(data)
 except json.JSONDecodeError:
  if method in ('POST','PATCH'): return {}
  raise
def ready():
 mark('ready')
 end=time.monotonic()+240
 while time.monotonic()<end:
  try:
   req('GET','/healthcheck',allowed=(200,)); s=req('GET','/status');
   if s.get('serverVersion')=='2.38.0': return s
  except Exception: pass
  time.sleep(2)
 raise RuntimeError('readiness refused')
def login(c):
 mark('login')
 d=req('POST','/login',{'username':c['username'],'password':c['password']}); t=d.get('user',{}).get('token')
 if type(t) is not str or not t: raise RuntimeError('login refused')
 return t
def observe(c,create):
 ready(); t=login(c); mark('libraries'); libs=req('GET','/api/libraries',token=t).get('libraries')
 if create:
  if libs!=[]: raise RuntimeError('fresh libraries refused')
  mark('library-create'); lib=req('POST','/api/libraries',{'name':'Qualification Audiobooks','folders':[{'fullPath':'/audiobooks'}],'icon':'audiobookshelf','mediaType':'book','provider':'audible','settings':{'disableWatcher':True,'autoScanCronExpression':None}},t)
  req('POST','/api/libraries/'+lib['id']+'/scan',token=t,allowed=(200,201))
 else:
  if type(libs) is not list or len(libs)!=1: raise RuntimeError('library refused')
  lib=libs[0]
 mark('scan'); end=time.monotonic()+120; item=None
 while time.monotonic()<end:
  d=req('GET','/api/libraries/'+lib['id']+'/items?limit=10',token=t); items=d.get('results') or d.get('libraryItems')
  if type(items) is list and len(items)==1: item=items[0]; break
  time.sleep(2)
 if type(item) is not dict: raise RuntimeError('item refused')
 duration=float(item.get('media',{}).get('duration') or item.get('duration') or 2.0)
 if create:
  mark('playback');  play=req('POST','/api/items/'+item['id']+'/play',{'deviceInfo':{'clientName':'Wildstone qualification','clientVersion':'1'},'supportedMimeTypes':['audio/mpeg','audio/mp4','audio/wav','audio/x-wav']},t)
  tracks=play.get('audioTracks');
  if type(tracks) is not list or not tracks: raise RuntimeError('playback refused')
  req('GET',tracks[0]['contentUrl'],token=t,allowed=(200,206),raw=True)
  req('PATCH','/api/me/progress/'+item['id'],{'duration':duration,'progress':0.5,'currentTime':duration/2,'isFinished':False},t,allowed=(200,201))
 mark('progress'); p=req('GET','/api/me/progress/'+item['id'],token=t).get('progress')
 if type(p) not in (int,float) or not math.isfinite(p) or abs(p-.5)>.02: raise RuntimeError('progress refused')
 mark('users'); users=req('GET','/api/users',token=t).get('users')
 if type(users) is not list or len(users)!=1: raise RuntimeError('users refused')
 result={'users':1,'libraries':1,'items':1,'progress':p,'library_id':lib['id'],'item_id':item['id']}
 if not create and (result['library_id']!=c['library_id'] or result['item_id']!=c['item_id']): raise RuntimeError('identity refused')
 return result
mode=sys.argv[1]
if mode=='seed':
 mark('initialization')
 s=ready()
 if s.get('isInit') is not False: raise RuntimeError('initialization refused')
 c={'username':'qualification-root','password':secrets.token_urlsafe(32)}
 req('POST','/init',{'newRoot':c},allowed=(200,201)); result=observe(c,True); c.update(result); CRED.write_text(json.dumps(c,separators=(',',':'))); CRED.chmod(0o600)
elif mode=='verify':
 mark('verify-load')
 c=json.loads(CRED.read_text()); result=observe(c,False)
else: raise RuntimeError('mode refused')
print(json.dumps(result,sort_keys=True,separators=(',',':')))
'''


def require_prerequisites() -> None:
    required = ("qemu-system-x86_64", "qemu-img", "ssh", "scp", "ssh-keygen")
    if any(shutil.which(name) is None for name in required):
        raise RebootError("software-QEMU prerequisite refused")


def _cleanup_runtime(process, disk_fd: int | None, seed_lease: RootLease | None, lease: RootLease,
                     image: CacheImage, budget: OperationBudget) -> None:
    failure: BaseException | None = None
    safe_to_remove = True
    if process is not None:
        try:
            stop_qemu(process, budget)
        except BaseException as error:
            failure = error
            safe_to_remove = False
    if disk_fd is not None:
        try:
            os.close(disk_fd)
        except OSError as error:
            failure = failure or error
            safe_to_remove = False
    if seed_lease is not None:
        try:
            seed_lease.remove({"user-data", "meta-data"}, keep_root=True)
        except BaseException as error:
            failure = failure or error
            safe_to_remove = False
    if safe_to_remove:
        try:
            lease.remove({"id_ed25519", "id_ed25519.pub", "known_hosts", "seed", "vm.qcow2", "fixture.wav",
                          "override.yaml", "runtime.env", "guest.py"})
        except BaseException as error:
            failure = failure or error
    else:
        lease.close_preserve()
    try:
        image.close()
    except BaseException as error:
        failure = failure or error
    if failure is not None:
        raise failure


def execute() -> dict:
    require_prerequisites()
    budget = OperationBudget()
    image = acquire_image(cache_base(), budget=budget)
    try:
        run_base = qualification_run_base()
        base_fd = _open_directory_chain(run_base, create_leaf=True)
        os.close(base_fd)
        token = "wildstone-abs-reboot-" + secrets.token_hex(8)
        root = Path(tempfile.mkdtemp(prefix=token + "-", dir=run_base))
        os.chmod(root, 0o700)
        lease = RootLease.open(root)
    except BaseException:
        image.close()
        raise
    process = None
    disk_fd = None
    seed_lease = None
    stage = "image preparation"
    try:
        key = root / "id_ed25519"
        with lease.track_creations("id_ed25519", "id_ed25519.pub"):
            run(("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)), timeout=30, budget=budget)
        public_key = " ".join(key.with_suffix(".pub").read_text(encoding="ascii").split()[:2])
        os.mkdir("seed", 0o700, dir_fd=lease.root_fd)
        lease.remember_dir("seed")
        seed_lease = RootLease.open(root / "seed")
        with seed_lease.track_creations("user-data", "meta-data"):
            (root / "seed/user-data").write_text(cloud_config(public_key), encoding="utf-8")
            (root / "seed/meta-data").write_text(f"instance-id: {token}\nlocal-hostname: wildstone-reboot\n", encoding="ascii")
        disk_fd = prepare_vm_disk(lease, image, budget)
        port = reserve_port()
        with lease.track_creations("known_hosts"):
            (root / "known_hosts").write_text("", encoding="ascii")
            os.chmod(root / "known_hosts", 0o600)
        image.validate_visible()
        lease.validate_file("vm.qcow2", disk_fd)
        process = subprocess.Popen(qemu_command(disk_fd, seed_lease.root_fd, port), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=SAFE_ENV,
                                   close_fds=True, start_new_session=True, pass_fds=(disk_fd, seed_lease.root_fd),
                                   preexec_fn=apply_qemu_resource_limits)
        image.validate_visible()
        lease.validate_file("vm.qcow2", disk_fd)
        stage = "guest boot"
        pin_guest_host_key(root, process, port, timeout=600, budget=budget)
        wait_ssh(key, port, timeout=600, process=process, budget=budget)
        stage = "guest provisioning"
        run((*ssh_base(key, port), "cloud-init status --wait >/dev/null && test -f /var/lib/wildstone-ready && systemctl is-active --quiet docker"), timeout=900, budget=budget)

        fixture = root / "fixture.wav"
        with lease.track_creations("fixture.wav"):
            write_audio_fixture(fixture)
        override = root / "override.yaml"
        envfile = root / "runtime.env"
        guest_script = root / "guest.py"
        with lease.track_creations("override.yaml", "runtime.env", "guest.py"):
            override.write_text("services:\n  audiobookshelf:\n    ports:\n      - '127.0.0.1:18080:80'\n", encoding="utf-8")
            envfile.write_text("CONFIG_PATH=/var/lib/wildstone/config\nMETADATA_PATH=/var/lib/wildstone/metadata\nAUDIOBOOKS_PATH=/var/lib/wildstone/audiobooks\nPODCASTS_PATH=/var/lib/wildstone/podcasts\n", encoding="utf-8")
            guest_script.write_text(GUEST_SCRIPT, encoding="utf-8"); os.chmod(guest_script, 0o700)
        for source in (PROJECT_SOURCE, override, envfile, fixture, guest_script):
            scp(source, "/home/wildstone/" + source.name, key, port, budget)
        setup = (
            "set -eu; sudo install -d -m 0700 -o wildstone -g wildstone /var/lib/wildstone/docker-config; "
            "printf '{}\\n' | sudo tee /var/lib/wildstone/docker-config/config.json >/dev/null; "
            "sudo install -d -m 0750 -o 1000 -g 1000 /var/lib/wildstone/{config,metadata,audiobooks,podcasts}; "
            "sudo install -d -m 0750 -o 1000 -g 1000 '/var/lib/wildstone/audiobooks/Qualification Book'; "
            "sudo install -m 0640 -o 1000 -g 1000 /home/wildstone/fixture.wav '/var/lib/wildstone/audiobooks/Qualification Book/fixture.wav'; "
            "sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock network create wildstone-routing >/dev/null; "
            "sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock compose -p audiobookshelf --env-file /home/wildstone/runtime.env -f /home/wildstone/compose.yaml -f /home/wildstone/override.yaml up -d"
        )
        stage = "Compose startup"
        run((*ssh_base(key, port), setup), timeout=600, budget=budget)
        stage = "API seed"
        try:
            seeded = json.loads(run((*ssh_base(key, port), "sudo python3 /home/wildstone/guest.py seed"), timeout=360, budget=budget))
        except RebootError as error:
            observed_stage = run((*ssh_base(key, port), "sudo cat /var/lib/wildstone/api-stage"), timeout=20, budget=budget).decode("ascii", "strict").strip()
            if observed_stage not in {"initialization", "ready", "login", "libraries", "library-create", "scan", "playback", "progress", "users"}:
                observed_stage = "unknown"
            raise RebootError("API seed " + observed_stage + " refused") from error
        before = run((*ssh_base(key, port), "cat /proc/sys/kernel/random/boot_id"), timeout=20, budget=budget).decode("ascii").strip()
        stage = "guest reboot"
        run((*ssh_base(key, port), "sudo systemctl reboot"), timeout=30, allowed=(0, 255), budget=budget)
        budget.sleep(5)
        wait_ssh(key, port, timeout=600, process=process, budget=budget)
        after = run((*ssh_base(key, port), "cat /proc/sys/kernel/random/boot_id"), timeout=20, budget=budget).decode("ascii").strip()
        validate_boot_transition(before, after)
        verify_cmd = (
            "set -eu; i=0; until systemctl is-active --quiet docker && "
            "test \"$(sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock inspect -f '{{.State.Running}}' audiobookshelf-audiobookshelf-1 2>/dev/null)\" = true; "
            "do i=$((i+1)); test \"$i\" -lt 90; sleep 2; done; "
            "sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock inspect -f '{{.State.Running}} {{.HostConfig.RestartPolicy.Name}}' audiobookshelf-audiobookshelf-1 | grep -qx 'true unless-stopped'; "
            f"test \"$(sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock inspect -f '{{{{.Config.Image}}}}' audiobookshelf-audiobookshelf-1)\" = '{APPLICATION_IMAGE}'; "
            f"sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock image inspect -f '{{{{json .RepoDigests}}}}' '{APPLICATION_IMAGE}' | grep -Fq '\"{APPLICATION_IMAGE}\"'; "
            "test -z \"$(sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock ps -a --format '{{.Names}} {{.Image}}' | grep -i arcane || true)\"; "
            "sudo python3 /home/wildstone/guest.py verify"
        )
        stage = "post-reboot verification"
        restored = json.loads(run((*ssh_base(key, port), verify_cmd), timeout=360, budget=budget))
        image.validate_visible()
        lease.validate_file("vm.qcow2", disk_fd)
        if restored != seeded:
            raise RebootError("reboot state evidence refused")
        return {"result": "pass", "image": APPLICATION_IMAGE, "guest_boot_id_before": before,
                "guest_boot_id_after": after, "docker_auto_start": True, "compose_restart": "unless-stopped",
                "state": {key: restored[key] for key in ("users", "libraries", "items", "progress")},
                "arcane_started": False, "virtualization": "qemu-tcg", "cleanup": "pending"}
    except RebootError as error:
        if str(error).startswith("API seed "):
            raise
        raise RebootError(stage + " failed") from error
    finally:
        _cleanup_runtime(process, disk_fd, seed_lease, lease, image, budget)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        return 2
    try:
        evidence = execute(); evidence["cleanup"] = "owned QEMU process group/private disk/seed/temp root absent"
        print(json.dumps(evidence, sort_keys=True, separators=(",", ":")))
        return 0
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        diagnostic = str(error) if isinstance(error, RebootError) else "operation failed"
        print(json.dumps({"result": "failed", "error": diagnostic + " [REDACTED]"}, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
