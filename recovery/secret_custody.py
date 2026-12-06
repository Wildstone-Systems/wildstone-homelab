"""Independent recovery of committed configuration and age custody."""

from __future__ import annotations

import os
import json
from itertools import islice
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile


class RecoveryRunner:
    """Run the fixed Git and age operations used by recovery."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 30.0,
        max_output: int = 4 * 1024 * 1024,
        age_path: str = "age",
        age_keygen_path: str = "age-keygen",
        sops_path: str = "sops",
    ) -> None:
        if timeout_seconds <= 0 or max_output <= 0:
            raise ValueError("runner limits must be positive")
        self.timeout_seconds = timeout_seconds
        self.max_output = max_output
        self.age_path = age_path
        self.age_keygen_path = age_keygen_path
        self.sops_path = sops_path

    def _run(
        self,
        operation: str,
        argv: tuple[str, ...],
        input_bytes: bytes | None = None,
        extra_env: dict[str, str] | None = None,
        pass_fds: tuple[int, ...] = (),
    ) -> bytes:
        environment = {"HOME": "/nonexistent", "LANG": "C", "LC_ALL": "C", "PATH": "/usr/local/bin:/usr/bin:/bin"}
        if extra_env:
            environment.update(extra_env)
        try:
            completed = subprocess.run(
                argv,
                input=input_bytes,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self.timeout_seconds,
                check=False,
                env=environment,
                shell=False,
                pass_fds=pass_fds,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f"{operation} failed") from error
        if completed.returncode != 0 or len(completed.stdout) > self.max_output:
            raise RuntimeError(f"{operation} failed")
        return completed.stdout

    def repository_status(self, repository: Path) -> bytes:
        return self._run(
            "repository status",
            ("git", "-C", str(repository), "status", "--porcelain=v1", "--untracked-files=all"),
        )

    def create_bundle(self, repository: Path, output: Path) -> None:
        self._run("repository snapshot", ("git", "-C", str(repository), "bundle", "create", str(output), "--all"))

    def encrypt_custody(self, plaintext: bytes, recipient: str) -> bytes:
        return self._run(
            "custody encryption",
            (self.age_path, "--encrypt", "--recipient", recipient),
            plaintext,
        )

    def decrypt_custody(self, ciphertext: bytes, recovery_identity: Path) -> bytes:
        return self._run(
            "custody decryption",
            (self.age_path, "--decrypt", "--identity", str(recovery_identity)),
            ciphertext,
        )

    def recipient_for_identity(self, identity: bytes) -> str:
        output = self._run("recipient derivation", (self.age_keygen_path, "-y"), identity)
        try:
            return output.decode("utf-8").strip()
        except UnicodeDecodeError as error:
            raise RuntimeError("recipient derivation failed") from error

    def clone_bundle(self, snapshot: Path, destination_parent: int, name: str) -> None:
        destination = f"/proc/self/fd/{destination_parent}/{name}"
        self._run(
            "repository restore",
            ("git", "clone", "--quiet", str(snapshot), destination),
            pass_fds=(destination_parent,),
        )

    def decrypt_sops(self, ciphertext: bytes, identity_path: Path) -> bytes:
        return self._run(
            "ciphertext verification",
            (self.sops_path, "--decrypt", "--input-type", "json", "--output-type", "json", "/dev/stdin"),
            ciphertext,
            {"SOPS_AGE_KEY_FILE": str(identity_path)},
        )


def _open_absolute_directory(path: Path, *, create: bool, mode: int = 0o700) -> int:
    absolute = Path(os.path.abspath(path))
    descriptor = os.open(
        absolute.anchor,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
    )
    try:
        for part in absolute.parts[1:]:
            if create:
                try:
                    os.mkdir(part, mode, dir_fd=descriptor)
                except FileExistsError:
                    pass
            try:
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=descriptor,
                )
            except OSError as error:
                raise ValueError("path components must be regular directories") from error
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _atomic_write_at(parent: int, name: str, content: bytes, prefix: str) -> None:
    temporary = f"{prefix}{secrets.token_hex(12)}"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=parent,
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
        raise


def _atomic_write(destination: Path, content: bytes) -> None:
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".recovery-", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary.unlink(missing_ok=True)
        raise


def _validate_recipient(value: str, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"age1[0-9a-z]{8,4096}", value) is None:
        raise ValueError(f"{label} recipient is invalid")
    return value


def export_custody(identity: Path, recovery_recipient: str, output: Path, runner: RecoveryRunner) -> None:
    _validate_recipient(recovery_recipient, "recovery")
    destination = Path(os.path.abspath(output))
    if not destination.name:
        raise ValueError("custody output must name a file")
    output_parent = _open_absolute_directory(destination.parent, create=True)
    try:
        identity_path = Path(identity)
        if identity_path.is_symlink() or not identity_path.is_file():
            raise ValueError("identity must be a regular file")
        with identity_path.open("rb") as stream:
            value = stream.read(64 * 1024 + 1)
        if not value or len(value) > 64 * 1024:
            raise ValueError("identity exceeds size limit")
        try:
            identity_text = value.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("identity must be UTF-8") from error
        plaintext = json.dumps(
            {"identity": identity_text, "schema_version": 1},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        encrypted = runner.encrypt_custody(plaintext, recovery_recipient)
        if not encrypted:
            raise RuntimeError("custody encryption failed")
        _atomic_write_at(output_parent, destination.name, encrypted, ".recovery-")
    finally:
        os.close(output_parent)


def snapshot_repository(repo: Path, output: Path, runner: RecoveryRunner) -> None:
    repository = Path(repo)
    destination = Path(output)
    status = runner.repository_status(repository)
    if status:
        raise ValueError("repository must be clean, including untracked files")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".snapshot-", dir=destination.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        runner.create_bundle(repository, temporary)
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _parse_escrow(plaintext: bytes) -> bytes:
    if len(plaintext) > 128 * 1024:
        raise ValueError("custody document exceeds size limit")

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        value: dict[str, object] = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("custody document contains duplicate fields")
            value[key] = item
        return value

    try:
        document = json.loads(plaintext, object_pairs_hook=unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("custody document must be UTF-8 JSON") from error
    if not isinstance(document, dict) or set(document) != {"identity", "schema_version"}:
        raise ValueError("custody document schema is invalid")
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise ValueError("custody document schema version is invalid")
    identity = document["identity"]
    if not isinstance(identity, str) or not identity or len(identity.encode("utf-8")) > 64 * 1024:
        raise ValueError("custody identity is invalid")
    return identity.encode("utf-8")


def _ciphertext_recipients(ciphertext: bytes) -> list[str]:
    if len(ciphertext) > 4 * 1024 * 1024:
        raise ValueError("ciphertext exceeds size limit")
    try:
        document = json.loads(ciphertext)
        entries = document["sops"]["age"]
        recipients = [entry["recipient"] for entry in entries]
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as error:
        raise ValueError("ciphertext metadata is invalid") from error
    if not recipients or any(not isinstance(item, str) for item in recipients):
        raise ValueError("ciphertext metadata is invalid")
    return recipients


def _secure_restored_evidence(repository: Path) -> None:
    """Restore Git's non-executable mode to the evidence API's private 0600 mode."""

    repository_fd = os.open(repository, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    recovery_fd = evidence_fd = -1
    try:
        try:
            recovery_fd = os.open(
                "recovery", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=repository_fd,
            )
            evidence_fd = os.open(
                "evidence", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=recovery_fd,
            )
        except FileNotFoundError:
            return
        with os.scandir(evidence_fd) as entries:
            names = [entry.name for entry in islice(entries, 4097)]
        if len(names) > 4096:
            raise ValueError("restored evidence namespace is invalid")
        for name in names:
            if re.fullmatch(r"svc_[0-9a-f]{32}[.]json", name) is None:
                raise ValueError("restored evidence namespace is invalid")
            descriptor = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=evidence_fd,
            )
            try:
                metadata = os.fstat(descriptor)
                if (
                    not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                    or metadata.st_uid != os.geteuid()
                ):
                    raise ValueError("restored evidence file is invalid")
                os.fchmod(descriptor, 0o600)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        os.fsync(evidence_fd)
    finally:
        if evidence_fd >= 0:
            os.close(evidence_fd)
        if recovery_fd >= 0:
            os.close(recovery_fd)
        os.close(repository_fd)


def restore(
    snapshot: Path,
    custody_export: Path,
    recovery_identity: Path,
    destination: Path,
    runner: RecoveryRunner,
) -> None:
    target = Path(os.path.abspath(destination))
    if not target.name:
        raise ValueError("restore destination must be empty")
    parent_descriptor = _open_absolute_directory(target.parent, create=True)
    staging_name: str | None = None
    staging_descriptor: int | None = None
    try:
        try:
            target_metadata = os.stat(
                target.name, dir_fd=parent_descriptor, follow_symlinks=False
            )
        except FileNotFoundError:
            target_exists = False
        else:
            target_exists = True
            if not stat.S_ISDIR(target_metadata.st_mode):
                raise ValueError("restore destination must be empty")
            target_descriptor = os.open(
                target.name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent_descriptor,
            )
            try:
                if os.listdir(target_descriptor):
                    raise ValueError("restore destination must be empty")
            finally:
                os.close(target_descriptor)

        encrypted = Path(custody_export).read_bytes()
        if len(encrypted) > 4 * 1024 * 1024:
            raise ValueError("custody export exceeds size limit")
        identity = _parse_escrow(
            runner.decrypt_custody(encrypted, Path(recovery_identity))
        )
        recipient = _validate_recipient(
            runner.recipient_for_identity(identity), "derived"
        )

        staging_name = f".restore-{secrets.token_hex(12)}"
        os.mkdir(staging_name, 0o700, dir_fd=parent_descriptor)
        staging_descriptor = os.open(
            staging_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_descriptor,
        )
        staging = Path(f"/proc/{os.getpid()}/fd/{staging_descriptor}")
        repository = staging / "repository"
        runner.clone_bundle(Path(snapshot), staging_descriptor, "repository")
        _secure_restored_evidence(repository)
        custody = staging / "custody"
        custody.mkdir(mode=0o700)
        os.chmod(custody, 0o700)
        restored_identity = custody / "age.key"
        _atomic_write(restored_identity, identity)

        policy = repository / ".sops.yaml"
        if policy.is_symlink() or not policy.is_file():
            raise ValueError("SOPS policy is missing")
        policy_recipients = [
            line.split(":", 1)[1].strip()
            for line in policy.read_text(encoding="utf-8").splitlines()
            if line.strip().startswith("age:")
        ]
        if policy_recipients != [recipient]:
            raise ValueError("SOPS policy does not match restored identity")
        for ciphertext_path in sorted(repository.rglob("*.sops.json")):
            if ciphertext_path.is_symlink() or not ciphertext_path.is_file():
                raise ValueError("ciphertext must be a regular file")
            ciphertext = ciphertext_path.read_bytes()
            if _ciphertext_recipients(ciphertext) != [recipient]:
                raise ValueError("ciphertext recipient does not match restored identity")
            runner.decrypt_sops(ciphertext, restored_identity)

        if target_exists:
            os.rmdir(target.name, dir_fd=parent_descriptor)
        os.replace(
            staging_name,
            target.name,
            src_dir_fd=parent_descriptor,
            dst_dir_fd=parent_descriptor,
        )
        staging_name = None
    finally:
        if staging_descriptor is not None:
            os.close(staging_descriptor)
        if staging_name is not None:
            shutil.rmtree(staging_name, ignore_errors=True, dir_fd=parent_descriptor)
        os.close(parent_descriptor)
